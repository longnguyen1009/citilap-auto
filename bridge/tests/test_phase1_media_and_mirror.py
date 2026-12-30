"""Offline tests for WebP 360px thumbnails, private media headers and CDN mirror."""
from __future__ import annotations

import io
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from app.api import app
from app.config import settings
from app.core.desk_media import (
    THUMB_MAX_DIM,
    ensure_image_thumbnail,
    mirror_inbound_cdn_images,
    save_durable_media_blob,
)
from app.core.desk_sync import fetch_desk_sync_events
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    HandoffState,
    Message,
    MessageContent,
    MessengerMode,
    SenderOrigin,
    SyncState,
    utcnow,
)
from app.db import get_db


def _png_bytes(width: int = 800, height: int = 600, color: tuple[int, int, int] = (30, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, "PNG")
    return buf.getvalue()


def _make_client(db_session: Session) -> TestClient:
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    return TestClient(app)


def test_p07_budget_eviction_rebuild_and_disk_reserve(db_session, monkeypatch, tmp_path):
    import errno
    from app.core.desk_media import resolve_desk_media_asset
    from app.core.models import MediaAsset

    root = tmp_path / "vault"
    monkeypatch.setattr(settings, "media_library_dir", str(root))
    raw = _png_bytes(40, 40)
    first, _, _ = save_durable_media_blob(db_session, raw_bytes=raw)
    thumb = ensure_image_thumbnail(root, first.sha256_hex)
    assert thumb
    unrelated = thumb.parent / "keep.webp"
    unrelated.write_bytes(b"unrelated")
    monkeypatch.setattr(settings, "media_thumb_budget_bytes", thumb.stat().st_size + 32)
    second, _, _ = save_durable_media_blob(db_session, raw_bytes=_png_bytes(41, 41))
    assert not thumb.exists() and unrelated.read_bytes() == b"unrelated"
    assert ensure_image_thumbnail(root, second.sha256_hex)
    _, source = resolve_desk_media_asset(db_session, first.id)
    assert source.read_bytes() == raw
    assert ensure_image_thumbnail(root, first.sha256_hex, source_path=source) == thumb
    monkeypatch.setattr(settings, "media_min_free_bytes", 1 << 60)
    assert save_durable_media_blob(db_session, raw_bytes=raw)[2] is True
    with pytest.raises(OSError) as error:
        save_durable_media_blob(db_session, raw_bytes=_png_bytes(42, 42))
    assert error.value.errno == errno.ENOSPC
    assert not list(root.glob("*.tmp"))
    assert db_session.query(MediaAsset).count() == 2


def test_p07_reclaim_only_generated_thumbs_before_original_write(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app.core import media_storage

    cache = tmp_path / "thumbs"
    cache.mkdir()
    generated = cache / ("thumb360_" + "a" * 32 + ".webp")
    generated.write_bytes(b"12345678")
    other = cache / "user.webp"
    other.write_bytes(b"keep")
    monkeypatch.setattr(settings, "media_min_free_bytes", 10)
    monkeypatch.setattr(media_storage, "shutil", SimpleNamespace(
        disk_usage=lambda _: SimpleNamespace(free=8 if generated.exists() else 16),
    ))
    target = tmp_path / "new.png"
    media_storage.publish_media(tmp_path / ".stage", target, b"1234")
    assert target.read_bytes() == b"1234" and not generated.exists()
    assert other.read_bytes() == b"keep"


def test_p07_attachment_variants_are_exact():
    from app.core.desk_sync import _sanitize_attachment_entry

    base = "/api/desk/v1/media/med_x/bytes"
    for variant in ("thumb", "original"):
        url = f"{base}?variant={variant}"
        assert _sanitize_attachment_entry({"url": base, "thumb_url": url})["thumb_url"] == url
    for query in ("thumb&token=test", "thumb#x", "thumb/../x", "other"):
        entry = _sanitize_attachment_entry({"url": base, "thumb_url": f"{base}?variant={query}"})
        assert entry and "thumb_url" not in entry


def test_p34_content_integrity_repair_enospc_and_restart(db_session, monkeypatch, tmp_path):
    from app.core.desk_media import resolve_desk_media_asset

    root = tmp_path / "media"
    monkeypatch.setattr(settings, "media_library_dir", str(root))
    raw = _png_bytes(30, 40)
    asset, _, _ = save_durable_media_blob(db_session, raw_bytes=raw)
    _, path = resolve_desk_media_asset(db_session, asset.id)
    path.write_bytes(b"x" * len(raw))
    with pytest.raises(FileNotFoundError):
        resolve_desk_media_asset(db_session, asset.id)
    thumb = ensure_image_thumbnail(root, asset.sha256_hex, raw_bytes=raw)
    assert thumb
    thumb.write_bytes(b"bad-webp")
    partial = root / ".incomplete.tmp"
    partial.write_bytes(b"interrupted")
    db_session.expire_all()
    repaired, _, dedup = save_durable_media_blob(db_session, raw_bytes=raw)
    assert repaired.id == asset.id and dedup
    assert resolve_desk_media_asset(db_session, asset.id)[1].read_bytes() == raw
    with Image.open(thumb) as image:
        image.load()
        assert image.format == "WEBP"

    def full(*args):
        raise OSError(28, "disk full")

    monkeypatch.setattr("app.core.desk_media.os.replace", full)
    with pytest.raises(OSError):
        save_durable_media_blob(db_session, raw_bytes=_png_bytes(32, 42))
    assert list(root.glob("*.tmp")) == [partial]
    assert path.read_bytes() == raw


def test_webp_thumbnail_generation_and_private_headers(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "media_library_dir", str(tmp_path / "media"))
    monkeypatch.setattr(settings, "admin_api_token", "phase1-test-token")

    raw = _png_bytes(900, 600)
    asset, kind, dedup = save_durable_media_blob(
        db_session,
        raw_bytes=raw,
        original_filename="thinkpad.png",
        title="ThinkPad X1",
    )
    assert kind == "IMAGE"
    assert dedup is False

    thumb_path = ensure_image_thumbnail(tmp_path / "media", asset.sha256_hex)
    assert thumb_path is not None and thumb_path.is_file()
    with Image.open(thumb_path) as img:
        assert img.format == "WEBP"
        assert max(img.size) <= THUMB_MAX_DIM

    client = _make_client(db_session)
    headers = {"Authorization": "Bearer phase1-test-token"}
    try:
        r_thumb = client.get(f"/api/desk/v1/media/{asset.id}/bytes?variant=thumb", headers=headers)
        assert r_thumb.status_code == 200
        assert r_thumb.headers["content-type"] == "image/webp"
        assert r_thumb.headers["cache-control"] == "private, no-store"
        assert r_thumb.headers["etag"] == f'"{asset.sha256_hex}:thumb360"'
        thumb_path.unlink()
        monkeypatch.setattr(settings, "media_thumb_budget_bytes", 0)
        uncached = client.get(f"/api/desk/v1/media/{asset.id}/bytes?variant=thumb", headers=headers)
        assert uncached.content == r_thumb.content and not thumb_path.exists()

        r_orig = client.get(f"/api/desk/v1/media/{asset.id}/bytes?variant=original", headers=headers)
        assert r_orig.status_code == 200
        assert r_orig.headers["content-type"] == "image/png"
        assert r_orig.headers["cache-control"] == "private, no-store"
        assert r_orig.headers["etag"] == f'"{asset.sha256_hex}"'

        r_list = client.get("/api/desk/v1/media/assets", headers=headers)
        assert r_list.status_code == 200
        listed = r_list.json()["assets"]
        assert listed[0]["thumb_url"] == f"/api/desk/v1/media/{asset.id}/bytes?variant=thumb"
    finally:
        app.dependency_overrides.clear()


def test_mirror_inbound_cdn_images_and_ssrf_guard(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "media_library_dir", str(tmp_path / "media"))
    monkeypatch.setattr(
        "app.catalog.media.resolve_and_validate_host_ips",
        lambda host, port=443: (True, ["93.184.216.34"], "OK"),
    )

    acc = Account(
        id="acc_p1",
        name="Fanpage P1",
        channel_type=ChannelType.FANPAGE.value,
        status=AccountStatus.ACTIVE.value,
        messenger_mode=MessengerMode.AI_AUTO.value,
    )
    conv = Conversation(
        id="conv_p1",
        account_id=acc.id,
        channel_type=ChannelType.FANPAGE.value,
        external_thread_id="meta_msg:p1",
        customer_name="Khach P1",
        handoff_state=HandoffState.AI_AUTO.value,
        sync_state=SyncState.READY.value,
    )
    msg_ok = Message(
        id="msg_p1_ok",
        conversation_id=conv.id,
        channel_type=acc.channel_type,
        account_id=acc.id,
        external_msg_id="ext_p1_ok",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="[Ảnh]",
        created_at=utcnow(),
    )
    mc_ok = MessageContent(
        message_id=msg_ok.id,
        content_kind="IMAGE",
        media_urls_json='["https://scontent.fbcdn.net/laptop-demo.png"]',
        metadata_json="{}",
    )
    msg_ssrf = Message(
        id="msg_p1_ssrf",
        conversation_id=conv.id,
        channel_type=acc.channel_type,
        account_id=acc.id,
        external_msg_id="ext_p1_ssrf",
        sender_origin=SenderOrigin.CUSTOMER.value,
        content_text="[Ảnh xấu]",
        created_at=utcnow(),
    )
    mc_ssrf = MessageContent(
        message_id=msg_ssrf.id,
        content_kind="IMAGE",
        media_urls_json='["https://127.0.0.1/secret.png"]',
        metadata_json="{}",
    )
    db_session.add_all([acc, conv, msg_ok, mc_ok, msg_ssrf, mc_ssrf])
    db_session.commit()

    img_bytes = _png_bytes(640, 480)

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "scontent.fbcdn.net":
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=img_bytes)
        raise AssertionError(f"Unexpected host fetched: {request.url}")

    transport = httpx.MockTransport(_handler)
    with httpx.Client(transport=transport, follow_redirects=False) as mock_client:
        res = mirror_inbound_cdn_images(db_session, limit=10, http_client=mock_client)

    assert res["scanned"] == 2
    assert res["mirrored"] == 1
    assert res["failed"] == 1

    db_session.refresh(mc_ok)
    assert '"/api/media/files/med_' in (mc_ok.media_urls_json or "")
    assert "mirrored_asset_ids" in (mc_ok.metadata_json or "")
    assert "variant=thumb" in (mc_ok.metadata_json or "")

    db_session.refresh(mc_ssrf)
    assert mc_ssrf.media_urls_json == '["https://127.0.0.1/secret.png"]'

    from app.autosale.inbox_media import message_media

    private = "https://scontent.fbcdn.net/expired.png?access_token=fixture-secret"
    mc_ssrf.media_urls_json = json.dumps([private])
    mc_ssrf.caption_text = "Original caption"
    mc_ssrf.metadata_json = json.dumps({
        "media_metadata": {"thumbnail_url": private.split("?")[0] + "#sid=fixture-secret"}, "attachments": [{"url": private}],
    })
    db_session.commit()
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(410))) as expired:
        assert mirror_inbound_cdn_images(db_session, http_client=expired)["failed"] == 1
    public = message_media(mc_ssrf, True)
    assert "fixture-secret" not in json.dumps(public)
    assert public[1][-1]["kind"] == "MEDIA_STATUS"
    assert "hết hạn" in public[1][-1]["title"]
    assert mc_ssrf.caption_text == "Original caption"
    with httpx.Client(transport=transport) as recovered:
        assert mirror_inbound_cdn_images(db_session, http_client=recovered)["mirrored"] == 1
    urls, attachments, info = message_media(mc_ssrf, True)
    assert info["mirror_status"] == "ready"
    assert urls == json.loads(mc_ok.media_urls_json)
    assert "fixture-secret" not in json.dumps([urls, attachments, info])

    sync_res = fetch_desk_sync_events(db_session, after_cursor=0, conversation_id=conv.id)
    assert any(
        ev["event_type"] == "message.updated" and ev["entity_id"] == msg_ok.id
        for ev in sync_res["events"]
    )


def test_mirror_skips_network_in_offline_mode(db_session: Session) -> None:
    res = mirror_inbound_cdn_images(db_session, limit=10, http_client=None)
    assert res == {"scanned": 0, "mirrored": 0, "failed": 0}

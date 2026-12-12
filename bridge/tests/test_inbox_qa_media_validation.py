"""An unavailable selected attachment must not silently become a text-only send."""
from pathlib import Path

import pytest
from test_inbox_r1_status import (
    _csrf,
    _seed_meta_conv,
    admin_headers as admin_headers,
    api_client as api_client,
)

from app.autosale import inbox_pro
from app.core.models import HandoffState, MediaAsset, MediaFolder, Message, Task, utcnow


def _seed_media_asset(
    db_session,
    media_dir: Path,
    *,
    asset_id: str,
    title: str,
    create_file: bool = True,
) -> MediaAsset:
    folder = db_session.get(MediaFolder, "qa_r10_folder")
    if folder is None:
        folder = MediaFolder(
            id="qa_r10_folder",
            name="QA R10",
            slug="qa-r10",
            sort_order=1,
            created_at=utcnow(),
        )
        db_session.add(folder)
        db_session.flush()
    fname = f"{asset_id}.png"
    if create_file:
        (media_dir / fname).write_bytes(b"\x89PNG\r\n\x1a\nfake")
    asset = MediaAsset(
        id=asset_id,
        folder_id=folder.id,
        title=title,
        file_name=fname,
        mime_type="image/png",
        width=10,
        height=10,
        size_bytes=12,
        sha256_hex="a" * 64,
        created_at=utcnow(),
    )
    db_session.add(asset)
    db_session.flush()
    return asset


def test_human_reply_rejects_missing_attachment_before_creating_outbound(
    api_client, admin_headers, db_session,
):
    _, conv = _seed_meta_conv(db_session, conv_id="qa_missing_media")
    csrf = _csrf(api_client, admin_headers)
    response = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        data={
            "csrf_token": csrf,
            "reply_text": "Please see attached photo",
            "media_asset_ids_csv": "missing_qa_asset",
        },
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert response.status_code in (400, 404, 422), "Unavailable image silently dropped from send"
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 0
    assert db_session.query(Task).filter_by(conversation_id=conv.id).count() == 0


def test_human_reply_mixed_valid_and_missing_rejects_atomically_without_side_effects(
    api_client, admin_headers, db_session, tmp_path, monkeypatch,
):
    media_dir = tmp_path.resolve()
    monkeypatch.setattr(inbox_pro, "MEDIA_LIBRARY_DIR", media_dir)
    _, conv = _seed_meta_conv(db_session, conv_id="qa_mixed_media")
    conv.handoff_state = HandoffState.AI_AUTO.value
    orig_hv = conv.handoff_version
    orig_cv = conv.context_version
    _seed_media_asset(db_session, media_dir, asset_id="qa_valid_1", title="Anh Hop Le", create_file=True)
    db_session.commit()

    csrf = _csrf(api_client, admin_headers)
    response = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        data={
            "csrf_token": csrf,
            "reply_text": "Gui anh may",
            "media_asset_ids_csv": "qa_valid_1,qa_missing_2",
        },
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert response.status_code == 422
    assert "qa_missing_2" in response.json()["detail"]
    db_session.refresh(conv)
    assert conv.handoff_state == HandoffState.AI_AUTO.value
    assert conv.handoff_version == orig_hv
    assert conv.context_version == orig_cv
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 0
    assert db_session.query(Task).filter_by(conversation_id=conv.id).count() == 0


def test_human_reply_rejects_asset_missing_on_disk(
    api_client, admin_headers, db_session, tmp_path, monkeypatch,
):
    media_dir = tmp_path.resolve()
    monkeypatch.setattr(inbox_pro, "MEDIA_LIBRARY_DIR", media_dir)
    _, conv = _seed_meta_conv(db_session, conv_id="qa_disk_missing_media")
    _seed_media_asset(db_session, media_dir, asset_id="qa_deleted_disk", title="Anh Da Xoa", create_file=False)
    db_session.commit()

    csrf = _csrf(api_client, admin_headers)
    response = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        data={
            "csrf_token": csrf,
            "reply_text": "Xem anh nhe",
            "media_asset_ids_csv": "qa_deleted_disk",
        },
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert response.status_code == 422
    assert "qa_deleted_disk" in response.json()["detail"]
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 0
    assert db_session.query(Task).filter_by(conversation_id=conv.id).count() == 0


def test_human_reply_rejects_more_than_four_attachments_instead_of_truncating(
    api_client, admin_headers, db_session, tmp_path, monkeypatch,
):
    media_dir = tmp_path.resolve()
    monkeypatch.setattr(inbox_pro, "MEDIA_LIBRARY_DIR", media_dir)
    _, conv = _seed_meta_conv(db_session, conv_id="qa_too_many_media")
    ids = [f"qa_img_{i}" for i in range(5)]
    for aid in ids:
        _seed_media_asset(db_session, media_dir, asset_id=aid, title=f"Anh {aid}", create_file=True)
    db_session.commit()

    csrf = _csrf(api_client, admin_headers)
    response = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        data={
            "csrf_token": csrf,
            "reply_text": "5 anh",
            "media_asset_ids_csv": ",".join(ids),
        },
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert response.status_code == 400
    assert "4" in response.json()["detail"]
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 0
    assert db_session.query(Task).filter_by(conversation_id=conv.id).count() == 0


def test_human_reply_deduplicates_media_preserving_order_and_supports_image_only(
    api_client, admin_headers, db_session, tmp_path, monkeypatch,
):
    media_dir = tmp_path.resolve()
    monkeypatch.setattr(inbox_pro, "MEDIA_LIBRARY_DIR", media_dir)
    _, conv = _seed_meta_conv(db_session, conv_id="qa_valid_media_dedup")
    for aid, title in (
        ("qa_m1", "Anh 1"),
        ("qa_m2", "Anh 2"),
        ("qa_m3", "Anh 3"),
        ("qa_m4", "Anh 4"),
    ):
        _seed_media_asset(db_session, media_dir, asset_id=aid, title=title, create_file=True)
    db_session.commit()

    csrf = _csrf(api_client, admin_headers)
    # 5 CSV entries with duplicate qa_m2 -> 4 unique IDs in exact order [qa_m2, qa_m1, qa_m3, qa_m4], image-only
    response = api_client.post(
        f"/api/chat/{conv.id}/human-reply",
        data={
            "csrf_token": csrf,
            "reply_text": "",
            "media_asset_ids_csv": "qa_m2, qa_m1, qa_m2, qa_m3, qa_m4",
        },
        headers={**admin_headers, "Accept": "application/json"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    msg = db_session.get(Message, body["message_id"])
    assert msg is not None
    lines = [line for line in msg.content_text.splitlines() if line.strip()]
    assert lines == [
        "[Ảnh đính kèm: Anh 2](/api/media/files/qa_m2)",
        "[Ảnh đính kèm: Anh 1](/api/media/files/qa_m1)",
        "[Ảnh đính kèm: Anh 3](/api/media/files/qa_m3)",
        "[Ảnh đính kèm: Anh 4](/api/media/files/qa_m4)",
    ]
    assert db_session.query(Task).filter_by(conversation_id=conv.id).count() == 1


def test_human_reply_does_not_mask_unexpected_storage_error(
    api_client, admin_headers, db_session, monkeypatch,
):
    _, conv = _seed_meta_conv(db_session, conv_id="qa_storage_err_media")

    def _raise_perm(_db, _mid):
        raise PermissionError("storage permission denied")

    monkeypatch.setattr(inbox_pro, "resolve_media_asset_path", _raise_perm)
    csrf = _csrf(api_client, admin_headers)
    with pytest.raises(PermissionError, match="storage permission denied"):
        api_client.post(
            f"/api/chat/{conv.id}/human-reply",
            data={
                "csrf_token": csrf,
                "reply_text": "Gui anh",
                "media_asset_ids_csv": "qa_any_id",
            },
            headers={**admin_headers, "Accept": "application/json"},
        )
    assert db_session.query(Message).filter_by(conversation_id=conv.id).count() == 0
    assert db_session.query(Task).filter_by(conversation_id=conv.id).count() == 0

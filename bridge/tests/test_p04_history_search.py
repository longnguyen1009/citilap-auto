"""P0.4A offline SQLite API regressions for scoped Bridge history search and around-ID retrieval."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from test_inbox_r1_status import admin_headers as admin_headers, api_client as api_client

from app.api.auth import (
    CSRF_COOKIE_NAME,
    SALE_SESSION_COOKIE_NAME,
    issue_csrf_token,
    issue_sale_session_cookie_value,
)
from app.config import settings
from app.core.desk_collab import create_desk_user, update_desk_user_policy
from app.core.desk_reads import StaffRead
from app.core.desk_sync import DeskSyncEvent
from app.core.models import (
    Account,
    ChannelType,
    Conversation,
    ConversationInboxState,
    HandoffState,
    Message,
    MessageContent,
    SyncState,
    Task,
)

BASE_STAMP = datetime(2026, 12, 10, 9, 0, 0, microsecond=123456, tzinfo=UTC)


def _seed_account_and_conv(db, suffix: str) -> tuple[Account, Conversation]:
    acc = Account(
        id=f"acc_p04_{suffix}",
        name=f"Nick P04 {suffix}",
        channel_type=ChannelType.ZALO.value,
    )
    conv = Conversation(
        id=f"conv_p04_{suffix}",
        account_id=acc.id,
        channel_type=acc.channel_type,
        external_thread_id=f"zalo:conn_{suffix}:peer_{suffix}",
        customer_name=f"Khách mẫu {suffix}",
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        sync_state=SyncState.READY.value,
    )
    db.add_all([acc, conv])
    db.flush()
    db.add(ConversationInboxState(conversation_id=conv.id, is_unread=True, unread_count=5))
    db.flush()
    return acc, conv


def _add_msg(
    db,
    conv: Conversation,
    *,
    msg_id: str,
    text: str,
    created_at: datetime,
    account_id: str | None = None,
    content_kind: str = "TEXT",
    caption_text: str | None = None,
    sender_name: str | None = None,
    media_urls: list[str] | None = None,
    metadata: dict | None = None,
) -> Message:
    eff_acc = account_id or conv.account_id
    msg = Message(
        id=msg_id,
        account_id=eff_acc,
        conversation_id=conv.id,
        channel_type=conv.channel_type,
        external_msg_id=f"ext_{msg_id}",
        content_text=text,
        created_at=created_at,
    )
    db.add(msg)
    if (
        content_kind != "TEXT"
        or caption_text is not None
        or sender_name is not None
        or media_urls is not None
        or metadata is not None
    ):
        db.add(
            MessageContent(
                message_id=msg.id,
                content_kind=content_kind,
                caption_text=caption_text if caption_text is not None else text,
                sender_name=sender_name,
                media_urls_json=json.dumps(media_urls or []),
                metadata_json=json.dumps(metadata or {}),
            )
        )
    return msg


def test_p04_search_depth_over_10_pages_empty_scan_gaps_and_vietnamese_folding(
    api_client, admin_headers, db_session,
):
    _, conv = _seed_account_and_conv(db_session, "deep")
    # 320 messages => 16 scan pages at scan_limit=20 (>10 pages), with large non-matching gaps.
    expected_hits = {
        "m000": "Cần tư vấn điện thoại và laptop học tập",
        "m005": "ĐIỆN THOẠI bảo hành sao shop",
        "m155": "Khách hỏi Điện  Thoại cũ giá rẻ",
        "m318": "Chốt đơn hàng điện thoại hôm nay",
    }
    for i in range(320):
        mid = f"m{i:03d}"
        text = expected_hits.get(mid, f"Tin nhắn bình thường số {i}")
        _add_msg(db_session, conv, msg_id=mid, text=text, created_at=BASE_STAMP + timedelta(seconds=i))
    db_session.commit()

    collected_ids: list[str] = []
    pages = 0
    empty_pages = 0
    cursor = None
    while True:
        body = {"query": "dien thoai", "limit": 2, "scan_limit": 20}
        if cursor is not None:
            body["cursor"] = cursor
        resp = api_client.post(f"/api/chat/{conv.id}/messages/search", json=body, headers=admin_headers)
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store, private"
        data = resp.json()
        pages += 1
        assert data["ok"] is True
        assert data["conversation_id"] == conv.id
        assert data["scanned_count"] <= 20
        assert data["match_count"] == len(data["messages"])
        if data["match_count"] == 0:
            empty_pages += 1
        collected_ids.extend(m["id"] for m in data["messages"])
        if not data["has_more"]:
            assert data["next_cursor"] is None
            break
        assert data["next_cursor"]
        assert data["next_cursor"] != cursor
        cursor = data["next_cursor"]
        assert pages <= 30  # safety bound

    assert pages > 10
    assert empty_pages >= 10
    assert collected_ids == ["m318", "m155", "m005", "m000"]

    # Also verify "đơn hàng" matches "don hang" (including Vietnamese đ -> d folding).
    resp_don = api_client.post(
        f"/api/chat/{conv.id}/messages/search",
        json={"query": "DON HANG", "limit": 10, "scan_limit": 50},
        headers=admin_headers,
    )
    assert resp_don.status_code == 200
    assert [m["id"] for m in resp_don.json()["messages"]] == ["m318"]


def test_p04_search_and_around_equal_timestamps_deterministic_continuation(
    api_client, admin_headers, db_session,
):
    _, conv = _seed_account_and_conv(db_session, "ties")
    all_ids = ["older", *(f"t{i:03d}" for i in range(65)), "newer"]
    hit_indices = {0, 1, 7, 8, 19, 32, 33, 63, 64}
    for mid in reversed(all_ids):
        if mid == "older":
            ts = BASE_STAMP - timedelta(seconds=1)
            text = "mốc cũ"
        elif mid == "newer":
            ts = BASE_STAMP + timedelta(seconds=1)
            text = "mốc mới"
        else:
            idx = int(mid[1:])
            ts = BASE_STAMP
            text = f"Từ khóa trùng giờ #{idx}" if idx in hit_indices else f"Tin nền #{idx}"
        _add_msg(db_session, conv, msg_id=mid, text=text, created_at=ts)
    db_session.commit()

    # Paginate search across equal timestamps with tiny scan_limit=7 and limit=2.
    found: list[str] = []
    cursor = None
    while True:
        payload = {"query": "tu khoa trung gio", "limit": 2, "scan_limit": 7}
        if cursor is not None:
            payload["cursor"] = cursor
        res = api_client.post(f"/api/chat/{conv.id}/messages/search", json=payload, headers=admin_headers)
        assert res.status_code == 200
        data = res.json()
        found.extend(m["id"] for m in data["messages"])
        if not data["has_more"]:
            assert data["next_cursor"] is None
            break
        cursor = data["next_cursor"]
        assert cursor
    expected_desc = [f"t{i:03d}" for i in sorted(hit_indices, reverse=True)]
    assert found == expected_desc

    # Around-ID on middle equal-timestamp message t032 with before_limit=5, after_limit=5.
    around_res = api_client.get(
        f"/api/chat/{conv.id}/messages/around/t032",
        params={"before_limit": 5, "after_limit": 5},
        headers=admin_headers,
    )
    assert around_res.status_code == 200
    assert around_res.headers.get("cache-control") == "no-store, private"
    around = around_res.json()
    assert around["ok"] is True
    assert around["around_message_id"] == "t032"
    assert around["has_older"] is True and around["has_more"] is True
    assert around["has_newer"] is True
    assert around["older_cursor"] == around["next_cursor"]
    assert around["newer_cursor"] == around["latest_cursor"]
    assert around["conversation"]["last_message_id"] is None
    around_ids = [m["id"] for m in around["messages"]]
    assert around_ids == [f"t{i:03d}" for i in range(27, 38)]

    # Continue backwards via standard /api/chat/{id}/messages?before=<older_cursor>.
    older_collected: list[str] = []
    before_cur = around["older_cursor"]
    while before_cur:
        page = api_client.get(
            f"/api/chat/{conv.id}/messages",
            params={"before": before_cur, "limit": 10},
            headers=admin_headers,
        ).json()
        older_collected = [m["id"] for m in page["messages"]] + older_collected
        before_cur = page["next_cursor"]

    # Continue forwards via standard /api/chat/{id}/messages?after=<newer_cursor>.
    newer_collected: list[str] = []
    after_cur = around["newer_cursor"]
    while after_cur:
        page = api_client.get(
            f"/api/chat/{conv.id}/messages",
            params={"after": after_cur, "limit": 10},
            headers=admin_headers,
        ).json()
        newer_collected.extend(m["id"] for m in page["messages"])
        after_cur = page["next_cursor"]

    assert older_collected + around_ids + newer_collected == all_ids

    # Around-ID on the newest message reports has_newer=False and populates last_message_id.
    tail_around = api_client.get(
        f"/api/chat/{conv.id}/messages/around/newer",
        params={"before_limit": 2, "after_limit": 2},
        headers=admin_headers,
    ).json()
    assert tail_around["has_newer"] is False
    assert tail_around["newer_cursor"] is None
    assert tail_around["conversation"]["last_message_id"] == "newer"
    assert [m["id"] for m in tail_around["messages"]] == ["t063", "t064", "newer"]


def test_p04_acl_masking_denied_files_recalled_edited_and_permission_changes(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_account_and_conv(db_session, "acl")
    _add_msg(
        db_session, conv, msg_id="m_phone",
        text="Liên hệ khách hàng số 0901234567 gấp nhé",
        created_at=BASE_STAMP + timedelta(seconds=1),
        content_kind="FILE",
        caption_text="Gửi bảng giá cho 0901234567",
        metadata={
            "attachments": [{
                "kind": "FILE",
                "url": "/api/media/files/doc_phone_1",
                "file_name": "hoa_don_0901234567.pdf",
            }],
            "media_metadata": {"file_name": "hoa_don_0901234567.pdf"},
        },
    )
    _add_msg(
        db_session, conv, msg_id="m_file",
        text="Gửi anh tài liệu",
        created_at=BASE_STAMP + timedelta(seconds=2),
        content_kind="FILE",
        caption_text="File đính kèm",
        metadata={
            "attachments": [{
                "kind": "FILE",
                "url": "/api/media/files/doc_tp_2",
                "file_name": "Báo_giá_điện_thoại_ThinkPad.pdf",
            }],
            "media_metadata": {"file_name": "Hợp_đồng_đặt_cọc.docx"},
        },
    )
    _add_msg(
        db_session, conv, msg_id="m_md_file",
        text="Xem file [Tệp đính kèm: bi_mat_khach.pdf](/api/media/files/secret123)",
        created_at=BASE_STAMP + timedelta(seconds=3),
    )
    _add_msg(
        db_session, conv, msg_id="m_edited",
        text="Giá mới đã cập nhật 14tr5",
        created_at=BASE_STAMP + timedelta(seconds=4),
        metadata={"is_edited": True, "edited_at": 1735000001000, "previous_text": "Giá cũ bí mật 12tr"},
    )
    _add_msg(
        db_session, conv, msg_id="m_recalled_flag",
        text="Nội dung mật trước khi thu hồi",
        created_at=BASE_STAMP + timedelta(seconds=5),
        content_kind="FILE",
        caption_text="Caption mật trước khi thu hồi",
        metadata={
            "is_recalled": True,
            "recalled_at": 1735000002000,
            "attachments": [{"kind": "FILE", "url": "/api/media/files/rec1", "file_name": "recalled_secret.pdf"}],
        },
    )
    _add_msg(
        db_session, conv, msg_id="m_recalled_kind",
        text="Vẫn còn chữ cũ trong DB",
        created_at=BASE_STAMP + timedelta(seconds=6),
        content_kind="RECALLED",
    )
    _add_msg(
        db_session, conv, msg_id="m_vanished",
        text="Tin biến mất bí mật",
        created_at=BASE_STAMP + timedelta(seconds=7),
        metadata={"vanished": True},
    )
    db_session.commit()

    user, session, token = create_desk_user(
        db_session,
        username="p04_sale_acl",
        display_name="Sale ACL",
        role="SALE",
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": False, "view_phone": False, "ai": False},
    )
    assert session and token
    bearer = {"Authorization": f"Bearer {token}"}

    def do_search(q: str):
        return api_client.post(
            f"/api/chat/{conv.id}/messages/search",
            json={"query": q, "limit": 20, "scan_limit": 100},
            headers=bearer,
        )

    # 1. Hidden phone numbers and redaction placeholders NEVER match.
    for blocked_q in ("0901234567", "0901234", "sdt da an", "[SĐT đã ẩn]"):
        r = do_search(blocked_q)
        assert r.status_code == 200
        assert r.json()["messages"] == [] and r.json()["match_count"] == 0

    # 2. Denied attachments and redaction placeholders NEVER match.
    for denied_q in ("bao_gia_dien_thoai", "thinkpad", "hop_dong", "bi_mat_khach", "bi gioi han quyen"):
        r = do_search(denied_q)
        assert r.status_code == 200
        assert r.json()["messages"] == [] and r.json()["match_count"] == 0

    # 3. Recalled / vanished content NEVER matches (even old text, filenames, or "thu hoi").
    for recalled_q in ("noi dung mat", "recalled_secret", "chu cu trong db", "bien mat", "thu hoi"):
        r = do_search(recalled_q)
        assert r.status_code == 200
        assert r.json()["messages"] == [] and r.json()["match_count"] == 0

    # 4. Edited message matches ONLY current edited text, never old raw metadata text.
    assert do_search("gia cu bi mat").json()["messages"] == []
    edited_res = do_search("gia moi da cap nhat").json()
    assert [m["id"] for m in edited_res["messages"]] == ["m_edited"]
    assert edited_res["messages"][0]["is_edited"] is True

    # 5. Non-phone visible text in m_phone still matches, and returns masked text + denied attachments.
    phone_text_hit = do_search("lien he khach hang").json()
    assert [m["id"] for m in phone_text_hit["messages"]] == ["m_phone"]
    hit_row = phone_text_hit["messages"][0]
    assert "0901234567" not in json.dumps(hit_row)
    assert "[SĐT đã ẩn]" in hit_row["content_text"]
    assert hit_row["attachments"][0]["access_denied"] is True

    # 6. Around-ID on recalled message never leaks stale content or attachments.
    rec_around = api_client.get(
        f"/api/chat/{conv.id}/messages/around/m_recalled_flag",
        params={"before_limit": 0, "after_limit": 0},
        headers=bearer,
    )
    assert rec_around.status_code == 200
    rec_row = rec_around.json()["messages"][0]
    assert rec_row["is_recalled"] is True
    assert rec_row["content_text"] == "[Tin nhắn đã thu hồi]"
    assert rec_row["caption_text"] == ""
    assert rec_row["media_urls"] == [] and rec_row["attachments"] == []
    assert "recalled_secret" not in rec_around.text

    # 7. Permission upgrade mid-session: grant read_attachments=True (still view_phone=False).
    update_desk_user_policy(
        db_session,
        user.id,
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": True, "view_phone": False, "ai": False},
    )
    assert [m["id"] for m in do_search("bao_gia_dien_thoai").json()["messages"]] == ["m_file"]
    assert [m["id"] for m in do_search("hop_dong_dat_coc").json()["messages"]] == ["m_file"]
    assert [m["id"] for m in do_search("bi_mat_khach").json()["messages"]] == ["m_md_file"]
    # Phone inside filename STILL must not match and must be masked in response!
    assert do_search("0901234567").json()["messages"] == []
    fn_hit = do_search("hoa_don").json()
    assert [m["id"] for m in fn_hit["messages"]] == ["m_phone"]
    assert "0901234567" not in json.dumps(fn_hit["messages"][0])
    assert "[SĐT đã ẩn]" in fn_hit["messages"][0]["attachments"][0]["file_name"]

    # 8. Grant view_phone=True mid-session -> phone search now works immediately.
    update_desk_user_policy(
        db_session,
        user.id,
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": True, "view_phone": True, "ai": False},
    )
    assert [m["id"] for m in do_search("0901234567").json()["messages"]] == ["m_phone"]

    # 9. Revoke read_attachments and view mid-session -> immediately enforced on next request.
    update_desk_user_policy(
        db_session,
        user.id,
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": False, "send": False, "read_attachments": False, "view_phone": False, "ai": False},
    )
    r_denied_search = do_search("gia moi")
    assert r_denied_search.status_code == 403
    assert r_denied_search.json()["detail"] == "PERMISSION_DENIED:view"
    r_denied_around = api_client.get(
        f"/api/chat/{conv.id}/messages/around/m_edited",
        headers=bearer,
    )
    assert r_denied_around.status_code == 403
    assert r_denied_around.json()["detail"] == "PERMISSION_DENIED:view"


def test_p04_scope_isolation_wrong_conversation_and_changed_account_policy(
    api_client, admin_headers, db_session,
):
    acc_a, conv_a = _seed_account_and_conv(db_session, "iso_a")
    acc_b, conv_b = _seed_account_and_conv(db_session, "iso_b")
    _add_msg(db_session, conv_a, msg_id="ma_1", text="Tin hợp lệ nick A", created_at=BASE_STAMP)
    _add_msg(db_session, conv_b, msg_id="mb_1", text="Tin hợp lệ nick B bí mật", created_at=BASE_STAMP)
    # Corrupted cross-account row sharing conv_a's conversation_id: must never be scanned, matched, or returned.
    _add_msg(
        db_session, conv_a, msg_id="m_corrupt_b_in_a",
        text="tu_khoa_doc_quyen_khong_duoc_lo",
        created_at=BASE_STAMP + timedelta(seconds=1),
        account_id=acc_b.id,
    )
    db_session.commit()

    user, session, token = create_desk_user(
        db_session,
        username="p04_sale_iso",
        display_name="Sale Iso",
        role="SALE",
        allowed_account_ids=[acc_a.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": True, "view_phone": True, "ai": False},
    )
    assert session and token
    bearer = {"Authorization": f"Bearer {token}"}

    # Corrupted row never matches AND is not even counted in scanned_count.
    r_corrupt = api_client.post(
        f"/api/chat/{conv_a.id}/messages/search",
        json={"query": "tu_khoa_doc_quyen", "limit": 10, "scan_limit": 50},
        headers=bearer,
    )
    assert r_corrupt.status_code == 200
    assert r_corrupt.json()["messages"] == []
    assert r_corrupt.json()["match_count"] == 0
    assert r_corrupt.json()["scanned_count"] == 1  # only ma_1, NOT m_corrupt_b_in_a

    # Around-ID rejects corrupted cross-account row and wrong-conversation message with 404.
    for bad_mid in ("m_corrupt_b_in_a", "mb_1", "missing_msg_id"):
        r_bad = api_client.get(f"/api/chat/{conv_a.id}/messages/around/{bad_mid}", headers=bearer)
        assert r_bad.status_code == 404

    # Unauthorized or nonexistent conversation returns 403 ACCOUNT_FORBIDDEN (never leaks existence).
    for denied_conv in (conv_b.id, "conv_does_not_exist"):
        r_s = api_client.post(
            f"/api/chat/{denied_conv}/messages/search",
            json={"query": "nick"},
            headers=bearer,
        )
        assert r_s.status_code == 403 and r_s.json()["detail"] == "ACCOUNT_FORBIDDEN"
        r_a = api_client.get(f"/api/chat/{denied_conv}/messages/around/mb_1", headers=bearer)
        assert r_a.status_code == 403 and r_a.json()["detail"] == "ACCOUNT_FORBIDDEN"

    # Capture a valid cursor from conv_a before switching account policy.
    cur_a = api_client.get(f"/api/chat/{conv_a.id}/messages", headers=bearer).json()["latest_cursor"]
    assert cur_a

    # Switch allowed_account_ids from A to B mid-session -> immediately enforced!
    update_desk_user_policy(db_session, user.id, allowed_account_ids=[acc_b.id], explicit_account_scope=True)
    assert api_client.post(
        f"/api/chat/{conv_a.id}/messages/search", json={"query": "nick"}, headers=bearer,
    ).status_code == 403
    assert api_client.get(
        f"/api/chat/{conv_a.id}/messages/around/ma_1", headers=bearer,
    ).status_code == 403
    # Using conv_a's cursor against conv_b is rejected with 400.
    r_wrong_cur = api_client.post(
        f"/api/chat/{conv_b.id}/messages/search",
        json={"query": "nick", "cursor": cur_a},
        headers=bearer,
    )
    assert r_wrong_cur.status_code == 400
    # Valid search on conv_b succeeds.
    r_b = api_client.post(
        f"/api/chat/{conv_b.id}/messages/search",
        json={"query": "nick B"},
        headers=bearer,
    )
    assert r_b.status_code == 200
    assert [m["id"] for m in r_b.json()["messages"]] == ["mb_1"]


def test_p04_auth_csrf_malformed_inputs_and_zero_state_mutation(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_account_and_conv(db_session, "auth")
    _add_msg(db_session, conv, msg_id="m_ok", text="Kiểm tra bảo mật CSRF", created_at=BASE_STAMP)
    db_session.commit()

    user, session, _token = create_desk_user(
        db_session,
        username="p04_sale_cookie",
        display_name="Sale Cookie",
        role="SALE",
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": True, "view_phone": True, "ai": False},
    )
    assert session is not None

    # 1. Unauthenticated requests fail closed with 401.
    assert api_client.post(f"/api/chat/{conv.id}/messages/search", json={"query": "CSRF"}).status_code == 401
    assert api_client.get(f"/api/chat/{conv.id}/messages/around/m_ok").status_code == 401

    # 2. Cross-origin Origin header blocked even with admin token.
    assert api_client.post(
        f"/api/chat/{conv.id}/messages/search",
        json={"query": "CSRF"},
        headers={**admin_headers, "Origin": "https://evil.example"},
    ).status_code == 403

    # 3. Sale session cookie requires valid CSRF cookie + matching X-CSRF-Token header for POST search.
    sale_cookie = issue_sale_session_cookie_value(session.id, settings.admin_api_token)
    csrf_tok = issue_csrf_token(settings.admin_api_token)
    api_client.cookies.set(SALE_SESSION_COOKIE_NAME, sale_cookie)

    r_no_csrf = api_client.post(f"/api/chat/{conv.id}/messages/search", json={"query": "CSRF"})
    assert r_no_csrf.status_code == 403
    assert r_no_csrf.json()["detail"] == "CSRF_TOKEN_INVALID_OR_MISSING"

    api_client.cookies.set(CSRF_COOKIE_NAME, csrf_tok)
    r_bad_csrf = api_client.post(
        f"/api/chat/{conv.id}/messages/search",
        json={"query": "CSRF"},
        headers={"X-CSRF-Token": "wrong.token"},
    )
    assert r_bad_csrf.status_code == 403

    r_good = api_client.post(
        f"/api/chat/{conv.id}/messages/search",
        json={"query": "CSRF"},
        headers={"X-CSRF-Token": csrf_tok},
    )
    assert r_good.status_code == 200
    assert r_good.headers.get("cache-control") == "no-store, private"
    assert [m["id"] for m in r_good.json()["messages"]] == ["m_ok"]

    # 4. Malformed inputs rejected cleanly (400/422).
    bad_payloads = [
        {"query": ""},
        {"query": "   "},
        {"query": "a" * 201},
        {"query": "CSRF", "extra_field": "nope"},
        {"query": "CSRF", "limit": 0},
        {"query": "CSRF", "limit": 51},
        {"query": "CSRF", "scan_limit": 0},
        {"query": "CSRF", "scan_limit": 1001},
        {"query": "CSRF", "cursor": ""},
        {"query": "CSRF", "cursor": "not-valid-base64!!!"},
    ]
    for payload in bad_payloads:
        r_bad = api_client.post(
            f"/api/chat/{conv.id}/messages/search",
            json=payload,
            headers={"X-CSRF-Token": csrf_tok},
        )
        assert r_bad.status_code in (400, 422), f"Expected 400/422 for {payload}, got {r_bad.status_code}"

    assert api_client.get(
        f"/api/chat/{conv.id}/messages/around/m_ok",
        params={"before_limit": 101},
    ).status_code == 422
    assert api_client.get(
        f"/api/chat/{conv.id}/messages/around/m_ok",
        params={"after_limit": -1},
    ).status_code == 422
    assert api_client.get(
        f"/api/chat/{conv.id}/messages/around/{'x' * 65}",
    ).status_code == 400

    # 5. Verify zero state mutation: no read markers, no tasks, no sync events, no message changes.
    sync_before = db_session.scalar(select(func.count()).select_from(DeskSyncEvent))
    task_before = db_session.scalar(select(func.count()).select_from(Task))
    msg_before = db_session.scalar(select(func.count()).select_from(Message))

    assert api_client.post(
        f"/api/chat/{conv.id}/messages/search",
        json={"query": "CSRF"},
        headers={"X-CSRF-Token": csrf_tok},
    ).status_code == 200
    assert api_client.get(f"/api/chat/{conv.id}/messages/around/m_ok").status_code == 200

    db_session.expire_all()
    ist = db_session.get(ConversationInboxState, conv.id)
    assert ist is not None and ist.is_unread is True and ist.unread_count == 5 and ist.last_read_at is None
    assert db_session.scalars(select(StaffRead).where(StaffRead.user_id == user.id)).all() == []
    assert db_session.scalar(select(func.count()).select_from(Task)) == task_before == 0
    assert db_session.scalar(select(func.count()).select_from(DeskSyncEvent)) == sync_before
    assert db_session.scalar(select(func.count()).select_from(Message)) == msg_before


def test_p04_recalled_aliases_suppress_p1_and_parent_quotes_across_get_around_and_search(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_account_and_conv(db_session, "recall_all")
    t0 = BASE_STAMP

    # Non-recalled parent control with image thumbnail, avatar, mention, and media_metadata.
    _add_msg(
        db_session, conv, msg_id="m_ctrl_parent",
        text="Tin gốc bình thường có ảnh",
        created_at=t0,
        content_kind="IMAGE",
        sender_name="Anh Minh",
        media_urls=["/api/media/files/ctrl_img_1"],
        metadata={
            "sender_avatar_url": "https://s120-ava-talk.zadn.vn/avatar_ctrl.jpg",
            "media_metadata": {"thumbnail_url": "/api/media/files/ctrl_thumb_1", "file_name": "ctrl_photo.jpg"},
            "mentions": [{"uid": "u_ctrl", "display_name": "ControlUser"}],
        },
    )
    # Non-recalled child replying to non-recalled parent (control).
    _add_msg(
        db_session, conv, msg_id="m_ctrl_child",
        text="Trả lời tin bình thường control_hit",
        created_at=t0 + timedelta(seconds=1),
        sender_name="Chị Hoa",
        metadata={"reply_to_id": "ext_m_ctrl_parent"},
    )
    # Non-recalled child with normal unresolved fallback preview (control).
    _add_msg(
        db_session, conv, msg_id="m_ctrl_fallback",
        text="Trả lời fallback bình thường fallback_ctrl_hit",
        created_at=t0 + timedelta(seconds=2),
        metadata={
            "reply_to_id": "ext_missing_normal",
            "reply_to_preview": {"sender_name": "Anh Hải", "content_text": "Đoạn trích dẫn hợp lệ"},
        },
    )

    # All recall variants/aliases with sensitive P1 fields, avatar, media, mentions, and reply_to_preview.
    recall_cases = [
        ("m_rec_kind", "RECALLED", {}),
        ("m_rec_vanished", "FILE", {"vanished": True}),
        ("m_rec_recalled", "FILE", {"recalled": True}),
        ("m_rec_camel", "FILE", {"isRecalled": True}),
        ("m_rec_is_undo", "FILE", {"is_undo": True}),
        ("m_rec_undone", "FILE", {"undone": True}),
        ("m_rec_msgtype_undo", "FILE", {"msgType": "chat.undo"}),
        ("m_rec_msgtype_recall", "FILE", {"msg_type": "recall"}),
        ("m_rec_ts_recalled_at", "FILE", {"recalled_at": 1735000010000}),
        ("m_rec_ts_recalledAt", "FILE", {"recalledAt": 1735000011000}),
        ("m_rec_ts_undone_at", "FILE", {"undone_at": 1735000012000}),
        ("m_rec_ts_vanished_at", "FILE", {"vanished_at": 1735000013000}),
    ]
    for idx, (mid, kind, flag_meta) in enumerate(recall_cases, start=10):
        _add_msg(
            db_session, conv, msg_id=mid,
            text=f"SecretOldText_{mid}",
            created_at=t0 + timedelta(seconds=idx),
            content_kind=kind,
            caption_text=f"SecretOldCaption_{mid}",
            sender_name=f"RecalledSender_{mid}",
            media_urls=[f"/api/media/files/img_{mid}"],
            metadata={
                **flag_meta,
                "sender_avatar_url": f"https://s120-ava-talk.zadn.vn/av_{mid}.jpg",
                "attachments": [{"kind": "FILE", "url": f"/api/media/files/f_{mid}", "file_name": f"secret_{mid}.pdf"}],
                "media_metadata": {
                    "thumbnail_url": f"/api/media/files/th_{mid}",
                    "file_name": f"secret_{mid}.pdf",
                },
                "mentions": [{"uid": f"u_{mid}", "display_name": f"SecretMention_{mid}"}],
                "reply_to_id": "ext_m_ctrl_parent",
                "reply_to_preview": {"sender_name": "Anh Minh", "content_text": f"SecretPreview_{mid}"},
            },
        )

    # Non-recalled children quoting recalled parents (various non-canonical recall forms).
    quoted_recalled_children = [
        ("m_child_of_kind", "ext_m_rec_kind"),
        ("m_child_of_vanished", "ext_m_rec_vanished"),
        ("m_child_of_undo", "ext_m_rec_is_undo"),
        ("m_child_of_msgtype", "ext_m_rec_msgtype_undo"),
        ("m_child_of_undone_ts", "ext_m_rec_ts_undone_at"),
    ]
    for idx, (cid, parent_ext) in enumerate(quoted_recalled_children, start=40):
        _add_msg(
            db_session, conv, msg_id=cid,
            text=f"ChildNormalText_{cid} parent_quote_probe",
            created_at=t0 + timedelta(seconds=idx),
            metadata={"reply_to_id": parent_ext},
        )

    # Non-recalled child with unresolved parent marked reply_to_recalled / reply_to_vanished:
    # must NOT be mistaken for a recalled child, and must suppress reply_to_preview fallback!
    _add_msg(
        db_session, conv, msg_id="m_child_unresolved_rec_parent",
        text="ChildStillVisible_unresolved_probe",
        created_at=t0 + timedelta(seconds=60),
        metadata={
            "reply_to_id": "ext_missing_recalled_parent",
            "reply_to_recalled": True,
            "reply_to_preview": {"sender_name": "HiddenParent", "content_text": "LeakedFallbackPreview"},
        },
    )
    _add_msg(
        db_session, conv, msg_id="m_child_unresolved_van_parent",
        text="ChildStillVisible_vanished_probe",
        created_at=t0 + timedelta(seconds=61),
        metadata={
            "reply_to_id": "ext_missing_vanished_parent",
            "reply_to_vanished": True,
            "reply_to_preview": {"sender_name": "HiddenParent2", "content_text": "LeakedVanishedPreview"},
        },
    )
    db_session.commit()

    # Create a restricted Sale user alongside permitted admin_headers.
    _u, _s, restricted_tok = create_desk_user(
        db_session,
        username="p04_sale_rec_restricted",
        display_name="Sale Restricted",
        role="SALE",
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": False, "view_phone": False, "ai": False},
    )
    assert restricted_tok
    restricted_headers = {"Authorization": f"Bearer {restricted_tok}"}

    for is_permitted, hdrs in ((True, admin_headers), (False, restricted_headers)):
        # 1. GET /api/chat/{conv.id}/messages
        get_resp = api_client.get(f"/api/chat/{conv.id}/messages", params={"limit": 100}, headers=hdrs)
        assert get_resp.status_code == 200
        by_id = {m["id"]: m for m in get_resp.json()["messages"]}

        # Every recalled alias suppresses sensitive fields on GET and around-ID.
        for mid, _kind, _flag_meta in recall_cases:
            around_resp = api_client.get(
                f"/api/chat/{conv.id}/messages/around/{mid}",
                params={"before_limit": 0, "after_limit": 0},
                headers=hdrs,
            )
            assert around_resp.status_code == 200
            for row in (by_id[mid], around_resp.json()["messages"][0]):
                assert row.get("is_recalled") is True, f"{mid} missing is_recalled"
                assert row["content_text"] == "[Tin nhắn đã thu hồi]"
                assert row["caption_text"] == ""
                assert row["media_urls"] == []
                assert row["attachments"] == []
                assert row["call_metadata"] is None
                assert row["reply_to"] is None
                for forbidden in ("media_metadata", "mentions", "sender_avatar_url"):
                    assert forbidden not in row, f"{mid} leaked {forbidden}"
                dumped = json.dumps(row)
                for secret in (
                    f"SecretOldText_{mid}",
                    f"SecretOldCaption_{mid}",
                    f"secret_{mid}.pdf",
                    f"th_{mid}",
                    f"av_{mid}.jpg",
                    f"SecretMention_{mid}",
                    f"SecretPreview_{mid}",
                ):
                    assert secret not in dumped, f"{mid} leaked {secret}"

            # Recalled rows never match search by text, filename, or sender name.
            for q in (f"SecretOldText_{mid}", f"secret_{mid}", f"RecalledSender_{mid}"):
                s_res = api_client.post(
                    f"/api/chat/{conv.id}/messages/search",
                    json={"query": q, "limit": 20, "scan_limit": 200},
                    headers=hdrs,
                )
                assert s_res.status_code == 200
                assert s_res.json()["messages"] == []

        # 2. Children quoting recalled parents: child is NOT recalled, parent quote has no old text/thumb.
        search_children = api_client.post(
            f"/api/chat/{conv.id}/messages/search",
            json={"query": "parent_quote_probe", "limit": 20, "scan_limit": 200},
            headers=hdrs,
        )
        assert search_children.status_code == 200
        search_children_by_id = {m["id"]: m for m in search_children.json()["messages"]}
        assert set(search_children_by_id.keys()) == {cid for cid, _ in quoted_recalled_children}

        for cid, _parent_ext in quoted_recalled_children:
            around_c = api_client.get(
                f"/api/chat/{conv.id}/messages/around/{cid}",
                params={"before_limit": 0, "after_limit": 0},
                headers=hdrs,
            ).json()["messages"][0]
            for row in (by_id[cid], around_c, search_children_by_id[cid]):
                assert "is_recalled" not in row
                assert row["content_text"] == f"ChildNormalText_{cid} parent_quote_probe"
                rt = row["reply_to"]
                assert isinstance(rt, dict)
                assert rt.get("is_recalled") is True
                assert rt["content_text"] == "[Tin nhắn đã thu hồi]"
                assert "thumbnail_url" not in rt
                assert "SecretOldText_" not in json.dumps(rt)

        # 3. Unresolved recalled parent fallback: child NOT recalled, fallback preview suppressed.
        for cid, probe, leaked in (
            ("m_child_unresolved_rec_parent", "ChildStillVisible_unresolved_probe", "LeakedFallbackPreview"),
            ("m_child_unresolved_van_parent", "ChildStillVisible_vanished_probe", "LeakedVanishedPreview"),
        ):
            s_u = api_client.post(
                f"/api/chat/{conv.id}/messages/search",
                json={"query": probe, "limit": 10, "scan_limit": 200},
                headers=hdrs,
            )
            assert s_u.status_code == 200
            assert [m["id"] for m in s_u.json()["messages"]] == [cid]
            around_u = api_client.get(
                f"/api/chat/{conv.id}/messages/around/{cid}",
                params={"before_limit": 0, "after_limit": 0},
                headers=hdrs,
            ).json()["messages"][0]
            for row in (by_id[cid], around_u, s_u.json()["messages"][0]):
                assert "is_recalled" not in row
                assert row["content_text"] == probe
                assert isinstance(row["reply_to"], str)  # scalar ref only, no leaked preview dict
                assert leaked not in json.dumps(row)

        # 4. Non-recalled controls stay intact.
        ctrl_p = by_id["m_ctrl_parent"]
        ctrl_c = by_id["m_ctrl_child"]
        ctrl_f = by_id["m_ctrl_fallback"]
        assert "is_recalled" not in ctrl_p and "is_recalled" not in ctrl_c and "is_recalled" not in ctrl_f
        assert ctrl_c["reply_to"]["content_text"] == "Tin gốc bình thường có ảnh"
        assert ctrl_f["reply_to"] == {
            "sender_name": "Anh Hải",
            "content_text": "Đoạn trích dẫn hợp lệ",
            "content_kind": "TEXT",
            "preview_only": True,
        }
        if is_permitted:
            assert ctrl_p["sender_avatar_url"] == "https://s120-ava-talk.zadn.vn/avatar_ctrl.jpg"
            assert ctrl_p["media_metadata"]["file_name"] == "ctrl_photo.jpg"
            assert ctrl_p["mentions"] == [{"uid": "u_ctrl", "display_name": "ControlUser"}]
            assert ctrl_c["reply_to"]["thumbnail_url"] == "/api/media/files/ctrl_thumb_1"
        else:
            assert "sender_avatar_url" not in ctrl_p
            assert "thumbnail_url" not in ctrl_c["reply_to"]


def test_p04_vietnamese_sender_search_uses_visible_acl_masked_name(
    api_client, admin_headers, db_session,
):
    acc, conv = _seed_account_and_conv(db_session, "sender_acl")
    _add_msg(
        db_session, conv, msg_id="m_sender_vn",
        text="Em gửi cấu hình máy ạ",
        created_at=BASE_STAMP + timedelta(seconds=1),
        sender_name="Trần Minh Khôi",
    )
    _add_msg(
        db_session, conv, msg_id="m_sender_phone",
        text="Em gọi lại cho shop sau",
        created_at=BASE_STAMP + timedelta(seconds=2),
        sender_name="Nguyễn Lan 0901234567",
    )
    _add_msg(
        db_session, conv, msg_id="m_sender_recalled",
        text="Tin đã thu hồi",
        created_at=BASE_STAMP + timedelta(seconds=3),
        sender_name="Phạm Quốc Bảo",
        metadata={"is_undo": True},
    )
    db_session.commit()

    user, _session, tok = create_desk_user(
        db_session,
        username="p04_sale_sender",
        display_name="Sale Sender",
        role="SALE",
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": False, "view_phone": False, "ai": False},
    )
    assert tok
    bearer = {"Authorization": f"Bearer {tok}"}

    def search_ids(q: str) -> tuple[list[str], list[dict]]:
        r = api_client.post(
            f"/api/chat/{conv.id}/messages/search",
            json={"query": q, "limit": 20, "scan_limit": 100},
            headers=bearer,
        )
        assert r.status_code == 200
        msgs = r.json()["messages"]
        return [m["id"] for m in msgs], msgs

    # Accent-insensitive Vietnamese sender search works on visible sender name.
    assert search_ids("tran minh khoi")[0] == ["m_sender_vn"]
    assert search_ids("MINH KHÔI")[0] == ["m_sender_vn"]

    # Masked sender matches visible name part and masks phone in response; hidden digits & placeholder never match.
    lan_ids, lan_msgs = search_ids("nguyen lan")
    assert lan_ids == ["m_sender_phone"]
    assert lan_msgs[0]["sender_name"] == "Nguyễn Lan [SĐT đã ẩn]"
    assert "0901234567" not in json.dumps(lan_msgs[0])
    assert search_ids("0901234567")[0] == []
    assert search_ids("sdt da an")[0] == []
    assert search_ids("[SĐT đã ẩn]")[0] == []

    # Recalled row never matches even by sender name.
    assert search_ids("pham quoc bao")[0] == []

    # Grant view_phone=True mid-session -> phone inside visible sender name becomes searchable.
    update_desk_user_policy(
        db_session,
        user.id,
        allowed_account_ids=[acc.id],
        explicit_account_scope=True,
        permissions={"view": True, "send": False, "read_attachments": False, "view_phone": True, "ai": False},
    )
    phone_ids, phone_msgs = search_ids("0901234567")
    assert phone_ids == ["m_sender_phone"]
    assert phone_msgs[0]["sender_name"] == "Nguyễn Lan 0901234567"
    assert search_ids("pham quoc bao")[0] == []


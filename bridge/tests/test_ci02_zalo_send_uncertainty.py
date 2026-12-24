"""Outbound ambiguity must not trigger a second send through another transport."""
from types import SimpleNamespace

import pytest

from app.config import settings
from app.connectors import zalo_mcp


@pytest.mark.parametrize("live_result", [
    "timeout", {"ok": False, "uncertain": True}, {"ok": True},
    {"ok": True, "data": {"msgId": True}},
    {"ok": True, "data": {"msgId": ["bad"]}},
    {"ok": True, "data": {"msgId": {"bad": "id"}}},
    {"ok": True, "data": {"uncertain": True, "msgId": "possibly-sent"}},
])
def test_ambiguous_live_text_send_never_falls_back_to_cli(db_session, monkeypatch, live_result):
    calls = []
    connection = SimpleNamespace(
        id="ci02-zalo",
        home_dir="unused-mocked-home",
        perm_level="full",
        account_id="acc_sale_1",
        status="CONNECTED",
    )
    monkeypatch.setattr(zalo_mcp, "_resolve_zalo_conn", lambda *args: (connection, None))
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")

    def live_send(**kwargs):
        calls.append("live_send")
        if live_result == "timeout":
            raise TimeoutError("reply lost after remote send")
        return live_result

    def cli_send(*args, **kwargs):
        calls.append("cli_send")
        return True, {"message_id": "duplicate-send"}, None

    monkeypatch.setattr(zalo_mcp.zalo_live_pool, "send_message_live", live_send)
    monkeypatch.setattr(zalo_mcp, "run_zalo_cli_command", cli_send)
    result = zalo_mcp.zalo_send_message(db_session, thread_id="customer", message="review fixture only")
    assert calls == ["live_send"], "Ambiguous live attempt was repeated through CLI"
    assert result.get("ok") is False and result.get("uncertain") is True


def test_live_text_send_succeeds_exactly_once_and_confirms_ledger(db_session, monkeypatch):
    from app.connectors import zalo_sent_ledger

    zalo_sent_ledger.clear()
    calls = []
    connection = SimpleNamespace(
        id="ci02-zalo-ok",
        home_dir="unused-mocked-home",
        perm_level="full",
        account_id="acc_sale_1",
        status="CONNECTED",
    )
    monkeypatch.setattr(zalo_mcp, "_resolve_zalo_conn", lambda *args: (connection, None))
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")

    def live_send(**kwargs):
        calls.append("live_send")
        return {"ok": True, "data": {"msgId": "zl_live_confirmed_1"}}

    def cli_send(*args, **kwargs):
        calls.append("cli_send")
        return True, {"msgId": "should-not-run"}, ""

    monkeypatch.setattr(zalo_mcp.zalo_live_pool, "send_message_live", live_send)
    monkeypatch.setattr(zalo_mcp, "run_zalo_cli_command", cli_send)

    result = zalo_mcp.zalo_send_message(db_session, thread_id="cust_ok", message="May san kho", connection_id="ci02-zalo-ok")
    assert calls == ["live_send"]
    assert result["ok"] is True
    assert result["message_id"] == "zl_live_confirmed_1"
    hit = zalo_sent_ledger.take("ci02-zalo-ok", "cust_ok", message_id="zl_live_confirmed_1")
    assert hit is not None


def test_live_text_ambiguous_keeps_ledger_and_hides_message_and_secret(db_session, monkeypatch):
    from app.connectors import zalo_sent_ledger

    zalo_sent_ledger.clear()
    connection = SimpleNamespace(
        id="ci02-zalo-sec",
        home_dir="unused-mocked-home",
        perm_level="full",
        account_id="acc_sale_1",
        status="CONNECTED",
    )
    monkeypatch.setattr(zalo_mcp, "_resolve_zalo_conn", lambda *args: (connection, None))
    monkeypatch.setattr(settings, "ai_provider_mode", "direct_9router")

    def live_send(**kwargs):
        raise TimeoutError("secret_bearer_xyz while sending private customer content")

    monkeypatch.setattr(zalo_mcp.zalo_live_pool, "send_message_live", live_send)
    result = zalo_mcp.zalo_send_message(
        db_session,
        thread_id="cust_sec",
        message="So dien thoai rieng 0909123456",
        connection_id="ci02-zalo-sec",
    )
    assert result["ok"] is False
    assert result["uncertain"] is True
    err_text = str(result.get("error") or "")
    assert err_text == "ZALO_LIVE_SEND_TIMEOUT"
    assert "secret_bearer_xyz" not in err_text
    assert "0909123456" not in err_text
    assert zalo_sent_ledger.pending_count() == 1
    zalo_sent_ledger.clear()


def test_cli_text_timeout_unconfirmed_vs_definite_failure_ledger(db_session, monkeypatch):
    import subprocess

    from app.connectors import zalo_sent_ledger

    connection = SimpleNamespace(
        id="ci02-zalo-cli",
        home_dir="unused-mocked-home",
        perm_level="full",
        account_id="acc_sale_1",
        status="CONNECTED",
    )
    monkeypatch.setattr(zalo_mcp, "_resolve_zalo_conn", lambda *args: (connection, None))
    monkeypatch.setattr(settings, "ai_provider_mode", "heuristic_fallback")

    # 1. CLI timeout message -> uncertain=True, ledger kept
    zalo_sent_ledger.clear()
    monkeypatch.setattr(
        zalo_mcp,
        "run_zalo_cli_command",
        lambda *args, **kwargs: (False, None, "Lệnh javis-zalo quá 45 giây chưa xong."),
    )
    res_to = zalo_mcp.zalo_send_message(db_session, thread_id="cust_cli", message="Tin timeout CLI")
    assert res_to["ok"] is False and res_to["uncertain"] is True
    assert res_to["error"] == "ZALO_CLI_SEND_TIMEOUT"
    assert zalo_sent_ledger.pending_count() == 1

    # 2. Raised TimeoutExpired -> uncertain=True, ledger kept
    zalo_sent_ledger.clear()

    def _raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="javis-zalo", timeout=45)

    monkeypatch.setattr(zalo_mcp, "run_zalo_cli_command", _raise_timeout)
    res_exc = zalo_mcp.zalo_send_message(db_session, thread_id="cust_cli", message="Tin raise timeout")
    assert res_exc["ok"] is False and res_exc["uncertain"] is True
    assert res_exc["error"] == "ZALO_CLI_SEND_TIMEOUT"
    assert zalo_sent_ledger.pending_count() == 1

    # 3. CLI ok=True without message ID -> uncertain=True (never fake success), ledger kept
    zalo_sent_ledger.clear()
    monkeypatch.setattr(zalo_mcp, "run_zalo_cli_command", lambda *args, **kwargs: (True, {"ok": True}, ""))
    res_noid = zalo_mcp.zalo_send_message(db_session, thread_id="cust_cli", message="Tin thieu ID")
    assert res_noid["ok"] is False and res_noid["uncertain"] is True
    assert res_noid["error"] == "ZALO_CLI_SEND_UNCONFIRMED"
    assert zalo_sent_ledger.pending_count() == 1

    # 4. Definite rejection -> uncertain=False, ledger forgotten
    zalo_sent_ledger.clear()
    monkeypatch.setattr(
        zalo_mcp,
        "run_zalo_cli_command",
        lambda *args, **kwargs: (False, None, "Zalo từ chối thao tác: invalid thread"),
    )
    res_rej = zalo_mcp.zalo_send_message(db_session, thread_id="cust_cli", message="Tin bi tu choi")
    assert res_rej["ok"] is False and res_rej["uncertain"] is False
    assert zalo_sent_ledger.pending_count() == 0


@pytest.mark.parametrize(
    ("cli_outcome", "expected_uncertain", "expected_ledger"),
    [
        ("timeout_msg", True, 1),
        ("raise_timeout", True, 1),
        ("unconfirmed_ok", True, 1),
        ("definite_err", False, 0),
    ],
)
def test_image_send_never_falls_back_to_msg_send(
    db_session, monkeypatch, tmp_path, cli_outcome, expected_uncertain, expected_ledger
):
    from app.connectors import zalo_sent_ledger

    zalo_sent_ledger.clear()
    img = tmp_path / "laptop.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    connection = SimpleNamespace(
        id="ci02-zalo-img",
        home_dir="unused-mocked-home",
        perm_level="full",
        account_id="acc_sale_1",
        status="CONNECTED",
    )
    monkeypatch.setattr(zalo_mcp, "_resolve_zalo_conn", lambda *args: (connection, None))

    subcommands_called = []

    def fake_cli(home_dir, subcommand, **kwargs):
        subcommands_called.append(list(subcommand))
        if cli_outcome == "timeout_msg":
            return False, None, "Lệnh javis-zalo quá 45 giây chưa xong."
        if cli_outcome == "raise_timeout":
            raise TimeoutError("image upload socket timeout")
        if cli_outcome == "unconfirmed_ok":
            return True, {"ok": True}, ""
        return False, None, "Zalo từ chối thao tác: unsupported format"

    monkeypatch.setattr(zalo_mcp, "run_zalo_cli_command", fake_cli)
    res = zalo_mcp.zalo_send_image(db_session, thread_id="cust_img", image_path=img, caption="Anh may")
    assert subcommands_called == [["msg", "send-image"]], "zalo_send_image must never fall back to a second send"
    assert res["ok"] is False
    assert res["uncertain"] is expected_uncertain
    assert zalo_sent_ledger.pending_count() == expected_ledger
    zalo_sent_ledger.clear()


def _seed_zalo_worker_task(db_session, *, suffix: str, text: str, media_files: list[tuple[str, str]] | None = None):
    import hashlib
    import json

    from app.autosale import inbox_pro
    from app.core.engine import set_stop_all
    from app.core.models import (
        Account,
        AccountStatus,
        ChannelType,
        Conversation,
        ExternalConnection,
        GroupMode,
        HandoffState,
        MediaAsset,
        MediaFolder,
        MessengerMode,
        SyncState,
        Task,
        TaskOrigin,
        TaskStatus,
        TaskType,
        utcnow,
    )

    set_stop_all(db_session, enabled=False, actor="test_ci02a")
    acc = Account(
        id=f"acc_zalo_ci02_{suffix}",
        name=f"Zalo CI02 {suffix}",
        persona_id="sale_1",
        channel_type=ChannelType.ZALO.value,
        group_mode=GroupMode.OFF.value,
        messenger_mode=MessengerMode.HUMAN_ONLY.value,
        stop_flag=False,
        status=AccountStatus.ACTIVE.value,
        created_at=utcnow(),
    )
    conn = ExternalConnection(
        id=f"conn_ci02_{suffix}",
        connector_type="zalo_personal",
        label=f"Zalo CI02 {suffix}",
        account_id=acc.id,
        external_id=f"uin_ci02_{suffix}",
        perm_level="full",
        enabled=True,
        status="CONNECTED",
        home_dir="unused-mocked-home",
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    conv = Conversation(
        id=f"conv_zalo_ci02_{suffix}",
        channel_type=ChannelType.ZALO.value,
        account_id=acc.id,
        external_thread_id=f"zalo:conn_ci02_{suffix}:tid_{suffix}",
        customer_name="Khach CI02",
        sync_state=SyncState.READY.value,
        handoff_state=HandoffState.HUMAN_ACTIVE.value,
        context_version=1,
        created_at=utcnow(),
    )
    db_session.add_all([acc, conn, conv])
    db_session.flush()

    asset_ids = []
    if media_files:
        folder = MediaFolder(
            id=f"fld_ci02_{suffix}",
            name=f"CI02 {suffix}",
            slug=f"ci02-{suffix}",
            sort_order=1,
            created_at=utcnow(),
        )
        db_session.add(folder)
        db_session.flush()
        inbox_pro.MEDIA_LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
        for mid, fname in media_files:
            fp = inbox_pro.MEDIA_LIBRARY_DIR / fname
            raw_bytes = b"\x89PNG\r\n\x1a\nfake"
            fp.write_bytes(raw_bytes)
            db_session.add(
                MediaAsset(
                    id=mid,
                    folder_id=folder.id,
                    title=mid,
                    file_name=fname,
                    mime_type="image/png",
                    size_bytes=len(raw_bytes),
                    sha256_hex=hashlib.sha256(raw_bytes).hexdigest(),
                    created_at=utcnow(),
                )
            )
            asset_ids.append(mid)
        db_session.flush()

    task = Task(
        id=f"tsk_zalo_ci02_{suffix}",
        account_id=acc.id,
        conversation_id=conv.id,
        origin=TaskOrigin.HUMAN.value,
        type=TaskType.MESSENGER_SEND.value,
        idempotency_key=f"idem_zalo_ci02_{suffix}",
        status=TaskStatus.PENDING.value,
        payload_json=json.dumps({"text": text, "media_asset_ids": asset_ids}, ensure_ascii=False),
        created_at=utcnow(),
    )
    db_session.add(task)
    db_session.commit()
    return acc, task


@pytest.mark.parametrize(
    ("send_result", "suffix"),
    [
        ({"ok": False, "uncertain": True, "error": "ZALO_LIVE_SEND_TIMEOUT"}, "txt_unc"),
        ({"ok": True}, "txt_noid"),
    ],
)
def test_worker_zalo_text_uncertain_or_missing_id_marks_uncertain_without_retry(
    db_session, monkeypatch, send_result, suffix
):
    from app.core.models import TaskStatus
    from app.core.worker import AccountWorkerOrchestrator

    acc, task = _seed_zalo_worker_task(db_session, suffix=suffix, text="Bao gia Latitude 5420")
    attempts = []

    def fake_send(*args, **kwargs):
        attempts.append(1)
        return send_result

    monkeypatch.setattr(zalo_mcp, "zalo_send_message", fake_send)
    orch = AccountWorkerOrchestrator()
    res1 = orch.run_account_tick(db_session, account_id=acc.id)
    assert res1["ok"] is False
    db_session.refresh(task)
    assert task.status == TaskStatus.UNCERTAIN.value
    assert len(attempts) == 1

    # Second tick must never replay an UNCERTAIN task
    orch.run_account_tick(db_session, account_id=acc.id)
    assert len(attempts) == 1


def test_worker_zalo_image_only_uncertain_marks_uncertain(db_session, monkeypatch):
    from app.core.models import TaskStatus
    from app.core.worker import AccountWorkerOrchestrator

    acc, task = _seed_zalo_worker_task(
        db_session,
        suffix="img_only_unc",
        text="[Ảnh đính kèm: Dell](/api/media/files/med_ci02_only)",
        media_files=[("med_ci02_only", "ci02_only.png")],
    )
    img_calls = []

    def fake_img(*args, **kwargs):
        img_calls.append(1)
        return {"ok": False, "uncertain": True, "error": "ZALO_IMAGE_SEND_TIMEOUT"}

    monkeypatch.setattr(zalo_mcp, "zalo_send_image", fake_img)
    orch = AccountWorkerOrchestrator()
    res = orch.run_account_tick(db_session, account_id=acc.id)
    assert res["ok"] is False
    db_session.refresh(task)
    assert task.status == TaskStatus.UNCERTAIN.value
    assert len(img_calls) == 1

    orch.run_account_tick(db_session, account_id=acc.id)
    assert len(img_calls) == 1


def test_worker_zalo_partial_sends_mark_uncertain_and_do_not_retry(db_session, monkeypatch):
    import json

    from app.core.models import TaskStatus
    from app.core.worker import AccountWorkerOrchestrator

    # Case 1: text succeeds, image fails definitely -> PARTIAL -> UNCERTAIN
    acc1, task1 = _seed_zalo_worker_task(
        db_session,
        suffix="partial_txt_img",
        text="Gui anh may a\n[Ảnh đính kèm: Dell](/api/media/files/med_ci02_p1)",
        media_files=[("med_ci02_p1", "ci02_p1.png")],
    )
    calls1 = []
    monkeypatch.setattr(
        zalo_mcp,
        "zalo_send_message",
        lambda *a, **kw: calls1.append("txt") or {"ok": True, "message_id": "zl_txt_ok_1"},
    )
    monkeypatch.setattr(
        zalo_mcp,
        "zalo_send_image",
        lambda *a, **kw: calls1.append("img") or {"ok": False, "uncertain": False, "error": "Zalo rejected image"},
    )
    orch = AccountWorkerOrchestrator()
    res1 = orch.run_account_tick(db_session, account_id=acc1.id)
    assert res1["ok"] is False
    db_session.refresh(task1)
    assert task1.status == TaskStatus.UNCERTAIN.value
    assert json.loads(task1.payload_json or "{}").get("sent_meta_message_ids") == ["zl_txt_ok_1"]
    assert calls1 == ["txt", "img"]
    orch.run_account_tick(db_session, account_id=acc1.id)
    assert calls1 == ["txt", "img"]

    # Case 2: image 1 succeeds, image 2 fails definitely -> PARTIAL -> UNCERTAIN
    acc2, task2 = _seed_zalo_worker_task(
        db_session,
        suffix="partial_img_img",
        text=(
            "[Ảnh đính kèm: Anh 1](/api/media/files/med_ci02_i1)\n"
            "[Ảnh đính kèm: Anh 2](/api/media/files/med_ci02_i2)"
        ),
        media_files=[("med_ci02_i1", "ci02_i1.png"), ("med_ci02_i2", "ci02_i2.png")],
    )
    img_seq = []

    def _two_imgs(*a, **kw):
        idx = len(img_seq)
        img_seq.append(idx)
        if idx == 0:
            return {"ok": True, "message_id": "zl_img_ok_1"}
        return {"ok": False, "uncertain": False, "error": "Zalo rejected image 2"}

    monkeypatch.setattr(zalo_mcp, "zalo_send_image", _two_imgs)
    res2 = orch.run_account_tick(db_session, account_id=acc2.id)
    assert res2["ok"] is False
    db_session.refresh(task2)
    assert task2.status == TaskStatus.UNCERTAIN.value
    assert json.loads(task2.payload_json or "{}").get("sent_meta_message_ids") == ["zl_img_ok_1"]
    assert img_seq == [0, 1]
    orch.run_account_tick(db_session, account_id=acc2.id)
    assert img_seq == [0, 1]

def test_image_result_reads_nested_attachment_message_id():
    assert zalo_mcp._image_receipt({
        "message": None,
        "attachment": [{"msgId": "image-remote-1", "cliMsgId": "cli-1"}],
    }) == "image-remote-1"
    for bad in [[], [{"cliMsgId": "client"}], [{"msgId": "0"}], [{"msgId": "a"}, {"msgId": "b"}],
                [{"msgId": "x", "error": "timeout"}], [{"msgId": True}]]:
        assert not zalo_mcp._image_receipt({"message": {"msgId": "caption"}, "attachment": bad})


def test_zalo_image_url_is_not_rendered_as_caption():
    content, caption, has_attachment = zalo_mcp._format_zalo_item_content({
        "msgType": "chat.photo",
        "content": "https://photo-stal-22.zdn.vn/image.jpg",
        "attachment": {"url": "https://photo-stal-22.zdn.vn/image.jpg"},
    })
    assert caption == ""
    assert has_attachment is True
    assert content.count("https://photo-stal-22.zdn.vn/image.jpg") == 1

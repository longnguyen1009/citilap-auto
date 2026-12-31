"""Read-only, account-scoped AI autonomy and decision-visibility projection (P2).

Strictly read-only:
- Reuses existing `AIAgentDecision`, `Account` modes, `Conversation.handoff_state`,
  `effective_ai_policy`, `build_thread_contract`, `inbox_pro`/`inbox_control`
  read-only dispatch gates, `settings.ai_autonomy_level`, non-sensitive provider
  mode metadata, and global `STOP_ALL`.
- Never executes, approves, rejects, or dispatches any AI or outbound action.
- Never exposes `/ai-hub` or `/api/ai-director/*` approval routes to Sale.
- Never reads/decrypts provider credentials, creates files/directories, or makes
  outbound network calls; separates non-sensitive config mode from live
  operational verification (`provider_operational_verified=False`) and never
  claims `AUTO_ELIGIBLE` from configured-only data.
- Never returns unredacted proposal bodies (`reasoning`, `payload_json`, `result_json`)
  or customer PII; computes account-scoped and conversation-scoped `PROPOSED`
  counts in a single conditional aggregation query (excluding `account_id IS NULL`
  global rows and all other accounts).
- Fails closed unless the live principal holds `view`, account scope for
  `conv.account_id`, and an explicit `ai`, `admin`, or `is_master_token` grant.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.autosale.ai_director import VALID_AUTONOMY_LEVELS
from app.autosale.inbox_control import (
    effective_ai_policy,
    evaluate_verified_customer_ai_ownership,
    is_anyone_typing_on_conversation,
)
from app.autosale.inbox_pro import customer_opted_out, is_conversation_human_yielding
from app.autosale.inbox_projection import build_thread_contract
from app.config import settings
from app.core.desk_collab import DeskPrincipal
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    Account,
    AccountStatus,
    AIAgentDecision,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    HandoffState,
    MessengerMode,
)

_HARD_BLOCK_CODES = frozenset(
    {
        "STOP_ALL",
        "ACCOUNT_STOPPED",
        "HUMAN_ACTIVE",
        "WAITING_HUMAN",
        "HUMAN_ONLY",
        "INBOX_POLICY_WARRANTY_BLOCKED",
        "CUSTOMER_OPT_OUT",
        "HUMAN_TYPING",
        "HUMAN_YIELDING",
        "PEER_OWNER_ACTIVE",
        "CONVERSATION_CLOSED",
        "GROUP_THREAD_UNSUPPORTED",
        "UNSUPPORTED_OR_DISABLED_SOURCE",
        "PROVIDER_UNAVAILABLE",
    }
)

_UNSUPPORTED_P2_CAPABILITIES: dict[str, bool] = {
    "group_admin": False,
    "add_friend": False,
    "call": False,
    "translate": False,
    "inbox_decision_approval": False,
}

_UNSUPPORTED_P2_NOTE = (
    "Quản trị nhóm, kết bạn, gọi thoại/video hai đầu và dịch quản lý chưa hỗ trợ; "
    "duyệt quyết định AI không mở trong hộp thư Sale."
)

_EXTERNAL_PROVIDER_MODES = frozenset({"direct_9router", "cloud_ai", "dify_workflow"})


def _safe_autonomy_level() -> str:
    raw = str(getattr(settings, "ai_autonomy_level", "") or "").strip().upper()
    return raw if raw in VALID_AUTONOMY_LEVELS else "ADVISORY"


def _non_sensitive_provider_metadata() -> dict[str, Any]:
    """Return factual non-sensitive provider mode metadata without decrypting secrets or mkdir/network."""
    mode = str(getattr(settings, "ai_provider_mode", "") or "").strip()
    if mode == "heuristic_fallback":
        return {
            "provider_mode": mode,
            "provider_config_status": "OFFLINE_FALLBACK",
            "provider_operational_verified": False,
            "provider_available": False,
        }
    if mode in _EXTERNAL_PROVIDER_MODES:
        return {
            "provider_mode": mode,
            "provider_config_status": "CONFIGURED_UNVERIFIED",
            "provider_operational_verified": False,
            "provider_available": False,
        }
    return {
        "provider_mode": "unknown",
        "provider_config_status": "UNKNOWN",
        "provider_operational_verified": False,
        "provider_available": False,
    }


def _principal_can_view_ai_status(principal: DeskPrincipal, account_id: str | None) -> bool:
    clean_acc = (account_id or "").strip()
    if not clean_acc or clean_acc != account_id:
        return False
    if not principal.is_master_token and not principal.account_scope_restricted:
        return False
    if not principal.has_permission("view"):
        return False
    if not principal.can_access_account(clean_acc):
        return False
    return bool(
        principal.is_master_token
        or principal.has_permission("ai")
        or principal.has_permission("admin")
    )


def _inbox_policy_label(mode: str, profile: str) -> str:
    if profile == "warranty":
        return "Hồ sơ hộp thư Bảo hành (warranty) đang tắt hoàn toàn AI nháp và tự gửi."
    if profile == "tech_support":
        return "Hồ sơ hộp thư Kỹ thuật (tech_support) chỉ cho gợi ý/nháp, không tự gửi."
    if mode == "review":
        return "Chế độ hộp thư đang đặt Sale duyệt (review) — không tự gửi."
    return "Chính sách hộp thư đang hạn chế AI tự động."


def _compute_source_identity_verified(
    conv: Conversation,
    acc: Account | None,
    ctx: ConversationContext | None,
    conns: list[ExternalConnection],
) -> bool:
    """Verify source/route identity independently of STOP_ALL or Account stop/pause state."""
    if acc is None:
        return False
    acc_identity_proxy: Any = SimpleNamespace(
        id=acc.id,
        name=acc.name,
        channel_type=acc.channel_type,
        status=AccountStatus.ACTIVE.value,
        stop_flag=False,
    )
    identity_contract = build_thread_contract(conv, acc_identity_proxy, ctx, conns, False)
    return bool((identity_contract.get("source_refs") or {}).get("verified", False))


def build_ai_autonomy_visibility(
    db: Session,
    *,
    conv: Conversation,
    principal: DeskPrincipal,
    channel_policy: dict[str, Any] | None = None,
    account: Account | None = None,
    stop_all: bool | None = None,
) -> dict[str, Any]:
    """Build strictly read-only, account-scoped AI autonomy visibility for one conversation."""
    if not _principal_can_view_ai_status(principal, conv.account_id):
        return {
            "visible": False,
            "read_only": True,
            "approval_route_exposed": False,
            "conversation_id": conv.id,
            "account_id": conv.account_id,
        }

    acc = (
        account
        if account is not None and account.id == conv.account_id
        else (
            db.execute(
                select(Account)
                .where(Account.id == conv.account_id)
                .execution_options(populate_existing=True)
            )
            .scalar_one_or_none()
        )
    )
    ctx = (
        db.execute(
            select(ConversationContext)
            .where(ConversationContext.conversation_id == conv.id)
            .execution_options(populate_existing=True)
        )
        .scalar_one_or_none()
    )
    conns = list(
        db.execute(
            select(ExternalConnection)
            .where(ExternalConnection.account_id == conv.account_id)
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )

    stop_all_now = is_stop_all_enabled(db) if stop_all is None else bool(stop_all)
    autonomy_level = _safe_autonomy_level()
    provider_meta = _non_sensitive_provider_metadata()
    inbox_policy = effective_ai_policy(db, conv.account_id)
    contract = build_thread_contract(conv, acc, ctx, conns, stop_all_now)

    peer_kind = str(contract.get("peer_kind") or "PERSON")
    account_active = bool(
        acc is not None
        and not acc.stop_flag
        and acc.status == AccountStatus.ACTIVE.value
    )
    handoff_state = str(conv.handoff_state or "")
    account_messenger_mode = acc.messenger_mode if acc is not None else "UNKNOWN"
    account_group_mode = acc.group_mode if acc is not None else "UNKNOWN"
    account_status = acc.status if acc is not None else "MISSING"

    source_identity_verified = _compute_source_identity_verified(conv, acc, ctx, conns)
    channel_blocked = bool(channel_policy is not None and not channel_policy.get("can_send_outbound", True))
    is_tiktok = str(conv.channel_type or "").strip().upper() == ChannelType.TIKTOK.value
    source_writable = bool(
        (contract.get("capabilities") or {}).get("send_text", False)
        and not channel_blocked
        and not is_tiktok
    )

    # Single conditional aggregation query for strictly account-scoped PROPOSED counts.
    # Excludes `account_id IS NULL` (global proposals) and all other accounts.
    # Never reads or returns `reasoning`, `payload_json`, or `result_json`.
    counts_row = db.execute(
        select(
            func.count(AIAgentDecision.id),
            func.coalesce(
                func.sum(
                    case(
                        (AIAgentDecision.target_entity_id == conv.id, 1),
                        else_=0,
                    )
                ),
                0,
            ),
        ).where(
            AIAgentDecision.status == "PROPOSED",
            AIAgentDecision.account_id.isnot(None),
            AIAgentDecision.account_id == conv.account_id,
        )
    ).one()
    pending_account_count = int(counts_row[0] or 0)
    pending_conv_count = int(counts_row[1] or 0)

    blocked_reasons: list[dict[str, str]] = []

    def _add_reason(code: str, label: str) -> None:
        if not any(item["code"] == code for item in blocked_reasons):
            blocked_reasons.append({"code": code, "label": label})

    if stop_all_now:
        _add_reason("STOP_ALL", "STOP_ALL đang bật — toàn hệ thống tạm dừng hành động AI tự động.")

    if not account_active:
        _add_reason("ACCOUNT_STOPPED", "Tài khoản nguồn đang tạm dừng hoặc không hoạt động.")

    if handoff_state == HandoffState.HUMAN_ACTIVE.value:
        _add_reason("HUMAN_ACTIVE", "Sale đang trực tiếp xử lý (HUMAN_ACTIVE) — AI không tự ghi đè.")
    elif handoff_state == HandoffState.WAITING_HUMAN.value:
        _add_reason("WAITING_HUMAN", "Hội thoại đang chờ Sale tiếp nhận (WAITING_HUMAN) — AI tạm nhường.")

    if acc is not None and account_messenger_mode == MessengerMode.HUMAN_ONLY.value:
        _add_reason("HUMAN_ONLY", "Tài khoản đang ở chế độ chỉ Sale nhắn (HUMAN_ONLY).")

    if inbox_policy.profile == "warranty" or not inbox_policy.allow_draft:
        _add_reason(
            "INBOX_POLICY_WARRANTY_BLOCKED",
            _inbox_policy_label(inbox_policy.mode, inbox_policy.profile),
        )
    elif inbox_policy.block_reason:
        _add_reason(
            "INBOX_POLICY_RESTRICTED",
            _inbox_policy_label(inbox_policy.mode, inbox_policy.profile),
        )

    if customer_opted_out(db, conv.id):
        _add_reason("CUSTOMER_OPT_OUT", "Khách đã chọn từ chối nhận tin tự động (opt-out).")

    if is_anyone_typing_on_conversation(conv.id):
        _add_reason("HUMAN_TYPING", "Sale đang soạn tin trong hội thoại này — AI tạm dừng.")

    if is_conversation_human_yielding(db, conv.id, cleanup_expired=False):
        _add_reason("HUMAN_YIELDING", "AI đang trong thời gian nhường Sale sau tin nhắn thủ công.")

    # This is a per-account view. Never disclose activity on another
    # account via a verified customer link, even as a boolean indicator.
    peer_block, _peer_cid = evaluate_verified_customer_ai_ownership(
        db, conv, allowed_account_ids={conv.account_id}, read_only=True,
    )
    if peer_block is not None:
        _add_reason(
            "PEER_OWNER_ACTIVE",
            "Hội thoại liên kết đã xác minh khác của khách đang có Sale/AI xử lý.",
        )

    if str(conv.lead_outcome or "").strip().upper() in {"WON", "LOST"}:
        _add_reason(
            "CONVERSATION_CLOSED",
            f"Hội thoại đã đóng ({conv.lead_outcome}) — chặn tự động nhắc khách.",
        )

    if peer_kind == "GROUP":
        _add_reason(
            "GROUP_THREAD_UNSUPPORTED",
            "Hội thoại nhóm — không bật tự động hóa AI và chưa hỗ trợ quản trị nhóm.",
        )

    if is_tiktok or channel_blocked:
        _add_reason(
            "UNSUPPORTED_OR_DISABLED_SOURCE",
            "Kênh/nguồn hội thoại chỉ đọc hoặc chưa được mở quyền gửi.",
        )
    elif not source_identity_verified:
        _add_reason(
            "UNSUPPORTED_OR_DISABLED_SOURCE",
            "Nguồn kết nối chưa được xác minh hoặc đang ngắt kết nối cho tài khoản này.",
        )

    if provider_meta["provider_config_status"] in {"OFFLINE_FALLBACK", "UNKNOWN"}:
        _add_reason(
            "PROVIDER_UNAVAILABLE",
            "Chế độ dự phòng ngoại tuyến hoặc chưa cấu hình nhà cung cấp AI trực tuyến.",
        )
    else:
        _add_reason(
            "PROVIDER_STATUS_UNVERIFIED",
            "Chưa xác minh trạng thái hoạt động trực tiếp của nhà cung cấp AI (đường chỉ đọc không gọi mạng hay giải mã khóa).",
        )

    if autonomy_level == "ADVISORY":
        _add_reason(
            "ADVISORY_MODE_ONLY",
            "Giám đốc AI đang ở chế độ chỉ cố vấn (ADVISORY) — không tự thực thi.",
        )

    has_hard_block = any(item["code"] in _HARD_BLOCK_CODES for item in blocked_reasons)
    if has_hard_block:
        effective_status = "BLOCKED"
        effective_status_label = "AI tự động đang bị chặn"
    elif (
        autonomy_level != "FULL_AUTO"
        or account_messenger_mode == MessengerMode.AI_DRAFT.value
        or handoff_state == HandoffState.AI_DRAFT.value
        or bool(inbox_policy.block_reason)
    ):
        effective_status = "DRAFT_OR_ADVISORY"
        effective_status_label = "Chỉ nháp / cố vấn (chờ duyệt)"
    else:
        # Never claim AUTO_ELIGIBLE from config-only unverified provider data.
        effective_status = "UNVERIFIED_READ_ONLY"
        effective_status_label = "Chưa xác minh tự động (chỉ xem cấu hình)"

    return {
        "visible": True,
        "read_only": True,
        "approval_route_exposed": False,
        "conversation_id": conv.id,
        "account_id": conv.account_id,
        "effective_status": effective_status,
        "effective_status_label": effective_status_label,
        "autonomy_level": autonomy_level,
        "account_messenger_mode": account_messenger_mode,
        "account_group_mode": account_group_mode,
        "account_status": account_status,
        "account_stop_flag": bool(acc.stop_flag) if acc is not None else True,
        "handoff_state": handoff_state,
        "handoff_version": int(conv.handoff_version or 0),
        "inbox_policy_mode": inbox_policy.mode,
        "inbox_policy_profile": inbox_policy.profile,
        "stop_all": stop_all_now,
        "source_verified": source_identity_verified,
        "source_identity_verified": source_identity_verified,
        "source_writable": source_writable,
        "provider_mode": provider_meta["provider_mode"],
        "provider_config_status": provider_meta["provider_config_status"],
        "provider_operational_verified": provider_meta["provider_operational_verified"],
        "provider_available": provider_meta["provider_available"],
        "pending_decisions_count": pending_account_count,
        "pending_conversation_decisions_count": pending_conv_count,
        "blocked_reasons": blocked_reasons,
        "unsupported_capabilities": dict(_UNSUPPORTED_P2_CAPABILITIES),
        "unsupported_note": _UNSUPPORTED_P2_NOTE,
    }

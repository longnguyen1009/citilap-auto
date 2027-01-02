"""Shared omnichannel Inbox & Desk thread projection helpers.

Single source of truth for channel labels, capability/routing contracts, and
bounded batch context loading used by both `/api/desk/v1/threads` and
`/api/inbox/live`.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.autosale.inbox_pro import (
    fetch_latest_messages_and_counts,
    find_matched_message_snippets_by_conv,
    get_conversation_yield_map,
    get_effective_ai_activities_map,
    inbox_window_metadata,
)
from app.config import settings
from app.connectors import ctdozlite
from app.core.message_semantics import conversation_context_map
from app.core.models import (
    Account,
    AccountStatus,
    ChannelType,
    Conversation,
    ConversationContext,
    ExternalConnection,
    HandoffState,
    Message,
)
from app.core.sync import InboxType, resolve_conversation_inbox_type
from app.core.worker import resolve_pancake_outbound_route, worker_manager


def channel_short_label(conv: Conversation) -> tuple[str, bool]:
    is_pancake = resolve_conversation_inbox_type(conv) == InboxType.PANCAKE_API_CHANNEL
    if is_pancake:
        return "Pancake", True
    if conv.channel_type == ChannelType.PERSONAL.value:
        return "Messenger", False
    if conv.channel_type == ChannelType.FANPAGE.value:
        return "Fanpage", False
    if conv.channel_type == ChannelType.ZALO.value:
        return "Zalo", False
    if conv.channel_type == ChannelType.TIKTOK.value:
        return "TikTok", False
    if conv.channel_type == ChannelType.WEBSITE.value:
        return "Website", False
    return str(conv.channel_type or "OTHER"), False


def _supports_native_draft_approval(
    conv: Conversation,
    conn: ExternalConnection,
    ctx: ConversationContext | None,
    peer: str,
    connections: list[ExternalConnection],
) -> bool:
    """Allow human-approved text only for a canonical local personal Zalo thread."""
    if (
        conn.perm_level not in {"safe", "full"}
        or ctx is None
        or ctx.provider != "ctdozlite"
        or ctx.peer_kind != "PERSON"
        or ctx.thread_type != "user"
        or ctx.native_thread_id != peer
        or not ctdozlite._is_valid_native_thread_id(peer, is_group=False)
        or peer == conn.external_id
        or conv.external_thread_id != f"zalo:{conn.id}:{peer}"
    ):
        return False
    # A sibling can switch the entire account to remote relay. Keep this pilot on
    # one unambiguous local connector; use the same binding as the text sender.
    if any(
        other.id != conn.id
        and other.enabled
        and other.account_id == conv.account_id
        and other.connector_type in {"zalo_ctdozlite", "zalo_personal", "zalo_oa"}
        for other in connections
    ):
        return False
    try:
        ctdozlite._port(conn)
    except ctdozlite.NativeError:
        return False
    return True


def build_thread_contract(
    conv: Conversation,
    acc: Account | None,
    ctx: ConversationContext | None,
    connections: list[ExternalConnection],
    stopped: bool,
) -> dict[str, Any]:
    from app.core.zalo_reactions import reaction_ready

    route = resolve_conversation_inbox_type(conv)
    prefix, _, tail = conv.external_thread_id.partition(":")
    ref, _, peer = tail.partition(":")
    kinds = {
        "meta_msg": ("meta_page",),
        "meta_cmt": ("meta_page",),
        "meta": ("meta_page",),
        "pancake": ("pancake_chat",),
        "zalo": ("zalo_ctdozlite", "zalo_personal"),
        "zalo_oa": ("zalo_oa",),
        "tiktok": ("tiktok_business",),
    }.get(prefix, ())
    if prefix == "pancake":
        pk_route = resolve_pancake_outbound_route(
            account_id=conv.account_id,
            account_channel_type=acc.channel_type if acc else None,
            conversation_channel_type=conv.channel_type,
            external_thread_id=conv.external_thread_id,
            connections=connections,
        )
        conn = pk_route.connection
        same_account_meta_fallback = pk_route.provider == "meta_page"
    else:
        matches = [
            c
            for c in connections
            if c.connector_type in kinds
            and c.enabled
            and ref
            and (c.id == ref or (prefix != "zalo" and c.external_id == ref))
        ]
        conn = matches[0] if len(matches) == 1 and matches[0].account_id == conv.account_id else None
        same_account_meta_fallback = False
    peer_kind = (
        ctx.peer_kind
        if ctx is not None and ctx.peer_kind in ("PERSON", "GROUP", "COMMENT")
        else ("COMMENT" if prefix == "meta_cmt" else "PERSON")
    )
    is_group_effective = peer_kind == "GROUP"
    native = bool(conn and conn.connector_type == "zalo_ctdozlite")
    native_v2 = bool(native and conn and ctdozlite.supports_v2_api(conn))
    active = bool(
        acc
        and acc.channel_type == conv.channel_type
        and not acc.stop_flag
        and acc.status == AccountStatus.ACTIVE.value
        and not stopped
    )
    valid_route = (
        (route == InboxType.META_API_CHANNEL and prefix in {"meta_msg", "meta_cmt", "meta"})
        or (route == InboxType.PANCAKE_API_CHANNEL and prefix == "pancake")
        or (route == InboxType.ZALO_API_CHANNEL and prefix in {"zalo", "zalo_oa"})
    )
    ctx_tid_mismatch = bool(
        ctx is not None
        and (ctx.native_thread_id or "").strip()
        and peer.strip()
        and (ctx.native_thread_id or "").strip() != peer.strip()
    )
    native_ctx_ok = bool(
        not ctx_tid_mismatch
        and (
            not native
            or (ctx and ctx.provider == "ctdozlite")
            or ctdozlite._is_valid_native_thread_id(
                peer.strip(),
                is_group=is_group_effective,
            )
        )
    )
    connected = bool(
        conn
        and conn.status == "CONNECTED"
        and peer.strip()
        and native_ctx_ok
    )
    personal = bool(
        route == InboxType.PERSONAL_API_CHANNEL
        and not kinds
        and prefix != "cw"
        and conv.external_thread_id.strip()
        and acc
        and acc.channel_type == ChannelType.PERSONAL.value
    )
    reason = ""
    if stopped:
        reason = "STOP_ALL đang bật — toàn hệ thống đang tạm dừng gửi tin."
    elif not active:
        reason = "Tài khoản đang tạm dừng hoặc đã khóa gửi."
    elif personal:
        if (
            not re.fullmatch(r"[\w.-]+", conv.external_thread_id)
            or conv.external_thread_id.startswith(("fb_thread_", "temp_"))
            or (
                (conv.source_tag or "").startswith("src:group:")
                and (conv.customer_name or "").strip().casefold()
                in {"người tham gia ẩn danh", "anonymous participant"}
            )
        ):
            reason = "Chưa xác định được người nhận Messenger từ bài nhóm. Cần khách nhắn trực tiếp."
        elif not worker_manager.orchestrator.supervisor.has_live_managed_session(conv.account_id):
            reason = "Mở trình duyệt và đăng nhập Facebook đúng tài khoản Sale trong mục Tài khoản của Bridge."
    elif not (valid_route and connected):
        if conv.channel_type == ChannelType.FANPAGE.value:
            page_hint = ref or conv.account_id
            reason = f"Fanpage ({page_hint}) chưa kết nối hoặc Token đang tắt — mở mục Kết nối trên CitiLap Auto để kết nối Fanpage."
        elif conv.channel_type == ChannelType.ZALO.value:
            reason = "Tài khoản Zalo chưa kết nối trên Bridge — mở CitiLap Desk và đăng nhập Zalo để tự động liên kết."
        else:
            reason = "Kết nối của hội thoại chưa sẵn sàng."
    text = not reason
    media = text and (not native or native_v2) and (
        prefix in {"meta_msg", "meta", "zalo", "zalo_oa"} or same_account_meta_fallback
    )
    read_receipt = bool(connected and active and native_v2)
    provider = conn.connector_type if conn else (ctx.provider if ctx and ctx.provider else route)
    ch_short, _is_pk = channel_short_label(conv)
    raw_ext_id = str(conn.external_id or "").strip() if conn is not None else ""
    verified_uin = (
        raw_ext_id
        if (
            conn is not None
            and conn.enabled
            and conn.account_id == conv.account_id
            and conn.connector_type in ("zalo_ctdozlite", "zalo_personal")
            and bool(re.fullmatch(r"[1-9][0-9]{0,23}", raw_ext_id))
        )
        else None
    )
    verified_source = bool(
        (conn is not None and connected and valid_route and active)
        or (personal and active and not reason)
    )
    source_nick = (
        (conn.label or "").strip()
        if conn is not None and (conn.label or "").strip()
        else ((acc.name or "").strip() if acc is not None and (acc.name or "").strip() else conv.account_id)
    )
    native_tid = (
        (ctx.native_thread_id or "").strip()
        if ctx is not None and (ctx.native_thread_id or "").strip()
        else (peer.strip() if kinds and peer.strip() else conv.external_thread_id)
    )
    if verified_source and verified_uin:
        badge_text = f"{ch_short} · {source_nick} · UIN {verified_uin}"
    elif verified_source:
        badge_text = f"{ch_short} · {source_nick}"
    else:
        badge_text = f"{ch_short} · {source_nick} (chưa xác minh nguồn)"
    approve_draft = text and conv.handoff_state == HandoffState.AI_DRAFT.value
    if approve_draft and native:
        # Desk approval uses the existing HUMAN text task, never autonomous AI.
        approve_draft = bool(conn and _supports_native_draft_approval(conv, conn, ctx, peer, connections))
    return {
        "account": {
            "id": conv.account_id,
            "name": acc.name if acc else conv.account_id,
            "status": acc.status if acc else "MISSING",
            "stop_flag": bool(not acc or acc.stop_flag),
        },
        "peer_kind": peer_kind,
        "thread_type": ctx.thread_type if ctx else ("comment" if prefix == "meta_cmt" else "user"),
        "source_refs": {
            "provider": provider,
            "connection_id": conn.id if conn else None,
            "connection_label": conn.label if conn else None,
            "external_thread_id": conv.external_thread_id,
            "native_thread_id": native_tid,
            "thread_type": peer_kind,
            "account_id": conv.account_id,
            "account_name": acc.name if acc else conv.account_id,
            "channel_label": ch_short,
            "verified_uin": verified_uin,
            "verified": verified_source,
            "badge_text": badge_text,
        },
        "handoff_version": conv.handoff_version,
        "context_version": conv.context_version,
        "stop_all": stopped,
        "send_block_reason": reason,
        "translate_block_reason": "NO_APPROVED_PROVIDER",
        "capabilities": {
            "send_text": text,
            "send_media": media,
            "send_image": media,
            "send_file": bool(text and native_v2 and prefix == "zalo"),
            "spec_card": media,
            "private_reply": text and prefix == "meta_cmt",
            "approve_draft": approve_draft,
            "quote": text and prefix == "zalo" and not native and settings.ai_provider_mode != "heuristic_fallback",
            "reaction": bool(
                text and native and reaction_ready(conn) and ctx and ctx.peer_kind in ("PERSON", "GROUP")
                and ctx.native_thread_id == peer and re.fullmatch(r"[1-9][0-9]{0,23}", peer)
            ),
            "read_receipt": read_receipt,
            "call": False,
            "translate": False,
        },
    }


def load_thread_window_context(
    db: Session,
    conv_ids: list[str],
    search_q: str = "",
) -> tuple[
    dict[str, ConversationContext],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, list[dict[str, str]]],
    dict[str, datetime | None],
    dict[str, Message],
    dict[str, int],
    dict[str, dict[str, Any]],
    dict[str, str],
]:
    """Batch-load context, unread/SLA/tags, yield timers, latest messages, AI activity, and search snippets."""
    contexts = conversation_context_map(db, conv_ids)
    inbox_states_map, sla_map, tags_by_conv = inbox_window_metadata(db, conv_ids)
    yield_map = get_conversation_yield_map(db, conv_ids)
    last_msg_by_conv, msg_count_by_conv = fetch_latest_messages_and_counts(db, conv_ids)
    ai_activity_map = get_effective_ai_activities_map(db, conv_ids, last_msg_by_conv)
    clean_q = (search_q or "").strip()
    matched_snippets = find_matched_message_snippets_by_conv(db, conv_ids, clean_q) if clean_q else {}
    return (
        contexts,
        inbox_states_map,
        sla_map,
        tags_by_conv,
        yield_map,
        last_msg_by_conv,
        msg_count_by_conv,
        ai_activity_map,
        matched_snippets,
    )

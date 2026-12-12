"""
Omnichannel Closing & Protection Suite (v2.2 Roadmap Implementation):
- A1: Fanpage Comment Phone Shield helper & Vietnamese mobile phone extractor.
- A2: Unified Customer 360 across Messenger, Pancake, Zalo & FB Groups + Auto Phone -> CRM Kanban.
- A4: Zalo Lead Bridge (1-click Group phone -> Zalo reachout / draft thread with Truth Guardrail).
- A5: Real-Time Sale Collision & Presence Tracker (prevents 2 Sales replying simultaneously).
- B1: Offline EMVCo VietQR Payload (CRC-16/CCITT) + ISO/IEC 18004 QR Matrix + Branded Deposit Card PNG.
- B2 & B4: Publish Sold-Out Sync detector/drafter & Smart Golden-Hour SKU recommender.
"""
from __future__ import annotations

import io
import json
import re
import threading
import time
import unicodedata
import uuid
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.autosale.brand_policy import (
    CITILAP_BRAND,
    CITILAP_LOGO_PNG_PATH,
    get_spec_card_showroom_line,
    get_spec_card_warranty_line,
)
from app.autosale.inbox_pro import ensure_inbox_pro_defaults, save_uploaded_media_asset
from app.autosale.pipeline import create_deal_item, move_deal_stage
from app.catalog.adapter import CatalogAdapter
from app.core.engine import is_stop_all_enabled
from app.core.models import (
    AuditLog,
    ChannelType,
    Conversation,
    ConversationTagAssignment,
    CustomerPhoneIdentity,
    DealPipelineItem,
    DiscoveredPost,
    ExternalConnection,
    HandoffState,
    MediaAsset,
    Message,
    PublishPlan,
    SenderOrigin,
    SyncState,
    SystemFlag,
    utcnow,
)

# ==================== Bank Registry for EMVCo NAPAS 247 VietQR ====================

VIETQR_BANKS: tuple[dict[str, str], ...] = (
    {"bin": "970422", "short_name": "MBBank", "name": "Ngân hàng Quân Đội (MB)"},
    {"bin": "970436", "short_name": "Vietcombank", "name": "Ngân hàng Ngoại thương (VCB)"},
    {"bin": "970407", "short_name": "Techcombank", "name": "Ngân hàng Kỹ thương (TCB)"},
    {"bin": "970416", "short_name": "ACB", "name": "Ngân hàng Á Châu (ACB)"},
    {"bin": "970415", "short_name": "VietinBank", "name": "Ngân hàng Công thương (CTG)"},
    {"bin": "970418", "short_name": "BIDV", "name": "Ngân hàng Đầu tư & Phát triển (BIDV)"},
    {"bin": "970432", "short_name": "VPBank", "name": "Ngân hàng Việt Nam Thịnh Vượng"},
    {"bin": "970423", "short_name": "TPBank", "name": "Ngân hàng Tiên Phong (TPBank)"},
)

VIETQR_SETTING_KEY = "VIETQR_BANK_CONFIG"

# Own shop hotlines excluded from customer phone capture
_SHOP_OWN_PHONES: frozenset[str] = frozenset({"0899188186", "0842044999"})

_VN_PHONE_CANDIDATE_RE = re.compile(
    r"(?<!\d)(?:\+?84|0)[\s.\-]*[35789](?:[\s.\-]*\d){8}(?!\d)"
)
_SKU_CODE_RE = re.compile(r"\bCL-[A-Z0-9-]{4,24}\b")
_DEPOSIT_KEYWORDS = ("đặt cọc", "chuyển cọc", "cọc trước", "giữ máy", "qua lấy", "qua xem")

# ==================== A5: Live Multi-Sale Presence / Collision Tracker ====================

PRESENCE_TTL_SECONDS = 25.0
_presence_lock = threading.Lock()
# conv_id -> {tab_id: {"viewer": str, "is_typing": bool, "ts": float}}
_presence_by_conv: dict[str, dict[str, dict[str, Any]]] = {}


def record_sale_presence(
    *,
    conversation_id: str,
    tab_id: str,
    viewer_label: str = "Sale",
    is_typing: bool = False,
    now_mono: float | None = None,
) -> list[dict[str, Any]]:
    """Record heartbeat for one Sale browser tab and return OTHER active tabs on the same conversation."""
    cid = (conversation_id or "").strip()
    tid = (tab_id or "").strip()[:64]
    if not cid or not tid:
        return []
    ts = now_mono if now_mono is not None else time.monotonic()
    clean_viewer = (viewer_label or "Sale").strip()[:48] or "Sale"

    with _presence_lock:
        bucket = _presence_by_conv.setdefault(cid, {})
        expired = [k for k, v in bucket.items() if ts - float(v.get("ts", 0.0)) > PRESENCE_TTL_SECONDS]
        for k in expired:
            bucket.pop(k, None)
        bucket[tid] = {"viewer": clean_viewer, "is_typing": bool(is_typing), "ts": ts}
        others = [
            {"tab_id": k, "viewer": str(v["viewer"]), "is_typing": bool(v["is_typing"])}
            for k, v in bucket.items()
            if k != tid
        ]
    return others


def get_active_sale_viewers(
    conversation_id: str,
    *,
    exclude_tab_id: str = "",
    now_mono: float | None = None,
) -> list[dict[str, Any]]:
    cid = (conversation_id or "").strip()
    if not cid:
        return []
    ts = now_mono if now_mono is not None else time.monotonic()
    excl = (exclude_tab_id or "").strip()
    with _presence_lock:
        bucket = _presence_by_conv.get(cid)
        if not bucket:
            return []
        expired = [k for k, v in bucket.items() if ts - float(v.get("ts", 0.0)) > PRESENCE_TTL_SECONDS]
        for k in expired:
            bucket.pop(k, None)
        return [
            {"tab_id": k, "viewer": str(v["viewer"]), "is_typing": bool(v["is_typing"])}
            for k, v in bucket.items()
            if k != excl
        ]


# ==================== A1 & A2: Phone Extraction & Unified Customer 360 ====================


def extract_vietnam_phones(text: str | None) -> list[str]:
    """Extract normalized 10-digit Vietnamese mobile numbers (`0987654321`), excluding CitiLap's own hotlines."""
    raw = str(text or "")
    if not raw:
        return []
    out: list[str] = []
    for match in _VN_PHONE_CANDIDATE_RE.finditer(raw):
        digits = re.sub(r"\D+", "", match.group(0))
        if digits.startswith("84") and len(digits) == 11:
            digits = "0" + digits[2:]
        if len(digits) == 10 and digits[0] == "0" and digits[1] in "35789":
            if digits not in _SHOP_OWN_PHONES and digits not in out:
                out.append(digits)
    return out


def _ensure_tag_on_conversation(
    db: Session,
    *,
    conversation_id: str,
    tag_key: str,
    tag_label: str,
    tag_color: str,
) -> None:
    if not inspect(db.connection()).has_table(ConversationTagAssignment.__tablename__):
        return
    exists = (
        db.query(ConversationTagAssignment)
        .filter(
            ConversationTagAssignment.conversation_id == conversation_id,
            ConversationTagAssignment.tag_key == tag_key,
        )
        .first()
    )
    if exists is None:
        db.add(
            ConversationTagAssignment(
                id=f"ctag_{uuid.uuid4().hex[:10]}",
                conversation_id=conversation_id,
                tag_key=tag_key,
                tag_label=tag_label,
                tag_color=tag_color,
                created_at=utcnow(),
            )
        )


def capture_customer_phones_from_text(
    db: Session,
    *,
    text: str,
    conversation_id: str | None = None,
    discovered_post_id: str | None = None,
    channel_type: str = "PERSONAL",
    customer_name: str = "",
    source_label: str = "",
    account_id: str = "acc_sale_1",
    catalog_adapter: CatalogAdapter | None = None,
    auto_create_deal: bool = True,
    commit: bool = False,
) -> list[str]:
    """
    Capture normalized 10-digit Vietnamese phones from inbound customer text, link them in
    `CustomerPhoneIdentity`, tag the conversation (`co-sdt`), and idempotently upsert a CRM Kanban Deal.
    """
    phones = extract_vietnam_phones(text)
    if not phones:
        return []
    if not inspect(db.connection()).has_table(CustomerPhoneIdentity.__tablename__):
        return phones

    lower_txt = (text or "").lower()
    is_deposit_intent = any(kw in lower_txt for kw in _DEPOSIT_KEYWORDS)
    inferred_sku: str | None = None
    sku_matches = _SKU_CODE_RE.findall(text or "")
    if sku_matches:
        inferred_sku = sku_matches[0]
    elif conversation_id:
        recent_msgs = (
            db.query(Message)
            .filter(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.desc())
            .limit(12)
            .all()
        )
        for m in recent_msgs:
            found = _SKU_CODE_RE.findall(m.content_text or "")
            if found:
                inferred_sku = found[0]
                break

    for ph in phones:
        if conversation_id:
            existing = (
                db.query(CustomerPhoneIdentity)
                .filter(
                    CustomerPhoneIdentity.phone_norm == ph,
                    CustomerPhoneIdentity.conversation_id == conversation_id,
                )
                .first()
            )
            if existing is None:
                db.add(
                    CustomerPhoneIdentity(
                        id=f"cph_{uuid.uuid4().hex[:10]}",
                        phone_norm=ph,
                        conversation_id=conversation_id,
                        discovered_post_id=discovered_post_id,
                        channel_type=channel_type[:32],
                        source_label=(source_label or "")[:128],
                        customer_name=(customer_name or "")[:200],
                        created_at=utcnow(),
                    )
                )
            _ensure_tag_on_conversation(
                db,
                conversation_id=conversation_id,
                tag_key="co-sdt",
                tag_label=f"SĐT: {ph}",
                tag_color="#10b981",
            )
        elif discovered_post_id:
            existing_p = (
                db.query(CustomerPhoneIdentity)
                .filter(
                    CustomerPhoneIdentity.phone_norm == ph,
                    CustomerPhoneIdentity.discovered_post_id == discovered_post_id,
                )
                .first()
            )
            if existing_p is None:
                db.add(
                    CustomerPhoneIdentity(
                        id=f"cph_{uuid.uuid4().hex[:10]}",
                        phone_norm=ph,
                        conversation_id=None,
                        discovered_post_id=discovered_post_id,
                        channel_type="GROUP",
                        source_label=(source_label or "FB Group")[:128],
                        customer_name=(customer_name or "")[:200],
                        created_at=utcnow(),
                    )
                )

        if auto_create_deal and conversation_id and inspect(db.connection()).has_table(DealPipelineItem.__tablename__):
            existing_deal = (
                db.query(DealPipelineItem)
                .filter(DealPipelineItem.conversation_id == conversation_id)
                .first()
            )
            target_stage = "DEPOSIT_BOOKED" if is_deposit_intent else "CONSULTING"
            if existing_deal is None:
                disp_name = f"{customer_name or 'Khách Inbox'} ({ph})"[:256]
                db.flush()
                create_deal_item(
                    db,
                    customer_name=disp_name,
                    account_id=account_id or "acc_sale_1",
                    stage_key=target_stage,
                    sku=inferred_sku,
                    conversation_id=conversation_id,
                    notes=f"Tự động bắt SĐT khách trong luồng chat: {ph}",
                    idempotency_key=f"auto_phone:{ph}:{conversation_id}",
                    actor="auto_phone_capture",
                    catalog_adapter=catalog_adapter,
                )

    if commit:
        db.commit()
    else:
        db.flush()
    return phones


def get_customer_360_by_conversation(db: Session, conversation_id: str) -> dict[str, Any]:
    """
    Build Unified Customer 360 view for a conversation:
    - All normalized phone numbers captured in this thread (or dynamically scanned from messages).
    - Cross-channel linked conversations (Zalo, Pancake, Messenger, Fanpage) sharing the same phone.
    - Past Facebook Group buyer posts (`DiscoveredPost`) sharing the same phone.
    - Linked CRM Kanban Deals (`DealPipelineItem`).
    """
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        return {"phones": [], "linked_conversations": [], "linked_group_posts": [], "deals": []}

    phones: list[str] = []
    has_identity_tbl = inspect(db.connection()).has_table(CustomerPhoneIdentity.__tablename__)
    if has_identity_tbl:
        rows = (
            db.query(CustomerPhoneIdentity)
            .filter(CustomerPhoneIdentity.conversation_id == conversation_id)
            .all()
        )
        for r in rows:
            if r.phone_norm not in phones:
                phones.append(r.phone_norm)

    if not phones:
        cust_msgs = (
            db.query(Message)
            .filter(
                Message.conversation_id == conversation_id,
                Message.sender_origin == SenderOrigin.CUSTOMER.value,
            )
            .order_by(Message.created_at.desc())
            .limit(30)
            .all()
        )
        for m in cust_msgs:
            for ph in extract_vietnam_phones(m.content_text):
                if ph not in phones:
                    phones.append(ph)
        if phones and has_identity_tbl:
            for ph in phones:
                capture_customer_phones_from_text(
                    db,
                    text=ph,
                    conversation_id=conv.id,
                    channel_type=conv.channel_type,
                    customer_name=conv.customer_name or "",
                    account_id=conv.account_id,
                    auto_create_deal=False,
                    commit=True,
                )

    linked_conversations: list[dict[str, Any]] = []
    linked_group_posts: list[dict[str, Any]] = []
    seen_conv_ids: set[str] = {conversation_id}
    seen_post_ids: set[str] = set()

    if phones and has_identity_tbl:
        peer_rows = (
            db.query(CustomerPhoneIdentity)
            .filter(CustomerPhoneIdentity.phone_norm.in_(phones))
            .order_by(CustomerPhoneIdentity.created_at.desc())
            .all()
        )
        for pr in peer_rows:
            if pr.conversation_id and pr.conversation_id not in seen_conv_ids:
                peer_conv = db.get(Conversation, pr.conversation_id)
                if peer_conv is not None:
                    seen_conv_ids.add(peer_conv.id)
                    linked_conversations.append(
                        {
                            "conversation_id": peer_conv.id,
                            "customer_name": peer_conv.customer_name or peer_conv.external_thread_id,
                            "channel_type": peer_conv.channel_type,
                            "lead_outcome": peer_conv.lead_outcome or "QUALIFIED",
                            "phone": pr.phone_norm,
                        }
                    )
            if pr.discovered_post_id and pr.discovered_post_id not in seen_post_ids:
                p_obj = db.get(DiscoveredPost, pr.discovered_post_id)
                if p_obj is not None:
                    seen_post_ids.add(p_obj.id)
                    linked_group_posts.append(
                        {
                            "post_id": p_obj.id,
                            "group_id": p_obj.group_id,
                            "snippet": (p_obj.content_text or "")[:110],
                            "post_url": p_obj.post_url or "",
                            "phone": pr.phone_norm,
                        }
                    )

        # Also scan DiscoveredPosts containing the phone even if scanned before v2.2
        for ph in phones:
            for p_obj in (
                db.query(DiscoveredPost)
                .filter(DiscoveredPost.content_text.ilike(f"%{ph[-7:]}%"))
                .limit(10)
                .all()
            ):
                if p_obj.id not in seen_post_ids and ph in extract_vietnam_phones(p_obj.content_text):
                    seen_post_ids.add(p_obj.id)
                    linked_group_posts.append(
                        {
                            "post_id": p_obj.id,
                            "group_id": p_obj.group_id,
                            "snippet": (p_obj.content_text or "")[:110],
                            "post_url": p_obj.post_url or "",
                            "phone": ph,
                        }
                    )

    deals_out: list[dict[str, Any]] = []
    if inspect(db.connection()).has_table(DealPipelineItem.__tablename__):
        deal_rows = (
            db.query(DealPipelineItem)
            .filter(DealPipelineItem.conversation_id == conversation_id)
            .order_by(DealPipelineItem.updated_at.desc())
            .all()
        )
        for d in deal_rows:
            deals_out.append(
                {
                    "id": d.id,
                    "stage_key": d.stage_key,
                    "sku": d.sku or "",
                    "deal_value_vnd": int(d.deal_value_vnd or 0),
                }
            )

    return {
        "phones": phones,
        "linked_conversations": linked_conversations,
        "linked_group_posts": linked_group_posts,
        "deals": deals_out,
    }


# ==================== B1: EMVCo VietQR + Pure-Python ISO-18004 QR + Deposit Voucher PNG ====================


def _tlv(tag: str, value: str) -> str:
    return f"{tag}{len(value):02d}{value}"


def crc16_ccitt_false(payload_ascii: str) -> str:
    """Compute EMVCo / NAPAS 247 CRC-16/CCITT-FALSE (`poly=0x1021, init=0xFFFF`)."""
    crc = 0xFFFF
    for b in payload_ascii.encode("ascii"):
        crc ^= b << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def _ascii_clean_memo(raw: str, max_len: int = 45) -> str:
    norm = unicodedata.normalize("NFKD", (raw or "").replace("đ", "d").replace("Đ", "D"))
    clean = norm.encode("ascii", "ignore").decode("ascii").upper()
    clean = re.sub(r"[^A-Z0-9 -]+", " ", clean)
    return " ".join(clean.split())[:max_len]


def build_emvco_vietqr_payload(
    *,
    bank_bin: str,
    account_no: str,
    amount_vnd: int,
    memo: str,
) -> str:
    """Build official NAPAS 247 Dynamic EMVCo VietQR string (`QRIBFTTA`)."""
    clean_bin = re.sub(r"\D+", "", bank_bin or "")
    clean_acc = re.sub(r"[^A-Za-z0-9]+", "", account_no or "")
    if len(clean_bin) != 6:
        raise ValueError("Mã BIN ngân hàng phải gồm đúng 6 chữ số (VD: 970422 cho MBBank).")
    if not (6 <= len(clean_acc) <= 24):
        raise ValueError("Số tài khoản ngân hàng không hợp lệ (6–24 ký tự).")
    amt = int(amount_vnd)
    if amt < 10_000:
        raise ValueError("Số tiền tạo VietQR tối thiểu là 10.000đ.")

    beneficiary = _tlv("00", clean_bin) + _tlv("01", clean_acc)
    consumer_acct_info = _tlv("00", "A000000727") + _tlv("01", beneficiary) + _tlv("02", "QRIBFTTA")
    clean_memo = _ascii_clean_memo(memo, max_len=45)
    add_data = _tlv("08", clean_memo) if clean_memo else ""

    parts = [
        _tlv("00", "01"),
        _tlv("01", "12"),  # Dynamic QR (with amount)
        _tlv("38", consumer_acct_info),
        _tlv("53", "704"),  # VND
        _tlv("54", str(amt)),
        _tlv("58", "VN"),
    ]
    if add_data:
        parts.append(_tlv("62", add_data))
    without_crc = "".join(parts) + "6304"
    return without_crc + crc16_ccitt_false(without_crc)


# Minimal deterministic ISO/IEC 18004 QR Code Matrix (Versions 1..9, EC Level L, Byte Mode)
_QR_V_SPECS_L: dict[int, tuple[int, int, int, int, tuple[int, ...]]] = {
    # version: (total_data_cw, ec_cw_per_block, num_blocks, data_cw_per_block, alignment_centers)
    1: (19, 7, 1, 19, ()),
    2: (34, 10, 1, 34, (6, 18)),
    3: (55, 15, 1, 55, (6, 22)),
    4: (80, 20, 1, 80, (6, 26)),
    5: (108, 26, 1, 108, (6, 30)),
    6: (136, 18, 2, 68, (6, 34)),
    7: (156, 20, 2, 78, (6, 22, 38)),
    8: (194, 24, 2, 97, (6, 24, 42)),
    9: (232, 30, 2, 116, (6, 26, 46)),
}

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(nsym: int) -> list[int]:
    g = [1]
    for i in range(nsym):
        nxt = [0] * (len(g) + 1)
        root = _GF_EXP[i]
        for j, coef in enumerate(g):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        g = nxt
    return g


def _rs_encode(data_cw: list[int], nsym: int) -> list[int]:
    gen = _rs_generator_poly(nsym)
    rem = [0] * nsym
    for b in data_cw:
        factor = b ^ rem[0]
        rem = rem[1:] + [0]
        if factor != 0:
            for j in range(nsym):
                rem[j] ^= _gf_mul(gen[j + 1], factor)
    return rem


def encode_qr_matrix_l(payload: str) -> list[list[bool]]:
    """Encode an ASCII/UTF-8 string into an ISO/IEC 18004 QR Code boolean matrix (Level L, Mask 0)."""
    raw_bytes = payload.encode("utf-8")
    n_bytes = len(raw_bytes)
    version = 0
    for v, (total_data, _ec, _nb, _dpb, _al) in _QR_V_SPECS_L.items():
        if n_bytes + 2 <= total_data:
            version = v
            break
    if version == 0:
        raise ValueError("Payload too long for QR Version 1..9")

    total_data, ec_per_blk, num_blks, data_per_blk, align_centers = _QR_V_SPECS_L[version]
    bits: list[int] = [0, 1, 0, 0]  # Byte mode (0100)
    for shift in range(7, -1, -1):
        bits.append((n_bytes >> shift) & 1)
    for b in raw_bytes:
        for shift in range(7, -1, -1):
            bits.append((b >> shift) & 1)
    max_bits = total_data * 8
    bits.extend([0] * min(4, max_bits - len(bits)))
    while len(bits) % 8 != 0:
        bits.append(0)
    data_codewords = [
        sum(bits[i + k] << (7 - k) for k in range(8))
        for i in range(0, len(bits), 8)
    ]
    pad_seq = (0xEC, 0x11)
    pad_idx = 0
    while len(data_codewords) < total_data:
        data_codewords.append(pad_seq[pad_idx % 2])
        pad_idx += 1

    blocks_data: list[list[int]] = []
    blocks_ec: list[list[int]] = []
    for bi in range(num_blks):
        chunk = data_codewords[bi * data_per_blk : (bi + 1) * data_per_blk]
        blocks_data.append(chunk)
        blocks_ec.append(_rs_encode(chunk, ec_per_blk))

    final_cw: list[int] = []
    for col in range(data_per_blk):
        for blk in blocks_data:
            final_cw.append(blk[col])
    for col in range(ec_per_blk):
        for blk in blocks_ec:
            final_cw.append(blk[col])

    size = 17 + 4 * version
    grid: list[list[bool | None]] = [[None] * size for _ in range(size)]
    is_func: list[list[bool]] = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = dark
            is_func[r][c] = True

    def _place_finder(top: int, left: int) -> None:
        for dy in range(-1, 8):
            for dx in range(-1, 8):
                r, c = top + dy, left + dx
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dy <= 6 and 0 <= dx <= 6
                    on_border = dy in (0, 6) or dx in (0, 6)
                    in_core = 2 <= dy <= 4 and 2 <= dx <= 4
                    _set_func(r, c, in_outer and (on_border or in_core))

    _place_finder(0, 0)
    _place_finder(0, size - 7)
    _place_finder(size - 7, 0)

    for i in range(8, size - 8):
        _set_func(6, i, i % 2 == 0)
        _set_func(i, 6, i % 2 == 0)

    for cy in align_centers:
        for cx in align_centers:
            if (cy == 6 and cx == 6) or (cy == 6 and cx == size - 7) or (cy == size - 7 and cx == 6):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    dist = max(abs(dy), abs(dx))
                    _set_func(cy + dy, cx + dx, dist in (0, 2))

    # Reserve format info areas & dark module
    for i in range(9):
        if not is_func[8][i]:
            _set_func(8, i, False)
        if not is_func[i][8]:
            _set_func(i, 8, False)
    for i in range(8):
        if not is_func[8][size - 1 - i]:
            _set_func(8, size - 1 - i, False)
        if not is_func[size - 1 - i][8]:
            _set_func(size - 1 - i, 8, False)
    _set_func(size - 8, 8, True)

    if version >= 7:
        rem_v = version
        for _ in range(12):
            rem_v = (rem_v << 1) ^ (0x1F25 if (rem_v & 0x800) else 0)
        v_bits = (version << 12) | (rem_v & 0xFFF)
        for i in range(18):
            bit_dark = bool((v_bits >> i) & 1)
            a, b_pos = i // 3, (size - 11) + (i % 3)
            _set_func(a, b_pos, bit_dark)
            _set_func(b_pos, a, bit_dark)

    stream_bits: list[int] = []
    for cw in final_cw:
        for shift in range(7, -1, -1):
            stream_bits.append((cw >> shift) & 1)

    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[r][c]:
                    bit_val = bool(stream_bits[bit_idx]) if bit_idx < len(stream_bits) else False
                    bit_idx += 1
                    # Apply Mask 0: invert when (r + c) % 2 == 0
                    if (r + c) % 2 == 0:
                        bit_val = not bit_val
                    grid[r][c] = bit_val
        upward = not upward
        col -= 2

    # Format info for Level L (01) + Mask 0 (000) -> 0x77C4
    fmt_bits = 0x77C4
    for i in range(6):
        _set_func(8, i, bool((fmt_bits >> (14 - i)) & 1))
    _set_func(8, 7, bool((fmt_bits >> 8) & 1))
    _set_func(8, 8, bool((fmt_bits >> 7) & 1))
    _set_func(7, 8, bool((fmt_bits >> 6) & 1))
    for i in range(6):
        _set_func(5 - i, 8, bool((fmt_bits >> (5 - i)) & 1))
    for i in range(8):
        _set_func(8, size - 1 - i, bool((fmt_bits >> i) & 1))
    for i in range(7):
        _set_func(size - 7 + i, 8, bool((fmt_bits >> (14 - i)) & 1))

    return [[bool(cell) for cell in row] for row in grid]


def get_vietqr_bank_config(db: Session) -> dict[str, str]:
    default_cfg = {
        "bank_bin": "970422",
        "bank_short_name": "MBBank",
        "account_no": "",
        "account_name": "HO KINH DOANH CITI LAP",
    }
    row = db.get(SystemFlag, VIETQR_SETTING_KEY)
    if row and row.value:
        try:
            loaded = json.loads(row.value)
            if isinstance(loaded, dict):
                default_cfg.update({k: str(v) for k, v in loaded.items() if k in default_cfg})
        except Exception:
            pass
    return default_cfg


def save_vietqr_bank_config(
    db: Session,
    *,
    bank_bin: str,
    account_no: str,
    account_name: str,
) -> dict[str, str]:
    clean_bin = re.sub(r"\D+", "", bank_bin or "")
    clean_acc = re.sub(r"[^A-Za-z0-9]+", "", account_no or "")
    clean_holder = _ascii_clean_memo(account_name or "CITI LAP", max_len=50)
    if len(clean_bin) != 6 or not (6 <= len(clean_acc) <= 24):
        raise ValueError("Vui lòng chọn Ngân hàng hợp lệ và nhập Số tài khoản (6–24 ký tự).")
    short_name = next((b["short_name"] for b in VIETQR_BANKS if b["bin"] == clean_bin), clean_bin)
    cfg = {
        "bank_bin": clean_bin,
        "bank_short_name": short_name,
        "account_no": clean_acc,
        "account_name": clean_holder or "CITI LAP",
    }
    row = db.get(SystemFlag, VIETQR_SETTING_KEY)
    if row is None:
        row = SystemFlag(key=VIETQR_SETTING_KEY, value=json.dumps(cfg, ensure_ascii=False)[:256], updated_at=utcnow())
        db.add(row)
    else:
        row.value = json.dumps(cfg, ensure_ascii=False)[:256]
        row.updated_at = utcnow()
    db.commit()
    return cfg


def _fmt_vnd_dots(amount: int) -> str:
    return f"{int(amount):,}".replace(",", ".") + " VND"


def generate_vietqr_deposit_card(
    db: Session,
    *,
    sku: str,
    deposit_amount_vnd: int,
    catalog_adapter: CatalogAdapter,
    conversation_id: str | None = None,
    customer_phone: str = "",
    bank_bin_override: str = "",
    account_no_override: str = "",
    account_name_override: str = "",
) -> dict[str, Any]:
    """
    Generate a Truth-Guardrail-verified CitiLap Deposit / Payment Voucher PNG with an embedded
    EMVCo NAPAS 247 VietQR matrix, store it in `MediaFolder('fld_showroom')`, and optionally update CRM Kanban.
    """
    if catalog_adapter.is_stale():
        raise ValueError("Kho máy đang cũ (CATALOG_STALE) — vui lòng làm mới kho trước khi tạo phiếu cọc.")
    snap = catalog_adapter.get_snapshot()
    clean_sku = (sku or "").strip()
    item = snap.items_by_sku.get(clean_sku) if (snap and clean_sku) else None
    if item is None or item.status != "CON_HANG":
        raise ValueError(f"Mã máy '{clean_sku}' hiện không còn sẵn hàng (CON_HANG) nên không thể nhận cọc!")

    full_price = int(item.price_vnd or 0)
    dep = int(deposit_amount_vnd or 0)
    if dep < 100_000 or dep > full_price:
        raise ValueError(
            f"Số tiền cọc/thanh toán phải từ 100.000đ đến tối đa giá niêm yết chuẩn kho ({_fmt_vnd_dots(full_price)})."
        )

    cfg = get_vietqr_bank_config(db)
    bank_bin = (bank_bin_override or cfg["bank_bin"]).strip()
    acc_no = (account_no_override or cfg["account_no"]).strip()
    acc_name = (account_name_override or cfg["account_name"]).strip()
    if not acc_no:
        raise ValueError("Chưa cấu hình Số tài khoản nhận cọc. Hãy nhập STK ngân hàng ngay bên dưới 1 lần để lưu!")
    if account_no_override.strip():
        cfg = save_vietqr_bank_config(db, bank_bin=bank_bin, account_no=acc_no, account_name=acc_name)
    bank_short = next((b["short_name"] for b in VIETQR_BANKS if b["bin"] == cfg["bank_bin"]), cfg["bank_short_name"])

    phones = extract_vietnam_phones(customer_phone)
    if not phones and conversation_id:
        phones = get_customer_360_by_conversation(db, conversation_id).get("phones") or []
    phone_suffix = phones[0][-6:] if phones else ""
    memo = _ascii_clean_memo(f"COC {item.sku} {phone_suffix}".strip(), max_len=42)

    emv_payload = build_emvco_vietqr_payload(
        bank_bin=cfg["bank_bin"],
        account_no=cfg["account_no"],
        amount_vnd=dep,
        memo=memo,
    )
    qr_matrix = encode_qr_matrix_l(emv_payload)

    # Render branded 760x880 Deposit Card PNG via Pillow
    w, h = 760, 880
    img = Image.new("RGB", (w, h), (15, 23, 42))
    draw = ImageDraw.Draw(img)
    font_lg = ImageFont.load_default()

    # Header bar
    draw.rounded_rectangle((24, 24, w - 24, h - 24), radius=20, fill=(30, 41, 59), outline=(245, 158, 11), width=2)
    draw.rounded_rectangle((44, 44, w - 44, 126), radius=12, fill=(245, 158, 11))
    if CITILAP_LOGO_PNG_PATH.is_file():
        try:
            with Image.open(CITILAP_LOGO_PNG_PATH) as logo_raw:
                logo = logo_raw.convert("RGBA").resize((52, 52))
                img.paste(logo, (60, 59), logo)
        except Exception:
            pass
    draw.text((126, 58), "PHIEU GIU MAY & DAT COC VIETQR - CITILAP.VN", fill=(15, 23, 42), font=font_lg)
    draw.text((126, 84), f"Ma may: { _ascii_clean_memo(item.model_name, 42) } ({item.sku})", fill=(15, 23, 42), font=font_lg)

    # White QR container centered
    mod_count = len(qr_matrix)
    quiet = 4
    scale = max(6, min(10, 340 // (mod_count + quiet * 2)))
    qr_px = (mod_count + quiet * 2) * scale
    qr_x = (w - qr_px) // 2
    qr_y = 152
    draw.rounded_rectangle((qr_x - 14, qr_y - 14, qr_x + qr_px + 14, qr_y + qr_px + 14), radius=14, fill=(255, 255, 255))
    for r_idx, row in enumerate(qr_matrix):
        for c_idx, is_dark in enumerate(row):
            if is_dark:
                x0 = qr_x + (c_idx + quiet) * scale
                y0 = qr_y + (r_idx + quiet) * scale
                draw.rectangle((x0, y0, x0 + scale - 1, y0 + scale - 1), fill=(15, 23, 42))

    info_y = qr_y + qr_px + 38
    remain_vnd = max(0, full_price - dep)
    info_lines = [
        f"NGAN HANG NHAN:  {bank_short} (NAPAS 247)",
        f"SO TAI KHOAN:    {cfg['account_no']}",
        f"CHU TAI KHOAN:   {cfg['account_name']}",
        f"SO TIEN COC:     {_fmt_vnd_dots(dep)}",
        f"NOI DUNG CK:     {memo}",
        f"GIA CHUAN KHO:   {_fmt_vnd_dots(full_price)} (Con lai khi nhan may: {_fmt_vnd_dots(remain_vnd)})",
    ]
    draw.rounded_rectangle((54, info_y - 12, w - 54, info_y + len(info_lines) * 32 + 12), radius=12, fill=(15, 23, 42), outline=(71, 85, 105), width=1)
    for idx, ln in enumerate(info_lines):
        color = (251, 191, 36) if idx in (3, 4) else (241, 245, 249)
        draw.text((74, info_y + idx * 32), ln, fill=color, font=font_lg)

    foot_y = h - 76
    draw.text((54, foot_y), get_spec_card_warranty_line()[:92], fill=(148, 163, 184), font=font_lg)
    draw.text((54, foot_y + 22), get_spec_card_showroom_line()[:92], fill=(148, 163, 184), font=font_lg)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    png_bytes = buf.getvalue()

    ensure_inbox_pro_defaults(db)
    asset = save_uploaded_media_asset(
        db,
        folder_id="fld_showroom",
        raw_bytes=png_bytes,
        original_filename=f"vietqr_{item.sku}_{dep}.png",
        title=f"VietQR Cọc {_fmt_vnd_dots(dep)} — {item.sku}",
        sku=item.sku,
    )

    if conversation_id:
        _ensure_tag_on_conversation(
            db,
            conversation_id=conversation_id,
            tag_key="da-gui-qr-coc",
            tag_label="Đã tạo QR cọc",
            tag_color="#eab308",
        )
        if inspect(db.connection()).has_table(DealPipelineItem.__tablename__):
            existing_deal = (
                db.query(DealPipelineItem)
                .filter(DealPipelineItem.conversation_id == conversation_id)
                .first()
            )
            conv = db.get(Conversation, conversation_id)
            if existing_deal is not None and existing_deal.stage_key not in ("WON", "LOST", "DEPOSIT_BOOKED"):
                move_deal_stage(
                    db,
                    deal_id=existing_deal.id,
                    to_stage="DEPOSIT_BOOKED",
                    actor="vietqr_deposit",
                    note=f"Đã sinh mã VietQR cọc {dep:,}đ cho {item.sku}",
                )
            elif existing_deal is None and conv is not None:
                create_deal_item(
                    db,
                    customer_name=conv.customer_name or conv.external_thread_id,
                    account_id=conv.account_id,
                    stage_key="DEPOSIT_BOOKED",
                    sku=item.sku,
                    conversation_id=conv.id,
                    notes=f"Đã sinh mã VietQR cọc {dep:,}đ ({memo})",
                    idempotency_key=f"vietqr:{conv.id}:{item.sku}",
                    actor="vietqr_deposit",
                    catalog_adapter=catalog_adapter,
                )
        db.commit()

    price_fmt = f"{full_price:,}".replace(",", ".") + "đ"
    dep_fmt = f"{dep:,}".replace(",", ".") + "đ"
    rem_fmt = f"{remain_vnd:,}".replace(",", ".") + "đ"
    caption = (
        f"🧾 PHIẾU GIỮ MÁY & ĐẶT CỌC CITILAP\n"
        f"• Mẫu máy: {item.model_name} ({item.sku}) — Giá chuẩn kho: {price_fmt}\n"
        f"• Số tiền đặt cọc giữ máy: {dep_fmt} (Còn lại khi nhận/kiểm máy: {rem_fmt})\n"
        f"• Ngân hàng: {bank_short} — STK: {cfg['account_no']} ({cfg['account_name']})\n"
        f"• Nội dung CK: {memo}\n"
        f"Mình quét mã VietQR đính kèm giúp em nhé, nhận được cọc hệ thống bên em xuất phiếu giữ riêng máy cho mình ngay ạ!"
    )

    return {
        "ok": True,
        "sku": item.sku,
        "model_name": item.model_name,
        "full_price_vnd": full_price,
        "deposit_amount_vnd": dep,
        "remaining_vnd": remain_vnd,
        "bank_short_name": bank_short,
        "account_no": cfg["account_no"],
        "account_name": cfg["account_name"],
        "memo": memo,
        "emv_payload": emv_payload,
        "media_asset": {
            "id": asset.id,
            "title": asset.title,
            "sku": item.sku,
            "url": f"/api/media/files/{asset.id}",
            "width": asset.width,
            "height": asset.height,
        },
        "caption_text": caption,
    }


# ==================== A4: Zalo Lead Bridge (Group Post Phone -> Zalo Reachout / Draft) ====================


def reachout_lead_via_zalo(
    db: Session,
    *,
    post: DiscoveredPost,
    catalog_adapter: CatalogAdapter,
    send_now: bool = False,
) -> dict[str, Any]:
    """
    Bridge a Facebook Group buyer post with a phone number into Zalo:
    - Enforces `STOP_ALL`.
    - Builds a Truth-Guardrail-grounded greeting referencing only verified `CON_HANG` SKU prices.
    - Creates/links a `ZALO` conversation + `CustomerPhoneIdentity` so Customer 360 links Group <-> Zalo!
    - If `send_now=True` and a `zalo_personal` connection is active (`perm_level != readonly`), looks up
      the Zalo user via `javis-zalo user find <phone>` and dispatches via `zalo_send_message`.
    """
    if is_stop_all_enabled(db):
        return {"ok": False, "error": "STOP_ALL_ACTIVE", "blocked_by_stop_all": True}

    phones = extract_vietnam_phones(post.content_text)
    if not phones:
        return {"ok": False, "error": "Bài viết này không có SĐT di động 10 số của khách."}
    phone = phones[0]

    # Build Truth-Guardrail-safe greeting
    snap = catalog_adapter.get_snapshot() if not catalog_adapter.is_stale() else None
    matched_line = ""
    try:
        rec_skus = json.loads(post.recommended_skus_json or "[]")
    except Exception:
        rec_skus = []
    if snap and rec_skus:
        it = snap.items_by_sku.get(str(rec_skus[0]))
        if it is not None and it.status == "CON_HANG":
            p_str = f"{int(it.price_vnd):,}".replace(",", ".") + "đ"
            matched_line = (
                f" Bên em hiện đang sẵn mẫu {it.model_name} ({it.specs_summary}) "
                f"giá chuẩn kho {p_str} đúng tầm nhu cầu mình đăng tìm ạ."
            )

    cust_label = (post.author_name or "anh/chị").strip()
    greeting = (
        f"Dạ chào {cust_label}, em bên CitiLap ({CITILAP_BRAND['website']}) vừa thấy bài mình đăng tìm mua laptop trên Group nên nhắn qua Zalo hỗ trợ mình xem ảnh thật máy cho tiện ạ!"
        f"{matched_line} Mình cần em gửi ảnh chi tiết 4 góc & thông số pin thực tế luôn không ạ?"
    )

    zalo_conn = (
        db.query(ExternalConnection)
        .filter(ExternalConnection.connector_type == "zalo_personal", ExternalConnection.enabled.is_(True))
        .order_by(ExternalConnection.created_at.asc())
        .first()
    )
    acc_id = (zalo_conn.account_id if zalo_conn and zalo_conn.account_id else None) or post.assigned_account_id or "acc_sale_1"
    ext_thread = f"zalo_phone:{phone}"

    conv = (
        db.query(Conversation)
        .filter(
            Conversation.channel_type == ChannelType.ZALO.value,
            Conversation.account_id == acc_id,
            Conversation.external_thread_id == ext_thread,
        )
        .first()
    )
    if conv is None:
        conv = Conversation(
            id=f"conv_zl_{uuid.uuid4().hex[:10]}",
            channel_type=ChannelType.ZALO.value,
            account_id=acc_id,
            external_thread_id=ext_thread,
            customer_name=f"{post.author_name or 'Khách Group'} ({phone})"[:200],
            source_tag=f"src:zalo_bridge:{post.group_id}",
            handoff_state=HandoffState.HUMAN_ACTIVE.value,
            handoff_version=1,
            context_version=1,
            sync_state=SyncState.READY.value,
            lead_outcome="QUALIFIED",
            created_at=utcnow(),
        )
        db.add(conv)
        db.flush()
        db.add(
            Message(
                id=f"msg_zlctx_{uuid.uuid4().hex[:10]}",
                conversation_id=conv.id,
                channel_type=ChannelType.ZALO.value,
                account_id=acc_id,
                external_msg_id=f"zl_grp_ctx_{post.id}",
                sender_origin=SenderOrigin.CUSTOMER.value,
                content_text=f"[Khách để lại SĐT {phone} trên Group {post.group_id}]\n{post.content_text}",
                created_at=utcnow(),
            )
        )

    capture_customer_phones_from_text(
        db,
        text=phone,
        conversation_id=conv.id,
        discovered_post_id=post.id,
        channel_type=ChannelType.ZALO.value,
        customer_name=post.author_name or "",
        source_label=f"Group {post.group_id}",
        account_id=acc_id,
        catalog_adapter=catalog_adapter,
        auto_create_deal=True,
        commit=False,
    )

    sent_live = False
    live_note = ""
    if send_now and zalo_conn is not None and zalo_conn.home_dir and zalo_conn.perm_level != "readonly":
        from app.connectors.zalo_mcp import run_zalo_cli_command, zalo_send_message

        ok_find, found_data, find_err = run_zalo_cli_command(zalo_conn.home_dir, ["user", "find"], positionals=[phone])
        uid = ""
        if ok_find and isinstance(found_data, dict):
            uid = str(found_data.get("uid") or found_data.get("userId") or found_data.get("id") or "").strip()
        if uid:
            send_res = zalo_send_message(db, thread_id=uid, message=greeting, connection_id=zalo_conn.id)
            if send_res.get("ok"):
                sent_live = True
                conv.external_thread_id = f"zalo:{zalo_conn.id}:{uid}"
                db.add(
                    Message(
                        id=f"msg_zlsent_{uuid.uuid4().hex[:10]}",
                        conversation_id=conv.id,
                        channel_type=ChannelType.ZALO.value,
                        account_id=acc_id,
                        external_msg_id=f"zl_out_{uuid.uuid4().hex[:8]}",
                        sender_origin=SenderOrigin.HUMAN_CHATWOOT.value,
                        content_text=greeting,
                        created_at=utcnow(),
                    )
                )
            else:
                live_note = str(send_res.get("error") or "")
        else:
            live_note = find_err or "Không tra được UID Zalo từ SĐT."

    if not sent_live:
        # Save draft greeting note if not already saved
        existing_draft = (
            db.query(Message)
            .filter(
                Message.conversation_id == conv.id,
                Message.external_msg_id == f"zl_draft_{post.id}",
            )
            .first()
        )
        if existing_draft is None:
            db.add(
                Message(
                    id=f"msg_zldrf_{uuid.uuid4().hex[:10]}",
                    conversation_id=conv.id,
                    channel_type=ChannelType.ZALO.value,
                    account_id=acc_id,
                    external_msg_id=f"zl_draft_{post.id}",
                    sender_origin=SenderOrigin.AI.value,
                    source_id=f"br:zalo_draft:{post.id}",
                    content_text=f"[GỢI Ý CHÀO ZALO SĐT {phone}]\n{greeting}",
                    created_at=utcnow(),
                )
            )

    db.add(
        AuditLog(
            actor="owner_ui",
            account_id=acc_id,
            action="ZALO_LEAD_BRIDGE",
            result="SENT_LIVE" if sent_live else "DRAFT_READY",
            details_json=json.dumps({"post_id": post.id, "phone": phone, "conversation_id": conv.id}, ensure_ascii=False),
            created_at=utcnow(),
        )
    )
    db.commit()
    return {
        "ok": True,
        "phone": phone,
        "conversation_id": conv.id,
        "sent_live": sent_live,
        "greeting_text": greeting,
        "live_note": live_note,
    }


# ==================== B2 & B4: Publish Sold-Out Sync & Golden-Hour SKU Recommender ====================


def inspect_publish_plans_stock_health(
    plans: list[PublishPlan],
    catalog_adapter: CatalogAdapter,
) -> dict[str, dict[str, Any]]:
    """Detect published/approved Group & Page posts whose referenced SKUs are now sold out (`!= CON_HANG`)."""
    snap = catalog_adapter.get_snapshot()
    items_map = snap.items_by_sku if snap else {}
    health: dict[str, dict[str, Any]] = {}
    for pp in plans:
        try:
            skus = [str(s) for s in json.loads(pp.referenced_skus_json or "[]") if str(s)]
        except Exception:
            skus = []
        sold_out = [s for s in skus if (s not in items_map or items_map[s].status != "CON_HANG")]
        active = [s for s in skus if (s in items_map and items_map[s].status == "CON_HANG")]
        needs_sync = bool(sold_out) and pp.status in ("APPROVED", "SENT", "PENDING_APPROVAL")
        health[pp.id] = {
            "referenced_skus": skus,
            "sold_out_skus": sold_out,
            "active_skus": active,
            "needs_sold_out_sync": needs_sync,
        }
    return health


def generate_sold_out_update_draft(
    db: Session,
    *,
    plan: PublishPlan,
    catalog_adapter: CatalogAdapter,
) -> dict[str, Any]:
    """Generate a Truth-Guardrail-verified comment updating customers on sold-out SKUs + suggesting current `CON_HANG` alternatives."""
    if catalog_adapter.is_stale():
        raise ValueError("Kho đang cũ (CATALOG_STALE) — hãy làm mới kho trước khi tạo cập nhật Đã bán.")
    snap = catalog_adapter.get_snapshot()
    items_map = snap.items_by_sku if snap else {}
    try:
        ref_skus = [str(s) for s in json.loads(plan.referenced_skus_json or "[]") if str(s)]
    except Exception:
        ref_skus = []
    sold_out = [s for s in ref_skus if (s not in items_map or items_map[s].status != "CON_HANG")]
    still_in = [items_map[s] for s in ref_skus if (s in items_map and items_map[s].status == "CON_HANG")]

    # Pick up to 2 replacement CON_HANG laptops
    sellable = [it for it in catalog_adapter.get_sellable_items(limit=100) if it.sku not in ref_skus]
    replacements = (still_in + sellable)[:2]

    sold_str = ", ".join(sold_out) if sold_out else "một số mã trong bài"
    lines = [
        f"📌 CẬP NHẬT TỒN KHO CITILAP: Mã ({sold_str}) trong bài hiện ĐÃ BÁN / TẠM HẾT HÀNG ạ!",
    ]
    if replacements:
        lines.append("🔥 Hiện tại quầy CitiLap đang sẵn hàng (CON_HANG) các mẫu tương đương cực đẹp:")
        for it in replacements:
            p_str = f"{int(it.price_vnd):,}".replace(",", ".") + "đ"
            lines.append(f"• {it.model_name} ({it.specs_summary}) — Giá chuẩn kho: {p_str}")
    lines.append(f"💬 Anh/chị quan tâm inbox hoặc ghé {get_spec_card_showroom_line()} để test máy trực tiếp nhé ạ!")
    draft_text = "\n".join(lines)
    return {
        "ok": True,
        "plan_id": plan.id,
        "sold_out_skus": sold_out,
        "replacement_skus": [r.sku for r in replacements],
        "draft_comment": draft_text,
    }


def recommend_golden_hour_skus(
    db: Session,
    *,
    catalog_adapter: CatalogAdapter,
    limit: int = 3,
) -> dict[str, Any]:
    """
    Recommend top `CON_HANG` SKUs to publish right now:
    - Prioritizes SKUs NOT featured in recent PublishPlans (unposted / aging stock).
    - Boosts SKUs that already have real laptop photos uploaded in `MediaAsset`!
    """
    sellable = catalog_adapter.get_sellable_items(limit=250)
    if not sellable:
        return {"ok": False, "error": "Kho hiện chưa có máy CON_HANG nào."}

    recent_plans = db.query(PublishPlan).order_by(PublishPlan.created_at.desc()).limit(30).all()
    post_freq: dict[str, int] = {}
    for pp in recent_plans:
        try:
            for s in json.loads(pp.referenced_skus_json or "[]"):
                post_freq[str(s)] = post_freq.get(str(s), 0) + 1
        except Exception:
            pass

    assets_by_sku: dict[str, list[dict[str, Any]]] = {}
    if inspect(db.connection()).has_table(MediaAsset.__tablename__):
        for a in db.query(MediaAsset).filter(MediaAsset.sku.isnot(None)).order_by(MediaAsset.created_at.desc()).all():
            clean_s = (a.sku or "").strip().upper()
            if clean_s:
                assets_by_sku.setdefault(clean_s, []).append(
                    {
                        "id": a.id,
                        "title": a.title,
                        "sku": clean_s,
                        "url": f"/api/media/files/{a.id}",
                    }
                )

    scored: list[tuple[int, Any]] = []
    for idx, it in enumerate(sellable):
        freq = post_freq.get(it.sku, 0)
        photos = assets_by_sku.get(it.sku.upper(), [])
        # Unposted gets +100, having real photos gets +25, slight diversity by order
        score = (100 - freq * 35) + (25 if photos else 0) - idx
        scored.append((score, it))
    scored.sort(key=lambda pair: pair[0], reverse=True)

    picked = [pair[1] for pair in scored[: max(1, min(3, int(limit)))]]
    attached_media: list[dict[str, Any]] = []
    for it in picked:
        for ph in assets_by_sku.get(it.sku.upper(), [])[:2]:
            if len(attached_media) < 4:
                attached_media.append(ph)

    return {
        "ok": True,
        "recommended_skus": [
            {
                "sku": it.sku,
                "model_name": it.model_name,
                "price_vnd": int(it.price_vnd or 0),
                "recent_post_count": post_freq.get(it.sku, 0),
                "photo_count": len(assets_by_sku.get(it.sku.upper(), [])),
            }
            for it in picked
        ],
        "skus_csv": ",".join(it.sku for it in picked),
        "media_assets": attached_media,
    }

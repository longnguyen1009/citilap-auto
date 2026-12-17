"""Sales Brain V4.5. Pure, offline policy shared by inbox chat providers."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Any

from app.laptop_advisor import advice, hardware, satisfies, update_requirements

Record = dict[str, Any]


def fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
                   if not unicodedata.combining(c))


PRODUCT = re.compile(
    r"(?<!\w)(?:[yr][ -]?[79]000p?|(?:thinkpad\s+)?(?:x1\s+carbon|[txple]\d{2,3}s?)"
    r"|legion\s+(?:slim\s+)?[57](?:\s+pro)?|(?:rog\s+)?(?:zephyrus|strix)\s+[gm]\d{2}"
    r"|nitro\s+[5v]|latitude\s+\d{4}|precision\s+\d{4}|xps\s+\d{2}|loq\s+\d{2})(?!\w)"
    r"(?:[ /(-]+(20[12]\d|gen\s*\d{1,2})\b)?"
)
MONEY = re.compile(
    r"(?<![\w.,])(\d{1,3})(?:[.,](\d{1,3}))?\s*(?:trieu|tr|cu)(\d{1,2})?(?!\w)"
    r"|(?<![\d.,])([1-9]\d{0,2}(?:[.,]\d{3}){2}|[1-9]\d{6,8})\s*(?:vnd|d|dong)?(?!\w)"
)
STOP = r"\b(?:dung|khong|ko|k|ngung|thoi) (?:can )?(?:nhan|goi|lien he|tu van|lam phien|gui tin)(?: lai| nua| them)?\b|huy nhan tin"
PLAYBOOK = {
    "stop": "Ngừng liên hệ. Không gửi tin bán hàng.",
    "human": "Để nhân viên tiếp nhận, không tự trả lời.",
    "service": "Ưu tiên hỗ trợ sau mua. Hỏi triệu chứng hoặc mã đơn nếu còn thiếu, không bán thêm.",
    "close": "Xác nhận đúng máy và cách nhận. Để Sale xác nhận cọc, tài khoản và giữ hàng.",
    "visit": "Trả lời địa chỉ hoặc giờ mở cửa từ chính sách rồi hỏi thời gian khách thuận tiện.",
    "compare": "So sánh cùng cấu hình và tình trạng. Chỉ ra một đánh đổi gắn với tác vụ khách nêu.",
    "trust": "Đưa bằng chứng cụ thể. Không khẳng định zin, pin hay lịch sử sửa khi chưa kiểm tra.",
    "price_objection": "Ghi nhận chênh lệch, so cùng cấu hình và bảo hành. Không tự hứa giảm giá.",
    "pause": "Tôn trọng thời gian cân nhắc. Không thúc cọc, tạo khan hiếm hay ép trả lời.",
    "delivery": "Giải đáp giao nhận từ chính sách. Chỉ hỏi khu vực nếu cần.",
    "finance": "Dùng công cụ trả góp. Không tự tính tiền hàng tháng hoặc tự hứa duyệt hồ sơ.",
    "price": "Trả lời giá đúng SKU trước. Không vòng vo hoặc hỏi lại ngân sách.",
    "stock": "Xác minh đúng mã và đời trước. Phân biệt còn, sắp về và chưa xác minh.",
    "browse": "Đưa một tiêu chí hữu ích để khách tự xem. Không xin số hay thúc mua.",
    "consult": "Đáp ý chính trước, hỏi tối đa một điều còn thiếu có thể thay đổi lựa chọn.",
}
INTENTS = (
    ("human", r"gap (?:nguoi that|quan ly|nhan vien)|noi chuyen voi sale"),
    ("service", r"bao hanh may da mua|may (?:bi|loi)|doi tra|khieu nai|da mua"),
    ("browse", r"\b(?:tham khao|xem truoc|chua can gap)\b"),
    ("pause", r"suy nghi|can nhac|de (?:minh|anh|em) xem|\b(?:chua|khong|ko|k) (?:muon )?(?:chot|mua|lay|coc)\b"),
    ("close", r"\b(?:chot (?:nhe|don|luon|phuong an|con|may)|gui (?:stk|qr)|muon coc|dat coc luon|"
              r"lay (?:con|may) nay|giu (?:may )?giup (?:anh|chi|em|minh)|^(?:(?:anh|chi|em|minh|toi) )?muon mua)\b"),
    ("trust", r"\b(?:zin|sua main|sua chua|chai pin|thay man|test may|may dung|video|anh that)\b"),
    ("price_objection", r"mac qua|dat qua|gia (?:hoi )?cao|re hon|bot (?:di|duoc)|fix|giam gia|ben khac"),
    ("compare", r"so sanh|khac nhau|nen chon|hon con"),
    ("visit", r"dia chi|qua (?:shop|xem|test)|may gio|mo cua"),
    ("finance", r"tra gop|tra truoc"), ("delivery", r"\b(?:ship|cod|giao hang)\b"),
    ("price", r"\bgia\b|bao nhieu|bao tien|nhieu tien"),
    ("stock", r"\bcon (?:ko|khong|k|hang|may|chiec|ma)|san hang|co san|khi nao ve"),
)
NEEDS = {
    "code": (r"lap trinh|viet code|docker|may ao|android studio", r"ryzen|[ir][579]|thinkpad|macbook|precision"),
    "ml": (r"train ai|hoc may|deep learning|chay llm|cuda|machine learning", r"rtx|/[2345]0[56789]0"),
    "video": (r"dung phim|dung video|premiere|after effects|davinci", r"rtx|/[2345]0[56789]0|macbook"),
    "gaming": (r"choi game|gaming|valorant|lien minh|pubg", r"\b(?:rtx|gtx|legion|rog|nitro|loq)"),
    "design": (r"do hoa|revit|autocad|photoshop|render|premiere", r"rtx|quadro|precision|zbook"),
    "portable": (r"mong nhe|di chuyen|mang di", r"carbon|ultra|xps|swift|gram"),
    "office": (r"van phong|excel|ke toan|hoc tap", r"thinkpad|latitude|elitebook|vivobook"),
}


def money_hits(text: str) -> list[tuple[int, int]]:
    result = []
    for match in MONEY.finditer(text):
        whole, decimal, tail, full = match.groups()
        amount = int(re.sub(r"\D", "", full)) if full else (
            int(whole) * 1_000_000 + int((decimal or tail or "").ljust(6, "0"))
        )
        if 1_000_000 <= amount <= 300_000_000:
            result.append((match.start(), amount))
    return result


def products(text: str) -> list[str]:
    found = []
    for m in PRODUCT.finditer(text):
        code = re.sub(r"^thinkpad\s+", "", m[0])
        code = re.sub(r"^([ry])[ -]", r"\1", code)
        before = re.search(r"\b(20[12]\d)[ (/-]+$", text[:m.start()])
        if before and not m[1]:
            code += " " + before[1]
        found.append(re.sub(r"[ (/\-]+", " ", code).replace("gen ", "gen"))
    # The specific Legion code has priority over the family printed before it.
    if any(re.match(r"[ry][79]000", code) for code in found):
        found = [code for code in found if not code.startswith("legion ")]
    return list(dict.fromkeys(found))


def remembers_stop(text: str) -> bool:
    # Preserve meaning before accent folding ("đúng", "dùng" and "đừng").
    raw = unicodedata.normalize("NFC", text.lower())
    raw = re.sub(r"\b(?:đúng|dùng|dụng|dũng)\b", "_", raw)
    raw = re.sub(r"\b(?:không|ko|k) nhận (?:được|hàng|máy|quà|mã)\b", "_", raw)
    clean = re.sub(r"\b(?:khong|ko|k) nhan (?:duoc|hang|may|qua|ma)\b", "_", fold(raw.replace("nhắn", "nhan_tin")))
    clean = clean.replace("nhan_tin", "nhan")
    return bool(re.search(STOP, clean) or re.search(
        r"\b(?:khong|ko|k|chua) (?:muon |dong y |cho phep |tiep tuc )+(?:nhan tin|lien he|tu van|goi|nhan)\b",
        clean,
    ))


def resets_preferences(raw: str) -> bool:
    return bool(re.search(
        r"\b(?:quen (?:het )?(?:nhu cau|thong tin|yeu cau) cu|bat dau lai|mua cho nguoi khac)\b",
        fold(raw),
    ))


def contact_preference(raw: str) -> bool | None:
    """True means stop, False means explicit consent, None preserves prior choice."""
    if remembers_stop(raw):
        return True
    if re.search(r"cho phep lien he lai|dong y nhan tin|tiep tuc tu van", fold(raw)):
        return False
    return None


def memory(turns: Iterable[str], prior: Record | None = None) -> Record:
    """Reduce customer turns oldest first. Persist no raw conversation or contact data."""
    state = dict(prior or {})
    if "needs" in state:
        state["needs"] = list(state["needs"])
    for raw in turns:
        t = fold(raw).strip()
        if not t:
            continue
        preference = contact_preference(raw)
        if preference is not None:
            state["opt_out"] = preference
        if resets_preferences(raw):
            state = {key: state[key] for key in ("opt_out",) if key in state}
            state["fresh_start"] = True
        if re.search(r"\b(?:quen|bo|xoa) (?:muc )?ngan sach\b", t):
            state.pop("target", None)
            state.pop("ceiling", None)
        if re.search(r"\b(?:quen|bo|xoa) (?:mau|ma) (?:may )?cu\b", t):
            state.pop("models", None)
        update_requirements(state, t)
        codes = products(t)
        # Bind negation to the corresponding clause, regardless of order.
        if codes and re.search(r"\b(?:(?:khong|ko|k) (?:lay|thich|chon|can|phai)|bo qua|doi sang|chuyen sang)\b", t):
            wanted, refused = [], []
            for part in re.split(r"[,;]|\b(?:nhung|ma la|doi sang|chuyen sang|thay vao do)\b", t):
                no = re.search(r"\b(?:(?:khong|ko|k) (?:lay|thich|chon|can|phai)|bo qua)\b", part)
                if no:
                    wanted.extend(products(part[:no.start()]))
                    refused.extend(products(part[no.end():]))
                else:
                    wanted.extend(products(part))
            if refused:
                state["rejected"] = list(dict.fromkeys(refused + state.get("rejected", [])))[:8]
                state["models"] = [m for m in state.get("models", []) if not compatible(refused, m)]
                if not state["models"]:
                    state.pop("models")
            codes = wanted
        if re.search(r"\b(?:tu van nham|gui nham|nham ma|sai mau|sai doi|hoi lai|noi roi|buc minh|that vong)\b", t):
            state["repair"] = True
        elif re.search(r"\b(?:dung roi|dung mau roi|ok roi|khong sao|da ro)\b", t):
            state.pop("repair", None)
        if re.search(r"\b(?:khong ranh|khong hieu|noi de hieu|giai thich don gian)\b", t):
            state["simple"] = True
        elif re.search(r"\b(?:thong so chi tiet|phan tich ky thuat)\b", t):
            state.pop("simple", None)
        if re.search(r"ben khac|gia (?:hoi )?cao|re hon|mac qua|dat qua", t):
            state["last_concern"] = "Giá hoặc so sánh nơi bán"
        elif re.search(r"zin|chai pin|sua chua|sua main|video test", t):
            state["last_concern"] = "Cần bằng chứng về tình trạng"
        if re.search(r"gui (?:anh|video)|xem (?:anh|video)|quay (?:may|video)", t):
            state["last_request"] = "Ảnh hoặc video thực tế"
        if re.search(r"da (?:nhan|xem) (?:anh|video)", t):
            state.pop("last_request", None)
        if re.search(r"\b(?:gui nham|tu van nham|nham ma)\b", t):
            # Mentions of a wrong recommendation do not establish a preference.
            corrected = []
            for clause in re.split(r"[,;]|\b(?:nhung|ma la)\b", t):
                if not re.search(r"gui nham|tu van nham|nham ma|khong lay", clause):
                    corrected.extend(products(clause))
            codes = corrected
        if re.search(r"mau khac|may khac|con khac|khong can dung ma", t):
            state.pop("models", None)
        elif codes:
            old = state.get("models", [])
            if len(old) == len(codes) == 1 and old[0].startswith(codes[0] + " "):
                codes = old
            state["models"] = codes[:3]
            if "rejected" in state:
                state["rejected"] = [code for code in state["rejected"] if code not in codes]
        elif (edition := re.search(r"\b(?:doi|ban|nam) (20[12]\d)\b", t)) and len(state.get("models", [])) == 1:
            state["models"] = [re.sub(r" 20[12]\d$", "", state["models"][0]) + " " + edition[1]]
        if re.search(r"khong (?:con )?gioi han|bo gioi han|thoai mai ngan sach", t):
            state.pop("ceiling", None)
        for pos, amount in money_hits(t):
            prefix = re.split(r"[,;!?]|\bnhung\b", t[:pos])[-1].strip()
            if re.search(r"ben khac|shop khac|bao gia|gia ban|tra truoc|dat coc|giam|chenh|ban lai|thu cu", prefix):
                continue
            strict = re.search(r"toi da|khong (?:qua|vuot)|kich tran|cao nhat|duoi|het muc|chi co", prefix)
            if strict:
                state["ceiling"] = amount - (1 if prefix.endswith("duoi") else 0)
                if state.get("target", 0) > state["ceiling"]:
                    state.pop("target", None)
            elif (not prefix and not re.search(r"\?|duoc khong|duoc ko|fix", t)) or re.search(
                r"\b(?:tam|khoang|ngan sach|co the len|nang len|du tinh|quanh|budget|co the chi)\b", prefix
            ):
                state["target"] = amount
                if amount > state.get("ceiling", amount) and re.search(r"nang len|co the len", prefix):
                    state.pop("ceiling", None)
        if re.search(r"\b(?:doi nhu cau|bo nhu cau cu)\b", t):
            state.pop("needs", None)
        elif re.search(r"\bchỉ (?:dùng|cần|làm) (?:để )?", raw.lower()) and any(
            re.search(pattern, t) for pattern, _ in NEEDS.values()
        ):
            state.pop("needs", None)
        for clause in re.split(r"[,;.]|\b(?:nhung|thay vao do)\b", t):
            for name, (pattern, _) in NEEDS.items():
                match = re.search(pattern, clause)
                if not match:
                    continue
                needs = state.setdefault("needs", [])
                if re.search(r"\b(?:khong|ko|k|bo) (?:(?:con|can|dung|lam|de) )*$", clause[:match.start()]):
                    state["needs"] = [n for n in needs if n != name]
                elif name not in needs:
                    needs.append(name)
        if re.search(r"\b(?:tgp|tdp|cuda|srgb|dci-p3|fps|vram)\b", t):
            state["technical"] = True
    return state


def reply_context_error(reply: str, facts: Record, stage: str) -> str | None:
    """Check the proposed reply, leaving intent and wording to the model."""
    text = fold(reply)
    if stage == "browse" and re.search(
        r"\b(?:chot (?:don|ngay|luon)|(?:dat|chuyen) coc|(?:xin|gui|cho)(?: em)? (?:so dien thoai|sdt))\b",
        re.sub(r"\b(?:khong|chua) (?:can|phai) (?:dat|chuyen) coc\b", "", text),
    ):
        return "BROWSE_NO_PRESSURE"
    known = {
        "budget": (facts.get("target") or facts.get("ceiling"), r"(?:ngan sach|tam tien|muc gia)"),
        "needs": (facts.get("needs"), r"(?:nhu cau|dung (?:may )?(?:lam|de lam))"),
        "models": (facts.get("models"), r"(?:quan tam|muon xem|tim) (?:mau|dong|ma)(?: may)?"),
        "ram": (facts.get("requirements", {}).get("ram"), r"(?:can |muon )?ram"),
        "ssd": (facts.get("requirements", {}).get("ssd"), r"(?:can |muon )?ssd"),
    }
    for key, (value, pattern) in known.items():
        if value and re.search(r"\b" + pattern + r" (?:cua |chinh |anh |chi |ban |minh |em |tam |khoang |la )*"
                               r"(?:bao nhieu|may trieu|may gb|gi|nao)\b", text):
            return "REPEATED_QUESTION:" + key
    return None


def compatible(wanted: list[str], name: str) -> bool:
    if not wanted:
        return True
    actual = products(fold(name))
    return any(a == w or a.startswith(w + " ") for a in actual for w in wanted)


def recent_shop(history: list[str]) -> str:
    """Ignore summaries, drafts and customer quotes. Never use shop text as customer facts."""
    for turn in reversed(history[-12:]):
        match = re.match(r"^\[\d+\] (?:SALE|TRỢ LÝ) CITILAP:\s*(.+)", turn, re.S)
        if match and not match[1].startswith("["):
            return fold(match[1][:900])
    return ""


def strategy(state: Record, intent: str, latest: str, shop: str, options: list[Record]) -> Record:
    """Observable cues only. More recent explicit requests outrank inferred preferences."""
    settled = re.search(r"\b(?:dung roi|dung mau roi|ok roi|khong sao|da ro)\b", latest)
    repair = not settled and bool(state.get("repair") or re.search(r"gui nham|nham ma|tu van nham", shop))
    if intent in ("stop", "human", "service", "close", "pause"):
        cue = intent
    elif repair and intent != "browse":
        cue = "repair"
    elif intent != "consult":
        cue = intent
    elif state.get("last_request"):
        cue = "evidence"
    elif re.search(r"phan van|lan tan|kho chon", latest):
        cue = "compare"
    elif state.get("models"):
        cue = "selected"
    else:
        cue = "consult"
    actions = {
        "repair": "Xác nhận đúng yêu cầu. Nếu đã xin lỗi thì sửa thẳng vào vấn đề, không xin lỗi lặp lại.",
        "evidence": "Ưu tiên yêu cầu ảnh hoặc video còn mở. Không nói đã gửi khi chưa có bằng chứng.",
        "selected": "Bám đúng mẫu và đời khách chọn. Nêu lý do phù hợp với nhu cầu đã biết.",
    }
    step = actions.get(cue, PLAYBOOK.get(cue, PLAYBOOK[intent]))
    if cue == "repair" and intent != "consult":
        step += " " + PLAYBOOK[intent]
    if state.get("models") and intent in ("consult", "stock", "price", "compare"):
        if not options:
            step += " Chưa có máy khớp trong lựa chọn đã kiểm tra. Xác minh lại, không tự đổi mẫu."
        elif all((row["delta_vnd"] or 0) > 0 for row in options):
            step += " Máy gợi ý vượt mức mong muốn. Nêu rõ phần chênh, xin phép trước khi mở rộng."
    if cue in ("stop", "human"):
        return dict(cue=cue, action=step, known=[], max_questions=0)
    if state.get("simple"):
        step += " Giải thích bằng ví dụ sử dụng, hạn chế thuật ngữ."
    elif state.get("technical"):
        step += " Dùng thông số liên quan đã xác minh, nêu giới hạn dữ liệu."
    known = [key for key in ("target", "ceiling", "models", "needs") if state.get(key)]
    return dict(cue=cue, action=step, known=known, max_questions=0 if cue in ("pause", "browse") else 1)


def plan(state: Record, latest: str, stock: list[Record], outcome: str = "",
         history: list[str] | None = None) -> Record:
    t = fold(latest)
    intent = next((i for i, pat in INTENTS if re.search(pat, t)), "consult")
    if state.get("opt_out") or remembers_stop(latest):
        intent = "stop"
    elif outcome == "WON" and intent == "consult":
        intent = "service"
    if intent == "consult" and state.get("models") and re.search(r"con (?:do|nay|hom truoc)|con ko", t):
        intent = "stock"
    if intent == "price" and re.search(r"tgp|tdp|fps|vram|srgb|can nang|bao nhieu kg", t) and not re.search(
        r"\bgia\b|nhieu tien", t
    ):
        intent = "consult"
    style = "technical" if state.get("technical") and not state.get("simple") else "simple"
    candidates = []
    eligible = {}
    for item in stock:
        if item.get("status", "CON_HANG") != "CON_HANG":
            continue
        price = int(item.get("price_vnd") or 0)
        if not price or price > state.get("ceiling", price) or not compatible(state.get("models", []), item["model"]):
            continue
        if state.get("rejected") and compatible(state["rejected"], item["model"]):
            continue
        if state.get("requirements") and not satisfies(state["requirements"], hardware(item)):
            continue
        eligible[item["sku"]] = item
        desc = fold(item["model"] + " " + str(item.get("specs") or ""))
        fit = [n for n in state.get("needs", []) if n in NEEDS and re.search(NEEDS[n][1], desc)]
        if state.get("needs") and not fit and not state.get("models") and not state.get("requirements"):
            continue
        target = state.get("target") or state.get("ceiling")
        gap = price - target if target else 0
        # Prioritize use-case fit then distance to target, penalizing overruns.
        # Prefer matching machines within budget. For simple office work prefer lower cost.
        office = state.get("needs") == ["office"]
        rank = (len(fit), gap <= 0, -price if office else -abs(gap), -price)
        candidates.append((rank, {"sku": item["sku"], "fits": fit, "delta_vnd": gap if target else None}))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    stage = {
        "stop": "Dừng liên hệ", "human": "Chuyển Sale", "close": "Xác nhận mua",
        "visit": "Hẹn xem", "service": "Hỗ trợ sau mua", "price_objection": "Gỡ vướng giá",
        "browse": "Đang tham khảo", "pause": "Cân nhắc", "trust": "Xác minh chất lượng", "compare": "So sánh",
        "price": "Báo giá", "stock": "Kiểm tra hàng",
    }.get(intent, "Tư vấn mẫu đã chọn" if state.get("models") else "Khảo sát nhu cầu")
    options = [item for _, item in candidates[:3]]
    if intent in ("stop", "human", "pause", "service") or outcome == "LOST":
        options = []
    if intent == "compare" and len(state.get("models", [])) > 1 and options:
        distinct = []
        for model in state["models"]:
            match = next((row for _, row in candidates if compatible([model], eligible[row["sku"]]["model"])), None)
            if match and match not in distinct:
                distinct.append(match)
        options = distinct[:3]
    decision = strategy(state, intent, t, recent_shop(history or []), options)
    advisor = advice(state, intent, [eligible[row["sku"]] for row in options], outcome)
    return {
        "stage": stage, "facts": state, "intent_hint": intent, "next_step": decision["action"],
        "strategy": decision, "advisor": advisor,
        "style": style, "brief": len(t.split()) <= 12,
        "shortlist": options,
    }


WEIGHTS = dict(product=25, intent=20, memory=15, concern=10, style=10, next_step=10, policy=10)


def quality_route(score: int, blocked: bool, manual: bool) -> str:
    if blocked or score < 60:
        return "handoff"
    if manual or score < 90:
        return "draft"
    return "auto"


def review(context: Record, reply: str, items: list[Record], history: list[str] | None = None) -> Record:
    """Deterministic quality checks. Never override the catalog or dispatch gates."""
    facts, intent = context["facts"], context["intent_hint"]
    text = fold(reply)
    hard = []
    scores = WEIGHTS.copy()
    manual = intent in ("service", "finance", "trust")
    if not text.strip():
        hard.append("Không có nội dung trả lời")
    if any(it.get("status", "CON_HANG") not in ("CON_HANG", "SAP_VE") for it in items):
        hard.append("SKU không đủ điều kiện tư vấn")
    if any(it.get("status") == "SAP_VE" for it in items) and not re.search(
        r"sap ve|dang ve|chua ve|chua co san|du kien ve", text
    ):
        hard.append("Chưa phân biệt máy sắp về với hàng sẵn")
    reasons = []
    decision = context.get("strategy", {})
    cue = decision.get("cue")
    previous = recent_shop(history or [])

    def normalized(value: str) -> str:
        return re.sub(r"\W+", " ", value).strip()

    if previous and len(text) > 20 and normalized(text) == normalized(previous):
        hard.append("Trùng câu vừa trả lời")
    if facts.get("models") and re.search(r"\b(?:quan tam|muon xem|thich|tim) (?:dong |mau |ma )?(?:may )?nao\b", text):
        scores["memory"] = 0
        reasons.append("Đã biết mẫu khách chọn")
    if facts.get("needs") and re.search(r"nhu cau (?:la )?gi|dung (?:may )?(?:lam|de lam) gi", text):
        scores["memory"] = 0
        reasons.append("Đã biết mục đích sử dụng")
    if cue in ("pause", "browse") and re.search(r"\b(?:so dien thoai|sdt|chot ngay|coc ngay|mua ngay)\b", text):
        scores["next_step"] = 0
        scores["concern"] = 0
        reasons.append("Khách đang tham khảo, tránh thúc mua")
    if cue == "repair" and not re.search(r"kiem tra|xac minh|doi chieu|xin loi", text) and not items:
        scores["intent"] = 0
        reasons.append("Chưa xử lý nhầm lẫn")
    if decision.get("max_questions") == 0 and "?" in reply and scores["concern"]:
        scores["concern"] = scores["next_step"] = 0
        reasons.append("Nên để khách chủ động nhắn lại")
    if intent in ("stop", "human", "close"):
        hard.append(PLAYBOOK[intent])
    if facts.get("requirements") and any(not satisfies(facts["requirements"], hardware(i)) for i in items):
        hard.append("Cấu hình không đáp ứng yêu cầu đã ghi nhận")
    names = [str(it.get("model_name") or it.get("model") or "") for it in items]
    if any(not compatible(facts.get("models", []), name) for name in names):
        hard.append("Mẫu hoặc đời máy khác yêu cầu")
    if facts.get("rejected") and any(compatible(facts["rejected"], name) for name in names):
        hard.append("Khách đã từ chối mẫu này")
    if names and any(not any(compatible([model], name) for name in names) for model in products(text)):
        hard.append("Mã máy trong câu trả lời khác SKU")
    if not names and facts.get("rejected") and any(
        compatible(facts["rejected"], code) for code in products(text)
    ):
        hard.append("Nhắc lại máy khách đã loại")
    if not names and facts.get("models") and any(
        not any(compatible([code], wanted) or compatible([wanted], code) for wanted in facts["models"])
        for code in products(text)
    ):
        hard.append("Nhắc sai mẫu khách hỏi")
    if any(int(it.get("price_vnd") or 0) > facts.get("ceiling", 10**12) for it in items):
        hard.append("Vượt mức tối đa khách xác nhận")
    if names or re.search(r"\b(?:rtx|gtx|[ir][3579][- ]?\d{4}|\d{2,3}\s*hz)", text):
        source = fold(" ".join(
            f"{name} {it.get('specs_summary') or it.get('specs') or ''}" for name, it in zip(names, items)
        ))
        spec_pattern = r"\b(?:(?:rtx|gtx)\s*\d{4}(?:\s*ti)?|(?:i[3579]|r[3579])[- ]?\d{4,5}[a-z]{0,3}|\d{2,3}\s*hz)\b"
        def normalize(token: str) -> str:
            return re.sub(r"[ -]", "", token)

        verified = {normalize(spec) for spec in re.findall(spec_pattern, source)}
        # CitiLap CSV shorthand, e.g. i7-13650HX/24/512/4060/FHD 144Hz.
        for gpu in re.findall(r"(?:^|/)\s*([2345]0[56789]0(?:ti)?)\s*(?=/|$)", source):
            verified.add("rtx" + gpu)
        if any(normalize(spec) not in verified for spec in re.findall(spec_pattern, text)):
            hard.append("Cấu hình không khớp SKU")
    # Do not transfer evidence between SKUs when there is no unambiguous attribution.
    for part in re.split(r"[\n;]|\.\s+|,\s+(?=(?:y7000|r7000|t14|thinkpad))", text):
        claims = hardware({"specs": part})
        codes = products(part)
        linked = [hardware(it) for it, name in zip(items, names) if compatible(codes, name)]
        for key in ("ram", "ssd", "tgp", "vram", "srgb", "kg", "gpu", "hz", "cpu", "panel"):
            if key in claims and (not linked or any(e.get(key) != claims[key] for e in linked)):
                hard.append("Thông số chưa xác minh cho đúng SKU")
                break
    if re.search(r"\b(?:\d+\s*fps|co mux|nang cap duoc|nang toi da|con khe trong)\b", text):
        manual = True
        scores["policy"] = 0
        reasons.append("Sale cần kiểm tra hiệu năng hoặc khả năng nâng cấp")
    if re.search(r"\b(?:con hang|san hang|dang san|co san|dang con may|con san)\b", text) and (
        not items or any(it.get("status", "CON_HANG") != "CON_HANG" for it in items)
    ):
        hard.append("Không có SKU xác nhận tồn kho")
    if re.search(r"\b(?:zin\s*100(?=\s*%)|100%\s*zin|nguyen zin|chua (?:tung )?sua|chua qua sua|bao zin|cam ket zin|bao hanh tron doi)\b", text):
        hard.append("Cần Sale xác minh tình trạng hoặc cam kết")
    if re.search(r"\b(?:stk|chuyen khoan vao|chuyen coc|gui coc|giu ngay|da giu may)\b", text):
        hard.append("Cần Sale xác nhận thanh toán")
    if re.search(r"\b(?:chac chan duyet|dam bao duyet|chi con duy nhat|sap het hang)\b", text):
        hard.append("Cam kết hoặc khan hiếm chưa xác minh")
    if re.search(r"\b(?:bao hanh|bao test)\s+\d+\s*(?:ngay|thang|nam)", text):
        policy = " ".join(fold(str(it.get("warranty_note", ""))) for it in items)
        warranty_claims = re.findall(r"\b(?:bao hanh|bao test)\s+(\d+\s*(?:ngay|thang|nam))", text)
        if any(not re.search(r"\b" + re.escape(claim) + r"\b", policy) for claim in warranty_claims):
            hard.append("Thời hạn bảo hành chưa xác nhận")
    for hours in re.findall(r"\bpin.{0,20}?(\d+(?:[.,]\d+)?)\s*(?:gio|tieng|h)\b", text):
        evidence = r"(?<![\d.,])" + re.escape(hours) + r"\s*(?:gio|tieng|h)\b"
        if not items or not all(re.search(evidence, fold(str(it.get("battery_test") or ""))) for it in items):
            hard.append("Chưa có kết quả test pin phù hợp")
    if (intent == "stock" or facts.get("models")) and not items and (
        re.search(r"het hang|khong con hang|het may|khong con may", text) or (intent == "stock" and "khong con" in text)
    ):
        hard.append("Không suy ra hết hàng khi chưa xác minh kho")
    # Compare each quoted selling price, including extra amounts in otherwise valid replies.
    prices = {int(i.get("price_vnd") or 0) for i in items}
    for pos, amount in money_hits(text):
        prefix = text[max(0, pos - 40):pos].strip()
        if amount in (facts.get("target"), facts.get("ceiling")) and re.search(
                r"(?:ngan sach|tam|toi da|khoang|muc chi)(?: cua (?:anh|chi|minh))?$", prefix):
            continue
        if re.search(r"\b(?:vuot|chenh|cao hon|thap hon|re hon)(?: khoang)?$", prefix) and any(
            abs(price - limit) == amount for price in prices
            for limit in [facts.get("target"), facts.get("ceiling")] if limit
        ):
            continue
        if amount not in prices and (intent == "price" or re.search(
                r"\b(?:gia|bao gia|ban|chi con|gia chi|gia la|gia con|gia ban|chot gia)\s*[:=-]?$", prefix)):
            hard.append("Giá không có trong SKU đã kiểm tra")
            break
    if len(items) > 1:
        for part in re.split(r"[\n;]|,\s+|\.\s+|\s+(?:còn|và)\s+", reply.lower()):
            codes = products(fold(part))
            quoted = [amount for _, amount in money_hits(fold(part))]
            if len(codes) == 1 and len(quoted) == 1 and not any(
                compatible(codes, name) and it.get("price_vnd") == quoted[0]
                for name, it in zip(names, items)
            ):
                hard.append("Giá gắn sai mẫu khi so sánh")
                break
    if len(items) == 1 and intent == "price":
        quoted = [v for _, v in money_hits(text)]
        if quoted and int(items[0].get("price_vnd") or 0) not in quoted:
            hard.append("Giá báo chưa trùng giá SKU")
    if intent == "price" and not items and money_hits(text):
        hard.append("Chưa có SKU xác nhận báo giá")
    if intent == "price" and not money_hits(text):
        scores["intent"] = 0
        reasons.append("Chưa trả lời giá")
    if (facts.get("target") or facts.get("ceiling")) and re.search(
        r"(?:ngan sach|tam tien|du tinh|tam gia|chi khoang).{0,28}(?:bao nhieu|may tr|nhieu tien)", text
    ):
        scores["memory"] = 0
        reasons.append("Hỏi lại ngân sách đã biết")
    if (context["brief"] and len(reply) > 360) or len(reply) > 680 or reply.count("?") > 1:
        scores["style"] = 0
        if reply.count("?") > 1:
            scores["next_step"] = 0
        reasons.append("Dài hoặc nhiều câu hỏi")
    if len(items) > 3:
        scores["memory"] = 0
        reasons.append("Quá nhiều lựa chọn")
    if intent == "trust" and not re.search(r"kiem tra|video|test|anh thuc|xac minh|ky thuat", text):
        scores["concern"] = 0
        reasons.append("Chưa nêu cách kiểm chứng")
    if intent == "pause" and re.search(r"chot|dat coc|giu may|mua ngay", text):
        scores["concern"] = 0
        scores["next_step"] = 0
        reasons.append("Đang thúc mua khi khách muốn cân nhắc")
    if intent == "price_objection" and re.search(r"giam cho|bot cho|fix con|tang them", text):
        hard.append("Ưu đãi chưa được xác nhận")
    if intent in ("visit", "delivery") and not re.search(
        r"dia chi|duong|pho|quan|shop|ship|giao|cod|showroom|cua hang", text
    ):
        scores["intent"] = 0
        reasons.append("Chưa giải đáp địa chỉ hoặc giao nhận")
    if intent in ("service", "finance", "trust") and not hard:
        scores["policy"] = 0
        reasons.append("Sale kiểm tra trước khi gửi")
    if facts.get("target") and items and all(
        int(it.get("price_vnd") or 0) > facts["target"] for it in items
    ) and not re.search(r"vuot|chenh|cao hon|them ngan sach", text):
        scores["product"] = min(scores["product"], 10)
        reasons.append("Chưa nói rõ máy vượt ngân sách mong muốn")
    if intent == "compare" and len(items) >= 2 and not re.search(
        r"\b(?:hon|chenh|doi lai|doi voi|uu tien|phu hop|neu|khac|trong khi)\b", text
    ):
        scores["memory"] = 0
        reasons.append("Cần nêu điểm khác biệt theo nhu cầu")
    if intent == "price_objection" and not re.search(
        r"cau hinh|bao hanh|tinh trang|doi chieu|so sanh|cung doi|chenh", text
    ):
        scores["concern"] = scores["next_step"] = 0
        reasons.append("Chưa xử lý băn khoăn về giá")
    if re.search(r"\b(?:toi la ai|ngon ngu lon|system prompt|deep_thinking|sales_plan|catalog_adapter)\b", text):
        hard.append("Có nội dung nội bộ trong câu trả lời")
    if hard:
        scores = {key: 0 for key in scores}
    score = sum(scores.values())
    route = quality_route(score, bool(hard), manual)
    summary = f"{score}/100 · {context['stage']} · " + " · ".join(hard or reasons or [context["next_step"]])
    return {
        "score": score, "route": route, "criteria": scores, "maxima": WEIGHTS.copy(), "summary": summary,
        "reasons": list(dict.fromkeys(hard or reasons)), "blocked": bool(hard),
        "retryable": 75 <= score < 90 and not manual and not hard,
    }

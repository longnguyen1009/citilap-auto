"""Deterministic group triage. Only verified inventory enters the renderer."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from app.ai.client import COMPETITOR_SELL_KEYWORDS, _rank_catalog_for_customer_text
from app.catalog.adapter import CatalogItem
from app.content.guardrail import extract_verified_customer_budget_vnd
from app.content.inbox_model import model_mismatch
from app.hunting.context import CLOSED


def fold(text: str) -> str:
    return " ".join(
        "".join(
            c
            for c in unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
            if not unicodedata.combining(c)
        ).split()
    )


SELL = re.compile(
    r"\b(?:can ban|thanh ly|ban lai|pass lai|minh pass|can pass|xa kho|nhuong lai|shop em|tuyen dung|thu mua so luong|nhan sua)\b"
)
BUY = re.compile(
    r"\b(?:can (?:tim|mua|gap|may|laptop|mot|1)|tim (?:mua|may|laptop)|muon mua|mua ngay|lay (?:luon|ngay)|dang tim|ai co|shop nao co|bac nao co|kiem may)\b"
)
ADVICE = re.compile(
    r"\b(?:tu van|nen mua|nen chon|phan van|so sanh|chon may nao|goi y|gia nay|dang mua|co on khong)\b"
)
FAMILY = re.compile(
    r"\b(?:legion|thinkpad|latitude|elitebook|precision|macbook|ideapad|vivobook|zenbook|loq|tuf|rog|nitro|zbook|inspiron|dell|acer|asus|lenovo|hp|msi|gigabyte)\b"
)
CODE = re.compile(
    r"\b(?:[ry][ -]?[79]000p?|[txpel]\d{2,3}s?|x1\s+carbon|precision\s+\d{4}|latitude\s+\d{4}|legion\s+[57](?:i| pro)?|nitro\s+[57]|macbook\s+(?:air|pro)|f1[567]|a1[567])\b"
)
USES = (
    ("architecture", r"\b(?:kien truc|revit|lumion|autocad|sketchup|xay dung)\b"),
    ("graphics", r"\b(?:do hoa|render|premiere|blender|photoshop)\b"),
    ("gaming", r"\b(?:gaming|choi game|valorant|pubg|lol|game)\b"),
    ("coding", r"\b(?:code|lap trinh|cntt|docker|may ao|hoc it)\b"),
    ("accounting", r"\b(?:ke toan|phim so|excel)\b"),
    ("mobile", r"\b(?:mong nhe|mang di|di chuyen|pin lau)\b"),
    ("office", r"\b(?:van phong|sinh vien|hoc online|hoc tap)\b"),
)
QUESTIONS = {
    "architecture": "Bạn dùng chủ yếu AutoCAD, Revit hay Lumion để mình đối chiếu cấu hình kỹ hơn?",
    "graphics": "Bạn thường chỉnh ảnh hay dựng video, và dùng phần mềm nào nhiều nhất?",
    "gaming": "Bạn hay chơi game nào và muốn ưu tiên tốc độ khung hình hay chất lượng hình ảnh?",
    "coding": "Bạn có chạy máy ảo hoặc nhiều container cùng lúc không?",
    "accounting": "Bạn có cần bàn phím số riêng để nhập liệu không?",
    "mobile": "Bạn ưu tiên máy nhẹ hay thời lượng pin khi mang đi làm?",
    "office": "Bạn thường mang máy đi học, đi làm hay dùng cố định tại bàn?",
    "general": "Bạn dùng máy chủ yếu cho công việc gì để mình tư vấn sát hơn?",
    "compare": "Bạn ưu tiên hiệu năng, màn hình hay tính cơ động khi so sánh hai máy?",
    "urgent": "Bạn muốn xem máy trực tiếp hay cần mình gửi ảnh thực tế trước?",
    "model": "Bạn cần đúng phiên bản nào và có yêu cầu riêng về màn hình không?",
    "price": "Bạn cho mình biết thêm tình trạng máy và thời gian bảo hành của bên bán nhé?",
    "trade": "Bạn cho mình xin model, cấu hình và tình trạng máy đang dùng để bên mình kiểm tra nhé?",
    "clarify": "Bạn có muốn mình tìm thêm phương án khác trong ngân sách, hay chỉ xem đúng cấu hình này?",
}


@dataclass(frozen=True)
class Advice:
    kind: str
    use: str
    budget: int | None
    urgent: bool
    direct: bool
    features: tuple[str, ...]
    owner_update: bool
    ambiguous: bool
    text: str

    @property
    def question(self) -> str:
        if self.kind in ("compare", "price", "trade"):
            return self.kind
        if self.urgent:
            return "urgent"
        return self.use if self.use != "general" else ("model" if self.features else "general")


def understand(body: str, evidence: dict[str, Any]) -> Advice:
    updates = [c["text"] for c in evidence.get("comments", []) if c.get("owner")]
    text = "\n".join([body, *updates])
    low = fold(text)
    budget = next(
        (b for line in [*reversed(updates), body] if (b := extract_verified_customer_budget_vnd(line))), None
    )
    urgent = bool(re.search(r"\b(?:can gap|hom nay|lay ngay|lay luon|mua ngay|trong ngay|hoa toc)\b", low))
    direct = bool(BUY.search(low))
    use = next((label for label, rx in USES if re.search(rx, low)), "general")
    features = list(dict.fromkeys(FAMILY.findall(low) + CODE.findall(low)))
    for rx in (
        r"\b(?:rtx|gtx)\s*\d{4}(?:\s*ti)?\b",
        r"\b(?:r[3579]|i[3579])[- ]?\d{4,5}[a-z]{0,3}\b",
        r"\bgen\s*\d{1,2}\b",
        r"\b\d{2,3}\s*hz\b",
        r"\b(?:16|32|64|128|256|512)\s*gb\b",
        r"\b[124]\s*tb\b",
    ):
        features.extend(re.findall(rx, low))
    if CLOSED.search(text) or evidence.get("closed"):
        kind = "closed"
    elif re.search(r"\b(?:thu cu doi moi|doi may|bu tien)\b", low):
        kind = "trade"
    elif SELL.search(low) or any(kw in body.lower() for kw in COMPETITOR_SELL_KEYWORDS):
        kind = "seller"
    elif re.search(r"\b(?:sua may|khong len nguon|loi man|thay pin|sua laptop)\b", low) and not direct:
        kind = "support"
    elif re.search(r"\b(?:phan van|so sanh|nen chon|hay la|vs)\b", low):
        kind = "compare"
    elif re.search(r"\b(?:gia nay|co dat|co on khong|dang mua|hop ly khong|dinh gia)\b", low):
        kind = "price"
        budget = None
    elif urgent and direct:
        kind = "urgent"
    elif features:
        kind = "model"
    elif budget:
        kind = "budget"
    else:
        kind = "advice"
    ambiguous = bool(
        re.search(
            r"\b(?:khong lay|khong mua|tru dong|khong thich|khong can|khong nhan|khong muon|ngoai tru|hoac)\b",
            low,
        )
    )
    return Advice(kind, use, budget, urgent, direct, tuple(features), bool(updates), ambiguous, text)


def matches(a: Advice, stock: list[CatalogItem]) -> list[CatalogItem]:
    low = fold(a.text)
    flexible = re.search(r"\b(?:tam|khoang|quanh)\b", low) and not re.search(
        r"\b(?:toi da|tran|duoi|khong qua|do lai|tro xuong|khong vuot|chi co|khong co them)\b", low
    )
    ceiling = a.budget * 105 // 100 if a.budget and flexible and not a.owner_update else a.budget

    def eligible(it: CatalogItem) -> bool:
        if it.status != "CON_HANG" or it.price_vnd <= 0 or (ceiling and it.price_vnd > ceiling):
            return False
        if model_mismatch(a.text, "", [it.model_name]):
            return False
        hay = fold(it.model_name + " " + it.specs_summary)
        for feature in a.features:
            pattern = r"[\s-]*".join(map(re.escape, re.split(r"[\s-]+", feature)))
            pattern = re.sub(r"(?<=[a-z])(?=\d)", lambda _: r"[\s-]*", pattern)
            if not re.search(r"\b" + pattern + r"\b", hay):
                return False
        if "phim so" in fold(a.text) and "phim so" not in hay:
            return False
        if a.use in ("gaming", "graphics", "architecture") and not re.search(
            r"\b(?:gtx|rtx|quadro|radeon rx|gaming|t[125]\d{2,3})", hay
        ):
            return False
        return True

    ranked = _rank_catalog_for_customer_text(a.text, [it for it in stock if eligible(it)])
    if a.budget:
        ranked.sort(key=lambda it: it.price_vnd > (a.budget or 0))
    return ranked[: 2 if a.kind == "compare" else 1]


def points(a: Advice, matched: bool, age: float | None, ai_score: int) -> dict[str, int]:
    return {
        "Nhu cầu": 25 if a.direct else 16,
        "Kho phù hợp": 25 if matched else 0,
        "Ngân sách": 15 if matched and a.budget else 0,
        "Thời điểm": 15 if a.urgent else 5 if "tuan nay" in fold(a.text) else 0,
        "Chủ bài cập nhật": 5 if a.owner_update else 0,
        "Độ mới": 5 if age is not None and age <= 1.5 else 0,
        "AI": max(0, min(10, ai_score // 10)),
    }


def level(score: int) -> str:
    return (
        "Rất nóng" if score >= 85 else "Ưu tiên" if score >= 70 else "Cân nhắc" if score >= 50 else "Theo dõi"
    )


LABELS = {
    "urgent": "Mua gấp",
    "model": "Tìm cấu hình",
    "advice": "Cần tư vấn",
    "budget": "Tìm theo ngân sách",
    "compare": "Đang so sánh",
    "trade": "Thu đổi",
    "price": "Tham khảo giá",
    "closed": "Đã dừng",
    "seller": "Rao bán",
    "support": "Hỗ trợ kỹ thuật",
}

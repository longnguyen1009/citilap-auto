"""Sales coaching patterns. Only fixed, reviewable examples may enter the shared KB."""
from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Any

from app.brain.sales_brain import fold, plan

# (intent, example customer question, example answer, human response signals)
LESSONS = {
    "verify": (
        "trust", "Máy zin không, có video test máy không?",
        "Em sẽ nhờ kỹ thuật kiểm tra đúng chiếc mình đang xem. Anh chị muốn xem kỹ phần nào trong video ạ?",
        ("video", "kiem tra", "test", "anh that"),
    ),
    "price": (
        "price_objection", "Shop khác bán rẻ hơn, bên mình có giảm giá không?",
        "Anh chị gửi em cấu hình bên đó nhé. Em so cùng đời máy, tình trạng và bảo hành để mình dễ chọn.",
        ("cau hinh", "bao hanh", "tinh trang", "so sanh"),
    ),
    "visit": (
        "visit", "Mình qua shop xem máy được không?",
        "Mình định ghé lúc nào ạ? Em kiểm tra chiếc mình quan tâm trước để anh chị đỡ mất công đi lại.",
        ("may gio", "luc nao", "thoi gian", "khi nao", "hen"),
    ),
    "pause": (
        "pause", "Để mình suy nghĩ thêm nhé.",
        "Dạ, mình cứ cân nhắc nhé. Nếu cần so thêm hai cấu hình, anh chị cứ nhắn em ạ.",
        ("can nhac", "thoai mai", "khi nao can", "cu nhan"),
    ),
    "delivery": (
        "delivery", "Shop có ship COD về tỉnh không?",
        "Mình ở khu vực nào để em kiểm tra cách giao và phí vận chuyển phù hợp ạ?",
        ("khu vuc", "tinh nao", "quan nao", "phi ship", "dia chi"),
    ),
    "compare": (
        "compare", "So sánh giúp mình hai cấu hình này.",
        "Mình ưu tiên hiệu năng khi chạy phần mềm nặng hay cần máy gọn để mang đi hằng ngày ạ?",
        ("uu tien", "nhu cau", "tac vu", "phan mem"),
    ),
}


def observed_patterns(turns: list[tuple[str, str]]) -> set[str]:
    """One observation per conversation and strategy. AI/unknown turns break the pair."""
    seen: set[str] = set()
    question = ""
    for sender, text in turns:
        if sender == "CUSTOMER":
            question = text
            continue
        if sender == "HUMAN_CHATWOOT" and question and not text.startswith("[NHÁP"):
            intent = plan({}, question, [])["intent_hint"]
            answer = fold(text)
            for key, (expected, _, _, signals) in LESSONS.items():
                if intent == expected and any(token in answer for token in signals):
                    seen.add(key)
        question = ""
    return seen


def rate(part: int, total: int) -> str:
    return f"{100 * part / total:.1f}%".replace(".", ",") if total else "—"


def outcomes(values: list[str | None]) -> dict[str, Any]:
    counts = Counter(values)
    won, lost = counts["WON"], counts["LOST"]
    return dict(total=len(values), won=won, lost=lost, pending=len(values)-won-lost,
                win_rate=rate(won, won+lost))


def engagement(rows: list[dict[str, Any]], now: Any) -> dict[str, Any]:
    """Count at most one sent touch per thread per response window."""
    sent = answered = measured = 0
    last: dict[str, Any] = {}
    window = timedelta(hours=24)
    for row in sorted(rows, key=lambda x: x["at"]):
        if row["status"] != "sent" or str(row["receipt"] or "").strip().lower() in ("", "none", "null"):
            continue
        sent += 1
        at = row["at"]
        cid = row["id"]
        if at + window > now or (cid in last and at < last[cid] + window):
            continue
        measured += 1
        last[cid] = at
        answered += int(any(at < ts <= at + window for ts in row["replies"]))
    return dict(sent=sent, measured=measured, answered=answered, response_rate=rate(answered, measured))


def ranked(facts: dict[str, Any], text: str, stock: list[Any], outcome: str = "") -> tuple[dict[str, Any], list[Any]]:
    available = {i.sku: i for i in stock if i.status == "CON_HANG" and i.price_vnd > 0}
    guidance = plan(facts, text, [
        dict(sku=i.sku, price_vnd=i.price_vnd, model=i.model_name, specs=i.specs_summary)
        for i in available.values()
    ], outcome)
    choices = [available[row["sku"]] for row in guidance["shortlist"]]
    if facts.get("needs") and not facts.get("models"):
        choices = [i for i, row in zip(choices, guidance["shortlist"]) if row["fits"]]
    if not any(facts.get(k) for k in ("models", "needs", "target", "ceiling")):
        choices = []
    if outcome in ("WON", "LOST") or guidance["intent_hint"] in ("stop", "service", "human", "pause"):
        choices = []
    return guidance, choices


def followup_copy(guidance: dict[str, Any], step: int) -> str:
    intent = guidance["intent_hint"]
    facts = guidance["facts"]
    if intent in ("stop", "human", "service", "pause", "browse", "close"):
        return ""
    if guidance.get("strategy", {}).get("cue") == "repair":
        return ""
    if step == 2:
        return "Nếu mình vẫn đang cân nhắc, em có thể so nhanh hai phương án theo nhu cầu của mình. Khi nào cần anh chị cứ nhắn nhé."
    if intent == "trust" or (intent == "consult" and facts.get("last_request")):
        return "Anh chị còn muốn xem kỹ phần nào của máy để em nhờ kỹ thuật quay video kiểm tra ạ?"
    if intent == "visit":
        return "Mình còn dự định ghé xem máy không ạ? Em kiểm tra lại máy trước khi mình đi nhé."
    if intent == "delivery":
        return "Mình cần em kiểm tra thêm phương án giao nhận ở khu vực nào ạ?"
    if intent in ("price_objection", "finance") or facts.get("target") or facts.get("ceiling"):
        return "Anh chị cần em đối chiếu thêm cấu hình và tình trạng máy trong tầm tiền đã trao đổi không ạ?"
    return "Anh chị cần em kiểm tra thêm thông tin nào để dễ chọn máy hơn không ạ?"

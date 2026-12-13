"""Catalog-backed hardware evidence and sales actions. No remote lookup or inferred benchmarks."""
import re
from typing import Any

Record = dict[str, Any]
TASKS = {
    "gaming": ("Game", "Đối chiếu GPU, tần số màn và độ phân giải. Hỏi tên game nếu còn thiếu.", ("gpu", "hz")),
    "design": ("Đồ họa", "Phân biệt dựng 3D với chỉnh màu. Kiểm tra GPU, RAM và độ phủ màu.", ("ram", "gpu", "srgb")),
    "video": ("Dựng video", "Kiểm tra RAM, GPU và dung lượng SSD theo độ phân giải dự án.", ("ram", "gpu", "ssd")),
    "code": ("Lập trình", "Đối chiếu CPU, RAM và SSD. Hỏi số máy ảo nếu cần.", ("cpu", "ram", "ssd")),
    "ml": ("AI cục bộ", "Kiểm tra GPU và VRAM theo mô hình. Không suy VRAM từ mã GPU.", ("gpu", "vram")),
    "office": ("Văn phòng", "Ưu tiên máy đủ RAM và SSD cho tác vụ, cân nhắc phương án ít tốn hơn.", ("ram", "ssd")),
    "portable": ("Di chuyển", "Xác minh khối lượng và pin thực tế, không suy thời lượng từ tên dòng.", ("kg", "battery")),
}
LABELS = dict(cpu="CPU", gpu="GPU", ram="RAM", ssd="SSD", hz="Tần số", srgb="sRGB", kg="Khối lượng",
              vram="VRAM", tgp="TGP", battery="Test pin", panel="Màn", mux="MUX", upgrade="Nâng cấp")
PATTERNS = {
    "cpu": r"\b(?:[ir][3579][ -]?\d{4,5}[a-z]{0,3}|ryzen\s+[3579]\s+\d{4}[a-z]{0,3}|core ultra\s+[579]\s+\d{3}[a-z]*|(?:apple )?m[1-5](?: pro| max| ultra)?)\b",
    "gpu": r"\b(?:(?:rtx|gtx)\s*\d{4}(?:\s*ti)?|(?:radeon\s+)?rx\s*\d{4}[a-z]*|radeon\s+\d{3}m)\b",
    "ram": r"\bram\s*:?\s*(\d{1,3})\s*g(?:b)?\b|\b(\d{1,3})\s*gb\s*ram\b",
    "ssd": r"\bssd\s*:?\s*(\d{1,4}\s*[gt]b?)\b|\b(\d{1,4}\s*[gt]b?)\s*ssd\b",
    "hz": r"\b\d{2,3}\s*hz\b", "kg": r"\b\d(?:[.,]\d{1,3})?\s*kg\b",
    "tgp": r"\btgp\s*:?\s*(\d{2,3})\s*w\b", "vram": r"\bvram\s*:?\s*(\d{1,2})\s*gb\b",
    "srgb": r"\b(\d{2,3})\s*%\s*srgb\b|\bsrgb\s*:?\s*(\d{2,3})\s*%",
    "panel": r"\b(?:fhd\+?|wqxga|wuxga|qhd\+?|uhd|[234](?:\.\d)?k|[12]\d{3}\s*x\s*\d{3,4})(?!\w)",
}
UNITS = {"ram": "GB", "tgp": "W", "vram": "GB", "srgb": "%"}
COMPACT = re.compile(r"/\s*(8|12|16|24|32|48|64|96|128)(?:gb)?\s*/\s*(128|256|512|1024|2048|[1248]tb?)\s*(?=/|$)", re.I)


def hardware(item: Record) -> Record:
    specs = str(item.get("specs") or item.get("specs_summary") or "")
    text = str(item.get("model") or item.get("model_name") or "") + " " + specs
    data = {}
    for key, pattern in PATTERNS.items():
        if key in ("ssd", "ram") and re.search(r"\b" + key + r"\s*:?\s*\d", text, re.I):
            # "RAM 32GB SSD 1T" uses labels before the value. Do not bind 32GB to SSD.
            pattern = pattern.split("|", 1)[0]
        matches = list(re.finditer(pattern, text, re.I))
        values = {re.sub(r"\s+", "", (next(filter(None, m.groups()), m[0]))).upper() for m in matches}
        if len(values) == 1:
            val = values.pop()
            if key == "cpu":
                val = val.replace("-", "")
            if key == "ssd" and not val.endswith("B"):
                val += "B"
            data[key] = val + UNITS.get(key, "")
    if (short := COMPACT.search(specs)) and len(COMPACT.findall(specs)) == 1:
        data.setdefault("ram", short[1] + "GB")
        size = short[2].upper()
        data.setdefault("ssd", size.rstrip("TB") + ("TB" if "T" in size else "GB"))
    compact_gpu = re.findall(r"/\s*([2345]0[56789]0(?:ti)?)\s*(?=/|$)", specs, re.I)
    if len(compact_gpu) == 1 and not re.search(PATTERNS["gpu"], text, re.I):
        data["gpu"] = "RTX" + compact_gpu[0].upper()
    if battery := item.get("battery_test") or item.get("battery"):
        data["battery"] = str(battery)[:80]
    return data


def update_requirements(state: Record, text: str) -> None:
    req = dict(state.get("requirements", {}))
    if re.search(r"bo yeu cau|khong can cau hinh cu|doi nhu cau|bat dau lai", text):
        req.clear()
    if not re.search(r"\?|so sanh|khac nhau|hay la|ben khac|shop khac|gui nham|tu van nham", text):
        for key, pattern in {
            "ram": r"\bram\s*(?:toi thieu |it nhat )?(\d{1,3})\s*g(?:b)?\b|\b(\d{1,3})\s*gb\s*ram\b",
            "gpu": r"\b(?:rtx|gtx)\s*\d{4}(?:\s*ti)?\b",
            "hz": r"\b\d{2,3}\s*hz\b",
            "ssd": r"\bssd\s*(\d{1,4}\s*[gt]b?)\b",
        }.items():
            if re.search(r"khong can (?:dung )?" + (r"(?:gpu|rtx|gtx)" if key == "gpu" else key), text):
                req.pop(key, None)
                continue
            if len(list(re.finditer(pattern, text))) == 1 and re.search(
                r"\b(?:can|muon|chon|yeu cau|toi thieu|it nhat|bat buoc|chi lay|phai co)\b", text
            ) and not re.search(r"khong (?:lay|thich|chon|muon)", text):
                value = hardware({"specs": re.sub(r"toi thieu |it nhat ", "", text)}).get(key)
                if value:
                    req[key] = value
    if req:
        state["requirements"] = req
    else:
        state.pop("requirements", None)


def capacity(value: str) -> int:
    digits = re.match(r"\d+", value)
    return int(digits[0]) * (1024 if "T" in value else 1) if digits else 0


def satisfies(req: Record, evidence: Record) -> bool:
    return all(k in evidence and (capacity(evidence[k]) >= capacity(v) if k in ("ram", "ssd", "hz")
               else evidence[k] == v) for k, v in req.items())


def advice(state: Record, intent: str, rows: list[Record], outcome: str) -> Record:
    tasks = [TASKS[n] for n in state.get("needs", []) if n in TASKS]
    keys = list(dict.fromkeys([*state.get("requirements", {}), *(k for _, _, fields in tasks for k in fields)]))
    table = []
    for item in rows:
        evidence = hardware(item)
        table.append(dict(sku=item["sku"], price_vnd=item["price_vnd"], verified=evidence,
                          verify=[LABELS[k] for k in keys if k not in evidence]))
    move = {
        "stop": "Dừng liên hệ", "human": "Chuyển nhân viên", "service": "Tiếp nhận hỗ trợ",
        "pause": "Để khách cân nhắc", "browse": "Đưa một tiêu chí tự chọn",
        "close": "Chuyển Sale xác nhận đúng SKU và cách nhận trước khi cọc",
        "visit": "Xác minh máy trước khi hẹn giờ xem", "finance": "Để Sale xác minh phương án trả góp",
        "delivery": "Kiểm tra khu vực và hình thức nhận", "trust": "Đề nghị kiểm tra máy thực tế",
        "price_objection": "So cùng cấu hình và bảo hành", "compare": "Nêu một đánh đổi giữa hai máy",
    }.get(intent)
    if intent in ("stop", "human", "service", "pause", "close"):
        tasks = []
    if not move:
        if outcome in ("WON", "LOST"):
            move = "Không chủ động bán thêm"
        elif not table:
            move = "Xác minh lại kho" if state.get("models") or state.get("requirements") else "Hỏi tác vụ chính"
        elif state.get("needs") or state.get("models"):
            move = "Giải thích lựa chọn phù hợp nhất, đề nghị xem máy nếu khách muốn"
        else:
            move = "Hỏi mục đích sử dụng trước khi đề xuất"
    result: Record = dict(move=move, applications=[t[0] for t in tasks], guidance=[t[1] for t in tasks], options=table)
    if intent == "compare" and len(table) < 2:
        result["move"] = "Xác minh đủ hai máy trước khi so sánh"
    if len(table) >= 2:
        a, b = table[:2]
        result["comparison"] = dict(first=a["sku"], second=b["sku"],
                                    difference_vnd=b["price_vnd"] - a["price_vnd"],
                                    differences={LABELS[k]: [v, b["verified"][k]] for k, v in a["verified"].items()
                                                 if k in b["verified"] and v != b["verified"][k]})
    return result


def preference_snapshot(facts: Record) -> Record:
    """Allow only normalized product preferences, never raw messages or consent."""
    return {k: facts[k] for k in ("models", "rejected", "needs", "target", "ceiling", "requirements")
            if facts.get(k)}

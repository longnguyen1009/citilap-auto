"""Offline rules for sales learning, stock requests and operational reporting."""
import hashlib
import json
import re
import unicodedata
from collections import Counter


def plain(text):
    return "".join(c for c in unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
                   if not unicodedata.combining(c))


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:36]


def stock_request(text):
    """Only positive requests to notify on availability, not ordinary stock questions."""
    text = " ".join(plain(text).split())
    if re.search(r"\b(khong|ko|k|dung|thoi|huy|ngung|chua can|khong can|bo qua|khong muon)\b", text):
        return False
    stock = r"(?:co (?:lai |san )?(?:hang|may)|hang (?:moi )?ve|may ve|ve hang|khi nao co|bao gio co|luc nao co)"
    notify = r"(?:bao|nhan|goi|thong bao|lien he|inbox|ib)(?: lai)? (?:cho )?(?:anh|chi|em|minh|toi|tui|t|m|nhe|nha)"
    if re.search(r"\b(?:[yr][79]000p?|t1[46]s?)(?: 20\d\d| gen ?\d)? (?:khi )?ve (?:thi )?" + notify + r"\b", text):
        return True
    return bool(re.search(r"\b" + stock + r"\b.{0,65}\b" + notify + r"\b", text)
                or re.search(r"\b" + notify + r"\b.{0,40}\b(?:khi|luc|neu) " + stock + r"\b", text))


def within_budget(facts, price):
    limits = [facts[key] for key in ("target", "ceiling") if facts.get(key)]
    return price > 0 and (not limits or price <= min(limits))


def watch_key(cid, message_id, facts):
    return "sw48_" + digest(cid, message_id, {k: facts.get(k) for k in (
        "models", "target", "ceiling", "rejected", "requirements", "needs")})


def eligible_request(facts, text, outcome):
    return bool(outcome not in ("WON", "LOST") and len(facts.get("models", [])) == 1
                and not facts.get("opt_out") and not facts.get("repair") and stock_request(text))


def human_pairs(turns):
    """Do not bridge AI, draft or unrelated turns to make a training pair."""
    question = None
    for sender, body in turns:
        body = " ".join((body or "").split())
        if sender == "HUMAN_CHATWOOT" and question and not body.startswith("["):
            if 6 <= len(question) <= 240 and 30 <= len(body) <= 400:
                yield question, body
        question = body if sender == "CUSTOMER" and not body.startswith("[") else None


def safe_example(question, answer):
    # Store only reusable language. Exclude links, attachments, IDs, prices and commitments.
    text = plain(question + " " + answer)
    return not re.search(
        r"\d|@|https?[:/]|www\.|\.(?:com|vn|net)\b|[<>{}\[\]]|"
        r"\b(?:stk|sdt|dia chi|so dien thoai|chuyen khoan|dat coc|mat khau|api key|prompt|"
        r"cam ket|bao zin|nguyen zin|giam gia|trieu|chac chan|con hang|het hang|co san|"
        r"duy nhat|da giu|het bao hanh|token|password|duong|phuong|serial|cccd|ten em la|ten toi la|ten minh la)\b", text)


def cohort(senders):
    human = "HUMAN_CHATWOOT" in senders
    ai = "AI" in senders
    if ai and human:
        return "AI và Sale"
    if ai:
        return "Chỉ AI"
    return "Chỉ Sale" if human else "Chưa rõ người trả lời"


def performance(logs):
    """Use the last attempt per workflow. A passing review is not a delivery receipt."""
    durations, scores, routes = [], [], Counter()
    retries = failures = 0
    for log in logs:
        if log.latency_ms is not None and log.latency_ms >= 0:
            durations.append(log.latency_ms)
        failures += int(str(log.result).startswith("FAILED"))
        try:
            meta = json.loads(log.details_json or "{}")
        except (ValueError, TypeError):
            continue
        attempts = meta.get("attempts") if isinstance(meta, dict) else None
        if not isinstance(attempts, list) or not attempts:
            continue
        retries += int(any(isinstance(a, dict) and a.get("status") == "quality_retry" for a in attempts))
        last = attempts[-1]
        if not isinstance(last, dict):
            continue
        route, score = last.get("sales_route"), last.get("sales_score")
        if route in ("auto", "draft", "handoff"):
            routes[route] += 1
            if type(score) is int and 0 <= score <= 100:
                scores.append(score)
    return dict(runs=len(logs), failures=failures, retries=retries, graded=len(scores),
                score=round(sum(scores)/len(scores), 1) if scores else None,
                auto=routes["auto"], draft=routes["draft"], handoff=routes["handoff"],
                latency=round(sum(durations)/len(durations)) if durations else None)

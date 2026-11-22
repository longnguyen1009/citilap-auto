"""
Playwright Transport for Facebook Group (T2 Network Response Listener + DOM Fallback, ≤ 15s Slice)
and Personal Messenger 3-Tier Adapter (N0 Alert -> N1 Read-Only Sync -> N2 Two-Way Reply).
"""
from __future__ import annotations

import json
import re
import time
import unicodedata
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import unquote

from sqlalchemy.orm import Session

from app.config import settings
from app.core.engine import authorize_dispatch, complete_task_dispatch
from app.core.models import (
    Account,
    Conversation,
    DiscoveredPost,
    DiscoveredPostStatus,
    FacebookGroup,
    HandoffState,
    PublishPlan,
    PublishPlanStatus,
    Task,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.sync import observe_personal_messenger_event
from app.notify import notifier
from app.supervisor import SELECTOR_REGISTRY_V1, PlaywrightSupervisor, supervisor
from app.transport.chatwoot import ChatwootClient


def compute_post_age_hours(
    created_timestamp: int | float | None,
    *,
    now_epoch: float | None = None,
) -> float | None:
    """
    IMP-06/S3: Compute post age in hours from an observed Unix epoch timestamp.
    Returns `None` when no valid timestamp was observed — NEVER substitutes a fake default like `0.2`.
    """
    if (
        created_timestamp is None
        or isinstance(created_timestamp, bool)
        or not isinstance(created_timestamp, (int, float))
        or created_timestamp <= 0
    ):
        return None
    ref_epoch = float(now_epoch) if now_epoch is not None else time.time()
    return max(0.0, (ref_epoch - float(created_timestamp)) / 3600.0)


class PersonalMessengerTier(StrEnum):
    """
    15-assessment-and-implementation-plan.md §3.2 (1e):
    3 progressive capability tiers for Personal Messenger (handles Meta E2EE constraints gracefully):
    - N0_NOTIFY_ONLY: Detect unread/new message notification and alert Telegram with thread link.
    - N1_READ_SYNC_CHATWOOT: N0 + extract message text into Chatwoot API Channel for viewing.
    - N2_TWO_WAY_REPLY: N1 + send human/AI replies from Chatwoot back out to Messenger.com.
    """
    N0_NOTIFY_ONLY = "N0_NOTIFY_ONLY"
    N1_READ_SYNC_CHATWOOT = "N1_READ_SYNC_CHATWOOT"
    N2_TWO_WAY_REPLY = "N2_TWO_WAY_REPLY"


_VN_PHONE_STRICT_RE = re.compile(r"(?:\+84|84|0)(?:3|5|7|8|9)\d{8}\b")
_VN_PHONE_LOOSE_RE = re.compile(r"0(?:3|5|7|8|9)(?:[\s.\-]?\d){8}")


def extract_vn_phones(text: str | None) -> list[str]:
    """
    Ported from revidapi-social-extension (fb-parse.js / scan.js):
    Extract and normalize Vietnamese mobile numbers (03/05/07/08/09 + 8 digits),
    including both strict (+84/84/0...) and loosely spaced/dotted formats (e.g. '0987 654 321', '0987.654.321').
    """
    if not text:
        return []
    seen: list[str] = []
    for raw in _VN_PHONE_STRICT_RE.findall(text):
        digits = re.sub(r"\D", "", raw)
        if digits.startswith("84") and len(digits) == 11:
            digits = "0" + digits[2:]
        if re.fullmatch(r"0[35789]\d{8}", digits) and digits not in seen:
            seen.append(digits)
    for raw in _VN_PHONE_LOOSE_RE.findall(text):
        digits = re.sub(r"\D", "", raw)
        if re.fullmatch(r"0[35789]\d{8}", digits) and digits not in seen:
            seen.append(digits)
    return seen


def clean_facebook_url(url: str | None) -> str | None:
    """
    Ported from revidapi-social-extension (fb-parse.js cleanUrl):
    Strip Facebook tracking query params (__cft__, __tn__, __xts__, __eep__) and fragments.
    """
    if not url or not isinstance(url, str):
        return None
    s = url.split("#", 1)[0]
    for param in ("__cft__", "__tn__", "__xts__", "__eep__"):
        s = re.sub(rf"([?&]){param}[^&]*", r"\1", s)
    s = re.sub(r"[?&]+$", "", s)
    s = s.replace("?&", "?")
    return s or None


def fold_vietnamese_name(name: str | None) -> str:
    """
    Ported from revidapi-social-extension (scan.js foldName):
    Remove Vietnamese diacritics and lowercase for resilient recipient name verification.
    """
    if not name:
        return ""
    decomposed = unicodedata.normalize("NFD", str(name))
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    stripped = stripped.replace("đ", "d").replace("Đ", "d").lower()
    return re.sub(r"[^a-z0-9]+", " ", stripped).strip()


def verify_messenger_recipient(
    current_url: str,
    *,
    expected_thread_id: str | None = None,
    expected_customer_name: str | None = None,
    observed_title: str | None = None,
) -> tuple[bool, str]:
    """
    Ported from revidapi-social-extension (scan.js verifyRecipient):
    Verify the Messenger tab is open to the exact expected thread before typing any message.
    Prevents sending an irreversible DM to the wrong person if a profile link redirected to the inbox root.
    """
    decoded_url = unquote(str(current_url or "")).lower()
    if expected_thread_id:
        want = str(expected_thread_id).strip().lower()
        if want and want not in decoded_url:
            return False, f"MESSENGER_URL_THREAD_MISMATCH:expected={expected_thread_id}:actual={current_url}"
    else:
        if "/messages/t/" not in decoded_url and "/t/" not in decoded_url:
            return False, f"MESSENGER_NOT_IN_SPECIFIC_THREAD:{current_url}"

    if expected_customer_name and observed_title:
        folded_expect = fold_vietnamese_name(expected_customer_name)
        folded_title = fold_vietnamese_name(observed_title)
        if (
            folded_expect
            and folded_title
            and folded_expect not in folded_title
            and folded_title not in folded_expect
        ):
            return (
                False,
                f"MESSENGER_TITLE_NAME_MISMATCH:expected={expected_customer_name}:actual={observed_title}",
            )
    return True, "RECIPIENT_VERIFIED"


@dataclass
class ExtractedGroupPost:
    fb_post_id: str | None
    author_id: str | None
    author_name: str | None
    content_text: str
    post_url: str | None
    created_timestamp: int | None = None
    existing_comments_count: int = 0
    extraction_source: str = "network_graphql"  # network_graphql | dom_fallback
    extracted_phones: list[str] = field(default_factory=list)
    author_url: str | None = None


def _text_of_message_node(msg_node: Any) -> str:
    if isinstance(msg_node, str):
        return msg_node.strip()
    if isinstance(msg_node, dict):
        inner = msg_node.get("text")
        if isinstance(inner, str):
            return inner.strip()
        if isinstance(inner, dict) and isinstance(inner.get("text"), str):
            return str(inner.get("text")).strip()
    return ""


def extract_posts_from_graphql_payload(raw_text: str) -> list[ExtractedGroupPost]:
    """
    15-assessment-and-implementation-plan.md §4 (T2) + revidapi-social-extension (fb-parse.js):
    Prefer extracting Group post data (`post_id`, `author_id`, `author_name`, `content_text`, `created_time`, `extracted_phones`)
    from Facebook's own page-loaded GraphQL/JSON responses rather than brittle obfuscated DOM classes.
    Supports both direct Story objects and Comet nested `comet_sections.content.story` objects, plus newline-delimited JSON.
    """
    extracted: list[ExtractedGroupPost] = []
    seen_ids: set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            comet_story = (
                node.get("comet_sections", {}).get("content", {}).get("story")
                if isinstance(node.get("comet_sections"), dict)
                and isinstance(node.get("comet_sections", {}).get("content"), dict)
                else None
            )
            story_dict = comet_story if isinstance(comet_story, dict) else None

            text_val = _text_of_message_node(node.get("message")) or (
                _text_of_message_node(story_dict.get("message")) if story_dict else ""
            )
            actors = node.get("actors") or (story_dict.get("actors") if story_dict else None)

            raw_url = (
                node.get("permalink_url")
                or node.get("wwwURL")
                or node.get("url")
                or (story_dict.get("permalink_url") if story_dict else None)
                or (story_dict.get("wwwURL") if story_dict else None)
            )
            cleaned_url = clean_facebook_url(str(raw_url)) if isinstance(raw_url, str) and raw_url.startswith("http") else None

            post_id = (
                node.get("post_id")
                or node.get("story_fbid")
                or (story_dict.get("post_id") if story_dict else None)
                or (story_dict.get("story_fbid") if story_dict else None)
            )
            if not post_id and cleaned_url:
                m_url = re.search(
                    r"(?:/posts/|/permalink/|story_fbid=|multi_permalinks=)(\d{6,25})",
                    cleaned_url,
                )
                if m_url:
                    post_id = m_url.group(1)

            if post_id and text_val and isinstance(actors, list) and actors:
                pid_str = str(post_id).strip()
                first_actor = actors[0] if isinstance(actors[0], dict) else {}
                aid = str(first_actor.get("id") or "").strip() or None
                aname = str(first_actor.get("name") or "").strip() or None
                raw_actor_url = (
                    first_actor.get("url")
                    or first_actor.get("profile_url")
                    or first_actor.get("profileUrl")
                )
                author_url = clean_facebook_url(str(raw_actor_url)) if isinstance(raw_actor_url, str) else None
                if not author_url and aid and aid.isdigit():
                    author_url = f"https://www.facebook.com/profile.php?id={aid}"
                if not aid and author_url:
                    m_aid = re.search(r"(?:/user/|profile\.php\?id=)(\d{6,25})", author_url)
                    if m_aid:
                        aid = m_aid.group(1)

                url = cleaned_url or f"https://www.facebook.com/{pid_str}"
                ctime = (
                    node.get("creation_time")
                    or node.get("publish_time")
                    or (story_dict.get("creation_time") if story_dict else None)
                )
                raw_cc = node.get("comment_count")
                if isinstance(raw_cc, dict):
                    comments_count = int(raw_cc.get("total_count") or 0)
                elif isinstance(raw_cc, (int, float)):
                    comments_count = int(raw_cc)
                else:
                    fb_obj = node.get("feedback")
                    if isinstance(fb_obj, dict) and isinstance(fb_obj.get("comment_count"), dict):
                        comments_count = int(fb_obj["comment_count"].get("total_count") or 0)
                    else:
                        comments_count = 0

                if pid_str not in seen_ids:
                    seen_ids.add(pid_str)
                    extracted.append(
                        ExtractedGroupPost(
                            fb_post_id=pid_str,
                            author_id=aid,
                            author_name=aname,
                            content_text=text_val,
                            post_url=url,
                            created_timestamp=int(ctime) if isinstance(ctime, (int, float)) else None,
                            existing_comments_count=comments_count,
                            extraction_source="network_graphql",
                            extracted_phones=extract_vn_phones(f"{text_val} {aname or ''}"),
                            author_url=author_url,
                        )
                    )

            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    for line in raw_text.splitlines():
        line_str = line.strip()
        if not line_str:
            continue
        if line_str.startswith("for (;;);"):
            line_str = line_str[len("for (;;);") :].strip()
        try:
            obj = json.loads(line_str)
            _walk(obj)
        except Exception:
            continue

    return extracted


def extract_post_from_dom_card(dom_card: dict[str, Any]) -> ExtractedGroupPost:
    """
    DOM fallback extractor when network payload didn't capture a specific card.
    If stable `post_id` cannot be parsed from permalink href, sets `fb_post_id=None` so
    Hard Eligibility Filter Rule #4 marks it `UNCERTAIN_ID` (never guesses via text hash).
    """
    href = str(dom_card.get("permalink_href") or "")
    fb_post_id: str | None = None
    m = re.search(r"(?:/(?:posts|permalink)/|multi_permalinks=|story_fbid=)(\d{8,25})", href)
    if m:
        fb_post_id = m.group(1)
    elif dom_card.get("data_ft_top_level_post_id"):
        fb_post_id = str(dom_card["data_ft_top_level_post_id"]).strip()

    author_href = str(dom_card.get("author_href") or "")
    author_id: str | None = None
    m_user = re.search(r"/(?:user|profile\.php\?id=)(\d{6,25})", author_href)
    if m_user:
        author_id = m_user.group(1)

    raw_ts = dom_card.get("created_timestamp")
    if raw_ts is None:
        raw_ts = dom_card.get("data_utime")
    created_ts: int | None = None
    if raw_ts is not None and not isinstance(raw_ts, bool):
        try:
            parsed_ts = int(raw_ts)
            if parsed_ts > 0:
                created_ts = parsed_ts
        except Exception:
            created_ts = None

    content_val = str(dom_card.get("text") or "").strip()
    return ExtractedGroupPost(
        fb_post_id=fb_post_id,
        author_id=author_id,
        author_name=dom_card.get("author_name"),
        content_text=content_val,
        post_url=clean_facebook_url(href) if href else None,
        created_timestamp=created_ts,
        existing_comments_count=int(dom_card.get("comments_count") or 0),
        extraction_source="dom_fallback",
        extracted_phones=extract_vn_phones(f"{content_val} {dom_card.get('author_name') or ''}"),
        author_url=clean_facebook_url(author_href) if author_href else None,
    )


_FB_SSR_JSON_EXTRACT_JS = r"""() => {
  const scripts = Array.from(document.querySelectorAll("script[type='application/json']"));
  const chunks = [];
  for (const s of scripts) {
    const raw = (s.textContent || "").trim();
    if (!raw || raw.length < 60) continue;
    if (raw.includes('"post_id"') || raw.includes('"story_fbid"') || raw.includes('"comet_sections"') || raw.includes('"group_feed"')) {
      chunks.push(raw);
      if (chunks.length >= 40) break;
    }
  }
  return chunks;
}"""

_FB_GROUP_DOM_EXTRACT_JS = r"""() => {
  const feed = document.querySelector("div[role='feed']");
  if (!feed) return [];
  const rawNodes = Array.from(feed.querySelectorAll("div[role='article']"));
  const articles = rawNodes.filter((el) => {
    const aria = (el.getAttribute("aria-label") || "").toLowerCase();
    if (aria.includes("bình luận") || aria.includes("comment") || aria.includes("phản hồi") || aria.includes("reply")) {
      return false;
    }
    return true;
  });
  const candidates = articles.length ? articles : Array.from(feed.children);
  const nowSec = Math.floor(Date.now() / 1000);
  const out = [];
  const parseRelativeTime = (raw) => {
    if (!raw) return null;
    const s = String(raw).toLowerCase().trim();
    if (s.includes("vừa xong") || s === "just now" || s.includes("now")) return nowSec - 60;
    let m = s.match(/(\d+)\s*(?:phút|p\b|mins?|m\b)/);
    if (m) return nowSec - parseInt(m[1], 10) * 60;
    m = s.match(/(\d+)\s*(?:giờ|tiếng|h\b|hrs?|hours?)/);
    if (m) return nowSec - parseInt(m[1], 10) * 3600;
    m = s.match(/(\d+)\s*(?:ngày|d\b|days?)/);
    if (m) return nowSec - parseInt(m[1], 10) * 86400;
    return null;
  };
  for (const el of candidates.slice(0, 20)) {
    const linkEl = el.querySelector("a[href*='/posts/'], a[href*='/permalink/'], a[href*='multi_permalinks='], a[href*='story_fbid=']");
    const permalinkHref = linkEl ? (linkEl.getAttribute("href") || linkEl.href || "") : "";
    const authorEl = el.querySelector("h2 a[href], h3 a[href], h4 a[href], strong a[href]");
    const authorHref = authorEl ? (authorEl.getAttribute("href") || authorEl.href || "") : "";
    const authorName = authorEl ? (authorEl.textContent || "").trim() : "";
    const msgEls = Array.from(el.querySelectorAll("[data-ad-preview='message'], [data-ad-comet-preview='message']"));
    let txt = msgEls.map((m) => (m.innerText || "").trim()).filter(Boolean).join("\n");
    if (!txt) {
      const dirAutos = Array.from(el.querySelectorAll("div[dir='auto']"));
      txt = dirAutos.map((d) => (d.innerText || "").trim()).filter((t) => t.length >= 12).slice(0, 6).join("\n");
    }
    if (!txt) txt = (el.innerText || "").trim().slice(0, 1500);
    const utimeEl = el.querySelector("[data-utime]");
    let createdTs = utimeEl ? parseInt(utimeEl.getAttribute("data-utime") || "0", 10) : null;
    if (!createdTs && linkEl) createdTs = parseRelativeTime(linkEl.textContent || linkEl.getAttribute("aria-label") || "");
    const cm = (el.innerText || "").match(/(\d+)\s*(?:bình luận|comments?)/i);
    const commentsCount = cm ? parseInt(cm[1], 10) : 0;
    if (txt || permalinkHref) {
      out.push({
        permalink_href: permalinkHref,
        author_href: authorHref,
        author_name: authorName || null,
        data_utime: createdTs,
        comments_count: commentsCount,
        text: txt,
      });
    }
  }
  return out;
}"""


def _safe_page_goto(page: Any, target_url: str, *, timeout_ms: int = 25000) -> None:
    goto_fn = getattr(page, "goto", None)
    if not callable(goto_fn):
        return
    try:
        goto_fn(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
    except TypeError:
        goto_fn(target_url)


def _safe_wait_ms(page: Any, ms: int) -> None:
    wait_fn = getattr(page, "wait_for_timeout", None)
    if callable(wait_fn):
        try:
            wait_fn(ms)
        except Exception:
            pass


def _query_first_selector(page: Any, selectors: list[str]) -> Any:
    qs_fn = getattr(page, "query_selector", None)
    if not callable(qs_fn):
        return None
    for sel in selectors:
        el = qs_fn(sel)
        if el is not None:
            return el
    return None


class GroupPlaywrightDriver:
    """
    Executes bounded <= 15s Group scan slices, DOM-verified commenting, publish plan submission,
    and customer reply detection on discovered posts.
    """

    def __init__(
        self,
        pw_supervisor: PlaywrightSupervisor | None = None,
        max_slice_seconds: float | None = None,
    ):
        self.supervisor = pw_supervisor or supervisor
        self.max_slice_seconds = float(max_slice_seconds or settings.slice_max_seconds)

    def run_bounded_scan_slice(
        self,
        session: Session,
        *,
        account_id: str,
        current_url: str,
        page_text_snippet: str = "",
        graphql_Payloads: list[str] | None = None,
        dom_cards: list[dict[str, Any]] | None = None,
        simulated_step_delay_sec: float = 0.0,
    ) -> tuple[bool, list[ExtractedGroupPost], str]:
        """
        04-architecture.md §4 & PoC-1:
        1. Checks for Checkpoint/CAPTCHA/2FA first -> if detected, immediately halts and marks NEEDS_HUMAN_AUTH.
        2. Processes page-loaded GraphQL payloads first (T2), then DOM fallback cards, strictly within `max_slice_seconds` (15s).
        3. Immediately yields back once time budget approaches `max_slice_seconds`.
        """
        t0 = time.perf_counter()

        if self.supervisor.inspect_url_or_dom_for_checkpoint(
            session, account_id, current_url, page_text_snippet
        ):
            return False, [], "HALTED_CHECKPOINT_DETECTED"

        results: list[ExtractedGroupPost] = []
        seen_ids: set[str] = set()

        for payload in graphql_Payloads or []:
            if (time.perf_counter() - t0) >= self.max_slice_seconds:
                return True, results, "SLICE_TIME_BUDGET_REACHED"
            if simulated_step_delay_sec > 0:
                time.sleep(min(simulated_step_delay_sec, 0.05))
            for post in extract_posts_from_graphql_payload(payload):
                if post.fb_post_id and post.fb_post_id not in seen_ids:
                    seen_ids.add(post.fb_post_id)
                    results.append(post)

        for card in dom_cards or []:
            if (time.perf_counter() - t0) >= self.max_slice_seconds:
                return True, results, "SLICE_TIME_BUDGET_REACHED"
            post = extract_post_from_dom_card(card)
            if post.fb_post_id:
                if post.fb_post_id not in seen_ids:
                    seen_ids.add(post.fb_post_id)
                    results.append(post)
            elif post.content_text:
                # Missing stable ID -> still returned so pipeline records it as UNCERTAIN_ID
                results.append(post)

        return True, results, "SLICE_COMPLETED"

    def detect_customer_reply_on_comment(
        self,
        session: Session,
        *,
        discovered_post_id: str,
        observed_replies: list[dict[str, str]],
    ) -> bool:
        """
        02-workflows.md §1.2 Step 5 & F3:
        When the original post author replies to our comment (e.g., "Ib mình xem ảnh thật máy Dell nhé"),
        mark `has_customer_reply = True`, qualify the lead, and alert the shop owner via Telegram immediately.
        Rule 15-assessment §3.3: Never allow a second CitiLap account to jump into the same post thread.
        """
        post = session.get(DiscoveredPost, discovered_post_id)
        if not post:
            return False

        for rep in observed_replies:
            replier_id = rep.get("author_id")
            reply_text = str(rep.get("text") or "").strip()
            if not reply_text:
                continue
            if post.author_id is None or replier_id == post.author_id:
                post.has_customer_reply = True
                session.commit()
                notifier.send_alert(
                    title=f"Khách Reply Comment Group ({post.group_id})",
                    body=(
                        f"Khách `{post.author_name or post.author_id}` vừa trả lời comment của `{post.assigned_account_id}`:\n"
                        f"💬 \"{reply_text}\"\n"
                        f"Mã cơ hội: `{post.opportunity_id}`"
                    ),
                    link=post.post_url or f"https://www.facebook.com/{post.fb_post_id}",
                )
                return True
        return False

    def update_publish_plan_approval_state(
        self,
        session: Session,
        *,
        plan_id: str,
        dom_state: str,  # SUBMITTED | PENDING_APPROVAL | APPROVED | REJECTED | UNKNOWN
        external_post_id: str | None = None,
    ) -> PublishPlan:
        """FR-08a & PoC-2: Track Group post lifecycle (PLANNED -> SUBMITTED -> PENDING_APPROVAL -> APPROVED/REJECTED)."""
        plan = session.get(PublishPlan, plan_id)
        if not plan:
            raise ValueError(f"PublishPlan {plan_id} not found")
        valid = {s.value for s in PublishPlanStatus}
        plan.status = dom_state if dom_state in valid else PublishPlanStatus.UNKNOWN.value
        if external_post_id:
            plan.external_post_id = external_post_id
        plan.updated_at = utcnow()
        session.commit()
        return plan

    def scan_page_slice(
        self,
        session: Session,
        *,
        account_id: str,
        page: Any,
        target_url: str | None = None,
        scroll_steps: int = 2,
    ) -> tuple[bool, list[ExtractedGroupPost], str]:
        """
        IMP-06/S3: Bounded Playwright browser page loop (<= 15s slice).
        - Attaches a page response listener (`page.on("response", ...)`) to capture GraphQL payloads (T2).
        - Navigates to `target_url` if specified (`page.goto(...)`).
        - Checks for Checkpoint/CAPTCHA/2FA before and during scrolling.
        - Extracts DOM fallback cards via `page.query_selector_all(feed_article)`.
        - Delegates captured payloads + DOM cards to `run_bounded_scan_slice`.
        """
        t0 = time.perf_counter()
        captured_graphql: list[str] = []

        def _on_response(resp: Any) -> None:
            try:
                r_url = str(getattr(resp, "url", "") or "").lower()
                if "graphql" in r_url:
                    text_fn = getattr(resp, "text", None)
                    raw = text_fn() if callable(text_fn) else ""
                    if isinstance(raw, str) and raw.strip():
                        captured_graphql.append(raw)
            except Exception:
                return

        on_fn = getattr(page, "on", None)
        if callable(on_fn):
            on_fn("response", _on_response)

        try:
            if target_url:
                _safe_page_goto(page, target_url)
                _safe_wait_ms(page, 1500)

            is_real_pw_page = callable(getattr(getattr(page, "mouse", None), "wheel", None))
            if is_real_pw_page:
                wfs_fn = getattr(page, "wait_for_selector", None)
                if callable(wfs_fn):
                    try:
                        wfs_fn("div[role='feed'] div[role='article'], div[role='feed'] > div", timeout=5000)
                    except Exception:
                        pass

            def _read_url_and_text() -> tuple[str, str]:
                cur_url = str(getattr(page, "url", "") or target_url or "")
                body_txt = ""
                inner_text_fn = getattr(page, "inner_text", None)
                if callable(inner_text_fn):
                    try:
                        body_txt = str(inner_text_fn("body") or "")
                    except Exception:
                        body_txt = ""
                return cur_url, body_txt

            cur_url, body_txt = _read_url_and_text()
            if self.supervisor.inspect_url_or_dom_for_checkpoint(session, account_id, cur_url, body_txt):
                return False, [], "HALTED_CHECKPOINT_DETECTED"

            for _ in range(max(0, scroll_steps)):
                if (time.perf_counter() - t0) >= self.max_slice_seconds:
                    break
                wheel_fn = getattr(getattr(page, "mouse", None), "wheel", None)
                if callable(wheel_fn):
                    wheel_fn(0, 800)
                else:
                    eval_fn = getattr(page, "evaluate", None)
                    if callable(eval_fn):
                        eval_fn("window.scrollBy(0, 800)")
                _safe_wait_ms(page, 1000)
                cur_url, body_txt = _read_url_and_text()
                if self.supervisor.inspect_url_or_dom_for_checkpoint(
                    session, account_id, cur_url, body_txt
                ):
                    return False, [], "HALTED_CHECKPOINT_DETECTED"

            dom_cards: list[dict[str, Any]] = []
            eval_fn = getattr(page, "evaluate", None)
            if is_real_pw_page and callable(eval_fn):
                try:
                    ssr_chunks = eval_fn(_FB_SSR_JSON_EXTRACT_JS)
                    if isinstance(ssr_chunks, list):
                        for chunk in ssr_chunks:
                            if isinstance(chunk, str) and chunk.strip():
                                captured_graphql.append(chunk)
                except Exception:
                    pass
                try:
                    eval_cards = eval_fn(_FB_GROUP_DOM_EXTRACT_JS)
                    if isinstance(eval_cards, list) and any(
                        isinstance(c, dict) and (c.get("text") or c.get("permalink_href"))
                        for c in eval_cards
                    ):
                        dom_cards.extend(c for c in eval_cards if isinstance(c, dict))
                except Exception:
                    pass

            if not dom_cards:
                qsa_fn = getattr(page, "query_selector_all", None)
                if callable(qsa_fn):
                    feed_sel = SELECTOR_REGISTRY_V1["facebook_group"]["feed_article"]
                    for el in qsa_fn(feed_sel) or []:
                        if isinstance(el, dict):
                            dom_cards.append(el)
                        else:
                            get_attr = getattr(el, "get_attribute", None)
                            inner_txt = getattr(el, "inner_text", None)
                            card_dict: dict[str, Any] = {
                                "permalink_href": get_attr("data-permalink") if callable(get_attr) else None,
                                "data_ft_top_level_post_id": get_attr("data-post-id") if callable(get_attr) else None,
                                "author_href": get_attr("data-author-href") if callable(get_attr) else None,
                                "author_name": get_attr("data-author-name") if callable(get_attr) else None,
                                "data_utime": get_attr("data-utime") if callable(get_attr) else None,
                                "comments_count": get_attr("data-comments-count") if callable(get_attr) else 0,
                                "text": inner_txt() if callable(inner_txt) else "",
                            }
                            dom_cards.append(card_dict)

            remaining_budget = max(0.01, self.max_slice_seconds - (time.perf_counter() - t0))
            prev_budget = self.max_slice_seconds
            self.max_slice_seconds = remaining_budget
            try:
                return self.run_bounded_scan_slice(
                    session,
                    account_id=account_id,
                    current_url=cur_url,
                    page_text_snippet=body_txt,
                    graphql_Payloads=captured_graphql,
                    dom_cards=dom_cards,
                )
            finally:
                self.max_slice_seconds = prev_budget
        finally:
            rem_fn = getattr(page, "remove_listener", None)
            if callable(rem_fn):
                try:
                    rem_fn("response", _on_response)
                except Exception:
                    pass

    def scan_and_process_group_page(
        self,
        session: Session,
        *,
        account_id: str,
        group_id: str,
        page: Any,
        pipeline: Any,
        target_url: str | None = None,
        scroll_steps: int = 2,
        now_epoch: float | None = None,
        max_post_age_hours: float | None = None,
    ) -> dict[str, Any]:
        """
        IMP-06/S3: Execute `scan_page_slice` on a Playwright page and pipe each extracted post
        into `FacebookGroupPipeline.process_scanned_post` using its observed `created_timestamp`
        (computing actual `post_age_hours` or `None` when timestamp is unknown — never defaulting to `0.2`).
        """
        ok, extracted_posts, slice_status = self.scan_page_slice(
            session,
            account_id=account_id,
            page=page,
            target_url=target_url,
            scroll_steps=scroll_steps,
        )
        if not ok:
            return {
                "ok": False,
                "slice_status": slice_status,
                "discovered_posts": [],
                "created_task_ids": [],
            }

        # Batch-classify ONLY newly discovered posts via AI in 1 call (already-seen posts are skipped -> 0 AI tokens)
        batch_decisions: dict[str, dict[str, Any]] = {}
        candidate_ids = [
            p.fb_post_id
            for p in extracted_posts
            if p.fb_post_id and not p.fb_post_id.startswith("temp_")
        ]
        existing_ids: set[str] = set()
        if candidate_ids:
            existing_ids = {
                row[0]
                for row in session.query(DiscoveredPost.fb_post_id)
                .filter(DiscoveredPost.fb_post_id.in_(candidate_ids))
                .all()
                if row[0]
            }

        ai_orch = getattr(pipeline, "ai", None)
        if (
            settings.ai_provider_mode == "direct_9router"
            and ai_orch is not None
            and callable(getattr(ai_orch, "classify_posts_batch_with_ai", None))
            and extracted_posts
        ):
            batch_payload: list[dict[str, Any]] = []
            for p in extracted_posts:
                if not p.fb_post_id or p.fb_post_id.startswith("temp_") or p.fb_post_id in existing_ids:
                    continue
                obs_age = compute_post_age_hours(p.created_timestamp, now_epoch=now_epoch)
                if max_post_age_hours is not None and max_post_age_hours > 0 and obs_age is not None and obs_age > max_post_age_hours:
                    continue
                if p.content_text and p.content_text.strip():
                    batch_payload.append({"id": p.fb_post_id, "text": p.content_text})
            if batch_payload:
                batch_decisions = ai_orch.classify_posts_batch_with_ai(
                    session,
                    account_id=account_id,
                    posts=batch_payload,
                )

        discovered: list[DiscoveredPost] = []
        task_ids: list[str] = []
        new_posts_count = 0
        already_seen_count = 0
        for post in extracted_posts:
            is_already_seen = bool(post.fb_post_id and post.fb_post_id in existing_ids)
            if is_already_seen:
                already_seen_count += 1
            else:
                new_posts_count += 1
            observed_age = compute_post_age_hours(post.created_timestamp, now_epoch=now_epoch)
            extra_kw: dict[str, Any] = {}
            if max_post_age_hours is not None:
                extra_kw["max_post_age_hours"] = max_post_age_hours
            if post.fb_post_id and post.fb_post_id in batch_decisions:
                extra_kw["ai_batch_decision"] = batch_decisions[post.fb_post_id]
            dp, task = pipeline.process_scanned_post(
                session,
                group_id=group_id,
                account_id=account_id,
                fb_post_id=post.fb_post_id,
                author_id=post.author_id,
                author_name=post.author_name,
                content_text=post.content_text,
                post_url=post.post_url,
                post_age_hours=observed_age,
                created_timestamp=post.created_timestamp,
                now_epoch=now_epoch,
                existing_sales_comments_count=post.existing_comments_count,
                **extra_kw,
            )
            discovered.append(dp)
            if task is not None:
                task_ids.append(task.id)

        return {
            "ok": True,
            "slice_status": slice_status,
            "discovered_posts": discovered,
            "created_task_ids": task_ids,
            "new_posts_count": new_posts_count,
            "already_seen_count": already_seen_count,
        }

    def execute_group_comment_task(
        self,
        session: Session,
        *,
        task_id: str,
        worker_id: str,
        task_lease_generation: int,
        account_lock_generation: int,
        page: Any,
        catalog_adapter: Any,
    ) -> tuple[bool, str]:
        """
        IMP-06/S4: Execute a leased GROUP_COMMENT task on a Playwright `page`:
        1. Verify supervisor fence and call `authorize_dispatch` with pre-send catalog validator.
        2. Verify no Checkpoint/CAPTCHA before typing (pre-send failure -> `FAILED`).
        3. Locate `comment_box` selector (missing selector before submit -> `FAILED`).
        4. Fill and submit comment, then verify rendered comment text appears in DOM:
           - Confirmed in DOM -> `SUCCEEDED` (+ `DiscoveredPost.status = COMMENTED`).
           - Exception after submit or DOM confirmation missing -> `UNCERTAIN` (never blind retry).
        """
        task = session.get(Task, task_id)
        if not task:
            return False, "TASK_NOT_FOUND"
        if task.type != TaskType.GROUP_COMMENT.value:
            return False, f"UNSUPPORTED_TASK_TYPE:{task.type}"

        if self.supervisor.is_fenced(task.account_id, worker_id, account_lock_generation):
            return False, "WORKER_FENCED_BY_SUPERVISOR"

        validator = catalog_adapter.make_task_validator()
        authorized, reason = authorize_dispatch(
            session,
            task_id=task_id,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            pre_send_catalog_validator=validator,
        )
        if not authorized:
            return False, reason

        try:
            payload = json.loads(task.payload_json or "{}")
        except Exception:
            payload = {}
        comment_text = str(payload.get("text") or "").strip()
        fb_post_id = str(payload.get("fb_post_id") or "").strip()
        post_url = str(payload.get("post_url") or "").strip()
        if not post_url and task.discovered_post_id:
            dp_nav = session.get(DiscoveredPost, task.discovered_post_id)
            if dp_nav is not None and dp_nav.post_url:
                post_url = dp_nav.post_url

        cur_url = str(getattr(page, "url", "") or "")
        if post_url and (not fb_post_id or fb_post_id not in cur_url):
            _safe_page_goto(page, post_url)
            _safe_wait_ms(page, 1200)
            cur_url = str(getattr(page, "url", "") or post_url or "")

        body_fn = getattr(page, "inner_text", None)
        body_txt = str(body_fn("body") or "") if callable(body_fn) else ""
        if self.supervisor.inspect_url_or_dom_for_checkpoint(
            session, task.account_id, cur_url, body_txt
        ):
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="HALTED_CHECKPOINT_BEFORE_COMMENT_SUBMIT",
            )
            return False, "HALTED_CHECKPOINT_BEFORE_COMMENT_SUBMIT"

        is_real_pw_page = callable(getattr(getattr(page, "mouse", None), "wheel", None))
        comment_sel = SELECTOR_REGISTRY_V1["facebook_group"]["comment_box"]
        comment_box_selectors = [
            comment_sel,
            "div[role='textbox'][aria-label*='Viết bình luận' i]",
            "div[role='textbox'][aria-label*='bình luận' i]",
            "div[role='textbox'][aria-label*='Write a comment' i]",
            "div[role='textbox'][aria-label*='Write an answer' i]",
            "div[role='textbox'][aria-label*='comment' i]",
            "form div[role='textbox'][contenteditable='true']",
        ]
        box = _query_first_selector(page, comment_box_selectors)
        if box is None and is_real_pw_page:
            # On Facebook Groups, the comment textbox is often collapsed until the "Bình luận / Comment" button is clicked
            expand_btn = _query_first_selector(
                page,
                [
                    "div[role='button'][aria-label*='Viết bình luận' i]",
                    "div[role='button'][aria-label*='bình luận' i]",
                    "div[role='button'][aria-label*='Leave a comment' i]",
                    "div[role='button'][aria-label*='comment' i]",
                    "span:has-text('Bình luận')",
                ],
            )
            if expand_btn is not None:
                try:
                    click_fn = getattr(expand_btn, "click", None)
                    if callable(click_fn):
                        click_fn()
                        _safe_wait_ms(page, 1000)
                except Exception:
                    pass
                box = _query_first_selector(page, comment_box_selectors)
        if box is None:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=f"MISSING_COMMENT_BOX_SELECTOR:{comment_sel}",
            )
            return False, "MISSING_COMMENT_BOX_SELECTOR"

        try:
            if is_real_pw_page:
                scroll_fn = getattr(box, "scroll_into_view_if_needed", None)
                if callable(scroll_fn):
                    try:
                        scroll_fn()
                    except Exception:
                        pass
                click_fn = getattr(box, "click", None)
                if callable(click_fn):
                    click_fn()
                    _safe_wait_ms(page, 400)
                kb = getattr(page, "keyboard", None)
                if kb is not None and callable(getattr(kb, "insert_text", None)):
                    lines = comment_text.splitlines() or [comment_text]
                    for idx_ln, ln in enumerate(lines):
                        if ln:
                            kb.insert_text(ln)
                        if idx_ln < len(lines) - 1:
                            kb.press("Shift+Enter")
                    _safe_wait_ms(page, 400)
                    # Prefer clicking Facebook's explicit submit arrow button if enabled, else press Enter
                    submit_btn = _query_first_selector(
                        page,
                        [
                            "#focused-state-composer-submit div[role='button']:not([aria-disabled='true'])",
                            "div[role='button'][aria-label='Bình luận']:not([aria-disabled='true'])",
                            "div[role='button'][aria-label='Comment']:not([aria-disabled='true'])",
                        ],
                    )
                    if submit_btn is not None and callable(getattr(submit_btn, "click", None)):
                        submit_btn.click()
                    else:
                        kb.press("Enter")
                else:
                    fill_fn = getattr(box, "fill", None)
                    press_fn = getattr(box, "press", None)
                    if callable(fill_fn):
                        fill_fn(comment_text)
                    if callable(press_fn):
                        press_fn("Enter")
            else:
                fill_fn = getattr(box, "fill", None)
                press_fn = getattr(box, "press", None)
                if callable(fill_fn):
                    fill_fn(comment_text)
                if callable(press_fn):
                    press_fn("Enter")
        except Exception as exc:
            # Failure during/after typing/pressing Enter -> outcome ambiguous -> UNCERTAIN
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.UNCERTAIN,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=f"COMMENT_SUBMIT_EXCEPTION:{type(exc).__name__}",
            )
            return False, "UNCERTAIN"

        # Verify DOM confirmation after submission (poll up to 4s on real Playwright pages)
        verify_fn = getattr(page, "verify_comment_present", None)
        non_empty_lines = [ln.strip() for ln in comment_text.splitlines() if ln.strip()]
        anchors = [ln[:28] for ln in non_empty_lines[:2] if len(ln) >= 6]
        dom_confirmed = False
        if callable(verify_fn):
            dom_confirmed = bool(verify_fn(comment_text))
        else:
            poll_rounds = 8 if is_real_pw_page else 1
            for _ in range(poll_rounds):
                if is_real_pw_page:
                    _safe_wait_ms(page, 500)
                after_body = str(body_fn("body") or "") if callable(body_fn) else ""
                if comment_text and comment_text in after_body:
                    dom_confirmed = True
                    break
                if is_real_pw_page and anchors and any(a in after_body for a in anchors):
                    # Also verify the comment box cleared so we aren't matching our own unsubmitted draft
                    try:
                        box_txt = str(getattr(box, "inner_text", lambda: "")() or "").strip()
                    except Exception:
                        box_txt = ""
                    if not box_txt or len(box_txt) < 10:
                        dom_confirmed = True
                        break
        if not dom_confirmed:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.UNCERTAIN,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="DOM_COMMENT_VERIFICATION_FAILED_AFTER_SUBMIT",
            )
            return False, "UNCERTAIN"

        ext_id = f"fb_cmt_{fb_post_id or task.id}"
        if task.discovered_post_id:
            dp = session.get(DiscoveredPost, task.discovered_post_id)
            if dp is not None:
                dp.status = DiscoveredPostStatus.COMMENTED.value
        complete_task_dispatch(
            session,
            task_id=task_id,
            outcome=TaskStatus.SUCCEEDED,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            external_msg_id=ext_id,
        )
        return True, ext_id

    def execute_group_post_task(
        self,
        session: Session,
        *,
        task_id: str,
        worker_id: str,
        task_lease_generation: int,
        account_lock_generation: int,
        page: Any,
        catalog_adapter: Any,
    ) -> tuple[bool, str]:
        """
        Execute a leased GROUP_POST task on a Playwright `page`:
        1. Verify supervisor fence and call `authorize_dispatch` with pre-send catalog validator.
        2. Verify no Checkpoint/CAPTCHA before typing (pre-send failure -> `FAILED`).
        3. Open Group post composer, fill validated listing text, and submit:
           - Missing selector before submit -> `FAILED`.
           - Exception during/after submit or missing DOM confirmation -> `UNCERTAIN`.
           - Confirmed in DOM -> `SUCCEEDED` (+ updates linked `PublishPlan.status = SUBMITTED`).
        """
        task = session.get(Task, task_id)
        if not task:
            return False, "TASK_NOT_FOUND"
        if task.type != TaskType.GROUP_POST.value:
            return False, f"UNSUPPORTED_TASK_TYPE:{task.type}"

        if self.supervisor.is_fenced(task.account_id, worker_id, account_lock_generation):
            return False, "WORKER_FENCED_BY_SUPERVISOR"

        validator = catalog_adapter.make_task_validator()
        authorized, reason = authorize_dispatch(
            session,
            task_id=task_id,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            pre_send_catalog_validator=validator,
        )
        if not authorized:
            return False, reason

        try:
            payload = json.loads(task.payload_json or "{}")
        except Exception:
            payload = {}
        post_text = str(payload.get("text") or "").strip()
        if not post_text:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="EMPTY_GROUP_POST_TEXT",
            )
            return False, "EMPTY_GROUP_POST_TEXT"

        group_url = str(payload.get("group_url") or "").strip()
        if not group_url and task.publish_plan_id:
            pp_nav = session.get(PublishPlan, task.publish_plan_id)
            if pp_nav is not None and pp_nav.target_type == "GROUP":
                grp_nav = session.get(FacebookGroup, pp_nav.target_id)
                if grp_nav is not None and grp_nav.fb_group_id:
                    group_url = f"https://www.facebook.com/groups/{grp_nav.fb_group_id}/"

        cur_url = str(getattr(page, "url", "") or "")
        if group_url and group_url.rstrip("/") not in cur_url.rstrip("/"):
            _safe_page_goto(page, group_url)
            _safe_wait_ms(page, 1200)
            cur_url = str(getattr(page, "url", "") or group_url or "")

        body_fn = getattr(page, "inner_text", None)
        body_txt = str(body_fn("body") or "") if callable(body_fn) else ""
        if self.supervisor.inspect_url_or_dom_for_checkpoint(
            session, task.account_id, cur_url, body_txt
        ):
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="HALTED_CHECKPOINT_BEFORE_GROUP_POST",
            )
            return False, "HALTED_CHECKPOINT_BEFORE_GROUP_POST"

        qs_fn = getattr(page, "query_selector", None)
        trigger_sel = SELECTOR_REGISTRY_V1["facebook_group"]["composer_trigger"]
        trigger_btn = _query_first_selector(
            page,
            [
                trigger_sel,
                "div[role='button']:has-text('Write something')",
                "div[role='button']:has-text('Tạo bài viết')",
            ],
        )
        if trigger_btn is not None:
            click_fn = getattr(trigger_btn, "click", None)
            if callable(click_fn):
                click_fn()

        box_sel = SELECTOR_REGISTRY_V1["facebook_group"]["comment_box"]
        box = _query_first_selector(
            page,
            [
                box_sel,
                "div[role='dialog'] div[role='textbox'][contenteditable='true']",
            ],
        )
        if box is None:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=f"MISSING_GROUP_COMPOSER_SELECTOR:{box_sel}",
            )
            return False, "MISSING_GROUP_COMPOSER_SELECTOR"

        try:
            fill_fn = getattr(box, "fill", None)
            if callable(fill_fn):
                fill_fn(post_text)
            submit_btn = (
                qs_fn("div[aria-label='Đăng'], div[aria-label='Post'], button[type='submit']")
                if callable(qs_fn)
                else None
            )
            if submit_btn is not None and callable(getattr(submit_btn, "click", None)):
                submit_btn.click()
            else:
                press_fn = getattr(box, "press", None)
                if callable(press_fn):
                    press_fn("Control+Enter")
        except Exception as exc:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.UNCERTAIN,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=f"GROUP_POST_SUBMIT_EXCEPTION:{type(exc).__name__}",
            )
            return False, "UNCERTAIN"

        after_body = str(body_fn("body") or "") if callable(body_fn) else ""
        verify_fn = getattr(page, "verify_post_present", None)
        dom_confirmed = (
            bool(verify_fn(post_text))
            if callable(verify_fn)
            else (post_text[:40] in after_body)
        )
        if not dom_confirmed:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.UNCERTAIN,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="DOM_GROUP_POST_VERIFICATION_FAILED",
            )
            return False, "UNCERTAIN"

        ext_id = f"fb_grp_post_{task.publish_plan_id or task.id}"
        if task.publish_plan_id:
            pp = session.get(PublishPlan, task.publish_plan_id)
            if pp is not None:
                pp.status = PublishPlanStatus.SUBMITTED.value
                pp.external_post_id = ext_id
                pp.updated_at = utcnow()
        complete_task_dispatch(
            session,
            task_id=task_id,
            outcome=TaskStatus.SUCCEEDED,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            external_msg_id=ext_id,
        )
        return True, ext_id

    def execute_group_reply_check_task(
        self,
        session: Session,
        *,
        task_id: str,
        worker_id: str,
        task_lease_generation: int,
        account_lock_generation: int,
        page: Any,
    ) -> tuple[bool, str]:
        """
        Execute a leased GROUP_REPLY_CHECK task on a Playwright `page`:
        1. Verify supervisor fence and authorize dispatch (read-only check; no catalog validator required).
        2. Navigate to `post_url` if provided and verify no Checkpoint/CAPTCHA appears.
        3. Extract visible comment replies from DOM/hook and invoke `detect_customer_reply_on_comment`.
        4. Mark task `SUCCEEDED` cleanly.
        """
        task = session.get(Task, task_id)
        if not task:
            return False, "TASK_NOT_FOUND"
        if task.type != TaskType.GROUP_REPLY_CHECK.value:
            return False, f"UNSUPPORTED_TASK_TYPE:{task.type}"

        if self.supervisor.is_fenced(task.account_id, worker_id, account_lock_generation):
            return False, "WORKER_FENCED_BY_SUPERVISOR"

        authorized, reason = authorize_dispatch(
            session,
            task_id=task_id,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            pre_send_catalog_validator=None,
        )
        if not authorized:
            return False, reason

        try:
            payload = json.loads(task.payload_json or "{}")
        except Exception:
            payload = {}

        discovered_post_id = str(payload.get("discovered_post_id") or "").strip()
        fb_post_id = str(payload.get("fb_post_id") or "").strip()
        if not discovered_post_id and fb_post_id:
            row = (
                session.query(DiscoveredPost)
                .filter(DiscoveredPost.fb_post_id == fb_post_id)
                .order_by(DiscoveredPost.created_at.desc())
                .first()
            )
            if row is not None:
                discovered_post_id = row.id

        post_url = str(payload.get("post_url") or "").strip()
        if not post_url and discovered_post_id:
            row = session.get(DiscoveredPost, discovered_post_id)
            if row is not None and row.post_url:
                post_url = row.post_url

        if post_url:
            goto_fn = getattr(page, "goto", None)
            if callable(goto_fn):
                try:
                    goto_fn(post_url)
                except Exception as exc:
                    complete_task_dispatch(
                        session,
                        task_id=task_id,
                        outcome=TaskStatus.FAILED,
                        worker_id=worker_id,
                        task_lease_generation=task_lease_generation,
                        account_lock_generation=account_lock_generation,
                        error_message=f"REPLY_CHECK_GOTO_FAILED:{type(exc).__name__}",
                    )
                    return False, f"REPLY_CHECK_GOTO_FAILED:{type(exc).__name__}"

        cur_url = str(getattr(page, "url", "") or post_url or "")
        body_fn = getattr(page, "inner_text", None)
        body_txt = ""
        if callable(body_fn):
            try:
                body_txt = str(body_fn("body") or "")
            except Exception:
                body_txt = ""

        if self.supervisor.inspect_url_or_dom_for_checkpoint(
            session, task.account_id, cur_url, body_txt
        ):
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="HALTED_CHECKPOINT_BEFORE_REPLY_CHECK",
            )
            return False, "HALTED_CHECKPOINT_BEFORE_REPLY_CHECK"

        observed_replies: list[dict[str, str]] = []
        extract_fn = getattr(page, "extract_comments", None)
        if callable(extract_fn):
            raw_comments = extract_fn() or []
            for item in raw_comments:
                if isinstance(item, dict):
                    observed_replies.append(
                        {
                            "author_id": str(item.get("author_id") or ""),
                            "text": str(item.get("text") or ""),
                        }
                    )
        else:
            qsa_fn = getattr(page, "query_selector_all", None)
            if callable(qsa_fn):
                for el in qsa_fn("div[role='article']") or []:
                    if isinstance(el, dict):
                        observed_replies.append(
                            {
                                "author_id": str(el.get("author_id") or ""),
                                "text": str(el.get("text") or ""),
                            }
                        )
                    else:
                        get_attr = getattr(el, "get_attribute", None)
                        inner_txt = getattr(el, "inner_text", None)
                        observed_replies.append(
                            {
                                "author_id": str(get_attr("data-author-id") or "")
                                if callable(get_attr)
                                else "",
                                "text": str(inner_txt() or "") if callable(inner_txt) else "",
                            }
                        )

        replied = False
        if discovered_post_id:
            replied = self.detect_customer_reply_on_comment(
                session,
                discovered_post_id=discovered_post_id,
                observed_replies=observed_replies,
            )

        complete_task_dispatch(
            session,
            task_id=task_id,
            outcome=TaskStatus.SUCCEEDED,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
        )
        return True, "CUSTOMER_REPLY_DETECTED" if replied else "NO_NEW_REPLY"


class PersonalMessengerAdapter:
    """
    15-assessment-and-implementation-plan.md §3.2 (1e) & 08-validation-and-rollout.md §1 (PoC-6):
    Implements the 3 progressive tiers for Personal Messenger:
    - N0 (`N0_NOTIFY_ONLY`): Detects new message on Messenger.com and sends Telegram alert with direct thread link.
    - N1 (`N1_READ_SYNC_CHATWOOT`): Also ingests message into Bridge DB and pushes to Chatwoot API Channel for viewing.
    - N2 (`N2_TWO_WAY_REPLY`): Full two-way sync allowing replies from Chatwoot to be dispatched back to Messenger.com.
    Explicitly reports `meets_full_two_way_goal = (tier == N2_TWO_WAY_REPLY)` per file 08 rules (never claims N0/N1 passed full 2-way PoC-6).
    """

    def __init__(
        self,
        tier: PersonalMessengerTier = PersonalMessengerTier.N2_TWO_WAY_REPLY,
        chatwoot_client: ChatwootClient | None = None,
        pw_supervisor: PlaywrightSupervisor | None = None,
        dry_run: bool | None = None,
    ):
        self.tier = tier
        effective_dry_run = (
            dry_run if dry_run is not None else not bool(settings.chatwoot_api_access_token)
        )
        self.chatwoot = chatwoot_client or ChatwootClient(dry_run=effective_dry_run)
        self.supervisor = pw_supervisor or supervisor

    @property
    def meets_full_two_way_goal(self) -> bool:
        """08-validation-and-rollout.md §1 & 15-assessment §3.2: N0/N1 must NOT be auto-counted as passing full 2-way PoC-6."""
        return self.tier == PersonalMessengerTier.N2_TWO_WAY_REPLY

    def handle_observed_dom_message(
        self,
        session: Session,
        *,
        account_id: str,
        external_thread_id: str,
        external_msg_id: str,
        content_text: str,
        is_outgoing_on_dom: bool = False,
        customer_name: str | None = None,
        source_group_id: str | None = None,
        chatwoot_conversation_id: int | None = None,
        current_url: str = "https://www.messenger.com/",
        page_text_snippet: str = "",
    ) -> dict[str, Any]:
        # 1. Check for E2EE PIN prompt or Checkpoint first
        if self.supervisor.inspect_url_or_dom_for_checkpoint(
            session, account_id, current_url, page_text_snippet
        ):
            return {
                "status": "HALTED_NEEDS_HUMAN_AUTH",
                "tier": self.tier.value,
                "meets_full_two_way_goal": False,
            }

        thread_link = f"https://www.messenger.com/t/{external_thread_id}"

        # Tier N0: Always notify Telegram on new incoming customer message
        if not is_outgoing_on_dom:
            notifier.send_alert(
                title=f"Tin nhắn Messenger Cá nhân Mới ({account_id})",
                body=f"Khách: {customer_name or external_thread_id}\nNội dung: {content_text[:200]}",
                link=thread_link,
            )

        if self.tier == PersonalMessengerTier.N0_NOTIFY_ONLY:
            return {
                "status": "N0_NOTIFIED_ONLY",
                "tier": self.tier.value,
                "meets_full_two_way_goal": False,
                "thread_link": thread_link,
            }

        # Tier N1 & N2: Ingest into Bridge DB (with echo matching & UNKNOWN_OUTGOING fail-safe)
        outcome = observe_personal_messenger_event(
            session,
            account_id=account_id,
            external_thread_id=external_thread_id,
            external_msg_id=external_msg_id,
            is_outgoing_on_dom=is_outgoing_on_dom,
            content_text=content_text,
            customer_name=customer_name,
        )

        conv = session.get(Conversation, outcome.conversation_id) if outcome.conversation_id else None
        if conv is not None and chatwoot_conversation_id is not None and chatwoot_conversation_id > 0:
            if conv.chatwoot_conversation_id is None:
                conv.chatwoot_conversation_id = chatwoot_conversation_id
                session.commit()

        # Auto-provision Chatwoot Contact + Conversation when Chatwoot API is active (not dry_run)
        if conv is not None and conv.chatwoot_conversation_id is None and not self.chatwoot.dry_run:
            acc_row = session.get(Account, account_id)
            inbox_id = acc_row.chatwoot_inbox_id if acc_row is not None else None
            if inbox_id is not None and inbox_id > 0:
                provisioned_id = self.chatwoot.ensure_contact_and_conversation(
                    inbox_id=inbox_id,
                    external_thread_id=external_thread_id,
                    customer_name=customer_name or conv.customer_name,
                    source_tag=f"src:group:{source_group_id}" if source_group_id else conv.source_tag,
                )
                if provisioned_id is not None and provisioned_id > 0:
                    conv.chatwoot_conversation_id = provisioned_id
                    session.commit()

        # Attach source attribution tag `src:group:<group_id>` if this customer came from a Group comment
        if conv is not None and source_group_id:
            if not conv.source_tag:
                conv.source_tag = f"src:group:{source_group_id}"
                session.commit()
                if conv.chatwoot_conversation_id and conv.chatwoot_conversation_id > 0:
                    self.chatwoot.add_conversation_labels(
                        chatwoot_conversation_id=conv.chatwoot_conversation_id,
                        labels=[conv.source_tag],
                    )

        # Sync message view to Chatwoot API Channel if not duplicate/echo
        # IMP-06: NEVER fall back to conversation ID 1001 when mapping is missing!
        chatwoot_synced = False
        chatwoot_sync_reason: str | None = None
        if outcome.action in ("INGESTED_INBOUND", "UNKNOWN_OUTGOING_FAILSAFE_HUMAN_ACTIVE"):
            cw_conv_id = conv.chatwoot_conversation_id if conv is not None else None
            if cw_conv_id is None or cw_conv_id <= 0:
                chatwoot_synced = False
                chatwoot_sync_reason = "MISSING_CHATWOOT_CONVERSATION_MAPPING_MANUAL_HANDLING"
            else:
                self.chatwoot.create_message(
                    chatwoot_conversation_id=cw_conv_id,
                    content=content_text,
                    message_type="incoming" if not is_outgoing_on_dom else "outgoing",
                    private=False,
                    source_id=f"br:sync:{external_msg_id}" if is_outgoing_on_dom else None,
                )
                chatwoot_synced = True
                chatwoot_sync_reason = "SYNCED_TO_CHATWOOT"

        return {
            "status": outcome.action,
            "tier": self.tier.value,
            "meets_full_two_way_goal": self.meets_full_two_way_goal,
            "conversation_id": outcome.conversation_id,
            "handoff_state": outcome.handoff_state,
            "chatwoot_synced": chatwoot_synced,
            "chatwoot_sync_reason": chatwoot_sync_reason,
        }

    def execute_outbound_messenger_task(
        self,
        session: Session,
        *,
        task_id: str,
        worker_id: str,
        task_lease_generation: int,
        account_lock_generation: int,
        page: Any,
        catalog_adapter: Any | None = None,
    ) -> tuple[bool, str]:
        """
        IMP-06/S5: Execute a leased MESSENGER_SEND task on a Playwright `page` (Tier N2 only).
        Enforces `authorize_dispatch`, E2EE PIN / Checkpoint detection, DOM message input submission,
        DOM echo verification, and `complete_task_dispatch`.
        """
        if self.tier != PersonalMessengerTier.N2_TWO_WAY_REPLY:
            return False, f"OUTBOUND_MESSENGER_REQUIRES_N2_TIER:{self.tier.value}"

        task = session.get(Task, task_id)
        if not task:
            return False, "TASK_NOT_FOUND"
        if task.type != TaskType.MESSENGER_SEND.value:
            return False, f"UNSUPPORTED_TASK_TYPE:{task.type}"

        if self.supervisor.is_fenced(task.account_id, worker_id, account_lock_generation):
            return False, "WORKER_FENCED_BY_SUPERVISOR"

        validator = catalog_adapter.make_task_validator() if catalog_adapter is not None else None
        authorized, reason = authorize_dispatch(
            session,
            task_id=task_id,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            pre_send_catalog_validator=validator,
        )
        if not authorized:
            return False, reason

        try:
            payload = json.loads(task.payload_json or "{}")
        except Exception:
            payload = {}
        msg_text = str(payload.get("text") or "").strip()
        thread_id = str(payload.get("external_thread_id") or "").strip()

        cur_url = str(getattr(page, "url", "") or f"https://www.messenger.com/t/{thread_id}")
        body_fn = getattr(page, "inner_text", None)
        body_txt = str(body_fn("body") or "") if callable(body_fn) else ""
        qs_fn = getattr(page, "query_selector", None)
        pin_sel = SELECTOR_REGISTRY_V1["messenger_personal"]["e2ee_pin_modal"]
        has_pin_modal = callable(qs_fn) and (qs_fn(pin_sel) is not None)
        if has_pin_modal:
            body_txt = f"{body_txt} e2ee_pin_prompt"

        if self.supervisor.inspect_url_or_dom_for_checkpoint(
            session, task.account_id, cur_url, body_txt
        ):
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="HALTED_CHECKPOINT_OR_E2EE_PIN_BEFORE_SEND",
            )
            return False, "HALTED_CHECKPOINT_OR_E2EE_PIN_BEFORE_SEND"

        # Ported from revidapi-social-extension (scan.js verifyRecipient):
        # Verify the active Messenger URL & optional title match the target thread/customer before typing.
        expected_name = str(payload.get("customer_name") or "").strip() or None
        observed_title_attr = getattr(page, "conversation_title", None)
        observed_title = (
            str(observed_title_attr() if callable(observed_title_attr) else observed_title_attr).strip()
            if observed_title_attr is not None
            else None
        )
        recipient_ok, recipient_reason = verify_messenger_recipient(
            cur_url,
            expected_thread_id=thread_id or None,
            expected_customer_name=expected_name,
            observed_title=observed_title,
        )
        if not recipient_ok:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=recipient_reason,
            )
            return False, recipient_reason

        input_sel = SELECTOR_REGISTRY_V1["messenger_personal"]["message_input"]
        msg_box = qs_fn(input_sel) if callable(qs_fn) else None
        if msg_box is None:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=f"MISSING_MESSENGER_INPUT_SELECTOR:{input_sel}",
            )
            return False, "MISSING_MESSENGER_INPUT_SELECTOR"

        try:
            fill_fn = getattr(msg_box, "fill", None)
            press_fn = getattr(msg_box, "press", None)
            if callable(fill_fn):
                fill_fn(msg_text)
            if callable(press_fn):
                press_fn("Enter")
        except Exception as exc:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.UNCERTAIN,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message=f"MESSENGER_SUBMIT_EXCEPTION:{type(exc).__name__}",
            )
            return False, "UNCERTAIN"

        after_body = str(body_fn("body") or "") if callable(body_fn) else ""
        if not msg_text or msg_text not in after_body:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.UNCERTAIN,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="MESSENGER_DOM_ECHO_VERIFICATION_FAILED",
            )
            return False, "UNCERTAIN"

        ext_msg_id = f"fb_msg_{thread_id}_{task.id}"
        complete_task_dispatch(
            session,
            task_id=task_id,
            outcome=TaskStatus.SUCCEEDED,
            worker_id=worker_id,
            task_lease_generation=task_lease_generation,
            account_lock_generation=account_lock_generation,
            external_msg_id=ext_msg_id,
        )
        return True, ext_msg_id

    def poll_messenger_inbox_slice(
        self,
        session: Session,
        *,
        account_id: str,
        page: Any,
        max_threads: int = 5,
        max_messages: int = 10,
        catalog_adapter: Any | None = None,
    ) -> dict[str, Any]:
        """
        Bounded <=15s Playwright Messenger inbox poll slice:
        1. Halts cleanly on checkpoint / E2EE PIN restoration modal (`NEEDS_HUMAN_AUTH`).
        2. Extracts observed messages (`page.extract_unread_threads` or thread list selector).
        3. Calls `handle_observed_dom_message` to ingest, prevent echo, and push to Chatwoot.
        4. When an inbound message lands on an active `AI_DRAFT` / `AI_AUTO` conversation,
           triggers `MessengerAIConsultant.handle_customer_turn`.
        """
        t0 = time.perf_counter()
        cur_url = str(getattr(page, "url", "") or "https://www.messenger.com/")
        body_fn = getattr(page, "inner_text", None)
        body_txt = ""
        if callable(body_fn):
            try:
                body_txt = str(body_fn("body") or "")
            except Exception:
                body_txt = ""

        qs_fn = getattr(page, "query_selector", None)
        pin_modal = None
        if callable(qs_fn):
            try:
                pin_modal = qs_fn(SELECTOR_REGISTRY_V1["messenger_personal"]["e2ee_pin_modal"])
            except Exception:
                pin_modal = None

        effective_snippet = (
            f"{body_txt} e2ee_pin_prompt".strip() if pin_modal is not None else body_txt
        )
        if self.supervisor.inspect_url_or_dom_for_checkpoint(
            session, account_id, cur_url, effective_snippet
        ):
            return {
                "ok": False,
                "action": "HALTED_NEEDS_HUMAN_AUTH",
                "processed_messages": 0,
                "ai_actions": [],
            }

        raw_items: list[dict[str, Any]] = []
        extract_fn = getattr(page, "extract_unread_threads", None)
        if callable(extract_fn):
            extracted = extract_fn(max_threads, max_messages) or []
            for item in extracted:
                if isinstance(item, dict):
                    raw_items.append(item)
        else:
            qsa_fn = getattr(page, "query_selector_all", None)
            if callable(qsa_fn):
                for el in (qsa_fn(SELECTOR_REGISTRY_V1["messenger_personal"]["thread_list"]) or [])[
                    :max_threads
                ]:
                    if isinstance(el, dict):
                        raw_items.append(el)
                    else:
                        get_attr = getattr(el, "get_attribute", None)
                        inner_txt = getattr(el, "inner_text", None)
                        tid = str(get_attr("data-thread-id") or "") if callable(get_attr) else ""
                        mid = str(get_attr("data-message-id") or "") if callable(get_attr) else ""
                        txt = str(inner_txt() or "").strip() if callable(inner_txt) else ""
                        if tid and mid and txt:
                            raw_items.append(
                                {
                                    "external_thread_id": tid,
                                    "external_msg_id": mid,
                                    "content_text": txt,
                                    "customer_name": (
                                        str(get_attr("data-customer-name") or "") or None
                                        if callable(get_attr)
                                        else None
                                    ),
                                    "is_outgoing_on_dom": False,
                                }
                            )

        processed = 0
        ai_actions: list[dict[str, Any]] = []
        for item in raw_items[:max_messages]:
            if (time.perf_counter() - t0) >= float(settings.slice_max_seconds):
                break
            ext_thread_id = str(item.get("external_thread_id") or "").strip()
            ext_msg_id = str(item.get("external_msg_id") or "").strip()
            content_text = str(item.get("content_text") or item.get("text") or "").strip()
            if not ext_thread_id or not ext_msg_id or not content_text:
                continue

            is_outgoing = bool(item.get("is_outgoing_on_dom", False))
            cw_conv_raw = item.get("chatwoot_conversation_id")
            cw_conv_id = int(cw_conv_raw) if isinstance(cw_conv_raw, int) else None
            res = self.handle_observed_dom_message(
                session,
                account_id=account_id,
                external_thread_id=ext_thread_id,
                external_msg_id=ext_msg_id,
                content_text=content_text,
                is_outgoing_on_dom=is_outgoing,
                customer_name=(
                    str(item.get("customer_name")).strip()
                    if item.get("customer_name")
                    else None
                ),
                source_group_id=(
                    str(item.get("source_group_id")).strip()
                    if item.get("source_group_id")
                    else None
                ),
                chatwoot_conversation_id=cw_conv_id,
                current_url=cur_url,
                page_text_snippet=body_txt,
            )
            processed += 1
            if res.get("status") == "HALTED_NEEDS_HUMAN_AUTH":
                return {
                    "ok": False,
                    "action": "HALTED_NEEDS_HUMAN_AUTH",
                    "processed_messages": processed,
                    "ai_actions": ai_actions,
                }

            conv_id = res.get("conversation_id")
            if (
                res.get("status") == "INGESTED_INBOUND"
                and not is_outgoing
                and isinstance(conv_id, str)
                and conv_id
            ):
                conv = session.get(Conversation, conv_id)
                if conv is not None and conv.handoff_state in (
                    HandoffState.AI_DRAFT.value,
                    HandoffState.AI_AUTO.value,
                ):
                    from app.catalog.adapter import CatalogAdapter
                    from app.core.kpi import MessengerAIConsultant

                    consultant = MessengerAIConsultant(
                        catalog_adapter=catalog_adapter or CatalogAdapter(),
                        chatwoot_client=self.chatwoot,
                    )
                    ai_res = consultant.handle_customer_turn(
                        session,
                        conversation_id=conv.id,
                        customer_text=content_text,
                    )
                    ai_actions.append(ai_res)

        return {
            "ok": True,
            "action": "MESSENGER_POLLED",
            "processed_messages": processed,
            "ai_actions": ai_actions,
        }

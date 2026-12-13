"""
Playwright Transport for Facebook Group (T2 Network Response Listener + DOM Fallback, ≤ 15s Slice)
and Personal Messenger 3-Tier Adapter (N0 Alert -> N1 Read-Only Sync -> N2 Two-Way Reply).
"""
from __future__ import annotations

import json
import random
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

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
    Message,
    PublishPlan,
    PublishPlanStatus,
    SenderOrigin,
    Task,
    TaskOrigin,
    TaskStatus,
    TaskType,
    utcnow,
)
from app.core.sync import observe_personal_messenger_event
from app.hunting.context import Reading, prompt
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
    incomplete: bool = False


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
    m_user = re.search(r"/(?:user/|profile\.php\?id=)(\d{6,25})(?!\d)", author_href)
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
        incomplete=bool(dom_card.get("incomplete")),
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

_FB_GROUP_DOM_EXTRACT_JS = r"""async () => {
  const feed = document.querySelector("div[role='feed']");
  if (!feed) return [];
  const rawNodes = Array.from(feed.querySelectorAll("div[role='article']"));
  const articles = rawNodes.filter((el) => {
    if (el.parentElement.closest("[role='article']")) return false;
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
  const messages = el => Array.from(el.querySelectorAll("[data-ad-preview='message'], [data-ad-comet-preview='message']"))
    .filter(m => (m.closest("[role='article']") || el) === el);
  const more = el => messages(el).flatMap(m => Array.from(m.querySelectorAll("[role='button'], button")))
    .filter(b => !b.closest("a,form,[contenteditable=true]") && b.getClientRects().length &&
      /^(xem thêm|see more)$/i.test(b.innerText.trim()));
  const visible = candidates.filter(el => {
    const r = el.getBoundingClientRect();
    return r.bottom > 0 && r.top < innerHeight + 200;
  }).slice(0, 20);
  const owned = (el, selector) => Array.from(el.querySelectorAll(selector))
    .filter(n => (n.closest("[role='article']") || el) === el);
  const authorId = href => (href || "").match(/(?:\/user\/|\/profile\.php\?id=)(\d{6,25})/)?.[1] || "";
  const commentButton = b => !b.closest("a,form,[contenteditable=true]") && b.getClientRects().length &&
    /^(?:xem (?:thêm )?(?:\d+ )?(?:bình luận|phản hồi|câu trả lời)(?: khác| trước)?|view (?:all |more |previous )?(?:\d+ )?(?:more )?(?:comments|replies|reply))$/i.test(b.innerText.trim());
  const thread = root => {
    const nodes = Array.from(root.querySelectorAll("[role='article']")).slice(0,40);
    const comments = [];
    const ids = new Map();
    for (const n of nodes) {
      const link = owned(n,"a[href*='comment_id=']")[0];
      const params = link ? new URL(link.href,document.baseURI).searchParams : null;
      const reply = params?.get("reply_comment_id");
      const id = reply || params?.get("comment_id") || n.getAttribute("data-comment-id");
      if (!id || !/^\d{1,30}$/.test(id)) continue;
      ids.set(n,id);
      const parent = n.parentElement.closest("[role='article']");
      const parentId = (parent !== root && ids.get(parent)) || (reply && params.get("comment_id")) || null;
      const author = owned(n,"h2 a[href], h3 a[href], h4 a[href], strong a[href], a[role='link'][tabindex='0']")[0];
      const body = owned(n,"[data-ad-preview='message'],[data-ad-comet-preview='message'],div[dir='auto']")
        .filter(v=>!v.closest("a,button,[role='button'],[contenteditable=true]"))
        .map(v=>v.innerText.trim()).filter(Boolean).sort((a,b)=>b.length-a.length)[0];
      if (body) comments.push({id,parent:parentId,author_id:authorId(author?.href),text:body.slice(0,500)});
    }
    return {comments,more_comments:nodes.length>comments.length ||
      Array.from(root.querySelectorAll("[role='button'],button")).some(commentButton)};
  };
  const album = (el, pid) => {
    const photos = [];
    let extra = 0;
    if (pid) for (const a of owned(el,"a[href*='/photo']")) {
      const url = new URL(a.href,document.baseURI);
      if (url.protocol !== "https:" || !/(^|\.)facebook\.com$/.test(url.hostname)) continue;
      const fid = url.searchParams.get("fbid") || url.pathname.match(/\/photos\/(?:[^/]+\/)?(\d{6,25})\/?$/)?.[1];
      const img = a.querySelector("img");
      if (!fid || !/^\d{6,25}$/.test(fid) || !img || photos.includes(fid)) continue;
      img.dataset.huntPhoto = pid+"-"+fid;
      const count = a.innerText.trim().match(/^\+(\d{1,4})$/);
      if (count) extra = Number(count[1]);
      photos.push(fid);
    }
    return {photos:photos.slice(0,12),photo_total:photos.length+extra};
  };
  const toggles = visible.flatMap(el => Array.from(el.querySelectorAll("[role='button'],button")))
    .filter(commentButton).slice(0,3);
  for (const b of toggles) if (b.isConnected) b.click();
  if (toggles.length) await new Promise(r=>setTimeout(r,160));

  const expanded = new Set();
  for (const el of visible) {
    const button = more(el)[0];
    if (button && el.isConnected) {
      expanded.add(el);
      button.click();
    }
  }
  if (expanded.size) await new Promise(resolve => setTimeout(resolve, 180));
  for (const el of visible) {
    if (!el.isConnected) continue;
    const linkEl = owned(el,"a[href*='/posts/'], a[href*='/permalink/'], a[href*='multi_permalinks='], a[href*='story_fbid=']")[0];
    const permalinkHref = linkEl ? (linkEl.getAttribute("href") || linkEl.href || "") : "";
    const authorEl = owned(el,"h2 a[href], h3 a[href], h4 a[href], strong a[href]")[0];
    const authorHref = authorEl ? (authorEl.getAttribute("href") || authorEl.href || "") : "";
    const authorName = authorEl ? (authorEl.textContent || "").trim() : "";
    const msgEls = messages(el);
    let txt = msgEls.map((m) => (m.innerText || "").trim()).filter(Boolean).join("\n");
    const pid = permalinkHref.match(/(?:\/(?:posts|permalink)\/|multi_permalinks=|story_fbid=)(\d{8,25})/)?.[1];
    const media = album(el,pid);
    const discussion = thread(el);
    if (!txt && !media.photo_total) {
      txt = owned(el,"div[dir='auto']").map(d=>d.innerText.trim()).filter(t=>t.length>=12).slice(0,6).join("\n");
    }
    const utimeEl = el.querySelector("[data-utime]");
    let createdTs = utimeEl ? parseInt(utimeEl.getAttribute("data-utime") || "0", 10) : null;
    if (!createdTs && linkEl) createdTs = parseRelativeTime(linkEl.textContent || linkEl.getAttribute("aria-label") || "");
    const cm = (el.innerText || "").match(/(\d+)\s*(?:bình luận|comments?)/i);
    const commentsCount = cm ? parseInt(cm[1], 10) : 0;
    if (txt || permalinkHref) {
      out.push({
        permalink_href: permalinkHref,
        ...media, ...discussion,
        more_comments: discussion.more_comments || commentsCount > discussion.comments.length,
        incomplete: more(el).length > 0 || (!msgEls.length && !media.photo_total),
        truncated: more(el).length > 0,
        expanded: expanded.has(el) && !more(el).length && msgEls.length > 0,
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
        try:
            el = qs_fn(sel)
        except Exception:
            el = None
        if el is not None:
            return el
    return None


def _norm_ws(text: str | None) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


_PENDING_APPROVAL_MARKERS = (
    "chờ quản trị viên phê duyệt",
    "đang chờ phê duyệt",
    "đang chờ duyệt",
    "bài viết đang chờ",
    "bình luận đang chờ",
    "pending admin approval",
    "pending approval",
    "submitted for approval",
    "thanks for your post",
)

# Strict toast/banner markers for newly submitted Group posts (avoids false positives from Group left-sidebar 'Bài viết đang chờ' menu links)
_POST_PENDING_TOAST_MARKERS = (
    "chờ quản trị viên phê duyệt",
    "đã gửi cho quản trị viên",
    "quản trị viên phê duyệt bài viết",
    "bài viết của bạn đang chờ",
    "bài viết của bạn đã được gửi",
    "pending admin approval",
    "submitted for approval",
    "thanks for your post",
)

_POST_COMMENTS_DISABLED_MARKERS = (
    "đã tắt tính năng bình luận",
    "tính năng bình luận đã bị tắt",
    "commenting has been turned off",
    "comments on this post have been limited",
    "nội dung này hiện không hiển thị",
    "this content isn't available right now",
)

_MESSENGER_THREAD_UNAVAILABLE_MARKERS = (
    "bạn không thể trả lời cuộc trò chuyện này",
    "you can't reply to this conversation",
    "người này hiện không nhận tin nhắn",
    "this person isn't receiving messages right now",
    "tài khoản này không thể nhận tin nhắn của bạn",
)

_MESSENGER_UNREAD_THREADS_JS = r"""(args) => {
  const maxThreads = (args && args.maxThreads) || 5;
  const links = Array.from(document.querySelectorAll("a[href*='/t/'], a[href*='/messages/t/']"));
  const out = [];
  const seen = new Set();
  for (const a of links) {
    const rawHref = a.getAttribute("href") || a.href || "";
    const m = rawHref.match(/\/(?:messages\/)?t\/([A-Za-z0-9._-]+)\/?/);
    if (!m) continue;
    const tid = m[1];
    if (!tid || tid === "e2ee" || seen.has(tid)) continue;
    const row = a.closest("div[role='row'], div[role='listitem']") || a;
    const aria = (a.getAttribute("aria-label") || row.getAttribute("aria-label") || "").trim();
    const rowText = (row.innerText || "").trim();
    const lowerAria = aria.toLowerCase();
    const isUnread =
      lowerAria.includes("chưa đọc") ||
      lowerAria.includes("unread") ||
      Boolean(row.querySelector("[aria-label*='chưa đọc' i], [aria-label*='unread' i]"));
    if (!isUnread) continue;
    const lines = rowText.split(/\n+/).map((s) => s.trim()).filter(Boolean);
    if (lines.length < 2) continue;
    const customerName = lines[0].slice(0, 120);
    const snippet = lines.find((ln, idx) => idx > 0 && ln.length >= 2 && !/^\d+\s*(phút|giờ|ngày|p|h|d|m)$/i.test(ln)) || "";
    if (!snippet || snippet.startsWith("Bạn:") || snippet.startsWith("You:")) continue;
    seen.add(tid);
    let h = 2166136261;
    const sig = tid + "|" + snippet;
    for (let i = 0; i < sig.length; i++) {
      h ^= sig.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    const msgId = "dom_unr_" + tid + "_" + (h >>> 0).toString(16);
    out.push({
      external_thread_id: tid,
      external_msg_id: msgId,
      content_text: snippet.slice(0, 1000),
      customer_name: customerName,
      is_outgoing_on_dom: false,
    });
    if (out.length >= maxThreads) break;
  }
  return out;
}"""

_SAFE_VARIATION_FOOTERS = (
    "Bên CitiLap kiểm định 12 bước kỹ thuật và hỗ trợ đồng kiểm toàn quốc ạ.",
    "Máy sẵn tại showroom 23/40 Tạ Quang Bửu (HN) & 40 Trần Hưng Đạo (BN) ạ.",
    "CitiLap áp dụng 1 đổi 1 trong 7 ngày đầu nếu phát sinh lỗi phần cứng NSX ạ.",
    "Shop hỗ trợ quay video test máy thực tế và trả góp linh hoạt nếu bạn cần nhé.",
)


def _chunk_line_for_human_typing(line: str, *, min_len: int = 12, max_len: int = 26) -> list[str]:
    """Split a text line on word boundaries into natural typing bursts (preserving UTF-8 Vietnamese marks)."""
    if len(line) <= max_len:
        return [line] if line else []
    words = line.split(" ")
    chunks: list[str] = []
    buf = ""
    target = random.randint(min_len, max_len)
    for idx, w in enumerate(words):
        piece = w if idx == len(words) - 1 else (w + " ")
        if buf and len(buf) + len(piece) > target:
            chunks.append(buf)
            buf = piece
            target = random.randint(min_len, max_len)
        else:
            buf += piece
    if buf:
        chunks.append(buf)
    return chunks


def _human_paced_lexical_type(page: Any, box: Any, text: str) -> bool:
    """
    Type multiline text into a Facebook/Messenger Lexical `contenteditable` editor cleanly:
    - Scrolls into view, clicks to focus, waits a natural cursor-focus delay.
    - Uses `keyboard.insert_text` in word-aligned bursts with micro-pauses when
      `settings.enable_human_browser_pacing` is active, and `Shift+Enter` for newlines
      so Enter never prematurely submits half a message!
    Returns True if `keyboard.insert_text` was used, False if caller should fall back to `fill()`.
    """
    scroll_fn = getattr(box, "scroll_into_view_if_needed", None)
    if callable(scroll_fn):
        try:
            scroll_fn()
        except Exception:
            pass
    click_fn = getattr(box, "click", None)
    if callable(click_fn):
        click_fn()
        _safe_wait_ms(page, random.randint(380, 720) if settings.enable_human_browser_pacing else 350)

    kb = getattr(page, "keyboard", None)
    if kb is None or not callable(getattr(kb, "insert_text", None)):
        return False

    lines = text.splitlines() or [text]
    paced = bool(settings.enable_human_browser_pacing)
    for idx_ln, ln in enumerate(lines):
        if ln:
            if paced and len(ln) > 28:
                for burst in _chunk_line_for_human_typing(ln):
                    kb.insert_text(burst)
                    _safe_wait_ms(page, random.randint(28, 70))
            else:
                kb.insert_text(ln)
        if idx_ln < len(lines) - 1:
            if paced:
                _safe_wait_ms(page, random.randint(90, 190))
            kb.press("Shift+Enter")

    _safe_wait_ms(page, random.randint(480, 920) if paced else 450)
    return True


def _diversify_comment_if_recent_duplicate(
    session: Session,
    *,
    account_id: str,
    comment_text: str,
    max_length: int = 580,
) -> str:
    """
    Prevent an account from submitting byte-identical comment text across consecutive Group posts
    (a major trigger for Facebook's automated duplicate-comment spam filter) by appending a short,
    verified CitiLap policy/showroom note when an identical text was sent recently by this account.
    Never modifies SKU prices or specs.
    """
    norm_candidate = _norm_ws(comment_text)
    if not norm_candidate:
        return comment_text
    cutoff = utcnow() - timedelta(hours=24)
    recent_rows = (
        session.query(Task.payload_json)
        .filter(
            Task.account_id == account_id,
            Task.type == TaskType.GROUP_COMMENT.value,
            Task.status.in_(
                [
                    TaskStatus.SENDING.value,
                    TaskStatus.SUCCEEDED.value,
                    TaskStatus.UNCERTAIN.value,
                ]
            ),
            Task.created_at >= cutoff,
        )
        .order_by(Task.created_at.desc())
        .limit(12)
        .all()
    )
    recent_norms: set[str] = set()
    for (raw_p,) in recent_rows:
        try:
            obj = json.loads(raw_p or "{}")
            prev_txt = _norm_ws(str(obj.get("text") or ""))
            if prev_txt:
                recent_norms.add(prev_txt)
        except Exception:
            continue

    if norm_candidate not in recent_norms:
        return comment_text

    for idx in range(len(_SAFE_VARIATION_FOOTERS)):
        footer = _SAFE_VARIATION_FOOTERS[(len(recent_norms) + idx) % len(_SAFE_VARIATION_FOOTERS)]
        candidate = f"{comment_text}\n{footer}"
        if len(candidate) <= max_length and _norm_ws(candidate) not in recent_norms:
            return candidate
    return comment_text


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
        self.read_stats: dict[str, Any] = {}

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

        by_id = {p.fb_post_id: p for p in results}
        for card in dom_cards or []:
            if (time.perf_counter() - t0) >= self.max_slice_seconds:
                return True, results, "SLICE_TIME_BUDGET_REACHED"
            post = extract_post_from_dom_card(card)
            if post.fb_post_id:
                previous = by_id.get(post.fb_post_id)
                if previous is not None:
                    # Keep network identity and timestamps while preferring complete, expanded text.
                    if not post.incomplete and (previous.incomplete or len(post.content_text) > len(previous.content_text)):
                        previous.content_text = post.content_text
                        previous.extracted_phones = post.extracted_phones
                        previous.incomplete = False
                    elif post.incomplete and card.get("truncated") and previous.extraction_source != "dom_fallback":
                        previous.incomplete = True
                if post.fb_post_id not in seen_ids:
                    by_id[post.fb_post_id] = post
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
            if rep.get("parent") and rep.get("parent") != post.external_comment_id:
                continue
            if post.author_id and replier_id == post.author_id:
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
        try:
            from app.core.realtime_bus import publish_realtime_event

            publish_realtime_event(
                topic="publish",
                event_type="plan_state_changed",
                data={"plan_id": plan.id, "status": plan.status},
            )
        except Exception:
            pass
        return plan

    def scan_page_slice(
        self,
        session: Session,
        *,
        account_id: str,
        page: Any,
        target_url: str | None = None,
        scroll_steps: int = 2,
        allowed: Callable[[], bool] | None = None,
        resume_anchor: str | None = None,
        resume_depth: int = 0,
        reading: Reading | None = None,
        max_age: float | None = None,
        reference_time: float | None = None,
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
        self.read_stats = {}
        if allowed and not allowed():
            return False, [], "READ_PAUSED"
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
                _safe_page_goto(page, target_url, timeout_ms=min(9000, int(self.max_slice_seconds * 1000)))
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
            if self.supervisor.inspect_dom_for_facebook_restriction(session, account_id, body_txt):
                return False, [], "HALTED_FB_RESTRICTION_DETECTED"

            def correct_group(url: str) -> bool:
                if not is_real_pw_page or not target_url:
                    return True
                expected, actual = urlsplit(target_url), urlsplit(url)
                host = actual.hostname or ""
                return (actual.scheme == "https" and (host == "facebook.com" or host.endswith(".facebook.com"))
                        and actual.path.rstrip("/") == expected.path.rstrip("/"))

            if not correct_group(cur_url):
                return False, [], "WRONG_GROUP"
            dom_cards: list[dict[str, Any]] = []
            eval_fn = getattr(page, "evaluate", None)
            expanded: set[str] = set()
            reading_failed = False

            def snapshot() -> list[str]:
                nonlocal reading_failed
                ids: list[str] = []
                if is_real_pw_page and callable(eval_fn):
                    try:
                        cards = eval_fn(_FB_GROUP_DOM_EXTRACT_JS)
                        for card in cards if isinstance(cards, list) else []:
                            if not isinstance(card, dict) or not (card.get("text") or card.get("permalink_href")):
                                continue
                            dom_cards.append(card)
                            pid = extract_post_from_dom_card(card).fb_post_id
                            if pid:
                                ids.append(pid)
                                age = compute_post_age_hours(card.get("data_utime") or card.get("created_timestamp"),
                                                             now_epoch=reference_time)
                                if reading and not (max_age and max_age > 0 and age is not None and age > max_age) and reading.allowed():
                                    reading.observe(page,pid,card)
                                if card.get("expanded"):
                                    expanded.add(pid)
                    except Exception:
                        reading_failed = True
                return ids

            if allowed and not allowed():
                return False, [], "READ_PAUSED"
            visible = snapshot()
            paced_scroll = bool(is_real_pw_page and settings.enable_human_browser_pacing)
            seeking = bool(resume_anchor and resume_anchor not in visible)
            depth = 0
            remaining = max(0, scroll_steps)
            while remaining > 0:
                if time.perf_counter() - t0 >= self.max_slice_seconds - (0.8 if seeking else 2.0):
                    break
                if allowed and not allowed():
                    return False, [], "READ_PAUSED"
                if seeking and depth >= min(resume_depth + 2, 12):
                    break
                if not seeking:
                    remaining -= 1
                depth += 1
                dy = random.randint(540, 880) if paced_scroll else 800
                dwell_ms = random.randint(850, 1650) if paced_scroll else 1000
                wheel_fn = getattr(getattr(page, "mouse", None), "wheel", None)
                if callable(wheel_fn):
                    wheel_fn(0, dy)
                else:
                    eval_fn = getattr(page, "evaluate", None)
                    if callable(eval_fn):
                        eval_fn(f"window.scrollBy(0, {dy})")
                _safe_wait_ms(page, 350 if seeking else dwell_ms)
                cur_url, body_txt = _read_url_and_text()
                if self.supervisor.inspect_url_or_dom_for_checkpoint(
                    session, account_id, cur_url, body_txt
                ):
                    return False, [], "HALTED_CHECKPOINT_DETECTED"
                if self.supervisor.inspect_dom_for_facebook_restriction(session, account_id, body_txt):
                    return False, [], "HALTED_FB_RESTRICTION_DETECTED"

                if allowed and not allowed():
                    return False, [], "READ_PAUSED"
                if not correct_group(cur_url):
                    return False, [], "WRONG_GROUP"
                visible = snapshot()
                if seeking and resume_anchor in visible:
                    seeking = False
            self.read_stats = {
                "depth": depth, "anchor": visible[-1] if visible else None,
                "expanded": len(expanded), "resumed": bool(resume_anchor and not seeking),
            }
            if is_real_pw_page and callable(eval_fn):
                try:
                    ssr_chunks = eval_fn(_FB_SSR_JSON_EXTRACT_JS)
                    if isinstance(ssr_chunks, list):
                        for chunk in ssr_chunks:
                            if isinstance(chunk, str) and chunk.strip():
                                captured_graphql.append(chunk)
                except Exception:
                    pass
            if not dom_cards and not is_real_pw_page:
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
                ok, posts, status = self.run_bounded_scan_slice(
                    session,
                    account_id=account_id,
                    current_url=cur_url,
                    page_text_snippet=body_txt,
                    graphql_Payloads=captured_graphql,
                    dom_cards=dom_cards,
                )
                if not ok:
                    return ok, posts, status
                if is_real_pw_page and not dom_cards and not posts and not reading_failed and not seeking:
                    return True, [], 'EMPTY'
                if reading_failed:
                    return False, [], "READ_ERROR"
                if status == "SLICE_TIME_BUDGET_REACHED":
                    return False, [], status
                if seeking:
                    status = "ANCHOR_MISSING"
                elif remaining or any(p.incomplete for p in posts):
                    status = "PARTIAL"
                self.read_stats["partial"] = sum(p.incomplete for p in posts)
                return True, [p for p in posts if not p.incomplete], status
            finally:
                self.max_slice_seconds = prev_budget
        finally:
            rem_fn = getattr(page, "remove_listener", None)
            if callable(rem_fn):
                try:
                    rem_fn("response", _on_response)
                except Exception:
                    pass

    def reconcile_group_publish_plans_from_feed(
        self,
        session: Session,
        *,
        group_id: str,
        extracted_posts: list[ExtractedGroupPost],
        feed_text: str = "",
    ) -> int:
        """
        Auto-reconcile Group `PublishPlan` rows in `SUBMITTED` or `PENDING_APPROVAL` against live
        Group feed posts so pre-approved or newly approved posts automatically transition to `APPROVED`
        and update on `/publish` in real-time without manual operator clicks.
        """
        open_plans = (
            session.query(PublishPlan)
            .filter(
                PublishPlan.target_type == "GROUP",
                PublishPlan.target_id == group_id,
                PublishPlan.status.in_(
                    [
                        PublishPlanStatus.SUBMITTED.value,
                        PublishPlanStatus.PENDING_APPROVAL.value,
                    ]
                ),
            )
            .all()
        )
        if not open_plans:
            return 0

        norm_posts: list[tuple[str, ExtractedGroupPost]] = [
            (_norm_ws(p.content_text), p)
            for p in extracted_posts
            if p.content_text and len(_norm_ws(p.content_text)) >= 10
        ]
        norm_feed_blob = _norm_ws(feed_text)
        updated_cnt = 0

        for pp in open_plans:
            lines = [ln.strip() for ln in (pp.rendered_text or "").splitlines() if ln.strip()]
            anchors = [_norm_ws(ln[:32]) for ln in lines[:4] if len(_norm_ws(ln[:32])) >= 8]
            if not anchors:
                continue

            matched_post: ExtractedGroupPost | None = None
            for p_norm, p_obj in norm_posts:
                hit_cnt = sum(1 for a in anchors if a in p_norm)
                if hit_cnt >= min(2, len(anchors)):
                    matched_post = p_obj
                    break

            feed_hit = matched_post is not None or (
                bool(norm_feed_blob)
                and sum(1 for a in anchors if a in norm_feed_blob) >= min(2, len(anchors))
            )
            if feed_hit:
                pp.status = PublishPlanStatus.APPROVED.value
                if matched_post is not None:
                    if matched_post.post_url:
                        pp.external_post_id = matched_post.post_url[:128]
                    elif matched_post.fb_post_id:
                        pp.external_post_id = matched_post.fb_post_id[:128]
                pp.updated_at = utcnow()
                updated_cnt += 1

        if updated_cnt > 0:
            session.commit()
        return updated_cnt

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
        allowed: Callable[[], bool] | None = None,
        resume_anchor: str | None = None,
        resume_depth: int = 0,
        now_epoch: float | None = None,
        max_post_age_hours: float | None = None,
    ) -> dict[str, Any]:
        """
        IMP-06/S3: Execute `scan_page_slice` on a Playwright page and pipe each extracted post
        into `FacebookGroupPipeline.process_scanned_post` using its observed `created_timestamp`
        (computing actual `post_age_hours` or `None` when timestamp is unknown — never defaulting to `0.2`).
        """
        reading = Reading(session, group_id, allowed or (lambda: True),
                          time.monotonic() + self.max_slice_seconds)
        ok, extracted_posts, slice_status = self.scan_page_slice(
            session,
            reading=reading,
            max_age=max_post_age_hours,
            reference_time=now_epoch,
            account_id=account_id,
            page=page,
            target_url=target_url,
            scroll_steps=scroll_steps, allowed=allowed,
            resume_anchor=resume_anchor, resume_depth=resume_depth,
        )
        if not ok:
            return {
                "ok": False,
                "slice_status": slice_status,
                "discovered_posts": [],
                "created_task_ids": [],
            }

        if allowed and not allowed():
            return {"ok": False, "slice_status": "READ_PAUSED"}
        notes = reading.resolve(extracted_posts)
        if allowed and not allowed():
            return {"ok": False, "slice_status": "READ_PAUSED"}
        self.read_stats.update(
            photos=sum(n["total"] for n in notes.values()),
            understood=sum(n["understood"] for n in notes.values()),
            comments=sum(len(n["comments"]) for n in notes.values()),
            review=sum(bool(n["review"]) for n in notes.values()),
        )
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
            settings.ai_provider_mode in ("direct_9router", "cloud_ai")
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
                evidence = notes.get(p.fb_post_id, {})
                summary = prompt(p.content_text, evidence)
                if p.content_text.strip() and summary.strip() and not evidence.get("closed"):
                    batch_payload.append({"id": p.fb_post_id, "text": summary})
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
            if allowed and not allowed():
                return {"ok": False, "slice_status": "READ_PAUSED"}
            is_already_seen = bool(post.fb_post_id and post.fb_post_id in existing_ids)
            if is_already_seen:
                already_seen_count += 1
            else:
                new_posts_count += 1
            observed_age = compute_post_age_hours(post.created_timestamp, now_epoch=now_epoch)
            extra_kw: dict[str, Any] = {}
            if post.fb_post_id and post.fb_post_id in notes:
                extra_kw["hunt_note"] = notes[post.fb_post_id]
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

        feed_text_live = ""
        feed_el_scan = _query_first_selector(page, ["div[role='feed']"])
        if feed_el_scan is not None and callable(getattr(feed_el_scan, "inner_text", None)):
            try:
                feed_text_live = str(feed_el_scan.inner_text() or "")
            except Exception:
                feed_text_live = ""
        reconciled_plans = self.reconcile_group_publish_plans_from_feed(
            session,
            group_id=group_id,
            extracted_posts=extracted_posts,
            feed_text=feed_text_live,
        )

        return {
            "ok": True,
            "slice_status": slice_status,
            **self.read_stats,
            "read_count": len(extracted_posts),
            "discovered_posts": discovered,
            "created_task_ids": task_ids,
            "new_posts_count": new_posts_count,
            "already_seen_count": already_seen_count,
            "reconciled_publish_plans": reconciled_plans,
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
        is_real_pw_page = callable(getattr(getattr(page, "mouse", None), "wheel", None))
        if post_url and (not fb_post_id or fb_post_id not in cur_url):
            _safe_page_goto(page, post_url)
            _safe_wait_ms(page, 1800 if is_real_pw_page else 1200)
            if is_real_pw_page:
                wfs_fn = getattr(page, "wait_for_selector", None)
                if callable(wfs_fn):
                    try:
                        wfs_fn(
                            "div[role='textbox'][contenteditable='true'], div[role='button'][aria-label*='bình luận' i], div[role='button'][aria-label*='comment' i]",
                            timeout=5000,
                        )
                    except Exception:
                        pass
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

        if self.supervisor.inspect_dom_for_facebook_restriction(
            session, task.account_id, body_txt
        ):
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="HALTED_FB_RESTRICTION_BEFORE_COMMENT_SUBMIT",
            )
            return False, "HALTED_FB_RESTRICTION_BEFORE_COMMENT_SUBMIT"

        lower_body_pre = body_txt.lower()
        if any(m in lower_body_pre for m in _POST_COMMENTS_DISABLED_MARKERS):
            if task.discovered_post_id:
                dp_closed = session.get(DiscoveredPost, task.discovered_post_id)
                if dp_closed is not None:
                    dp_closed.status = DiscoveredPostStatus.SKIPPED.value
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="POST_COMMENTS_CLOSED_OR_UNAVAILABLE",
            )
            return False, "POST_COMMENTS_CLOSED_OR_UNAVAILABLE"

        # Diversify identical consecutive comment text on real browser sessions to avoid duplicate-hash spam flags
        if is_real_pw_page and comment_text:
            comment_text = _diversify_comment_if_recent_duplicate(
                session,
                account_id=task.account_id,
                comment_text=comment_text,
            )

        comment_sel = SELECTOR_REGISTRY_V1["facebook_group"]["comment_box"]
        comment_box_selectors = [
            "div[role='textbox'][aria-label*='Viết bình luận' i]",
            "div[role='textbox'][aria-label*='bình luận' i]",
            "div[role='textbox'][aria-label*='Write a comment' i]",
            "div[role='textbox'][aria-label*='Write an answer' i]",
            "div[role='textbox'][aria-label*='comment' i]",
            "form div[role='textbox'][contenteditable='true']",
            comment_sel,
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
                    "span:has-text('Comment')",
                ],
            )
            if expand_btn is not None:
                try:
                    click_fn = getattr(expand_btn, "click", None)
                    if callable(click_fn):
                        click_fn()
                        _safe_wait_ms(page, 1200)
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

        image_path_raw = str(payload.get("image_path") or "").strip()
        try:
            if is_real_pw_page:
                if settings.enable_human_browser_pacing:
                    # Brief human reading pause before engaging composer
                    _safe_wait_ms(page, random.randint(450, 950))
                typed_ok = _human_paced_lexical_type(page, box, comment_text)
                if not typed_ok:
                    fill_fn = getattr(box, "fill", None)
                    if callable(fill_fn):
                        fill_fn(comment_text)

                # Best-effort Spec-Card PNG attachment if present on disk and composer exposes image input
                if image_path_raw:
                    img_fp = Path(image_path_raw)
                    if img_fp.is_file() and img_fp.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                        file_inp = _query_first_selector(
                            page,
                            [
                                "form input[type='file'][accept*='image']",
                                "input[type='file'][accept*='image']",
                            ],
                        )
                        set_files_fn = getattr(file_inp, "set_input_files", None) if file_inp is not None else None
                        if callable(set_files_fn):
                            try:
                                set_files_fn(str(img_fp.resolve()))
                                _safe_wait_ms(page, 1200)
                            except Exception:
                                pass

                kb = getattr(page, "keyboard", None)
                submit_selectors = [
                    "#focused-state-composer-submit div[role='button']:not([aria-disabled='true'])",
                    "div[role='button'][aria-label='Bình luận']:not([aria-disabled='true'])",
                    "div[role='button'][aria-label='Gửi']:not([aria-disabled='true'])",
                    "div[role='button'][aria-label='Comment']:not([aria-disabled='true'])",
                    "div[role='button'][aria-label='Send']:not([aria-disabled='true'])",
                ]
                submit_btn = _query_first_selector(page, submit_selectors)
                if submit_btn is not None and callable(getattr(submit_btn, "click", None)):
                    submit_btn.click()
                elif kb is not None and callable(getattr(kb, "press", None)):
                    kb.press("Enter")
                else:
                    press_fn = getattr(box, "press", None)
                    if callable(press_fn):
                        press_fn("Enter")

                # If composer still holds the full draft after 800ms, press Enter once more
                _safe_wait_ms(page, 800)
                try:
                    still_txt = str(getattr(box, "inner_text", lambda: "")() or "").strip()
                except Exception:
                    still_txt = ""
                if still_txt and len(still_txt) >= min(20, len(comment_text)) and kb is not None and callable(getattr(kb, "press", None)):
                    kb.press("Enter")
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

        # Verify DOM confirmation after submission (poll up to 6s on real Playwright pages)
        verify_fn = getattr(page, "verify_comment_present", None)
        non_empty_lines = [ln.strip() for ln in comment_text.splitlines() if ln.strip()]
        raw_anchors = [ln[:24] for ln in non_empty_lines[:3] if len(ln) >= 6]
        norm_anchors = [_norm_ws(a) for a in raw_anchors if len(_norm_ws(a)) >= 6]
        dom_confirmed = False
        if callable(verify_fn):
            dom_confirmed = bool(verify_fn(comment_text))
        else:
            poll_rounds = 12 if is_real_pw_page else 1
            for _ in range(poll_rounds):
                if is_real_pw_page:
                    _safe_wait_ms(page, 500)
                after_body = str(body_fn("body") or "") if callable(body_fn) else ""
                if self.supervisor.inspect_dom_for_facebook_restriction(
                    session, task.account_id, after_body
                ):
                    break
                if comment_text and comment_text in after_body:
                    dom_confirmed = True
                    break
                if is_real_pw_page:
                    try:
                        box_txt = str(getattr(box, "inner_text", lambda: "")() or "").strip()
                    except Exception:
                        box_txt = ""
                    box_cleared = (not box_txt) or len(box_txt) < 8
                    norm_body = _norm_ws(after_body)
                    if box_cleared and norm_anchors and any(a in norm_body for a in norm_anchors):
                        dom_confirmed = True
                        break
                    if box_cleared and any(m in norm_body for m in _PENDING_APPROVAL_MARKERS):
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
        3. Open Group post composer modal, type validated listing text (Lexical-safe on real Chrome),
           and submit:
           - Missing selector before submit -> `FAILED`.
           - Exception during/after submit or missing DOM confirmation -> `UNCERTAIN`.
           - Confirmed in DOM -> `SUCCEEDED` (+ updates linked `PublishPlan.status = SUBMITTED` or `PENDING_APPROVAL`).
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

        is_real_pw_page = callable(getattr(getattr(page, "mouse", None), "wheel", None))
        cur_url = str(getattr(page, "url", "") or "")
        if group_url and group_url.rstrip("/") not in cur_url.rstrip("/"):
            _safe_page_goto(page, group_url)
            _safe_wait_ms(page, 2000 if is_real_pw_page else 1200)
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

        if self.supervisor.inspect_dom_for_facebook_restriction(
            session, task.account_id, body_txt
        ):
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="HALTED_FB_RESTRICTION_BEFORE_GROUP_POST",
            )
            return False, "HALTED_FB_RESTRICTION_BEFORE_GROUP_POST"

        qs_fn = getattr(page, "query_selector", None)
        trigger_sel = SELECTOR_REGISTRY_V1["facebook_group"]["composer_trigger"]
        trigger_selectors = [
            trigger_sel,
            "div[role='button']:has-text('Bạn viết gì đi')",
            "div[role='button']:has-text('Bạn đang nghĩ gì')",
            "div[role='button']:has-text('Tạo bài viết')",
            "div[role='button']:has-text('Bắt đầu thảo luận')",
            "div[role='button']:has-text('Write something')",
            "div[role='button']:has-text('Create a public post')",
            "div[role='button']:has-text('Start a discussion')",
            "span:has-text('Bạn viết gì đi')",
            "span:has-text('Write something')",
        ]
        trigger_btn = _query_first_selector(page, trigger_selectors)
        if trigger_btn is None and is_real_pw_page:
            _safe_wait_ms(page, 1800)
            trigger_btn = _query_first_selector(page, trigger_selectors)
        if trigger_btn is not None:
            try:
                scroll_fn = getattr(trigger_btn, "scroll_into_view_if_needed", None)
                if callable(scroll_fn):
                    scroll_fn()
            except Exception:
                pass
            click_fn = getattr(trigger_btn, "click", None)
            if callable(click_fn):
                click_fn()
                if is_real_pw_page:
                    wfs_fn = getattr(page, "wait_for_selector", None)
                    if callable(wfs_fn):
                        try:
                            wfs_fn(
                                "div[role='dialog'] div[role='textbox'][contenteditable='true']",
                                timeout=6000,
                            )
                        except Exception:
                            pass
                    _safe_wait_ms(page, 700)

        box_sel = SELECTOR_REGISTRY_V1["facebook_group"]["comment_box"]
        dialog_box_selectors = [
            "div[role='dialog'] div[role='textbox'][contenteditable='true']",
            "div[role='dialog'] div[contenteditable='true'][role='textbox']",
        ]
        box = _query_first_selector(
            page,
            dialog_box_selectors if is_real_pw_page else [*dialog_box_selectors, box_sel],
        )
        if box is None and is_real_pw_page:
            _safe_wait_ms(page, 1000)
            box = _query_first_selector(page, dialog_box_selectors)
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
            if is_real_pw_page:
                typed_ok = _human_paced_lexical_type(page, box, post_text)
                if not typed_ok:
                    fill_fn = getattr(box, "fill", None)
                    if callable(fill_fn):
                        fill_fn(post_text)
                # Attach local Spec-Card / Media Library images to Facebook Group composer if present
                raw_imgs = payload.get("image_urls")
                if isinstance(raw_imgs, list) and raw_imgs:
                    from pathlib import Path

                    local_files = [
                        str(Path(str(p)))
                        for p in raw_imgs[:4]
                        if isinstance(p, str) and not p.startswith(("http://", "https://")) and Path(p).is_file()
                    ]
                    if local_files:
                        file_inp = _query_first_selector(
                            page,
                            [
                                "div[role='dialog'] input[type='file'][accept*='image']",
                                "div[role='dialog'] input[type='file']",
                            ],
                        )
                        if file_inp is not None and callable(getattr(file_inp, "set_input_files", None)):
                            try:
                                file_inp.set_input_files(local_files)
                                _safe_wait_ms(page, 1800)
                            except Exception:
                                pass
                _safe_wait_ms(page, 600)
                submit_btn = _query_first_selector(
                    page,
                    [
                        "div[role='dialog'] div[role='button'][aria-label='Đăng']:not([aria-disabled='true'])",
                        "div[role='dialog'] div[role='button'][aria-label='Post']:not([aria-disabled='true'])",
                        "div[role='dialog'] div[role='button']:has-text('Đăng'):not([aria-disabled='true'])",
                        "div[role='dialog'] div[role='button']:has-text('Post'):not([aria-disabled='true'])",
                        "div[aria-label='Đăng']:not([aria-disabled='true'])",
                        "div[aria-label='Post']:not([aria-disabled='true'])",
                        "button[type='submit']",
                    ],
                )
                if submit_btn is not None and callable(getattr(submit_btn, "click", None)):
                    submit_btn.click()
                else:
                    complete_task_dispatch(
                        session,
                        task_id=task_id,
                        outcome=TaskStatus.FAILED,
                        worker_id=worker_id,
                        task_lease_generation=task_lease_generation,
                        account_lock_generation=account_lock_generation,
                        error_message="MISSING_GROUP_POST_SUBMIT_BUTTON",
                    )
                    return False, "MISSING_GROUP_POST_SUBMIT_BUTTON"
            else:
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

        verify_fn = getattr(page, "verify_post_present", None)
        non_empty_lines = [ln.strip() for ln in post_text.splitlines() if ln.strip()]
        norm_anchors = [
            _norm_ws(ln[:28])
            for ln in non_empty_lines[:3]
            if len(_norm_ws(ln[:28])) >= 6
        ]
        dom_confirmed = False
        detected_pending_approval = False
        detected_live_in_feed = False
        live_permalink: str | None = None
        if callable(verify_fn):
            dom_confirmed = bool(verify_fn(post_text))
        elif not is_real_pw_page:
            after_body = str(body_fn("body") or "") if callable(body_fn) else ""
            dom_confirmed = post_text[:40] in after_body
        else:
            # On real Playwright pages, NEVER confirm while the modal composer still holds our draft!
            for round_idx in range(16):
                _safe_wait_ms(page, 500)
                dialog_still_open = _query_first_selector(page, dialog_box_selectors) is not None
                if dialog_still_open:
                    continue
                after_body = str(body_fn("body") or "") if callable(body_fn) else ""
                norm_body = _norm_ws(after_body)
                feed_el = _query_first_selector(page, ["div[role='feed']"])
                feed_txt = ""
                if feed_el is not None and callable(getattr(feed_el, "inner_text", None)):
                    try:
                        feed_txt = str(feed_el.inner_text() or "")
                    except Exception:
                        feed_txt = ""
                norm_feed = _norm_ws(feed_txt)
                # 1. Check if post text is ALREADY rendered live inside the Group feed (pre-approved / instant publish)
                if norm_anchors and norm_feed and any(a in norm_feed for a in norm_anchors):
                    if not any(m in norm_feed for m in _POST_PENDING_TOAST_MARKERS):
                        detected_live_in_feed = True
                        dom_confirmed = True
                        link_el = _query_first_selector(
                            feed_el,
                            ["a[href*='/posts/']", "a[href*='/permalink/']", "a[href*='multi_permalinks=']"],
                        )
                        if link_el is not None and callable(getattr(link_el, "get_attribute", None)):
                            try:
                                raw_href = link_el.get_attribute("href")
                                live_permalink = clean_facebook_url(raw_href)
                            except Exception:
                                live_permalink = None
                        break
                # 2. Check explicit submission pending-approval toast/banner
                if any(m in norm_body for m in _POST_PENDING_TOAST_MARKERS):
                    detected_pending_approval = True
                    dom_confirmed = True
                    break
                if norm_anchors and any(a in norm_body for a in norm_anchors):
                    detected_live_in_feed = True
                    dom_confirmed = True
                    break
                # Dialog closed cleanly after submit and >= 2.5s elapsed (e.g. moderated group toast already faded)
                if round_idx >= 5:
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
                error_message="DOM_GROUP_POST_VERIFICATION_FAILED",
            )
            return False, "UNCERTAIN"

        ext_id = (live_permalink[:128] if live_permalink else None) or f"fb_grp_post_{task.publish_plan_id or task.id}"
        if task.publish_plan_id:
            pp = session.get(PublishPlan, task.publish_plan_id)
            if pp is not None:
                if detected_live_in_feed and not detected_pending_approval:
                    pp.status = PublishPlanStatus.APPROVED.value
                elif detected_pending_approval:
                    pp.status = PublishPlanStatus.PENDING_APPROVAL.value
                else:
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
                            "parent": str(item.get("parent") or item.get("parent_id") or ""),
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
        - Synthesizes & guardrail-validates deferred AI replies (`customer_text`-only tasks from webhooks/Smart Delay).
        - Enforces Meta's 24-hour customer engagement window for AI sends (prevents unsolicited cold-DM restrictions).
        - Navigates to the target thread on real Chrome, verifies recipient URL/title, checks E2EE PIN / Checkpoint /
          Facebook Action-Block, types via Lexical-safe human pacing, and polls DOM echo confirmation.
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

        try:
            payload = json.loads(task.payload_json or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except Exception:
            payload = {}

        conv = session.get(Conversation, task.conversation_id) if task.conversation_id else None
        msg_text = str(payload.get("text") or "").strip()
        thread_id = str(payload.get("external_thread_id") or (conv.external_thread_id if conv else "") or "").strip()

        # 1. Enforce 24h customer engagement window for autonomous AI sends (Meta anti-spam policy)
        if task.origin == TaskOrigin.AI.value and conv is not None:
            last_cust_msg = (
                session.query(Message)
                .filter(
                    Message.conversation_id == conv.id,
                    Message.sender_origin == SenderOrigin.CUSTOMER.value,
                )
                .order_by(Message.created_at.desc())
                .first()
            )
            if last_cust_msg is not None and last_cust_msg.created_at is not None:
                msg_ts = last_cust_msg.created_at
                if msg_ts.tzinfo is None:
                    msg_ts = msg_ts.replace(tzinfo=UTC)
                window_hrs = max(1, int(settings.messenger_ai_window_hours or 24))
                if (utcnow() - msg_ts) > timedelta(hours=window_hrs):
                    conv.handoff_state = HandoffState.WAITING_HUMAN.value
                    conv.handoff_version = (conv.handoff_version or 0) + 1
                    task.status = TaskStatus.CANCELLED_STALE.value
                    task.error_message = f"OUTSIDE_{window_hrs}H_MESSENGER_WINDOW"
                    session.commit()
                    return False, f"OUTSIDE_{window_hrs}H_MESSENGER_WINDOW"

        # 2. Synthesize & Truth-Guardrail validate deferred AI tasks (created by sync.py / smart_delay.py)
        if not msg_text and task.origin == TaskOrigin.AI.value and str(payload.get("customer_text") or "").strip():
            from app.ai.client import StatelessAIOrchestrator
            from app.catalog.adapter import CatalogAdapter
            from app.content.guardrail import get_allowed_template_ids, render_and_validate_ai_output

            eff_adapter = catalog_adapter or CatalogAdapter()
            acc_row = session.get(Account, task.account_id)
            persona_id = (acc_row.persona_id if acc_row else None) or "sale_1"
            src_customer_text = str(payload.get("customer_text") or "").strip()

            chat_tpls = get_allowed_template_ids(session, persona_id=persona_id, task_type="chat")
            eff_task_type = "chat" if chat_tpls else "comment"
            allowed_tpls = (
                chat_tpls
                if eff_task_type == "chat"
                else get_allowed_template_ids(session, persona_id=persona_id, task_type="comment")
            )
            cust_mem: dict[str, Any] = {}
            history_turns: list[str] = []
            if conv is not None:
                from app.autosale.inbox_pro import (
                    build_conversation_history_with_profile,
                    build_living_customer_memory,
                )
                from app.brain.customer_profiles import record_ai_consultation_thought

                cust_mem = build_living_customer_memory(session, conv)
                if cust_mem.get("living_conversation_context"):
                    cust_mem["distilled_profile"] = str(cust_mem["living_conversation_context"])[:3600]
                recent = (
                    session.query(Message)
                    .filter(Message.conversation_id == conv.id)
                    .order_by(Message.created_at.desc())
                    .limit(24)
                    .all()
                )
                history_turns = build_conversation_history_with_profile(session, conv.id, recent)

            ai_orch = StatelessAIOrchestrator()
            if ai_orch.mode in ("direct_9router", "cloud_ai"):
                ok_auto, auto_out, auto_info = ai_orch.execute_autonomous_chat_reply(
                    session,
                    account_id=task.account_id,
                    entity_id=conv.id if conv else task.id,
                    persona_id=persona_id,
                    customer_text=src_customer_text,
                    catalog_adapter=eff_adapter,
                    conversation_history=history_turns or None,
                    customer_memory=cust_mem or None,
                )
                if conv is not None:
                    session.refresh(conv, with_for_update=True)
                    if (conv.handoff_state != HandoffState.AI_AUTO.value
                            or (task.expected_context_v is not None and conv.context_version != task.expected_context_v)
                            or (task.expected_handoff_v is not None and conv.handoff_version != task.expected_handoff_v)):
                        task.status = TaskStatus.CANCELLED_STALE.value
                        task.error_message = "STALE_CONTEXT_AFTER_AI"
                        session.commit()
                        return False, "STALE_CONTEXT_AFTER_AI"
                if ok_auto and auto_out and auto_out.get("draft_only"):
                    from app.autosale.inbox_pro import hold_brain_draft

                    held = conv is not None and hold_brain_draft(
                        session, conv, auto_out, task.expected_context_v, task.expected_handoff_v
                    )
                    task.status = TaskStatus.CANCELLED_STALE.value
                    task.error_message = "BRAIN_DRAFT_REVIEW" if held else "HANDOFF_NO_LONGER_AI_AUTO"
                    session.commit()
                    return False, task.error_message
                if not ok_auto or not auto_out or auto_out.get("need_handoff") is True:
                    reason_tag = (
                        f"HANDOFF:{auto_out.get('handoff_reason')}"
                        if (auto_out and auto_out.get("need_handoff") is True)
                        else f"AI_SYNTHESIS_FAILED:{auto_info}"
                    )
                    if conv is not None:
                        try:
                            record_ai_consultation_thought(
                                session,
                                conversation_id=conv.id,
                                thought_summary=str(auto_out.get("deep_thinking") or auto_out.get("ai_thought_summary") or "").strip()
                                if isinstance(auto_out, dict)
                                else "",
                                updated_context=str(auto_out.get("updated_customer_context") or "").strip()
                                if isinstance(auto_out, dict)
                                else "",
                                paused_reason=str(auto_out.get("handoff_reason") or reason_tag).strip()
                                if isinstance(auto_out, dict)
                                else reason_tag,
                                commit=False,
                            )
                        except Exception:
                            pass
                        conv.handoff_state = HandoffState.WAITING_HUMAN.value
                        conv.handoff_version = (conv.handoff_version or 0) + 1
                    task.status = TaskStatus.CANCELLED_STALE.value
                    task.error_message = reason_tag[:240]
                    session.commit()
                    return False, reason_tag

                msg_text = str(auto_out["reply_text"])
                skus_auto = list(auto_out.get("referenced_skus") or [])
                skus_sap_ve = list(auto_out.get("sap_ve_skus") or [])
                snap_auto = dict(auto_out.get("catalog_snapshot_map") or {})
                payload["text"] = msg_text
                if thread_id:
                    payload["external_thread_id"] = thread_id
                task.payload_json = json.dumps(payload, ensure_ascii=False)
                task.referenced_skus_json = json.dumps(skus_auto)
                task.catalog_snapshot_json = json.dumps(snap_auto) if skus_auto else None
                if conv is not None:
                    try:
                        record_ai_consultation_thought(
                            session,
                            conversation_id=conv.id,
                            thought_summary=str(auto_out.get("deep_thinking") or auto_out.get("ai_thought_summary") or "").strip(),
                            updated_context=str(auto_out.get("updated_customer_context") or "").strip(),
                            referenced_skus=list(dict.fromkeys([*skus_auto, *skus_sap_ve])),
                            reply_preview=msg_text[:160],
                            commit=False,
                        )
                    except Exception:
                        pass
                session.flush()
            else:
                ok_ai, ai_out, ai_info = ai_orch.execute_stateless_workflow(
                    session,
                    account_id=task.account_id,
                    entity_id=conv.id if conv else task.id,
                    task_type=eff_task_type,
                    persona_id=persona_id,
                    customer_text=src_customer_text,
                    catalog_adapter=eff_adapter,
                    customer_memory=cust_mem or None,
                    conversation_history=history_turns or None,
                )
                if not ok_ai or not ai_out or ai_out.get("need_handoff") is True:
                    reason_tag = (
                        f"HANDOFF:{ai_out.get('handoff_reason')}"
                        if (ai_out and ai_out.get("need_handoff") is True)
                        else f"AI_SYNTHESIS_FAILED:{ai_info}"
                    )
                    if conv is not None:
                        conv.handoff_state = HandoffState.WAITING_HUMAN.value
                        conv.handoff_version = (conv.handoff_version or 0) + 1
                    task.status = TaskStatus.CANCELLED_STALE.value
                    task.error_message = reason_tag[:240]
                    session.commit()
                    return False, reason_tag

                render_res = render_and_validate_ai_output(
                    ai_output=ai_out,
                    allowed_templates=allowed_tpls,
                    catalog_adapter=eff_adapter,
                    customer_source_text=src_customer_text,
                    max_length=1200,
                )
                if not render_res.passed or not render_res.rendered_text:
                    if conv is not None:
                        conv.handoff_state = HandoffState.WAITING_HUMAN.value
                        conv.handoff_version = (conv.handoff_version or 0) + 1
                    task.status = TaskStatus.CANCELLED_STALE.value
                    task.error_message = f"GUARDRAIL_BLOCKED:{render_res.failure_reason}"[:240]
                    session.commit()
                    return False, f"GUARDRAIL_BLOCKED:{render_res.failure_reason}"

                msg_text = render_res.rendered_text
                payload["text"] = msg_text
                if thread_id:
                    payload["external_thread_id"] = thread_id
                task.payload_json = json.dumps(payload, ensure_ascii=False)
                task.referenced_skus_json = json.dumps(render_res.referenced_skus)
                task.catalog_snapshot_json = json.dumps(render_res.catalog_snapshot_map)
                session.flush()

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

        if not msg_text:
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="EMPTY_MESSENGER_TEXT",
            )
            return False, "EMPTY_MESSENGER_TEXT"

        is_real_pw_page = callable(getattr(getattr(page, "mouse", None), "wheel", None))
        cur_url = str(getattr(page, "url", "") or f"https://www.messenger.com/t/{thread_id}")
        if is_real_pw_page and thread_id and thread_id.lower() not in unquote(cur_url).lower():
            target_thread_url = f"https://www.messenger.com/t/{thread_id}/"
            _safe_page_goto(page, target_thread_url)
            _safe_wait_ms(page, 1800)
            wfs_fn = getattr(page, "wait_for_selector", None)
            if callable(wfs_fn):
                try:
                    wfs_fn("div[role='textbox'][contenteditable='true']", timeout=6000)
                except Exception:
                    pass
            cur_url = str(getattr(page, "url", "") or target_thread_url)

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

        if self.supervisor.inspect_dom_for_facebook_restriction(
            session, task.account_id, body_txt
        ):
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="HALTED_FB_RESTRICTION_BEFORE_MESSENGER_SEND",
            )
            return False, "HALTED_FB_RESTRICTION_BEFORE_MESSENGER_SEND"

        lower_body_pre = body_txt.lower()
        if any(m in lower_body_pre for m in _MESSENGER_THREAD_UNAVAILABLE_MARKERS):
            if conv is not None:
                conv.handoff_state = HandoffState.WAITING_HUMAN.value
                conv.handoff_version = (conv.handoff_version or 0) + 1
            complete_task_dispatch(
                session,
                task_id=task_id,
                outcome=TaskStatus.FAILED,
                worker_id=worker_id,
                task_lease_generation=task_lease_generation,
                account_lock_generation=account_lock_generation,
                error_message="MESSENGER_THREAD_UNAVAILABLE",
            )
            return False, "MESSENGER_THREAD_UNAVAILABLE"

        # Verify the active Messenger URL & optional title match the target thread/customer before typing.
        expected_name = str(payload.get("customer_name") or "").strip() or None
        observed_title_attr = getattr(page, "conversation_title", None)
        observed_title = (
            str(observed_title_attr() if callable(observed_title_attr) else observed_title_attr).strip()
            if observed_title_attr is not None
            else None
        )
        if observed_title is None and is_real_pw_page and expected_name:
            hdr_el = _query_first_selector(page, ["div[role='main'] h1", "div[role='main'] h2 span"])
            if hdr_el is not None and callable(getattr(hdr_el, "inner_text", None)):
                try:
                    observed_title = str(hdr_el.inner_text() or "").strip() or None
                except Exception:
                    observed_title = None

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
        msg_box = _query_first_selector(
            page,
            [
                "div[role='main'] div[role='textbox'][contenteditable='true']",
                "div[aria-label*='Tin nhắn' i][role='textbox']",
                "div[aria-label*='Message' i][role='textbox']",
                input_sel,
            ],
        )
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
            if is_real_pw_page:
                if settings.enable_human_browser_pacing:
                    _safe_wait_ms(page, random.randint(350, 750))
                typed_ok = _human_paced_lexical_type(page, msg_box, msg_text)
                if not typed_ok:
                    fill_fn = getattr(msg_box, "fill", None)
                    if callable(fill_fn):
                        fill_fn(msg_text)
                send_btn = _query_first_selector(
                    page,
                    [
                        "div[role='button'][aria-label*='Nhấn Enter để gửi' i]",
                        "div[role='button'][aria-label*='Press enter to send' i]",
                        "div[role='button'][aria-label='Gửi']:not([aria-disabled='true'])",
                        "div[role='button'][aria-label='Send']:not([aria-disabled='true'])",
                    ],
                )
                kb = getattr(page, "keyboard", None)
                if send_btn is not None and callable(getattr(send_btn, "click", None)):
                    send_btn.click()
                elif kb is not None and callable(getattr(kb, "press", None)):
                    kb.press("Enter")
                else:
                    press_fn = getattr(msg_box, "press", None)
                    if callable(press_fn):
                        press_fn("Enter")
            else:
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

        non_empty_lines = [ln.strip() for ln in msg_text.splitlines() if ln.strip()]
        norm_anchors = [_norm_ws(ln[:26]) for ln in non_empty_lines[:3] if len(_norm_ws(ln[:26])) >= 5]
        echo_confirmed = False
        poll_rounds = 10 if is_real_pw_page else 1
        for _ in range(poll_rounds):
            if is_real_pw_page:
                _safe_wait_ms(page, 500)
            after_body = str(body_fn("body") or "") if callable(body_fn) else ""
            if self.supervisor.inspect_dom_for_facebook_restriction(session, task.account_id, after_body):
                break
            if msg_text in after_body:
                echo_confirmed = True
                break
            if is_real_pw_page:
                try:
                    rem_txt = str(getattr(msg_box, "inner_text", lambda: "")() or "").strip()
                except Exception:
                    rem_txt = ""
                box_cleared = (not rem_txt) or len(rem_txt) < 6
                norm_body = _norm_ws(after_body)
                if box_cleared and norm_anchors and any(a in norm_body for a in norm_anchors):
                    echo_confirmed = True
                    break

        if not echo_confirmed:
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
        is_real_pw_page = callable(getattr(getattr(page, "mouse", None), "wheel", None))
        extract_fn = getattr(page, "extract_unread_threads", None)
        eval_fn = getattr(page, "evaluate", None)
        if callable(extract_fn):
            extracted = extract_fn(max_threads, max_messages) or []
            for item in extracted:
                if isinstance(item, dict):
                    raw_items.append(item)
        elif is_real_pw_page and callable(eval_fn):
            try:
                js_rows = eval_fn(_MESSENGER_UNREAD_THREADS_JS, {"maxThreads": max_threads}) or []
                for item in js_rows:
                    if isinstance(item, dict):
                        raw_items.append(item)
            except Exception:
                pass
        if not raw_items and not callable(extract_fn):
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

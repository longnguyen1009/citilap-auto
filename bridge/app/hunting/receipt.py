"""Proof of a newly published top-level comment, scoped to post, sale and full text."""

from typing import Any

READ = r"""([pid, uid, text, group]) => {
 const fb = url => url.protocol==='https:' && /(^|\.)facebook\.com$/.test(url.hostname);
 const matches = url => fb(url) && (url.pathname.match(/\/(?:posts|permalink)\/(\d+)\/?$/)?.[1]
     || url.searchParams.get("story_fbid") || url.searchParams.get("multi_permalinks"))===pid;
 if (!/^\d+$/.test(uid) || !/^\d+$/.test(pid) || !matches(new URL(location.href))) return null;
 const sameGroup = u => !group || u.pathname.split('/')[2]===group && u.pathname.startsWith('/groups/');
 if (!sameGroup(new URL(location.href))) return null;
 const norm = s => (s||"").normalize().replace(/\s+/g," ").trim();
 const ids = [];
 let pending = false;
 for (const article of document.querySelectorAll('[role="article"]')) {
   const owned = selector => Array.from(article.querySelectorAll(selector)).filter(n =>
      n.closest('[role="article"]')===article && !n.closest('[contenteditable=true]') && n.getClientRects().length);
   const body=owned('div[dir=auto],span[dir=auto],[data-ad-preview=message]').find(n=>norm(n.innerText)===norm(text));
   if (!body) continue;
   const anchors=owned("a[href]").filter(a=>!body.contains(a));
   const urls=anchors.map(a=>new URL(a.href));
   if (group && urls.some(u=>u.searchParams.has('reply_comment_id'))) continue;
   const profiles=group ? anchors.filter(a=>a.compareDocumentPosition(body)&Node.DOCUMENT_POSITION_FOLLOWING)
     .slice(0,1).map(a=>new URL(a.href)) : urls;
   const author=article.dataset.authorId || profiles.filter(fb).map(u=>
     u.pathname==='/profile.php' ? u.searchParams.get('id') :
     u.pathname.match(/(?:\/user|^)\/(\d+)\/?$/)?.[1]).find(Boolean);
   if (author!==uid) continue;
   if (/pending (?:admin |moderator )?approval|awaiting approval|pending review|chờ (?:được |quản trị viên )?(?:phê |xét )?duyệt/i.test(article.innerText)) {
      pending=true; continue;
   }
   const before=ids.length;
   for (const u of urls) {
     const id=u.searchParams.get('comment_id');
     if (matches(u) && sameGroup(u) && !u.searchParams.has('reply_comment_id') && id && /^\d+$/.test(id)) ids.push(id);
   }
   if (group && before===ids.length) return null;
 }
 return {ids,pending};
}"""


def snapshot(page: Any, pid: str, uid: str, text: str, group: str = "") -> tuple[set[str], bool] | None:
    try:
        result = (
            page.evaluate(READ, [pid, uid, text, group])
            if not hasattr(page, "comment_receipts")
            else page.comment_receipts(pid, text)
        )
        if result is not None:
            return {
                v for v in result["ids"] if isinstance(v, str) and v.isascii() and v.isdecimal() and v != pid
            }, bool(result["pending"])
    except Exception:
        pass
    return None


# Reject ambiguous composers, including an open reply box or a second post in the feed.
COMPOSER = r"""(box, pid) => {
 const root = box.closest('[role=dialog]') || document;
 const candidates = [...root.querySelectorAll('[role=textbox][contenteditable=true]')].filter(n=>
    n.getClientRects().length && /bình luận|comment/i.test(n.getAttribute('aria-label')||''));
 if (candidates.length!==1 || candidates[0]!==box || /reply|trả lời/i.test(box.getAttribute('aria-label'))) return false;
 const article=box.closest('[role=article]');
 if (!article) return true;
 const links=[...article.querySelectorAll('a[href]')].filter(a=>a.closest('[role=article]')===article);
 if (links.some(a=>new URL(a.href).searchParams.has('comment_id'))) return false;
 const ids=links.map(a=>a.pathname.match(/\/(?:posts|permalink)\/(\d+)/)?.[1]).filter(Boolean);
 return ids.every(id=>id===pid);
}"""

REPLIES = r"""([pid,parent]) => {
 const here = new URL(location.href);
 if (here.protocol!=="https:" || !/(^|\.)facebook\.com$/.test(here.hostname) ||
    (here.pathname.match(/\/(?:posts|permalink)\/(\d+)\/?$/)?.[1] || here.searchParams.get("story_fbid"))!==pid) return null;
 const replies=[];
 let visible = false;
 for (const a of document.querySelectorAll('a[href*="comment_id="]')) {
   const url=new URL(a.href);
   if (url.searchParams.get("comment_id")===parent && a.getClientRects().length &&
       (url.pathname.match(/\/(?:posts|permalink)\/(\d+)\/?$/)?.[1]||url.searchParams.get("story_fbid"))===pid) {
      visible=true; break;
   }
 }
 for(const link of document.querySelectorAll('a[href*="reply_comment_id="]')){
    const u=new URL(link.href);
    const post=u.pathname.match(/\/(?:posts|permalink)\/(\d+)\/?$/)?.[1]||u.searchParams.get('story_fbid');
    if (!/(^|\.)facebook\.com$/.test(u.hostname) || post!==pid || u.searchParams.get('comment_id')!==parent) continue;
    const article=link.closest('[role=article]');
    if (!article || !article.getClientRects().length) continue;
    const owned=sel=>[...article.querySelectorAll(sel)].filter(n=>n.closest('[role=article]')===article);
    const author=article.dataset.authorId || owned("a[href]").map(a=>new URL(a.href))
      .filter(u=>/(^|\.)facebook\.com$/.test(u.hostname)).map(u=>u.pathname==='/profile.php' ?
      u.searchParams.get('id') : u.pathname.match(/(?:\/user|^)\/(\d+)\/?$/)?.[1]).find(Boolean);
    const text=owned('[data-ad-preview=message],div[dir=auto]').filter(n=>!n.closest('a,button,[role=button],[contenteditable=true]'))
      .map(n=>n.innerText.trim()).filter(Boolean).sort((a,b)=>b.length-a.length)[0];
    if (author && text) replies.push({author_id:author,parent,text,id:u.searchParams.get("reply_comment_id")});
 }
 return visible ? replies.slice(0,80) : null;
}"""


# Only expand native comment controls on the requested permalink, never links or composers.
COMMENT_VIEW = r"""([group, pid, expand]) => {
 const here = new URL(location.href);
 if (here.protocol !== "https:" || !/(^|\.)facebook\.com$/.test(here.hostname)) return "UNAVAILABLE";
 if (/^\/(?:login|checkpoint|challenge)(?:[./]|$)/.test(here.pathname)) return "LOGIN";
 const target = here.pathname.replace(/\/$/, "");
 if (!["posts","permalink"].some(k=>target==="/groups/"+group+"/"+k+"/"+pid)) return "UNAVAILABLE";
 const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== "hidden";
 const dialogs = [...document.querySelectorAll('[role=dialog]')].filter(visible);
 const matches = el => [...el.querySelectorAll('a[href*="comment_id="]')].some(a =>
   visible(a) && a.origin===here.origin && a.pathname.replace(/\/$/,"")===target);
 const linked = dialogs.filter(matches);
 const candidates = linked.length ? linked : dialogs;
 const scoped = candidates.filter(d=>!candidates.some(child=>child!==d && d.contains(child)));
 if (scoped.length>1) return "LOADING";
 const root = scoped[0] || document.querySelector('[role=main]') || document.body;
 const nodes = sel => [...root.querySelectorAll(sel)].filter(visible);
 const norm = s => (s||"").replace(/\s+/g," ").trim();
 const outside = el => !el.closest('[role=article],[contenteditable=true],form,a,[data-ad-preview=message]');
 for (const el of nodes('h1,h2,h3,[role=heading],[role=alert],span[dir=auto]').filter(outside)) {
   const msg = norm(el.innerText);
   if (/^(?:this post (?:has been|was) deleted|bài viết này đã bị xóa)[.!]?$/i.test(msg)) return "DELETED";
   if (/^(?:this (?:content|post) (?:isn['’]t|is not) available(?: right now)?|nội dung này (?:hiện )?không (?:còn )?khả dụng|bạn không có quyền xem (?:bài viết|nội dung) này)[.!]?$/i.test(msg)) return "UNAVAILABLE";
 }
 if (nodes('[aria-busy=true],[role=progressbar]').length) return "LOADING";
 const more = nodes('button,[role=button]').filter(el=>outside(el) && !el.closest('[aria-disabled=true],button:disabled') &&
    /^(?:view (?:\d+ )?(?:more|previous|older) comments?|xem (?:thêm |các )?(?:\d+ )?bình luận (?:trước(?: đó)?|khác|cũ hơn)|xem thêm (?:\d+ )?bình luận)$/i.test(norm(el.innerText)));
 if (more.length>1) return "INCOMPLETE";
 if (more.length) {
   if (!matches(root)) return "LOADING";
   if (!expand) return "INCOMPLETE";
   more[0].click();
   return "EXPANDED";
 }
 return matches(root) ? "READY" : "LOADING";
}"""


def read_comment(page, group, pid, uid, text, allowed):
    """Require two stable observations after loading. Keep partial views unresolved."""
    expansions = 0
    previous = None
    ready_reads = 0
    for attempt in range(24):
        if not allowed():
            return "STALE", None
        state = page.evaluate(COMMENT_VIEW, [group, pid, expansions < 3])
        if state == "EXPANDED":
            expansions += 1
        if state == "EXPANDED" or (state == "LOADING" and attempt < 23):
            previous = None
            ready_reads = 0
            page.wait_for_timeout(750 if state == "EXPANDED" else 450)
            continue
        if state not in ("READY", "INCOMPLETE", "LOADING"):
            return state, None
        # A pending label may be visible even when Facebook withholds the permalink.
        proof = snapshot(page, pid, uid, text, group)
        if proof and proof[1]:
            return "PENDING", None
        if proof and len(proof[0]) > 1:
            return "CONFLICT", None
        if state != "READY":
            return "INCOMPLETE", None
        if previous:
            if proof != previous:
                return "UNVERIFIED", None
            return "VERIFIED", next(iter(previous[0]))
        if proof and proof[0]:
            previous = proof
        else:
            ready_reads += 1
            if ready_reads >= 8:
                return "UNVERIFIED", None
        page.wait_for_timeout(750 if previous else 450)
    return "INCOMPLETE", None


def reconcile(db, supervisor, post_id: str, task_id: str) -> str:
    """Read one public comment on the managed browser thread. Never compose or retry."""
    import json
    import re
    import time
    import uuid

    from sqlalchemy.orm import Session

    from app.core.engine import acquire_account_lock, is_stop_all_enabled, release_account_lock
    from app.core.models import (
        Account, AccountLock, AuditLog, DiscoveredPost, FacebookGroup, OutboundDispatch, Task, utcnow,
    )
    from app.hunting.shift import valid_reader

    task = db.get(Task, task_id)
    if not task or task.type != "GROUP_COMMENT" or task.status != "UNCERTAIN" or task.discovered_post_id != post_id:
        return "STALE"
    aid, bind = task.account_id, db.get_bind()
    db.rollback()
    if not supervisor.has_live_managed_session(aid):
        return "OFFLINE"
    owner = "check-" + uuid.uuid4().hex
    deadline = time.monotonic() + 30

    def check(context, _page):
        if time.monotonic() >= deadline:
            return "TIMEOUT"
        with Session(bind) as session:
            lock = acquire_account_lock(session, aid, owner, ttl_seconds=45, fence_callback=supervisor.fence_callback)
            if not lock:
                return "BLOCKED"
            gen = lock.lock_generation
            tab_closed = True
            try:
                def allowed():
                    return (time.monotonic() < deadline and not supervisor.is_fenced(aid, owner, gen)
                            and supervisor.has_live_managed_session(aid) and valid_reader(session, aid, owner, gen))

                def target():
                    p = session.get(DiscoveredPost, post_id)
                    t = session.get(Task, task_id)
                    if (not p or not t or t.type != "GROUP_COMMENT" or t.status != "UNCERTAIN"
                            or t.discovered_post_id != post_id or t.account_id != aid or p.assigned_account_id != aid
                            or p.external_comment_id or p.status not in ("NEW", "UNCERTAIN", "SHADOW_LOGGED")):
                        return None
                    g = session.get(FacebookGroup, p.group_id)
                    acc = session.get(Account, aid)
                    pid = p.fb_post_id or ""
                    uid = str(supervisor.get_account_session_state(aid).get("fb_user_id") or "")
                    if (not acc or acc.channel_type != "PERSONAL" or not g or g.assigned_account_id not in (None, aid)
                            or not re.fullmatch(r"[A-Za-z0-9_-]+(?:[.][A-Za-z0-9_-]+)*", g.fb_group_id)
                            or not re.fullmatch("[0-9]+", pid) or not re.fullmatch("[0-9]+", uid)):
                        return None
                    try:
                        data = json.loads(t.payload_json)
                    except (ValueError, TypeError):
                        return None
                    if (not isinstance(data, dict) or str(data.get("fb_post_id")) != pid
                            or data.get("group_id") != p.group_id or not isinstance(data.get("text"), str)
                            or not data["text"].strip() or data.get("sale_fb_uid", uid) != uid):
                        return None
                    return (f"https://www.facebook.com/groups/{g.fb_group_id}/posts/{pid}/",
                            pid, uid, data["text"].strip(), t.payload_json, g.fb_group_id, data.get("sale_fb_uid"))

                expected = target()
                if not expected or not allowed():
                    return "BLOCKED"
                url, pid, uid, text, _, group, saved_uid = expected
                session.rollback()
                page = context.new_page()
                tab_closed = False
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    def can_read():
                        ok = allowed()
                        session.rollback()
                        return ok

                    result, comment_id = read_comment(page, group, pid, uid, text, can_read)
                    if result != "VERIFIED":
                        return result
                    if not comment_id:
                        return "UNVERIFIED"
                    if not saved_uid:
                        return "MANUAL"
                finally:
                    page.close()
                    tab_closed = page.is_closed()

                if not tab_closed or is_stop_all_enabled(session, for_share=True):
                    return "BLOCKED"
                session.get(Account, aid, with_for_update=True)
                session.get(AccountLock, aid, with_for_update=True)
                current = session.get(Task, task_id, with_for_update=True)
                post = session.get(DiscoveredPost, post_id, with_for_update=True)
                if not current or not post or not allowed() or target() != expected:
                    return "STALE"
                if session.query(DiscoveredPost.id).filter_by(external_comment_id=comment_id).first():
                    return "CONFLICT"
                dispatch = session.query(OutboundDispatch).filter_by(task_id=task_id).with_for_update().one_or_none()
                if dispatch:
                    if dispatch.delivery_status != "uncertain" or dispatch.account_id != aid or dispatch.external_msg_id not in (None, "", comment_id):
                        return "CONFLICT"
                    dispatch.delivery_status, dispatch.external_msg_id = "sent", comment_id
                post.external_comment_id, post.status = comment_id, "COMMENTED"
                current.status = "SUCCEEDED"
                current.completed_at = current.completed_at or utcnow()
                session.add(AuditLog(actor="owner_ui", action="HUNT_COMMENT_RECONCILED", task_id=task_id,
                                     account_id=aid, result="VERIFIED", details_json=json.dumps({
                                         "post_id": post_id, "comment_id": comment_id, "prior_error": current.error_message,
                                     })))
                current.error_message = None
                session.commit()
                return "VERIFIED"
            finally:
                session.rollback()
                release_account_lock(session, aid, owner, gen,
                                     fence_callback=lambda a, w, g: tab_closed)

    ok, result = supervisor.run_on_account_page(aid, check, timeout=35)
    if not ok:
        return "TIMEOUT" if result == "BROWSER_COMMAND_TIMEOUT" else "READ_ERROR"
    return result

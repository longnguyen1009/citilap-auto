"""Proof of a newly published top-level comment, scoped to post, sale and full text."""

from typing import Any

READ = r"""([pid, uid, text]) => {
 const fb = url => url.protocol==='https:' && /(^|\.)facebook\.com$/.test(url.hostname);
 const matches = url => fb(url) && (url.pathname.match(/\/(?:posts|permalink)\/(\d+)\/?$/)?.[1]
     || url.searchParams.get("story_fbid") || url.searchParams.get("multi_permalinks"))===pid;
 if (!/^\d+$/.test(uid) || !/^\d+$/.test(pid) || !matches(new URL(location.href))) return null;
 const norm = s => (s||"").normalize().replace(/\s+/g," ").trim();
 const ids = [];
 let pending = false;
 for (const article of document.querySelectorAll('[role="article"]')) {
   const owned = selector => Array.from(article.querySelectorAll(selector)).filter(n =>
      n.closest('[role="article"]')===article && !n.closest('[contenteditable=true]') && n.getClientRects().length);
   if (!owned('div[dir=auto],span[dir=auto],[data-ad-preview=message]').some(n=>norm(n.innerText)===norm(text))) continue;
   const urls=owned("a[href]").map(a=>new URL(a.href));
   const author=article.dataset.authorId || urls.filter(fb).map(u=>
     u.pathname==='/profile.php' ? u.searchParams.get('id') :
     u.pathname.match(/(?:\/user|^)\/(\d+)\/?$/)?.[1]).find(Boolean);
   if (author!==uid) continue;
   if (/pending approval|awaiting approval|chờ (?:phê )?duyệt|đang chờ xét duyệt/i.test(article.innerText)) {
      pending=true; continue;
   }
   for (const u of urls) {
     const id=u.searchParams.get('comment_id');
     if (matches(u) && !u.searchParams.has('reply_comment_id') && id && /^\d+$/.test(id)) ids.push(id);
   }
 }
 return {ids,pending};
}"""


def snapshot(page: Any, pid: str, uid: str, text: str) -> tuple[set[str], bool] | None:
    try:
        result = (
            page.evaluate(READ, [pid, uid, text])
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

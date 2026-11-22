/**
 * RevidAPI Social — fb-parse.js
 * Hàm thuần (không phụ thuộc chrome/DOM) để bóc dữ liệu từ JSON GraphQL của
 * Facebook. Tách riêng khỏi scan.js để:
 *   - dùng được trong content script (nạp trước scan.js), và
 *   - test được bằng Node (scripts/test-parse.mjs).
 *
 * Cấu trúc Story của FB đổi luôn, nên cách làm ở đây là DUYỆT SÂU + nhận diện
 * theo hình dạng dữ liệu (message.text / actors[].name / permalink_url), không
 * bám vào đường dẫn cố định.
 */
(() => {
  const VN_PHONE = /(?:\+84|84|0)(?:3|5|7|8|9)\d{8}\b/g;
  const VN_PHONE_LOOSE = /0(?:3|5|7|8|9)(?:[\s.\-]?\d){8}/g;

  function normPhones(text) {
    const out = new Set();
    for (const raw of String(text || "").match(VN_PHONE) || []) {
      let d = raw.replace(/\D/g, "");
      if (d.startsWith("84") && d.length === 11) d = "0" + d.slice(2);
      if (/^0[35789]\d{8}$/.test(d)) out.add(d);
    }
    for (const raw of String(text || "").match(VN_PHONE_LOOSE) || []) {
      const d = raw.replace(/\D/g, "");
      if (/^0[35789]\d{8}$/.test(d)) out.add(d);
    }
    return [...out];
  }

  const BUY_WORDS = [
    "cần mua", "muốn mua", "tìm mua", "cần tìm", "ai bán", "cho hỏi", "hỏi giá",
    "báo giá", "giá bao nhiêu", "cần thuê", "tìm chỗ", "đặt hàng", "cần đặt",
    "xin giá", "ib giá", "inbox giá", "cần liên hệ", "tư vấn giúp", "cần mua gấp",
  ];
  const SELL_WORDS = [
    "chuyên bán", "bán buôn", "bán sỉ", "cửa hàng", "shop mình", "bên mình nhận",
    "nhận order", "đại lý", "phân phối", "tuyển đại lý", "giá sỉ", "combo giá",
  ];

  function intentScore(text) {
    const t = String(text || "").toLowerCase();
    let buy = 0;
    let sell = 0;
    for (const w of BUY_WORDS) if (t.includes(w)) buy += 1;
    for (const w of SELL_WORDS) if (t.includes(w)) sell += 1;
    return { buy, sell, kind: buy > sell ? "buyer" : sell > buy ? "seller" : "unknown" };
  }

  /* --------------------------- duyệt cây JSON ----------------------------- */

  function walk(root, visit, { maxDepth = 40, maxNodes = 300000 } = {}) {
    const stack = [[root, 0]];
    let seen = 0;
    const visited = new Set();
    while (stack.length) {
      const [node, depth] = stack.pop();
      if (!node || typeof node !== "object") continue;
      if (depth > maxDepth) continue;
      if (visited.has(node)) continue;
      visited.add(node);
      if (++seen > maxNodes) break;
      try {
        visit(node, depth);
      } catch {
        /* bỏ qua node lỗi */
      }
      // Đẩy NGƯỢC để khi pop ra vẫn giữ đúng thứ tự xuất hiện trong JSON
      // (bài mới trước / bài cũ sau như Facebook trả về).
      if (Array.isArray(node)) {
        for (let i = node.length - 1; i >= 0; i -= 1) {
          const v = node[i];
          if (v && typeof v === "object") stack.push([v, depth + 1]);
        }
      } else {
        const keys = Object.keys(node);
        for (let i = keys.length - 1; i >= 0; i -= 1) {
          const v = node[keys[i]];
          if (v && typeof v === "object") stack.push([v, depth + 1]);
        }
      }
    }
    return seen;
  }

  /* ------------------------------ bài viết ------------------------------- */

  function textOfMessage(m) {
    if (!m) return "";
    if (typeof m === "string") return m;
    if (typeof m.text === "string") return m.text;
    if (typeof m.text === "object" && typeof m.text?.text === "string") return m.text.text;
    return "";
  }

  /** Trả về true nếu object này là một Story (bài viết) của FB. */
  function looksLikeStory(o) {
    if (!o || typeof o !== "object" || Array.isArray(o)) return false;
    const fromComet = textOfMessage(o?.comet_sections?.content?.story?.message);
    const direct = textOfMessage(o.message);
    if (!direct && !fromComet) return false;
    // Phải có thêm dấu hiệu của story để tránh bắt nhầm comment.
    return !!(
      o.actors ||
      o.permalink_url ||
      o.creation_time ||
      o.comet_sections ||
      o.feedback ||
      o.story_key ||
      o.post_id ||
      o.wwwURL
    );
  }

  /** Bỏ các tham số tracking FB hay gắn vào link (__cft__, __tn__, __xts__...). */
  function cleanUrl(u) {
    if (typeof u !== "string") return null;
    let s = u.split("#")[0];
    s = s.replace(/([?&])__cft__[^&]*/g, "$1");
    s = s.replace(/([?&])__tn__[^&]*/g, "$1");
    s = s.replace(/([?&])__xts__[^&]*/g, "$1");
    s = s.replace(/([?&])__eep__[^&]*/g, "$1");
    s = s.replace(/[?&]+$/, "");
    s = s.replace(/\?&/, "?");
    return s;
  }

  function pickUrl(o) {
    const cands = [
      o?.permalink_url,
      o?.wwwURL,
      o?.url,
      o?.comet_sections?.content?.story?.wwwURL,
      o?.comet_sections?.content?.story?.permalink_url,
      o?.comet_sections?.content?.story?.url,
    ].filter((u) => typeof u === "string" && u.startsWith("http"));
    for (const u of cands) {
      if (/\/posts\/|\/permalink\/|story_fbid=|\/photo/.test(u)) return cleanUrl(u);
    }
    return cands.length ? cleanUrl(cands[0]) : null;
  }

  function pickAuthor(o) {
    const story = o?.comet_sections?.content?.story;
    const cands = [
      o?.actors?.[0]?.name,
      story?.actors?.[0]?.name,
      o?.author?.name,
      o?.comet_sections?.title?.story?.actors?.[0]?.name,
    ].filter((n) => typeof n === "string" && n.trim());
    return cands[0] ? cands[0].replace(/\s*[·\n].*$/s, "").replace(/\s+Theo dõi.*$/s, "").trim() : "";
  }

  /**
   * Bóc link hồ sơ (profile URL) của tác giả — cần cho việc mở Messenger.
   * FB trả về rất nhiều biến thể; ta thử lần lượt rồi mới chuẩn hoá.
   */
  function pickAuthorUrl(o) {
    if (!o || typeof o !== "object") return null;
    const story = o?.comet_sections?.content?.story;
    const titleStory = o?.comet_sections?.title?.story;
    const cands = [
      o?.actors?.[0]?.url,
      o?.actors?.[0]?.profile_url,
      o?.actors?.[0]?.profileUrl,
      story?.actors?.[0]?.url,
      story?.actors?.[0]?.profile_url,
      titleStory?.actors?.[0]?.url,
      titleStory?.actors?.[0]?.profile_url,
      o?.author?.url,
      o?.author?.profile_url,
      o?.author?.profileUrl,
      o?.author_url,
      o?.profile_url,
      o?.profileUrl,
      o?.owner?.url,
      o?.owner?.profile_url,
      o?.owning_profile?.url,
      o?.owning_profile?.profile_url,
      o?.comet_sections?.context_layout?.story?.comet_sections?.metadata?.[0]?.story?.actors?.[0]?.url,
    ];
    // Một số payload chỉ có UID trần.
    const ids = [
      o?.actors?.[0]?.id,
      story?.actors?.[0]?.id,
      o?.author?.id,
      o?.owning_profile?.id,
    ].filter((v) => typeof v === "string" && /^\d{5,25}$/.test(v));

    const usable = cands.filter(
      (u) =>
        typeof u === "string" &&
        u.trim() &&
        !/^#/.test(u) &&
        !/\/photo|\/watch|sha256|^https?:\/\/[^/]*facebook\.com\/?$/.test(u)
    );
    if (usable.length) {
      let clean = cleanUrl(usable[0]);
      if (clean && clean.startsWith("/")) clean = `https://www.facebook.com${clean}`;
      if (clean && !/^https?:\/\//.test(clean)) clean = null;
      if (clean) return clean;
    }
    if (ids.length) return `https://www.facebook.com/profile.php?id=${ids[0]}`;
    return null;
  }

  function pickCommentCount(o) {
    const c =
      o?.feedback?.comment_count?.total_count ??
      o?.comment_count?.total_count ??
      o?.comet_sections?.feedback?.story?.feedback_context?.feedback_target_with_context?.comment_list_renderer
        ?.feedback?.comment_count?.total_count;
    return typeof c === "number" ? c : null;
  }

  /**
   * Bóc danh sách bài viết từ JSON GraphQL của feed nhóm.
   * @returns {Array<{author,text,postUrl,phones,intent,commentCount,creationTime}>}
   */
  function extractPosts(data, { withPhones = true } = {}) {
    const out = [];
    const seenUrl = new Set();
    const seenKey = new Set();

    walk(data, (node) => {
      if (!looksLikeStory(node)) return;
      const story = node?.comet_sections?.content?.story || null;
      const text = textOfMessage(node.message) || textOfMessage(story?.message);
      const url = pickUrl(node) || pickUrl(story);
      const author = pickAuthor(node) || pickAuthor(story);
      const authorUrl = pickAuthorUrl(node) || pickAuthorUrl(story) || null;
      const key = url || `${author}|${text.slice(0, 80)}`;
      if (seenUrl.has(key) || seenKey.has(key)) return;
      seenUrl.add(key);
      seenKey.add(key);
      const phones = withPhones ? normPhones(`${text} ${author}`) : [];
      const intent = intentScore(text);
      out.push({
        author,
        authorUrl,
        text: String(text || "").slice(0, 4000),
        postUrl: url,
        phones,
        intent: intent.kind,
        buyHits: intent.buy,
        sellHits: intent.sell,
        commentCount: pickCommentCount(node) ?? pickCommentCount(story),
        creationTime: node?.creation_time || story?.creation_time || null,
      });
    });

    return out;
  }

  /* ------------------------------ bình luận ------------------------------ */

  function looksLikeComment(o) {
    if (!o || typeof o !== "object" || Array.isArray(o)) return false;
    const body = o?.body || o?.preferred_body || o?.comet_sections?.content?.story?.message;
    const t = textOfMessage(body);
    if (!t) return false;
    return !!(o.author || o.author_name || o.comment_id || o.legacy_fbid || o.id);
  }

  /** Bóc bình luận từ JSON GraphQL của comments/feedback. */
  function extractComments(data) {
    const out = [];
    const seen = new Set();
    walk(data, (node) => {
      if (!looksLikeComment(node)) return;
      const body = node?.body || node?.preferred_body || node?.comet_sections?.content?.story?.message;
      const text = String(textOfMessage(body) || "").slice(0, 2000);
      if (!text) return;
      const author = (node?.author?.name || node?.author_name || "").toString().trim();
      const authorUrl = pickAuthorUrl(node);
      const key = `${author}|${text.slice(0, 100)}`;
      if (seen.has(key)) return;
      seen.add(key);
      const phones = normPhones(text);
      out.push({ author, authorUrl, text, phones, inComments: phones.length > 0 });
    });
    return out;
  }

  /* ------------------------------- cursor -------------------------------- */

  /** Tìm mọi page_info trong JSON để lấy cursor phân trang. */
  function extractPageInfo(data) {
    const found = [];
    walk(data, (node) => {
      const pi = node?.page_info;
      if (pi && typeof pi === "object" && (pi.end_cursor || pi.has_next_page !== undefined)) {
        found.push({
          endCursor: pi.end_cursor || null,
          hasNextPage: !!pi.has_next_page,
        });
      }
    });
    return found;
  }

  /* ----------------------------- nhóm (group) ---------------------------- */

  /** Bóc danh sách nhóm từ JSON tìm kiếm/lời mời của FB. */
  function extractGroups(data) {
    const out = [];
    const seen = new Set();
    walk(data, (node) => {
      const id = node?.id || node?.group_id;
      const name = node?.name || node?.group_name;
      if (!id || !name) return;
      if (typeof id !== "string" || !/^\d{5,25}$/.test(id)) return;
      if (typeof name !== "string" || name.length < 2 || name.length > 160) return;
      // Phải có dấu hiệu là group.
      const isGroup =
        node?.__typename === "Group" ||
        node?.group_privacy ||
        node?.membership_approved_by_admin !== undefined ||
        node?.url?.includes?.("/groups/") ||
        node?.group_visibility;
      if (!isGroup) return;
      if (seen.has(id)) return;
      seen.add(id);
      out.push({
        groupId: id,
        name,
        memberCount: node?.member_count ?? null,
        privacy: node?.group_privacy || node?.privacy || null,
        url: `https://www.facebook.com/groups/${id}/`,
      });
    });
    return out;
  }

  const api = {
    normPhones,
    intentScore,
    walk,
    pickAuthorUrl,
    extractPosts,
    extractComments,
    extractPageInfo,
    extractGroups,
    looksLikeStory,
    looksLikeComment,
  };

  if (typeof globalThis !== "undefined") globalThis.__rvParse = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();

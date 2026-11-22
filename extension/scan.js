/**
 * RevidAPI Social — scan.js
 * Săn khách (Lead Radar) chạy NGAY TRONG TAB của người dùng, dùng phiên đăng nhập
 * thật, không cần Playwright, không cần đăng nhập lại.
 *
 * Chuyển hoá từ FBAIMKT 1.6.9 (core/lead-radar-*.js) nhưng viết lại theo hướng
 * DOM-resilient: bám vào role/article + dir="auto" thay vì class hash của FB.
 *
 * Nhiệm vụ:
 *   - HARVEST     : lấy toàn bộ text của các bài trong feed nhóm đang mở
 *   - COMMENTS    : mở rộng + lấy bình luận của bài đang mở
 *   - GROUPS      : lấy danh sách nhóm đã tham gia (Group Hunter lite)
 *   - BUMP        : bình luận đẩy bài (up-bài) bằng spin-text {a|b|c}
 *   - DETECT      : nhận diện loại trang hiện tại
 */
(() => {
  if (window.__revidScanInstalled) return;
  window.__revidScanInstalled = true;

  /* ------------------------------ tiện ích -------------------------------- */

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  const norm = (s) =>
    String(s || "")
      .replace(/\u00a0/g, " ")
      .replace(/[ \t]+/g, " ")
      .replace(/\n{3,}/g, "\n\n")
      .trim();

  /** SĐT Việt Nam: 03/05/07/08/09 + 8 số, hoặc +84/84 + 9 số. */
  const VN_PHONE = /(?:\+84|84|0)(?:3|5|7|8|9)\d{8}\b/g;

  function normPhones(text) {
    const out = new Set();
    for (const raw of String(text || "").match(VN_PHONE) || []) {
      let d = raw.replace(/\D/g, "");
      if (d.startsWith("84") && d.length === 11) d = "0" + d.slice(2);
      if (/^0[35789]\d{8}$/.test(d)) out.add(d);
    }
    return [...out];
  }

  /** Tách SĐT viết cách quãng: "0987 654 321", "0987.654.321". */
  function loosePhones(text) {
    const extra = [];
    const re = /0(?:3|5|7|8|9)(?:[\s.\-]?\d){8}/g;
    for (const raw of String(text || "").match(re) || []) {
      const d = raw.replace(/\D/g, "");
      if (/^0[35789]\d{8}$/.test(d)) extra.push(d);
    }
    return extra;
  }

  function allPhones(text) {
    return [...new Set([...normPhones(text), ...loosePhones(text)])];
  }

  /* --------------------- lọc ý định mua / bán (hard filter) --------------- */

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

  /* -------------------------- trích xuất DOM ------------------------------ */

  function absolutize(href) {
    if (!href) return null;
    try {
      return new URL(href, location.origin).toString();
    } catch {
      return null;
    }
  }

  /** Link vĩnh viễn của một bài viết (ít phụ thuộc class nhất). */
  function findPermalink(root) {
    const sels = [
      'a[href*="/posts/"]',
      'a[href*="/permalink/"]',
      'a[href*="story_fbid="]',
      'a[href*="/photo/"]',
    ];
    for (const sel of sels) {
      for (const a of root.querySelectorAll(sel)) {
        const url = absolutize(a.getAttribute("href"));
        if (!url) continue;
        if (/\/groups\/\d+\/(posts|permalink)\//.test(url) || /story_fbid=/.test(url) || /\/permalink\.php/.test(url)) {
          return url.split("&__cft__")[0].split("&__tn__")[0];
        }
      }
    }
    return null;
  }

  /** Tên tác giả: ưu tiên tiêu đề bài, loại bỏ đuôi "· Theo dõi". */
  function findAuthor(root) {
    const sels = [
      'h2 a[role="link"]',
      'h3 a[role="link"]',
      'h4 a[role="link"]',
      'h2 a',
      'h3 a',
      'strong a[role="link"]',
      'a[role="link"][href*="/user/"]',
      'a[role="link"][href*="/profile.php"]',
      'a[href*="/groups/"][role="link"]',
    ];
    for (const sel of sels) {
      const a = root.querySelector(sel);
      const name = norm(a?.textContent);
      if (name && name.length >= 2 && name.length <= 80 && !/^(Theo dõi|Follow|Tham gia|Join)$/i.test(name)) {
        return name;
      }
    }
    return "";
  }

  /** Toàn bộ text hiển thị của khối (bài hoặc bình luận). */
  function blockText(root, { max = 4000 } = {}) {
    const parts = [];
    const seen = new Set();
    const sels = [
      '[data-ad-preview="message"]',
      '[data-ad-comet-preview="message"]',
      'div[dir="auto"]',
      'span[dir="auto"]',
    ];
    for (const sel of sels) {
      for (const el of root.querySelectorAll(sel)) {
        const t = norm(el.innerText || el.textContent);
        if (!t || t.length < 2) continue;
        if (/^(Thích|Trả lời|Chia sẻ|Like|Reply|Share|Xem thêm|See more)$/i.test(t)) continue;
        if (t.length > 3000) continue;
        const key = t.slice(0, 120);
        if (seen.has(key)) continue;
        seen.add(key);
        parts.push(t);
      }
      if (parts.join("\n").length > max) break;
    }
    return norm(parts.join("\n")).slice(0, max);
  }

  function blockImages(root) {
    const alts = [];
    for (const img of root.querySelectorAll("img[alt]")) {
      const alt = norm(img.getAttribute("alt"));
      if (alt && alt.length > 8 && !/^https?:/.test(alt)) alts.push(alt.slice(0, 300));
      if (alts.length >= 4) break;
    }
    return alts;
  }

  /** Các khối bài viết trong feed. */
  function postBlocks({ within = document } = {}) {
    const feed = within.querySelector('[role="feed"]');
    const scope = feed || within;
    let arts = [...scope.querySelectorAll('[role="article"]')];
    if (!arts.length) {
      // Fallback: các con trực tiếp của feed
      arts = [...scope.children].filter((el) => el.querySelector('[dir="auto"]'));
    }
    // Bỏ khối bình luận lồng nhau: article nằm trong article khác đã có.
    const top = arts.filter((a) => !arts.some((b) => b !== a && b.contains(a)));
    return top;
  }

  function readPostEl(el, idx) {
    const text = blockText(el);
    const phones = allPhones(`${text} ${blockImages(el).join(" ")}`);
    const { buy, sell, kind } = intentScore(text);
    return {
      idx,
      author: findAuthor(el),
      text,
      postUrl: findPermalink(el),
      images: blockImages(el),
      phones,
      intent: kind,
      buyHits: buy,
      sellHits: sell,
    };
  }

  /* --------------------------- RELAY GRAPHQL ------------------------------ */
  // net-hook.js chạy ở MAIN world, học doc_id/variables từ chính request của
  // Facebook rồi nhận lệnh qua postMessage. Ở đây chỉ là phía gọi.

  const RELAY_CHANNEL = "__rvRelay";
  let relaySeq = 0;
  const relayPending = new Map();

  window.addEventListener("message", (ev) => {
    if (ev.source !== window) return;
    const d = ev.data;
    if (!d || d.__rvChannel !== RELAY_CHANNEL) return;
    const p = relayPending.get(d.id);
    if (!p) return;
    relayPending.delete(d.id);
    clearTimeout(p.timer);
    if (d.ok) p.resolve(d.result);
    else p.reject(new Error(d.error || "relay lỗi"));
  });

  /** Gửi lệnh sang net-hook (MAIN world) và chờ trả lời. */
  function relay(cmd, args, timeoutMs = 25000) {
    return new Promise((resolve, reject) => {
      const id = `rv${Date.now().toString(36)}${(relaySeq += 1)}`;
      const timer = setTimeout(() => {
        relayPending.delete(id);
        reject(new Error(`relay timeout (${cmd})`));
      }, timeoutMs);
      relayPending.set(id, { resolve, reject, timer });
      window.postMessage(
        { __rvChannel: RELAY_CHANNEL, from: "isolated", id, cmd, args },
        location.origin,
      );
    });
  }

  const PARSER = () => globalThis.__rvParse || null;

  const FEED_OPS = [
    /^GroupsCometFeedRegularStoriesPaginationQuery$/,
    /^GroupsCometGYSJFeed/,
    /^GroupsCometDiscussionLayoutRootQuery$/,
    /^GroupsCometRootQuery$/,
    /Feed.*Query$/,
  ];
  const COMMENT_OPS = [
    /^CommentListComponentsPaginationQuery$/,
    /Comment.*PaginationQuery$/,
    /Comments.*Query$/,
  ];

  /** Chọn operation đã học khớp mẫu ưu tiên (mới học nhất trước). */
  function pickOp(list, patterns) {
    for (const re of patterns) {
      const hits = list.filter((o) => o && o.docId && re.test(o.friendlyName));
      if (hits.length) return hits.sort((a, b) => (b.at || 0) - (a.at || 0))[0];
    }
    return null;
  }

  /**
   * Vá variables mẫu đã học: thay group id + số lượng + cursor.
   * Chỉ đụng khoá đúng tên, không đoán bừa.
   */
  function patchVars(template, { groupId, count, cursor } = {}) {
    let changed = [];
    let clone;
    try {
      clone = JSON.parse(JSON.stringify(template || {}));
    } catch {
      return { vars: template, changed };
    }
    const walkVars = (node) => {
      if (!node || typeof node !== "object") return;
      for (const k of Object.keys(node)) {
        const v = node[k];
        if (v && typeof v === "object") {
          walkVars(v);
          continue;
        }
        if (typeof v === "number" && count && /^(count|first|pageSize|limit)$/i.test(k)) {
          node[k] = count;
          changed.push(k);
          continue;
        }
        if (groupId && /^(group_?id|groupID)$/i.test(k)) {
          node[k] = groupId;
          changed.push(k);
          continue;
        }
        if (cursor && /^cursor$/i.test(k) && typeof v === "string") {
          node[k] = cursor;
          changed.push(k);
        }
      }
    };
    walkVars(clone);
    return { vars: clone, changed };
  }

  /**
   * Lấy bài bằng GraphQL. Trả về `null` nếu không dùng được (để rơi về DOM),
   * hoặc `{skipped}` kèm lý do để hiện trong kết quả.
   */
  async function harvestGraphql({ maxPosts = 30, keywords = [], requirePhone = false, maxPages = 2 } = {}) {
    const parse = PARSER();
    if (!parse) return { skipped: "thiếu bộ bóc dữ liệu fb-parse.js" };
    const page = detect();
    if (page.platform !== "facebook") return null;

    let ops;
    try {
      ops = await relay("OPS", {}, 4000);
    } catch (err) {
      return { skipped: `không liên lạc được net-hook (${err.message})` };
    }
    if (!Array.isArray(ops) || ops.length === 0) {
      return { skipped: "chưa học được operation nào — cuộn feed Facebook một lần rồi quét lại" };
    }
    const op = pickOp(ops, FEED_OPS);
    if (!op) {
      return {
        skipped: `chưa học được operation feed (đang biết: ${ops
          .map((o) => o.friendlyName)
          .slice(0, 6)
          .join(", ")})`,
      };
    }

    const collected = [];
    let cursor = null;
    let pages = 0;
    let lastError = null;

    for (let i = 0; i < maxPages; i += 1) {
      const { vars } = patchVars(op.variables, { groupId: page.groupId, count: maxPosts, cursor });
      let r;
      try {
        r = await relay(
          "CALL",
          { friendlyName: op.friendlyName, docId: op.docId, variables: vars },
          30000,
        );
      } catch (err) {
        lastError = err.message;
        break;
      }
      if (!r || !r.ok) {
        lastError = (r?.errors || [r?.error || "lỗi không rõ"]).join("; ");
        break;
      }
      pages += 1;
      for (const p of parse.extractPosts(r.data)) {
        const dupe = collected.some(
          (x) =>
            (x.postUrl && p.postUrl && x.postUrl === p.postUrl) ||
            (!p.postUrl && x.text.slice(0, 80) === p.text.slice(0, 80)),
        );
        if (!dupe) collected.push(p);
      }
      const pi = parse.extractPageInfo(r.data).find((x) => x.endCursor);
      cursor = pi?.endCursor || null;
      if (!cursor || !pi?.hasNextPage || collected.length >= maxPosts) break;
      await sleep(800 + Math.random() * 700);
    }

    if (!collected.length) {
      return { skipped: lastError ? `GraphQL lỗi: ${lastError}` : "GraphQL không trả về bài nào" };
    }

    let posts = collected.slice(0, maxPosts);
    if (keywords?.length) {
      const kws = keywords.map((k) => String(k).toLowerCase().trim()).filter(Boolean);
      posts = posts.filter((p) => kws.some((k) => `${p.text} ${p.author}`.toLowerCase().includes(k)));
    }
    if (requirePhone) posts = posts.filter((p) => p.phones.length > 0);

    return {
      ok: true,
      kind: "harvest",
      via: "graphql",
      op: op.friendlyName,
      docId: op.docId,
      pages,
      page,
      scanned: collected.length,
      kept: posts.length,
      withPhone: posts.filter((p) => p.phones.length > 0).length,
      scrollRounds: 0,
      note: lastError ? `dừng sớm: ${lastError}` : null,
      posts,
    };
  }

  /* ------------------------------ HARVEST --------------------------------- */

  /** Lấy bài trong feed nhóm/trang đang mở; tự cuộn để nạp thêm nếu được yêu cầu. */
  async function harvest({
    maxPosts = 30,
    scrollRounds = 0,
    keywords = [],
    requirePhone = false,
    engine = "auto",
  } = {}) {
    // Ưu tiên GraphQL (nhanh, có uid/permalink sạch, phân trang thật).
    let graphqlSkip = null;
    if (engine !== "dom") {
      const gql = await harvestGraphql({
        maxPosts,
        keywords,
        requirePhone,
        maxPages: engine === "graphql" ? 3 : 1,
      });
      if (gql && gql.ok) return gql;
      if (engine === "graphql") {
        return {
          ok: false,
          kind: "harvest",
          via: "graphql",
          error: gql?.skipped || "GraphQL không khả dụng",
        };
      }
      graphqlSkip = gql?.skipped || null;
    }
    return domHarvest({ maxPosts, scrollRounds, keywords, requirePhone, graphqlSkip });
  }

  async function domHarvest({
    maxPosts = 30,
    scrollRounds = 0,
    keywords = [],
    requirePhone = false,
    graphqlSkip = null,
  } = {}) {
    const collected = new Map();
    let rounds = 0;
    const grab = () => {
      const els = postBlocks();
      for (let i = 0; i < els.length; i++) {
        const key = i; // vị trí trong DOM; sẽ dedupe theo text
        const post = readPostEl(els[i], i);
        if (!post.text && !post.postUrl) continue;
        const dedupe = `${post.postUrl || ""}|${post.text.slice(0, 80)}`;
        if (collected.has(dedupe)) continue;
        collected.set(dedupe, post);
      }
    };

    grab();
    while (scrollRounds > 0 && collected.size < maxPosts && rounds < scrollRounds) {
      rounds += 1;
      window.scrollBy({ top: Math.round(window.innerHeight * 0.85), behavior: "smooth" });
      await sleep(1400 + Math.random() * 900);
      grab();
    }

    let posts = [...collected.values()].slice(0, maxPosts);
    if (keywords?.length) {
      const kws = keywords.map((k) => String(k).toLowerCase().trim()).filter(Boolean);
      posts = posts.filter((p) => kws.some((k) => `${p.text} ${p.author}`.toLowerCase().includes(k)));
    }
    if (requirePhone) posts = posts.filter((p) => p.phones.length > 0);

    const withPhone = posts.filter((p) => p.phones.length > 0).length;
    return {
      ok: true,
      kind: "harvest",
      via: "dom",
      page: detect(),
      scanned: collected.size,
      kept: posts.length,
      withPhone,
      scrollRounds: rounds,
      note: graphqlSkip ? `GraphQL bỏ qua: ${graphqlSkip}` : null,
      posts,
    };
  }

  /* ------------------------------ COMMENTS -------------------------------- */

  /** Bấm "Xem thêm bình luận"/"Xem các bình luận trước" vài lần để lộ thêm. */
  async function expandComments(rounds = 3) {
    const labels = [
      "Xem thêm bình luận",
      "Xem các bình luận trước",
      "Xem thêm câu trả lời",
      "Xem các câu trả lời",
      "View more comments",
      "View previous comments",
      "See more replies",
    ];
    let clicks = 0;
    for (let r = 0; r < rounds; r++) {
      let clicked = 0;
      const nodes = document.querySelectorAll('div[role="button"], span[role="button"], a[role="link"]');
      for (const el of nodes) {
        const t = norm(el.innerText || el.textContent);
        if (!t || t.length > 60) continue;
        if (!labels.some((l) => t.toLowerCase().startsWith(l.toLowerCase()))) continue;
        try {
          el.click();
          clicked += 1;
          clicks += 1;
        } catch { /* bỏ qua */ }
        if (clicked >= 6) break;
      }
      if (!clicked) break;
      await sleep(1200);
    }
    return clicks;
  }

  /**
   * Lấy bình luận bằng GraphQL. Không tìm được thì trả `{skipped}` để rơi về DOM.
   * Hai nguồn: (1) gọi operation bình luận đã học, (2) đọc lại response mà
   * net-hook đã bắt được từ request người dùng vừa bấm "Xem thêm bình luận".
   */
  async function commentsGraphql({ maxComments = 60 } = {}) {
    const parse = PARSER();
    if (!parse) return { skipped: "thiếu bộ bóc dữ liệu fb-parse.js" };
    const page = detect();
    if (page.platform !== "facebook") return null;

    let ops;
    try {
      ops = await relay("OPS", {}, 4000);
    } catch (err) {
      return { skipped: `không liên lạc được net-hook (${err.message})` };
    }
    if (!Array.isArray(ops) || ops.length === 0) {
      return { skipped: "chưa học được operation nào — mở bình luận của bài rồi quét lại" };
    }

    const collected = [];
    const push = (list) => {
      for (const c of list) {
        const k = `${c.author}|${c.text.slice(0, 100)}`;
        if (collected.some((x) => `${x.author}|${x.text.slice(0, 100)}` === k)) continue;
        collected.push(c);
      }
    };

    const op = pickOp(ops, COMMENT_OPS);
    let called = false;
    if (op) {
      const { vars } = patchVars(op.variables, { count: maxComments });
      try {
        const r = await relay(
          "CALL",
          { friendlyName: op.friendlyName, docId: op.docId, variables: vars },
          30000,
        );
        if (r?.ok) {
          called = true;
          push(parse.extractComments(r.data));
        }
      } catch {
        /* thử nguồn 2 */
      }
    }

    // Nguồn 2: response đã bắt sẵn (không gọi thêm gì lên Facebook).
    const recent = ops
      .filter((o) => o !== op && o.friendlyName)
      .sort((a, b) => (b.at || 0) - (a.at || 0))
      .slice(0, 4);
    for (const o of recent) {
      if (collected.length >= maxComments) break;
      try {
        const r = await relay("LAST_RESPONSE", { friendlyName: o.friendlyName }, 4000);
        if (r?.data) push(parse.extractComments(r.data));
      } catch {
        /* bỏ qua */
      }
    }

    if (!collected.length) {
      return {
        skipped: op
          ? `đã gọi ${op.friendlyName} nhưng không bóc được bình luận nào`
          : "chưa học được operation bình luận nào",
      };
    }

    const list = collected.slice(0, maxComments);
    const flatPhones = [...new Set(list.flatMap((c) => c.phones))];
    return {
      ok: true,
      kind: "comments",
      via: "graphql",
      op: op?.friendlyName || null,
      called,
      page,
      postUrl: location.href.split("?")[0],
      postText: "",
      postPhones: [],
      expandClicks: 0,
      count: list.length,
      commentPhones: flatPhones,
      comments: list,
    };
  }

  /** Lấy bình luận của bài đang mở. */
  async function comments({ maxComments = 60, expand = 2, engine = "auto" } = {}) {
    let gqlSkip = null;
    if (engine !== "dom") {
      const gql = await commentsGraphql({ maxComments });
      if (gql && gql.ok) return gql;
      if (engine === "graphql") {
        return {
          ok: false,
          kind: "comments",
          via: "graphql",
          error: gql?.skipped || "GraphQL không khả dụng",
        };
      }
      gqlSkip = gql?.skipped || null;
    }
    return domComments({ maxComments, expand, gqlSkip });
  }

  async function domComments({ maxComments = 60, expand = 2, gqlSkip = null } = {}) {
    let expandClicks = 0;
    if (expand > 0) expandClicks = await expandComments(expand);

    // Bài đang mở: article lớn nhất trên trang.
    const arts = [...document.querySelectorAll('[role="article"]')];
    let main = arts[0] || document;
    if (arts.length > 1) {
      main = arts.reduce((a, b) => ((b.innerText || "").length > (a.innerText || "").length ? b : a));
    }

    const nested = [...main.querySelectorAll('[role="article"]')].filter((a) => a !== main);
    const list = [];
    const seen = new Set();
    for (const el of nested) {
      const text = blockText(el, { max: 1500 });
      if (!text || text.length < 2) continue;
      const key = text.slice(0, 100);
      if (seen.has(key)) continue;
      seen.add(key);
      list.push({
        author: findAuthor(el),
        text,
        phones: allPhones(text),
      });
      if (list.length >= maxComments) break;
    }

    // Nếu DOM không tách được, dùng cả text bài + mọi dir=auto để bắt SĐT.
    const postText = blockText(main, { max: 3000 });
    const flatPhones = allPhones(list.map((c) => c.text).join("\n"));

    return {
      ok: true,
      kind: "comments",
      via: "dom",
      page: detect(),
      postUrl: findPermalink(main) || location.href.split("?")[0],
      postText,
      postPhones: allPhones(postText),
      expandClicks,
      count: list.length,
      commentPhones: flatPhones,
      note: gqlSkip ? `GraphQL bỏ qua: ${gqlSkip}` : null,
      comments: list,
    };
  }

  /* ------------------------------- GROUPS --------------------------------- */

  /** Danh sách nhóm đã tham gia từ trang /groups/joins. */
  function groups({ max = 200 } = {}) {
    const out = new Map();
    for (const a of document.querySelectorAll('a[href*="/groups/"]')) {
      const url = absolutize(a.getAttribute("href"));
      if (!url) continue;
      const m = url.match(/facebook\.com\/groups\/(\d+|[A-Za-z0-9._-]+)/);
      if (!m) continue;
      const gid = m[1];
      if (["joins", "feed", "discover", "create"].includes(gid)) continue;
      let name = norm(a.innerText || a.textContent);
      if (!name || name.length < 2) name = norm(a.getAttribute("aria-label")) || "";
      if (!name || name.length < 2 || name.length > 120) continue;
      if (/^(Xem nhóm|Xem thêm|Tham gia|Join|Xem tất cả)$/i.test(name)) continue;
      if (!out.has(gid)) out.set(gid, { groupId: gid, name, url: `https://www.facebook.com/groups/${gid}/` });
      if (out.size >= max) break;
    }
    return { ok: true, kind: "groups", page: detect(), count: out.size, groups: [...out.values()] };
  }

  /* -------------------------------- BUMP ---------------------------------- */

  /** Random hoá spin-text: "Chào {anh|chị} ạ" → "Chào anh ạ". */
  function spin(text) {
    return String(text || "").replace(/\{([^{}]*)\}/g, (_m, group) => {
      const opts = group.split("|");
      return opts[Math.floor(Math.random() * opts.length)];
    });
  }

  function findVisible(sel) {
    for (const el of document.querySelectorAll(sel)) {
      const r = el.getBoundingClientRect();
      if (r.width > 40 && r.height > 4) return el;
    }
    return null;
  }

  /**
   * Đẩy bài (up-bài): bấm vào ô bình luận, gõ nội dung, Enter.
   * Chạy trong tab của người dùng nên là thao tác thật — chỉ gọi khi người dùng bấm.
   */
  async function bump({ message, dryRun = false } = {}) {
    const text = spin(message || "").trim();
    if (!text) return { ok: false, error: "chưa có nội dung bình luận" };
    if (dryRun) return { ok: true, kind: "bump", dryRun: true, message: text };

    const editor =
      findVisible('div[role="textbox"][contenteditable="true"]') ||
      findVisible('div[contenteditable="true"][data-lexical-editor="true"]') ||
      findVisible('div[contenteditable="true"]');
    if (!editor) return { ok: false, error: "không thấy ô bình luận (mở bài viết rồi thử lại)" };

    editor.focus();
    editor.click();
    await sleep(400);

    // Gõ từng ký tự để Lexical/Draft nhận sự kiện beforeinput.
    for (const ch of text) {
      editor.dispatchEvent(new InputEvent("beforeinput", { inputType: "insertText", data: ch, bubbles: true, cancelable: true }));
      if (document.execCommand) {
        try { document.execCommand("insertText", false, ch); } catch { /* bỏ qua */ }
      }
      await sleep(8);
    }
    await sleep(500);

    // Gửi bằng Enter.
    const keyOpts = { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true };
    editor.dispatchEvent(new KeyboardEvent("keydown", keyOpts));
    editor.dispatchEvent(new KeyboardEvent("keypress", keyOpts));
    editor.dispatchEvent(new KeyboardEvent("keyup", keyOpts));
    await sleep(1500);

    const left = norm(editor.innerText || "");
    return { ok: true, kind: "bump", message: text, sent: left.length === 0, remaining: left.slice(0, 120) };
  }

  /* ------------------------------- DETECT --------------------------------- */

  function detect() {
    const url = location.href;
    const host = location.hostname;
    let platform = null;
    if (host.includes("facebook.com")) platform = "facebook";
    else if (host.includes("tiktok.com")) platform = "tiktok";
    else if (host.includes("zalo.me")) platform = "zalo";

    const groupMatch = url.match(/facebook\.com\/groups\/(\d+|[A-Za-z0-9._-]+)/);
    const postMatch = url.match(/\/posts\/(\d+)/) || url.match(/story_fbid=(\d+)/);
    let kind = "other";
    if (groupMatch && /\/groups\/[^/]+\/?(?:$|\?)/.test(url)) kind = "group";
    else if (groupMatch && /\/posts\/|\/permalink\//.test(url)) kind = "post";
    else if (postMatch) kind = "post";
    else if (/facebook\.com\/(?:$|home|\?)/.test(url)) kind = "home";
    else if (/facebook\.com\/[A-Za-z0-9._-]+\/?$/.test(url)) kind = "profile";
    else if (/\/groups\/joins/.test(url)) kind = "groups-list";
    else if (/\/groups\/feed|\/groups\/discover/.test(url)) kind = "groups-list";

    return {
      platform,
      kind,
      href: url,
      groupId: groupMatch ? groupMatch[1] : null,
      postId: postMatch ? postMatch[1] : null,
      title: document.title,
      articles: document.querySelectorAll('[role="article"]').length,
      hasFeed: !!document.querySelector('[role="feed"]'),
    };
  }

  /* -------------------------- Gửi tin nhắn DM ------------------------------ */
  // Chăm khách: gửi 1 tin nhắn riêng trên trang Messenger.
  // Cố ý dùng DOM chứ không dùng GraphQL: gửi tin KHÔNG cần doc_id nên không
  // phụ thuộc việc người dùng đã từng gửi tay để "học" operation hay chưa.

  const MAIN_SEL = '[role="main"]';
  const COMPOSER_SEL = 'div[contenteditable="true"][role="textbox"]';

  async function waitFor(fn, timeoutMs = 15000, step = 150) {
    const until = Date.now() + timeoutMs;
    for (;;) {
      let v = null;
      try {
        v = fn();
      } catch {
        v = null;
      }
      if (v) return v;
      if (Date.now() >= until) return null;
      await sleep(step);
    }
  }

  function isMessenger() {
    const host = location.hostname.replace(/^www\./, "");
    return host.endsWith("facebook.com") && /^\/messages(\/|$)/.test(location.pathname);
  }

  function findComposer() {
    const root = document.querySelector(MAIN_SEL) || document.body;
    const all = Array.from(root.querySelectorAll(COMPOSER_SEL));
    return all.find((el) => el.getClientRects().length > 0) || null;
  }

  /** Text hiện có trong ô soạn tin, đã chuẩn hoá khoảng trắng. */
  function composerText(el) {
    return String(el?.innerText ?? el?.textContent ?? "")
      .replace(/\s+/g, " ")
      .trim();
  }

  /* --------------------------- xác minh người nhận ------------------------- */

  /** Bỏ dấu tiếng Việt + hạ chữ thường để so tên không phân biệt hoa/thường. */
  function foldName(s) {
    return String(s || "")
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .replace(/đ/gi, "d")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, " ")
      .trim();
  }

  /**
   * Tên hội thoại đang mở, đọc từ tiêu đề trong cột phải của Messenger.
   * Trả "" nếu không đọc được — khi đó chỉ dựa vào kiểm tra URL.
   */
  function conversationTitle() {
    const root = document.querySelector(MAIN_SEL);
    if (!root) return "";
    // Messenger đặt tên người/nhóm trong thẻ heading ở đầu khung hội thoại.
    for (const sel of ['h2', 'h1', '[role="heading"]']) {
      const els = Array.from(root.querySelectorAll(sel));
      for (const el of els) {
        if (!el.getClientRects().length) continue;
        const t = String(el.textContent || "").replace(/\s+/g, " ").trim();
        if (t && t.length <= 120) return t;
      }
    }
    return "";
  }

  /**
   * Kiểm tra tab đang mở ĐÚNG hội thoại cần gửi, trước khi gõ bất cứ thứ gì.
   *
   * Vì sao cần: nếu link hồ sơ sai (người dùng đổi username, lead cũ thiếu
   * authorUrl…), Messenger sẽ hiện hộp thư hoặc một hội thoại khác. Không kiểm
   * tra thì tin nhắn rơi vào người không liên quan — không thể thu hồi.
   *
   * @returns {{ok:boolean, reason?:string, title?:string}}
   */
  function verifyRecipient({ expect = null, expectName = null } = {}) {
    const path = location.pathname;
    const title = conversationTitle();

    // 1) Đường dẫn phải trỏ tới đúng hội thoại (id số hoặc username).
    if (expect) {
      const want = String(expect).toLowerCase();
      const have = decodeURIComponent(path).toLowerCase();
      if (!have.includes(want)) {
        return {
          ok: false,
          reason: `đang mở "${path}" nhưng cần hội thoại "${expect}"`,
          title,
        };
      }
    } else if (!/^\/messages\/t\/[^/]+/.test(path)) {
      // Không có id để đối chiếu thì bắt buộc URL phải là một hội thoại cụ thể,
      // không được là /messages/ (danh sách) hay /messages/requests.
      return { ok: false, reason: `chưa mở hội thoại cụ thể (đang ở "${path}")`, title };
    }

    // 2) Nếu có tên khách và đọc được tiêu đề thì đối chiếu thêm cho chắc.
    if (expectName && title) {
      const a = foldName(expectName);
      const b = foldName(title);
      if (a && b && !b.includes(a) && !a.includes(b)) {
        return { ok: false, reason: `hội thoại đang mở là "${title}", không phải "${expectName}"`, title };
      }
    }

    return { ok: true, title };
  }

  function selectAllIn(el) {
    const sel = window.getSelection();
    if (!sel) return;
    const range = document.createRange();
    range.selectNodeContents(el);
    sel.removeAllRanges();
    sel.addRange(range);
  }

  /**
   * Gõ chữ vào contenteditable theo cách Lexical/Draft của Facebook hiểu được.
   * execCommand("insertText") phát sinh beforeinput đúng chuẩn; nếu trình duyệt
   * chặn thì chèn text node rồi tự phát beforeinput/input.
   */
  function typeInto(el, txt) {
    el.focus();
    selectAllIn(el);
    if (composerText(el)) {
      try {
        document.execCommand("delete", false, null);
      } catch {
        el.textContent = "";
      }
    }
    let ok = false;
    try {
      ok = document.execCommand("insertText", false, txt);
    } catch {
      ok = false;
    }
    if (!ok || composerText(el).length < Math.ceil(txt.length * 0.5)) {
      el.textContent = txt;
      selectAllIn(el);
      const sel = window.getSelection();
      if (sel && sel.rangeCount) sel.collapseToEnd();
      const ev = { bubbles: true, cancelable: true, inputType: "insertText", data: txt };
      try {
        el.dispatchEvent(new InputEvent("beforeinput", ev));
        el.dispatchEvent(new InputEvent("input", ev));
      } catch {
        el.dispatchEvent(new Event("input", { bubbles: true }));
      }
    }
    return composerText(el);
  }

  function pressEnter(el) {
    const base = {
      key: "Enter",
      code: "Enter",
      keyCode: 13,
      which: 13,
      bubbles: true,
      cancelable: true,
    };
    el.dispatchEvent(new KeyboardEvent("keydown", base));
    el.dispatchEvent(new KeyboardEvent("keypress", base));
    el.dispatchEvent(new KeyboardEvent("keyup", base));
  }

  /**
   * Gửi một tin nhắn. Yêu cầu tab hiện tại đang ở trang hội thoại Messenger.
   * Trả {ok, sent, typed} hoặc ném lỗi kèm lý do cụ thể.
   *
   * Bắt buộc kiểm người nhận TRƯỚC khi gõ: tin nhắn đã gửi là không thu hồi được,
   * nên thà báo lỗi còn hơn rơi vào hội thoại của người khác.
   */
  async function sendDm({ text, expect = null, expectName = null, timeoutMs = 20000 } = {}) {
    const txt = String(text || "").replace(/\s+/g, " ").trim();
    if (!txt) throw new Error("nội dung tin nhắn trống");
    if (!isMessenger()) {
      throw new Error("tab không phải trang Messenger — mở facebook.com/messages trước");
    }
    const el = await waitFor(findComposer, timeoutMs);
    if (!el) throw new Error("không thấy ô soạn tin (hội thoại chưa tải xong?)");

    const who = verifyRecipient({ expect, expectName });
    if (!who.ok) throw new Error(`không gửi vì ${who.reason}`);

    const typed = typeInto(el, txt);
    if (!typed) throw new Error("không gõ được nội dung vào ô soạn tin");

    pressEnter(el);

    // Messenger gửi xong thì ô soạn tin trống lại.
    const cleared = await waitFor(() => (composerText(el) === "" ? "cleared" : null), 12000);
    if (!cleared) {
      return {
        ok: false,
        sent: false,
        typed,
        error: "đã gõ nhưng chưa thấy ô soạn tin trống — kiểm tra tay trước khi chạy tiếp",
      };
    }
    return { ok: true, sent: true, typed, to: who.title || null };
  }

  /** Chỉ báo trạng thái tab Messenger hiện tại (không gửi gì). */
  function dmStatus({ expect = null, expectName = null } = {}) {
    return {
      isMessenger: isMessenger(),
      path: location.pathname,
      title: conversationTitle(),
      hasComposer: !!findComposer(),
      verify: verifyRecipient({ expect, expectName }),
    };
  }

  /**
   * Đọc danh sách tin nhắn hiển thị trong hội thoại Messenger đang mở (N1/N2 sync)
   * để đồng bộ về Hộp Chat Chung CitiLap Bridge (/api/extension/messenger-observe).
   */
  function observeMessengerThread({ maxMessages = 15 } = {}) {
    if (!isMessenger()) {
      return {
        ok: false,
        error: "Tab hiện tại không phải trang Messenger (facebook.com/messages/t/...)",
      };
    }
    const path = location.pathname;
    const mThread = path.match(/\/messages\/t\/([^/?#]+)/);
    const threadId = mThread ? decodeURIComponent(mThread[1]) : null;
    if (!threadId) {
      return {
        ok: false,
        error: `Chưa mở một hội thoại cụ thể (đang ở ${path})`,
      };
    }
    const title = conversationTitle() || threadId;
    const root = document.querySelector(MAIN_SEL) || document.body;
    const rows = Array.from(
      root.querySelectorAll('[role="row"], [data-scope="messages_table"], div[dir="auto"]')
    );
    const messages = [];
    const seen = new Set();

    for (const el of rows) {
      const txt = norm(el.innerText || el.textContent);
      if (!txt || txt.length < 2 || txt.length > 2000) continue;
      if (txt === title || /^(Enter|Aa|Gửi|Send|Đã xem|Seen)$/i.test(txt)) continue;
      const key = txt.slice(0, 160);
      if (seen.has(key)) continue;
      seen.add(key);

      // Phát hiện tin do chính tài khoản Sale gửi dựa trên ngữ cảnh hàng hoặc thuộc tính
      const rowContainer = el.closest('[role="row"]') || el.parentElement;
      const rowText = String(rowContainer?.innerText || "");
      const isOutgoing =
        /^(Bạn:|You:)/i.test(rowText.trim()) ||
        el.closest('[data-testid="outgoing_message"]') !== null;

      let hash = 0;
      for (let i = 0; i < key.length; i += 1) {
        hash = (hash * 31 + key.charCodeAt(i)) >>> 0;
      }
      const externalMsgId = `ext_m_${threadId}_${hash.toString(16)}`;
      messages.push({
        externalMsgId,
        text: txt,
        isOutgoing,
      });
    }

    const recent = messages.slice(-Math.max(1, maxMessages));
    return {
      ok: true,
      threadId,
      customerName: title,
      href: location.href,
      count: recent.length,
      messages: recent,
    };
  }

  /* ------------------------------ messaging ------------------------------- */

  // content.js chạy ở CÙNG isolated world và cũng nghe kênh này. Chỉ trả lời
  // message SCAN_*; trả `false` cho message khác để content.js xử lý (record /
  // fetch / page-info), tránh "unknown message" cướp phản hồi.
  const OWNED_MESSAGES = new Set([
    "SCAN_DETECT",
    "SCAN_HARVEST",
    "SCAN_COMMENTS",
    "SCAN_GROUPS",
    "SCAN_BUMP",
    "SCAN_PHONES",
    "SCAN_RELAY",
    "SEND_DM",
    "DM_STATUS",
    "OBSERVE_MESSENGER",
  ]);

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!OWNED_MESSAGES.has(msg?.type)) return false;
    (async () => {
      try {
        switch (msg.type) {
          case "SCAN_DETECT":
            return sendResponse({ ok: true, result: detect() });
          case "SCAN_HARVEST":
            return sendResponse({ ok: true, result: await harvest(msg.options || {}) });
          case "SCAN_COMMENTS":
            return sendResponse({ ok: true, result: await comments(msg.options || {}) });
          case "SCAN_GROUPS":
            return sendResponse({ ok: true, result: groups(msg.options || {}) });
          case "SCAN_BUMP":
            return sendResponse({ ok: true, result: await bump(msg.options || {}) });
          case "SCAN_PHONES": {
            const t = String(msg.text || "");
            return sendResponse({ ok: true, result: { phones: allPhones(t), intent: intentScore(t) } });
          }
          case "SCAN_RELAY": {
            try {
              const ping = await relay("PING", {}, 3000);
              const ops = await relay("OPS", {}, 4000);
              const tokens = await relay("TOKENS", {}, 4000).catch(() => null);
              return sendResponse({
                ok: true,
                result: {
                  ready: !!ping?.ready,
                  learned: ops?.length || 0,
                  ops: (ops || []).map((o) => ({
                    friendlyName: o.friendlyName,
                    docId: o.docId,
                    count: o.count,
                    at: o.at,
                  })),
                  hasDtsg: !!tokens?.dtsg,
                  userId: tokens?.userId || null,
                  parser: !!PARSER(),
                },
              });
            } catch (err) {
              return sendResponse({ ok: false, error: err.message });
            }
          }
          case "DM_STATUS":
            return sendResponse({ ok: true, result: dmStatus({ expect: msg.expect || null, expectName: msg.expectName || null }) });
          case "OBSERVE_MESSENGER":
            return sendResponse({ ok: true, result: observeMessengerThread(msg.options || {}) });
          case "SEND_DM": {
            try {
              const result = await sendDm({
                text: msg.text,
                expect: msg.expect || null,
                expectName: msg.expectName || null,
                timeoutMs: msg.timeoutMs || 20000,
              });
              return sendResponse({ ok: true, result });
            } catch (err) {
              return sendResponse({ ok: false, error: err.message });
            }
          }
          default:
            return false;
        }
      } catch (err) {
        sendResponse({ ok: false, error: err.message });
      }
    })();
    return true;
  });

  // Cho phép nội dung trang biết đã sẵn sàng (dùng khi debug).
  document.documentElement.setAttribute("data-revid-scan", "1");
})();

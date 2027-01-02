/* CitiLap Auto Web UI — Progressive Enhancement JS */

(function () {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  // Sale credentials stay in the selected row only while the admin is viewing them.
  if ($("#desk-team")) {
    let generation = 0;
    let timer;
    let active;
    function hideToken() {
      generation++;
      clearTimeout(timer);
      if (!active) return;
      const input = $('input[type="text"]', active);
      input.value = "";
      input.removeAttribute("value");
      ($("[data-token-panel]", active) || active).hidden = true;
      $('[role="status"]', active).textContent = "";
      const button = $('button[type="submit"]', active);
      if (button) button.hidden = false;
      active = null;
    }
    function showToken(root) {
      active = root;
      const button = $('button[type="submit"]', root);
      if (button) button.hidden = true;
      ($("[data-token-panel]", root) || root).hidden = false;
      timer = setTimeout(hideToken, 30000);
    }
    for (const root of $$("[data-reveal-token], [data-issued-token]")) {
      const input = $('input[type="text"]', root);
      const status = $('[role="status"]', root);
      $("[data-hide-token]", root).addEventListener("click", hideToken);
      $("[data-copy-token]", root).addEventListener("click", async () => {
        input.select();
        try {
          await navigator.clipboard.writeText(input.value);
          if (active === root) status.textContent = "Đã sao chép.";
        } catch {
          if (active === root) status.textContent = "Nhấn Ctrl+C để sao chép.";
        }
      });
      if (root.hasAttribute("data-issued-token")) {
        showToken(root);
        continue;
      }
      const button = $('button[type="submit"]', root);
      root.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        hideToken();
        const ticket = generation;
        button.disabled = true;
        status.textContent = "";
        try {
          const response = await fetch(root.action, {
            method: "POST", body: new FormData(root), cache: "no-store", mode: "same-origin",
            redirect: "error", headers: { Accept: "application/json" }
          });
          if (!response.ok) throw new Error();
          const result = await response.json();
          if (ticket !== generation || document.hidden) return;
          if (!result.token) throw new Error();
          input.value = result.token;
          status.textContent = "Tự ẩn sau 30 giây.";
          showToken(root);
        } catch {
          if (ticket === generation) status.textContent = "Không thể xem token. Kiểm tra phiên và quyền quản trị.";
        } finally {
          button.disabled = false;
        }
      });
      button.disabled = false;
    }
    window.addEventListener("pagehide", hideToken);
    document.addEventListener("visibilitychange", () => { if (document.hidden) hideToken(); });
  }

  // Javis OS-style instant Light / Dark theme toggle
  const themeBtn = $("#theme-toggle-btn");
  if (themeBtn) {
    const applyTheme = (theme) => {
      const isLight = theme === "light";
      document.documentElement.setAttribute("data-theme", isLight ? "light" : "studio-dark");
      const metaScheme = document.querySelector('meta[name="color-scheme"]');
      if (metaScheme) metaScheme.setAttribute("content", isLight ? "light" : "dark");
      themeBtn.setAttribute("aria-pressed", isLight ? "true" : "false");
      themeBtn.title = isLight
        ? "Đang dùng giao diện Sáng — bấm để chuyển sang Tối"
        : "Đang dùng giao diện Tối — bấm để chuyển sang Sáng";
    };
    const initial = document.documentElement.getAttribute("data-theme") || "studio-dark";
    applyTheme(initial);
    themeBtn.addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "studio-dark";
      const next = cur === "light" ? "studio-dark" : "light";
      try {
        localStorage.setItem("citilap.theme", next);
      } catch (_) {}
      applyTheme(next);
    });
  }

  const _vnInboxTimeFmt = typeof Intl !== "undefined" && typeof Intl.DateTimeFormat === "function"
    ? new Intl.DateTimeFormat("en-GB", {
      timeZone: "Asia/Bangkok",
      hour: "2-digit",
      minute: "2-digit",
      day: "2-digit",
      month: "2-digit",
      hourCycle: "h23",
    })
    : null;

  function formatInboxTimestampVn(raw) {
    if (!raw || typeof raw !== "string") return "";
    const trimmed = raw.trim();
    if (!trimmed) return "";
    const normalized = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(trimmed)
      ? `${trimmed.replace(" ", "T")}Z`
      : trimmed;
    const dt = new Date(normalized);
    if (Number.isNaN(dt.getTime())) return "";
    if (_vnInboxTimeFmt && typeof _vnInboxTimeFmt.formatToParts === "function") {
      const parts = Object.create(null);
      for (const p of _vnInboxTimeFmt.formatToParts(dt)) {
        if (p.type !== "literal") parts[p.type] = p.value;
      }
      if (parts.hour && parts.minute && parts.day && parts.month) {
        return `${parts.hour}:${parts.minute} ${parts.day}/${parts.month}`;
      }
    }
    const vn = new Date(dt.getTime() + 7 * 60 * 60 * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    return `${pad(vn.getUTCHours())}:${pad(vn.getUTCMinutes())} ${pad(vn.getUTCDate())}/${pad(vn.getUTCMonth() + 1)}`;
  }

  function isSafeAttachmentUrl(rawUrl) {
    const candidate = String(rawUrl || "").trim();
    if (!candidate || candidate.length > 2048 || /[\s<>"'`()[\]\\]/.test(candidate)) {
      return false;
    }
    if (
      !candidate.includes("..")
      && (
        /^\/api\/media\/(?:files\/[A-Za-z0-9_-]{1,64}|inbound\/[A-Za-z0-9_.-]+)$/.test(candidate)
        || /^\/api\/desk\/v1\/media\/[A-Za-z0-9_-]{1,64}\/bytes(?:\?variant=(?:thumb|original))?$/.test(candidate)
        || /^\/api\/desk\/v1\/media\/inbound\/inb_[0-9a-f]{16}\.(?:jpg|png|gif|webp)$/.test(candidate)
      )
    ) {
      return true;
    }
    let parsed;
    try {
      parsed = new URL(candidate);
    } catch (_) {
      return false;
    }
    if (parsed.protocol !== "https:") return false;
    if (parsed.username || parsed.password) return false;
    const host = (parsed.hostname || "").toLowerCase().replace(/\.+$/, "");
    if (
      !host
      || host === "localhost"
      || host === "localhost.localdomain"
      || host === "ip6-localhost"
      || host === "ip6-loopback"
      || host.endsWith(".localhost")
      || host.endsWith(".local")
      || host.endsWith(".internal")
      || host.endsWith(".lan")
      || host.endsWith(".home.arpa")
    ) {
      return false;
    }
    if (host.startsWith("[") || host.includes(":")) return false;
    const ipv4 = host.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
    if (ipv4) {
      const octets = ipv4.slice(1).map((n) => Number(n));
      if (octets.some((n) => n < 0 || n > 255)) return false;
      const [a, b] = octets;
      if (a === 0 || a === 10 || a === 127) return false;
      if (a === 100 && b >= 64 && b <= 127) return false;
      if (a === 169 && b === 254) return false;
      if (a === 172 && b >= 16 && b <= 31) return false;
      if (a === 192 && b === 168) return false;
      if (a >= 224) return false;
      return true;
    }
    return host.includes(".");
  }

  function formatInboxSnippetText(rawText, message = null) {
    let source = String(rawText || "").trim();
    if (source && ((source.startsWith("{") && source.endsWith("}")) || (source.startsWith("[") && source.endsWith("]")))) {
      try {
        const parsed = JSON.parse(source);
        if (parsed && typeof parsed === "object") source = "";
      } catch (_) {
        /* plain bracketed text */
      }
    }
    const clean = source
      .replace(/\[Ảnh đính kèm:\s*([^\]]+)\]\([^)\s]+\)/g, "📷 $1")
      .replace(/\[Video đính kèm(?::[^\]]*)?\]\([^)\s]+\)/g, "🎬 Video đính kèm")
      .replace(/\[Âm thanh đính kèm(?::[^\]]*)?\]\([^)\s]+\)/g, "🎵 Tin nhắn thoại")
      .replace(/\[Tệp đính kèm(?::\s*([^\]]+))?\]\([^)\s]+\)/g, (_, name) => (name ? `📎 ${name.trim()}` : "📎 Tệp đính kèm"))
      .replace(/\[Liên kết(?::\s*([^\]]+))?\]\([^)\s]+\)/g, (_, name) => (name ? `🔗 ${name.trim()}` : "🔗 Liên kết"))
      .replace(/\[Sticker(?::[^\]]*)?\]\([^)\s]+\)/gi, "😊 Sticker")
      .replace(/\[([^\]]+)\]\((?:\/api\/(?:media|desk\/v1\/media)\/[^)\s]+|https?:\/\/[^)\s]+)\)/g, "$1")
      .replace(/\*\*([^*]+)\*\*|__([^_]+)__|`([^`]+)`/g, (_, a, b, c) => a || b || c || "")
      .replace(/\s+/g, " ")
      .trim();
    if (clean) return clean.slice(0, 72);
    if (message && typeof message === "object") {
      if (message.recalled || message.is_recalled) return "Tin nhắn đã được thu hồi";
      const kind = String(message.content_kind || "").toUpperCase();
      if (kind === "IMAGE" || kind === "IMAGE_LIST" || kind === "PHOTO") return "📷 Ảnh đính kèm";
      if (kind === "VIDEO") return "🎬 Video đính kèm";
      if (kind === "AUDIO" || kind === "VOICE") return "🎵 Tin nhắn thoại";
      if (kind === "FILE") return "📎 Tệp đính kèm";
      if (kind === "STICKER") return "😊 Sticker";
      if (kind === "LINK") return "🔗 Liên kết";
      if (kind === "LOCATION") return "📍 Vị trí";
      if (kind === "CALL") return "📞 Cuộc gọi";
    }
    return "Chưa có tin nhắn...";
  }

  function formatBytesShort(rawBytes) {
    const n = Number(rawBytes);
    if (!Number.isFinite(n) || n <= 0) return "";
    if (n < 1024) return `${Math.round(n)} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  }

  function formatDurationShort(rawSec) {
    const n = Number(rawSec);
    if (!Number.isFinite(n) || n < 0) return "";
    const total = Math.round(n);
    const mins = Math.floor(total / 60);
    const secs = total % 60;
    return `${mins}:${String(secs).padStart(2, "0")}`;
  }

  function normalizeReplyTo(message, allMessages = []) {
    if (!message || typeof message !== "object") return null;
    const raw = message.reply_to !== undefined && message.reply_to !== null
      ? message.reply_to
      : (message.reply_to_id !== undefined && message.reply_to_id !== null ? message.reply_to_id : null);
    if (raw === null || raw === undefined || raw === "") return null;

    let id = "";
    let externalMsgId = "";
    let cliMsgId = "";
    let senderName = "";
    let contentText = "";
    let contentKind = "";
    let thumbnailUrl = "";
    let recalled = false;
    let previewOnly = false;

    if (typeof raw === "object" && !Array.isArray(raw)) {
      previewOnly = Boolean(raw.preview_only);
      id = previewOnly ? "" : (raw.id !== undefined && raw.id !== null ? String(raw.id).trim() : "");
      externalMsgId = previewOnly ? "" : (raw.external_msg_id !== undefined && raw.external_msg_id !== null ? String(raw.external_msg_id).trim() : "");
      cliMsgId = previewOnly ? "" : (raw.cli_msg_id !== undefined && raw.cli_msg_id !== null ? String(raw.cli_msg_id).trim() : "");
      senderName = typeof raw.sender_name === "string" ? raw.sender_name.trim() : "";
      contentText = typeof raw.content_text === "string" ? raw.content_text : "";
      contentKind = typeof raw.content_kind === "string" ? raw.content_kind.trim().toUpperCase() : "";
      recalled = Boolean(raw.recalled || raw.is_recalled || contentKind === "RECALLED");
      const rawThumb = typeof raw.thumbnail_url === "string" ? raw.thumbnail_url.trim() : "";
      if (!recalled && rawThumb && isSafeAttachmentUrl(rawThumb)) {
        thumbnailUrl = rawThumb;
      }
    } else if (typeof raw === "string" || typeof raw === "number") {
      const scalar = String(raw).trim();
      if (!scalar) return null;
      id = scalar;
      externalMsgId = scalar;
      cliMsgId = scalar;
    } else {
      return null;
    }

    let ambiguous = false;
    let matched = null;
    if (!previewOnly) {
      const candidates = Array.isArray(allMessages) ? allMessages : [];
      const byBridgeId = id
        ? candidates.filter((cand) => cand && typeof cand === "object" && cand.id !== undefined && cand.id !== null && String(cand.id).trim() === id)
        : [];
      let matchedList = byBridgeId;
      if (matchedList.length === 0) {
        matchedList = candidates.filter((cand) => {
          if (!cand || typeof cand !== "object") return false;
          const cext = cand.external_msg_id !== undefined && cand.external_msg_id !== null ? String(cand.external_msg_id).trim() : "";
          const ccli = cand.cli_msg_id !== undefined && cand.cli_msg_id !== null ? String(cand.cli_msg_id).trim() : "";
          if (externalMsgId && cext && cext === externalMsgId) return true;
          if (cliMsgId && ccli && ccli === cliMsgId) return true;
          if (externalMsgId && ccli && ccli === externalMsgId) return true;
          if (id && (cext === id || ccli === id)) return true;
          return false;
        });
      }
      ambiguous = matchedList.length > 1;
      matched = matchedList.length === 1 ? matchedList[0] : null;
    }

    if (matched) {
      if (matched.id) id = String(matched.id).trim();
      if (!externalMsgId && matched.external_msg_id) externalMsgId = String(matched.external_msg_id).trim();
      if (!cliMsgId && matched.cli_msg_id) cliMsgId = String(matched.cli_msg_id).trim();
      if (matched.sender_name && String(matched.sender_name).trim()) {
        senderName = String(matched.sender_name).trim();
      }
      if (matched.recalled || matched.is_recalled || String(matched.content_kind || "").toUpperCase() === "RECALLED") {
        recalled = true;
        thumbnailUrl = "";
      } else {
        if (typeof matched.content_text === "string" && matched.content_text.trim()) {
          contentText = matched.content_text;
        }
        if (!thumbnailUrl) {
          const mThumb = (matched.media_metadata && typeof matched.media_metadata.thumbnail_url === "string")
            ? matched.media_metadata.thumbnail_url
            : "";
          const firstImgAtt = Array.isArray(matched.attachments)
            ? matched.attachments.find((a) => a && typeof a === "object" && ["IMAGE", "IMAGE_LIST", "PHOTO", "STICKER"].includes(String(a.kind || "").toUpperCase()))
            : null;
          const candThumb = mThumb || (firstImgAtt ? (firstImgAtt.thumb_url || firstImgAtt.desk_url || firstImgAtt.url || "") : "");
          if (candThumb && isSafeAttachmentUrl(candThumb)) {
            thumbnailUrl = candThumb;
          }
        }
      }
      if (matched.content_kind) contentKind = String(matched.content_kind).trim().toUpperCase();
    }

    let excerpt = "";
    if (recalled) {
      excerpt = "Tin nhắn đã được thu hồi";
      thumbnailUrl = "";
    } else if (contentText && contentText.trim()) {
      excerpt = formatInboxSnippetText(contentText, { content_kind: contentKind });
    } else if (contentKind === "IMAGE" || contentKind === "IMAGE_LIST" || contentKind === "PHOTO") {
      excerpt = "📷 Ảnh đính kèm";
    } else if (contentKind === "VIDEO") {
      excerpt = "🎬 Video";
    } else if (contentKind === "AUDIO" || contentKind === "VOICE") {
      excerpt = "🎵 Tin nhắn thoại";
    } else if (contentKind === "FILE") {
      excerpt = "📎 Tệp đính kèm";
    } else if (contentKind === "STICKER") {
      excerpt = "😊 Sticker";
    } else if (contentKind === "LINK") {
      excerpt = "🔗 Liên kết";
    } else if (contentKind === "CALL") {
      excerpt = "📞 Cuộc gọi";
    } else {
      excerpt = "Tin nhắn gốc";
    }

    return {
      id: previewOnly ? "" : id,
      external_msg_id: previewOnly ? "" : externalMsgId,
      cli_msg_id: previewOnly ? "" : cliMsgId,
      sender_name: senderName || "Tin nhắn gốc",
      excerpt: excerpt.slice(0, 120),
      content_kind: contentKind || "TEXT",
      thumbnail_url: recalled ? "" : thumbnailUrl,
      recalled,
      ambiguous,
      preview_only: previewOnly,
      resolved_in_loaded: previewOnly ? false : Boolean(matched),
    };
  }

  function appendTextWithMentions(container, chunk, mentions) {
    if (!chunk) return;
    if (!Array.isArray(mentions) || mentions.length === 0) {
      container.appendChild(document.createTextNode(chunk));
      return;
    }
    const spans = [];
    for (const m of mentions) {
      if (!m || typeof m !== "object") continue;
      const uid = m.uid !== undefined && m.uid !== null ? String(m.uid).trim() : "";
      const pos = Number(m.pos);
      const len = Number(m.len);
      const display = typeof m.display_name === "string" ? m.display_name.trim() : "";
      if (display && chunk.includes("[SĐT đã ẩn]")) {
        const label = display.startsWith("@") ? display : "@" + display;
        const start = chunk.startsWith(label, pos) ? pos : chunk.indexOf(label);
        if (start >= 0) {
          spans.push({ start, end: start + label.length, uid });
          continue;
        }
      }
      if (Number.isInteger(pos) && Number.isInteger(len) && pos >= 0 && len > 0 && pos + len <= chunk.length) {
        spans.push({ start: pos, end: pos + len, uid });
      } else if (typeof m.display_name === "string" && m.display_name.trim()) {
        const needle = m.display_name.trim().startsWith("@") ? m.display_name.trim() : `@${m.display_name.trim()}`;
        const idx = chunk.indexOf(needle);
        if (idx >= 0) spans.push({ start: idx, end: idx + needle.length, uid });
      }
    }
    if (!spans.length) {
      container.appendChild(document.createTextNode(chunk));
      return;
    }
    spans.sort((a, b) => a.start - b.start || b.end - a.end);
    let cursor = 0;
    for (const sp of spans) {
      if (sp.start < cursor || sp.end <= sp.start) continue;
      if (sp.start > cursor) {
        container.appendChild(document.createTextNode(chunk.slice(cursor, sp.start)));
      }
      const spanEl = document.createElement("span");
      spanEl.className = "pk-mention";
      if (sp.uid) spanEl.setAttribute("data-mention-uid", sp.uid);
      spanEl.textContent = chunk.slice(sp.start, sp.end);
      container.appendChild(spanEl);
      cursor = sp.end;
    }
    if (cursor < chunk.length) {
      container.appendChild(document.createTextNode(chunk.slice(cursor)));
    }
  }

  const SAFE_BRIDGE_MEDIA_PATH_RE = /^\/api\/(?:media\/files\/[A-Za-z0-9_-]{1,64}|media\/inbound\/inb_[0-9a-f]{16}\.(?:jpg|jpeg|png|gif|webp)|desk\/v1\/media\/[A-Za-z0-9_-]{1,64}\/bytes|desk\/v1\/media\/inbound\/inb_[0-9a-f]{16}\.(?:jpg|jpeg|png|gif|webp))$/i;
  function resolveSafeSameOriginBridgeMediaUrl(rawUrl) {
    const s = String(rawUrl || "").trim();
    if (!s) return "";
    const baseOrigin = (typeof location !== "undefined" && location.origin && location.origin !== "null")
      ? location.origin
      : "https://local.invalid";
    try {
      const parsed = new URL(s, baseOrigin);
      if (parsed.origin !== baseOrigin) return "";
      if (parsed.username || parsed.password) return "";
      if (!SAFE_BRIDGE_MEDIA_PATH_RE.test(parsed.pathname)) return "";
      if (parsed.search) {
        if (!/\/bytes$/i.test(parsed.pathname)) return "";
        const keys = Array.from(parsed.searchParams.keys());
        if (keys.length !== 1 || keys[0] !== "variant") return "";
        const v = parsed.searchParams.get("variant");
        if (v !== "thumb" && v !== "original") return "";
      }
      if (parsed.hash) return "";
      return `${parsed.pathname}${parsed.search}`;
    } catch (_) {
      return "";
    }
  }

  function appendSafeMessageContent(container, rawContent, message = {}, options = {}) {
    const { onImageLoad = null, pendingImages = null } = options;
    const msgKind = String(message.content_kind || "").toUpperCase();
    if (message.recalled || message.is_recalled || msgKind === "RECALLED") {
      const recEl = document.createElement("span");
      recEl.className = "pk-msg-recalled-text";
      recEl.textContent = "Tin nhắn đã được thu hồi";
      container.appendChild(recEl);
      return;
    }

    const metaObj = (message.media_metadata && typeof message.media_metadata === "object" && !Array.isArray(message.media_metadata))
      ? message.media_metadata
      : {};
    let text = rawContent || "";
    // One indexed photo can have both a legacy Markdown URL and a cached Bridge asset.
    const photo = message.attachments?.length === 1 && message.attachments[0];
    if (metaObj.album_layout && message.content_kind === "IMAGE" && photo &&
        (photo.access_denied || [photo.url, photo.desk_url, photo.thumb_url].some(u => typeof u === "string" && isSafeAttachmentUrl(u))) &&
        /^\s*\[(?:Hình ảnh|Ảnh)\]\s*\[Ảnh đính kèm:[^\]]+\]\([^)\s]+\)\s*$/.test(text)) {
      text = "";
    }
    const seen = new Set(Array.from(text.matchAll(/\]\(([^)\s]+)\)/g), m => m[1]));
    const attachments = Array.isArray(message.attachments) ? message.attachments : [];
    const sortedAttachments = attachments.some((a) => a && typeof a === "object" && Number.isInteger(a.album_index))
      ? attachments
        .map((a, idx) => ({ a, idx }))
        .sort((x, y) => {
          const xi = Number.isInteger(x.a?.album_index) ? 0 : 1;
          const yi = Number.isInteger(y.a?.album_index) ? 0 : 1;
          if (xi !== yi) return xi - yi;
          const xv = Number.isInteger(x.a?.album_index) ? x.a.album_index : x.idx;
          const yv = Number.isInteger(y.a?.album_index) ? y.a.album_index : y.idx;
          return xv - yv || x.idx - y.idx;
        })
        .map((p) => p.a)
      : attachments;
    const urls = Array.isArray(message.media_urls) ? message.media_urls : [];
    const media = sortedAttachments.length ? sortedAttachments : urls.map(url => ({ url }));
    const msgMentions = Array.isArray(message.mentions) ? message.mentions : [];
    const richNonImageItems = [];
    let hasAccessDeniedAtt = false;

    const previews = new Map();
    for (const item of media) {
      if (!item || typeof item !== "object") continue;
      if (item.kind === "MEDIA_STATUS") {
        text += (text ? "\n" : "") + String(item.title || "Máy chủ chưa tải được ảnh.");
        continue;
      }
      if (item.access_denied) {
        hasAccessDeniedAtt = true;
        continue;
      }
      const kind = String(item.kind || item.type || message.content_kind || "").toUpperCase();
      const url = [item.url, item.desk_url, item.thumb_url].find(u => typeof u === "string" && isSafeAttachmentUrl(u));
      if (url && item.thumb_url && resolveSafeSameOriginBridgeMediaUrl(item.thumb_url).endsWith("?variant=thumb")) {
        previews.set(url, item.thumb_url);
      }
      if (kind === "CALL") {
        richNonImageItems.push({ kind: "CALL", item, url: url || "" });
        continue;
      }
      if (kind === "STICKER") {
        if (!url || !seen.has(url)) {
          if (url) seen.add(url);
          richNonImageItems.push({ kind: "STICKER", item, url: url || "" });
        }
        continue;
      }
      if (kind === "FILE" || kind === "DOCUMENT") {
        if (!url || !seen.has(url)) {
          if (url) seen.add(url);
          richNonImageItems.push({ kind: "FILE", item, url: url || "" });
        }
        continue;
      }
      if (kind === "AUDIO" || kind === "VOICE") {
        if (!url || !seen.has(url)) {
          if (url) seen.add(url);
          richNonImageItems.push({ kind: "AUDIO", item, url: url || "" });
        }
        continue;
      }
      if (kind === "VIDEO") {
        if (!url || !seen.has(url)) {
          if (url) seen.add(url);
          richNonImageItems.push({ kind: "VIDEO", item, url: url || "" });
        }
        continue;
      }
      if (kind === "LINK") {
        if (!url || !seen.has(url)) {
          if (url) seen.add(url);
          richNonImageItems.push({ kind: "LINK", item, url: url || "" });
        }
        continue;
      }
      if (!url || seen.has(url)) continue;
      seen.add(url);
      const attLabelName = String(item.file_name || item.name || item.title || "Ảnh").replace(/[\]\r\n]/g, "");
      const label = ["IMAGE", "IMAGE_LIST", "PHOTO", ""].includes(kind)
        ? `Ảnh đính kèm: ${attLabelName}`
        : "Tệp đính kèm";
      text += (text ? "\n" : "") + "[" + label + "](" + url + ")";
    }

    const callMetaObj = (message.call_metadata && typeof message.call_metadata === "object" && !Array.isArray(message.call_metadata))
      ? message.call_metadata
      : ((message.call && typeof message.call === "object" && !Array.isArray(message.call)) ? message.call : null);
    if (msgKind === "CALL" || callMetaObj) {
      const hasCallItem = richNonImageItems.some((r) => r.kind === "CALL");
      if (!hasCallItem) {
        richNonImageItems.unshift({ kind: "CALL", item: callMetaObj || {}, url: "" });
      }
    } else if (msgKind === "STICKER" && richNonImageItems.length === 0 && !seen.size) {
      richNonImageItems.push({ kind: "STICKER", item: {}, url: "" });
    }

    const attRegex = /\[(Ảnh đính kèm:\s*([^\]]+)|Video đính kèm|Âm thanh đính kèm|Liên kết(?::\s*([^\]]*))?|Tệp đính kèm(?::\s*([^\]]*))?)\]\(([^)\s]+)\)/g;
    let lastIdx = 0;
    let match;
    let activeGallery = null;
    let activeGalleryCount = 0;

    const flushGallery = () => {
      if (activeGallery) {
        const countCls = activeGalleryCount >= 4
          ? "is-multi is-count-4plus"
          : activeGalleryCount === 3
            ? "is-multi is-count-3"
            : activeGalleryCount === 2
              ? "is-multi is-count-2"
              : "is-single";
        activeGallery.className = `pk-msg-gallery ${countCls}`;
        activeGallery.setAttribute("data-album-count", String(activeGalleryCount));
        activeGallery = null;
        activeGalleryCount = 0;
      }
    };

    while ((match = attRegex.exec(text)) !== null) {
      if (match.index > lastIdx) {
        const chunk = text.slice(lastIdx, match.index);
        const fullLabelPreview = match[1];
        const imgAltPreview = match[2] ? match[2].trim() : "";
        const attUrlPreview = match[5];
        const nextIsSafeImg = Boolean(imgAltPreview) && isSafeAttachmentUrl(attUrlPreview) && Boolean(fullLabelPreview);
        if (activeGallery && nextIsSafeImg && /^\s*$/.test(chunk)) {
          // Consecutive images separated only by whitespace belong in the same album grid
        } else {
          flushGallery();
          appendTextWithMentions(container, chunk, lastIdx === 0 ? msgMentions : []);
        }
      }
      const fullLabel = match[1];
      const imgAlt = match[2] ? match[2].trim() : "";
      const linkSubName = match[3] ? match[3].trim() : "";
      const fileSubName = match[4] ? match[4].trim() : "";
      const attUrl = match[5];
      if (!isSafeAttachmentUrl(attUrl)) {
        flushGallery();
        container.appendChild(document.createTextNode(`[${fullLabel} (URL không an toàn đã bị chặn)]`));
      } else if (imgAlt) {
        if (!activeGallery) {
          activeGallery = document.createElement("div");
          activeGallery.className = "pk-msg-gallery is-single";
          activeGalleryCount = 0;
          container.appendChild(activeGallery);
        }
        const imgWrap = document.createElement("a");
        imgWrap.href = attUrl;
        imgWrap.target = "_blank";
        imgWrap.rel = "noopener noreferrer";
        imgWrap.className = "pk-msg-img-link";
        imgWrap.setAttribute("data-pk-lightbox-src", attUrl);
        imgWrap.setAttribute("data-pk-lightbox-alt", imgAlt);
        const imgSrc = previews.get(attUrl) || attUrl;
        const reuseKey = `${String(options?.convId ?? "")}|${String(message.id ?? "")}|${imgSrc}`;
        const reusedImg = options?.reusableImages?.get(reuseKey) || null;
        if (reusedImg) options.reusableImages.delete(reuseKey);
        const imgEl = reusedImg || document.createElement("img");
        if (!reusedImg) {
          imgEl.src = imgSrc;
          imgEl.alt = imgAlt;
          imgEl.width = 320;
          imgEl.height = 240;
          imgEl.loading = "lazy";
          imgEl.decoding = "async";
          imgEl.referrerPolicy = "no-referrer";
        } else {
          imgEl.alt = imgAlt;
          imgEl.hidden = false;
          imgEl.loading = "eager";
        }
        imgEl.setAttribute("data-pk-img-key", reuseKey);
        if (typeof onImageLoad === "function" && (!reusedImg || !imgEl.complete)) {
          pendingImages?.push(imgEl);
          imgEl.addEventListener("load", () => onImageLoad(imgEl));
        }
        if (!reusedImg) {
          imgEl.addEventListener("error", () => {
            imgEl.hidden = true;
            imgWrap.removeAttribute("data-pk-lightbox-src");
            imgWrap.className = "pk-broken-img-fallback";
            imgWrap.textContent = `📷 ${imgAlt} (ảnh gốc hết hạn — mở nguồn ↗)`;
          });
        }
        imgWrap.addEventListener("click", (ev) => {
          if (typeof window.__openInboxLightbox === "function" && imgWrap.getAttribute("data-pk-lightbox-src")) {
            ev.preventDefault();
            const ownerMsgId = imgWrap.closest?.(".pk-bubble")?.getAttribute("data-msg-id") || "";
            window.__openInboxLightbox(attUrl, imgAlt, ownerMsgId);
          }
        });
        imgWrap.appendChild(imgEl);
        activeGallery.appendChild(imgWrap);
        activeGalleryCount += 1;
      } else {
        flushGallery();
        if (fullLabel === "Video đính kèm") {
          const card = document.createElement("div");
          card.className = "pk-video-card";
          const player = document.createElement("video");
          player.controls = true;
          player.preload = "none";
          player.playsInline = true;
          player.className = "pk-media-player";
          player.src = attUrl;
          card.appendChild(player);
          const link = document.createElement("a");
          link.href = attUrl;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.className = "pk-att-link";
          link.textContent = "🎬 Mở video ↗";
          card.appendChild(link);
          container.appendChild(card);
        } else if (fullLabel === "Âm thanh đính kèm") {
          const card = document.createElement("div");
          card.className = "pk-voice-card";
          const badge = document.createElement("span");
          badge.className = "pk-voice-label";
          badge.textContent = "🎙 Tin nhắn thoại";
          const player = document.createElement("audio");
          player.controls = true;
          player.preload = "none";
          player.className = "pk-media-player";
          player.src = attUrl;
          const link = document.createElement("a");
          link.href = attUrl;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.className = "pk-att-link";
          link.textContent = "Mở tệp thoại ↗";
          card.append(badge, player, link);
          container.appendChild(card);
        } else if (fullLabel.startsWith("Liên kết")) {
          const card = document.createElement("div");
          card.className = "pk-link-card";
          const link = document.createElement("a");
          link.href = attUrl;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.className = "pk-att-link";
          link.textContent = `🔗 ${linkSubName || attUrl} ↗`;
          card.appendChild(link);
          container.appendChild(card);
        } else {
          const card = document.createElement("div");
          card.className = "pk-file-card";
          const nameEl = document.createElement("span");
          nameEl.className = "pk-file-name";
          nameEl.textContent = `📎 ${fileSubName || fullLabel}`;
          const fileLink = document.createElement("a");
          fileLink.href = attUrl;
          fileLink.target = "_blank";
          fileLink.rel = "noopener noreferrer";
          fileLink.className = "pk-att-link";
          fileLink.textContent = "Mở tệp ↗";
          card.append(nameEl, fileLink);
          const safeSavePath = resolveSafeSameOriginBridgeMediaUrl(attUrl);
          if (safeSavePath) {
            const saveBtn = document.createElement("button");
            saveBtn.type = "button";
            saveBtn.className = "pk-att-link pk-att-save-btn";
            saveBtn.setAttribute("data-pk-save-file-url", safeSavePath);
            saveBtn.setAttribute("data-pk-save-file-name", fileSubName || fullLabel);
            saveBtn.textContent = "Lưu tệp";
            saveBtn.title = "Tải và lưu tệp đính kèm an toàn";
            card.appendChild(saveBtn);
          }
          container.appendChild(card);
        }
      }
      lastIdx = attRegex.lastIndex;
    }
    flushGallery();
    if (lastIdx < text.length) {
      appendTextWithMentions(container, text.slice(lastIdx), lastIdx === 0 ? msgMentions : []);
    }

    for (const entry of richNonImageItems) {
      const { kind, item, url } = entry;
      if (kind === "STICKER") {
        const wrap = document.createElement("div");
        wrap.className = "pk-sticker-wrap";
        if (url && isSafeAttachmentUrl(url)) {
          const img = document.createElement("img");
          img.src = url;
          img.alt = String(item.title || item.file_name || item.name || "Sticker");
          img.className = "pk-msg-sticker";
          img.loading = "lazy";
          img.referrerPolicy = "no-referrer";
          img.addEventListener("error", () => {
            img.hidden = true;
            const fb = document.createElement("span");
            fb.className = "pk-sticker-chip";
            fb.textContent = "😊 Sticker";
            wrap.appendChild(fb);
          });
          wrap.appendChild(img);
        } else {
          const fb = document.createElement("span");
          fb.className = "pk-sticker-chip";
          fb.textContent = "😊 Sticker";
          wrap.appendChild(fb);
        }
        container.appendChild(wrap);
      } else if (kind === "CALL") {
        const card = document.createElement("div");
        card.className = "pk-call-card";
        const isVideo = Boolean(
          item.is_video
          || String(item.call_type || item.media_type || "").toLowerCase().includes("video")
        );
        const title = document.createElement("strong");
        title.className = "pk-call-title";
        title.textContent = isVideo ? "📹 Cuộc gọi video" : "📞 Cuộc gọi thoại";
        card.appendChild(title);
        const details = [];
        if (item.status_label || item.status) {
          details.push(String(item.status_label || item.status));
        }
        const rawCallDur = item.duration_seconds !== undefined ? item.duration_seconds
          : (item.duration_sec !== undefined ? item.duration_sec : item.duration);
        const dur = formatDurationShort(rawCallDur);
        if (dur) details.push(dur);
        if (details.length) {
          const sub = document.createElement("span");
          sub.className = "pk-call-meta";
          sub.textContent = details.join(" · ");
          card.appendChild(sub);
        }
        container.appendChild(card);
      } else if (kind === "VIDEO") {
        const card = document.createElement("div");
        card.className = "pk-video-card";
        if (url && isSafeAttachmentUrl(url)) {
          const player = document.createElement("video");
          player.controls = true;
          player.preload = "none";
          player.playsInline = true;
          player.className = "pk-media-player";
          player.src = url;
          const thumb = [item.thumb_url, metaObj.thumbnail_url].find((u) => typeof u === "string" && isSafeAttachmentUrl(u));
          if (thumb) {
            player.poster = thumb;
          }
          card.appendChild(player);
          const link = document.createElement("a");
          link.href = url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.className = "pk-att-link";
          link.textContent = `🎬 ${String(item.file_name || item.name || item.title || metaObj.file_name || "Mở video")} ↗`;
          card.appendChild(link);
        } else {
          const lbl = document.createElement("span");
          lbl.className = "pk-att-meta";
          lbl.textContent = `🎬 ${String(item.file_name || item.name || item.title || metaObj.file_name || "Video đính kèm")}`;
          card.appendChild(lbl);
        }
        container.appendChild(card);
      } else if (kind === "AUDIO") {
        const card = document.createElement("div");
        card.className = "pk-voice-card";
        const rawDur = item.duration_seconds !== undefined ? item.duration_seconds
          : (item.duration_sec !== undefined ? item.duration_sec
            : (item.duration !== undefined ? item.duration : metaObj.duration_seconds));
        const dur = formatDurationShort(rawDur);
        const badge = document.createElement("span");
        badge.className = "pk-voice-label";
        badge.textContent = dur ? `🎙 Tin nhắn thoại (${dur})` : "🎙 Tin nhắn thoại";
        card.appendChild(badge);
        if (url && isSafeAttachmentUrl(url)) {
          const player = document.createElement("audio");
          player.controls = true;
          player.preload = "none";
          player.className = "pk-media-player";
          player.src = url;
          card.appendChild(player);
          const link = document.createElement("a");
          link.href = url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.className = "pk-att-link";
          link.textContent = "Mở tệp thoại ↗";
          card.appendChild(link);
        }
        container.appendChild(card);
      } else if (kind === "LINK") {
        const card = document.createElement("div");
        card.className = "pk-link-card";
        const label = String(item.title || item.name || item.file_name || url || "Liên kết");
        if (url && isSafeAttachmentUrl(url)) {
          const link = document.createElement("a");
          link.href = url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.className = "pk-att-link";
          link.textContent = `🔗 ${label} ↗`;
          card.appendChild(link);
        } else {
          const span = document.createElement("span");
          span.textContent = `🔗 ${label}`;
          card.appendChild(span);
        }
        container.appendChild(card);
      } else if (kind === "FILE") {
        const card = document.createElement("div");
        card.className = "pk-file-card";
        const rawSize = item.size_bytes !== undefined ? item.size_bytes
          : (item.size !== undefined ? item.size : metaObj.size_bytes);
        const sizeLabel = formatBytesShort(rawSize);
        const fileName = String(item.file_name || item.name || item.title || metaObj.file_name || "Tệp đính kèm");
        const nameEl = document.createElement("span");
        nameEl.className = "pk-file-name";
        nameEl.textContent = `📎 ${fileName}${sizeLabel ? ` (${sizeLabel})` : ""}`;
        card.appendChild(nameEl);
        if (url && isSafeAttachmentUrl(url)) {
          const link = document.createElement("a");
          link.href = url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.className = "pk-att-link";
          link.textContent = "Mở tệp ↗";
          card.appendChild(link);
          const safeSavePath = resolveSafeSameOriginBridgeMediaUrl(url);
          if (safeSavePath) {
            const saveBtn = document.createElement("button");
            saveBtn.type = "button";
            saveBtn.className = "pk-att-link pk-att-save-btn";
            saveBtn.setAttribute("data-pk-save-file-url", safeSavePath);
            saveBtn.setAttribute("data-pk-save-file-name", fileName);
            saveBtn.textContent = "Lưu tệp";
            saveBtn.title = "Tải và lưu tệp đính kèm an toàn";
            card.appendChild(saveBtn);
          }
        }
        container.appendChild(card);
      }
    }

    if (hasAccessDeniedAtt && !text.includes("giới hạn") && !text.includes("quyền")) {
      const deniedEl = document.createElement("div");
      deniedEl.className = "pk-att-denied";
      deniedEl.textContent = "🔒 Tệp đính kèm bị giới hạn quyền xem";
      container.appendChild(deniedEl);
    }
  }

  function reconcileDeliveryUpdates(existing, updates) {
    const patches = Array.isArray(updates) ? Object.fromEntries(updates.map(u => [u.id, u])) : updates;
    if (!patches || !Object.keys(patches).length) return existing;
    return existing.map(m => {
      const patch = patches[m.id];
      if (!patch || (m.delivery_status === patch.delivery_status && m.delivery_error === patch.delivery_error)) return m;
      return {...m, delivery_status: patch.delivery_status, delivery_error: patch.delivery_error};
    });
  }

  function mergeSingleMessageRecord(prev, next) {
    if (!prev || typeof prev !== "object") return next;
    if (!next || typeof next !== "object") return prev;
    const prevRecalled = Boolean(prev.is_recalled || prev.recalled || String(prev.content_kind || "").toUpperCase() === "RECALLED");
    const nextRecalled = Boolean(next.is_recalled || next.recalled || String(next.content_kind || "").toUpperCase() === "RECALLED");
    const prevEdited = Boolean(prev.is_edited || prev.edited);
    const nextEdited = Boolean(next.is_edited || next.edited);
    const merged = { ...prev, ...next };
    // Preserve non-empty sender identity across partial refresh / late updates
    if ((!next.sender_name || !String(next.sender_name).trim()) && prev.sender_name && String(prev.sender_name).trim()) {
      merged.sender_name = prev.sender_name;
    }
    if ((!next.sender_id || !String(next.sender_id).trim()) && prev.sender_id && String(prev.sender_id).trim()) {
      merged.sender_id = prev.sender_id;
    }
    // Recall is monotonic: an older/stale packet must never revive a recalled message.
    if (prevRecalled || nextRecalled) {
      merged.is_recalled = true;
      merged.recalled = true;
      merged.can_quote = false;
      merged.can_react = false;
      merged.reactions = [];
      merged.reaction_action = null;
      merged.content_text = "";
      merged.caption_text = "";
      merged.attachments = [];
      merged.media_urls = [];
      merged.call_metadata = null;
      merged.reply_to = null;
      merged.mentions = [];
      return merged;
    }
    // Preserve newer edited text against stale unedited packets.
    if (prevEdited && !nextEdited && prev.content_text && String(prev.content_text).trim()) {
      merged.content_text = prev.content_text;
      merged.is_edited = true;
    }
    // Prefer resolved object reply_to (!preview_only) over preview_only or scalar/missing.
    const prevReplyObj = prev.reply_to && typeof prev.reply_to === "object" && !Array.isArray(prev.reply_to);
    const nextReplyObj = next.reply_to && typeof next.reply_to === "object" && !Array.isArray(next.reply_to);
    const prevIsPreview = Boolean(prevReplyObj && prev.reply_to.preview_only);
    const nextIsPreview = Boolean(nextReplyObj && next.reply_to.preview_only);
    const prevIsResolved = Boolean(prevReplyObj && !prevIsPreview);
    const nextIsResolved = Boolean(nextReplyObj && !nextIsPreview);
    if (nextIsResolved) {
      merged.reply_to = next.reply_to;
    } else if (prevIsResolved) {
      merged.reply_to = prev.reply_to;
    } else if (!nextReplyObj && prevReplyObj) {
      merged.reply_to = prev.reply_to;
    } else if (!next.reply_to && prev.reply_to) {
      merged.reply_to = prev.reply_to;
    }
    if ((!Array.isArray(next.attachments) || next.attachments.length === 0) && Array.isArray(prev.attachments) && prev.attachments.length > 0) {
      merged.attachments = prev.attachments;
    }
    if ((!Array.isArray(next.media_urls) || next.media_urls.length === 0) && Array.isArray(prev.media_urls) && prev.media_urls.length > 0) {
      merged.media_urls = prev.media_urls;
    }
    if ((!Array.isArray(next.mentions) || next.mentions.length === 0) && Array.isArray(prev.mentions) && prev.mentions.length > 0) {
      merged.mentions = prev.mentions;
    }
    if (!next.call_metadata && prev.call_metadata) {
      merged.call_metadata = prev.call_metadata;
    }
    return merged;
  }

  function mergeMessagesById(existing, incoming, mode) {
    const rows = new Map();
    const add = (messages, incomingWins) => {
      for (const m of messages) {
        if (!m || typeof m !== "object") continue;
        const key = m.id || m;
        if (rows.has(key)) {
          const prev = rows.get(key);
          rows.set(key, incomingWins ? mergeSingleMessageRecord(prev, m) : mergeSingleMessageRecord(m, prev));
        } else {
          rows.set(key, m);
        }
      }
    };
    if (mode === "prepend") add(incoming, true);
    if (mode !== "replace") add(existing, mode === "prepend");
    if (mode !== "prepend") add(incoming, true);
    const merged = [...rows.values()];
    // Server emits UTC ISO with microseconds. Date.parse loses sub-millisecond ties.
    if (mode === "poll") merged.sort((a, b) => {
      if (!a.created_at || !b.created_at) return 0;
      if (a.created_at !== b.created_at) return a.created_at < b.created_at ? -1 : 1;
      return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
    });
    return merged;
  }

  /* ==================== Toast & ARIA Live Notifications ==================== */
  function showToast(message) {
    const live = $("#sr-live-region");
    if (live) live.textContent = message;
    if (typeof document.ariaNotify === "function") {
      try {
        document.ariaNotify(message);
      } catch (_) {
        /* fallback already updated live region */
      }
    }
    const toast = $("#app-toast");
    const txt = $("#app-toast-text");
    if (!toast || !txt) return;
    txt.textContent = message;
    if (typeof toast.showPopover === "function") {
      try {
        toast.showPopover();
      } catch (_) {
        toast.hidden = false;
      }
    } else {
      toast.hidden = false;
    }
  }

  /* ==================== Native Modal Dialog Helpers ==================== */
  for (const trigger of $$("[data-open-dialog]")) {
    trigger.addEventListener("click", () => {
      const id = trigger.getAttribute("data-open-dialog");
      const dialog = id ? document.getElementById(id) : null;
      if (dialog && typeof dialog.showModal === "function") {
        dialog.showModal();
      }
    });
  }

  for (const dialog of $$("dialog")) {
    dialog.addEventListener("close", () => {
      dialog.returnValue = "";
    });
  }

  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const isOutside = (e, dialog) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    for (const dialog of $$('dialog[closedby="any"]')) {
      let pressedOutside = false;
      dialog.addEventListener("pointerdown", (e) => {
        pressedOutside = isOutside(e, dialog);
      });
      dialog.addEventListener("pointerup", (e) => {
        if (pressedOutside && isOutside(e, dialog)) dialog.close();
      });
    }
  }

  /* ==================== Mobile Sidebar Toggle ==================== */
  const menuBtn = $("#mobile-menu-btn");
  const sidebar = $("#app-sidebar");
  if (menuBtn && sidebar) {
    menuBtn.addEventListener("click", () => {
      const open = sidebar.classList.toggle("is-open");
      menuBtn.setAttribute("aria-expanded", String(open));
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && sidebar.classList.contains("is-open")) {
        sidebar.classList.remove("is-open");
        menuBtn.setAttribute("aria-expanded", "false");
        menuBtn.focus();
      }
    });
  }

  /* ==================== Login Show/Hide Password Toggle ==================== */
  const togglePwBtn = $("#toggle-password-btn");
  const pwInput = $("#password");
  if (togglePwBtn && pwInput) {
    togglePwBtn.addEventListener("click", () => {
      const showing = pwInput.type === "text";
      pwInput.type = showing ? "password" : "text";
      togglePwBtn.textContent = showing ? "Hiện" : "Ẩn";
      togglePwBtn.setAttribute("aria-pressed", String(!showing));
    });
  }

  /* ==================== Publish Page: Search-First Product Picker & Target Sync ==================== */
  const skuPickerRoot = $("#sku-picker-root");
  const skuHiddenInput = $("#skus-csv-input");
  const skuCountEl = $("#sku-selected-count");
  if (skuPickerRoot && skuHiddenInput) {
    const skuSearchInput = $("#sku-search-input");
    const skuBrandFilter = $("#sku-brand-filter");
    const skuPriceFilter = $("#sku-price-filter");
    const skuClearBtn = $("#sku-clear-filter-btn");
    const skuStatusEl = $("#sku-search-status");
    const skuResultsGrid = $("#sku-results-grid");
    const skuSelectedTray = $("#sku-selected-tray");
    const skuLoadMoreWrap = $("#sku-load-more-wrap");
    const skuLoadMoreBtn = $("#sku-load-more-btn");
    const catalogDataEl = $("#catalog-items-data");
    const publishForm = $("#publish-create-form");

    let catalogItems = [];
    try {
      catalogItems = catalogDataEl ? JSON.parse(catalogDataEl.textContent || "[]") : [];
    } catch (_) {
      catalogItems = [];
    }
    const itemsBySku = new Map(catalogItems.map((it) => [String(it.sku), it]));
    const selectedSkus = new Set();
    let visibleLimit = 8;
    const MAX_PICK = 3;

    const formatVnd = (amount) => {
      if (amount === null || amount === undefined || Number.isNaN(Number(amount))) return "—";
      return `${Math.round(Number(amount)).toLocaleString("vi-VN")}đ`;
    };

    const syncSelectedUi = () => {
      const arr = Array.from(selectedSkus);
      skuHiddenInput.value = arr.join(",");
      skuHiddenInput.dispatchEvent(new Event("change"));
      if (skuCountEl) {
        skuCountEl.textContent = `Đã chọn ${arr.length} máy`;
        skuCountEl.className = `badge ${arr.length > 0 ? "badge-ok" : "badge-info"}`;
      }
      if (!skuSelectedTray) return;
      skuSelectedTray.replaceChildren();
      if (arr.length === 0) {
        skuSelectedTray.hidden = true;
        return;
      }
      skuSelectedTray.hidden = false;
      const heading = document.createElement("div");
      heading.className = "selected-sku-tray-title";
      heading.textContent = `Máy đưa vào bài đăng (${arr.length}/${MAX_PICK}):`;
      skuSelectedTray.appendChild(heading);

      const chipsWrap = document.createElement("div");
      chipsWrap.className = "selected-sku-chips";
      for (const sku of arr) {
        const it = itemsBySku.get(sku);
        const chip = document.createElement("div");
        chip.className = "selected-sku-chip";

        const info = document.createElement("span");
        info.textContent = it
          ? `${it.model_name} · ${formatVnd(it.price_vnd)} (${sku})`
          : sku;

        const rmBtn = document.createElement("button");
        rmBtn.type = "button";
        rmBtn.className = "btn btn-sm";
        rmBtn.textContent = "Bỏ";
        rmBtn.setAttribute("aria-label", `Bỏ chọn ${it ? it.model_name : sku}`);
        rmBtn.addEventListener("click", () => {
          selectedSkus.delete(sku);
          syncSelectedUi();
          renderFilteredResults();
        });

        chip.appendChild(info);
        chip.appendChild(rmBtn);
        chipsWrap.appendChild(chip);
      }
      skuSelectedTray.appendChild(chipsWrap);
    };

    const recommendGoldenBtn = $("#pub-recommend-golden-btn");
    if (recommendGoldenBtn) {
      recommendGoldenBtn.addEventListener("click", async () => {
        recommendGoldenBtn.disabled = true;
        try {
          const res = await fetch("/api/publish-plans/recommend-skus?limit=3", {
            headers: { Accept: "application/json" },
            cache: "no-store",
          });
          const data = await res.json();
          if (res.ok && data && data.ok && Array.isArray(data.recommended_skus)) {
            selectedSkus.clear();
            for (const r of data.recommended_skus.slice(0, MAX_PICK)) {
              if (r && r.sku) selectedSkus.add(String(r.sku));
            }
            syncSelectedUi();
            renderFilteredResults();
            if (Array.isArray(data.media_assets) && typeof window.__attachMediaToPublish === "function") {
              for (const ma of data.media_assets) {
                window.__attachMediaToPublish(ma);
              }
            }
            showToast(`Đã chọn ${selectedSkus.size} máy ưu tiên đẩy Giờ Vàng & dựng sẵn bản xem trước!`);
          } else {
            showToast((data && data.error) || "Chưa có gợi ý máy phù hợp.");
          }
        } catch (_) {
          showToast("Không thể tải gợi ý máy Giờ Vàng.");
        } finally {
          recommendGoldenBtn.disabled = false;
        }
      });
    }

    const toggleSkuSelection = (sku) => {
      if (selectedSkus.has(sku)) {
        selectedSkus.delete(sku);
      } else {
        if (selectedSkus.size >= MAX_PICK) {
          showToast(`Chỉ nên chọn tối đa ${MAX_PICK} máy mỗi bài để bài đăng gọn đẹp.`);
          return false;
        }
        selectedSkus.add(sku);
      }
      syncSelectedUi();
      return true;
    };

    const getFilteredItems = () => {
      const q = (skuSearchInput ? skuSearchInput.value : "").trim().toLowerCase();
      const tokens = q ? q.split(/\s+/).filter(Boolean) : [];
      const brand = (skuBrandFilter ? skuBrandFilter.value : "").trim().toLowerCase();
      const priceRange = (skuPriceFilter ? skuPriceFilter.value : "").trim();
      const hasAnyFilter = Boolean(tokens.length || brand || priceRange);
      if (!hasAnyFilter) {
        return { hasAnyFilter: false, matches: [] };
      }

      const matches = catalogItems.filter((it) => {
        if (brand && String(it.brand || "").toLowerCase() !== brand) return false;
        const p = Number(it.price_vnd || 0);
        if (priceRange === "under_10" && p >= 10000000) return false;
        if (priceRange === "10_15" && (p < 10000000 || p > 15000000)) return false;
        if (priceRange === "15_20" && (p <= 15000000 || p > 20000000)) return false;
        if (priceRange === "over_20" && p <= 20000000) return false;
        if (tokens.length) {
          const hay = `${it.model_name || ""} ${it.sku || ""} ${it.specs_summary || ""} ${it.battery_test || ""} ${it.brand || ""} ${p}`.toLowerCase();
          if (!tokens.every((tok) => hay.includes(tok))) return false;
        }
        return true;
      });
      return { hasAnyFilter: true, matches };
    };

    const renderFilteredResults = () => {
      const { hasAnyFilter, matches } = getFilteredItems();
      if (skuClearBtn) skuClearBtn.hidden = !hasAnyFilter;

      if (!hasAnyFilter) {
        if (skuResultsGrid) {
          skuResultsGrid.replaceChildren();
          skuResultsGrid.hidden = true;
        }
        if (skuLoadMoreWrap) skuLoadMoreWrap.hidden = true;
        if (skuStatusEl) {
          skuStatusEl.textContent = `Nhập từ khóa hoặc chọn Hãng / Tầm giá ở trên để tìm trong ${catalogItems.length} mẫu laptop đang sẵn hàng.`;
        }
        return;
      }

      if (skuResultsGrid) {
        skuResultsGrid.replaceChildren();
        const slice = matches.slice(0, visibleLimit);
        for (const it of slice) {
          const skuStr = String(it.sku);
          const lbl = document.createElement("label");
          lbl.className = "sku-option";
          lbl.setAttribute("data-sku-option", "");
          lbl.setAttribute(
            "data-sku-search",
            `${it.model_name || ""} ${skuStr} ${it.specs_summary || ""} ${it.price_vnd || ""}`.toLowerCase()
          );

          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.setAttribute("data-sku-checkbox", "");
          cb.value = skuStr;
          cb.checked = selectedSkus.has(skuStr);
          cb.addEventListener("change", () => {
            const changed = toggleSkuSelection(skuStr);
            if (!changed) cb.checked = selectedSkus.has(skuStr);
          });

          const body = document.createElement("div");
          const title = document.createElement("div");
          title.style.fontWeight = "700";
          title.style.fontSize = "13px";
          title.textContent = it.model_name || skuStr;

          const specs = document.createElement("div");
          specs.style.fontSize = "12px";
          specs.style.color = "var(--muted)";
          specs.textContent = it.specs_summary || "";

          const meta = document.createElement("div");
          meta.style.fontSize = "12px";
          meta.style.marginTop = "4px";
          const priceStrong = document.createElement("strong");
          priceStrong.style.color = "var(--ok-text)";
          priceStrong.textContent = formatVnd(it.price_vnd);
          meta.appendChild(priceStrong);
          meta.appendChild(document.createTextNode(` · ${it.battery_test || "Chưa đo pin"} · `));
          const skuCode = document.createElement("code");
          skuCode.textContent = skuStr;
          meta.appendChild(skuCode);
          if (it.has_real_photo) {
            meta.appendChild(document.createTextNode(" · "));
            const photoTag = document.createElement("span");
            photoTag.className = "badge badge-ok";
            photoTag.style.fontSize = "10px";
            photoTag.style.padding = "1px 5px";
            photoTag.textContent = "📷 Có ảnh thật";
            meta.appendChild(photoTag);
          }

          body.appendChild(title);
          body.appendChild(specs);
          body.appendChild(meta);
          lbl.appendChild(cb);
          lbl.appendChild(body);
          skuResultsGrid.appendChild(lbl);
        }
        skuResultsGrid.hidden = slice.length === 0;
      }

      if (skuLoadMoreWrap) {
        skuLoadMoreWrap.hidden = matches.length <= visibleLimit;
      }
      if (skuStatusEl) {
        if (matches.length === 0) {
          skuStatusEl.textContent = "Không tìm thấy mẫu máy nào khớp bộ lọc. Hãy thử từ khóa ngắn hơn hoặc bỏ bớt điều kiện lọc.";
        } else {
          const shown = Math.min(matches.length, visibleLimit);
          skuStatusEl.textContent = `Tìm thấy ${matches.length} máy khớp bộ lọc (đang hiện ${shown} máy). Tick chọn tối đa ${MAX_PICK} máy để đưa vào bài đăng.`;
        }
      }
    };

    const resetAndRender = () => {
      visibleLimit = 8;
      renderFilteredResults();
    };

    if (skuSearchInput) skuSearchInput.addEventListener("input", resetAndRender);
    if (skuBrandFilter) skuBrandFilter.addEventListener("change", resetAndRender);
    if (skuPriceFilter) skuPriceFilter.addEventListener("change", resetAndRender);
    if (skuClearBtn) {
      skuClearBtn.addEventListener("click", () => {
        if (skuSearchInput) skuSearchInput.value = "";
        if (skuBrandFilter) skuBrandFilter.value = "";
        if (skuPriceFilter) skuPriceFilter.value = "";
        resetAndRender();
        if (skuSearchInput) skuSearchInput.focus();
      });
    }
    if (skuLoadMoreBtn) {
      skuLoadMoreBtn.addEventListener("click", () => {
        visibleLimit += 8;
        renderFilteredResults();
      });
    }

    for (const qBtn of $$("[data-sku-quick-price]")) {
      qBtn.addEventListener("click", () => {
        if (skuPriceFilter) skuPriceFilter.value = qBtn.getAttribute("data-sku-quick-price") || "";
        if (skuBrandFilter) skuBrandFilter.value = "";
        if (skuSearchInput) skuSearchInput.value = "";
        resetAndRender();
      });
    }
    for (const bBtn of $$("[data-sku-quick-brand]")) {
      bBtn.addEventListener("click", () => {
        if (skuBrandFilter) skuBrandFilter.value = bBtn.getAttribute("data-sku-quick-brand") || "";
        if (skuPriceFilter) skuPriceFilter.value = "";
        if (skuSearchInput) skuSearchInput.value = "";
        resetAndRender();
      });
    }
    for (const tBtn of $$("[data-sku-quick-q]")) {
      tBtn.addEventListener("click", () => {
        if (skuSearchInput) skuSearchInput.value = tBtn.getAttribute("data-sku-quick-q") || "";
        if (skuBrandFilter) skuBrandFilter.value = "";
        if (skuPriceFilter) skuPriceFilter.value = "";
        resetAndRender();
      });
    }

    if (publishForm) {
      publishForm.addEventListener("submit", (e) => {
        if (selectedSkus.size === 0) {
          e.preventDefault();
          showToast("Hãy tìm và tick chọn ít nhất 1 mẫu máy còn hàng trước khi tạo bài.");
          if (skuSearchInput) skuSearchInput.focus();
          return;
        }
        const batchInp = $("#pub-batch-targets-input");
        const activeModeBtn = $(".pub-target-mode-btn.is-active");
        const isBatchMode = activeModeBtn && activeModeBtn.getAttribute("data-pub-target-mode") === "batch";
        if (isBatchMode && batchInp && !batchInp.value.trim()) {
          e.preventDefault();
          showToast("Hãy chọn ít nhất 1 Group hoặc Fanpage để đăng hàng loạt.");
        }
      });
    }

    /* Smart sync between Nơi đăng (GROUP/PAGE), Group/Fanpage đích & Tài khoản phụ trách + Batch Multi-Target */
    const targetTypeSel = $("#pub-target-type");
    const targetIdSel = $("#pub-target-id");
    const accountSel = $("#pub-account");
    const readinessHint = $("#publish-readiness-hint");
    const readinessDataEl = $("#publish-account-readiness-data");
    const batchTargetsInp = $("#pub-batch-targets-input");
    const singleTargetPanel = $("#pub-single-target-panel");
    const batchTargetPanel = $("#pub-batch-target-panel");
    const batchCountBadge = $("#pub-batch-count-badge");
    const batchCheckboxes = $$("[data-pub-batch-item]");
    const targetModeBtns = $$("[data-pub-target-mode]");
    const submitNowBtn = $("#pub-submit-now-btn");
    const submitQueueBtn = $("#pub-submit-queue-btn");
    const mockupAuthorEl = $("#pub-mockup-author");
    const mockupAvatarEl = $("#pub-mockup-avatar");
    const mockupTargetEl = $("#pub-mockup-target");

    let publishTargetMode = "single";
    let readinessMap = {};
    try {
      readinessMap = readinessDataEl ? JSON.parse(readinessDataEl.textContent || "{}") : {};
    } catch (_) {
      readinessMap = {};
    }

    const syncMockupHeader = () => {
      if (publishTargetMode === "batch") {
        const checkedCount = batchCheckboxes.filter((cb) => cb.checked).length;
        if (mockupAuthorEl) mockupAuthorEl.textContent = "Đa Nick Sale / Fanpage";
        if (mockupAvatarEl) mockupAvatarEl.textContent = "C";
        if (mockupTargetEl) {
          mockupTargetEl.textContent = checkedCount > 0
            ? `Chiến dịch hàng loạt (${checkedCount} Group/Page)`
            : "Chọn các Group/Page cần đăng hàng loạt";
        }
        return;
      }
      const accOpt = accountSel && accountSel.options[accountSel.selectedIndex];
      const tgtOpt = targetIdSel && targetIdSel.options[targetIdSel.selectedIndex];
      const accLabel = accOpt ? accOpt.textContent.replace(/\s*\([^)]*\)\s*$/, "").trim() : "Sale CitiLap";
      const tgtLabel = tgtOpt ? tgtOpt.textContent.replace(/\s*\([^)]*\)\s*$/, "").trim() : "Đích đăng";
      if (mockupAuthorEl) mockupAuthorEl.textContent = accLabel || "Sale CitiLap";
      if (mockupAvatarEl) mockupAvatarEl.textContent = (accLabel || "C").slice(0, 1).toUpperCase();
      if (mockupTargetEl) mockupTargetEl.textContent = tgtLabel || "Chọn đích đăng";
    };

    const syncBatchTargetsState = () => {
      const selectedSpecs = [];
      for (const cb of batchCheckboxes) {
        if (!cb.checked || cb.disabled) continue;
        const kind = cb.getAttribute("data-batch-kind") || "GROUP";
        const tid = cb.getAttribute("data-batch-target-id") || "";
        const acc = cb.getAttribute("data-batch-account") || "acc_sale_1";
        if (tid) selectedSpecs.push(`${kind}:${tid}:${acc}`);
      }
      if (batchTargetsInp) {
        batchTargetsInp.value = publishTargetMode === "batch" ? selectedSpecs.join(",") : "";
      }
      if (batchCountBadge) {
        batchCountBadge.textContent = `Đã chọn ${selectedSpecs.length} đích`;
        batchCountBadge.className = `badge ${selectedSpecs.length > 0 ? "badge-ok" : "badge-info"}`;
      }
      if (submitNowBtn) {
        submitNowBtn.textContent = publishTargetMode === "batch" && selectedSpecs.length > 0
          ? `🚀 Tạo & Đăng ngay (${selectedSpecs.length} đích)`
          : "🚀 Tạo bài & Đăng ngay lên Facebook";
      }
      if (submitQueueBtn) {
        submitQueueBtn.textContent = publishTargetMode === "batch" && selectedSpecs.length > 0
          ? `📥 Tạo vào hàng đợi (${selectedSpecs.length} đích)`
          : "📥 Chỉ tạo bài & Đưa vào hàng đợi";
      }
      syncMockupHeader();
    };

    for (const mb of targetModeBtns) {
      mb.addEventListener("click", () => {
        const nextMode = mb.getAttribute("data-pub-target-mode") === "batch" ? "batch" : "single";
        publishTargetMode = nextMode;
        for (const b of targetModeBtns) {
          b.classList.toggle("is-active", b.getAttribute("data-pub-target-mode") === nextMode);
        }
        if (singleTargetPanel) singleTargetPanel.hidden = nextMode !== "single";
        if (batchTargetPanel) batchTargetPanel.hidden = nextMode !== "batch";
        syncBatchTargetsState();
      });
    }
    for (const cb of batchCheckboxes) {
      cb.addEventListener("change", syncBatchTargetsState);
    }
    const btnBatchAllGroups = $("#pub-batch-select-groups");
    const btnBatchAllPages = $("#pub-batch-select-pages");
    const btnBatchClear = $("#pub-batch-clear-btn");
    if (btnBatchAllGroups) {
      btnBatchAllGroups.addEventListener("click", () => {
        for (const cb of batchCheckboxes) {
          if (!cb.disabled && cb.getAttribute("data-batch-kind") === "GROUP") cb.checked = true;
        }
        syncBatchTargetsState();
      });
    }
    if (btnBatchAllPages) {
      btnBatchAllPages.addEventListener("click", () => {
        for (const cb of batchCheckboxes) {
          if (!cb.disabled && cb.getAttribute("data-batch-kind") === "PAGE") cb.checked = true;
        }
        syncBatchTargetsState();
      });
    }
    if (btnBatchClear) {
      btnBatchClear.addEventListener("click", () => {
        for (const cb of batchCheckboxes) cb.checked = false;
        syncBatchTargetsState();
      });
    }

    const updateReadinessHint = () => {
      if (!readinessHint || !targetTypeSel || !targetIdSel || !accountSel) return;
      const mode = targetTypeSel.value;
      const warnings = [];
      const accInfo = readinessMap[accountSel.value];
      const chosenTargetOpt = targetIdSel.options[targetIdSel.selectedIndex];

      if (mode === "GROUP") {
        if (chosenTargetOpt && chosenTargetOpt.getAttribute("data-allow-post") === "0") {
          warnings.push("Group này đang tắt quyền 'Đăng bài' — hãy vào Săn khách → Danh sách Group để bật lại.");
        }
        if (accInfo) {
          if (accInfo.stop_flag || accInfo.status !== "ACTIVE") {
            warnings.push(`Nick ${accInfo.name} đang tạm dừng.`);
          }
          if (accInfo.group_mode !== "AI_AUTO") {
            warnings.push(`Nick ${accInfo.name} đang ở chế độ Nháp (${accInfo.group_mode}) — cần chuyển sang 'Tự động gửi (AI_AUTO)' ở mục Tài khoản để đăng bài Group.`);
          }
          if (!accInfo.browser_running) {
            warnings.push(`Cửa sổ Chrome của ${accInfo.name} hiện chưa mở — hãy mở Chrome ở mục Tài khoản để đăng bài ngay.`);
          }
        }
      }
      if (warnings.length) {
        readinessHint.textContent = warnings.join(" ");
        readinessHint.hidden = false;
      } else {
        readinessHint.textContent = "";
        readinessHint.hidden = true;
      }
    };

    const syncPublishTargets = () => {
      if (!targetTypeSel || !targetIdSel || !accountSel) return;
      const mode = targetTypeSel.value;
      let firstVisibleTarget = null;
      for (const opt of Array.from(targetIdSel.options)) {
        const kind = opt.getAttribute("data-target-kind") || "GROUP";
        const visible = kind === mode;
        opt.hidden = !visible;
        opt.disabled = !visible;
        if (visible && !firstVisibleTarget) firstVisibleTarget = opt;
      }
      const curTargetOpt = targetIdSel.options[targetIdSel.selectedIndex];
      if (!curTargetOpt || curTargetOpt.hidden) {
        if (firstVisibleTarget) targetIdSel.value = firstVisibleTarget.value;
      }

      const wantChannel = mode === "PAGE" ? "FANPAGE" : "PERSONAL";
      let firstVisibleAcc = null;
      for (const opt of Array.from(accountSel.options)) {
        const ch = opt.getAttribute("data-acc-channel") || "PERSONAL";
        const visible = ch === wantChannel;
        opt.hidden = !visible;
        opt.disabled = !visible;
        if (visible && !firstVisibleAcc) firstVisibleAcc = opt;
      }

      const activeTargetOpt = targetIdSel.options[targetIdSel.selectedIndex];
      const assignedAcc = activeTargetOpt ? (activeTargetOpt.getAttribute("data-assigned-account") || "") : "";
      if (assignedAcc && Array.from(accountSel.options).some((o) => o.value === assignedAcc && !o.hidden)) {
        accountSel.value = assignedAcc;
      } else if (!accountSel.options[accountSel.selectedIndex] || accountSel.options[accountSel.selectedIndex].hidden) {
        if (firstVisibleAcc) accountSel.value = firstVisibleAcc.value;
      }
      updateReadinessHint();
    };

    if (targetTypeSel) targetTypeSel.addEventListener("change", syncPublishTargets);
    if (targetIdSel) targetIdSel.addEventListener("change", syncPublishTargets);
    if (accountSel) {
      accountSel.addEventListener("change", () => {
        updateReadinessHint();
        syncMockupHeader();
      });
    }

    syncSelectedUi();
    syncPublishTargets();
    syncBatchTargetsState();
    syncMockupHeader();
    renderFilteredResults();
  }

  /* ==================== Accounts Page Live Browser Login Polling ==================== */
  const accountsRoot = $("#accounts-live-root");
  if (accountsRoot) {
    const stateMeta = {
      LOGGED_IN: { label: "Đã đăng nhập Facebook", badge: "badge-ok" },
      WAITING_LOGIN: { label: "Đang chờ đăng nhập trên Chrome…", badge: "badge-warn" },
      CHECKPOINT_REQUIRED: { label: "Cần xác minh Checkpoint / 2FA", badge: "badge-danger" },
      ERROR: { label: "Lỗi mở trình duyệt", badge: "badge-danger" },
      NOT_LOGGED_IN: { label: "Chưa đăng nhập", badge: "badge-neutral" },
    };

    const prevStates = new Map();

    async function pollBrowserStatuses() {
      try {
        const res = await fetch("/api/accounts/browser-status", {
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        if (!res.ok) return;
        const data = await res.json();
        const items = Array.isArray(data.accounts) ? data.accounts : [];
        let loggedInCnt = 0;
        let browsersOpenCnt = 0;
        for (const item of items) {
          if (item.login_state === "LOGGED_IN") loggedInCnt += 1;
          if (item.browser_running) browsersOpenCnt += 1;

          const card = document.querySelector(`[data-account-card="${CSS.escape(item.account_id)}"]`);
          if (!card) continue;

          card.setAttribute("data-acc-browser", item.browser_running ? "1" : "0");
          const badgeEl = card.querySelector("[data-login-badge]");
          const meta = stateMeta[item.login_state] || stateMeta.NOT_LOGGED_IN;
          card.setAttribute("data-acc-login", item.login_state || "NOT_LOGGED_IN");
          if (badgeEl) {
            badgeEl.className = `badge ${meta.badge}`;
            badgeEl.textContent = meta.label;
          }

          const identityEl = card.querySelector("[data-fb-identity]");
          if (identityEl) {
            if (item.login_state === "LOGGED_IN" && (item.fb_display_name || item.fb_user_id)) {
              const who = item.fb_display_name
                ? `${item.fb_display_name} (UID: ${item.fb_user_id || "-"})`
                : `Facebook UID: ${item.fb_user_id}`;
              identityEl.textContent = who;
              identityEl.hidden = false;
            } else if (item.browser_running) {
              identityEl.textContent = "Cửa sổ Chrome đang mở — hãy hoàn tất đăng nhập Facebook trên cửa sổ đó.";
              identityEl.hidden = false;
            } else {
              identityEl.textContent = "Chưa có phiên đăng nhập được xác nhận.";
              identityEl.hidden = false;
            }
          }

          const errEl = card.querySelector("[data-browser-error]");
          if (errEl) {
            if (item.last_error) {
              errEl.textContent = item.last_error;
              errEl.hidden = false;
            } else {
              errEl.textContent = "";
              errEl.hidden = true;
            }
          }

          const openForm = card.querySelector("[data-open-browser-form]");
          const closeForm = card.querySelector("[data-close-browser-form]");
          if (openForm && closeForm) {
            openForm.hidden = Boolean(item.browser_running);
            closeForm.hidden = !Boolean(item.browser_running);
          }

          const prev = prevStates.get(item.account_id);
          if (prev && prev !== "LOGGED_IN" && item.login_state === "LOGGED_IN") {
            showToast(`Tài khoản ${item.account_id} đã đăng nhập Facebook thành công!`);
          } else if (prev && prev !== "CHECKPOINT_REQUIRED" && item.login_state === "CHECKPOINT_REQUIRED") {
            showToast(`Cảnh báo: ${item.account_id} cần xác minh Checkpoint / 2FA trên Chrome.`);
          }
          prevStates.set(item.account_id, item.login_state);
        }

        const kpiLoggedIn = $("#fleet-kpi-loggedin");
        if (kpiLoggedIn) {
          const totalCards = Math.max(accCards.length, items.length);
          kpiLoggedIn.textContent = `${loggedInCnt}/${totalCards}`;
        }
        const kpiBrowsers = $("#fleet-kpi-browsers");
        if (kpiBrowsers) {
          kpiBrowsers.textContent = String(browsersOpenCnt);
        }
        applyAccountFilters();
      } catch (_) {
        /* ignore transient polling error */
      }
    }

    /* Account Search & Status Filter Pills */
    const accSearchInput = $("#account-search-input");
    const accFilterBtns = $$("[data-acc-filter]");
    const accCards = $$("[data-account-card]");
    let currentAccFilter = "ALL";

    const applyAccountFilters = () => {
      const q = (accSearchInput ? accSearchInput.value : "").trim().toLowerCase();
      for (const card of accCards) {
        const statusVal = card.getAttribute("data-acc-status") || "ACTIVE";
        const loginVal = card.getAttribute("data-acc-login") || "NOT_LOGGED_IN";
        const browserVal = card.getAttribute("data-acc-browser") || "0";
        const hay = (card.getAttribute("data-acc-search") || card.textContent || "").toLowerCase();
        const matchesQuery = !q || hay.includes(q);
        let matchesFilter = true;
        if (currentAccFilter === "ACTIVE") matchesFilter = statusVal === "ACTIVE";
        else if (currentAccFilter === "STOPPED") matchesFilter = statusVal !== "ACTIVE";
        else if (currentAccFilter === "LOGGED_IN") matchesFilter = loginVal === "LOGGED_IN";
        else if (currentAccFilter === "BROWSER_OPEN") matchesFilter = browserVal === "1";
        card.hidden = !(matchesQuery && matchesFilter);
      }
    };

    pollBrowserStatuses();
    setInterval(pollBrowserStatuses, 3000);

    if (accSearchInput) {
      accSearchInput.addEventListener("input", applyAccountFilters);
    }
    for (const btn of accFilterBtns) {
      btn.addEventListener("click", () => {
        currentAccFilter = btn.getAttribute("data-acc-filter") || "ALL";
        for (const b of accFilterBtns) {
          b.classList.toggle("btn-primary", b === btn);
        }
        applyAccountFilters();
      });
    }

    /* AJAX Mode Save (no full-page reload) */
    for (const form of $$("[data-ajax-mode-form]")) {
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const btn = form.querySelector('button[type="submit"]');
        if (btn) {
          btn.disabled = true;
          btn.setAttribute("aria-busy", "true");
        }
        try {
          const res = await fetch(form.action, {
            method: "POST",
            body: new FormData(form),
            headers: { Accept: "application/json" },
          });
          const data = await res.json().catch(() => null);
          if (res.ok && data && data.ok) {
            const accName = form.getAttribute("data-account-name") || data.account_id || "";
            showToast(`Đã lưu chế độ cho ${accName}`.trim());
          } else {
            showToast((data && (data.error || data.detail)) || "Không thể lưu chế độ tài khoản.");
          }
        } catch (_) {
          showToast("Lỗi kết nối khi lưu chế độ tài khoản.");
        } finally {
          if (btn) {
            btn.disabled = false;
            btn.removeAttribute("aria-busy");
          }
        }
      });
    }
  }

  /* ==================== Real-Time Background Scanner Live Feed & JSON/SSE Engine (/leads) ==================== */
  const rtRoot = $("#realtime-scanner-root");
  if (rtRoot) {
    let lastTotal = Number(rtRoot.getAttribute("data-initial-total-posts") || "0");
    let lastNewest = rtRoot.getAttribute("data-initial-newest-post") || "";

    const dotEl = $("[data-live-dot]", rtRoot);
    const badgeEl = $("[data-worker-badge]", rtRoot);
    const browsersEl = $("[data-active-browsers]", rtRoot);
    const groupsEl = $("[data-active-groups]", rtRoot);
    const ticksEl = $("[data-ticks-completed]", rtRoot);
    const nextTickEl = $("[data-next-tick]", rtRoot);
    const pendingEl = $("[data-pending-leads]");
    const kpiTotalEl = $("[data-kpi-total]");
    const kpiBuyersEl = $("[data-kpi-buyers]");
    const kpiCommentedEl = $("[data-kpi-commented]");
    const kpiRepliedEl = $("[data-kpi-replied]");
    const eventsEl = $("[data-live-events]", rtRoot);
    const bannerEl = $("[data-new-leads-banner]", rtRoot);
    const bannerTxt = $("[data-new-leads-text]", rtRoot);
    const tabCountEl = $("#leads-tab-count");

    const leadsContainer = $("#leads-table-container");
    const isJsonLiveLeads = Boolean(leadsContainer && leadsContainer.getAttribute("data-json-live") === "1");
    const leadsBody = $("#leads-table-body");
    const shownCountEl = $("#leads-shown-count");
    const matchedCountEl = $("#leads-matched-count");
    const loadMoreBtn = $("#leads-load-more-btn");
    const loadMoreBar = $("#leads-load-more-bar");
    const emptyStateEl = $("#leads-empty-state");
    const exportCsvLink = $("#leads-export-csv-link");
    const clearFilterBtn = $("#leads-clear-filter-btn");
    const leadsCsrf = (leadsContainer && leadsContainer.getAttribute("data-csrf")) || "";

    const checks = new Map();
    function showCheck(form, state) {
      const button = form.querySelector("button");
      button.disabled = state.pending;
      let note = form.querySelector("output");
      if (!note) {
        note = document.createElement("output");
        note.style.display = "block";
        form.appendChild(note);
      }
      note.textContent = state.text;
    }

    const selectedLeadIds = new Set();
    const leadItemsById = new Map();
    let leadsCursor = (leadsContainer && leadsContainer.getAttribute("data-next-cursor")) || "";
    let leadsHasMore = Boolean(leadsContainer && leadsContainer.getAttribute("data-has-more") === "1");
    let leadsLoading = false;
    let leadsReqGen = 0;

    let personalAccountsList = [];
    const accDataEl = $("#leads-personal-accounts-data");
    if (accDataEl && accDataEl.textContent) {
      try {
        personalAccountsList = JSON.parse(accDataEl.textContent);
      } catch (_) {
        personalAccountsList = [];
      }
    }

    const formatVndCompact = (val) => {
      const n = Number(val || 0);
      if (!n) return "0đ";
      return `${n.toLocaleString("vi-VN")}đ`;
    };

    const readFilterState = () => {
      const statusInp = $("#leads-status-hidden");
      const qInp = $("#leads-q-inp");
      const ucSel = $("#leads-uc-sel");
      const grpSel = $("#leads-grp-sel");
      const accSel = $("#leads-acc-sel");
      const scoreSel = $("#leads-score-sel");
      const phoneChk = $("#leads-has-phone");
      return {
        status: (statusInp ? statusInp.value : "ALL") || "ALL",
        q: qInp ? qInp.value.trim() : "",
        use_case: ucSel ? ucSel.value : "",
        group_id: grpSel ? grpSel.value : "",
        account_id: accSel ? accSel.value : "",
        min_score: scoreSel ? scoreSel.value : "0",
        has_phone: phoneChk && phoneChk.checked ? "1" : "0",
      };
    };

    const buildFilterSearchParams = (st, extra = {}) => {
      const p = new URLSearchParams();
      p.set("status", st.status || "ALL");
      if (st.q) p.set("q", st.q);
      if (st.use_case) p.set("use_case", st.use_case);
      if (st.group_id) p.set("group_id", st.group_id);
      if (st.account_id) p.set("account_id", st.account_id);
      if (st.min_score && st.min_score !== "0") p.set("min_score", st.min_score);
      if (st.has_phone === "1") p.set("has_phone", "1");
      for (const [k, v] of Object.entries(extra)) {
        if (v !== undefined && v !== null && String(v) !== "") p.set(k, String(v));
      }
      return p;
    };

    const syncFilterControlsUi = (st) => {
      const statusInp = $("#leads-status-hidden");
      if (statusInp) statusInp.value = st.status || "ALL";
      const accSel = $("#leads-acc-sel");
      if (accSel && accSel.value !== (st.account_id || "")) accSel.value = st.account_id || "";
      for (const l of $$("#leads-status-filters [data-leads-filter-link]")) {
        const key = l.getAttribute("data-status-key") || "ALL";
        l.classList.toggle("btn-primary", key === (st.status || "ALL"));
      }
      for (const chip of $$("[data-sale-chip]")) {
        const chipAcc = chip.getAttribute("data-sale-chip") || "";
        chip.classList.toggle("is-selected", chipAcc === (st.account_id || ""));
      }
      const hasAnyFilter = Boolean(
        st.q || st.use_case || st.group_id || st.account_id || (st.min_score && st.min_score !== "0") || st.has_phone === "1"
      );
      if (clearFilterBtn) {
        clearFilterBtn.hidden = !hasAnyFilter;
        clearFilterBtn.setAttribute("href", `/leads?tab=leads&status=${encodeURIComponent(st.status || "ALL")}`);
      }
      if (exportCsvLink) {
        const csvParams = buildFilterSearchParams(st);
        exportCsvLink.setAttribute("href", `/api/leads/export-csv?${csvParams.toString()}`);
      }
    };

    const syncBulkSelectionBar = () => {
      const bulkBar = $("#bulk-action-bar");
      const bulkCount = $("#bulk-selected-count");
      const selectAll = $("#bulk-select-all");
      const rowCbs = $$("[data-lead-checkbox]:not(:disabled)");
      const bulkInputs = $$("[data-bulk-ids-input]");
      if (!bulkBar) return;

      for (const cb of rowCbs) {
        if (cb.checked) selectedLeadIds.add(cb.value);
        else selectedLeadIds.delete(cb.value);
      }
      const visiblePicked = rowCbs.filter((cb) => cb.checked).map((cb) => cb.value);
      const picked = Array.from(selectedLeadIds);
      if (bulkCount) bulkCount.textContent = String(picked.length);
      for (const inp of bulkInputs) {
        inp.value = picked.join(",");
      }
      bulkBar.hidden = picked.length === 0;
      if (selectAll) {
        selectAll.checked = rowCbs.length > 0 && visiblePicked.length === rowCbs.length;
      }
    };

    function bindBulkCheckboxes() {
      const selectAll = $("#bulk-select-all");
      const rowCbs = $$("[data-lead-checkbox]:not(:disabled)");
      for (const cb of rowCbs) {
        if (selectedLeadIds.has(cb.value)) cb.checked = true;
        cb.onchange = syncBulkSelectionBar;
      }
      if (selectAll) {
        selectAll.onchange = () => {
          for (const cb of $$("[data-lead-checkbox]:not(:disabled)")) cb.checked = selectAll.checked;
          syncBulkSelectionBar();
        };
      }
      syncBulkSelectionBar();
    }

    const updateLeadsCountersUi = (totalMatched) => {
      const rowCount = leadsBody ? leadsBody.querySelectorAll("tr[data-lead-row]").length : 0;
      if (shownCountEl) shownCountEl.textContent = String(rowCount);
      if (matchedCountEl && totalMatched !== undefined && totalMatched !== null) {
        matchedCountEl.textContent = String(totalMatched);
      }
      if (emptyStateEl) emptyStateEl.hidden = rowCount > 0;
      if (loadMoreBtn) {
        loadMoreBtn.hidden = !leadsHasMore;
        loadMoreBtn.disabled = leadsLoading;
        loadMoreBtn.textContent = leadsLoading ? "Đang tải..." : "Tải thêm bài viết ↓";
      }
    };

    const applyLeadsSummaryMetrics = (data) => {
      if (!data) return;
      const k = data.kpis || {};
      if (kpiTotalEl && k.total_posts_count !== undefined) kpiTotalEl.textContent = String(k.total_posts_count);
      if (tabCountEl && k.total_posts_count !== undefined) tabCountEl.textContent = String(k.total_posts_count);
      if (kpiBuyersEl && k.buyer_leads_count !== undefined) kpiBuyersEl.textContent = String(k.buyer_leads_count);
      if (kpiCommentedEl && k.commented_count !== undefined) kpiCommentedEl.textContent = String(k.commented_count);
      if (kpiRepliedEl && k.replied_count !== undefined) {
        kpiRepliedEl.textContent = `${k.replied_count} (${k.reply_rate_pct ?? 0}%)`;
      }
      if (browsersEl && k.active_browsers_count !== undefined) browsersEl.textContent = String(k.active_browsers_count);
      if (groupsEl && k.active_groups_count !== undefined) groupsEl.textContent = String(k.active_groups_count);

      for (const lane of data.sale_lanes || []) {
        const quota = document.querySelector(`[data-sale-chip="${CSS.escape(lane.account_id)}"] [data-sale-quota]`);
        if (quota && lane.comments_last_hour != null) {
          quota.textContent = `Giờ ${lane.comments_last_hour}/${lane.max_comments_per_hour} · Ngày ${lane.comments_sent_today}/${lane.max_comments_per_day}`;
        }
      }
      const sc = data.status_counts || {};
      for (const el of $$("[data-status-count]")) {
        const key = el.getAttribute("data-status-count") || "";
        if (sc[key] !== undefined) el.textContent = String(sc[key]);
      }
      if (pendingEl && sc.SHADOW_LOGGED !== undefined) pendingEl.textContent = String(sc.SHADOW_LOGGED);
      if (k.total_posts_count !== undefined) lastTotal = Number(k.total_posts_count);
      if (k.newest_post_id) lastNewest = String(k.newest_post_id);
    };

    const buildLeadRowElement = (item) => {
      leadItemsById.set(item.id, item);
      const st = readFilterState();
      const tr = document.createElement("tr");
      tr.setAttribute("data-lead-row", item.id);

      // Col 1: Checkbox
      const tdChk = document.createElement("td");
      tdChk.setAttribute("data-label", "Chọn");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = item.id;
      cb.setAttribute("data-lead-checkbox", "");
      cb.setAttribute("aria-label", `Chọn bài ${item.id}`);
      cb.disabled = Boolean(item.locked);
      if (cb.disabled) selectedLeadIds.delete(item.id);
      cb.checked = selectedLeadIds.has(item.id);
      tdChk.appendChild(cb);

      // Col 2: Author & Group
      const tdAuthor = document.createElement("td");
      tdAuthor.setAttribute("data-label", "Khách hàng");
      const authorStrong = document.createElement("strong");
      authorStrong.textContent = item.author_name || "Khách Facebook";
      tdAuthor.appendChild(authorStrong);
      tdAuthor.appendChild(document.createElement("br"));
      const grpSmall = document.createElement("small");
      grpSmall.style.color = "var(--muted)";
      grpSmall.appendChild(document.createTextNode(`${item.group_name || item.group_id} · `));
      const accCode = document.createElement("code");
      accCode.textContent = item.assigned_account_id || "acc_sale_1";
      grpSmall.appendChild(accCode);
      tdAuthor.appendChild(grpSmall);

      if (Array.isArray(item.phones) && item.phones.length) {
        tdAuthor.appendChild(document.createElement("br"));
        const phSpan = document.createElement("span");
        phSpan.className = "badge badge-info";
        phSpan.style.marginTop = "4px";
        phSpan.textContent = `SĐT: ${item.phones.join(", ")}`;
        tdAuthor.appendChild(phSpan);
      }
      if (item.post_url) {
        tdAuthor.appendChild(document.createElement("br"));
        const extA = document.createElement("a");
        extA.href = item.post_url;
        extA.target = "_blank";
        extA.rel = "noopener noreferrer";
        extA.style.fontSize = "12px";
        extA.textContent = "Mở bài gốc ↗";
        tdAuthor.appendChild(extA);
      }

      // Col 3: Status & Task
      const tdStatus = document.createElement("td");
      tdStatus.setAttribute("data-label", "Đánh giá");
      const effMeta = item.effective_status_meta || { label: item.status, badge: "neutral" };
      const stBadge = document.createElement("span");
      stBadge.className = `badge badge-${effMeta.badge || "neutral"}`;
      stBadge.textContent = effMeta.label || item.status;
      tdStatus.appendChild(stBadge);

      if (item.task_meta) {
        tdStatus.appendChild(document.createElement("br"));
        const tBadge = document.createElement("span");
        tBadge.className = `badge badge-${item.task_meta.badge || "neutral"}`;
        tBadge.style.marginTop = "4px";
        if (item.task && item.task.error_message) tBadge.title = item.task.error_message;
        tBadge.textContent = item.task_meta.label || "";
        tdStatus.appendChild(tBadge);
      }
      if (item.task_error_human && !item.uncertain) {
        const errBox = document.createElement("div");
        errBox.className = "error-hint-box";
        errBox.textContent = item.task_error_human;
        tdStatus.appendChild(errBox);
      }
      if (item.lead_score !== null && item.lead_score !== undefined) {
        tdStatus.appendChild(document.createElement("br"));
        const scSmall = document.createElement("small");
        scSmall.style.color = "var(--muted)";
        scSmall.appendChild(document.createTextNode("Điểm: "));
        const scStrong = document.createElement("strong");
        scStrong.textContent = `${item.lead_score}/100`;
        scSmall.appendChild(scStrong);
        tdStatus.appendChild(scSmall);
      }
      if (item.has_customer_reply) {
        tdStatus.appendChild(document.createElement("br"));
        const repBadge = document.createElement("span");
        repBadge.className = "badge badge-ok";
        repBadge.style.marginTop = "4px";
        repBadge.textContent = "Khách đã phản hồi";
        tdStatus.appendChild(repBadge);
      }

      // Col 4: Post Content & Signals
      const tdContent = document.createElement("td");
      tdContent.setAttribute("data-label", "Nội dung khách hỏi");
      tdContent.className = "leads-content-col";
      const contentDiv = document.createElement("div");
      contentDiv.textContent = item.content_text || "";
      tdContent.appendChild(contentDiv);

      const sig = item.signals || {};
      if (sig.is_urgent || sig.budget_label || (Array.isArray(sig.use_cases) && sig.use_cases.length)) {
        const sigRow = document.createElement("div");
        sigRow.className = "lead-signals-row";
        if (sig.is_urgent) {
          const u = document.createElement("span");
          u.className = "badge badge-danger";
          u.textContent = "Khách cần gấp";
          sigRow.appendChild(u);
        }
        if (sig.budget_label) {
          const b = document.createElement("span");
          b.className = "badge badge-ok";
          b.textContent = `Ngân sách ${sig.budget_label}`;
          sigRow.appendChild(b);
        }
        for (const uc of sig.use_cases || []) {
          const ucEl = document.createElement("span");
          ucEl.className = "badge badge-info";
          ucEl.textContent = uc;
          sigRow.appendChild(ucEl);
        }
        tdContent.appendChild(sigRow);
      }
      if (Array.isArray(sig.matched_skus) && sig.matched_skus.length) {
        const skuWrap = document.createElement("div");
        skuWrap.className = "lead-sku-matches";
        for (const ms of sig.matched_skus) {
          const pill = document.createElement("a");
          pill.href = ms.spec_card_url || "#";
          pill.target = "_blank";
          pill.rel = "noopener noreferrer";
          pill.className = "lead-sku-pill";
          pill.title = `Xem ảnh Spec-Card chuẩn kho của ${ms.model_name}`;
          pill.appendChild(document.createTextNode(`💻 ${ms.model_name} · `));
          const prStrong = document.createElement("strong");
          prStrong.textContent = formatVndCompact(ms.price_vnd);
          pill.appendChild(prStrong);
          pill.appendChild(document.createTextNode(" ↗"));
          skuWrap.appendChild(pill);
        }
        tdContent.appendChild(skuWrap);
      }

      // Col 5: AI Comment
      const tdComment = document.createElement("td");
      tdComment.setAttribute("data-label", "Bình luận gợi ý");
      tdComment.className = "leads-comment-col";
      const attempts = item.attempts || (item.attempt ? [item.attempt] : []);
      const comments = attempts.length ? attempts : [{text: item.rendered_comment_text}];
      for (const [index, comment] of comments.entries()) {
        if (comment.label) {
          const label = document.createElement("small");
          label.textContent = (attempts.length > 1 ? `${index + 1}. ` : "") + comment.label;
          tdComment.appendChild(label);
        }
        if (!comment.text) continue;
        const pre = document.createElement("div");
        pre.className = "pre-box";
        pre.textContent = comment.text;
        tdComment.appendChild(pre);
      }
      if (!tdComment.childElementCount) {
        const dash = document.createElement("span");
        dash.style.color = "var(--muted)";
        dash.textContent = "—";
        tdComment.appendChild(dash);
      }

      // Col 6: Actions
      const tdAct = document.createElement("td");
      tdAct.setAttribute("data-label", "Hành động");
      const actCol = document.createElement("div");
      actCol.style.display = "flex";
      actCol.style.flexDirection = "column";
      actCol.style.gap = "5px";
      actCol.style.minInlineSize = "142px";

      const makeHidden = (name, val) => {
        const h = document.createElement("input");
        h.type = "hidden";
        h.name = name;
        h.value = val;
        return h;
      };

      if (item.uncertain) {
        const warning = document.createElement("small");
        warning.className = "error-hint-box";
        warning.textContent = "Kiểm tra bình luận trên bài gốc trước khi xử lý. Đã khóa gửi lại.";
        actCol.appendChild(warning);
        for (const [index, attempt] of attempts.entries()) {
          const check = document.createElement("form");
          check.method = "post";
          check.action = `/api/leads/reconcile/${encodeURIComponent(item.id)}`;
          check.dataset.leadAjaxForm = "reconcile";
          check.dataset.postId = item.id;
          const button = document.createElement("button");
          button.type = "submit";
          button.className = "btn btn-sm btn-block";
          button.textContent = "Đối soát Facebook" + (attempts.length > 1 ? ` · lượt ${index + 1}` : "");
          check.append(makeHidden("csrf_token", leadsCsrf), makeHidden("task_id", attempt.task_id || item.task.id), button);
          const state = checks.get(check.elements.task_id.value);
          if (state) showCheck(check, state);
          actCol.appendChild(check);
        }
      }
      if (item.overdue) {
        const care = document.createElement("button");
        care.type = "button";
        care.className = "btn btn-sm";
        care.dataset.carePost = item.id;
        care.textContent = `Quá hạn ${item.overdue} · Chăm sóc`;
        actCol.appendChild(care);
      }
      if (item.can_approve) {
        const fApp = document.createElement("form");
        fApp.method = "post";
        fApp.action = `/api/discovered-posts/${encodeURIComponent(item.id)}/approve-comment`;
        fApp.setAttribute("data-lead-ajax-form", "approve");
        fApp.setAttribute("data-post-id", item.id);
        fApp.append(
          makeHidden("csrf_token", leadsCsrf),
          makeHidden("redirect_to", `/leads?tab=leads&status=${st.status}`),
          makeHidden("dispatch_now", "1")
        );
        const btnApp = document.createElement("button");
        btnApp.type = "submit";
        btnApp.className = "btn btn-ok btn-sm btn-block";
        btnApp.textContent = item.is_retry ? "Gửi lại bình luận ngay" : "Duyệt & Gửi";
        fApp.appendChild(btnApp);
        actCol.appendChild(fApp);
      }

      if (Array.isArray(item.phones) && item.phones.length) {
        const fZalo = document.createElement("form");
        fZalo.method = "post";
        fZalo.action = `/api/discovered-posts/${encodeURIComponent(item.id)}/zalo-reachout`;
        fZalo.append(
          makeHidden("csrf_token", leadsCsrf),
          makeHidden("redirect_to", `/leads?tab=leads&status=${st.status}`),
          makeHidden("send_now", "true")
        );
        const btnZalo = document.createElement("button");
        btnZalo.type = "submit";
        btnZalo.className = "btn btn-primary btn-sm btn-block";
        btnZalo.textContent = `Chào Zalo (${item.phones[0]})`;
        fZalo.appendChild(btnZalo);
        actCol.appendChild(fZalo);
      }

      const rowBtns = document.createElement("div");
      rowBtns.className = "inline-row";
      rowBtns.style.gap = "5px";
      if (item.can_skip) {
        const fSkip = document.createElement("form");
        fSkip.method = "post";
        fSkip.action = `/api/discovered-posts/${encodeURIComponent(item.id)}/skip`;
        fSkip.setAttribute("data-lead-ajax-form", "skip");
        fSkip.setAttribute("data-post-id", item.id);
        fSkip.style.flex = "1";
        fSkip.append(
          makeHidden("csrf_token", leadsCsrf),
          makeHidden("redirect_to", `/leads?tab=leads&status=${st.status}`)
        );
        const btnSkip = document.createElement("button");
        btnSkip.type = "submit";
        btnSkip.className = "btn btn-sm btn-block";
        btnSkip.textContent = "Bỏ qua";
        fSkip.appendChild(btnSkip);
        rowBtns.appendChild(fSkip);
      }
      const btnInsp = document.createElement("button");
      btnInsp.type = "button";
      btnInsp.className = "btn btn-sm";
      btnInsp.style.flex = "1";
      btnInsp.setAttribute("data-inspect-lead", item.id);
      btnInsp.textContent = item.locked ? "Chi tiết" : "Chi tiết / Sửa";
      rowBtns.appendChild(btnInsp);
      actCol.appendChild(rowBtns);

      tdAct.appendChild(actCol);
      tr.append(tdChk, tdAuthor, tdStatus, tdContent, tdComment, tdAct);
      return tr;
    };

    const fetchLeadsItems = async ({
      reset = false,
      cursor = "",
      postIdsCsv = "",
      pushHistory = false,
      prependOnly = false,
    } = {}) => {
      if (!isJsonLiveLeads || !leadsBody) return false;
      const st = readFilterState();
      const myGen = reset ? ++leadsReqGen : leadsReqGen;
      if (!postIdsCsv && !prependOnly) {
        leadsLoading = true;
        updateLeadsCountersUi(null);
      }
      try {
        const params = buildFilterSearchParams(st, {
          limit: postIdsCsv ? 50 : 50,
          cursor,
          post_ids_csv: postIdsCsv,
        });
        const res = await fetch(`/api/leads/items?${params.toString()}`, {
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        if (!res.ok) return false;
        const data = await res.json();
        if (!data || !data.ok) return false;
        if (myGen !== leadsReqGen) return false;

        applyLeadsSummaryMetrics(data);
        const items = Array.isArray(data.items) ? data.items : [];

        if (postIdsCsv) {
          let delta = 0;
          for (const id of postIdsCsv.split(",")) {
            if (items.some(it => it.id === id)) continue;
            const removed = leadsBody.querySelector(`tr[data-lead-row="${CSS.escape(id)}"]`);
            if (removed) {
              removed.remove();
              delta--;
            }
            leadItemsById.delete(id);
            selectedLeadIds.delete(id);
          }
          for (const it of items) {
            const existingRow = leadsBody.querySelector(`tr[data-lead-row="${CSS.escape(it.id)}"]`);
            const freshRow = buildLeadRowElement(it);
            freshRow.classList.add("lead-row-flash");
            if (existingRow) {
              existingRow.replaceWith(freshRow);
            } else {
              leadsBody.prepend(freshRow);
              delta++;
            }
          }
          bindBulkCheckboxes();
          updateLeadsCountersUi(Math.max(0, Number(matchedCountEl?.textContent || 0) + delta));
          return true;
        }

        if (prependOnly) {
          let inserted = 0;
          const existingIds = new Set(
            Array.from(leadsBody.querySelectorAll("tr[data-lead-row]")).map((el) =>
              el.getAttribute("data-lead-row")
            )
          );
          for (let i = items.length - 1; i >= 0; i -= 1) {
            const it = items[i];
            if (existingIds.has(it.id)) {
              const ex = leadsBody.querySelector(`tr[data-lead-row="${CSS.escape(it.id)}"]`);
              if (ex) {
                const patched = buildLeadRowElement(it);
                ex.replaceWith(patched);
              }
            } else {
              const freshRow = buildLeadRowElement(it);
              freshRow.classList.add("lead-row-flash");
              leadsBody.prepend(freshRow);
              inserted += 1;
            }
          }
          bindBulkCheckboxes();
          updateLeadsCountersUi(data.total_matched);
          return inserted > 0;
        }

        if (reset) {
          leadsBody.replaceChildren();
          selectedLeadIds.clear();
          leadItemsById.clear();
          const urlParams = buildFilterSearchParams(st, { tab: "leads" });
          const nextUrl = `/leads?${urlParams.toString()}`;
          if (pushHistory) window.history.pushState({}, "", nextUrl);
          else window.history.replaceState({}, "", nextUrl);
        }

        for (const it of items) {
          if (!leadsBody.querySelector(`tr[data-lead-row="${CSS.escape(it.id)}"]`)) {
            leadsBody.appendChild(buildLeadRowElement(it));
          }
        }
        leadsCursor = data.next_cursor || "";
        leadsHasMore = Boolean(data.has_more);
        if (leadsContainer) {
          leadsContainer.setAttribute("data-next-cursor", leadsCursor);
          leadsContainer.setAttribute("data-has-more", leadsHasMore ? "1" : "0");
          leadsContainer.setAttribute("data-total-matched", String(data.total_matched ?? 0));
        }
        bindBulkCheckboxes();
        updateLeadsCountersUi(data.total_matched);
        return true;
      } catch (_) {
        return false;
      } finally {
        if (!postIdsCsv && !prependOnly) {
          leadsLoading = false;
          updateLeadsCountersUi(null);
        }
      }
    };

    document.addEventListener("hunt:care-changed", () => {
      if (isJsonLiveLeads && readFilterState().status === "OVERDUE") fetchLeadsItems({ reset: true });
    });

    async function refreshLeadsListInPlace(postIdHint = "") {
      if (isJsonLiveLeads) {
        if (postIdHint) {
          return await fetchLeadsItems({ postIdsCsv: postIdHint });
        }
        return await fetchLeadsItems({ prependOnly: true });
      }
      return false;
    }

    async function pollLiveFeed() {
      try {
        const res = await fetch("/api/worker/live-feed", {
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        if (!res.ok) return;
        const data = await res.json();
        const w = data.worker || {};
        const running = Boolean(w.running);

        rtRoot.classList.toggle("is-running", running);
        if (dotEl) dotEl.classList.toggle("active", running);
        if (badgeEl) {
          badgeEl.className = `badge ${running ? "badge-ok" : "badge-neutral"}`;
          badgeEl.textContent = running ? "ĐANG QUÉT NỀN REAL-TIME" : "Đang tắt";
        }
        if (browsersEl) browsersEl.textContent = String(data.active_browsers_count ?? 0);
        if (groupsEl) groupsEl.textContent = String(data.active_groups_count ?? 0);
        if (ticksEl) ticksEl.textContent = String(w.ticks_completed ?? 0);
        if (nextTickEl) {
          if (w.next_tick_in_seconds !== null && w.next_tick_in_seconds !== undefined) {
            nextTickEl.textContent = `${w.next_tick_in_seconds}s`;
          } else {
            nextTickEl.textContent = running ? "Đang quét..." : "—";
          }
        }
        if (pendingEl) pendingEl.textContent = String(data.pending_leads_count ?? 0);
        if (kpiTotalEl && data.total_posts_count !== undefined) {
          kpiTotalEl.textContent = String(data.total_posts_count);
        }
        if (tabCountEl && data.total_posts_count !== undefined) {
          tabCountEl.textContent = String(data.total_posts_count);
        }

        if (eventsEl && Array.isArray(w.recent_events)) {
          eventsEl.textContent = "";
          if (w.recent_events.length === 0) {
            const li = document.createElement("li");
            li.style.color = "var(--muted)";
            li.textContent = "Chưa có lượt quét nền nào. Bấm Bật Quét tự động để hệ thống quét liên tục.";
            eventsEl.appendChild(li);
          } else {
            for (const ev of w.recent_events.slice(0, 8)) {
              const li = document.createElement("li");
              const code = document.createElement("code");
              code.textContent = ev.ts || "--:--:--";
              const strong = document.createElement("strong");
              strong.textContent = ` ${ev.account_id || ""} `;
              li.appendChild(code);
              li.appendChild(strong);
              if (ev.action === "GROUP_SCANNED") {
                const grpLabel = ev.group_name || ev.group_id || "";
                const newCnt = Number(ev.new_posts_count || 0);
                const seenCnt = Number(ev.already_seen_count || 0);
                const extra = ev.created_tasks ? `, tạo ${ev.created_tasks} bình luận` : "";
                const detailTxt =
                  newCnt === 0 && seenCnt > 0
                    ? `0 bài mới · ${seenCnt} bài cũ bỏ qua, không tốn AI`
                    : `${newCnt} bài mới gửi AI · ${seenCnt} bài cũ bỏ qua`;
                li.appendChild(
                  document.createTextNode(
                    `· Quét nhóm ${grpLabel} → ${ev.discovered_count || 0} bài (${detailTxt})${extra}`
                  )
                );
              } else {
                const det = ev.detail ? `: ${ev.detail}` : "";
                li.appendChild(document.createTextNode(`· ${ev.action || ""}${det}`));
              }
              eventsEl.appendChild(li);
            }
          }
        }

        const totalNow = Number(data.total_posts_count ?? 0);
        const newestNow = data.newest_post_id || "";
        if (totalNow > lastTotal || (newestNow && newestNow !== lastNewest)) {
          const diff = Math.max(1, totalNow - lastTotal);
          lastTotal = totalNow;
          lastNewest = newestNow;
          const swapped = await refreshLeadsListInPlace();
          if (swapped) {
            showToast(`Đã tự cập nhật ${diff} bài viết mới xuống danh sách!`);
          } else if (bannerEl && !isJsonLiveLeads) {
            if (bannerTxt) {
              bannerTxt.textContent = `Phát hiện ${diff} bài mới trong lúc quét nền Real-Time!`;
            }
            bannerEl.hidden = false;
          }
        }
      } catch (_) {
        /* ignore transient polling error */
      }
    }

    pollLiveFeed();
    setInterval(pollLiveFeed, 6000);

    // Sub-second SSE listener from unified /api/realtime/stream
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("citilap:realtime-event", (ev) => {
        const detail = ev && ev.detail ? ev.detail : {};
        if (detail.topic === "worker") {
          pollLiveFeed();
        } else if (detail.topic === "leads" || detail.type === "resync") {
          pollLiveFeed();
          const pid = detail.data && detail.data.post_id ? String(detail.data.post_id) : "";
          refreshLeadsListInPlace(pid);
        }
      });
    }

    bindBulkCheckboxes();

    if (loadMoreBtn) {
      loadMoreBtn.addEventListener("click", () => {
        if (!leadsLoading && leadsHasMore && leadsCursor) {
          fetchLeadsItems({ reset: false, cursor: leadsCursor });
        }
      });
    }

    if (loadMoreBar && typeof IntersectionObserver === "function") {
      const obs = new IntersectionObserver(
        (entries) => {
          for (const ent of entries) {
            if (ent.isIntersecting && !leadsLoading && leadsHasMore && leadsCursor) {
              fetchLeadsItems({ reset: false, cursor: leadsCursor });
            }
          }
        },
        { rootMargin: "200px" }
      );
      obs.observe(loadMoreBar);
    }

    /* Instant JSON filtering via status pills, Sale lane chips, and search bar */
    for (const link of $$("[data-leads-filter-link]")) {
      link.addEventListener("click", async (e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        const targetUrl = link.getAttribute("href");
        if (!targetUrl || !isJsonLiveLeads) return;
        e.preventDefault();

        const u = new URL(targetUrl, window.location.origin);
        const st = readFilterState();
        if (link.hasAttribute("data-status-key")) {
          st.status = link.getAttribute("data-status-key") || "ALL";
        } else if (link.hasAttribute("data-sale-chip")) {
          st.account_id = u.searchParams.get("account_id") || "";
        } else if (link.id === "leads-clear-filter-btn") {
          st.q = "";
          st.use_case = "";
          st.group_id = "";
          st.account_id = "";
          st.min_score = "0";
          st.has_phone = "0";
          const qInp = $("#leads-q-inp");
          const ucSel = $("#leads-uc-sel");
          const grpSel = $("#leads-grp-sel");
          const accSel = $("#leads-acc-sel");
          const scSel = $("#leads-score-sel");
          const phChk = $("#leads-has-phone");
          if (qInp) qInp.value = "";
          if (ucSel) ucSel.value = "";
          if (grpSel) grpSel.value = "";
          if (accSel) accSel.value = "";
          if (scSel) scSel.value = "0";
          if (phChk) phChk.checked = false;
        }
        syncFilterControlsUi(st);
        await fetchLeadsItems({ reset: true, pushHistory: true });
      });
    }

    const filterForm = $("#leads-filter-form");
    if (filterForm) {
      filterForm.addEventListener("submit", async (e) => {
        if (!isJsonLiveLeads) return;
        e.preventDefault();
        const st = readFilterState();
        syncFilterControlsUi(st);
        await fetchLeadsItems({ reset: true, pushHistory: true });
      });

      let searchTimer = null;
      const qInp = $("#leads-q-inp");
      if (qInp) {
        qInp.addEventListener("input", () => {
          if (!isJsonLiveLeads) return;
          if (searchTimer) clearTimeout(searchTimer);
          searchTimer = setTimeout(() => {
            const st = readFilterState();
            syncFilterControlsUi(st);
            fetchLeadsItems({ reset: true, pushHistory: false });
          }, 260);
        });
      }
      for (const selId of ["#leads-uc-sel", "#leads-grp-sel", "#leads-acc-sel", "#leads-score-sel", "#leads-has-phone"]) {
        const el = $(selId);
        if (el) {
          el.addEventListener("change", () => {
            if (!isJsonLiveLeads) return;
            const st = readFilterState();
            syncFilterControlsUi(st);
            fetchLeadsItems({ reset: true, pushHistory: true });
          });
        }
      }
    }

    /* Slide-over Lead Inspector & AJAX in-place actions */
    const inspDialog = $("#lead-inspector-dialog");
    const inspClose = $("#lead-inspector-close");
    const inspTitle = $("#lead-inspector-title");
    const inspSub = $("#lead-inspector-sub");
    const inspContent = $("#lead-inspector-content");
    const inspSignals = $("#lead-inspector-signals");
    const inspSkus = $("#lead-inspector-skus");
    const inspEditForm = $("#lead-inspector-edit-form");
    const inspComment = $("#lead-inspector-comment");
    const inspRegenBtn = $("#lead-inspector-regen-btn");
    const inspNoiseBtn = $("#lead-inspector-noise-btn");
    const inspReassignSel = $("#lead-inspector-reassign-sel");
    const inspReassignBtn = $("#lead-inspector-reassign-btn");
    const inspChatForm = $("#lead-inspector-chat-form");
    let activeInspPostId = "";

    const openInspectorForPost = async (postId) => {
      if (!inspDialog || !postId) return;
      activeInspPostId = postId;
      let item = leadItemsById.get(postId);
      if (!item) {
        await fetchLeadsItems({ postIdsCsv: postId });
        item = leadItemsById.get(postId);
      }
      if (!item || postId !== activeInspPostId) return;

      const lockNotice = $("#lead-inspector-locked");
      if (lockNotice) {
        lockNotice.hidden = !item.locked;
        lockNotice.textContent = item.uncertain ? "Cần đối soát trên bài gốc. Đã khóa gửi lại." : "Bài đang xử lý hoặc đã có kết quả.";
      }
      if (inspComment) inspComment.readOnly = Boolean(item.locked);
      for (const button of inspEditForm?.querySelectorAll("button") || []) {
        button.disabled = button.type === "submit" ? !item.can_approve : Boolean(item.locked);
      }
      if (inspReassignBtn) inspReassignBtn.disabled = Boolean(item.locked);
      if (inspReassignSel) inspReassignSel.disabled = Boolean(item.locked);
      if (inspTitle) inspTitle.textContent = item.author_name || "Khách Facebook";
      if (inspSub) inspSub.textContent = `${item.group_name || item.group_id} · Sale: ${item.assigned_account_id} · Điểm AI: ${item.lead_score ?? "-"}/100`;
      if (inspContent) inspContent.textContent = item.content_text || "";
      if (inspComment) inspComment.value = item.attempt?.text || item.rendered_comment_text || "";
      const commentLabel = $('label[for="lead-inspector-comment"]');
      if (commentLabel) commentLabel.textContent = item.attempt?.label || "Bình luận tư vấn (chuẩn giá kho)";
      if (inspEditForm) inspEditForm.setAttribute("action", `/api/discovered-posts/${encodeURIComponent(postId)}/approve-comment`);
      if (inspChatForm) inspChatForm.setAttribute("action", `/api/discovered-posts/${encodeURIComponent(postId)}/open-conversation`);
      if (inspReassignSel) inspReassignSel.value = item.assigned_account_id || "acc_sale_1";

      if (inspSignals) {
        inspSignals.replaceChildren();
        const sig = item.signals || {};
        if (sig.budget_label) {
          const b = document.createElement("span");
          b.className = "badge badge-ok";
          b.textContent = `Ngân sách ${sig.budget_label}`;
          inspSignals.appendChild(b);
        }
        for (const uc of sig.use_cases || []) {
          const u = document.createElement("span");
          u.className = "badge badge-info";
          u.textContent = uc;
          inspSignals.appendChild(u);
        }
      }
      if (inspSkus) {
        inspSkus.replaceChildren();
        const skus = (item.signals && item.signals.matched_skus) || [];
        for (const ms of skus) {
          const a = document.createElement("a");
          a.href = ms.spec_card_url || "#";
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.className = "lead-sku-pill";
          a.textContent = `💻 ${ms.model_name} · ${formatVndCompact(ms.price_vnd)} ↗`;
          inspSkus.appendChild(a);
        }
      }
      if (typeof inspDialog.showModal === "function" && !inspDialog.open) inspDialog.showModal();
    };

    if (inspClose && inspDialog) {
      inspClose.addEventListener("click", () => inspDialog.close());
    }

    if (inspEditForm) {
      inspEditForm.addEventListener("submit", async (e) => {
        if (!activeInspPostId) return;
        e.preventDefault();
        const fd = new FormData(inspEditForm);
        const res = await fetch(inspEditForm.getAttribute("action"), {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const data = await res.json().catch(() => null);
        if (res.ok && data && data.ok) {
          showToast("Đã lưu bình luận chuẩn giá kho và xếp hàng gửi!");
          if (inspDialog && inspDialog.open) inspDialog.close();
          await fetchLeadsItems({ postIdsCsv: activeInspPostId });
        } else {
          showToast((data && (data.detail || data.error)) || "Không thể gửi bình luận.");
        }
      });
    }

    if (inspRegenBtn) {
      inspRegenBtn.addEventListener("click", async () => {
        if (!activeInspPostId) return;
        inspRegenBtn.disabled = true;
        const fd = new FormData();
        fd.set("csrf_token", leadsCsrf);
        try {
          const res = await fetch(`/api/discovered-posts/${encodeURIComponent(activeInspPostId)}/regenerate`, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          const data = await res.json().catch(() => null);
          if (res.ok && data && data.ok) {
            if (inspComment) inspComment.value = data.rendered_comment_text || "";
            showToast("AI đã soạn lại bình luận mới chuẩn giá kho!");
            await fetchLeadsItems({ postIdsCsv: activeInspPostId });
          } else {
            showToast((data && data.error) || "AI chưa soạn lại được bình luận.");
          }
        } finally {
          inspRegenBtn.disabled = false;
        }
      });
    }

    if (inspNoiseBtn) {
      inspNoiseBtn.addEventListener("click", async () => {
        if (!activeInspPostId) return;
        const fd = new FormData();
        fd.set("csrf_token", leadsCsrf);
        const res = await fetch(`/api/discovered-posts/${encodeURIComponent(activeInspPostId)}/mark-noise`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        if (res.ok) {
          showToast("Đã đánh dấu bài Thợ / Sai tệp.");
          if (inspDialog && inspDialog.open) inspDialog.close();
          await fetchLeadsItems({ postIdsCsv: activeInspPostId });
        }
      });
    }

    if (inspReassignBtn && inspReassignSel) {
      inspReassignBtn.addEventListener("click", async () => {
        if (!activeInspPostId) return;
        const fd = new FormData();
        fd.set("csrf_token", leadsCsrf);
        fd.set("assigned_account_id", inspReassignSel.value);
        const res = await fetch(`/api/discovered-posts/${encodeURIComponent(activeInspPostId)}/reassign`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        if (res.ok) {
          showToast(`Đã chuyển bài sang ${inspReassignSel.value}.`);
          await fetchLeadsItems({ postIdsCsv: activeInspPostId });
        }
      });
    }

    if (leadsBody) {
      leadsBody.addEventListener("click", (e) => {
        const inspBtn = e.target && e.target.closest ? e.target.closest("[data-inspect-lead]") : null;
        if (inspBtn) {
          openInspectorForPost(inspBtn.getAttribute("data-inspect-lead") || "");
        }
      });

      leadsBody.addEventListener("submit", async (e) => {
        const form = e.target && e.target.closest ? e.target.closest("form[data-lead-ajax-form]") : null;
        if (!form) return;
        e.preventDefault();
        const kind = form.getAttribute("data-lead-ajax-form");
        const taskId = kind === "reconcile" ? form.elements.task_id.value : null;
        if (taskId && checks.get(taskId)?.pending) return;
        const updateCheck = (text, pending = false) => {
          const state = {text, pending};
          checks.set(taskId, state);
          const current = leadsBody.querySelector(`form[data-lead-ajax-form="reconcile"] input[name="task_id"][value="${CSS.escape(taskId)}"]`);
          if (current) showCheck(current.form, state);
        };
        if (taskId) updateCheck("Đang đọc bình luận trên Facebook…", true);
        const postId = form.getAttribute("data-post-id") || "";
        const btn = form.querySelector('button[type="submit"]');
        if (btn) btn.disabled = true;
        try {
          const res = await fetch(form.getAttribute("action"), {
            method: "POST",
            body: new FormData(form),
            headers: { Accept: "application/json" },
          });
          const data = await res.json().catch(() => null);
          if (res.ok && data && data.ok) {
            if (taskId) updateCheck("Đã xác minh trên Facebook.");
            showToast(kind === "reconcile" ? "Đã xác minh bình luận trên Facebook." : kind === "approve" ? "Đã duyệt & đưa bình luận vào hàng đợi gửi!" : "Đã bỏ qua bài viết.");
            if (postId) await fetchLeadsItems({ postIdsCsv: postId });
          } else if (kind === "reconcile") {
            const reasons = {
              OFFLINE: "Mở Chrome và đăng nhập đúng Sale trong Tài khoản.",
              BLOCKED: "Kiểm tra ca, khóa tài khoản, trạng thái dừng và thông tin lần gửi.",
              MANUAL: "Thấy nội dung khớp nhưng lượt cũ thiếu ID người gửi. Cần kiểm tra thủ công.",
              PENDING: "Bình luận đang chờ duyệt. Chưa xác nhận đã đăng.",
              DELETED: "Facebook báo bài viết đã bị xóa. Giữ nguyên lượt gửi.",
              UNAVAILABLE: "Không truy cập được bài gốc. Kiểm tra quyền xem nhóm.",
              LOGIN: "Facebook yêu cầu đăng nhập hoặc xác minh tài khoản.",
              INCOMPLETE: "Chưa tải đủ bình luận. Mở bài gốc để kiểm tra thêm.",
              STALE: "Dữ liệu đã đổi. Tải lại danh sách.",
              CONFLICT: "Nhiều bình luận khớp hoặc bằng chứng trùng với lượt khác.",
              UNVERIFIED: "Chưa thấy đúng một bình luận khớp.",
              TIMEOUT: "Hết thời gian chờ.",
              READ_ERROR: "Không đọc được bài trên Facebook.",
            };
            const message = res.status === 404 ? "Studio chưa hỗ trợ đối soát." :
              reasons[data?.result] || "Chưa xác minh được bình luận.";
            updateCheck(message);
            showToast(message);
          } else {
            showToast((data && (data.detail || data.error)) || "Thao tác không thành công.");
          }
        } catch {
          const message = "Mất kết nối. Tải lại để kiểm tra kết quả.";
          if (taskId) updateCheck(message);
          showToast(message);
        } finally {
          if (btn) btn.disabled = false;
        }
      });
    }

    for (const bulkForm of $$("form[data-bulk-form]")) {
      bulkForm.addEventListener("submit", async (e) => {
        if (!isJsonLiveLeads) return;
        e.preventDefault();
        const res = await fetch(bulkForm.getAttribute("action"), {
          method: "POST",
          body: new FormData(bulkForm),
          headers: { Accept: "application/json" },
        });
        const data = await res.json().catch(() => null);
        if (res.ok && data && data.ok) {
          selectedLeadIds.clear();
          showToast(`Đã xử lý hàng loạt ${data.affected || 0} bài viết!`);
          await fetchLeadsItems({ reset: true, pushHistory: false });
        }
      });
    }

    // Hydrate initial SSR items into leadItemsById cleanly on load
    if (isJsonLiveLeads && leadsBody && leadsBody.querySelector("tr[data-lead-row]")) {
      const initialIds = Array.from(leadsBody.querySelectorAll("tr[data-lead-row]"))
        .map((tr) => tr.getAttribute("data-lead-row"))
        .filter(Boolean)
        .slice(0, 50)
        .join(",");
      if (initialIds) {
        fetch(`/api/leads/items?post_ids_csv=${encodeURIComponent(initialIds)}`, {
          headers: { Accept: "application/json" },
          cache: "no-store",
        })
          .then((r) => (r.ok ? r.json() : null))
          .then((d) => {
            if (d && d.ok && Array.isArray(d.items)) {
              for (const it of d.items) leadItemsById.set(it.id, it);
            }
          })
          .catch(() => {});
      }
    }
  }

  /* ==================== Group Table Search (/leads?tab=groups) ==================== */
  const groupSearchInput = $("#group-search-input");
  const groupRows = $$("[data-group-row]");
  if (groupSearchInput && groupRows.length) {
    groupSearchInput.addEventListener("input", () => {
      const q = groupSearchInput.value.trim().toLowerCase();
      for (const row of groupRows) {
        const hay = (row.getAttribute("data-group-search") || row.textContent || "").toLowerCase();
        row.hidden = Boolean(q) && !hay.includes(q);
      }
    });
  }

  /* ==================== Publish Template Search, Filter & Quick Edit ==================== */
  const tplSearchInput = $("#tpl-search-input");
  const tplPersonaFilter = $("#tpl-persona-filter");
  const tplRows = $$("[data-tpl-row]");
  if ((tplSearchInput || tplPersonaFilter) && tplRows.length) {
    const applyTplFilter = () => {
      const q = (tplSearchInput ? tplSearchInput.value : "").trim().toLowerCase();
      const persona = tplPersonaFilter ? tplPersonaFilter.value : "";
      for (const row of tplRows) {
        const hay = (row.getAttribute("data-tpl-search") || row.textContent || "").toLowerCase();
        const rp = row.getAttribute("data-tpl-persona") || "";
        const okQ = !q || hay.includes(q);
        const okP = !persona || rp === persona;
        row.hidden = !(okQ && okP);
      }
    };
    if (tplSearchInput) tplSearchInput.addEventListener("input", applyTplFilter);
    if (tplPersonaFilter) tplPersonaFilter.addEventListener("change", applyTplFilter);
  }
  for (const editBtn of $$("[data-edit-tpl]")) {
    editBtn.addEventListener("click", () => {
      const idInp = $("#tpl-id");
      const personaInp = $("#tpl-persona");
      const slotInp = $("#tpl-slot");
      const taskInp = $("#tpl-task");
      const needInp = $("#tpl-need");
      const textInp = $("#tpl-text");
      if (idInp) idInp.value = editBtn.getAttribute("data-tpl-id") || "";
      if (personaInp) personaInp.value = editBtn.getAttribute("data-tpl-persona") || "sale_1";
      if (slotInp) slotInp.value = editBtn.getAttribute("data-tpl-slot") || "INTRO";
      if (taskInp) taskInp.value = editBtn.getAttribute("data-tpl-task") || "comment";
      if (needInp) needInp.value = editBtn.getAttribute("data-tpl-need") || "general";
      if (textInp) {
        textInp.value = editBtn.getAttribute("data-tpl-text") || "";
        textInp.focus();
      }
      showToast(`Đang sửa mẫu câu ${editBtn.getAttribute("data-tpl-id") || ""} — chỉnh nội dung rồi bấm Lưu mẫu câu.`);
    });
  }

  /* ==================== Inbox Conversation Message Viewer Modal ==================== */
  const convDialog = $("#conv-messages-dialog");
  if (convDialog) {
    const convTitle = $("#conv-modal-title");
    const convMeta = $("#conv-modal-meta");
    const convMsgsBox = $("#conv-modal-messages");
    const convReplyForm = $("#conv-modal-reply-form");
    const convReplyInput = $("#conv-modal-reply-input");
    const convSubmitBtn = convReplyForm ? convReplyForm.querySelector('button[type="submit"]') : null;

    let convRequestGen = 0;
    let convAbortController = null;
    let activeConvId = "";
    let lastOpenedConvId = "";
    let modalMessages = [];
    let modalHasMore = false;
    let modalNextCursor = "";
    let modalLoadingOlder = false;
    let modalOlderGen = 0;

    const modalDeliveryLabels = {
      queued: "Đang xếp hàng gửi",
      sending: "Đang gửi, chờ xác nhận",
      sent: "Đã gửi",
      blocked: "Bị chặn gửi",
      failed: "Gửi thất bại",
      uncertain: "Chưa rõ kết quả (UNCERTAIN)",
      recorded_only: "Đã lưu trên Bridge",
    };

    const setConvReplyReady = (convId) => {
      const ready = Boolean(convId);
      if (convReplyForm) {
        if (ready) {
          convReplyForm.setAttribute("action", `/api/chat/${encodeURIComponent(convId)}/human-reply`);
          convReplyForm.setAttribute("data-loaded-conv-id", convId);
        } else {
          convReplyForm.setAttribute("action", "");
          convReplyForm.removeAttribute("data-loaded-conv-id");
        }
      }
      if (convSubmitBtn) {
        convSubmitBtn.disabled = !ready;
        if (!ready) convSubmitBtn.removeAttribute("aria-busy");
      }
    };

    const resetModalHistory = () => {
      modalOlderGen += 1;
      modalMessages = [];
      modalHasMore = false;
      modalNextCursor = "";
      modalLoadingOlder = false;
    };

    const loadOlderModalMessages = async () => {
      const targetConvId = activeConvId;
      const cursor = modalNextCursor;
      if (!targetConvId || !cursor || modalLoadingOlder || !convDialog.open) return;
      const myGen = convRequestGen;
      modalOlderGen += 1;
      const myOlderGen = modalOlderGen;
      modalLoadingOlder = true;
      renderModalMessages({ preserveScroll: false, scrollToBottom: false });
      try {
        const signal = convAbortController ? convAbortController.signal : undefined;
        const res = await fetch(
          `/api/chat/${encodeURIComponent(targetConvId)}/messages?before=${encodeURIComponent(cursor)}`,
          { headers: { Accept: "application/json" }, cache: "no-store", signal }
        );
        if (myGen !== convRequestGen || myOlderGen !== modalOlderGen || !convDialog.open || targetConvId !== activeConvId) return;
        if (!res.ok) {
          showToast("Không thể tải thêm tin nhắn cũ.");
          return;
        }
        const data = await res.json();
        if (myGen !== convRequestGen || myOlderGen !== modalOlderGen || !convDialog.open || targetConvId !== activeConvId) return;
        if (!data || data.ok !== true || !data.conversation) return;
        const retId = data.conversation.id !== undefined && data.conversation.id !== null ? String(data.conversation.id) : "";
        if (retId !== targetConvId) return;
        modalMessages = mergeMessagesById(modalMessages, data.messages || [], "prepend");
        modalHasMore = Boolean(data.has_more);
        modalNextCursor = data.next_cursor || "";
        renderModalMessages({ preserveScroll: true, scrollToBottom: false });
      } catch (err) {
        if (myGen !== convRequestGen || myOlderGen !== modalOlderGen || (err && err.name === "AbortError")) return;
        showToast("Lỗi kết nối khi tải tin nhắn cũ.");
      } finally {
        if (myGen === convRequestGen && myOlderGen === modalOlderGen) {
          modalLoadingOlder = false;
          if (convDialog.open && targetConvId === activeConvId) {
            renderModalMessages({ preserveScroll: false, scrollToBottom: false });
          }
        }
      }
    };

    const renderModalMessages = ({ preserveScroll = false, scrollToBottom = false } = {}) => {
      if (!convMsgsBox) return;
      const prevScrollHeight = convMsgsBox.scrollHeight || 0;
      const prevScrollTop = convMsgsBox.scrollTop || 0;
      convMsgsBox.textContent = "";
      if (!modalMessages.length) {
        const p = document.createElement("p");
        p.style.color = "var(--muted)";
        p.style.margin = "0";
        p.textContent = "Chưa có tin nhắn nào được lưu trong Bridge cho hội thoại này.";
        convMsgsBox.appendChild(p);
        return;
      }
      if (modalHasMore && modalNextCursor) {
        const loadWrap = document.createElement("div");
        loadWrap.style.textAlign = "center";
        loadWrap.style.marginBottom = "8px";
        const loadBtn = document.createElement("button");
        loadBtn.type = "button";
        loadBtn.className = "btn btn-sm";
        loadBtn.setAttribute("data-modal-load-older", "");
        loadBtn.disabled = modalLoadingOlder;
        loadBtn.textContent = modalLoadingOlder ? "Đang tải tin cũ..." : "Xem tin nhắn cũ hơn";
        loadBtn.addEventListener("click", loadOlderModalMessages);
        loadWrap.appendChild(loadBtn);
        convMsgsBox.appendChild(loadWrap);
      }
      for (const m of modalMessages) {
        const bubble = document.createElement("div");
        bubble.style.padding = "8px 10px";
        bubble.style.borderRadius = "8px";
        bubble.style.border = "1px solid var(--border)";
        bubble.style.background =
          m.sender_origin === "CUSTOMER"
            ? "var(--surface)"
            : m.sender_origin === "AI"
              ? "var(--warn-bg)"
              : "var(--ok-bg)";
        const hdr = document.createElement("div");
        hdr.style.fontSize = "11px";
        hdr.style.fontWeight = "700";
        hdr.style.color = "var(--muted)";
        hdr.style.marginBottom = "3px";
        const modalTs = formatInboxTimestampVn(m.created_at);
        const dStatus = m.sender_origin !== "CUSTOMER" && m.delivery_status ? String(m.delivery_status) : "";
        const dLabel = dStatus ? (modalDeliveryLabels[dStatus] || dStatus) : "";
        hdr.textContent = `${m.sender_name || m.sender_origin || "MSG"}${modalTs ? " · " + modalTs : ""}${dLabel ? " · " + dLabel : ""}`;
        const body = document.createElement("div");
        body.style.whiteSpace = "pre-wrap";
        body.style.fontSize = "13px";
        appendSafeMessageContent(body, m.content_text || "", m);
        bubble.appendChild(hdr);
        bubble.appendChild(body);
        convMsgsBox.appendChild(bubble);
      }
      if (preserveScroll) {
        const nextHeight = convMsgsBox.scrollHeight || 0;
        convMsgsBox.scrollTop = Math.max(0, (nextHeight - prevScrollHeight) + prevScrollTop);
      } else if (scrollToBottom) {
        convMsgsBox.scrollTop = convMsgsBox.scrollHeight || 0;
      }
    };

    setConvReplyReady("");

    convDialog.addEventListener("close", () => {
      convRequestGen += 1;
      activeConvId = "";
      resetModalHistory();
      if (convAbortController) {
        convAbortController.abort();
        convAbortController = null;
      }
      setConvReplyReady("");
    });

    if (convReplyForm) {
      convReplyForm.addEventListener("submit", (e) => {
        const loadedId = convReplyForm.getAttribute("data-loaded-conv-id") || "";
        const action = convReplyForm.getAttribute("action") || "";
        if (!loadedId || !action || loadedId !== activeConvId || (convSubmitBtn && convSubmitBtn.disabled)) {
          e.preventDefault();
          showToast("Hội thoại chưa tải thành công — chưa thể gửi tin nhắn.");
        }
      });
    }

    for (const btn of $$("[data-open-conv-modal]")) {
      btn.addEventListener("click", async () => {
        const convId = btn.getAttribute("data-open-conv-modal");
        if (!convId) return;

        convRequestGen += 1;
        const myGen = convRequestGen;
        if (convAbortController) {
          convAbortController.abort();
        }
        convAbortController = typeof AbortController === "function" ? new AbortController() : null;
        const signal = convAbortController ? convAbortController.signal : undefined;

        if (lastOpenedConvId && lastOpenedConvId !== convId && convReplyInput) {
          convReplyInput.value = "";
        }
        activeConvId = convId;
        lastOpenedConvId = convId;
        resetModalHistory();
        setConvReplyReady("");

        if (convTitle) convTitle.textContent = "Đang tải hội thoại...";
        if (convMeta) convMeta.textContent = "";
        if (convMsgsBox) convMsgsBox.textContent = "Đang tải tin nhắn...";
        if (typeof convDialog.showModal === "function" && !convDialog.open) {
          convDialog.showModal();
        }

        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(convId)}/messages`, {
            headers: { Accept: "application/json" },
            cache: "no-store",
            signal,
          });
          if (myGen !== convRequestGen) return;

          let data = null;
          let jsonErr = false;
          try {
            data = await res.json();
          } catch (_) {
            jsonErr = true;
            data = null;
          }
          if (myGen !== convRequestGen) return;

          if (!res.ok) {
            const errDetail = data && (data.detail || data.error);
            if (convTitle) convTitle.textContent = "Không thể tải hội thoại";
            if (convMeta) convMeta.textContent = "";
            if (convMsgsBox) {
              convMsgsBox.textContent = `Lỗi tải lịch sử tin nhắn (HTTP ${res.status}${errDetail ? `: ${errDetail}` : ""}).`;
            }
            setConvReplyReady("");
            return;
          }

          if (jsonErr || !data || data.ok !== true || !data.conversation || typeof data.conversation !== "object") {
            const errDetail = (data && (data.detail || data.error)) || (jsonErr ? "JSON không hợp lệ" : "thiếu dữ liệu hội thoại");
            if (convTitle) convTitle.textContent = "Không thể tải hội thoại";
            if (convMeta) convMeta.textContent = "";
            if (convMsgsBox) {
              convMsgsBox.textContent = `Lỗi phản hồi máy chủ: ${errDetail}.`;
            }
            setConvReplyReady("");
            return;
          }

          const c = data.conversation;
          const returnedId = c.id !== undefined && c.id !== null ? String(c.id) : "";
          if (returnedId && returnedId !== convId) {
            if (convTitle) convTitle.textContent = "Không thể tải hội thoại";
            if (convMeta) convMeta.textContent = "";
            if (convMsgsBox) {
              convMsgsBox.textContent = "Dữ liệu hội thoại trả về không khớp người nhận đã chọn.";
            }
            setConvReplyReady("");
            return;
          }

          if (convTitle) convTitle.textContent = `Hội thoại: ${c.customer_name || convId}`;
          if (convMeta) {
            convMeta.textContent = `Kênh: ${c.channel_type || "-"} · Nick: ${c.account_id || "-"} · Quyền: ${c.handoff_state || "-"} · Nguồn: ${c.source_tag || "trực tiếp"}`;
          }
          if (convMsgsBox) {
            modalMessages = mergeMessagesById([], data.messages || [], "replace");
            modalHasMore = Boolean(data.has_more);
            modalNextCursor = data.next_cursor || "";
            renderModalMessages({ preserveScroll: false, scrollToBottom: true });
          }
          setConvReplyReady(convId);
        } catch (err) {
          if (myGen !== convRequestGen || (err && err.name === "AbortError")) return;
          if (convTitle) convTitle.textContent = "Không thể tải hội thoại";
          if (convMeta) convMeta.textContent = "";
          if (convMsgsBox) convMsgsBox.textContent = "Không thể tải lịch sử tin nhắn. Hãy thử lại.";
          setConvReplyReady("");
        }
      });
    }
  }

  /* ==================== Spec-Card Studio Live Preview (/ai-hub?tab=speccard) ==================== */
  const scStudio = $("#spec-card-studio");
  if (scStudio) {
    const skuSel = $("#sc-sku");
    const personaSel = $("#sc-persona");
    const promoInp = $("#sc-promo");
    const previewImg = $("#sc-preview-img");
    const previewBtn = $("#sc-preview-btn");
    const dlLink = $("#sc-download-link");
    const scStatus = $("#sc-status");

    const buildUrl = (download = false) => {
      const sku = skuSel ? skuSel.value : "";
      const persona = personaSel ? personaSel.value : "sale_1";
      const promo = promoInp ? promoInp.value.trim() : "";
      const params = new URLSearchParams({ persona_id: persona });
      if (promo) params.set("promo_code", promo);
      if (download) params.set("download", "1");
      return `/api/autosale/spec-card/${encodeURIComponent(sku)}?${params.toString()}`;
    };

    const refreshPreview = () => {
      if (!skuSel || !skuSel.value) {
        if (scStatus) scStatus.textContent = "Chưa có mã SKU CON_HANG trong kho để tạo Spec-Card.";
        return;
      }
      if (scStatus) scStatus.textContent = "Đang tạo ảnh Spec-Card từ dữ liệu kho...";
      if (previewImg) {
        previewImg.hidden = false;
        previewImg.src = buildUrl(false);
      }
      if (dlLink) dlLink.href = buildUrl(true);
    };

    if (previewImg) {
      previewImg.addEventListener("load", () => {
        if (scStatus) scStatus.textContent = "Đã tải ảnh Spec-Card khớp dữ liệu kho.";
      });
      previewImg.addEventListener("error", () => {
        previewImg.hidden = true;
        if (scStatus) {
          scStatus.textContent =
            "Không thể tạo ảnh Spec-Card (kho có thể đang cũ CATALOG_STALE hoặc mã máy không còn CON_HANG).";
        }
      });
    }

    if (previewBtn) previewBtn.addEventListener("click", refreshPreview);
    if (skuSel) skuSel.addEventListener("change", refreshPreview);
    if (personaSel) personaSel.addEventListener("change", refreshPreview);
    refreshPreview();
  }

  /* ==================== Sale Copilot Interactive Forms (/ai-hub?tab=copilot & /inbox) ==================== */
  function syncCopyButtonsForTarget(outEl) {
    if (!outEl || !outEl.id) return;
    const isReady = outEl.getAttribute("data-draft-state") === "ready";
    const expectedSel = `#${outEl.id}`;
    for (const btn of $$("[data-copy-target]")) {
      if (btn.getAttribute("data-copy-target") === expectedSel) {
        btn.disabled = !isReady;
      }
    }
  }

  const copilotRoot = $("#copilot-root");
  if (copilotRoot) {
    const csrfVal = copilotRoot.getAttribute("data-csrf") || "";
    const wireCopilot = (formId, endpoint, outId) => {
      const form = $(formId);
      const out = $(outId);
      if (!form || !out) return;
      const submitBtn = form.querySelector('button[type="submit"]');
      if (!out.hasAttribute("data-draft-state")) {
        out.setAttribute("data-draft-state", "idle");
      }
      syncCopyButtonsForTarget(out);

      let copilotReqGen = 0;
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (submitBtn && submitBtn.disabled) return;
        copilotReqGen += 1;
        const myGen = copilotReqGen;
        if (submitBtn) {
          submitBtn.disabled = true;
          submitBtn.setAttribute("aria-busy", "true");
        }
        out.setAttribute("data-draft-state", "loading");
        out.removeAttribute("data-draft-text");
        out.textContent = "Đang tính toán từ dữ liệu kho...";
        syncCopyButtonsForTarget(out);

        const fd = new FormData(form);
        fd.set("csrf_token", csrfVal);
        try {
          const res = await fetch(endpoint, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          let data = null;
          try {
            data = await res.json();
          } catch (_) {
            data = null;
          }
          if (myGen !== copilotReqGen) return;
          if (!res.ok) {
            const errDetail = (data && (data.detail || data.error)) || `HTTP ${res.status}`;
            out.setAttribute("data-draft-state", "error");
            out.removeAttribute("data-draft-text");
            out.textContent = `Lỗi hệ thống (${res.status}): ${errDetail}`;
          } else if (data && data.ok === true && typeof data.copy_text === "string" && data.copy_text.trim()) {
            const draftText = data.copy_text.trim();
            out.setAttribute("data-draft-state", "ready");
            out.setAttribute("data-draft-text", draftText);
            out.textContent = draftText;
          } else {
            out.setAttribute("data-draft-state", "error");
            out.removeAttribute("data-draft-text");
            out.textContent = `Lỗi dữ liệu: ${(data && (data.error || data.detail)) || "Không hợp lệ"}`;
          }
          syncCopyButtonsForTarget(out);
        } catch (_) {
          if (myGen !== copilotReqGen) return;
          out.setAttribute("data-draft-state", "error");
          out.removeAttribute("data-draft-text");
          out.textContent = "Không thể kết nối tới Copilot API. Vui lòng thử lại.";
          syncCopyButtonsForTarget(out);
        } finally {
          if (myGen === copilotReqGen && submitBtn) {
            submitBtn.disabled = false;
            submitBtn.removeAttribute("aria-busy");
          }
        }
      });
    };
    wireCopilot("#copilot-compare-form", "/api/autosale/copilot/compare", "#copilot-compare-out");
    wireCopilot("#copilot-installment-form", "/api/autosale/copilot/installment", "#copilot-installment-out");
    wireCopilot("#copilot-tradein-form", "/api/autosale/copilot/tradein", "#copilot-tradein-out");
  }

  /* ==================== Copy Draft Only (Never Auto-Send) & Anti-Double-Submit ==================== */
  async function copyDraftToClipboard(text) {
    const clean = (text || "").trim();
    if (!clean) {
      showToast("Chưa có nội dung nháp để sao chép.");
      return false;
    }
    if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
      showToast("Trình duyệt không hỗ trợ Clipboard API — hãy bôi đen nội dung nháp và sao chép thủ công (Ctrl+C).");
      return false;
    }
    try {
      await navigator.clipboard.writeText(clean);
      showToast("Đã sao chép bản nháp — dán vào Inbox để kiểm tra trước khi gửi (KHÔNG tự động gửi).");
      return true;
    } catch (_) {
      showToast("Không thể truy cập clipboard — hãy bôi đen nội dung nháp và sao chép thủ công (Ctrl+C).");
      return false;
    }
  }

  for (const btn of $$("[data-copy-target]")) {
    btn.addEventListener("click", () => {
      const sel = btn.getAttribute("data-copy-target");
      const targetEl = sel ? $(sel) : null;
      if (!targetEl) {
        showToast("Chưa có nội dung nháp để sao chép.");
        return;
      }
      const state = targetEl.getAttribute("data-draft-state");
      if (state !== "ready") {
        if (state === "loading") {
          showToast("Đang tải bản nháp — vui lòng đợi kết quả xong trước khi sao chép.");
        } else if (state === "error") {
          showToast("Không thể sao chép vì kết quả đang lỗi — hãy tạo nháp lại.");
        } else {
          showToast("Chưa có bản nháp hợp lệ để sao chép — hãy tạo kết quả thành công trước.");
        }
        return;
      }
      const draft = targetEl.getAttribute("data-draft-text") || targetEl.textContent || "";
      copyDraftToClipboard(draft);
    });
  }

  for (const btn of $$("[data-copy-text]")) {
    btn.addEventListener("click", () => {
      copyDraftToClipboard(btn.getAttribute("data-copy-text") || "");
    });
  }

  /* ==================== KB Retrieval Diagnostics (/ai-hub?tab=memory) ==================== */
  const kbDiagForm = $("#kb-diagnose-form");
  const kbDiagOut = $("#kb-diagnose-out");
  if (kbDiagForm && kbDiagOut) {
    kbDiagForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = kbDiagForm.querySelector('button[type="submit"]');
      if (btn) {
        btn.disabled = true;
        btn.setAttribute("aria-busy", "true");
      }
      kbDiagOut.textContent = "Đang chẩn đoán truy xuất Semantic KB...";
      const fd = new FormData(kbDiagForm);
      fd.set("csrf_token", kbDiagForm.getAttribute("data-csrf") || "");
      try {
        const res = await fetch("/api/autosale/kb/diagnose", {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const data = await res.json();
        if (!res.ok || !data || !data.ok) {
          kbDiagOut.textContent = `Lỗi chẩn đoán: ${(data && (data.detail || data.error)) || `HTTP ${res.status}`}`;
        } else {
          const lines = [
            `Chẩn đoán: ${data.diagnosis} · Tổng mẫu đã duyệt: ${data.total_approved_examples} · Thời gian: ${data.timings_ms ? data.timings_ms.total : 0}ms`,
          ];
          if (data.expected) {
            lines.push(`Kỳ vọng "${data.expected.expected_text}": ${data.expected.verdict}`);
          }
          if (Array.isArray(data.results) && data.results.length > 0) {
            lines.push("");
            for (const r of data.results) {
              const tag = r.passed_threshold ? "PASS" : "BELOW_THRESHOLD";
              lines.push(`#${r.rank} [${tag} · ${(r.similarity * 100).toFixed(1)}% · ${r.category}] Khách: ${r.customer_question} -> CitiLap: ${r.sale_answer}`);
            }
          } else {
            lines.push("Không có mẫu KB nào khớp với truy vấn này.");
          }
          kbDiagOut.textContent = lines.join("\n");
        }
      } catch (_) {
        kbDiagOut.textContent = "Không thể kết nối tới API chẩn đoán KB.";
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.removeAttribute("aria-busy");
        }
      }
    });
  }

  /* ==================== Pancake-Style 3-Column Live Inbox (/inbox) ==================== */
  const pkRoot = $("#pancake-inbox-root");
  if (pkRoot) {
    const pkCsrf = pkRoot.getAttribute("data-csrf") || "";
    const pkConvList = $("#pk-conv-list");
    const outsideFilter = $("#pk-outside-filter");
    const pkNameEl = $("#pk-active-name");
    const pkChannelEl = $("#pk-active-channel");
    const pkHandoffEl = $("#pk-active-handoff");
    const pkSubEl = $("#pk-active-sub");
    const pkCwLink = $("#pk-open-cw-thread");
    const pkSuggestBtn = $("#pk-ai-suggest-btn");
    const pkInlineAiDraftBtn = $("#pk-inline-ai-draft-btn");
    const pkMsgsBox = $("#pk-live-messages");
    if (pkMsgsBox) pkMsgsBox.style.overflowAnchor = "none";
    const pkReplyForm = $("#pk-live-reply-form");
    const pkReplyInput = $("#pk-live-reply-input");
    const pkSendBtn = $("#pk-live-send-btn");
    const pkComposerSourceBadge = $("#pk-composer-source-badge");
    let liveAuthorizedAccountIds = null; // Set<string> once confirmed by /api/inbox/live
    const getAuthorizedAccountsState = () => {
      if (liveAuthorizedAccountIds !== null) {
        return { loaded: true, ids: liveAuthorizedAccountIds };
      }
      const domLoaded = pkRoot.getAttribute("data-accounts-loaded") === "1";
      const ids = new Set();
      for (const btn of $$("[data-pk-rail-account]")) {
        const v = (btn.getAttribute("data-pk-rail-account") || "").trim();
        if (v) ids.add(v);
      }
      if (pkFilterAccountSel) {
        for (const opt of Array.from(pkFilterAccountSel.options || [])) {
          const v = String(opt.value || "").trim();
          if (v) ids.add(v);
        }
      }
      if (domLoaded || ids.size > 0) {
        return { loaded: true, ids };
      }
      return { loaded: false, ids };
    };
    const sanitizeActiveAccountFilter = (notify = true) => {
      const authState = getAuthorizedAccountsState();
      if (!authState.loaded) return false;
      const curAcc = (pkRoot.getAttribute("data-account-filter") || "").trim();
      if (!curAcc || authState.ids.has(curAcc)) return false;
      pkRoot.setAttribute("data-account-filter", "");
      if (pkFilterAccountSel) pkFilterAccountSel.value = "";
      if (notify) showToast("Đã bỏ bộ lọc tài khoản không còn quyền truy cập.");
      return true;
    };
    const updateActiveSubline = (info) => {
      if (!pkSubEl) return;
      const row = selectedConvId ? findConvRow(selectedConvId) : null;
      const acc = String((info && info.account) || (row && row.getAttribute("data-conv-account")) || "").trim();
      const src = String((info && info.source) || (row && row.getAttribute("data-conv-source")) || "trực tiếp").trim();
      const hasExplicitConfirmed = Boolean(info && info.assignedConfirmed !== undefined);
      const confirmed = hasExplicitConfirmed
        ? Boolean(info.assignedConfirmed)
        : Boolean((info && info.assignedName !== undefined) || row);
      const assignee = confirmed
        ? String(
          (info && info.assignedName !== undefined
            ? info.assignedName
            : (row && row.getAttribute("data-conv-assigned-name"))) || ""
        ).trim()
        : "";
      if (!acc && !selectedConvId) {
        pkSubEl.textContent = "Tất cả tin nhắn đồng bộ 2 chiều với Chatwoot";
        return;
      }
      const assigneeLabel = confirmed ? (assignee || "Chưa gán") : "Chưa xác minh";
      pkSubEl.textContent = `Tài khoản gửi: ${acc || "—"} · Phụ trách: ${assigneeLabel} · Nguồn: ${src || "trực tiếp"}`;
    };
    const renderComposerSourceBadge = (sourceRefs, sendBlockReason) => {
      if (!pkComposerSourceBadge) return;
      if (typeof composerMode !== "undefined" && composerMode === "note") {
        pkComposerSourceBadge.hidden = false;
        pkComposerSourceBadge.classList.remove("is-verified", "is-unverified");
        pkComposerSourceBadge.classList.add("is-internal-note-badge");
        pkComposerSourceBadge.textContent = "🔒 Ghi chú nội bộ · Không gửi tới khách";
        return;
      }
      pkComposerSourceBadge.classList.remove("is-internal-note-badge");
      if (sourceRefs && typeof sourceRefs === "object") {
        const verified = Boolean(sourceRefs.verified);
        const label = String(sourceRefs.badge_text || "").trim()
          || [sourceRefs.channel_label, sourceRefs.connection_label || sourceRefs.account_name].filter(Boolean).join(" · ");
        if (label) {
          pkComposerSourceBadge.hidden = false;
          pkComposerSourceBadge.classList.toggle("is-verified", verified);
          pkComposerSourceBadge.classList.toggle("is-unverified", !verified);
          const prefix = verified ? "✓ Gửi bằng: " : "⚠ Nguồn chưa xác minh: ";
          const suffix = (!verified && sendBlockReason) ? ` — ${sendBlockReason}` : "";
          pkComposerSourceBadge.textContent = `${prefix}${label}${suffix}`;
          return;
        }
      }
      if (loadedConvMeta && loadedConvId && loadedConvId === selectedConvId) {
        const fbCh = String(loadedConvMeta.channel_short || "").trim();
        const fbAcc = String(loadedConvMeta.account_name || "").trim();
        const fbLabel = [fbCh, fbAcc].filter(Boolean).join(" · ");
        if (fbLabel) {
          pkComposerSourceBadge.hidden = false;
          pkComposerSourceBadge.classList.remove("is-verified");
          pkComposerSourceBadge.classList.add("is-unverified");
          pkComposerSourceBadge.textContent = `Tài khoản gửi: ${fbLabel}`;
          return;
        }
      }
      pkComposerSourceBadge.hidden = true;
      pkComposerSourceBadge.textContent = "";
    };
    const pkOutcomeForm = $("#pk-outcome-form");
    const pkOutcomeSelect = $("#pk-outcome-select");
    const pkOrderInput = $("#pk-order-code");
    const pkAssignSaleForm = $("#pk-assign-sale-form");
    const pkAssignSaleSelect = $("#pk-assign-sale-select");
    const pkAssignSaleBtn = $("#pk-assign-sale-btn");
    const pkAssignHandoffVersion = $("#pk-assign-handoff-version");
    const pkSaleAssignBadge = $("#pk-sale-assign-badge");
    const pkSalePresenceHint = $("#pk-sale-presence-hint");
    const bulkSelectedConvIds = new Set();
    const SAVED_VIEWS_META_KEY = "citilap_saved_views_scope_v1";
    const getSavedViewsScope = () => {
      const origin = (typeof window !== "undefined" && window.location && window.location.origin)
        ? window.location.origin
        : (pkRoot.getAttribute("data-server-origin") || "local");
      const actor = pkRoot.getAttribute("data-actor-id") || "usr_master_owner";
      return `${origin}::${actor}`;
    };
    const clearLocalSavedViewsCache = () => {
      try {
        if (typeof window !== "undefined" && window.localStorage) {
          for (const k of Object.keys(window.localStorage)) {
            if (k.startsWith("citilap_saved_views_")) {
              window.localStorage.removeItem(k);
            }
          }
        }
      } catch (_) {
        /* ignore storage errors */
      }
      const listEl = $("#pk-saved-views-list");
      if (listEl) {
        listEl.replaceChildren();
        const small = document.createElement("small");
        small.className = "pk-rail-empty";
        small.textContent = "Chưa có bộ lọc đã lưu.";
        listEl.appendChild(small);
      }
    };

    const pkHandoverWarning = $("#pk-handover-warning");
    const pkNoteComposerForm = $("#pk-internal-note-composer-form");
    const pkNoteComposerInput = $("#pk-internal-note-composer");
    const pkNoteComposerSubmitBtn = $("#pk-internal-note-submit-btn");
    const convNoteDrafts = new Map();
    const submittingNoteConvIds = new Set();
    let composerMode = "public"; // "public" | "note"

    const getNoteDraftStorageKey = () => `citilap_inbox_note_drafts_v1:${getSavedViewsScope()}`;
    const loadPersistedNoteDrafts = () => {
      convNoteDrafts.clear();
      try {
        const st = window.sessionStorage;
        if (!st) return;
        const raw = st.getItem(getNoteDraftStorageKey());
        if (!raw) return;
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object" && parsed.drafts && typeof parsed.drafts === "object") {
          for (const [cid, txt] of Object.entries(parsed.drafts)) {
            if (cid && typeof txt === "string" && txt.trim()) {
              convNoteDrafts.set(cid, txt.slice(0, 10000));
            }
          }
        }
      } catch (_) {
        /* ignore malformed note draft storage */
      }
    };
    const persistNoteDraftsToStorage = () => {
      try {
        const st = window.sessionStorage;
        if (!st) return;
        const key = getNoteDraftStorageKey();
        if (convNoteDrafts.size === 0) {
          st.removeItem(key);
          return;
        }
        const obj = {};
        for (const [cid, txt] of Array.from(convNoteDrafts.entries()).slice(-25)) {
          if (cid && typeof txt === "string" && txt.trim()) obj[cid] = txt.slice(0, 10000);
        }
        if (Object.keys(obj).length === 0) st.removeItem(key);
        else st.setItem(key, JSON.stringify({ v: 1, drafts: obj }));
      } catch (_) {
        /* ignore storage errors */
      }
    };
    const clearLocalNoteDraftsCache = () => {
      convNoteDrafts.clear();
      if (pkNoteComposerInput) pkNoteComposerInput.value = "";
      try {
        if (typeof window !== "undefined" && window.sessionStorage) {
          for (const k of Object.keys(window.sessionStorage)) {
            if (k.startsWith("citilap_inbox_note_drafts_v1:")) {
              window.sessionStorage.removeItem(k);
            }
          }
        }
      } catch (_) {
        /* ignore */
      }
    };
    const saveCurrentNoteDraft = (convId) => {
      if (!convId || !pkNoteComposerInput) return;
      const val = pkNoteComposerInput.value || "";
      if (val.trim()) convNoteDrafts.set(convId, val);
      else convNoteDrafts.delete(convId);
      persistNoteDraftsToStorage();
    };
    const restoreNoteDraftForConv = (convId) => {
      if (!pkNoteComposerInput) return;
      pkNoteComposerInput.value = (convId && convNoteDrafts.get(convId)) || "";
    };
    const syncNoteComposerControls = () => {
      const hasConv = Boolean(selectedConvId);
      const isSubmitting = hasConv && submittingNoteConvIds.has(selectedConvId);
      if (pkNoteComposerInput) pkNoteComposerInput.disabled = !hasConv || isSubmitting;
      if (pkNoteComposerSubmitBtn) {
        pkNoteComposerSubmitBtn.disabled = !hasConv || isSubmitting;
        if (isSubmitting) pkNoteComposerSubmitBtn.setAttribute("aria-busy", "true");
        else pkNoteComposerSubmitBtn.removeAttribute("aria-busy");
      }
    };
    loadPersistedNoteDrafts();

    const syncAssignSaleUiFromRow = (row, convId) => {
      const enabled = Boolean(convId);
      if (pkAssignSaleForm) {
        pkAssignSaleForm.setAttribute("action", enabled ? `/api/chat/${encodeURIComponent(convId)}/assign-sale` : "");
      }
      if (pkAssignSaleSelect) pkAssignSaleSelect.disabled = !enabled;
      if (pkAssignSaleBtn) pkAssignSaleBtn.disabled = !enabled;
      if (pkAssignHandoffVersion) {
        const hv = row ? (row.getAttribute("data-conv-handoff-version") || "") : "";
        pkAssignHandoffVersion.value = hv;
      }
      if (!row) {
        if (pkSaleAssignBadge) pkSaleAssignBadge.textContent = "Chưa xác minh phụ trách";
        if (pkSalePresenceHint) pkSalePresenceHint.hidden = true;
        if (pkHandoverWarning) {
          pkHandoverWarning.hidden = true;
          pkHandoverWarning.textContent = "";
        }
        return;
      }
      const asgnUid = row.getAttribute("data-conv-assigned-uid") || "";
      const asgnName = row.getAttribute("data-conv-assigned-name") || "";
      const isNight = row.getAttribute("data-conv-night-queued") === "1";
      const typingNames = row.getAttribute("data-conv-typing-names") || "";
      const currentActorId = pkRoot.getAttribute("data-actor-id") || "usr_master_owner";
      if (pkSaleAssignBadge) {
        pkSaleAssignBadge.textContent = asgnName
          ? `Phụ trách: ${asgnName}`
          : (isNight ? "Hàng đợi ca đêm" : "Chưa gán Sale riêng");
      }
      if (convId && convId === selectedConvId) {
        updateActiveSubline({
          account: row.getAttribute("data-conv-account") || "",
          assignedName: asgnName,
          assignedConfirmed: true,
          source: row.getAttribute("data-conv-source") || "trực tiếp",
        });
      }
      if (pkAssignSaleSelect && asgnUid && pkAssignSaleSelect.querySelector(`option[value="${CSS.escape(asgnUid)}"]`)) {
        pkAssignSaleSelect.value = asgnUid;
      }
      if (pkSalePresenceHint) {
        if (typingNames) {
          pkSalePresenceHint.textContent = `Đồng nghiệp ${typingNames} đang gõ trên CitiLap Desk...`;
          pkSalePresenceHint.hidden = false;
        } else {
          pkSalePresenceHint.hidden = true;
        }
      }
      if (pkHandoverWarning) {
        const warnings = [];
        if (typingNames) {
          warnings.push(`⚠ Đồng nghiệp ${typingNames} đang gõ — tránh trả lời trùng.`);
        }
        if (asgnUid && asgnUid !== currentActorId && asgnName) {
          warnings.push(`Đang do ${asgnName} phụ trách — cân nhắc bàn giao trước khi gửi.`);
        }
        if (warnings.length > 0) {
          pkHandoverWarning.textContent = warnings.join(" ");
          pkHandoverWarning.hidden = false;
        } else {
          pkHandoverWarning.hidden = true;
          pkHandoverWarning.textContent = "";
        }
      }
    };

    const syncAssignSaleUiFromConvMeta = (c, convId) => {
      const row = findConvRow(convId);
      const hasConfirmedAssignment = Boolean(c && Object.prototype.hasOwnProperty.call(c, "assignment"));
      const acc = String((c && c.account_name) || (row && row.getAttribute("data-conv-account")) || "").trim();
      const src = String((c && c.source_tag) || (row && row.getAttribute("data-conv-source")) || "trực tiếp").trim();
      if (hasConfirmedAssignment) {
        const asgn = (c.assignment && typeof c.assignment === "object") ? c.assignment : null;
        const asgnUid = asgn && asgn.assigned_user_id ? String(asgn.assigned_user_id) : "";
        const asgnName = asgn && asgn.assigned_display_name ? String(asgn.assigned_display_name).trim() : "";
        const isNight = Boolean(asgn && asgn.is_night_shift_queued);
        if (row) {
          row.setAttribute("data-conv-assigned-uid", asgnUid);
          row.setAttribute("data-conv-assigned-name", asgnName);
          row.setAttribute("data-conv-night-queued", isNight ? "1" : "0");
          const asgnPill = row.querySelector("[data-conv-assignee-pill]");
          if (asgnPill) {
            asgnPill.textContent = asgnName ? `Sale: ${asgnName}` : "";
            asgnPill.hidden = !asgnName;
          }
          const nightPill = row.querySelector("[data-conv-night-pill]");
          if (nightPill) nightPill.hidden = !isNight;
        }
        if (pkAssignSaleForm) {
          pkAssignSaleForm.setAttribute("action", convId ? `/api/chat/${encodeURIComponent(convId)}/assign-sale` : "");
        }
        if (pkAssignSaleSelect) {
          pkAssignSaleSelect.disabled = !convId;
          if (asgnUid && pkAssignSaleSelect.querySelector(`option[value="${CSS.escape(asgnUid)}"]`)) {
            pkAssignSaleSelect.value = asgnUid;
          }
        }
        if (pkAssignSaleBtn) pkAssignSaleBtn.disabled = !convId;
        if (pkSaleAssignBadge) {
          pkSaleAssignBadge.textContent = asgnName
            ? `Phụ trách: ${asgnName}`
            : (isNight ? "Hàng đợi ca đêm" : asgn?.assignment_reason === "waiting_capacity"
              ? "⚠ Chờ Sale đủ điều kiện" : "Chưa gán Sale riêng");
        }
        const typingNames = row ? (row.getAttribute("data-conv-typing-names") || "") : "";
        const currentActorId = pkRoot.getAttribute("data-actor-id") || "usr_master_owner";
        if (pkHandoverWarning) {
          const warnings = [];
          if (asgn?.assignment_reason === "waiting_capacity") warnings.push("⚠ Chưa có Sale đủ điều kiện nhận hội thoại.");
          if (typingNames) warnings.push(`⚠ Đồng nghiệp ${typingNames} đang gõ — tránh trả lời trùng.`);
          if (asgnUid && asgnUid !== currentActorId && asgnName) {
            warnings.push(`Đang do ${asgnName} phụ trách — cân nhắc bàn giao trước khi gửi.`);
          }
          if (warnings.length > 0) {
            pkHandoverWarning.textContent = warnings.join(" ");
            pkHandoverWarning.hidden = false;
          } else {
            pkHandoverWarning.hidden = true;
            pkHandoverWarning.textContent = "";
          }
        }
        updateActiveSubline({
          account: acc,
          assignedName: asgnName,
          assignedConfirmed: true,
          source: src,
        });
        return;
      }
      if (row) {
        updateActiveSubline({
          account: acc,
          assignedName: row.getAttribute("data-conv-assigned-name") || "",
          assignedConfirmed: true,
          source: src,
        });
        return;
      }
      syncAssignSaleUiFromRow(null, convId);
      updateActiveSubline({
        account: acc,
        assignedConfirmed: false,
        source: src,
      });
    };

    pkAssignSaleForm?.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!selectedConvId) return;
      const targetConvId = selectedConvId;
      if (pkAssignHandoffVersion && !pkAssignHandoffVersion.value) {
        const curRow = pkConvList?.querySelector(`[data-pk-conv-item="${CSS.escape(targetConvId)}"]`);
        if (curRow) {
          pkAssignHandoffVersion.value = curRow.getAttribute("data-conv-handoff-version") || "";
        }
      }
      const fd = new FormData(pkAssignSaleForm);
      if (!fd.get("expected_handoff_version")) {
        fd.delete("expected_handoff_version");
      }
      try {
        if (pkAssignSaleBtn) pkAssignSaleBtn.disabled = true;
        const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/assign-sale`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const data = await res.json();
        if (res.status === 409) {
          showToast(data?.detail || "Hội thoại vừa được người khác tiếp quản. Đang tải lại trạng thái mới...");
          pollInboxRealtime({ skipActiveConvReload: true });
          loadSelectedConversation(targetConvId, true);
          return;
        }
        if (!res.ok || !data?.ok) {
          showToast(data?.detail || "Không thể giao lại hội thoại.");
          return;
        }
        const row = pkConvList?.querySelector(`[data-pk-conv-item="${CSS.escape(targetConvId)}"]`);
        if (row && data.assignment) {
          row.setAttribute("data-conv-handoff", data.handoff_state || "");
          if (typeof data.handoff_version === "number") {
            row.setAttribute("data-conv-handoff-version", String(data.handoff_version));
          }
          row.setAttribute("data-conv-assigned-uid", data.assignment.assigned_user_id || "");
          row.setAttribute("data-conv-assigned-name", data.assignment.assigned_display_name || "");
          row.setAttribute("data-conv-night-queued", data.assignment.is_night_shift_queued ? "1" : "0");
          const asgnPill = row.querySelector("[data-conv-assignee-pill]");
          if (asgnPill) {
            asgnPill.hidden = !data.assignment.assigned_display_name;
            asgnPill.textContent = data.assignment.assigned_display_name ? `Sale: ${data.assignment.assigned_display_name}` : "";
          }
          const nightPill = row.querySelector("[data-conv-night-pill]");
          if (nightPill) nightPill.hidden = !data.assignment.is_night_shift_queued;
          if (targetConvId === selectedConvId) {
            syncHandoffButtonsUi(data.handoff_state || "");
            syncAssignSaleUiFromRow(row, targetConvId);
          }
        }
        showToast(data.assignment?.assigned_display_name ? `Đã giao cho ${data.assignment.assigned_display_name}.` : "Đã cập nhật người phụ trách.");
      } catch (_) {
        showToast("Lỗi kết nối khi giao hội thoại.");
      } finally {
        if (pkAssignSaleBtn) pkAssignSaleBtn.disabled = !selectedConvId;
      }
    });
    const pkMarkUnreadBtn = $("#pk-mark-unread-btn");
    const pkOperatorNameInp = $("#pk-operator-name");
    const pkSyncNowBtn = $("#pk-sync-now-btn");
    const pkWhoYouCountEl = $("#pk-who-you-count");
    const pkWhoAiCountEl = $("#pk-who-ai-count");
    const pkWhoOwnerCountEl = $("#pk-who-owner-count");
    const pkWhoStatusBar = $("#pk-who-status-bar");
    const pkWhoStatusLabel = $("#pk-who-status-label");
    const pkWhoStatusSentence = $("#pk-who-status-sentence");
    const pkAiWorkingBar = $("#pk-ai-working-bar");
    const pkAiWorkingText = $("#pk-ai-working-text");
    const pkAiActivityBar = $("#pk-ai-activity-bar");
    const pkAiActivityText = $("#pk-ai-activity-text");
    const pkAiActivityFixLink = $("#pk-ai-activity-fix-link");
    const pkAiDraftBanner = $("#pk-ai-draft-banner");
    const pkAiDraftTextEl = $("#pk-ai-draft-text");
    const pkAiDraftEditor = $("#pk-ai-draft-editor");
    const pkAiDraftRedoBtn = $("#pk-ai-draft-redo-btn");
    const pkAiDraftLearnWrap = $("#pk-ai-draft-learn-wrap");
    const pkAiDraftLearnChk = $("#pk-ai-draft-learn-chk");
    const editReason = $("#pk-ai-edit-reason");
    pkAiDraftLearnChk?.addEventListener("change", () => {
      if (editReason) editReason.disabled = !pkAiDraftLearnChk.checked;
    });
    const pkAiDraftUseBtn = $("#pk-ai-draft-use-btn");
    const pkAiDraftSendBtn = $("#pk-ai-draft-send-btn");
    const pkAiDraftDismissBtn = $("#pk-ai-draft-dismiss-btn");
    const pkCommentModeBar = $("#pk-comment-reply-mode-bar");
    const pkCommentModeBtns = $$("[data-pk-reply-mode]");
    const pkInlineImageInp = $("#pk-inline-image-input");
    const pkQuickUploadImgBtn = $("#pk-quick-upload-img-btn");
    const pkYieldSelect = $("#pk-yield-minutes-select");
    const pkCustProfileInput = $("#pk-customer-profile-input");
    const pkCustProfileMeta = $("#pk-customer-profile-meta");
    const pkCustProfileSaveBtn = $("#pk-customer-profile-save-btn");
    const pkCustProfileRefreshBtn = $("#pk-customer-profile-refresh-btn");
    const pkAiPauseReasonBox = $("#pk-ai-pause-reason-box");
    const pkExpandProfileBtn = $("#pk-expand-profile-btn");
    const pkLightbox = $("#pk-image-lightbox");
    const pkLightboxImg = $("#pk-lightbox-img");
    const pkLightboxCaption = $("#pk-lightbox-caption");
    const pkLightboxPrev = $("#pk-lightbox-prev");
    const pkLightboxNext = $("#pk-lightbox-next");
    const pkLightboxZoom = $("#pk-lightbox-zoom");
    const pkLightboxRaw = $("#pk-lightbox-open-raw");
    const pkToggleCrmBtn = $("#pk-toggle-crm-btn");
    const pkJumpLatestBtn = $("#pk-jump-latest-btn");
    const pkQuoteReturnBtn = $("#pk-quote-return-btn");
    const pkPinnedBar = $("#pk-pinned-bar");
    let quoteJumpReturn = null;
    let searchTimelineAnchor = null;
    let isComposerComposing = false;
    const syncQuoteReturnUi = () => {
      if (!pkQuoteReturnBtn) return;
      pkQuoteReturnBtn.hidden = !(
        (quoteJumpReturn && quoteJumpReturn.convId === selectedConvId)
        || (searchTimelineAnchor && searchTimelineAnchor.convId === selectedConvId)
      );
    };
    const pkReplyPreviewBar = $("#pk-reply-preview-bar");
    const pkReplyPreviewAuthor = $("#pk-reply-preview-author");
    const pkReplyPreviewExcerpt = $("#pk-reply-preview-excerpt");
    const pkReplyPreviewCancel = $("#pk-reply-preview-cancel");
    const pkReplyToIdInput = $("#pk-reply-to-id");
    const pkLoadMoreWrap = $("#pk-load-more-convs-wrap");
    const pkLoadMoreBtn = $("#pk-load-more-convs-btn");
    const pkFilterHandoffSel = $("#pk-filter-handoff");
    const pkFilterOutcomeSel = $("#pk-filter-outcome");
    const pkFilterAccountSel = $("#pk-filter-account");
    const pkSearchForm = $("#pk-search-form");
    const pkTotalConvCountEl = $("#pk-total-conv-count");
    const pkConvSearch = $("#pk-conv-search");
    const phoneDialog = $("#pk-phone");
    if (phoneDialog) {
      const nick = $("#pk-phone-account"), phone = $("#pk-phone-input");
      const status = $("#pk-phone-status"), submit = $("#pk-phone-submit"), open = $("#pk-phone-open");
      let ticket = null, pending = null;
      function resetPhone() {
        pending?.abort();
        pending = ticket = null;
        status.textContent = "";
        open.hidden = true;
        submit.disabled = !nick.value;
      }
      async function phoneRequest(path, body, apply) {
        resetPhone();
        const controller = pending = new AbortController();
        submit.disabled = true;
        status.textContent = "Đang kiểm tra…";
        try {
          const r = await fetch("/api/inbox/v2/" + path, {
            method: body ? "POST" : "GET", credentials: "same-origin", cache: "no-store",
            signal: controller.signal, redirect: "error",
            headers: body ? {"Content-Type": "application/json", "X-CSRF-Token": pkCsrf} : {},
            body: body ? JSON.stringify(body) : undefined
          });
          const data = await r.json();
          if (pending !== controller || !phoneDialog.open) return;
          if (!r.ok) {
            status.textContent = ({403:"Không có quyền tra cứu.", 410:"Kết quả đã hết hạn, hãy tra lại.",
              422:"Kiểm tra lại số điện thoại.", 429:"Đã đạt giới hạn tra cứu, hãy thử lại sau.",
              503:"Nick đang bận hoặc mất kết nối."})[r.status] || "Tra cứu không thành công.";
            return;
          }
          apply(data);
        } catch {
          if (pending === controller) status.textContent = "Không thể kết nối Bridge.";
        } finally {
          if (pending === controller) { pending = null; submit.disabled = !nick.value; }
        }
      }
      $("#pk-phone-start").addEventListener("click", () => {
        nick.replaceChildren(new Option("Chọn nick Zalo", ""));
        phone.value = "";
        phone.disabled = true;
        phoneDialog.showModal();
        phoneRequest("bootstrap", null, data => {
          for (const a of data.accounts) if (a.lookup_available) nick.add(new Option(a.name, a.id));
          if (nick.length === 2) nick.selectedIndex = 1;
          phone.disabled = nick.length < 2;
          status.textContent = phone.disabled ? "Chưa có nick quản lý trực tuyến được cấp quyền tra SĐT." : "";
          if (nick.value) phone.focus();
        });
      });
      nick.addEventListener("change", resetPhone);
      phone.addEventListener("input", resetPhone);
      $("#pk-phone-close").addEventListener("click", () => phoneDialog.close());
      phoneDialog.addEventListener("close", () => { resetPhone(); phone.value = ""; nick.replaceChildren(); });
      $("#pk-phone-form").addEventListener("submit", e => {
        e.preventDefault();
        if (!nick.value || pending) return;
        const request_id = crypto.getRandomValues(new Uint32Array(4)).join("-");
        phoneRequest("zalo/phone-lookups", {account_id:nick.value, phone:phone.value.trim(), request_id}, data => {
          if (data.account_id !== nick.value || data.status !== "FOUND" || !data.lookup_id) {
            status.textContent = "Không tìm thấy tài khoản Zalo.";
            return;
          }
          ticket = {account_id:nick.value, lookup_id:data.lookup_id};
          status.textContent = data.display_name || "Người dùng Zalo";
          open.hidden = false;
        });
      });
      open.addEventListener("click", () => {
        if (!ticket || pending || ticket.account_id !== nick.value) return;
        phoneRequest("zalo/open-conversation", ticket, data => {
          if (data.account_id === nick.value && data.conversation_id)
            location.assign("/inbox?conv=" + encodeURIComponent(data.conversation_id));
        });
      });
    }
    const handoffBtns = $$("[data-pk-set-handoff]");
    const unresolvedSend = $("#pk-unresolved-send");

    if (pkOperatorNameInp) {
      try {
        const savedSale = localStorage.getItem("citilap_operator_sale_name") || "";
        if (savedSale) pkOperatorNameInp.value = savedSale;
        pkOperatorNameInp.addEventListener("change", () => {
          localStorage.setItem("citilap_operator_sale_name", pkOperatorNameInp.value.trim());
        });
      } catch (_) {
        /* ignore storage restrictions */
      }
    }
    const getOperatorSaleName = () => (pkOperatorNameInp ? pkOperatorNameInp.value.trim() : "");

    let dismissedDraftSig = "";
    let selectedConvId = pkRoot.getAttribute("data-selected-conv") || "";
    let loadedConvId = "";
    let loadedConvMeta = null;
    let loadedMessages = [];
    const expandedMessages = new Set();
    let loadedHasMore = false;
    let loadedOldestCursor = "";
    let loadedLatestCursor = "";
    let loadedHasNewer = false;
    let loadedNewerCursor = "";
    let isDetachedHistoryView = false;
    let isLoadingOlder = false;
    let isLoadingNewer = false;
    let olderLoadGen = 0;
    let newerLoadGen = 0;
    let historyReturnGen = 0;
    let newerRead = null;
    let returnRead = null;
    let markReadGen = 0;
    let pendingAutoMarkReadConvId = "";
    let deferredMarkReadConvId = "";
    let userOpenedConvId = "";
    let unseenNewCount = 0;
    let activeReplyTo = null;
    const clearReplyToPreview = () => {
      activeReplyTo = null;
      if (pkReplyToIdInput) pkReplyToIdInput.value = "";
      if (pkReplyPreviewAuthor) pkReplyPreviewAuthor.textContent = "";
      if (pkReplyPreviewExcerpt) pkReplyPreviewExcerpt.textContent = "";
      if (pkReplyPreviewBar) {
        pkReplyPreviewBar.hidden = true;
        pkReplyPreviewBar.classList.remove("is-invalid");
        pkReplyPreviewBar.removeAttribute("data-reply-invalid");
      }
      if (typeof syncComposerControls === "function") syncComposerControls();
    };
    const invalidateActiveReplyTo = (convId, reason = "") => {
      const targetConv = String(convId || selectedConvId || "");
      if (!activeReplyTo) return;
      if (activeReplyTo.convId && targetConv && activeReplyTo.convId !== targetConv) return;
      const msg = String(reason || "").trim()
        || "Tin nhắn gốc không còn hợp lệ để trả lời — hãy hủy trích dẫn trước khi gửi tin thường.";
      activeReplyTo = {
        convId: targetConv,
        id: "",
        sender_name: "",
        excerpt: "",
        invalid: true,
        invalidReason: msg,
      };
      if (pkReplyToIdInput) pkReplyToIdInput.value = "";
      if (pkReplyPreviewAuthor) pkReplyPreviewAuthor.textContent = "Không thể trả lời tin nhắn gốc";
      if (pkReplyPreviewExcerpt) pkReplyPreviewExcerpt.textContent = msg;
      if (pkReplyPreviewBar) {
        pkReplyPreviewBar.hidden = false;
        pkReplyPreviewBar.classList.add("is-invalid");
        pkReplyPreviewBar.setAttribute("data-reply-invalid", "1");
      }
      if (typeof syncComposerControls === "function") syncComposerControls();
    };
    const resolveReplySenderLabel = (m, convMeta = loadedConvMeta) => {
      const origin = m.sender_origin || "CUSTOMER";
      const isGroupConv = Boolean(convMeta && convMeta.peer_kind === "GROUP");
      const rawSenderName = (m.sender_name && String(m.sender_name).trim()) ? String(m.sender_name).trim() : "";
      const senderId = (m.sender_id !== undefined && m.sender_id !== null) ? String(m.sender_id).trim() : "";
      const groupDisplayName = isGroupConv && convMeta && convMeta.customer_name
        ? String(convMeta.customer_name).trim()
        : "";
      const isPlaceholderGroupName = isGroupConv && origin === "CUSTOMER" && (
        !rawSenderName
        || rawSenderName === "Thành viên nhóm"
        || rawSenderName === "Chưa xác định người gửi"
        || (!senderId && groupDisplayName && rawSenderName === groupDisplayName)
      );
      const explicitSenderName = isPlaceholderGroupName ? "" : rawSenderName;
      const fallbackCustomer = isGroupConv
        ? "Thành viên nhóm"
        : ((convMeta && convMeta.customer_name) || (pkNameEl ? pkNameEl.textContent : "") || "Khách");
      const fallbackSale = (convMeta && convMeta.account_name) || "CitiLap";
      return explicitSenderName
        || (origin === "CUSTOMER" ? fallbackCustomer : origin === "AI" ? "Trợ lý AI" : fallbackSale)
        || "Tin nhắn gốc";
    };
    const setReplyToPreview = (target, convId = selectedConvId) => {
      if (!target || !target.id) {
        clearReplyToPreview();
        return;
      }
      if (
        isMessageRecalledClient(target)
        || isMessageDeletedClient(target)
        || isMessageFailedDeliveryClient(target)
        || target.can_quote === false
      ) {
        clearReplyToPreview();
        return;
      }
      const excerpt = formatInboxSnippetText(target.content_text || "", target);
      activeReplyTo = {
        selection: Symbol(),
        convId: String(convId || selectedConvId || ""),
        id: String(target.id),
        sender_name: String(target.sender_name || "Tin nhắn gốc").trim() || "Tin nhắn gốc",
        excerpt,
        invalid: false,
        invalidReason: "",
      };
      if (pkReplyToIdInput) pkReplyToIdInput.value = activeReplyTo.id;
      if (pkReplyPreviewAuthor) pkReplyPreviewAuthor.textContent = `Đang trả lời ${activeReplyTo.sender_name}`;
      if (pkReplyPreviewExcerpt) pkReplyPreviewExcerpt.textContent = activeReplyTo.excerpt;
      if (pkReplyPreviewBar) {
        pkReplyPreviewBar.hidden = false;
        pkReplyPreviewBar.classList.remove("is-invalid");
        pkReplyPreviewBar.removeAttribute("data-reply-invalid");
      }
      if (typeof syncComposerControls === "function") syncComposerControls();
    };
    const reconcileActiveReplyTo = (msgs, convMeta = loadedConvMeta) => {
      if (!activeReplyTo) return;
      if (activeReplyTo.convId && selectedConvId && activeReplyTo.convId !== selectedConvId) {
        clearReplyToPreview();
        return;
      }
      if (activeReplyTo.invalid === true) return;
      const targetConv = activeReplyTo.convId || selectedConvId || "";
      if (
        convMeta
        && (
          convMeta.ctdozlite_mode === "disabled"
          || convMeta.ctdozlite_mode === "text"
          || (convMeta.source_refs && convMeta.source_refs.verified === false)
        )
      ) {
        invalidateActiveReplyTo(
          targetConv,
          "Hội thoại không còn hỗ trợ trích dẫn — hãy hủy trích dẫn trước khi gửi tin thường.",
        );
        return;
      }
      const list = Array.isArray(msgs) ? msgs : [];
      const fresh = list.find((m) => m && String(m.id || "") === activeReplyTo.id);
      if (!fresh) {
        if (!loadedHasMore && !isDetachedHistoryView && !loadedHasNewer && loadedConvId === targetConv) {
          invalidateActiveReplyTo(
            targetConv,
            "Tin nhắn gốc không còn trong hội thoại — hãy hủy trích dẫn trước khi gửi tin thường.",
          );
        }
        return;
      }
      if (isMessageRecalledClient(fresh)) {
        invalidateActiveReplyTo(
          targetConv,
          "Tin nhắn gốc đã bị thu hồi — hãy hủy trích dẫn trước khi gửi tin thường.",
        );
        return;
      }
      if (
        isMessageDeletedClient(fresh)
        || isMessageFailedDeliveryClient(fresh)
        || fresh.can_quote === false
      ) {
        invalidateActiveReplyTo(
          targetConv,
          "Tin nhắn gốc không còn hợp lệ để trả lời — hãy hủy trích dẫn trước khi gửi tin thường.",
        );
        return;
      }
      const nextSender = resolveReplySenderLabel(fresh, convMeta);
      const nextExcerpt = formatInboxSnippetText(fresh.content_text || "", fresh);
      if (activeReplyTo.sender_name !== nextSender || activeReplyTo.excerpt !== nextExcerpt) {
        activeReplyTo = {
          ...activeReplyTo,
          sender_name: nextSender,
          excerpt: nextExcerpt,
        };
        if (pkReplyPreviewAuthor) pkReplyPreviewAuthor.textContent = `Đang trả lời ${activeReplyTo.sender_name}`;
        if (pkReplyPreviewExcerpt) pkReplyPreviewExcerpt.textContent = activeReplyTo.excerpt;
      }
    };
    if (pkReplyPreviewCancel) {
      pkReplyPreviewCancel.addEventListener("click", () => {
        clearReplyToPreview();
        if (pkReplyInput) pkReplyInput.focus();
      });
    }
    let livePollGen = 0;
    let appliedLivePollGen = 0;
    let renderedMessages = null;
    let loadingConvGen = 0;
    let activeRead = null;
    let historyRead = null;
    const startRead = () => typeof AbortController === "function" ? new AbortController() : null;
    const readSignal = controller => {
      if (typeof AbortSignal === "undefined" || !AbortSignal.timeout) return controller?.signal;
      const timeout = AbortSignal.timeout(15000);
      return controller && AbortSignal.any ? AbortSignal.any([controller.signal, timeout]) : timeout;
    };
    let isLoadingConv = false;
    let aiSuggestGen = 0;
    let aiSuggestInFlightConv = "";
    let handoffReqGen = 0;
    let displayedHandoffVersion = null;
    let crmExtrasGen = 0;
    let slashQueryGen = 0;
    let isSavingNote = false;
    let currentDraftInstruction = "";
    let currentOriginalDraftText = "";
    let commentReplyMode = "comment";
    let privateTargetId = "";
    let loadedCustProfileVersion = null;
    let isUploadingQuickMedia = false;
    let lightboxItems = [];
    let lightboxIdx = 0;
    let inboxListLimit = 60;
    let inboxHasMoreConvs = Boolean(pkLoadMoreWrap && !pkLoadMoreWrap.hidden);
    let isLoadingMoreConvs = false;
    let filterChangedPendingReselect = false;
    const sendingConvIds = new Set();
    const convDrafts = new Map();
    const isConvReadyForSend = (convId) =>
      Boolean(convId)
      && loadedConvId === convId
      && loadedConvMeta !== null
      && String(loadedConvMeta.id || "") === convId
      && loadedConvMeta?.ctdozlite_mode !== "disabled"
      && (!loadedConvMeta.source_refs || loadedConvMeta.source_refs.verified !== false);
    const lite = pkRoot.getAttribute("data-layout") === "lite";

    const findPanel = $("#pk-find-panel");
    const findOlder = $("#pk-find-older");
    const findRetry = $("#pk-find-retry");
    const findStatus = $("#pk-find-status");
    const findCountEl = $("#pk-find-count");
    const findPrevBtn = $("#pk-find-prev");
    const findNextBtn = $("#pk-find-next");
    const findQuery = $("#pk-find-query");
    const facts = $("#pk-customer-facts");
    const stockReply = $("#pk-stock-reply");
    const safeEnter = $("#pk-safe-enter");
    const FIND_MAX_AUTO_PAGES = 12;
    let findGeneration = 0;
    let findDebounceTimer = null;
    let findSearchRead = null;
    let findAroundRead = null;
    const createEmptyFindState = () => ({
      convId: "",
      query: "",
      results: [],
      currentIndex: -1,
      currentRemoved: false,
      nextCursor: null,
      hasMore: false,
      scannedTotal: 0,
      loading: false,
      error: "",
      retryAction: "",
      statusNote: "",
    });
    let findState = createEmptyFindState();
    const foldText = text => String(text || "").replace(/[đĐ]/g, "d").normalize("NFKD")
      .replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/\s+/g, " ").trim();
    const isMessageRecalledClient = (m) => Boolean(
      m && (m.is_recalled === true || m.recalled === true || String(m.content_kind || "").toUpperCase() === "RECALLED")
    );
    const isMessageDeletedClient = (m) => Boolean(
      m && (
        m.is_deleted === true
        || m.deleted === true
        || Boolean(m.deleted_at)
        || String(m.content_kind || "").toUpperCase() === "DELETED"
      )
    );
    const isMessageFailedDeliveryClient = (m) => {
      const ds = m && m.delivery_status ? String(m.delivery_status).toLowerCase() : "";
      return ds === "blocked" || ds === "failed" || ds === "uncertain";
    };
    let copyReadGen = 0;
    let copyRead = null;
    let mediaActionGen = 0;
    let mediaActionRead = null;
    const activeControlOwner = new WeakMap();
    const activeCopyControls = new Set();
    const activeMediaControls = new Set();
    // HTMLDialogElement.open changes synchronously, before the queued close event.
    const isClosedLightboxAction = (btn) => Boolean(btn && !pkLightbox?.open
      && (btn === pkLightboxCopyImg || btn === pkLightboxSaveImg));
    const computeActionControlDisabled = (btn) => {
      if (btn === pkLightboxCopyImg || btn === pkLightboxSaveImg) {
        const cur = lightboxItems[lightboxIdx];
        return !Boolean(cur && resolveSafeSameOriginBridgeMediaUrl(cur.src) && cur.msgId);
      }
      return false;
    };
    const acquireActionControl = (btn, ownerToken, poolSet, resetLabel = null) => {
      if (!btn) return;
      const prev = activeControlOwner.get(btn);
      if (prev && prev.poolSet) prev.poolSet.delete(btn);
      activeControlOwner.set(btn, { ownerToken, poolSet, resetLabel });
      poolSet.add(btn);
      btn.disabled = true;
    };
    const releaseActionControl = (btn, ownerToken) => {
      if (!btn) return;
      const entry = activeControlOwner.get(btn);
      if (!entry || entry.ownerToken !== ownerToken) return;
      activeControlOwner.delete(btn);
      entry.poolSet.delete(btn);
      if (entry.resetLabel !== null) btn.textContent = entry.resetLabel;
      btn.disabled = computeActionControlDisabled(btn);
    };
    const releaseAllControlsInPool = (poolSet) => {
      for (const btn of Array.from(poolSet)) {
        const entry = activeControlOwner.get(btn);
        activeControlOwner.delete(btn);
        poolSet.delete(btn);
        if (entry && entry.resetLabel !== null) btn.textContent = entry.resetLabel;
        btn.disabled = computeActionControlDisabled(btn);
      }
    };
    const cancelPendingCopyRead = () => {
      copyReadGen += 1;
      copyRead?.abort();
      copyRead = null;
      releaseAllControlsInPool(activeCopyControls);
    };
    const cancelPendingMediaAction = () => {
      mediaActionGen += 1;
      mediaActionRead?.abort();
      mediaActionRead = null;
      releaseAllControlsInPool(activeMediaControls);
    };
    const closeLightboxForReset = () => {
      lightboxItems = [];
      lightboxIdx = 0;
      pkLightboxImg?.removeAttribute("src");
      pkLightboxRaw?.removeAttribute("href");
      if (pkLightbox && pkLightbox.open && typeof pkLightbox.close === "function") {
        pkLightbox.close();
      }
    };
    const MAX_COPY_IMAGE_BYTES = 12 * 1024 * 1024;
    const MAX_SAVE_FILE_BYTES = 25 * 1024 * 1024;
    const MAX_COPY_IMAGE_DIM = 4096;
    const MAX_COPY_IMAGE_PIXELS = 16777216;
    const ALLOWED_COPY_IMAGE_MIMES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif", "image/avif"]);
    const isPngSignature = (u8) => Boolean(
      u8
      && u8.byteLength >= 8
      && u8[0] === 0x89 && u8[1] === 0x50 && u8[2] === 0x4e && u8[3] === 0x47
      && u8[4] === 0x0d && u8[5] === 0x0a && u8[6] === 0x1a && u8[7] === 0x0a
    );
    const collectAuthorizedBridgeMediaUrls = (msg) => {
      const urls = new Set();
      let hasAccessDenied = false;
      if (!msg || typeof msg !== "object") return { urls, hasAccessDenied };
      if (Array.isArray(msg.attachments)) {
        for (const att of msg.attachments) {
          if (!att || typeof att !== "object") continue;
          if (att.access_denied) {
            hasAccessDenied = true;
            continue;
          }
          for (const cand of [att.url, att.desk_url, att.thumb_url]) {
            const safe = resolveSafeSameOriginBridgeMediaUrl(cand);
            if (safe) urls.add(safe);
          }
        }
      }
      if (Array.isArray(msg.media_urls)) {
        for (const cand of msg.media_urls) {
          const safe = resolveSafeSameOriginBridgeMediaUrl(cand);
          if (safe) urls.add(safe);
        }
      }
      if (typeof msg.content_text === "string" && msg.content_text.includes("](")) {
        for (const m of msg.content_text.matchAll(/\]\(([^)\s]+)\)/g)) {
          const safe = resolveSafeSameOriginBridgeMediaUrl(m[1]);
          if (safe) urls.add(safe);
        }
      }
      return { urls, hasAccessDenied };
    };
    const readBoundedResponseBytes = async (res, maxBytes) => {
      const clHeader = res.headers?.get?.("Content-Length");
      if (clHeader !== null && clHeader !== undefined && String(clHeader).trim() !== "") {
        const cl = Number(clHeader);
        if (Number.isFinite(cl) && cl > maxBytes) {
          throw new Error("TOO_LARGE");
        }
      }
      if (res.body && typeof res.body.getReader === "function") {
        const reader = res.body.getReader();
        const chunks = [];
        let total = 0;
        try {
          while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            if (!value || !value.byteLength) continue;
            total += value.byteLength;
            if (total > maxBytes) {
              await reader.cancel().catch(() => {});
              throw new Error("TOO_LARGE");
            }
            chunks.push(value);
          }
        } finally {
          reader.releaseLock?.();
        }
        if (total === 0) throw new Error("EMPTY");
        const out = new Uint8Array(total);
        let offset = 0;
        for (const chunk of chunks) {
          out.set(chunk, offset);
          offset += chunk.byteLength;
        }
        return out;
      }
      const ab = await res.arrayBuffer();
      if (ab.byteLength > maxBytes) throw new Error("TOO_LARGE");
      if (ab.byteLength === 0) throw new Error("EMPTY");
      return new Uint8Array(ab);
    };
    const decodeAndConvertImageToPngBlob = async (bytes, mime) => {
      const srcBlob = new Blob([bytes], { type: mime });
      let bitmap = null;
      let fallbackImg = null;
      let fallbackUrl = "";
      try {
        let width = 0;
        let height = 0;
        if (typeof createImageBitmap === "function") {
          bitmap = await createImageBitmap(srcBlob);
          width = Number(bitmap.width || 0);
          height = Number(bitmap.height || 0);
        } else {
          fallbackUrl = URL.createObjectURL(srcBlob);
          fallbackImg = await new Promise((resolve, reject) => {
            const im = new Image();
            im.onload = () => resolve(im);
            im.onerror = () => reject(new Error("DECODE_FAILED"));
            im.src = fallbackUrl;
          });
          width = Number(fallbackImg.naturalWidth || fallbackImg.width || 0);
          height = Number(fallbackImg.naturalHeight || fallbackImg.height || 0);
        }
        if (
          !width
          || !height
          || width > MAX_COPY_IMAGE_DIM
          || height > MAX_COPY_IMAGE_DIM
          || width * height > MAX_COPY_IMAGE_PIXELS
        ) {
          throw new Error("DIM_EXCEEDED");
        }
        if (mime === "image/png" && isPngSignature(bytes)) {
          return srcBlob;
        }
        const canvas = document.createElement("canvas");
        canvas.width = width;
        canvas.height = height;
        const ctx = canvas.getContext("2d");
        if (!ctx) throw new Error("CANVAS_UNAVAILABLE");
        ctx.drawImage(bitmap || fallbackImg, 0, 0);
        const pngBlob = await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
        if (!pngBlob || !pngBlob.size) throw new Error("ENCODE_FAILED");
        if (pngBlob.size > MAX_COPY_IMAGE_BYTES) throw new Error("TOO_LARGE");
        return pngBlob;
      } finally {
        if (bitmap && typeof bitmap.close === "function") bitmap.close();
        if (fallbackUrl) URL.revokeObjectURL(fallbackUrl);
      }
    };
    const sanitizeDownloadFilename = (rawName, contentType) => {
      const base = String(rawName || "tep-dinh-kem")
        .replace(/[/\\:*?"<>|\x00-\x1f]/g, "_")
        .replace(/\.{2,}/g, ".")
        .replace(/^\.+|\.+$/g, "")
        .trim()
        .slice(0, 120) || "tep-dinh-kem";
      const mime = String(contentType || "").split(";")[0].trim().toLowerCase();
      const extMap = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "image/avif": ".avif",
        "application/pdf": ".pdf",
        "text/plain": ".txt",
      };
      const expectedExt = extMap[mime] || "";
      if (expectedExt && !/\.[A-Za-z0-9]{1,8}$/.test(base)) {
        return `${base}${expectedExt}`;
      }
      return base;
    };
    const writeBytesToWritableSafely = async (writable, bytes, isStale) => {
      if (!writable) throw new Error("writable");
      if (isStale()) {
        await writable.abort?.().catch(() => {});
        return false;
      }
      if (typeof writable.write === "function") {
        try {
          await writable.write(bytes);
          if (isStale()) {
            await writable.abort?.().catch(() => {});
            return false;
          }
          await writable.close();
          return true;
        } catch (writeErr) {
          await writable.abort?.().catch(() => {});
          throw writeErr;
        }
      }
      if (typeof writable.getWriter === "function") {
        const writer = writable.getWriter();
        try {
          if (isStale()) {
            await writer.abort().catch(() => {});
            return false;
          }
          await writer.write(bytes);
          if (isStale()) {
            await writer.abort().catch(() => {});
            return false;
          }
          await writer.close();
          return true;
        } catch (writeErr) {
          await writer.abort().catch(() => {});
          throw writeErr;
        } finally {
          writer.releaseLock?.();
        }
      }
      throw new Error("writable");
    };
    const SENSITIVE_URL_PARAM_RE = /^(?:token|access[_-]?token|id[_-]?token|refresh[_-]?token|auth[_-]?token|api[_-]?token|media[_-]?token|download[_-]?token|attachment[_-]?token|bearer|auth|authorization|x[_-]?auth[_-]?token|session|session[_-]?id|sessionid|sid|sig|signature|x[_-]?(?:amz|goog)[_-]?(?:signature|credential|security[_-]?token)|cookie|credential|credentials|secret|client[_-]?secret|api[_-]?key|apikey|key|zpw[_-]?sek|zpw[_-]?enk|jwt)$/i;
    const PRIVATE_BRIDGE_API_PATH_RE = /^\/api\/(?:media|desk|chat|inbox|auth|admin|webhooks|internal)(?:\/|$)/i;
    const AMP_ENTITY_RE = /&(?:amp|#0*38|#x0*26);/gi;
    const normalizeAmpEntitiesForDetection = (raw) => {
      let cur = String(raw || "");
      for (let pass = 0; pass < 3; pass += 1) {
        const next = cur.replace(AMP_ENTITY_RE, "&");
        if (next === cur) break;
        cur = next;
      }
      return cur;
    };
    const FBCDN_HOST_RE = /(?:^|\.)fbcdn\.net$/i;
    const isAuthenticatedOrPrivateUrl = (rawUrl) => {
      const s = String(rawUrl || "").trim();
      if (!s) return true;
      const detectStr = normalizeAmpEntitiesForDetection(s);
      const baseOrigin = (typeof location !== "undefined" && location.origin && location.origin !== "null")
        ? location.origin
        : "https://local.invalid";
      try {
        const parsed = new URL(detectStr, baseOrigin);
        if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return true;
        if (parsed.username || parsed.password) return true;
        if (parsed.origin === baseOrigin && PRIVATE_BRIDGE_API_PATH_RE.test(parsed.pathname)) {
          return true;
        }
        const hasSensitiveKey = (queryStr) => {
          if (!queryStr) return false;
          for (const [k] of new URLSearchParams(queryStr).entries()) {
            const baseKey = k.replace(/(?:\[[^\]]*\])+$/, "");
            if (SENSITIVE_URL_PARAM_RE.test(baseKey)) return true;
          }
          return false;
        };
        if (hasSensitiveKey(parsed.search)) return true;
        if (FBCDN_HOST_RE.test(parsed.hostname) && parsed.searchParams.has("oh") && parsed.searchParams.has("oe")) {
          return true;
        }
        const hashPart = parsed.hash.replace(/^#/, "");
        if (hashPart) {
          const hashQuery = hashPart.includes("?") ? hashPart.slice(hashPart.indexOf("?") + 1) : hashPart;
          if (hasSensitiveKey(hashQuery)) return true;
        }
        return false;
      } catch (_) {
        return true;
      }
    };
    const ATTACHMENT_LABEL_RE = /^(?:Ảnh|Hình ảnh|Tệp|Video|Âm thanh|Sticker|Tin nhắn thoại)(?:\s+đính kèm|\s+từ\s+Zalo)?(?::.*)?$/i;
    const processMarkdownLinksForCopy = (input) => {
      if (input.indexOf("](") === -1) return input;
      let out = "";
      let i = 0;
      const n = input.length;
      while (i < n) {
        if (input[i] !== "[") {
          out += input[i];
          i += 1;
          continue;
        }
        const closeBracket = input.indexOf("]", i + 1);
        if (closeBracket === -1) {
          out += input.slice(i);
          break;
        }
        if (input[closeBracket + 1] !== "(") {
          out += input.slice(i, closeBracket + 1);
          i = closeBracket + 1;
          continue;
        }
        const nestedOpen = input.lastIndexOf("[", closeBracket - 1);
        if (nestedOpen > i) {
          out += input.slice(i, nestedOpen);
          i = nestedOpen;
          continue;
        }
        let j = closeBracket + 2;
        let depth = 1;
        let validUrl = true;
        while (j < n && depth > 0) {
          const ch = input[j];
          if (/\s/.test(ch)) {
            validUrl = false;
            break;
          }
          if (ch === "(") depth += 1;
          else if (ch === ")") depth -= 1;
          j += 1;
        }
        if (depth !== 0) {
          if (j >= n) {
            out += input.slice(i);
            break;
          }
          out += input.slice(i, closeBracket + 2);
          i = closeBracket + 2;
          continue;
        }
        if (!validUrl) {
          out += input.slice(i, closeBracket + 2);
          i = closeBracket + 2;
          continue;
        }
        const rawLabel = input.slice(i + 1, closeBracket);
        const rawUrl = input.slice(closeBracket + 2, j - 1);
        const label = rawLabel.trim();
        const url = rawUrl.trim();
        let replacement = "";
        if (ATTACHMENT_LABEL_RE.test(label)) {
          replacement = "";
        } else {
          const linkPrefixMatch = /^Liên kết(?::\s*(.*))?$/i.exec(label);
          const cleanLabel = linkPrefixMatch ? String(linkPrefixMatch[1] || "").trim() : label;
          if (isAuthenticatedOrPrivateUrl(url)) {
            replacement = cleanLabel;
          } else if (!cleanLabel || cleanLabel === url) {
            replacement = url;
          } else {
            replacement = `${cleanLabel} (${url})`;
          }
        }
        if (replacement === "") {
          const atLineStart = out.length === 0 || out.endsWith("\n");
          const atLineEnd = j >= n || input[j] === "\n";
          if (atLineStart && atLineEnd) {
            if (j < n && input[j] === "\n") {
              j += 1;
            } else if (out.endsWith("\n")) {
              out = out.slice(0, -1);
            }
          }
        }
        out += replacement;
        i = j;
      }
      return out;
    };
    const RAW_URL_RE = /(?:https?:\/\/|(?<![A-Za-z0-9:/])\/\/|(?<![A-Za-z0-9_-])\/api\/(?:media|desk|chat|inbox|auth|admin|webhooks|internal)(?:\/|$))[^\s<>"']*/gi;
    const splitTrailingUrlPunct = (raw) => {
      let openP = 0;
      let closeP = 0;
      let openB = 0;
      let closeB = 0;
      for (let k = 0; k < raw.length; k += 1) {
        const ch = raw[k];
        if (ch === "(") openP += 1;
        else if (ch === ")") closeP += 1;
        else if (ch === "[") openB += 1;
        else if (ch === "]") closeB += 1;
      }
      let end = raw.length;
      while (end > 0) {
        const last = raw[end - 1];
        if (last === "." || last === "," || last === ";" || last === ":" || last === "!" || last === "?") {
          end -= 1;
          continue;
        }
        if (last === ")" && closeP > openP) {
          closeP -= 1;
          end -= 1;
          continue;
        }
        if (last === "]" && closeB > openB) {
          closeB -= 1;
          end -= 1;
          continue;
        }
        break;
      }
      return { url: raw.slice(0, end), trailing: raw.slice(end) };
    };
    const SINGLE_ATTACHMENT_MD_RE = /^(?:\[(?:Hình ảnh|Ảnh)\]\s*)?\[(?:Ảnh|Hình ảnh|Tệp|Video|Âm thanh|Sticker|Tin nhắn thoại)(?:\s+đính kèm|\s+từ\s+Zalo)?(?::[^\]]*)?\]\([^)\s]+\)$/i;
    const hasCopyableTextHint = (msg) => {
      if (!msg || typeof msg !== "object") return false;
      const raw = typeof msg.content_text === "string" ? msg.content_text.trim() : "";
      if (!raw || raw === "[Tệp đính kèm bị giới hạn quyền]") return false;
      if (raw[0] === "[" && raw[raw.length - 1] === ")" && SINGLE_ATTACHMENT_MD_RE.test(raw)) {
        return false;
      }
      return true;
    };
    const stripPrivateRawUrlsForCopy = (input) => {
      let out = "";
      let lastIdx = 0;
      RAW_URL_RE.lastIndex = 0;
      let match;
      while ((match = RAW_URL_RE.exec(input)) !== null) {
        const rawMatch = match[0];
        const { url, trailing } = splitTrailingUrlPunct(rawMatch);
        out += input.slice(lastIdx, match.index);
        const endIdx = match.index + rawMatch.length;
        if (isAuthenticatedOrPrivateUrl(url)) {
          out += trailing;
          if (!trailing) {
            const prevIsSpace = out.endsWith(" ");
            const nextCh = endIdx < input.length ? input[endIdx] : "";
            if (prevIsSpace && (nextCh === "" || nextCh === "\n" || nextCh === " ")) {
              out = out.slice(0, -1);
            }
          }
        } else {
          out += rawMatch;
        }
        lastIdx = endIdx;
      }
      out += input.slice(lastIdx);
      return out;
    };
    const extractSafeCopyablePlainText = (msg) => {
      if (!msg || typeof msg !== "object") return "";
      if (isMessageRecalledClient(msg) || isMessageDeletedClient(msg)) return "";
      let text = typeof msg.content_text === "string" ? msg.content_text : "";
      if (!text.trim()) return "";

      text = text.replace(/\r\n?/g, "\n");
      text = text.replace(/^\s*\[(?:Hình ảnh|Ảnh)\]\s*(?=\[(?:Ảnh|Tệp|Video|Âm thanh|Sticker|Tin nhắn thoại))/i, "");
      text = processMarkdownLinksForCopy(text);
      text = text.replace(/(^|\n)[ \t]*\[Tệp đính kèm bị giới hạn quyền\][ \t]*(?=\n|$)/g, "$1");
      text = text.replace(/\[Tệp đính kèm bị giới hạn quyền\]/g, "");
      text = stripPrivateRawUrlsForCopy(text);
      return text.trim() ? text : "";
    };
    const doesMessageMatchQueryClient = (m, query) => {
      const q = foldText(query);
      if (!q || !m || isMessageRecalledClient(m)) return false;
      const parts = [
        m.content_text,
        m.caption_text,
        m.sender_name,
        m.media_metadata?.file_name,
        ...(Array.isArray(m.attachments)
          ? m.attachments
              .filter(a => a && !a.access_denied && a.kind !== "MEDIA_STATUS")
              .flatMap(a => [a.file_name, a.name])
          : []),
      ];
      return parts.some(val => foldText(val).includes(q));
    };
    const clearFindFocusHighlight = () => {
      if (!pkMsgsBox) return;
      for (const b of $$(".pk-bubble.pk-focus-hit", pkMsgsBox)) {
        b.classList.remove("pk-focus-hit");
      }
    };
    const captureCurrentTimelineAnchor = (convId) => {
      if (!pkMsgsBox) return null;
      const streamTop = typeof pkMsgsBox.getBoundingClientRect === "function"
        ? Number(pkMsgsBox.getBoundingClientRect().top || 0)
        : 0;
      let anchorMsgId = "";
      let anchorRelTop = 0;
      if (typeof pkMsgsBox.getBoundingClientRect === "function") {
        for (const bubble of $$(".pk-bubble", pkMsgsBox)) {
          const rect = bubble.getBoundingClientRect();
          if (rect.bottom >= streamTop + 2) {
            anchorMsgId = bubble.dataset?.msgId || bubble.getAttribute("data-msg-id") || "";
            anchorRelTop = rect.top - streamTop;
            break;
          }
        }
      }
      return {
        convId,
        scrollTop: Number(pkMsgsBox.scrollTop || 0),
        anchorMsgId,
        anchorRelTop,
        wasAtLatest: !isDetachedHistoryView,
      };
    };
    const cancelConflictingHistoryOps = ({ cancelFind = true } = {}) => {
      loadingConvGen += 1;
      olderLoadGen += 1;
      newerLoadGen += 1;
      historyReturnGen += 1;
      activeRead?.abort();
      historyRead?.abort();
      newerRead?.abort();
      returnRead?.abort();
      isLoadingConv = false;
      isLoadingOlder = false;
      isLoadingNewer = false;
      if (cancelFind) {
        if (findDebounceTimer) {
          clearTimeout(findDebounceTimer);
          findDebounceTimer = null;
        }
        findGeneration += 1;
        findSearchRead?.abort();
        findAroundRead?.abort();
        findState.loading = false;
      }
      const olderBtn = pkMsgsBox?.querySelector?.("[data-pk-load-older]");
      if (olderBtn) olderBtn.disabled = false;
      if (pkQuoteReturnBtn) pkQuoteReturnBtn.disabled = false;
    };
    const syncFindUi = () => {
      if (!findPanel) return;
      const total = findState.results.length;
      const hasQuery = Boolean(findQuery && findQuery.value.trim());
      const hasUnvisitedTarget = total > 0 && (findState.currentIndex < 0 || findState.currentRemoved);
      if (findCountEl) {
        if (findState.loading) {
          findCountEl.textContent = findState.scannedTotal > 0
            ? `Đang tìm… (${findState.scannedTotal} tin)`
            : "Đang tìm…";
        } else if (findState.error) {
          findCountEl.textContent = "Lỗi tìm kiếm";
        } else if (!hasQuery) {
          findCountEl.textContent = "";
        } else if (total > 0) {
          const pos = (!findState.currentRemoved && findState.currentIndex >= 0) ? findState.currentIndex + 1 : 0;
          findCountEl.textContent = `${pos}/${total}${findState.hasMore ? "+" : ""}`;
        } else if (findState.hasMore) {
          findCountEl.textContent = "0+";
        } else {
          findCountEl.textContent = "0/0";
        }
      }
      if (findPrevBtn && findNextBtn) {
        const navDisabled = findState.loading || (!total && !findState.hasMore);
        findPrevBtn.disabled = navDisabled || (!hasUnvisitedTarget && total <= 1 && !findState.hasMore);
        findNextBtn.disabled = navDisabled || !total || (!hasUnvisitedTarget && total <= 1);
      }
      if (findOlder) {
        findOlder.hidden = !hasQuery || !findState.hasMore || !findState.nextCursor;
        findOlder.disabled = findState.loading;
      }
      if (findRetry) {
        findRetry.hidden = !findState.error || findState.loading;
        findRetry.disabled = findState.loading;
      }
      if (findStatus) {
        const msg = findState.error || findState.statusNote || "";
        findStatus.textContent = msg;
        findStatus.classList.toggle("is-error", Boolean(findState.error));
        findStatus.hidden = !msg;
      }
    };
    const handleSearchAccessDenied = (convId, status = 403) => {
      if (status !== 401 && convId && convId !== selectedConvId) return;
      cancelConflictingHistoryOps({ cancelFind: true });
      cancelPendingCopyRead();
      cancelPendingMediaAction();
      closeLightboxForReset();
      resetForward();
      clearReplyToPreview();
      if (status === 401) {
        if (typeof clearLocalReplyDraftsCache === "function") {
          clearLocalReplyDraftsCache({ purgeAllStorage: true, invalidateSession: true });
        }
        if (typeof clearLocalNoteDraftsCache === "function") clearLocalNoteDraftsCache();
        if (typeof clearLocalSavedViewsCache === "function") clearLocalSavedViewsCache();
      } else if (convId) {
        if (typeof deniedDraftConvIds !== "undefined") deniedDraftConvIds.add(convId);
        if (typeof clearLocalReplyDraftsCache === "function") {
          clearLocalReplyDraftsCache({ onlyConvId: convId });
        }
      }
      loadedConvId = "";
      loadedConvMeta = null;
      loadedMessages = [];
      loadedHasMore = false;
      loadedOldestCursor = "";
      loadedLatestCursor = "";
      loadedHasNewer = false;
      loadedNewerCursor = "";
      isDetachedHistoryView = false;
      searchTimelineAnchor = null;
      quoteJumpReturn = null;
      findState = createEmptyFindState();
      findState.convId = convId;
      findState.error = "Bạn không còn quyền xem hội thoại này.";
      findState.retryAction = "";
      renderComposerSourceBadge(null, "");
      clearAiDraftBanner();
      if (typeof invalidateSalesContextAndAi === "function") {
        invalidateSalesContextAndAi("Bạn không còn quyền xem hội thoại này.", true);
      }
      renderStreamStatusMessage("Bạn không còn quyền xem hội thoại này.", { isError: true });
      syncComposerControls();
      syncQuoteReturnUi();
      syncFindUi();
    };
    const copyRevalidatedMessageText = async (convId, rawMsgId, triggerBtn) => {
      const msgId = String(rawMsgId ?? "").trim();
      if (!convId || !msgId || convId !== selectedConvId || loadedConvId !== convId) return;
      cancelPendingCopyRead();
      const myGen = copyReadGen;
      const ownerToken = Symbol("copyText");
      copyRead = startRead();
      acquireActionControl(triggerBtn, ownerToken, activeCopyControls);
      try {
        const res = await fetch(
          `/api/chat/${encodeURIComponent(convId)}/messages/around/${encodeURIComponent(msgId)}?before_limit=0&after_limit=0`,
          { headers: { Accept: "application/json" }, cache: "no-store", signal: readSignal(copyRead) }
        );
        if (myGen !== copyReadGen || convId !== selectedConvId || loadedConvId !== convId) return;
        if (res.status === 401 || res.status === 403) {
          handleSearchAccessDenied(convId, res.status);
          showToast(
            res.status === 401
              ? "Phiên đăng nhập đã hết hạn hoặc không hợp lệ — không thể sao chép."
              : "Bạn không còn quyền xem hoặc sao chép tin nhắn trong hội thoại này."
          );
          return;
        }
        if (res.status === 404) {
          showToast("Tin nhắn này không còn tồn tại để sao chép.");
          return;
        }
        if (!res.ok) {
          showToast("Không thể xác thực lại tin nhắn để sao chép. Vui lòng thử lại.");
          return;
        }
        let data = null;
        try {
          data = await res.json();
        } catch (_) {
          if (myGen !== copyReadGen || convId !== selectedConvId || loadedConvId !== convId) return;
          showToast("Dữ liệu tin nhắn không hợp lệ — chưa sao chép.");
          return;
        }
        if (myGen !== copyReadGen || convId !== selectedConvId || loadedConvId !== convId) return;
        if (!data || data.ok !== true || !data.conversation || String(data.conversation.id || "") !== convId) {
          showToast("Dữ liệu tin nhắn không hợp lệ — chưa sao chép.");
          return;
        }
        const freshList = Array.isArray(data.messages) ? data.messages : [];
        const freshMsg = freshList.find(
          (item) => item && item.id !== undefined && item.id !== null && String(item.id) === msgId
        );
        if (!freshMsg) {
          showToast("Không xác minh được đúng tin nhắn cần sao chép.");
          return;
        }
        if (isMessageRecalledClient(freshMsg)) {
          showToast("Tin nhắn đã bị thu hồi — không thể sao chép.");
          return;
        }
        if (isMessageDeletedClient(freshMsg)) {
          showToast("Tin nhắn đã bị xóa — không thể sao chép.");
          return;
        }
        if (isMessageFailedDeliveryClient(freshMsg)) {
          showToast("Tin nhắn gửi không thành công — không thể sao chép.");
          return;
        }
        const safeText = extractSafeCopyablePlainText(freshMsg);
        if (!safeText) {
          showToast("Tin nhắn không có nội dung văn bản để sao chép.");
          return;
        }
        if (typeof navigator === "undefined" || !navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
          showToast("Trình duyệt không hỗ trợ sao chép vào bộ nhớ tạm.");
          return;
        }
        if (myGen !== copyReadGen || convId !== selectedConvId || loadedConvId !== convId) return;
        try {
          await navigator.clipboard.writeText(safeText);
          if (myGen !== copyReadGen || convId !== selectedConvId || loadedConvId !== convId) return;
          showToast("Đã sao chép tin nhắn.");
        } catch (_) {
          if (myGen !== copyReadGen || convId !== selectedConvId || loadedConvId !== convId) return;
          showToast("Không thể sao chép vào bộ nhớ tạm — trình duyệt đã từ chối quyền clipboard.");
        }
      } catch (_) {
        if (myGen !== copyReadGen || convId !== selectedConvId || loadedConvId !== convId) return;
        showToast("Không thể xác thực lại tin nhắn để sao chép. Vui lòng thử lại.");
      } finally {
        releaseActionControl(triggerBtn, ownerToken);
      }
    };
    const revalidateAuthorizedMediaTarget = async (convId, msgId, safeMediaPath, signal, isStale, actionLabel) => {
      const aroundRes = await fetch(
        `/api/chat/${encodeURIComponent(convId)}/messages/around/${encodeURIComponent(msgId)}?before_limit=0&after_limit=0`,
        { headers: { Accept: "application/json" }, cache: "no-store", redirect: "error", signal }
      );
      if (isStale()) return { ok: false, stale: true };
      if (aroundRes.status === 401 || aroundRes.status === 403) {
        handleSearchAccessDenied(convId, aroundRes.status);
        showToast(
          aroundRes.status === 401
            ? `Phiên đăng nhập đã hết hạn hoặc không hợp lệ — không thể ${actionLabel}.`
            : `Bạn không còn quyền xem hội thoại này — không thể ${actionLabel}.`
        );
        return { ok: false };
      }
      if (aroundRes.status === 404) {
        showToast(`Tin nhắn này không còn tồn tại để ${actionLabel}.`);
        return { ok: false };
      }
      if (!aroundRes.ok) {
        showToast(`Không thể xác thực lại tin nhắn để ${actionLabel}. Vui lòng thử lại.`);
        return { ok: false };
      }
      let data = null;
      try {
        data = await aroundRes.json();
      } catch (_) {
        if (isStale()) return { ok: false, stale: true };
        showToast(`Dữ liệu tin nhắn không hợp lệ — chưa ${actionLabel}.`);
        return { ok: false };
      }
      if (isStale()) return { ok: false, stale: true };
      if (!data || data.ok !== true || !data.conversation || String(data.conversation.id || "") !== convId) {
        showToast(`Dữ liệu tin nhắn không hợp lệ — chưa ${actionLabel}.`);
        return { ok: false };
      }
      const freshList = Array.isArray(data.messages) ? data.messages : [];
      const freshMsg = freshList.find(
        (item) => item && item.id !== undefined && item.id !== null && String(item.id) === msgId
      );
      if (!freshMsg) {
        showToast(`Không xác minh được đúng tin nhắn cần ${actionLabel}.`);
        return { ok: false };
      }
      if (isMessageRecalledClient(freshMsg)) {
        showToast(`Tin nhắn đã bị thu hồi — không thể ${actionLabel}.`);
        return { ok: false };
      }
      if (isMessageDeletedClient(freshMsg)) {
        showToast(`Tin nhắn đã bị xóa — không thể ${actionLabel}.`);
        return { ok: false };
      }
      if (isMessageFailedDeliveryClient(freshMsg)) {
        showToast(`Tin nhắn gửi không thành công — không thể ${actionLabel}.`);
        return { ok: false };
      }
      const { urls, hasAccessDenied } = collectAuthorizedBridgeMediaUrls(freshMsg);
      if (!urls.has(safeMediaPath)) {
        if (hasAccessDenied) {
          showToast(`Bạn không có quyền xem hoặc ${actionLabel} tệp đính kèm này.`);
          return { ok: false, attachmentsDenied: true };
        } else {
          showToast(`Không xác minh được nguồn tệp hợp lệ để ${actionLabel}.`);
        }
        return { ok: false };
      }
      return { ok: true, freshMsg };
    };
    const copyRevalidatedImage = async (convId, rawMsgId, rawMediaUrl, triggerBtn) => {
      const msgId = String(rawMsgId ?? "").trim();
      const safePath = resolveSafeSameOriginBridgeMediaUrl(rawMediaUrl);
      if (!convId || !msgId || convId !== selectedConvId || loadedConvId !== convId) return;
      if (!safePath) {
        showToast("Chỉ hỗ trợ sao chép ảnh từ nguồn máy chủ nội bộ đã xác minh.");
        return;
      }
      if (
        typeof navigator === "undefined"
        || !navigator.clipboard
        || typeof navigator.clipboard.write !== "function"
        || typeof ClipboardItem !== "function"
      ) {
        showToast("Trình duyệt không hỗ trợ sao chép ảnh vào bộ nhớ tạm (thiếu ClipboardItem).");
        return;
      }
      cancelPendingMediaAction();
      const myGen = mediaActionGen;
      const ownerToken = Symbol("copyImage");
      mediaActionRead = startRead();
      const isStale = () => myGen !== mediaActionGen || convId !== selectedConvId
        || loadedConvId !== convId || isClosedLightboxAction(triggerBtn);
      acquireActionControl(triggerBtn, ownerToken, activeMediaControls);
      try {
        const sig = readSignal(mediaActionRead);
        const verified = await revalidateAuthorizedMediaTarget(convId, msgId, safePath, sig, isStale, "sao chép ảnh");
        if (!verified.ok) return;
        const imgRes = await fetch(safePath, {
          cache: "no-store",
          redirect: "error",
          referrerPolicy: "no-referrer",
          signal: sig,
        });
        if (isStale()) return;
        if (imgRes.status === 401) {
          handleSearchAccessDenied(convId, 401);
          showToast("Phiên đăng nhập đã hết hạn hoặc không hợp lệ — không thể sao chép ảnh.");
          return;
        }
        if (imgRes.status === 403) {
          if (typeof invalidateAiAutonomy === "function") invalidateAiAutonomy();
          showToast("Bạn không có quyền sao chép tệp đính kèm này.");
          return;
        }
        if (imgRes.status === 404) {
          showToast("Tệp ảnh không còn tồn tại trên máy chủ.");
          return;
        }
        if (!imgRes.ok) {
          showToast("Không thể tải dữ liệu ảnh để sao chép. Vui lòng thử lại.");
          return;
        }
        const mime = String(imgRes.headers?.get?.("Content-Type") || "").split(";")[0].trim().toLowerCase();
        if (!ALLOWED_COPY_IMAGE_MIMES.has(mime)) {
          showToast("Định dạng ảnh không được hỗ trợ để sao chép.");
          return;
        }
        let bytes = null;
        try {
          bytes = await readBoundedResponseBytes(imgRes, MAX_COPY_IMAGE_BYTES);
        } catch (sizeErr) {
          if (isStale()) return;
          if (sizeErr && sizeErr.message === "TOO_LARGE") {
            showToast("Ảnh quá lớn để sao chép vào bộ nhớ tạm.");
          } else {
            showToast("Dữ liệu ảnh trống hoặc không hợp lệ.");
          }
          return;
        }
        if (isStale()) return;
        let pngBlob = null;
        try {
          pngBlob = await decodeAndConvertImageToPngBlob(bytes, mime);
        } catch (decErr) {
          if (isStale()) return;
          if (decErr && decErr.message === "DIM_EXCEEDED") {
            showToast("Kích thước ảnh vượt quá giới hạn an toàn để sao chép.");
          } else if (decErr && decErr.message === "TOO_LARGE") {
            showToast("Ảnh quá lớn sau khi chuyển PNG để sao chép.");
          } else {
            showToast("Không thể giải mã ảnh hợp lệ để sao chép.");
          }
          return;
        }
        if (isStale()) return;
        try {
          await navigator.clipboard.write([new ClipboardItem({ "image/png": pngBlob })]);
          if (isStale()) return;
          showToast("Đã sao chép ảnh.");
        } catch (_) {
          if (isStale()) return;
          showToast("Không thể sao chép ảnh vào bộ nhớ tạm — trình duyệt đã từ chối quyền clipboard.");
        }
      } catch (_) {
        if (isStale()) return;
        showToast("Không thể tải ảnh để sao chép. Vui lòng thử lại.");
      } finally {
        releaseActionControl(triggerBtn, ownerToken);
      }
    };
    const saveRevalidatedMediaFile = async (convId, rawMsgId, rawMediaUrl, rawFileName, triggerBtn) => {
      const msgId = String(rawMsgId ?? "").trim();
      const safePath = resolveSafeSameOriginBridgeMediaUrl(rawMediaUrl);
      if (!convId || !msgId || convId !== selectedConvId || loadedConvId !== convId) return;
      if (!safePath) {
        showToast("Chỉ hỗ trợ lưu tệp từ nguồn máy chủ nội bộ đã xác minh.");
        return;
      }
      cancelPendingMediaAction();
      const myGen = mediaActionGen;
      const ownerToken = Symbol("saveFile");
      mediaActionRead = startRead();
      const isStale = () => myGen !== mediaActionGen || convId !== selectedConvId
        || loadedConvId !== convId || isClosedLightboxAction(triggerBtn);
      acquireActionControl(triggerBtn, ownerToken, activeMediaControls);
      try {
        const sig = readSignal(mediaActionRead);
        const verified = await revalidateAuthorizedMediaTarget(convId, msgId, safePath, sig, isStale, "lưu tệp");
        if (!verified.ok) return;
        const fileRes = await fetch(safePath, {
          cache: "no-store",
          redirect: "error",
          referrerPolicy: "no-referrer",
          signal: sig,
        });
        if (isStale()) return;
        if (fileRes.status === 401) {
          handleSearchAccessDenied(convId, 401);
          showToast("Phiên đăng nhập đã hết hạn hoặc không hợp lệ — không thể lưu tệp.");
          return;
        }
        if (fileRes.status === 403) {
          if (typeof invalidateAiAutonomy === "function") invalidateAiAutonomy();
          showToast("Bạn không có quyền tải tệp đính kèm này.");
          return;
        }
        if (fileRes.status === 404) {
          showToast("Tệp đính kèm không còn tồn tại trên máy chủ.");
          return;
        }
        if (!fileRes.ok) {
          showToast("Không thể tải tệp đính kèm. Vui lòng thử lại.");
          return;
        }
        const contentType = String(fileRes.headers?.get?.("Content-Type") || "").split(";")[0].trim().toLowerCase();
        let bytes = null;
        try {
          bytes = await readBoundedResponseBytes(fileRes, MAX_SAVE_FILE_BYTES);
        } catch (sizeErr) {
          if (isStale()) return;
          if (sizeErr && sizeErr.message === "TOO_LARGE") {
            showToast("Tệp quá lớn vượt quá giới hạn tải an toàn.");
          } else {
            showToast("Dữ liệu tệp trống hoặc không hợp lệ.");
          }
          return;
        }
        if (isStale()) return;
        const safeName = sanitizeDownloadFilename(rawFileName, contentType);
        if (typeof window.showSaveFilePicker === "function") {
          try {
            const handle = await window.showSaveFilePicker({ suggestedName: safeName });
            if (isStale()) return;
            const writable = await handle.createWritable();
            const committed = await writeBytesToWritableSafely(writable, bytes, isStale);
            if (!committed || isStale()) return;
            showToast(`Đã lưu tệp ${safeName}.`);
          } catch (saveErr) {
            if (isStale() || (saveErr && saveErr.name === "AbortError")) return;
            showToast("Không thể lưu tệp — kiểm tra quyền ghi thư mục.");
          }
          return;
        }
        const blob = new Blob([bytes], { type: contentType || "application/octet-stream" });
        const blobUrl = URL.createObjectURL(blob);
        try {
          const a = document.createElement("a");
          a.href = blobUrl;
          a.download = safeName;
          a.rel = "noopener noreferrer";
          a.style.display = "none";
          document.body.appendChild(a);
          a.click();
          a.remove();
        } finally {
          setTimeout(() => URL.revokeObjectURL(blobUrl), 1000);
        }
        showToast(`Đã lưu tệp ${safeName}.`);
      } catch (_) {
        if (isStale()) return;
        showToast("Không thể tải tệp đính kèm. Vui lòng thử lại.");
      } finally {
        releaseActionControl(triggerBtn, ownerToken);
      }
    };
    const jumpToSearchMatch = async (index) => {
      if (!findPanel || findPanel.hidden) return;
      const convId = selectedConvId;
      if (!convId || !findState.results.length) return;
      const safeIndex = Math.max(0, Math.min(index, findState.results.length - 1));
      const target = findState.results[safeIndex];
      const targetId = target && target.id !== undefined && target.id !== null ? String(target.id) : "";
      if (!targetId) return;

      if (!searchTimelineAnchor || searchTimelineAnchor.convId !== convId) {
        searchTimelineAnchor = captureCurrentTimelineAnchor(convId);
      }

      cancelConflictingHistoryOps({ cancelFind: false });
      findState.currentIndex = safeIndex;
      findState.currentRemoved = false;
      findState.error = "";
      findState.retryAction = "";
      findState.loading = true;
      syncFindUi();

      const myGen = findGeneration;
      findAroundRead?.abort();
      findAroundRead = startRead();
      try {
        const res = await fetch(
          `/api/chat/${encodeURIComponent(convId)}/messages/around/${encodeURIComponent(targetId)}?before_limit=40&after_limit=40`,
          { headers: { Accept: "application/json" }, cache: "no-store", signal: readSignal(findAroundRead) }
        );
        if (myGen !== findGeneration || convId !== selectedConvId) return;
        if (res.status === 401 || res.status === 403) {
          handleSearchAccessDenied(convId, res.status);
          return;
        }
        if (res.status === 404) {
          findState.results.splice(safeIndex, 1);
          findState.currentIndex = findState.results.length ? safeIndex - 1 : -1;
          findState.currentRemoved = true;
          findState.loading = false;
          findState.statusNote = "Tin nhắn này không còn tồn tại trong hội thoại.";
          clearFindFocusHighlight();
          syncFindUi();
          return;
        }
        if (!res.ok) {
          findState.loading = false;
          findState.error = "Không thể mở tin nhắn đã chọn. Vui lòng thử lại.";
          findState.retryAction = "jump";
          syncFindUi();
          return;
        }
        const data = await res.json();
        if (myGen !== findGeneration || convId !== selectedConvId) return;
        if (!data || data.ok !== true || !data.conversation || String(data.conversation.id || "") !== convId) {
          findState.loading = false;
          findState.error = "Dữ liệu lịch sử không hợp lệ. Vui lòng thử lại.";
          findState.retryAction = "jump";
          syncFindUi();
          return;
        }

        const windowMsgs = Array.isArray(data.messages) ? data.messages : [];
        loadedConvId = convId;
        loadedConvMeta = data.conversation;
        loadedMessages = windowMsgs;
        loadedHasMore = Boolean(data.has_older ?? data.has_more);
        loadedOldestCursor = data.older_cursor || data.next_cursor || "";
        loadedHasNewer = Boolean(data.has_newer);
        loadedNewerCursor = data.newer_cursor || "";
        isDetachedHistoryView = Boolean(data.has_newer);
        if (!isDetachedHistoryView && data.latest_cursor) {
          loadedLatestCursor = String(data.latest_cursor);
        }

        let targetRemoved = false;
        const freshTarget = windowMsgs.find(m => m && String(m.id) === targetId) || null;
        if (!freshTarget) {
          findState.results.splice(safeIndex, 1);
          findState.currentIndex = findState.results.length ? safeIndex - 1 : -1;
          findState.currentRemoved = true;
          findState.statusNote = "Tin nhắn này không còn tồn tại trong hội thoại.";
          targetRemoved = true;
        } else if (isMessageRecalledClient(freshTarget)) {
          findState.results.splice(safeIndex, 1);
          findState.currentIndex = findState.results.length ? safeIndex - 1 : -1;
          findState.currentRemoved = true;
          findState.statusNote = "Tin nhắn này đã bị thu hồi.";
          targetRemoved = true;
        } else if (!doesMessageMatchQueryClient(freshTarget, findState.query)) {
          findState.results.splice(safeIndex, 1);
          findState.currentIndex = findState.results.length ? safeIndex - 1 : -1;
          findState.currentRemoved = true;
          findState.statusNote = "Tin nhắn này đã được chỉnh sửa.";
          targetRemoved = true;
        } else {
          findState.results[safeIndex] = freshTarget;
          findState.currentRemoved = false;
          findState.statusNote = "";
        }

        findState.loading = false;
        renderMessagesIntoStream(loadedMessages, false, loadedConvMeta);
        clearFindFocusHighlight();
        if (freshTarget) {
          focusBubbleElement(targetId);
          if (targetRemoved) clearFindFocusHighlight();
        }
        syncQuoteReturnUi();
        syncFindUi();
      } catch (err) {
        if (err && err.name === "AbortError") return;
        if (myGen !== findGeneration || convId !== selectedConvId) return;
        findState.loading = false;
        findState.error = "Lỗi kết nối khi mở tin nhắn. Vui lòng thử lại.";
        findState.retryAction = "jump";
        syncFindUi();
      }
    };
    const runServerHistorySearch = async ({ append = false, autoJump = true } = {}) => {
      if (!findPanel || findPanel.hidden || !findQuery) return;
      const convId = selectedConvId;
      const rawQuery = findQuery.value.trim();
      if (!convId || !rawQuery) {
        findState = createEmptyFindState();
        clearFindFocusHighlight();
        syncFindUi();
        return;
      }

      if (findDebounceTimer) {
        clearTimeout(findDebounceTimer);
        findDebounceTimer = null;
      }
      const myGen = ++findGeneration;
      findSearchRead?.abort();
      findAroundRead?.abort();

      if (!append || findState.convId !== convId || findState.query !== rawQuery) {
        findState = createEmptyFindState();
        findState.convId = convId;
        findState.query = rawQuery;
      }
      findState.loading = true;
      findState.error = "";
      findState.retryAction = "";
      findState.statusNote = "";
      syncFindUi();

      const seenIds = new Set(findState.results.map(m => String(m.id)));
      const prevLen = findState.results.length;
      let addedCount = 0;

      for (let step = 0; step < FIND_MAX_AUTO_PAGES; step += 1) {
        const cursorToSend = findState.nextCursor;
        findSearchRead = startRead();
        try {
          const res = await fetch(
            `/api/chat/${encodeURIComponent(convId)}/messages/search`,
            {
              method: "POST",
              headers: {
                "Content-Type": "application/json",
                Accept: "application/json",
                ...(pkCsrf ? { "X-CSRF-Token": pkCsrf } : {}),
              },
              cache: "no-store",
              signal: readSignal(findSearchRead),
              body: JSON.stringify({
                query: rawQuery,
                cursor: cursorToSend,
                limit: 20,
                scan_limit: 400,
              }),
            }
          );
          if (myGen !== findGeneration || convId !== selectedConvId || findPanel.hidden) return;
          if (res.status === 401 || res.status === 403) {
            handleSearchAccessDenied(convId, res.status);
            return;
          }
          if (!res.ok) {
            findState.loading = false;
            findState.error = "Không thể tìm kiếm lịch sử. Vui lòng thử lại.";
            findState.retryAction = append ? "append" : "search";
            syncFindUi();
            return;
          }
          const data = await res.json();
          if (myGen !== findGeneration || convId !== selectedConvId || findPanel.hidden) return;
          if (!data || data.ok !== true || String(data.conversation_id || "") !== convId) {
            findState.loading = false;
            findState.error = "Phản hồi tìm kiếm không hợp lệ. Vui lòng thử lại.";
            findState.retryAction = append ? "append" : "search";
            syncFindUi();
            return;
          }
          findState.scannedTotal += Number(data.scanned_count || 0);
          findState.hasMore = Boolean(data.has_more);
          findState.nextCursor = data.next_cursor || null;
          for (const m of (Array.isArray(data.messages) ? data.messages : [])) {
            if (!m || m.id === undefined || m.id === null) continue;
            const sid = String(m.id);
            if (!seenIds.has(sid)) {
              seenIds.add(sid);
              findState.results.push(m);
              addedCount += 1;
            }
          }
          if (addedCount > 0) break;
          if (!findState.hasMore || !findState.nextCursor || findState.nextCursor === cursorToSend) break;
          syncFindUi();
        } catch (err) {
          if (err && err.name === "AbortError") return;
          if (myGen !== findGeneration || convId !== selectedConvId || findPanel.hidden) return;
          findState.loading = false;
          findState.error = "Lỗi kết nối khi tìm kiếm. Vui lòng thử lại.";
          findState.retryAction = append ? "append" : "search";
          syncFindUi();
          return;
        }
      }

      if (myGen !== findGeneration || convId !== selectedConvId || findPanel.hidden) return;
      findState.loading = false;
      if (addedCount > 0 && autoJump) {
        const targetIdx = append ? prevLen : 0;
        await jumpToSearchMatch(targetIdx);
        return;
      }
      if (findState.results.length === 0) {
        clearFindFocusHighlight();
        findState.statusNote = findState.hasMore
          ? `Chưa thấy kết quả trong ${findState.scannedTotal} tin gần nhất. Bấm "Tìm tiếp tin cũ" để tìm sâu hơn.`
          : "Không tìm thấy tin nhắn phù hợp.";
      } else if (append && addedCount === 0) {
        findState.statusNote = findState.hasMore
          ? `Chưa thấy thêm kết quả (đã quét ${findState.scannedTotal} tin). Bấm "Tìm tiếp tin cũ" để tiếp tục.`
          : "Đã tìm hết toàn bộ lịch sử hội thoại.";
      }
      syncFindUi();
    };
    const navigateFindResults = async (delta) => {
      if (!findPanel || findPanel.hidden || findState.loading) return;
      const rawQuery = (findQuery?.value || "").trim();
      if (!rawQuery) return;
      if (findState.query !== rawQuery || (!findState.results.length && !findState.hasMore)) {
        await runServerHistorySearch({ append: false, autoJump: true });
        return;
      }
      if (!findState.results.length && findState.hasMore) {
        await runServerHistorySearch({ append: true, autoJump: true });
        return;
      }
      const len = findState.results.length;
      if (findState.currentIndex < 0) {
        if (delta > 0) {
          await jumpToSearchMatch(0);
        } else {
          await jumpToSearchMatch(len - 1);
        }
        return;
      }
      if (findState.currentRemoved && delta < 0) {
        await jumpToSearchMatch(Math.min(findState.currentIndex, len - 1));
        return;
      }
      const nextIdx = findState.currentIndex + delta;
      if (delta > 0 && nextIdx >= len && findState.hasMore && findState.nextCursor) {
        await runServerHistorySearch({ append: true, autoJump: true });
        return;
      }
      const wrapped = ((nextIdx % len) + len) % len;
      await jumpToSearchMatch(wrapped);
    };
    const toggleFind = open => {
      if (!findPanel) return;
      if (findDebounceTimer) {
        clearTimeout(findDebounceTimer);
        findDebounceTimer = null;
      }
      findGeneration += 1;
      findSearchRead?.abort();
      findAroundRead?.abort();
      findPanel.hidden = !open;
      $("#pk-find-toggle")?.setAttribute("aria-expanded", String(open));
      if (open) {
        findQuery?.focus();
        findQuery?.select?.();
      } else {
        if (findQuery) findQuery.value = "";
        findState = createEmptyFindState();
        clearFindFocusHighlight();
      }
      syncFindUi();
    };
    if (findPanel) {
      findPanel.hidden = true;
      findOlder?.addEventListener("click", () => runServerHistorySearch({ append: true, autoJump: true }));
      findRetry?.addEventListener("click", () => {
        if (findState.retryAction === "return") {
          restoreSearchTimelineAnchor();
        } else if (findState.retryAction === "jump" && findState.currentIndex >= 0) {
          jumpToSearchMatch(findState.currentIndex);
        } else {
          runServerHistorySearch({
            append: findState.retryAction === "append" && Boolean(findState.nextCursor),
            autoJump: true,
          });
        }
      });
      $("#pk-find-toggle")?.addEventListener("click", () => toggleFind(findPanel.hidden));
      $("#pk-find-close")?.addEventListener("click", () => toggleFind(false));
      findPrevBtn?.addEventListener("click", () => navigateFindResults(1));
      findNextBtn?.addEventListener("click", () => navigateFindResults(-1));
      findQuery?.addEventListener("input", () => {
        if (findDebounceTimer) {
          clearTimeout(findDebounceTimer);
          findDebounceTimer = null;
        }
        findGeneration += 1;
        findSearchRead?.abort();
        findAroundRead?.abort();
        const raw = findQuery.value.trim();
        if (!raw) {
          findState = createEmptyFindState();
          clearFindFocusHighlight();
          syncFindUi();
          return;
        }
        findState = createEmptyFindState();
        findState.convId = selectedConvId;
        findState.query = raw;
        findState.loading = true;
        syncFindUi();
        const scheduledGen = findGeneration;
        const scheduledConv = selectedConvId;
        findDebounceTimer = setTimeout(() => {
          findDebounceTimer = null;
          if (scheduledGen !== findGeneration || scheduledConv !== selectedConvId || findPanel.hidden) return;
          runServerHistorySearch({ append: false, autoJump: true });
        }, 180);
      });
      findQuery?.addEventListener("keydown", e => {
        if (e.isComposing) return;
        if (e.key === "Escape") { toggleFind(false); $("#pk-find-toggle")?.focus(); return; }
        if (e.key === "Enter") {
          e.preventDefault();
          const hadPendingDebounce = Boolean(findDebounceTimer);
          if (findDebounceTimer) {
            clearTimeout(findDebounceTimer);
            findDebounceTimer = null;
          }
          const raw = findQuery.value.trim();
          if (!raw) return;
          if (hadPendingDebounce || findState.query !== raw || (findState.results.length === 0 && !findState.loading)) {
            runServerHistorySearch({ append: false, autoJump: true });
          } else {
            navigateFindResults(e.shiftKey ? -1 : 1);
          }
        }
      });
      document.addEventListener("keydown", e => {
        if (e.isComposing || e.altKey || e.shiftKey || !(e.ctrlKey || e.metaKey)) return;
        if (String(e.key || "").toLowerCase() !== "f") return;
        if (document.querySelector("dialog[open]") || !selectedConvId) return;
        e.preventDefault();
        toggleFind(true);
      });
    }
    const renderFacts = messages => {
      if (!facts) return;
      const values = $("#pk-fact-values");
      values.replaceChildren();
      const found = new Set();
      for (const msg of [...messages].reverse()) {
        if (msg.sender_origin !== "CUSTOMER") continue;
        const raw = String(msg.content_text || "");
        const terms = raw.match(/\b(?:[yr][ -]?[79]000p?|thinkpad\s+[a-z]\d{1,2}|legion\s+[57])(?:\s+20\d\d)?\b|\b\d{1,3}(?:[.,]\d{1,2})?\s*(?:triệu|trieu|tr\d{0,2}|củ)(?![\p{L}\d])/giu) || [];
        for (const term of terms) {
          if (found.has(foldText(term)) || found.size >= 4) continue;
          found.add(foldText(term));
          const chip = document.createElement("button");
          chip.type = "button";
          chip.textContent = term;
          chip.addEventListener("click", () => {
            toggleFind(true);
            if (findQuery) findQuery.value = term;
            runServerHistorySearch({ append: false, autoJump: true });
          });
          values.appendChild(chip);
        }
        if (found.size >= 4) break;
      }
      facts.hidden = !found.size;
    };
    if (safeEnter) {
      try { safeEnter.checked = localStorage.getItem("citilap_safe_enter") === "1"; } catch (_) {}
      safeEnter.addEventListener("change", () => {
        try { localStorage.setItem("citilap_safe_enter", safeEnter.checked ? "1" : "0"); } catch (_) {}
      });
    }
    stockReply?.addEventListener("click", () => {
      if (!isConvReadyForSend(selectedConvId) || pkReplyInput.disabled) return;
      if (pkReplyInput.value.trim()) {
        showToast("Đã có bản nháp. Hãy xóa nội dung nếu muốn dùng mẫu.");
        return;
      }
      pkReplyInput.value = "Dạ, em sẽ kiểm tra lại đúng mẫu máy anh chị hỏi và báo giá sau khi xác nhận với kho ạ.";
      pkReplyInput.dispatchEvent(new Event("input", { bubbles: true }));
      pkReplyInput.focus();
    });
    const backList = $("#pk-back-list");
    const backChat = $("#pk-back-chat");
    const compactInbox = backList && window.matchMedia?.("(max-width: 760px)");
    const inMobileList = () => compactInbox?.matches && pkRoot.dataset.mobileView === "list";
    let checkDeviceLayout = () => {};
    const mobileView = (view) => {
      if (!compactInbox?.matches) return;
      pkRoot.dataset.mobileView = view;
      checkDeviceLayout();
      if (view === "list") {
        const row = findConvRow(selectedConvId);
        (row?.querySelector("[data-select-conv]") || pkConvSearch)?.focus({ preventScroll: true });
      } else if (view === "chat") {
        backList.focus({ preventScroll: true });
      } else {
        backChat.focus({ preventScroll: true });
      }
    };
    if (compactInbox) {
      pkRoot.dataset.mobileView = pkRoot.getAttribute("data-focus-conv") ? "chat" : "list";
      backList.addEventListener("click", () => mobileView("list"));
      backChat.addEventListener("click", () => mobileView("chat"));
      const desktopHint = pkReplyInput.placeholder;
      const syncMobileControls = () => {
        pkReplyInput.placeholder = compactInbox.matches ? "Nhập tin nhắn hoặc gõ / để chọn mẫu…" : desktopHint;
        if (compactInbox.matches) pkToggleCrmBtn.removeAttribute("aria-pressed");
        else pkToggleCrmBtn.setAttribute("aria-pressed", String(!pkRoot.classList.contains("is-crm-collapsed")));
      };
      syncMobileControls();
      compactInbox.addEventListener("change", () => {
        syncMobileControls();
        if (compactInbox.matches) pkRoot.dataset.mobileView = selectedConvId ? "chat" : "list";
        checkDeviceLayout();
      });
    }
    const applyCrmCollapsedState = (collapsed) => {
      pkRoot.classList.toggle("is-crm-collapsed", Boolean(collapsed));
      checkDeviceLayout();
      if (pkToggleCrmBtn) {
        if (!compactInbox?.matches) pkToggleCrmBtn.setAttribute("aria-pressed", collapsed ? "false" : "true");
        pkToggleCrmBtn.textContent = collapsed ? "◫ Mở Hồ sơ" : "◫ Hồ sơ";
      }
    };
    if (pkToggleCrmBtn) {
      try {
        const saved = localStorage.getItem("citilap_inbox_crm_collapsed");
        const isWideFourPane = typeof window !== "undefined" && window.innerWidth >= 1280;
        if (saved === "1" || (lite && saved === null && !compactInbox?.matches && !isWideFourPane)) {
          applyCrmCollapsedState(true);
        }
      } catch (_) {}
      pkToggleCrmBtn.addEventListener("click", () => {
        if (compactInbox?.matches) return mobileView("profile");
        const nextCollapsed = !pkRoot.classList.contains("is-crm-collapsed");
        applyCrmCollapsedState(nextCollapsed);
        try {
          localStorage.setItem("citilap_inbox_crm_collapsed", nextCollapsed ? "1" : "0");
        } catch (_) {}
      });
    }

    // V4.6 — use the same mounted form nodes so tab switches keep unsaved edits.
    const workTabs = $("#pk-work-tabs");
    if (workTabs) {
      const tabs = Array.from(workTabs.querySelectorAll('[role="tab"]'));
      const selectTool = (tab, focus = true) => {
        if (!tab) return;
        for (const current of tabs) {
          const active = current === tab;
          current.setAttribute("aria-selected", String(active));
          current.tabIndex = active ? 0 : -1;
          document.getElementById(current.getAttribute("aria-controls")).hidden = !active;
        }
        workTabs.parentElement.scrollTop = 0;
        if (focus) tab.focus({preventScroll: true});
        try { localStorage.setItem("citilap_tool_tab", tab.id); } catch (_) {}
      };
      tabs.forEach((tab, index) => {
        tab.addEventListener("click", () => selectTool(tab));
        tab.addEventListener("keydown", ev => {
          const next = {ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: tabs.length - 1}[ev.key];
          if (typeof next !== "number") return;
          ev.preventDefault();
          selectTool(tabs[(next + tabs.length) % tabs.length]);
        });
      });
      try { selectTool(tabs.find(t => t.id === localStorage.getItem("citilap_tool_tab")), false); } catch (_) {}
      $("#pk-jump-finance")?.addEventListener("click", () => {
        selectTool($("#pk-tab-stock"));
        const form = $("#copilot-installment-form");
        $("#copilot-root").open = true;
        form.closest("details").open = true;
        form.scrollIntoView({ block: "nearest" });
      });
      document.addEventListener("keydown", ev => {
        if (!ev.altKey || ev.ctrlKey || ev.metaKey || ev.isComposing || document.querySelector("dialog[open]")) return;
        if (/^[1-5]$/.test(ev.key)) {
          ev.preventDefault();
          if (compactInbox?.matches) mobileView("profile");
          else applyCrmCollapsedState(false);
          selectTool(tabs[Number(ev.key) - 1]);
          workTabs.scrollIntoView({block:"nearest"});
        } else if (ev.key.toLowerCase() === "k") {
          ev.preventDefault();
          mobileView("list");
          pkConvSearch?.focus();
        } else if (ev.key.toLowerCase() === "r") {
          ev.preventDefault();
          if (selectedConvId) mobileView("chat");
          pkReplyInput?.focus();
        }
      });
      if (pkConvSearch) pkConvSearch.title = "Tìm hội thoại (Alt+K)";
      if (pkReplyInput) pkReplyInput.title = "Soạn trả lời (Alt+R)";
    }

    const queueOrder = $("#pk-queue-order");
    function orderQueue(rows) {
      if (!queueOrder) return;
      $("#pk-queue-total").textContent = String(rows.length);
      for (const row of rows) {
        const snippet = row.querySelector("[data-conv-snippet]");
        const customer = row.getAttribute("data-last-origin") === "CUSTOMER" &&
          !pkConvSearch?.value.trim() && !["WON", "LOST"].includes(row.getAttribute("data-conv-outcome"));
        const text = customer ? foldText(snippet?.textContent || "") : "";
        const ready = !/\b(khong|chua|dung|ko|k|huy|thoi)\b/.test(text) &&
          /\b(chot (don|luon|may|nhe)|lay con nay|gui (stk|qr)|muon coc|dat coc|qua shop luc)\b/.test(text);
        const waiting = row.getAttribute("data-conv-handoff") === "WAITING_HUMAN";
        const unread = row.getAttribute("data-conv-unread") === "1";
        const rank = waiting ? 3 : ready ? 2 : unread ? 1 : 0;
        row.setAttribute("data-ready-to-buy", ready ? "1" : "0");
        row.setAttribute("data-queue-rank", String(rank));
        const tags = row.querySelector(".pk-conv-tags");
        if (!tags) continue;
        let hint = tags.querySelector(".pk-buy-hint");
        const model = text.match(/\b(?:[yr][ -]?[79]000p?|t1[46]s?|x1 carbon)(?: (?:20\d\d|gen ?\d+))?\b/i);
        const budget = text.match(/\b(?:tam|ngan sach|toi da|duoi|khoang)\s*\d{1,3}(?:[.,]\d+)?\s*(?:trieu|tr|cu)\d*\b/);
        const label = [ready ? "Muốn mua" : "", model?.[0].toUpperCase(), budget?.[0]].filter(Boolean).join(" · ");
        if (!label) { hint?.remove(); continue; }
        if (!hint) {
          hint = document.createElement("span");
          hint.className = "pk-buy-hint";
          tags.prepend(hint);
        }
        hint.title = "Gợi ý từ tin khách gần nhất";
        hint.textContent = label;
      }
      const attr = {unread: "data-conv-unread", buy: "data-ready-to-buy"}[queueOrder.value] || "data-queue-rank";
      const rankOf = row => Number(row.getAttribute(attr));
      if (!["recent", "latest"].includes(queueOrder.value)) rows.sort((a,b) => rankOf(b) - rankOf(a));
    }
    if (queueOrder && pkConvList) {
      if (!new URL(location.href).searchParams.has("order")) {
        try {
          const saved = localStorage.getItem("citilap_queue_order");
          queueOrder.value = ["buy", "priority", "unread"].includes(saved) ? saved : "latest";
        } catch (_) {}
      }
      const rearrange = () => {
        const rows = Array.from(pkConvList.querySelectorAll("[data-pk-conv-item]"));
        rows.sort((a,b) => Number(a.dataset.queueIndex) - Number(b.dataset.queueIndex));
        orderQueue(rows);
        for (const row of rows) pkConvList.appendChild(row);
      };
      Array.from(pkConvList.querySelectorAll("[data-pk-conv-item]")).forEach((row,i) => row.dataset.queueIndex = i);
      rearrange();
      queueOrder.addEventListener("change", () => {
        rearrange();
        pkConvList.scrollTop = 0;
        try { localStorage.setItem("citilap_queue_order", queueOrder.value); } catch (_) {}
        const url = new URL(location.href);
        if (["latest", "unread"].includes(queueOrder.value)) url.searchParams.set("order", queueOrder.value);
        else url.searchParams.delete("order");
        history.replaceState(history.state, "", url);
        pollInboxRealtime({ skipActiveConvReload: true });
      });
    }

    const setLightboxZoomed = (zoomed) => {
      if (pkLightboxImg) pkLightboxImg.classList.toggle("is-zoomed", Boolean(zoomed));
      if (pkLightboxZoom) {
        pkLightboxZoom.setAttribute("aria-pressed", zoomed ? "true" : "false");
        pkLightboxZoom.textContent = zoomed ? "🔍 Thu vừa" : "🔍 Phóng to 2x";
      }
    };

    let pkLightboxCopyImg = null;
    let pkLightboxSaveImg = null;
    if (pkLightbox && pkLightboxRaw && pkLightboxRaw.parentElement) {
      pkLightboxCopyImg = document.createElement("button");
      pkLightboxCopyImg.type = "button";
      pkLightboxCopyImg.id = "pk-lightbox-copy-img";
      pkLightboxCopyImg.className = "btn btn-sm";
      pkLightboxCopyImg.textContent = "Sao chép ảnh";
      pkLightboxRaw.before(pkLightboxCopyImg);

      pkLightboxSaveImg = document.createElement("button");
      pkLightboxSaveImg.type = "button";
      pkLightboxSaveImg.id = "pk-lightbox-save-img";
      pkLightboxSaveImg.className = "btn btn-sm";
      pkLightboxSaveImg.textContent = "Lưu ảnh";
      pkLightboxRaw.before(pkLightboxSaveImg);
    }

    const syncLightboxView = () => {
      if (!pkLightbox || !pkLightboxImg || !lightboxItems.length) return;
      const safeIdx = ((lightboxIdx % lightboxItems.length) + lightboxItems.length) % lightboxItems.length;
      lightboxIdx = safeIdx;
      const cur = lightboxItems[safeIdx];
      setLightboxZoomed(false);
      pkLightboxImg.src = cur.src;
      pkLightboxImg.alt = cur.alt || "Ảnh phóng to";
      if (pkLightboxCaption) {
        pkLightboxCaption.textContent = `${cur.alt || "Ảnh đính kèm"} (${safeIdx + 1}/${lightboxItems.length})`;
      }
      if (pkLightboxRaw) pkLightboxRaw.href = cur.src;
      if (pkLightboxPrev) pkLightboxPrev.hidden = lightboxItems.length <= 1;
      if (pkLightboxNext) pkLightboxNext.hidden = lightboxItems.length <= 1;
      const canVerifyMedia = Boolean(resolveSafeSameOriginBridgeMediaUrl(cur.src) && cur.msgId);
      if (pkLightboxCopyImg) {
        pkLightboxCopyImg.disabled = !canVerifyMedia;
        pkLightboxCopyImg.title = canVerifyMedia
          ? "Sao chép ảnh (dữ liệu PNG an toàn)"
          : "Chỉ hỗ trợ sao chép ảnh từ nguồn máy chủ nội bộ đã xác minh.";
      }
      if (pkLightboxSaveImg) {
        pkLightboxSaveImg.disabled = !canVerifyMedia;
        pkLightboxSaveImg.title = canVerifyMedia
          ? "Lưu ảnh an toàn từ máy chủ"
          : "Chỉ hỗ trợ lưu ảnh từ nguồn máy chủ nội bộ đã xác minh.";
      }
    };

    if (pkLightbox) {
      let viewerTimer = null;
      let viewerCheck = null;
      const checkViewerAccess = async () => {
        const cur = lightboxItems[lightboxIdx];
        const conv = selectedConvId;
        const path = resolveSafeSameOriginBridgeMediaUrl(cur?.src);
        if (!pkLightbox.open || !cur?.msgId || !path || viewerCheck) return;
        const controller = new AbortController();
        viewerCheck = controller;
        const stale = () => !pkLightbox.open || conv !== selectedConvId
          || lightboxItems[lightboxIdx] !== cur || viewerCheck !== controller;
        const timeout = setTimeout(() => controller.abort(), 8000);
        let attachmentsDenied = false;
        try {
          const result = await revalidateAuthorizedMediaTarget(conv, cur.msgId, path, controller.signal, stale, "xem ảnh");
          if (result.ok || stale()) return;
          attachmentsDenied = result.attachmentsDenied === true;
        } catch (_) {
          if (stale()) return;
        } finally {
          clearTimeout(timeout);
          if (viewerCheck === controller) viewerCheck = null;
        }
        cancelPendingMediaAction();
        closeLightboxForReset();
        for (const anchor of pkMsgsBox.querySelectorAll("[data-pk-lightbox-src]")) {
          if (attachmentsDenied || anchor.getAttribute("data-pk-lightbox-src") === cur.src) anchor.remove();
        }
      };
      pkLightbox.addEventListener("close", () => {
        if (pkLightbox.open) return;
        clearInterval(viewerTimer);
        viewerTimer = null;
        viewerCheck?.abort();
        viewerCheck = null;
        if (Array.from(activeMediaControls).some(isClosedLightboxAction)) cancelPendingMediaAction();
      });
      window.__openInboxLightbox = (src, alt, msgId = "") => {
        if (!pkMsgsBox || typeof pkMsgsBox.querySelectorAll !== "function") return;
        cancelPendingMediaAction();
        const anchors = Array.from(pkMsgsBox.querySelectorAll("[data-pk-lightbox-src]"));
        lightboxItems = anchors
          .map((a) => ({
            src: a.getAttribute("data-pk-lightbox-src") || "",
            alt: a.getAttribute("data-pk-lightbox-alt") || "Ảnh đính kèm",
            msgId: a.closest?.(".pk-bubble")?.getAttribute("data-msg-id") || "",
          }))
          .filter((x) => Boolean(x.src));
        if (!lightboxItems.length && src) {
          lightboxItems = [{ src, alt: alt || "Ảnh đính kèm", msgId: String(msgId || "") }];
        }
        const wantedMsgId = String(msgId || "");
        let foundIdx = wantedMsgId
          ? lightboxItems.findIndex((x) => x.msgId === wantedMsgId && x.src === src)
          : -1;
        if (foundIdx < 0) foundIdx = lightboxItems.findIndex((x) => x.src === src);
        if (foundIdx < 0 && src) {
          lightboxItems.push({ src, alt: alt || "Ảnh đính kèm", msgId: wantedMsgId });
          foundIdx = lightboxItems.length - 1;
        }
        lightboxIdx = foundIdx >= 0 ? foundIdx : 0;
        syncLightboxView();
        if (typeof pkLightbox.showModal === "function" && !pkLightbox.open) {
          pkLightbox.showModal();
          if (viewerTimer === null) viewerTimer = setInterval(checkViewerAccess, 10000);
        }
      };
      if (pkLightboxCopyImg) {
        pkLightboxCopyImg.addEventListener("click", () => {
          const cur = lightboxItems[lightboxIdx];
          if (!cur) return;
          copyRevalidatedImage(selectedConvId, cur.msgId, cur.src, pkLightboxCopyImg);
        });
      }
      if (pkLightboxSaveImg) {
        pkLightboxSaveImg.addEventListener("click", () => {
          const cur = lightboxItems[lightboxIdx];
          if (!cur) return;
          saveRevalidatedMediaFile(selectedConvId, cur.msgId, cur.src, cur.alt || "anh-dinh-kem", pkLightboxSaveImg);
        });
      }
      if (pkLightboxPrev) {
        pkLightboxPrev.addEventListener("click", () => {
          cancelPendingMediaAction();
          lightboxIdx -= 1;
          syncLightboxView();
        });
      }
      if (pkLightboxNext) {
        pkLightboxNext.addEventListener("click", () => {
          cancelPendingMediaAction();
          lightboxIdx += 1;
          syncLightboxView();
        });
      }
      if (pkLightboxZoom && pkLightboxImg) {
        pkLightboxZoom.addEventListener("click", () => {
          setLightboxZoomed(!pkLightboxImg.classList.contains("is-zoomed"));
        });
        pkLightboxImg.addEventListener("click", () => {
          setLightboxZoomed(!pkLightboxImg.classList.contains("is-zoomed"));
        });
      }
      if (typeof document.addEventListener === "function") {
        document.addEventListener("keydown", (ev) => {
          if (pkLightbox.open) {
            if (ev.key === "ArrowLeft" && lightboxItems.length > 1) {
              ev.preventDefault();
              cancelPendingMediaAction();
              lightboxIdx -= 1;
              syncLightboxView();
            } else if (ev.key === "ArrowRight" && lightboxItems.length > 1) {
              ev.preventDefault();
              cancelPendingMediaAction();
              lightboxIdx += 1;
              syncLightboxView();
            }
          } else if (pkToggleCrmBtn && ev.ctrlKey && ev.key === "]") {
            ev.preventDefault();
            pkToggleCrmBtn.click();
          }
        });
      }
    }

    const renderAiActivityBar = (activity) => {
      if (stockReply) stockReply.hidden = true;
      if (!pkAiActivityBar) return;
      if (!activity || !activity.label) {
        pkAiActivityBar.hidden = true;
        pkAiActivityBar.classList.remove("is-working", "is-error");
        if (pkAiActivityText) pkAiActivityText.textContent = "";
        if (pkAiActivityFixLink) pkAiActivityFixLink.hidden = true;
        return;
      }
      const isErr = String(activity.level || "").toLowerCase() === "error";
      pkAiActivityBar.hidden = false;
      pkAiActivityBar.classList.toggle("is-working", !isErr);
      pkAiActivityBar.classList.toggle("is-error", isErr);
      const reason = String(activity.detail || "") + " " + activity.label;
      const price = /BLOCKED_HALLUCINATED_PRICE/i.test(reason);
      const model = /BLOCKED_MODEL_MISMATCH/i.test(reason);
      if (stockReply) stockReply.hidden = !(isErr && (price || model || /CATALOG|NO_SELLABLE/.test(reason)));
      if (pkAiActivityText) pkAiActivityText.textContent = isErr && (price || model)
        ? (price ? "Chưa gửi · Giá AI nêu chưa được xác minh. Hãy đối chiếu kho." : "Chưa gửi · Mẫu máy hoặc đời máy chưa khớp. Sale cần kiểm tra.")
        : isErr && /BLOCKED_SALES_REVIEW/.test(reason) ? "Chưa gửi · " + (reason.match(/BLOCKED_SALES_REVIEW:([^)]{1,160})/)?.[1] || "Sale cần kiểm tra nội dung.")
        : isErr && /CATALOG_STALE/.test(reason) ? "Kho chưa cập nhật. Hãy đồng bộ trước khi báo giá."
        : isErr && /BLOCKED_UNKNOWN_SKU/.test(reason) ? "Chưa gửi · Mã máy chưa được xác nhận trong kho."
        : String(activity.label || "");
      if (pkAiActivityFixLink) {
        const hay = `${activity.detail || ""} ${activity.label || ""}`.toUpperCase();
        pkAiActivityFixLink.hidden = !(isErr && (hay.includes("NO_SELLABLE_CATALOG_ITEMS") || hay.includes("CON_HANG") || hay.includes("CATALOG")));
      }
    };

    const syncWhoStatusUi = (meta) => {
      if (!pkWhoStatusBar) return;
      if (!selectedConvId || !meta || (!meta.who_sentence && !meta.who_label)) {
        pkWhoStatusBar.hidden = true;
        return;
      }
      const whoKey = ["you", "ai", "owner", "log"].includes(meta.who) ? meta.who : "log";
      pkWhoStatusBar.className = `pk-who-status-bar is-who-${whoKey}`;
      if (pkWhoStatusLabel) pkWhoStatusLabel.textContent = meta.who_label ? `${meta.who_label}: ` : "";
      if (pkWhoStatusSentence) pkWhoStatusSentence.textContent = meta.who_sentence || "";
      pkWhoStatusBar.hidden = false;
    };

    const syncCommentModeBarUi = (isFanpageComment) => {
      if (!pkCommentModeBar) return;
      if (!selectedConvId || !isFanpageComment) {
        pkCommentModeBar.hidden = true;
        if (pkSendBtn) pkSendBtn.textContent = commentReplyMode === "private_reply" ? "Nhắn riêng 1-1" : "Gửi ngay";
        return;
      }
      pkCommentModeBar.hidden = false;
      // Older saved drafts did not record whether the reply was public or private.
      const draft = convDrafts.get(selectedConvId);
      if (draft && draft.privateTargetId === undefined) {
        commentReplyMode = "private_reply";
        privateTargetId = draft.privateTargetId = "";
      }
      const preview = $("#pk-private-target");
      if (preview) {
        const latest = loadedMessages.findLast(m => m.sender_origin === "CUSTOMER");
        preview.hidden = commentReplyMode !== "private_reply";
        preview.textContent = privateTargetId && latest?.id === privateTargetId
          ? "Nhắn riêng cho tác giả bình luận “" + String(latest.content_text || "").slice(0, 90) + "”"
          : "Kiểm tra bình luận mới nhất rồi chọn lại cách trả lời.";
      }
      for (const b of pkCommentModeBtns) {
        const m = b.getAttribute("data-pk-reply-mode") || "comment";
        b.classList.toggle("is-active", m === commentReplyMode);
        b.setAttribute("aria-pressed", String(m === commentReplyMode));
      }
      if (pkSendBtn) {
        pkSendBtn.textContent = commentReplyMode === "private_reply" ? "Nhắn riêng 1-1" : "Gửi ngay";
      }
    };

    for (const mb of pkCommentModeBtns) {
      mb.addEventListener("click", () => {
        commentReplyMode = mb.getAttribute("data-pk-reply-mode") || "comment";
        privateTargetId = commentReplyMode === "private_reply"
          ? loadedMessages.findLast(m => m.sender_origin === "CUSTOMER")?.id || "" : "";
        saveCurrentDraft(selectedConvId);
        syncCommentModeBarUi(true);
      });
    }

    const syncYieldSelectUi = (yieldMinutes) => {
      if (!pkYieldSelect) return;
      pkYieldSelect.disabled = !selectedConvId;
      if (yieldMinutes !== undefined && yieldMinutes !== null && document.activeElement !== pkYieldSelect) {
        pkYieldSelect.value = String(yieldMinutes);
      }
    };

    const grade = $("#pk-grade");
    let gradedText = "";
    function showGrade(quality, text) {
      if (!grade) return;
      grade.hidden = !quality?.criteria;
      gradedText = grade.hidden ? "" : text;
      if (grade.hidden) return;
      grade.open = false;
      const names = {product:"Kho và giá", intent:"Ngữ cảnh", memory:"Nhu cầu", concern:"Băn khoăn",
        style:"Diễn đạt", next_step:"Bước tiếp", policy:"Chính sách"};
      const body = $("#pk-grade-body");
      body.replaceChildren();
      const label = quality.route === "auto" ? "Đạt kiểm tra" : "Sale cần duyệt";
      $("#pk-grade-label").textContent = quality.score + "/100 · " + label + (quality.round === 2 ? " · Đã sửa một lần" : "");
      grade.classList.toggle("needs-review", quality.route !== "auto");
      for (const [key,value] of Object.entries(quality.criteria)) {
        const chip = document.createElement("span");
        chip.textContent = (names[key] || key) + " " + value + "/" + quality.maxima[key];
        body.appendChild(chip);
      }
      for (const reason of quality.reasons || []) {
        const line = document.createElement("strong");
        line.textContent = reason;
        body.appendChild(line);
      }
    }
    if (grade && pkAiDraftEditor) pkAiDraftEditor.addEventListener("input", () => {
      if (pkAiDraftEditor.value.trim() !== gradedText) showGrade(null);
    });

    const clearAiDraftBanner = () => {
      showGrade(null);
      if (!pkAiDraftBanner || !pkAiDraftTextEl) return;
      pkAiDraftBanner.hidden = true;
      pkAiDraftBanner.removeAttribute("data-conv-id");
      pkAiDraftTextEl.textContent = "";
      if (pkAiDraftEditor) pkAiDraftEditor.value = "";
      if (pkAiDraftLearnWrap) pkAiDraftLearnWrap.hidden = true;
      currentDraftInstruction = "";
      currentOriginalDraftText = "";
    };

    const renderAiDraftBanner = (convId, draftText, { instruction = "", forceEditor = false } = {}) => {
      if (!pkAiDraftBanner || !pkAiDraftTextEl) return;
      if (!convId || convId !== selectedConvId) return;
      const clean = String(draftText || "").trim();
      const sig = `${convId}:${clean}`;
      if (!clean || sig === dismissedDraftSig) {
        clearAiDraftBanner();
        return;
      }
      const sameDraft = currentOriginalDraftText === clean && pkAiDraftBanner.getAttribute("data-conv-id") === convId;
      if (gradedText !== clean || !sameDraft) showGrade(null);
      if (!forceEditor && sameDraft && pkAiDraftEditor && pkAiDraftEditor.value.trim() !== clean) return;
      pkAiDraftBanner.setAttribute("data-conv-id", convId);
      pkAiDraftTextEl.textContent = clean;
      if (!sameDraft || forceEditor) {
        if (editReason) editReason.value = "";
        currentOriginalDraftText = clean;
      }
      if (instruction) {
        currentDraftInstruction = instruction;
      }
      if (pkAiDraftEditor && (forceEditor || !sameDraft || document.activeElement !== pkAiDraftEditor || !pkAiDraftEditor.value)) {
        pkAiDraftEditor.value = clean;
      }
      if (pkAiDraftLearnWrap) {
        pkAiDraftLearnWrap.hidden = !currentDraftInstruction;
      }
      pkAiDraftBanner.hidden = false;
    };

    if (pkAiDraftEditor) {
      pkAiDraftEditor.addEventListener("input", () => {
        if (pkAiDraftTextEl) pkAiDraftTextEl.textContent = pkAiDraftEditor.value;
        if (pkAiDraftLearnWrap) {
          const edited = pkAiDraftEditor.value.trim() !== currentOriginalDraftText.trim();
          pkAiDraftLearnWrap.hidden = !(edited || Boolean(currentDraftInstruction));
        }
      });
    }

    const syncComposerControls = () => {
      const ready = isConvReadyForSend(selectedConvId);
      const isSending = Boolean(selectedConvId) && sendingConvIds.has(selectedConvId);
      const isSuggesting = Boolean(selectedConvId) && aiSuggestInFlightConv === selectedConvId;
      const hasInvalidReply = Boolean(activeReplyTo && activeReplyTo.invalid === true);
      if (pkReplyInput) pkReplyInput.disabled = !ready;
      if (pkSendBtn) {
        pkSendBtn.disabled = !ready || isSending || hasInvalidReply;
        if (isSending) {
          pkSendBtn.setAttribute("aria-busy", "true");
        } else {
          pkSendBtn.removeAttribute("aria-busy");
        }
      }
      if (pkSuggestBtn) {
        pkSuggestBtn.disabled = !ready || isSuggesting;
        pkSuggestBtn.textContent = isSuggesting ? "AI đang soạn..." : "AI Gợi ý trả lời";
      }
      if (pkInlineAiDraftBtn) {
        pkInlineAiDraftBtn.disabled = !ready || isSuggesting || isSending;
        pkInlineAiDraftBtn.textContent = isSuggesting ? "✨ Đang soạn..." : "✨ AI soạn";
      }
      if (pkAiWorkingBar) {
        pkAiWorkingBar.hidden = !isSuggesting;
      }
      const mode = loadedConvMeta?.ctdozlite_mode;
      const isTextOnlyCtdo = mode === "text" && !loadedConvMeta?.ctdozlite_v2;
      const notice = $("#chat-native-mode");
      if (notice) {
        notice.hidden = !(mode === "disabled" || isTextOnlyCtdo);
        notice.textContent =
          mode === "disabled" ? "ctdozlite · Đang tắt kết nối" : "ctdozlite v0.1.8 · Chỉ gửi văn bản";
        pkRoot.classList.toggle("chat-text-only", isTextOnlyCtdo);
      }
      if (pkQuickUploadImgBtn) pkQuickUploadImgBtn.disabled = !ready || isTextOnlyCtdo || isUploadingQuickMedia;
      if (pkMarkUnreadBtn) pkMarkUnreadBtn.disabled = !ready;
      if (pkAiDraftRedoBtn) pkAiDraftRedoBtn.disabled = !ready || isSuggesting;
      syncNoteComposerControls();
      if (pkAiDraftUseBtn) pkAiDraftUseBtn.disabled = !ready;
      if (pkAiDraftSendBtn) pkAiDraftSendBtn.disabled = !ready || isSending;
    };

    if (pkAiDraftUseBtn) {
      pkAiDraftUseBtn.addEventListener("click", () => {
        if (!pkReplyInput || !pkAiDraftTextEl || !pkAiDraftBanner) return;
        if (pkAiDraftBanner.getAttribute("data-conv-id") !== selectedConvId) return;
        if (!isConvReadyForSend(selectedConvId)) return;
        const txt = pkAiDraftEditor ? pkAiDraftEditor.value : (pkAiDraftTextEl.textContent || "");
        pkReplyInput.value = txt;
        saveCurrentDraft(selectedConvId);
        pkReplyInput.focus();
        clearAiDraftBanner();
      });
    }
    if (pkAiDraftDismissBtn) {
      pkAiDraftDismissBtn.addEventListener("click", () => {
        const bannerConv = pkAiDraftBanner ? (pkAiDraftBanner.getAttribute("data-conv-id") || selectedConvId) : selectedConvId;
        const curTxt = pkAiDraftEditor ? pkAiDraftEditor.value.trim() : (pkAiDraftTextEl ? pkAiDraftTextEl.textContent.trim() : "");
        if (bannerConv && curTxt) dismissedDraftSig = `${bannerConv}:${curTxt}`;
        clearAiDraftBanner();
        if (bannerConv) {
          const fd = new FormData();
          fd.set("csrf_token", pkCsrf);
          fetch(`/api/chat/${encodeURIComponent(bannerConv)}/draft-dismiss`, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          }).catch(() => {});
        }
      });
    }

    const handoffLabels = {
      AI_AUTO: { label: "AI tự động", cls: "badge badge-ok" },
      AI_DRAFT: { label: "AI nháp", cls: "badge badge-info" },
      HUMAN_ACTIVE: { label: "Sale đang trực", cls: "badge badge-warn" },
      WAITING_HUMAN: { label: "Cần Sale!", cls: "badge badge-danger" },
    };

    const syncHandoffButtonsUi = (state, version = null) => {
      displayedHandoffVersion = Number.isSafeInteger(version) && version >= 0 ? version : null;
      for (const b of handoffBtns) {
        const target = b.getAttribute("data-pk-set-handoff") || "";
        b.disabled = !selectedConvId || displayedHandoffVersion === null;
        const isMatch = Boolean(selectedConvId) && target === state;
        b.classList.toggle("btn-primary", isMatch);
        b.classList.toggle("is-active", isMatch);
      }
      const hm = handoffLabels[state] || { label: state || "-", cls: "badge badge-neutral" };
      if (pkHandoffEl) {
        pkHandoffEl.className = hm.cls;
        pkHandoffEl.textContent = hm.label;
        pkHandoffEl.hidden = !selectedConvId;
      }
    };

    const deliveryStatusLabels = {
      queued: "Đang xếp hàng gửi",
      sending: "Đang gửi, chờ xác nhận",
      sent: "Đã gửi",
      blocked: "Bị chặn gửi",
      failed: "Gửi thất bại",
      uncertain: "Chưa rõ kết quả (UNCERTAIN)",
      recorded_only: "Đã lưu trên Bridge",
    };

    const renderStreamStatusMessage = (text, { isError = false, retryConvId = "" } = {}) => {
      if (!pkMsgsBox) return;
      if (pkPinnedBar) {
        pkPinnedBar.replaceChildren();
        pkPinnedBar.hidden = true;
      }
      renderedMessages = null;
      pkMsgsBox.replaceChildren();
      const wrap = document.createElement("div");
      wrap.style.textAlign = "center";
      wrap.style.margin = "auto";
      wrap.style.color = isError ? "var(--danger, #f87171)" : "var(--muted)";
      const p = document.createElement("p");
      p.textContent = text;
      wrap.appendChild(p);
      if (isError && retryConvId) {
        const retryBtn = document.createElement("button");
        retryBtn.type = "button";
        retryBtn.className = "btn btn-sm";
        retryBtn.textContent = "Thử tải lại";
        retryBtn.addEventListener("click", () => {
          if (selectedConvId === retryConvId) {
            renderStreamStatusMessage("Đang tải tin nhắn...");
            loadSelectedConversation(retryConvId, true);
          }
        });
        wrap.appendChild(retryBtn);
      }
      pkMsgsBox.appendChild(wrap);
    };

    const loadOlderMessages = async () => {
      const targetConvId = selectedConvId;
      const cursor = loadedOldestCursor;
      if (!targetConvId || !cursor || isLoadingOlder || loadedConvId !== targetConvId) return;
      olderLoadGen += 1;
      const myGen = olderLoadGen;
      isLoadingOlder = true;
      historyRead = startRead();
      const button = pkMsgsBox.querySelector("[data-pk-load-older]");
      if (button) button.disabled = true;
      try {
        const res = await fetch(
          `/api/chat/${encodeURIComponent(targetConvId)}/messages?before=${encodeURIComponent(cursor)}`,
          { headers: { Accept: "application/json" }, cache: "no-store", signal: readSignal(historyRead) }
        );
        if (myGen !== olderLoadGen || targetConvId !== selectedConvId) return;
        if (res.status === 401 || res.status === 403) {
          handleSearchAccessDenied(targetConvId, res.status);
          return;
        }
        if (!res.ok) {
          showToast("Không thể tải thêm tin nhắn cũ.");
          return;
        }
        const data = await res.json();
        if (myGen !== olderLoadGen || targetConvId !== selectedConvId) return;
        if (!data || data.ok !== true || !data.conversation) return;
        const retId = data.conversation.id !== undefined && data.conversation.id !== null ? String(data.conversation.id) : "";
        if (retId !== targetConvId) return;
        loadedMessages = mergeMessagesById(loadedMessages, data.messages || [], "prepend");
        loadedHasMore = Boolean(data.has_more);
        loadedOldestCursor = data.next_cursor || "";
        isLoadingOlder = false;
        renderMessagesIntoStream(loadedMessages, false, loadedConvMeta, { preserveScrollOnPrepend: true });
      } catch (_) {
        if (myGen === olderLoadGen && targetConvId === selectedConvId) {
          showToast("Lỗi kết nối khi tải tin nhắn cũ.");
        }
      } finally {
        if (myGen === olderLoadGen) {
          isLoadingOlder = false;
          const current = pkMsgsBox.querySelector("[data-pk-load-older]");
          if (current) current.disabled = false;
        }
      }
    };

    const loadNewerMessages = async () => {
      const targetConvId = selectedConvId;
      const cursor = loadedNewerCursor;
      if (!targetConvId || !cursor || !isDetachedHistoryView || isLoadingNewer || loadedConvId !== targetConvId) return;
      newerLoadGen += 1;
      const myGen = newerLoadGen;
      isLoadingNewer = true;
      newerRead?.abort();
      newerRead = startRead();
      try {
        const res = await fetch(
          `/api/chat/${encodeURIComponent(targetConvId)}/messages?after=${encodeURIComponent(cursor)}`,
          { headers: { Accept: "application/json" }, cache: "no-store", signal: readSignal(newerRead) }
        );
        if (myGen !== newerLoadGen || targetConvId !== selectedConvId) return;
        if (res.status === 401 || res.status === 403) {
          handleSearchAccessDenied(targetConvId, res.status);
          return;
        }
        if (!res.ok) return;
        const data = await res.json();
        if (myGen !== newerLoadGen || targetConvId !== selectedConvId) return;
        if (!data || data.ok !== true || !data.conversation || String(data.conversation.id || "") !== targetConvId) return;
        loadedMessages = mergeMessagesById(loadedMessages, data.messages || [], "poll");
        loadedHasNewer = Boolean(data.has_more);
        loadedNewerCursor = data.has_more ? (data.next_cursor || data.latest_cursor || "") : "";
        isDetachedHistoryView = loadedHasNewer;
        if (!isDetachedHistoryView && data.latest_cursor) {
          loadedLatestCursor = String(data.latest_cursor);
        }
        isLoadingNewer = false;
        renderMessagesIntoStream(loadedMessages, false, loadedConvMeta);
      } catch (_) {
        /* keep current detached history window intact */
      } finally {
        if (myGen === newerLoadGen) isLoadingNewer = false;
      }
    };

    const findLoadedMessageForQuote = (quoteRef) => {
      if (!quoteRef) return { target: null, ambiguous: false };
      const qid = quoteRef.id ? String(quoteRef.id).trim() : "";
      const qext = quoteRef.external_msg_id ? String(quoteRef.external_msg_id).trim() : "";
      const qcli = quoteRef.cli_msg_id ? String(quoteRef.cli_msg_id).trim() : "";
      const byId = qid
        ? loadedMessages.filter((cand) => cand && typeof cand === "object" && cand.id !== undefined && cand.id !== null && String(cand.id).trim() === qid)
        : [];
      let matches = byId;
      if (matches.length === 0) {
        matches = loadedMessages.filter((cand) => {
          if (!cand || typeof cand !== "object") return false;
          const cext = cand.external_msg_id !== undefined && cand.external_msg_id !== null ? String(cand.external_msg_id).trim() : "";
          const ccli = cand.cli_msg_id !== undefined && cand.cli_msg_id !== null ? String(cand.cli_msg_id).trim() : "";
          if (qext && cext && cext === qext) return true;
          if (qcli && ccli && ccli === qcli) return true;
          if (qext && ccli && ccli === qext) return true;
          if (qid && (cext === qid || ccli === qid)) return true;
          return false;
        });
      }
      if (matches.length > 1) return { target: null, ambiguous: true };
      return { target: matches[0] || null, ambiguous: false };
    };

    const focusBubbleElement = (msgId) => {
      if (!pkMsgsBox || !msgId) return false;
      const targetStr = String(msgId);
      const bubbles = $$(".pk-bubble", pkMsgsBox);
      const hit = bubbles.find((b) => (b.dataset?.msgId || b.getAttribute("data-msg-id")) === targetStr) || null;
      if (!hit) return false;
      for (const prevHit of bubbles) {
        prevHit.classList.remove("pk-quote-jump-hit");
      }
      const more = hit.querySelector?.(".pk-read-toggle");
      if (more?.getAttribute("aria-expanded") === "false") more.click();
      const rect = hit.getBoundingClientRect();
      const stream = pkMsgsBox.getBoundingClientRect();
      pkMsgsBox.scrollTop += rect.top - stream.top - Math.max(0, (stream.height - rect.height) / 2);
      hit.classList.add("pk-focus-hit", "pk-quote-jump-hit");
      if (typeof setTimeout === "function") {
        setTimeout(() => {
          hit.classList.remove("pk-quote-jump-hit");
        }, 2200);
      }
      return true;
    };

    const locateQuotedMessage = async (quoteRef, convId, originMsgId = "") => {
      if (!quoteRef || !convId || selectedConvId !== convId) return;
      const originScrollTop = pkMsgsBox ? (pkMsgsBox.scrollTop || 0) : 0;
      let lookup = findLoadedMessageForQuote(quoteRef);
      if (lookup.ambiguous) {
        showToast("Không thể xác định duy nhất tin nhắn gốc.");
        return;
      }
      let pagesLoaded = 0;
      while (!lookup.target && pagesLoaded < 5 && loadedHasMore && loadedOldestCursor && selectedConvId === convId) {
        const beforeCount = loadedMessages.length;
        const prevCursor = loadedOldestCursor;
        await loadOlderMessages();
        pagesLoaded += 1;
        if (selectedConvId !== convId) return;
        lookup = findLoadedMessageForQuote(quoteRef);
        if (lookup.ambiguous) {
          showToast("Không thể xác định duy nhất tin nhắn gốc.");
          return;
        }
        if (loadedMessages.length === beforeCount && loadedOldestCursor === prevCursor) break;
      }
      if (selectedConvId !== convId) return;
      if (lookup.target && focusBubbleElement(lookup.target.id)) {
        if (originMsgId && String(originMsgId) !== String(lookup.target.id)) {
          quoteJumpReturn = { convId, msgId: String(originMsgId), scrollTop: originScrollTop };
          syncQuoteReturnUi();
        }
        return;
      }
      showToast("Không tìm thấy tin nhắn gốc trong lịch sử đã tải.");
    };

    // Per-tab presentation only. Never cache message bodies or mutate a provider.
    const privateMarks = new Map();
    const markKey = (cid, id) => JSON.stringify([loadedConvMeta?.account_id, cid, String(id).trim()]);
    const renderPinnedBar = (list, convId) => {
      if (!pkPinnedBar) return;
      const visible = list.filter(m => m && !isMessageRecalledClient(m) && !isMessageDeletedClient(m)
        && privateMarks.get(markKey(convId, m.id)) !== "hide");
      const pinnedMsgs = visible.filter(m => m.is_pinned === true || m.pinned === true);
      pkPinnedBar.replaceChildren();
      const saved = visible.filter(m => privateMarks.get(markKey(convId, m.id)) === "save");
      if (saved.length) {
        const jump = document.createElement("select");
        jump.setAttribute("aria-label", "Tin lưu riêng trong thẻ này");
        jump.add(new Option("★ Lưu riêng (" + saved.length + ")", ""));
        for (const m of saved.slice().reverse()) {
          jump.add(new Option((formatInboxSnippetText(m.content_text || "", m) || "Tin đính kèm").slice(0, 70), m.id));
        }
        jump.onchange = () => {
          const id = jump.value;
          jump.selectedIndex = 0;
          if (id && jump.isConnected && convId === selectedConvId && convId === loadedConvId)
            locateQuotedMessage({id}, convId);
        };
        pkPinnedBar.appendChild(jump);
      }
      if (!pinnedMsgs.length) {
        pkPinnedBar.hidden = !saved.length;
        return;
      }
      const latestPin = pinnedMsgs[pinnedMsgs.length - 1];
      const pinBtn = document.createElement("button");
      pinBtn.type = "button";
      pinBtn.className = "pk-pinned-jump-btn";
      const excerpt = (latestPin.is_recalled || latestPin.recalled)
        ? "Tin nhắn đã được thu hồi"
        : formatInboxSnippetText(latestPin.content_text || "", latestPin);
      pinBtn.textContent = pinnedMsgs.length > 1
        ? `📌 Đã ghim (${pinnedMsgs.length}): ${excerpt}`
        : `📌 Đã ghim: ${excerpt}`;
      pinBtn.addEventListener("click", () => {
        locateQuotedMessage({ id: latestPin.id }, convId);
      });
      pkPinnedBar.appendChild(pinBtn);
      pkPinnedBar.hidden = false;
    };

    const isLatestMessageVisible = () => {
      if (findPanel && !findPanel.hidden) return false;
      if (isDetachedHistoryView) return false;
      if (document.hidden) return false;
      if (typeof document.hasFocus === "function" && !document.hasFocus()) return false;
      if (inMobileList()) return false;
      if (!pkMsgsBox) return false;
      const clientH = Number(pkMsgsBox.clientHeight || 0);
      const rectH = typeof pkMsgsBox.getBoundingClientRect === "function"
        ? Number(pkMsgsBox.getBoundingClientRect().height || 0)
        : 0;
      const visibleH = clientH > 0 ? clientH : rectH;
      if (visibleH <= 0) return false;
      if (clientH > 0) {
        const dist = (pkMsgsBox.scrollHeight || 0) - (pkMsgsBox.scrollTop || 0) - clientH;
        return dist <= 120;
      }
      return true;
    };

    const maybeFlushDeferredMarkRead = () => {
      if (!deferredMarkReadConvId || deferredMarkReadConvId !== selectedConvId) return;
      if (!loadedConvMeta || String(loadedConvMeta.id || "") !== selectedConvId) return;
      if (!isLatestMessageVisible()) return;
      const convId = selectedConvId;
      deferredMarkReadConvId = "";
      const row = findConvRow(convId);
      const rowUnread = Boolean(
        row && (row.classList.contains("is-unread") || row.getAttribute("data-conv-unread") === "1")
      );
      if (rowUnread || Boolean(loadedConvMeta.is_unread)) {
        const lastSeenMsg = loadedMessages.length ? loadedMessages[loadedMessages.length - 1] : null;
        const lastSeenId = lastSeenMsg && lastSeenMsg.id ? String(lastSeenMsg.id) : "";
        const ctxVer = typeof loadedConvMeta.context_version === "number" ? loadedConvMeta.context_version : null;
        markConvReadOnServer(convId, {
          expectedContextVersion: ctxVer,
          lastSeenMessageId: lastSeenId,
          unreadVersion: loadedConvMeta.unread_version,
        });
      }
    };

    async function saveAlbum(button, entries) {
      const albumConvId = selectedConvId;
      if (!albumConvId || loadedConvId !== albumConvId) return;
      const safeEntries = [];
      for (const entry of (Array.isArray(entries) ? entries : [])) {
        const msgId = String(entry?.msgId || "").trim();
        const safePath = resolveSafeSameOriginBridgeMediaUrl(entry?.src || "");
        if (!msgId || !safePath) {
          showToast("Chỉ hỗ trợ lưu album từ nguồn máy chủ nội bộ đã xác minh.");
          return;
        }
        safeEntries.push({ msgId, safePath });
      }
      if (!safeEntries.length) return;
      cancelPendingMediaAction();
      const myGen = mediaActionGen;
      const ownerToken = Symbol("saveAlbum");
      mediaActionRead = startRead();
      const sig = readSignal(mediaActionRead);
      const isStale = () => (
        myGen !== mediaActionGen
        || albumConvId !== selectedConvId
        || loadedConvId !== albumConvId
        || !button.isConnected
      );
      acquireActionControl(button, ownerToken, activeMediaControls, "Tải tất cả");
      let saved = 0;
      try {
        const folder = await window.showDirectoryPicker({ mode: "readwrite" });
        if (isStale()) return;
        const prefix = "Zalo-" + Date.now();
        for (const { msgId, safePath } of safeEntries) {
          if (isStale()) return;
          const verified = await revalidateAuthorizedMediaTarget(
            albumConvId,
            msgId,
            safePath,
            sig,
            isStale,
            "lưu album"
          );
          if (!verified.ok) return;
          const response = await fetch(safePath, {
            cache: "no-store",
            redirect: "error",
            referrerPolicy: "no-referrer",
            signal: sig,
          });
          if (isStale()) return;
          if (response.status === 401) {
            handleSearchAccessDenied(albumConvId, 401);
            showToast("Phiên đăng nhập đã hết hạn hoặc không hợp lệ — không thể tải album.");
            return;
          }
          if (response.status === 403) {
            if (typeof invalidateAiAutonomy === "function") invalidateAiAutonomy();
            showToast("Bạn không có quyền tải tệp đính kèm.");
            return;
          }
          if (!response.ok) throw new Error("image");
          const mime = (response.headers.get("Content-Type") || "").split(";")[0].trim().toLowerCase();
          if (!ALLOWED_COPY_IMAGE_MIMES.has(mime)) throw new Error("format");
          const ext = mime.split("/")[1];
          const bytes = await readBoundedResponseBytes(response, MAX_SAVE_FILE_BYTES);
          if (isStale()) return;
          const name = prefix + "-" + String(saved + 1).padStart(2, "0") + "." + ext;
          const file = await folder.getFileHandle(name, { create: true });
          if (isStale()) return;
          const writable = await file.createWritable();
          const committed = await writeBytesToWritableSafely(writable, bytes, isStale);
          if (!committed || isStale()) return;
          button.textContent = ++saved + "/" + safeEntries.length;
        }
        if (!isStale()) showToast("Đã lưu " + saved + " ảnh.");
      } catch (err) {
        if (!isStale() && err && err.name !== "AbortError") {
          showToast("Đã lưu " + saved + "/" + safeEntries.length + " ảnh. Kiểm tra quyền thư mục và nguồn ảnh.");
        }
      } finally {
        releaseActionControl(button, ownerToken);
      }
    }
    function isStableGroupSenderId(val) {
      const s = String(val || "").trim();
      return Boolean(s) && !["0", "-1", "unknown", "null"].includes(s.toLowerCase());
    }
    function groupPhotoBubbles(list, from, group) {
      if (!list.some(m => m.media_metadata?.album_layout)) return;
      const elements = new Map($$(".pk-bubble", pkMsgsBox).map(el => [el.dataset.msgId, el]));
      for (let i = from; i < list.length; i++) {
        const first = list[i], layout = first.media_metadata?.album_layout;
        const n = layout?.total;
        if (!layout?.id || !Number.isInteger(n) || n < 2) continue;
        const firstSenderId = String(first.sender_id || "").trim();
        if (group && first.sender_origin === "CUSTOMER" && !isStableGroupSenderId(firstSenderId)) {
          const cell = elements.get(String(first.id));
          const gallery = cell?.querySelector(".pk-msg-gallery");
          if (gallery && first.content_kind === "IMAGE" && !first.is_recalled &&
              Number.isInteger(layout.index) && layout.index >= 0 && layout.index < n &&
              gallery.querySelectorAll(".pk-msg-img-link").length === 1) {
            gallery.dataset.photoSlot = `Ảnh ${layout.index + 1} / ${n}`;
          }
          continue;
        }
        if (i + n > list.length) continue;
        const cells = [], seen = new Set(), externalIds = new Set();
        const valid = list.slice(i, i+n).every(m => {
          const a = m.media_metadata?.album_layout, cell = elements.get(String(m.id));
          const body = (m.content_text || "").replace(/\[Ảnh đính kèm:[^\]]+\]\([^)\s]+\)/g, "").trim();
          const curSenderId = String(m.sender_id || "").trim();
          const extId = String(m.external_msg_id || "").trim();
          if ((body && !["[Hình ảnh]", "[Ảnh]"].includes(body)) ||
              cell?.querySelector(".pk-quote-row,.pk-bubble-delivery-note,.pk-msg-badges,.pk-read-toggle") ||
              (cells.length && cell.previousElementSibling !== elements.get(String(list[i + seen.size - 1].id))) ||
              a?.id !== layout.id || a.total !== n || !Number.isInteger(a.index) || a.index < 0 ||
              a.index >= n || cells[a.index] || seen.has(m.id) || (extId && externalIds.has(extId)) ||
              !cell || m.reply_to || m.is_recalled ||
              m.content_kind !== "IMAGE" || m.sender_origin !== first.sender_origin ||
              curSenderId !== firstSenderId || cell.querySelectorAll(".pk-msg-img-link").length !== 1 ||
              (m.caption_text && !["[Hình ảnh]", "[Ảnh]"].includes(m.caption_text.trim()))) return false;
          if (group && m.sender_origin === "CUSTOMER" && !isStableGroupSenderId(curSenderId)) return false;
          seen.add(m.id);
          if (extId) externalIds.add(extId);
          cells[a.index] = cell;
          return true;
        });
        if (!valid) continue;
        const album = document.createElement("section"), header = document.createElement("div");
        album.className = "pk-photo-album" + (first.sender_origin === "CUSTOMER" ? "" : " outgoing");
        header.className = "pk-album-heading";
        header.textContent = (group && first.sender_name ? first.sender_name + " · " : "") + n + " ảnh";
        if (typeof window.showDirectoryPicker === "function") {
          const button = document.createElement("button");
          button.type = "button";
          button.className = "btn btn-sm";
          button.textContent = "Tải tất cả";
          const albumEntries = cells.map(cell => {
            const link = cell.querySelector(".pk-msg-img-link");
            return {
              msgId: cell.getAttribute("data-msg-id") || "",
              src: link?.getAttribute("data-pk-lightbox-src") || link?.getAttribute("href") || "",
            };
          });
          button.addEventListener("click", () => saveAlbum(button, albumEntries));
          header.appendChild(button);
        }
        album.appendChild(header);
        elements.get(String(first.id)).before(album);
        // Keep the row order in sync with Desk photo_album_layout::album_row_plan.
        const cols = n >= 10 ? 4 : 3;
        const remainder = n % cols;
        const rows = n === 3 ? [1, 2] : remainder === 1 ? [2, cols - 1] : remainder ? [remainder] : [];
        if (cols === 4) album.classList.add("large");
        let slot = 0;
        while (slot < n) {
          const width = rows.shift() || cols;
          for (let col = 0; col < width; col++) {
            const cell = cells[slot++];
            cell.classList.add("pk-album-cell", "row-of-" + width);
            if (n > 4 && width < cols) cell.classList.add("wide");
            album.appendChild(cell);
          }
        }
        i += n - 1;
      }
    }

    const reactionRequests = new Set();
    const reactionLocked = action => ["PENDING", "LEASED", "SENDING", "UNCERTAIN", "QUARANTINED_RESTORE"]
      .includes(action?.status);
    const reactionLabel = action => {
      const icon = action.icon === "clear" ? "gỡ cảm xúc" : action.icon;
      switch (action.status) {
        case "SUCCEEDED": return "Nick gửi đã " + (action.icon === "clear" ? icon : "thả " + icon);
        case "PENDING": case "LEASED": case "SENDING": return "Đang chờ " + icon;
        case "UNCERTAIN": case "QUARANTINED_RESTORE": return "Chưa rõ kết quả " + icon + " · Không gửi lại";
        default: return "Không thực hiện được " + icon;
      }
    };
    const sendReaction = async (cid, msg, icon, trigger) => {
      if (!cid || selectedConvId !== cid || loadedConvId !== cid || !loadedConvMeta || !msg.can_react
          || !trigger.isConnected || reactionLocked(msg.reaction_action) || reactionRequests.has(msg.id)) return;
      const meta = loadedConvMeta;
      const request = {
        icon, request_id: crypto.getRandomValues(new Uint32Array(4)).join("-").padEnd(16, "0"),
        previous_task_id: msg.reaction_action?.task_id || "",
        expected_handoff_version: meta.handoff_version, expected_context_version: meta.context_version,
      };
      reactionRequests.add(msg.id);
      trigger.disabled = true;
      const current = () => selectedConvId === cid && loadedConvId === cid;
      try {
        const response = await fetch("/api/chat/" + encodeURIComponent(cid) + "/messages/"
          + encodeURIComponent(msg.id) + "/reaction", {
          method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": pkCsrf},
          cache: "no-store", redirect: "error", body: JSON.stringify(request),
        });
        if (!current()) return;
        if (response.status === 401 || response.status === 403) {
          handleSearchAccessDenied(cid, response.status);
          return;
        }
        const result = await response.json();
        if (!current()) return;
        if (response.status >= 500) throw new Error();
        if (!response.ok) {
          showToast(typeof result.detail === "string" ? result.detail : "Không thể gửi cảm xúc.");
        } else if (result.task_id && result.icon === icon && result.status) {
          showToast(reactionLabel(result));
        } else throw new Error();
      } catch (_) {
        if (current()) showToast("Chưa rõ kết quả cảm xúc. Kiểm tra trước khi gửi lại.");
      } finally {
        reactionRequests.delete(msg.id);
        if (current()) {
          loadedLatestCursor = "";
          await loadSelectedConversation(cid, false, {autoMarkRead: false});
          if (current() && trigger.isConnected) trigger.disabled = false;
        }
      }
    };
    const addReactionPicker = (toolbar, cid, msg) => {
      const picker = document.createElement("select");
      picker.className = "pk-react";
      picker.dataset.reactionFor = msg.id;
      picker.setAttribute("aria-label", "Cảm xúc Zalo");
      picker.add(new Option("Cảm xúc", ""));
      for (const icon of ["👍", "❤️", "😆", "😮", "😢", "😠", "clear"]) {
        picker.add(new Option(icon === "clear" ? "Gỡ cảm xúc" : icon, icon));
      }
      picker.disabled = reactionLocked(msg.reaction_action) || reactionRequests.has(msg.id);
      picker.addEventListener("change", () => {
        const icon = picker.value;
        picker.value = "";
        if (!icon || !loadedConvMeta) return;
        const nick = loadedConvMeta.source_refs?.badge_text || loadedConvMeta.account_name;
        const verb = icon === "clear" ? "Gỡ cảm xúc" : "Thả " + icon;
        if (window.confirm(verb + " bằng " + nick + " trong " + loadedConvMeta.customer_name + "?")) {
          sendReaction(cid, msg, icon, picker);
        }
      });
      toolbar.appendChild(picker);
    };

    const forwardDialog = $("#pk-forward");
    let forwardState = null;
    const resetForward = () => {
      if (!forwardState) return;
      forwardState.previewRead?.abort();
      forwardState = null;
      forwardDialog.close();
      $("#pk-forward-target").replaceChildren();
      $("#pk-forward-who").textContent = "";
      $("#pk-forward-body").textContent = "";
      $("#pk-forward-status").textContent = "";
      $("#pk-forward-confirm").disabled = true;
    };
    const openForward = (source, message) => {
      if (!forwardDialog || selectedConvId !== source || loadedConvId !== source || forwardState) return;
      const select = $("#pk-forward-target");
      select.disabled = false;
      select.replaceChildren(new Option("Chọn hội thoại…", ""));
      for (const row of pkConvList.querySelectorAll("[data-pk-conv-item]")) {
        const id = row.getAttribute("data-pk-conv-item");
        if (!id || id === source || (row.getAttribute("data-conv-channel") || "").toUpperCase() !== "ZALO") continue;
        const name = row.getAttribute("data-conv-name") || id;
        const account = row.getAttribute("data-conv-account") || "";
        select.add(new Option(name + " · " + account + " · " + id, id));
      }
      if (select.length < 2) {
        select.replaceChildren();
        showToast("Chưa có hội thoại Zalo khác trong danh sách. Hãy mở rộng bộ lọc hoặc tải thêm.");
        return;
      }
      forwardState = { source, message, pending: false };
      $("#pk-forward-body").hidden = true;
      $("#pk-forward-status").textContent = "Chọn đích để kiểm tra quyền và xem lại nội dung.";
      forwardDialog.showModal();
    };
    if (forwardDialog) {
      const select = $("#pk-forward-target");
      const who = $("#pk-forward-who");
      const body = $("#pk-forward-body");
      const status = $("#pk-forward-status");
      const confirm = $("#pk-forward-confirm");
      const requestForward = async (send) => {
        const state = forwardState;
        if (!state || state.pending || !forwardDialog.open || selectedConvId !== state.source
            || loadedConvId !== state.source) return;
        const target = select.value;
        if (send && (!state.ticket || state.target !== target)) return;
        const generation = Symbol();
        state.generation = generation;
        confirm.disabled = true;
        const fd = new FormData();
        fd.set("csrf_token", pkCsrf);
        fd.set("target_id", target);
        if (send) {
          state.pending = true;
          select.disabled = true;
          fd.set("confirmation", state.ticket);
          status.textContent = "Đang gửi yêu cầu…";
        } else {
          state.previewRead?.abort();
          state.previewRead = startRead();
          state.ticket = "";
          who.textContent = body.textContent = "";
          body.hidden = true;
          status.textContent = target ? "Đang kiểm tra…" : "Chọn người nhận.";
          if (!target) return;
        }
        const current = () => forwardState === state && forwardDialog.open && state.generation === generation
          && selectedConvId === state.source && loadedConvId === state.source && select.value === target;
        try {
          const path = "/api/chat/" + encodeURIComponent(state.source) + "/messages/"
            + encodeURIComponent(state.message.id) + "/forward";
          const res = await fetch(path, {
            method: "POST", body: fd, cache: "no-store", redirect: "error",
            signal: send ? undefined : readSignal(state.previewRead),
          });
          if (!current()) return;
          if (res.status === 401) {
            resetForward();
            handleSearchAccessDenied(state.source, 401);
            return;
          }
          const data = await res.json();
          if (!current()) return;
          if (!res.ok) {
            if (res.status >= 500) throw new Error();
            if (res.status === 403 && typeof invalidateAiAutonomy === "function") {
              invalidateAiAutonomy();
            }
            const error = typeof data.detail === "string" ? data.detail : "Không thể chuyển tiếp. Kiểm tra lại quyền và tin gốc.";
            resetForward();
            showToast(error);
            return;
          }
          if (!send) {
            const preview = data.preview;
            if (!preview?.text || preview.target_id !== target || !data.confirmation) throw new Error();
            who.textContent = (preview.group ? "Nhóm " : "Người nhận ") + preview.recipient + " · " + preview.account;
            body.textContent = preview.text;
            body.hidden = false;
            state.target = target;
            state.ticket = data.confirmation;
            state.requestId = preview.client_request_id;
            status.textContent = "Chỉ gửi phần văn bản hiển thị ở trên.";
            confirm.disabled = false;
            return;
          }
          if (!data.ok || data.conversation_id !== target || data.client_request_id !== state.requestId) throw new Error();
          const labels = {
            sent: "Đã gửi tin chuyển tiếp.",
            queued: "Đã xếp hàng chuyển tiếp, chưa xác nhận gửi thành công.",
            sending: "Đang gửi tin chuyển tiếp, chưa có xác nhận.",
            blocked: "Chuyển tiếp bị chặn.",
            failed: "Chuyển tiếp thất bại.",
          };
          if (!Object.hasOwn(labels, data.delivery_status)) throw new Error();
          resetForward();
          showToast(labels[data.delivery_status]);
        } catch (_) {
          if (!current()) return;
          resetForward();
          showToast(send ? "Chưa rõ kết quả. Kiểm tra hội thoại đích trước khi gửi lại. Mã " + state.requestId
            : "Không tải được bản xem trước.");
        }
      };
      select.addEventListener("change", () => requestForward(false));
      confirm.addEventListener("click", () => requestForward(true));
      const dismiss = () => {
        if (forwardState?.pending) showToast("Yêu cầu đã gửi. Hãy kiểm tra hội thoại đích trước khi gửi lại.");
        resetForward();
      };
      $("#pk-forward-cancel").addEventListener("click", dismiss);
      forwardDialog.addEventListener("cancel", dismiss);
      forwardDialog.addEventListener("close", () => { if (!forwardDialog.open) resetForward(); });
    }

    let activeStreamAnchor = null;
    let streamPinnedBottomAfterRender = false;
    let lastRenderedConvId = "";
    const renderMessagesIntoStream = (msgs, forceScroll = false, convMeta = null, { preserveScrollOnPrepend = false } = {}) => {
      if (!pkMsgsBox) return;
      const list = Array.isArray(msgs) ? msgs : [];
      if (forwardState && !forwardState.pending) {
        const original = forwardState.message;
        const current = list.find(m => m.id === original.id);
        if (!current?.can_forward_text || current.content_text !== original.content_text) resetForward();
      }
      reconcileActiveReplyTo(list, convMeta);
      const prior = renderedMessages;
      const isGroupConv = Boolean(convMeta && convMeta.peer_kind === "GROUP");
      let samePrefix = prior && !preserveScrollOnPrepend && prior.length <= list.length &&
        prior.every((m, i) => {
          const n = list[i];
          return m === n || (m.id === n.id && m.created_at === n.created_at &&
            m.sender_origin === n.sender_origin && m.sender_name === n.sender_name &&
            m.sender_id === n.sender_id &&
            m.delivery_status === n.delivery_status && m.delivery_error === n.delivery_error &&
            m.content_text === n.content_text && m.content_kind === n.content_kind &&
            Boolean(m.can_react) === Boolean(n.can_react) &&
            JSON.stringify(m.reaction_action) === JSON.stringify(n.reaction_action) &&
            Boolean(m.can_forward_text) === Boolean(n.can_forward_text) &&
            Boolean(m.can_quote) === Boolean(n.can_quote) &&
            Boolean(m.is_recalled || m.recalled) === Boolean(n.is_recalled || n.recalled) &&
            Boolean(m.is_edited || m.edited) === Boolean(n.is_edited || n.edited) &&
            Boolean(m.is_pinned || m.pinned) === Boolean(n.is_pinned || n.pinned) &&
            JSON.stringify(m.reply_to) === JSON.stringify(n.reply_to) &&
            JSON.stringify(m.reactions) === JSON.stringify(n.reactions) &&
            JSON.stringify(m.mentions) === JSON.stringify(n.mentions) &&
            JSON.stringify(m.media_urls) === JSON.stringify(n.media_urls) &&
            JSON.stringify(m.attachments) === JSON.stringify(n.attachments) &&
            m.caption_text === n.caption_text && m.external_msg_id === n.external_msg_id &&
            JSON.stringify(m.media_metadata) === JSON.stringify(n.media_metadata) &&
            JSON.stringify(m.call_metadata) === JSON.stringify(n.call_metadata));
        });
      if (samePrefix && list.length > prior.length) {
        const quoteChangedInPrior = prior.some((m) => {
          if (!m || (m.reply_to === undefined && m.reply_to_id === undefined)) return false;
          return JSON.stringify(normalizeReplyTo(m, prior)) !== JSON.stringify(normalizeReplyTo(m, list));
        });
        if (quoteChangedInPrior || (prior.length && list[prior.length]?.media_metadata?.album_layout?.id &&
            prior[prior.length-1].media_metadata?.album_layout?.id === list[prior.length].media_metadata.album_layout.id)) samePrefix = false;
      }
      if (samePrefix && prior.length === list.length) {
        if (forceScroll) pkMsgsBox.scrollTop = pkMsgsBox.scrollHeight;
        renderPinnedBar(list, selectedConvId);
        return;
      }
      const addedCount = (prior && !preserveScrollOnPrepend && list.length > prior.length)
        ? (list.length - prior.length)
        : 0;
      const appendFrom = samePrefix ? prior.length : 0;
      renderedMessages = list;

      const prevScrollHeight = pkMsgsBox.scrollHeight || 0;
      const prevScrollTop = pkMsgsBox.scrollTop || 0;
      const clientH = pkMsgsBox.clientHeight || 0;
      const wasNearBottom = clientH <= 0 || (prevScrollHeight - prevScrollTop - clientH) < 80;

      const captureVisibleBubbleAnchor = () => {
        if (!pkMsgsBox || typeof pkMsgsBox.getBoundingClientRect !== "function") return null;
        const streamTop = Number(pkMsgsBox.getBoundingClientRect().top || 0);
        const bubbles = $$(".pk-bubble", pkMsgsBox);
        for (const b of bubbles) {
          if (!b || typeof b.getBoundingClientRect !== "function") continue;
          const rect = b.getBoundingClientRect();
          const relBottom = (Number(rect.top || 0) + Number(rect.height || 0)) - streamTop;
          if (relBottom > 0) {
            const mid = b.dataset?.msgId || b.getAttribute?.("data-msg-id") || "";
            if (mid) return { msgId: String(mid), relTop: Number(rect.top || 0) - streamTop };
          }
        }
        return null;
      };
      const restoreVisibleBubbleAnchor = (anchor) => {
        if (!anchor || !pkMsgsBox || typeof pkMsgsBox.getBoundingClientRect !== "function") return false;
        const streamTop = Number(pkMsgsBox.getBoundingClientRect().top || 0);
        const hit = $$(".pk-bubble", pkMsgsBox).find(
          (b) => (b.dataset?.msgId || b.getAttribute?.("data-msg-id")) === anchor.msgId
        );
        if (!hit || typeof hit.getBoundingClientRect !== "function") return false;
        const newRelTop = Number(hit.getBoundingClientRect().top || 0) - streamTop;
        const delta = newRelTop - anchor.relTop;
        if (Math.abs(delta) > 0.5) {
          pkMsgsBox.scrollTop = Math.max(0, (pkMsgsBox.scrollTop || 0) + delta);
        }
        return true;
      };
      const visibleAnchor = (!forceScroll && !wasNearBottom && !preserveScrollOnPrepend)
        ? captureVisibleBubbleAnchor()
        : null;
      streamPinnedBottomAfterRender = Boolean(forceScroll || wasNearBottom);
      activeStreamAnchor = visibleAnchor ? { convId: selectedConvId, ...visibleAnchor } : null;

      const reusableImages = new Map();
      const sameRenderedConv = Boolean(selectedConvId) && lastRenderedConvId === selectedConvId;
      if (!appendFrom && sameRenderedConv && typeof pkMsgsBox.querySelectorAll === "function") {
        for (const existingImg of pkMsgsBox.querySelectorAll("img[data-pk-img-key]")) {
          const rKey = existingImg.getAttribute("data-pk-img-key");
          if (rKey && !reusableImages.has(rKey) && existingImg.complete && existingImg.naturalWidth > 0 && !existingImg.hidden) {
            reusableImages.set(rKey, existingImg);
          }
        }
      }
      lastRenderedConvId = selectedConvId || "";
      if (!appendFrom) pkMsgsBox.replaceChildren();
      renderPinnedBar(list, selectedConvId);
      if (list.length === 0) {
        const p = document.createElement("p");
        p.style.color = "var(--muted)";
        p.style.textAlign = "center";
        p.style.margin = "auto";
        p.textContent = "Chưa có tin nhắn nào trong hội thoại này.";
        pkMsgsBox.appendChild(p);
        return;
      }
      if (!appendFrom && loadedHasMore && loadedOldestCursor) {
        const loadWrap = document.createElement("div");
        loadWrap.className = "pk-load-older-wrap";
        loadWrap.style.textAlign = "center";
        loadWrap.style.marginBottom = "8px";
        const loadBtn = document.createElement("button");
        loadBtn.type = "button";
        loadBtn.className = "btn btn-sm";
        loadBtn.setAttribute("data-pk-load-older", "");
        loadBtn.disabled = isLoadingOlder;
        loadBtn.textContent = "Xem tin nhắn cũ hơn";
        loadBtn.addEventListener("click", loadOlderMessages);
        loadWrap.appendChild(loadBtn);
        pkMsgsBox.appendChild(loadWrap);
      }
      const syncJumpLatestUi = () => {
        if (!pkJumpLatestBtn || !pkMsgsBox) return;
        const dist = (pkMsgsBox.scrollHeight || 0) - (pkMsgsBox.scrollTop || 0) - (pkMsgsBox.clientHeight || 0);
        const hidden = list.length === 0 || (!isDetachedHistoryView && dist <= 160);
        pkJumpLatestBtn.hidden = hidden;
        if (hidden) {
          unseenNewCount = 0;
          pkJumpLatestBtn.textContent = "↓ Tin nhắn mới nhất";
        } else {
          pkJumpLatestBtn.textContent = unseenNewCount > 0
            ? `↓ ${unseenNewCount} tin nhắn mới`
            : "↓ Tin nhắn mới nhất";
        }
      };

      const parseMsgEpochMs = (raw) => {
        if (!raw || typeof raw !== "string") return NaN;
        const trimmed = raw.trim();
        if (!trimmed) return NaN;
        const norm = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(trimmed)
          ? `${trimmed.replace(" ", "T")}Z`
          : trimmed;
        return Date.parse(norm);
      };

      const fallbackCustomer = isGroupConv
        ? "Chưa xác định người gửi"
        : ((convMeta && convMeta.customer_name) || (pkNameEl ? pkNameEl.textContent.trim() : "") || "Khách hàng");
      const fallbackSale = (convMeta && convMeta.account_name) || "Sale CitiLap";
      const pendingImageLayouts = [];
      let prevDayLabel = "";
      let prevOrigin = "";
      let prevWho = "";
      let prevSenderId = "";
      let prevHasSenderIdentity = false;
      let prevEpochMs = NaN;
      let prevHasErr = false;

      // Read one preceding bubble for grouping when only appending.
      for (let i = Math.max(0, appendFrom - 1); i < list.length; i++) {
        const m = list[i];
        const origin = m.sender_origin || "CUSTOMER";
        const rawSenderName = (m.sender_name && String(m.sender_name).trim()) ? String(m.sender_name).trim() : "";
        const senderId = (m.sender_id !== undefined && m.sender_id !== null) ? String(m.sender_id).trim() : "";
        const groupDisplayName = isGroupConv && convMeta && convMeta.customer_name
          ? String(convMeta.customer_name).trim()
          : "";
        const isPlaceholderGroupName = isGroupConv && origin === "CUSTOMER" && (
          !rawSenderName
          || rawSenderName === "Thành viên nhóm"
          || rawSenderName === "Chưa xác định người gửi"
          || (!senderId && groupDisplayName && rawSenderName === groupDisplayName)
        );
        const explicitSenderName = isPlaceholderGroupName ? "" : rawSenderName;
        // In group chats, missing sender_id must never merge consecutive bubbles.
        const hasSenderIdentity = isGroupConv && origin === "CUSTOMER"
          ? Boolean(senderId)
          : Boolean(senderId || explicitSenderName);
        const who = explicitSenderName
          || (origin === "CUSTOMER" ? fallbackCustomer : origin === "AI" ? "Trợ lý AI" : fallbackSale);
        const ts = formatInboxTimestampVn(m.created_at);
        const spIdx = ts.indexOf(" ");
        const dayLabel = spIdx > 0 ? ts.slice(spIdx + 1) : "";
        const epochMs = parseMsgEpochMs(m.created_at);
        const dStatus = origin !== "CUSTOMER" && m.delivery_status ? String(m.delivery_status) : "";
        const dLabel = dStatus ? (deliveryStatusLabels[dStatus] || dStatus) : "";
        const hasErr = Boolean(dStatus && (dStatus === "blocked" || dStatus === "failed" || dStatus === "uncertain"));
        const isRecalled = isMessageRecalledClient(m);
        const isDeleted = isMessageDeletedClient(m);
        const isEdited = Boolean(m.is_edited || m.edited || m.edited_at);
        const isPinned = Boolean(m.is_pinned || m.pinned);

        if (i < appendFrom) {
          prevDayLabel = dayLabel;
          prevOrigin = origin;
          prevWho = who;
          prevSenderId = senderId;
          prevHasSenderIdentity = hasSenderIdentity;
          prevEpochMs = epochMs;
          prevHasErr = hasErr;
          continue;
        }
        if (prevDayLabel && dayLabel && dayLabel !== prevDayLabel) {
          const divWrap = document.createElement("div");
          divWrap.className = "pk-day-divider";
          const divTag = document.createElement("span");
          divTag.textContent = dayLabel;
          divWrap.appendChild(divTag);
          pkMsgsBox.appendChild(divWrap);
        }

        const sameGroupIdentity = isGroupConv && origin === "CUSTOMER"
          ? Boolean(hasSenderIdentity && prevHasSenderIdentity && (senderId ? senderId === prevSenderId : (!prevSenderId && prevWho === who)))
          : (prevWho === who && (!senderId || !prevSenderId || senderId === prevSenderId));

        const isGroupedPrev = Boolean(
          prevOrigin === origin
          && sameGroupIdentity
          && !prevHasErr
          && !hasErr
          && !dLabel
          && (!dayLabel || dayLabel === prevDayLabel)
          && !Number.isNaN(prevEpochMs)
          && !Number.isNaN(epochMs)
          && Math.abs(epochMs - prevEpochMs) <= 180000
        );

        const bubble = document.createElement("div");
        const localId = String(m.id ?? "").trim();
        const scope = selectedConvId;
        const privateKey = markKey(scope, localId);
        const changeMark = value => {
          if (!bubble.isConnected || !pkMsgsBox.contains(bubble) || selectedConvId !== scope
              || loadedConvId !== scope || markKey(scope, localId) !== privateKey) return;
          if (value === "hide" && !window.confirm("Ẩn tin này và bỏ lưu riêng trong thẻ này? Tin trên kênh và trong tìm kiếm vẫn giữ nguyên.")) return;
          if (value) privateMarks.set(privateKey, value);
          else privateMarks.delete(privateKey);
          renderedMessages = null;
          renderMessagesIntoStream(loadedMessages, false, loadedConvMeta);
        };
        if (isRecalled || isDeleted) privateMarks.delete(privateKey);
        if (privateMarks.get(privateKey) === "hide") {
          bubble.className = "pk-bubble is-private-hidden";
          bubble.setAttribute("data-msg-id", localId);
          const restore = document.createElement("button");
          restore.type = "button";
          restore.textContent = "Đã ẩn trong thẻ này · Hiện lại";
          restore.onclick = () => changeMark(null);
          bubble.appendChild(restore);
          pkMsgsBox.appendChild(bubble);
          prevOrigin = null;
          continue;
        }
        const baseCls = `pk-bubble ${origin === "CUSTOMER" ? "is-customer" : origin === "AI" ? "is-ai" : "is-sale"}${isRecalled ? " is-recalled" : ""}${isPinned ? " is-pinned" : ""}`;
        bubble.setAttribute("data-msg-id", String(m.id));
        if (senderId) bubble.setAttribute("data-sender-id", senderId);
        bubble.className = isGroupedPrev ? `${baseCls} is-grouped-prev` : baseCls;
        const metaText = `${who}${ts ? " · " + ts : ""}${dLabel ? " · " + dLabel : ""}`;
        bubble.setAttribute("title", metaText);
        if (!isGroupedPrev) {
          const meta = document.createElement("div");
          meta.className = "pk-bubble-meta";
          meta.textContent = metaText;
          bubble.appendChild(meta);
        }

        const messageConv = selectedConvId;
        const quoteInfo = normalizeReplyTo(m, list);
        if (quoteInfo) {
          const isPreviewOnly = Boolean(quoteInfo.preview_only);
          const qEl = document.createElement(isPreviewOnly ? "div" : "button");
          if (!isPreviewOnly) {
            qEl.type = "button";
            qEl.setAttribute("data-quote-target-id", quoteInfo.id || quoteInfo.external_msg_id || quoteInfo.cli_msg_id || "");
            qEl.setAttribute("aria-label", `Xem tin nhắn gốc của ${quoteInfo.sender_name}`);
          } else {
            qEl.setAttribute("role", "note");
            qEl.setAttribute("aria-label", `Bản xem trước tin gốc của ${quoteInfo.sender_name} (chỉ xem)`);
            qEl.title = "Bản xem trước tin gốc (chỉ xem)";
          }
          qEl.className = `pk-quote-block${isPreviewOnly ? " is-preview-only" : ""}${quoteInfo.recalled ? " is-recalled" : ""}`;
          const qAuthor = document.createElement("span");
          qAuthor.className = "pk-quote-author";
          qAuthor.textContent = quoteInfo.sender_name;
          const qExcerpt = document.createElement("span");
          qExcerpt.className = "pk-quote-excerpt";
          qExcerpt.textContent = quoteInfo.excerpt;
          if (quoteInfo.thumbnail_url && !quoteInfo.recalled && isSafeAttachmentUrl(quoteInfo.thumbnail_url)) {
            const qRow = document.createElement("span");
            qRow.className = "pk-quote-row";
            const qThumb = document.createElement("img");
            qThumb.className = "pk-quote-thumb";
            qThumb.src = quoteInfo.thumbnail_url;
            qThumb.alt = `Ảnh trích dẫn từ ${quoteInfo.sender_name}`;
            qThumb.loading = "lazy";
            qThumb.referrerPolicy = "no-referrer";
            const qBody = document.createElement("span");
            qBody.className = "pk-quote-body";
            qBody.append(qAuthor, qExcerpt);
            qRow.append(qThumb, qBody);
            qEl.appendChild(qRow);
          } else {
            qEl.append(qAuthor, qExcerpt);
          }
          if (!isPreviewOnly) {
            qEl.addEventListener("click", () => {
              locateQuotedMessage(quoteInfo, messageConv, String(m.id));
            });
          }
          bubble.appendChild(qEl);
        }

        const txt = document.createElement("div");
        const onBubbleImageLoad = (imgEl) => {
          if (!pkMsgsBox || selectedConvId !== messageConv) return;
          const ch = pkMsgsBox.clientHeight || 0;
          if (ch <= 0) return;
          if (pkMsgsBox.contains && !pkMsgsBox.contains(imgEl)) return;
          const prev = imgEl.getAttribute("data-prev-layout-h");
          if (prev === null || !imgEl.getBoundingClientRect) return;
          const iRect = imgEl.getBoundingClientRect();
          const delta = iRect.height - Number(prev);
          imgEl.setAttribute("data-prev-layout-h", String(iRect.height));
          const dist = (pkMsgsBox.scrollHeight || 0) - delta - (pkMsgsBox.scrollTop || 0) - ch;
          if (dist <= 80) {
            pkMsgsBox.scrollTop = pkMsgsBox.scrollHeight || 0;
            return;
          }
          if (activeStreamAnchor && activeStreamAnchor.convId === messageConv) {
            if (restoreVisibleBubbleAnchor(activeStreamAnchor)) return;
          }
          if (typeof pkMsgsBox.getBoundingClientRect === "function" && typeof imgEl.getBoundingClientRect === "function") {
            const sTop = Number(pkMsgsBox.getBoundingClientRect().top || 0);
            if (delta !== 0 && Number(iRect.top || 0) + Number(prev) <= sTop) {
              pkMsgsBox.scrollTop = Math.max(0, (pkMsgsBox.scrollTop || 0) + delta);
            }
          }
        };
        appendSafeMessageContent(txt, m.content_text || "", m, {
          onImageLoad: onBubbleImageLoad, pendingImages: pendingImageLayouts, reusableImages, convId: messageConv,
        });
        bubble.appendChild(txt);

        if (isEdited || isPinned) {
          const badgesWrap = document.createElement("div");
          badgesWrap.className = "pk-msg-badges";
          if (isPinned) {
            const pBadge = document.createElement("span");
            pBadge.className = "pk-msg-badge is-pinned";
            pBadge.textContent = "📌 Đã ghim";
            badgesWrap.appendChild(pBadge);
          }
          if (isEdited) {
            const eBadge = document.createElement("span");
            eBadge.className = "pk-msg-badge is-edited";
            eBadge.textContent = "Đã sửa";
            if (m.edited_at) eBadge.title = `Đã sửa lúc ${formatInboxTimestampVn(String(m.edited_at)) || String(m.edited_at)}`;
            badgesWrap.appendChild(eBadge);
          }
          bubble.appendChild(badgesWrap);
        }

        if (!isRecalled && !isDeleted && m.reaction_action) {
          const status = document.createElement("small");
          status.className = "pk-reaction-status";
          status.textContent = reactionLabel(m.reaction_action);
          bubble.appendChild(status);
        }
        if (!isRecalled && !isDeleted && Array.isArray(m.reactions) && m.reactions.length > 0) {
          const reactWrap = document.createElement("div");
          reactWrap.className = "pk-msg-reactions";
          for (const r of m.reactions) {
            if (!r || typeof r !== "object" || !r.icon) continue;
            const pill = document.createElement("span");
            pill.className = "pk-reaction-pill";
            const cnt = typeof r.count === "number" && r.count > 1 ? ` ${r.count}` : "";
            pill.textContent = `${String(r.icon)}${cnt}`;
            if (r.sender_name) pill.title = String(r.sender_name);
            reactWrap.appendChild(pill);
          }
          if (reactWrap.children.length > 0) bubble.appendChild(reactWrap);
        }

        const message = isRecalled ? "" : String(m.content_text || "");
        const key = JSON.stringify([messageConv, m.id]);
        const toolbar = document.createElement("div");
        toolbar.className = "pk-message-tools";
        if (message.length > 520 || message.split("\n").length > 9) {
          const more = document.createElement("button");
          more.type = "button";
          more.className = "pk-read-toggle";
          const update = () => {
            const open = expandedMessages.has(key);
            txt.classList.toggle("pk-truncated", !open);
            more.textContent = open ? "Thu gọn" : "Đọc tiếp";
            more.setAttribute("aria-expanded", String(open));
          };
          more.addEventListener("click", () => {
            if (expandedMessages.has(key)) expandedMessages.delete(key);
            else expandedMessages.add(key);
            update();
          });
          update();
          toolbar.appendChild(more);
        }
        if (!isRecalled && !isDeleted && !hasErr && pkReplyInput) {
          if (m.can_quote) {
            const replyBtn = document.createElement("button");
            replyBtn.type = "button";
            replyBtn.setAttribute("data-pk-native-quote", String(m.id));
            replyBtn.textContent = "Trả lời";
            replyBtn.title = "Trả lời trực tiếp tin nhắn này";
            replyBtn.addEventListener("click", () => {
              if (selectedConvId !== messageConv || !isConvReadyForSend(messageConv) || pkReplyInput.disabled) return;
              setReplyToPreview({ ...m, sender_name: who }, messageConv);
              pkReplyInput.focus();
            });
            toolbar.appendChild(replyBtn);
          } else if (message.trim() && !loadedConvMeta?.ctdozlite_mode && $("#pk-work-tabs")) {
            const quote = document.createElement("button");
            quote.type = "button";
            quote.textContent = "Trích dẫn";
            quote.title = "Chèn đoạn trích vào ô soạn tin";
            quote.addEventListener("click", () => {
              if (selectedConvId !== messageConv || !isConvReadyForSend(messageConv) || pkReplyInput.disabled) return;
              const excerpt = message.replace(/\[([^\]]+)\]\([^)]+\)/g, "[$1]").replace(/\s+/g, " ").trim();
              const line = "“" + excerpt.slice(0, 160) + (excerpt.length > 160 ? "…" : "") + "”\n";
              if (!pkReplyInput.value.startsWith(line)) pkReplyInput.value = line + pkReplyInput.value;
              pkReplyInput.dispatchEvent(new Event("input", { bubbles: true }));
              pkReplyInput.focus();
              saveCurrentDraft(messageConv);
            });
            toolbar.appendChild(quote);
          }
        }
        const msgIdStr = (m.id !== undefined && m.id !== null) ? String(m.id).trim() : "";
        if (!isRecalled && !isDeleted && !hasErr && msgIdStr && m.can_react) {
          addReactionPicker(toolbar, messageConv, m);
        }
        if (!isRecalled && !isDeleted && !hasErr && msgIdStr && m.can_forward_text) {
          const forward = document.createElement("button");
          forward.type = "button";
          forward.textContent = "Chuyển tiếp";
          forward.setAttribute("data-pk-forward", msgIdStr);
          forward.addEventListener("click", () => openForward(messageConv, m));
          toolbar.appendChild(forward);
        }
        if (!isRecalled && !isDeleted && !hasErr && msgIdStr && hasCopyableTextHint(m)) {
          const copyBtn = document.createElement("button");
          copyBtn.type = "button";
          copyBtn.setAttribute("data-pk-copy-msg-id", msgIdStr);
          copyBtn.textContent = "Sao chép";
          copyBtn.title = "Sao chép nội dung tin nhắn";
          copyBtn.addEventListener("click", () => {
            copyRevalidatedMessageText(messageConv, msgIdStr, copyBtn);
          });
          toolbar.appendChild(copyBtn);
          // No managed provider or translation endpoint. Never fall back to a browser service.
          const translate = document.createElement("button");
          translate.type = "button";
          translate.disabled = true;
          translate.textContent = "Dịch";
          translate.title = "Bridge chưa có dịch vụ dịch được phê duyệt.";
          toolbar.appendChild(translate);
        }
        if (!isRecalled && !isDeleted && !hasErr && msgIdStr && typeof txt.querySelectorAll === "function") {
          const renderedImgs = Array.from(txt.querySelectorAll(".pk-msg-img-link[data-pk-lightbox-src]"));
          if (renderedImgs.length === 1) {
            const safeImgPath = resolveSafeSameOriginBridgeMediaUrl(
              renderedImgs[0].getAttribute("data-pk-lightbox-src")
            );
            if (safeImgPath) {
              const copyImgBtn = document.createElement("button");
              copyImgBtn.type = "button";
              copyImgBtn.setAttribute("data-pk-copy-img-msg-id", msgIdStr);
              copyImgBtn.setAttribute("data-pk-copy-img-src", safeImgPath);
              copyImgBtn.textContent = "Sao chép ảnh";
              copyImgBtn.title = "Sao chép ảnh (dữ liệu PNG an toàn)";
              copyImgBtn.addEventListener("click", () => {
                copyRevalidatedImage(messageConv, msgIdStr, safeImgPath, copyImgBtn);
              });
              toolbar.appendChild(copyImgBtn);
            }
          }
        }
        if (localId && !isRecalled && !isDeleted && !hasErr) {
          const saved = privateMarks.get(privateKey) === "save";
          for (const [kind, label] of [["save", saved ? "Bỏ lưu riêng" : "Lưu riêng"], ["hide", "Ẩn riêng…"]]) {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.setAttribute("data-pk-private", kind);
            btn.textContent = label;
            btn.title = label + " trong thẻ này, không thay đổi trên kênh";
            btn.onclick = () => changeMark(kind === "save" && saved ? null : kind);
            toolbar.appendChild(btn);
          }
        }
        if (toolbar.children.length) bubble.appendChild(toolbar);
        if (hasErr) {
          const stNote = document.createElement("div");
          stNote.className = "pk-bubble-delivery-note";
          stNote.style.fontSize = "11px";
          stNote.style.marginTop = "4px";
          stNote.style.opacity = "0.9";
          stNote.textContent = dLabel;
          stNote.title = m.delivery_error || dLabel;
          bubble.appendChild(stNote);
        }
        txt.classList.add("pk-bubble-content");
        pkMsgsBox.appendChild(bubble);

        if (dayLabel) prevDayLabel = dayLabel;
        prevOrigin = origin;
        prevWho = who;
        prevSenderId = senderId;
        prevHasSenderIdentity = hasSenderIdentity;
        prevEpochMs = epochMs;
        prevHasErr = hasErr;
      }
      groupPhotoBubbles(list, appendFrom, isGroupConv);
      for (const image of pendingImageLayouts) {
        if (image.getBoundingClientRect) {
          image.setAttribute("data-prev-layout-h", String(image.getBoundingClientRect().height));
        }
      }
      if (preserveScrollOnPrepend) {
        const nextHeight = pkMsgsBox.scrollHeight || 0;
        pkMsgsBox.scrollTop = Math.max(0, (nextHeight - prevScrollHeight) + prevScrollTop);
      } else if (forceScroll || wasNearBottom) {
        pkMsgsBox.scrollTop = pkMsgsBox.scrollHeight || 0;
        unseenNewCount = 0;
      } else {
        pkMsgsBox.scrollTop = prevScrollTop;
        if (visibleAnchor) restoreVisibleBubbleAnchor(visibleAnchor);
        if (addedCount > 0) unseenNewCount += addedCount;
      }
      renderFacts(list);
      syncJumpLatestUi();
      syncQuoteReturnUi();
    };

    if (pkMsgsBox && typeof pkMsgsBox.addEventListener === "function") {
      // Keep the original controls in the bubble. Proxies reuse their live permission,
      // cancellation and confirmation handlers without moving a cell or duplicating IDs.
      let dismissMenu = null;
      const openMessageMenu = (ev) => {
        dismissMenu?.();
        const bubble = ev.target.closest?.(".pk-bubble[data-msg-id]");
        const tools = bubble?.querySelector(".pk-message-tools");
        const cid = loadedConvId;
        if (!bubble || !cid || selectedConvId !== cid) return;
        const selection = window.getSelection();
        if ((ev.shiftKey && ev.type === "contextmenu")
            || (selection && !selection.isCollapsed && selection.containsNode(bubble, true))) return;
        const controls = tools ? [...tools.querySelectorAll("button, select.pk-react")] : [];
        controls.push(...bubble.querySelectorAll("[data-pk-save-file-url]"));
        if (!controls.some(el => !el.disabled)) return;
        ev.preventDefault();
        const menu = document.createElement("div");
        menu.className = "pk-context-tools";
        menu.tabIndex = -1;
        menu.setAttribute("role", "group");
        menu.setAttribute("aria-label", "Thao tác tin nhắn");
        const owner = new AbortController();
        const options = {signal: owner.signal};
        const previous = document.activeElement;
        const valid = () => bubble.isConnected && pkMsgsBox.contains(bubble)
          && loadedConvId === cid && selectedConvId === cid;
        const observer = new MutationObserver(() => {
          if (!valid() || (tools && !bubble.contains(tools)) || controls.some(el => !bubble.contains(el))) dismiss();
        });
        const dismiss = (restore = false) => {
          if (owner.signal.aborted) return;
          owner.abort();
          observer.disconnect();
          menu.remove();
          dismissMenu = null;
          if (restore && valid()) (bubble.contains(previous) ? previous : controls.find(el => !el.disabled))
            ?.focus({preventScroll: true});
        };
        dismissMenu = dismiss;
        for (const source of controls) {
          const select = source.tagName === "SELECT";
          const item = document.createElement(select ? "select" : "button");
          if (select) {
            item.setAttribute("aria-label", source.getAttribute("aria-label"));
            for (const opt of source.options) item.add(new Option(opt.text, opt.value));
          } else {
            item.type = "button";
            item.textContent = source.textContent;
            const file = source.getAttribute("data-pk-save-file-name");
            if (file) item.textContent += " · " + file;
          }
          item.disabled = source.disabled;
          item.addEventListener(select ? "change" : "click", () => {
            dismiss();
            if (!valid() || !bubble.contains(source) || source.disabled) return;
            if (select) {
              source.value = item.value;
              source.dispatchEvent(new Event("change"));
            } else source.click();
          }, options);
          menu.appendChild(item);
        }
        document.body.appendChild(menu);
        const rect = (bubble.closest(".pk-photo-album") || bubble).getBoundingClientRect();
        const w = menu.offsetWidth, h = menu.offsetHeight;
        const anchor = bubble.getBoundingClientRect();
        const x = rect.right + w + 16 <= innerWidth ? rect.right + 8
          : rect.left >= w + 16 ? rect.left - w - 8 : ev.clientX || anchor.left;
        menu.style.left = Math.max(8, Math.min(x, innerWidth - w - 8)) + "px";
        menu.style.top = Math.max(8, Math.min(ev.clientY || anchor.top, innerHeight - h - 8)) + "px";
        observer.observe(pkMsgsBox, {childList: true, subtree: true});
        const outside = e => { if (!menu.contains(e.target)) dismiss(); };
        document.addEventListener("pointerdown", outside, {...options, capture: true});
        document.addEventListener("focusin", outside, options);
        pkMsgsBox.addEventListener("scroll", () => dismiss(), options);
        window.addEventListener("resize", () => dismiss(), options);
        window.addEventListener("blur", () => dismiss(), options);
        window.addEventListener("keydown", e => {
          if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation();
            dismiss(true);
          }
        }, {...options, capture: true});
        menu.querySelector(":enabled").focus({preventScroll: true});
      };
      pkMsgsBox.addEventListener("contextmenu", openMessageMenu);
      pkMsgsBox.addEventListener("keydown", ev => {
        if (ev.key === "ContextMenu" || (ev.shiftKey && ev.key === "F10")) openMessageMenu(ev);
      });
      pkMsgsBox.addEventListener("click", (ev) => {
        const saveBtn = ev.target?.closest?.("[data-pk-save-file-url]");
        if (!saveBtn) return;
        const bubble = saveBtn.closest(".pk-bubble");
        const msgId = bubble?.getAttribute("data-msg-id") || "";
        const fileUrl = saveBtn.getAttribute("data-pk-save-file-url") || "";
        const fileName = saveBtn.getAttribute("data-pk-save-file-name") || "tep-dinh-kem";
        if (!msgId || !fileUrl) return;
        saveRevalidatedMediaFile(selectedConvId, msgId, fileUrl, fileName, saveBtn);
      });
      pkMsgsBox.addEventListener("scroll", () => {
        if ((!findPanel || findPanel.hidden) && (pkMsgsBox.scrollTop || 0) < 48 && loadedHasMore && loadedOldestCursor && !isLoadingOlder) {
          loadOlderMessages();
        }
        const dist = (pkMsgsBox.scrollHeight || 0) - (pkMsgsBox.scrollTop || 0) - (pkMsgsBox.clientHeight || 0);
        streamPinnedBottomAfterRender = dist <= 80;
        if (streamPinnedBottomAfterRender) {
          activeStreamAnchor = null;
        } else if (typeof pkMsgsBox.getBoundingClientRect === "function") {
          const sTop = Number(pkMsgsBox.getBoundingClientRect().top || 0);
          const firstVis = $$(".pk-bubble", pkMsgsBox).find((b) => {
            if (!b || typeof b.getBoundingClientRect !== "function") return false;
            const r = b.getBoundingClientRect();
            return (Number(r.top || 0) + Number(r.height || 0)) - sTop > 0;
          });
          const fMid = firstVis ? (firstVis.dataset?.msgId || firstVis.getAttribute?.("data-msg-id") || "") : "";
          if (fMid) {
            activeStreamAnchor = {
              convId: selectedConvId,
              msgId: String(fMid),
              relTop: Number(firstVis.getBoundingClientRect().top || 0) - sTop,
            };
          }
        }
        if (isDetachedHistoryView && loadedHasNewer && loadedNewerCursor && !isLoadingNewer && dist < 48) {
          loadNewerMessages();
        }
        if (pkJumpLatestBtn) {
          pkJumpLatestBtn.hidden = !isDetachedHistoryView && dist <= 160;
          if (!isDetachedHistoryView && dist <= 160) {
            unseenNewCount = 0;
            pkJumpLatestBtn.textContent = "↓ Tin nhắn mới nhất";
          }
        }
        maybeFlushDeferredMarkRead();
      });
    }
    const restoreSearchTimelineAnchor = async () => {
      if (!searchTimelineAnchor || searchTimelineAnchor.convId !== selectedConvId || !pkMsgsBox) return;
      const anchor = searchTimelineAnchor;
      const convId = anchor.convId;
      cancelConflictingHistoryOps({ cancelFind: true });
      const myReturnGen = historyReturnGen;
      if (pkQuoteReturnBtn) pkQuoteReturnBtn.disabled = true;
      returnRead = startRead();
      const fetchJson = async (url) => {
        const res = await fetch(url, {
          headers: { Accept: "application/json" },
          cache: "no-store",
          signal: readSignal(returnRead),
        });
        if (myReturnGen !== historyReturnGen || convId !== selectedConvId) return { aborted: true };
        if (res.status === 401 || res.status === 403) return { denied: true, status: res.status };
        if (res.status === 404) return { notFound: true };
        if (!res.ok) return { error: true, status: res.status };
        const data = await res.json();
        if (myReturnGen !== historyReturnGen || convId !== selectedConvId) return { aborted: true };
        if (!data || data.ok !== true || !data.conversation || String(data.conversation.id || "") !== convId) {
          return { error: true };
        }
        return { ok: true, data };
      };
      try {
        let usedAround = false;
        let outcome = null;
        if (anchor.anchorMsgId) {
          usedAround = true;
          outcome = await fetchJson(
            `/api/chat/${encodeURIComponent(convId)}/messages/around/${encodeURIComponent(anchor.anchorMsgId)}?before_limit=50&after_limit=50`
          );
          if (outcome.notFound) {
            usedAround = false;
            outcome = await fetchJson(`/api/chat/${encodeURIComponent(convId)}/messages?limit=100`);
          }
        } else {
          outcome = await fetchJson(`/api/chat/${encodeURIComponent(convId)}/messages?limit=100`);
        }
        if (!outcome || outcome.aborted) return;
        if (outcome.denied) {
          handleSearchAccessDenied(convId, outcome.status);
          return;
        }
        if (!outcome.ok) {
          if (findPanel && !findPanel.hidden) {
            findState.error = "Không thể tải lại vị trí cũ. Vui lòng thử lại.";
            findState.retryAction = "return";
            syncFindUi();
          } else {
            showToast("Không thể tải lại vị trí cũ. Vui lòng thử lại.");
          }
          return;
        }

        const data = outcome.data;
        searchTimelineAnchor = null;
        quoteJumpReturn = null;
        findState = createEmptyFindState();
        loadedConvId = convId;
        loadedConvMeta = data.conversation;
        loadedMessages = Array.isArray(data.messages) ? data.messages : [];
        if (usedAround) {
          loadedHasMore = Boolean(data.has_older ?? data.has_more);
          loadedOldestCursor = data.older_cursor || data.next_cursor || "";
          loadedHasNewer = Boolean(data.has_newer);
          loadedNewerCursor = data.newer_cursor || "";
          isDetachedHistoryView = Boolean(data.has_newer);
          if (!isDetachedHistoryView && data.latest_cursor) {
            loadedLatestCursor = String(data.latest_cursor);
          }
        } else {
          loadedHasMore = Boolean(data.has_more);
          loadedOldestCursor = data.next_cursor || "";
          loadedHasNewer = false;
          loadedNewerCursor = "";
          isDetachedHistoryView = false;
          if (data.latest_cursor) {
            loadedLatestCursor = String(data.latest_cursor);
          }
        }
        syncQuoteReturnUi();
        syncFindUi();
        renderMessagesIntoStream(loadedMessages, false, loadedConvMeta);
        clearFindFocusHighlight();
        syncComposerControls();
        if (usedAround && anchor.anchorMsgId) {
          const targetBubble = $$(".pk-bubble", pkMsgsBox).find(
            b => (b.dataset?.msgId || b.getAttribute("data-msg-id")) === String(anchor.anchorMsgId)
          );
          if (targetBubble && typeof targetBubble.getBoundingClientRect === "function") {
            const rect = targetBubble.getBoundingClientRect();
            const stream = pkMsgsBox.getBoundingClientRect();
            pkMsgsBox.scrollTop += (rect.top - stream.top) - Number(anchor.anchorRelTop || 0);
          } else {
            pkMsgsBox.scrollTop = Math.max(0, anchor.scrollTop || 0);
          }
        } else {
          pkMsgsBox.scrollTop = Math.max(0, anchor.scrollTop || 0);
        }
      } catch (err) {
        if (err && err.name === "AbortError") return;
        if (myReturnGen !== historyReturnGen || convId !== selectedConvId) return;
        if (findPanel && !findPanel.hidden) {
          findState.error = "Lỗi kết nối khi quay lại vị trí cũ. Vui lòng thử lại.";
          findState.retryAction = "return";
          syncFindUi();
        } else {
          showToast("Lỗi kết nối khi quay lại vị trí cũ. Vui lòng thử lại.");
        }
      } finally {
        if (myReturnGen === historyReturnGen && pkQuoteReturnBtn) {
          pkQuoteReturnBtn.disabled = false;
        }
      }
    };
    if (pkJumpLatestBtn && pkMsgsBox) {
      pkJumpLatestBtn.addEventListener("click", () => {
        if (isDetachedHistoryView && selectedConvId) {
          cancelConflictingHistoryOps({ cancelFind: true });
          isDetachedHistoryView = false;
          loadedHasNewer = false;
          loadedNewerCursor = "";
          loadedLatestCursor = "";
          loadedMessages = [];
          searchTimelineAnchor = null;
          quoteJumpReturn = null;
          findState = createEmptyFindState();
          syncQuoteReturnUi();
          syncFindUi();
          loadSelectedConversation(selectedConvId, true, { autoMarkRead: false });
          return;
        }
        pkMsgsBox.scrollTop = pkMsgsBox.scrollHeight || 0;
        unseenNewCount = 0;
        pkJumpLatestBtn.textContent = "↓ Tin nhắn mới nhất";
        pkJumpLatestBtn.hidden = true;
        quoteJumpReturn = null;
        searchTimelineAnchor = null;
        syncQuoteReturnUi();
        maybeFlushDeferredMarkRead();
      });
    }
    if (pkQuoteReturnBtn && pkMsgsBox) {
      pkQuoteReturnBtn.addEventListener("click", () => {
        if (searchTimelineAnchor && searchTimelineAnchor.convId === selectedConvId) {
          restoreSearchTimelineAnchor();
          return;
        }
        const ret = quoteJumpReturn;
        quoteJumpReturn = null;
        syncQuoteReturnUi();
        if (!ret || ret.convId !== selectedConvId) return;
        if (!ret.msgId || !focusBubbleElement(ret.msgId)) {
          pkMsgsBox.scrollTop = Math.max(0, ret.scrollTop || 0);
        }
      });
    }
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("focus", maybeFlushDeferredMarkRead);
    }
    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("visibilitychange", maybeFlushDeferredMarkRead);
    }

    const findConvRow = (convId) => {
      if (!convId) return null;
      if (pkConvList && typeof pkConvList.querySelector === "function") {
        const found = pkConvList.querySelector(`[data-pk-conv-item="${CSS.escape(convId)}"]`);
        if (found) return found;
      }
      for (const el of $$("[data-pk-conv-item]")) {
        if (el.getAttribute("data-pk-conv-item") === convId) return el;
      }
      return null;
    };

    const setConvRowUnreadUi = (convId, isUnread, unreadCount = 0) => {
      const row = findConvRow(convId);
      if (!row) return;
      row.classList.toggle("is-unread", Boolean(isUnread));
      row.setAttribute("data-conv-unread", isUnread ? "1" : "0");
      const pill = row.querySelector("[data-conv-unread-badge]");
      if (pill) {
        pill.hidden = !isUnread;
        if (isUnread) {
          pill.textContent = unreadCount > 0 ? String(unreadCount) : "Mới";
        }
      }
    };

    const loadSelectedConversation = async (convId, forceScroll = false, { autoMarkRead = false } = {}) => {
      if (!convId) return;
      if (isDetachedHistoryView && !forceScroll && loadedConvId === convId) return;
      loadingConvGen += 1;
      const myGen = loadingConvGen;
      const readAtStart = markReadGen;
      isLoadingConv = true;
      activeRead?.abort();
      activeRead = startRead();
      const cursor = loadedConvId === convId ? loadedLatestCursor : "";
      const reqUrl = cursor
        ? `/api/chat/${encodeURIComponent(convId)}/messages?after=${encodeURIComponent(cursor)}&overlap=20`
        : `/api/chat/${encodeURIComponent(convId)}/messages`;
      try {
        const res = await fetch(reqUrl, {
          headers: { Accept: "application/json" },
          cache: "no-store",
          signal: readSignal(activeRead),
        });
        if (myGen !== loadingConvGen || convId !== selectedConvId) return;
        if (!res.ok) {
          if (res.status === 401) {
            if (typeof clearLocalReplyDraftsCache === "function") {
              clearLocalReplyDraftsCache({ purgeAllStorage: true, invalidateSession: true });
            }
            if (typeof clearLocalNoteDraftsCache === "function") clearLocalNoteDraftsCache();
            if (typeof clearLocalSavedViewsCache === "function") clearLocalSavedViewsCache();
          } else if (res.status === 403) {
            if (typeof deniedDraftConvIds !== "undefined") deniedDraftConvIds.add(convId);
            if (typeof clearLocalReplyDraftsCache === "function") {
              clearLocalReplyDraftsCache({ onlyConvId: convId });
            }
          }
          if ([401, 403, 404].includes(res.status)) {
            loadedConvId = "";
            loadedConvMeta = null;
            loadedMessages = [];
            loadedHasMore = false;
            loadedOldestCursor = "";
            loadedLatestCursor = "";
            loadedHasNewer = false;
            loadedNewerCursor = "";
            isDetachedHistoryView = false;
            searchTimelineAnchor = null;
            quoteJumpReturn = null;
            olderLoadGen += 1;
            newerLoadGen += 1;
            historyReturnGen += 1;
            isLoadingOlder = false;
            isLoadingNewer = false;
            historyRead?.abort();
            newerRead?.abort();
            returnRead?.abort();
            findSearchRead?.abort();
            findAroundRead?.abort();
            cancelPendingCopyRead();
            cancelPendingMediaAction();
            closeLightboxForReset();
            resetForward();
            clearReplyToPreview();
            renderComposerSourceBadge(null, "");
            if (typeof syncQuoteReturnUi === "function") syncQuoteReturnUi();
            if (typeof invalidateSalesContextAndAi === "function") {
              invalidateSalesContextAndAi("Không có quyền xem dữ liệu bán hàng của hội thoại này.", true);
            }
          }
          if (loadedConvId !== convId) {
            loadedConvMeta = null;
            renderComposerSourceBadge(null, "");
            if (pkSubEl && !findConvRow(convId)) {
              pkSubEl.textContent = "Không thể xác minh tài khoản gửi và phụ trách.";
            }
            if (!findConvRow(convId)) syncAssignSaleUiFromRow(null, "");
            clearAiDraftBanner();
            renderStreamStatusMessage("Không thể tải tin nhắn hội thoại này. Vui lòng thử lại.", {
              isError: true,
              retryConvId: convId,
            });
            syncComposerControls();
          }
          return;
        }
        const data = await res.json();
        if (myGen !== loadingConvGen || convId !== selectedConvId) return;
        if (!data || data.ok !== true || !data.conversation) {
          if (loadedConvId !== convId) {
            loadedConvMeta = null;
            renderComposerSourceBadge(null, "");
            if (pkSubEl && !findConvRow(convId)) {
              pkSubEl.textContent = "Không thể xác minh tài khoản gửi và phụ trách.";
            }
            if (!findConvRow(convId)) syncAssignSaleUiFromRow(null, "");
            clearAiDraftBanner();
            renderStreamStatusMessage("Dữ liệu hội thoại không hợp lệ. Vui lòng thử tải lại.", {
              isError: true,
              retryConvId: convId,
            });
            syncComposerControls();
          }
          return;
        }
        const c = data.conversation;
        const retId = c.id !== undefined && c.id !== null ? String(c.id) : "";
        if (retId !== convId) return;
        deniedDraftConvIds.delete(convId);
        loadedConvId = convId;
        loadedConvMeta = c;
        if (!loadedMessages.length && !data.delta) {
          loadedHasMore = Boolean(data.has_more);
          loadedOldestCursor = data.next_cursor || "";
        }
        if (data.messages?.length) loadedMessages = mergeMessagesById(loadedMessages, data.messages, "poll");
        loadedMessages = reconcileDeliveryUpdates(loadedMessages, data.delivery_updates);
        if (data.latest_cursor) loadedLatestCursor = String(data.latest_cursor);
        const isGroup = c.peer_kind === "GROUP";
        const groupCount = $("#pk-group-count");
        if (groupCount) {
          groupCount.hidden = !isGroup;
          groupCount.textContent = isGroup && Number.isSafeInteger(c.member_count) && c.member_count > 0
            ? c.member_count + " thành viên" : "Chưa đồng bộ số thành viên";
        }
        const crmAliasEl = $("#pk-crm-alias");
        if (crmAliasEl) {
          const aliasText = String(c.crm_alias || "").trim();
          crmAliasEl.hidden = !aliasText;
          crmAliasEl.textContent = aliasText ? "CRM: " + aliasText : "";
        }
        if (pkNameEl) pkNameEl.textContent = c.customer_name || (isGroup && c.peer_display_name) || convId;
        if (pkChannelEl && c.channel_short) {
          pkChannelEl.textContent = c.channel_short;
          pkChannelEl.hidden = false;
        }
        syncHandoffButtonsUi(c.handoff_state || "", c.handoff_version);
        if (c.handoff_version != null) {
          if (pkAssignHandoffVersion) pkAssignHandoffVersion.value = String(c.handoff_version);
          const curRowForVer = findConvRow(convId);
          if (curRowForVer) curRowForVer.setAttribute("data-conv-handoff-version", String(c.handoff_version));
        }
        if (unresolvedSend) unresolvedSend.hidden = !c.has_unresolved_send;
        syncWhoStatusUi(c);
        syncYieldSelectUi(c.yield_minutes);
        syncCommentModeBarUi(Boolean(c.is_fanpage_comment));
        if (pkOutcomeSelect && document.activeElement !== pkOutcomeSelect) {
          pkOutcomeSelect.value = c.lead_outcome || "QUALIFIED";
          pkOutcomeSelect.disabled = false;
        }
        if (pkOrderInput && document.activeElement !== pkOrderInput) {
          pkOrderInput.value = c.order_code || "";
          pkOrderInput.disabled = false;
        }
        renderMessagesIntoStream(loadedMessages, forceScroll, c);
        syncAssignSaleUiFromConvMeta(c, convId);
        renderComposerSourceBadge(c.source_refs || null, c.send_block_reason || "");
        renderAiActivityBar(c.ai_activity || null);
        renderAiDraftBanner(convId, c.ai_draft_text || "");
        syncComposerControls();
        if (typeof onSelectedConvMetaForAi === "function") {
          onSelectedConvMetaForAi(convId, c);
        }
        if (data.delta && data.has_more && loadedLatestCursor !== cursor && data.next_cursor === loadedLatestCursor) {
          return loadSelectedConversation(convId, false, { autoMarkRead });
        }
        const shouldMarkRead = Boolean(autoMarkRead || pendingAutoMarkReadConvId === convId);
        if (pendingAutoMarkReadConvId === convId) {
          pendingAutoMarkReadConvId = "";
        }
        if (readAtStart === markReadGen && convId === selectedConvId) {
          const row = findConvRow(convId);
          const rowUnread = Boolean(
            row && (row.classList.contains("is-unread") || row.getAttribute("data-conv-unread") === "1")
          );
          const isUnreadNow = rowUnread || Boolean(c.is_unread);
          if (isUnreadNow) {
            if (shouldMarkRead && isLatestMessageVisible()) {
              deferredMarkReadConvId = "";
              const lastSeenMsg = loadedMessages.length ? loadedMessages[loadedMessages.length - 1] : null;
              const lastSeenId = lastSeenMsg && lastSeenMsg.id ? String(lastSeenMsg.id) : "";
              const ctxVer = typeof c.context_version === "number" ? c.context_version : null;
              markConvReadOnServer(convId, { expectedContextVersion: ctxVer, lastSeenMessageId: lastSeenId, unreadVersion: c.unread_version });
            } else if (shouldMarkRead || (userOpenedConvId === convId && !c.marked_unread_manually)) {
              deferredMarkReadConvId = convId;
              if (userOpenedConvId === convId && !c.marked_unread_manually && isLatestMessageVisible()) {
                maybeFlushDeferredMarkRead();
              }
            }
          }
        }
      } catch (_) {
        if (myGen !== loadingConvGen || convId !== selectedConvId) return;
        if (loadedConvId !== convId) {
          loadedConvMeta = null;
          renderComposerSourceBadge(null, "");
          if (pkSubEl && !findConvRow(convId)) {
            pkSubEl.textContent = "Không thể xác minh tài khoản gửi và phụ trách.";
          }
          if (!findConvRow(convId)) syncAssignSaleUiFromRow(null, "");
          clearAiDraftBanner();
          renderStreamStatusMessage("Lỗi kết nối khi tải hội thoại này. Vui lòng thử lại.", {
            isError: true,
            retryConvId: convId,
          });
          syncComposerControls();
        }
      } finally {
        if (myGen === loadingConvGen) {
          isLoadingConv = false;
        }
      }
    };

    const markConvReadOnServer = async (convId, { expectedContextVersion = null, lastSeenMessageId = "", unreadVersion = "" } = {}) => {
      if (!convId || convId !== selectedConvId) return;
      markReadGen += 1;
      const myMarkGen = markReadGen;
      const fd = new FormData();
      fd.set("csrf_token", pkCsrf);
      if (expectedContextVersion !== null && expectedContextVersion !== undefined) {
        fd.set("expected_context_version", String(expectedContextVersion));
      }
      if (unreadVersion) fd.set("expected_unread_version", unreadVersion);
      if (lastSeenMessageId) {
        fd.set("last_seen_message_id", lastSeenMessageId);
      }
      try {
        const res = await fetch(`/api/chat/${encodeURIComponent(convId)}/mark-read`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        if (!res || !res.ok || myMarkGen !== markReadGen || convId !== selectedConvId) return;
        let data = null;
        try {
          data = await res.json();
        } catch (_) {
          return;
        }
        if (myMarkGen !== markReadGen || convId !== selectedConvId) return;
        if (!data || data.ok !== true) return;
        const retConv = data.conversation_id ? String(data.conversation_id) : convId;
        if (retConv !== convId || retConv !== selectedConvId) return;
        if (data.is_unread === false && data.stale !== true) {
          setConvRowUnreadUi(convId, false, 0);
        } else if (data.is_unread === true) {
          setConvRowUnreadUi(convId, true, Number(data.unread_count || 0));
        }
      } catch (_) {
        /* keep unread badge intact on network error */
      }
    };

    const markConvUnreadOnServer = async (convId) => {
      if (!convId) return;
      if (convId === selectedConvId) {
        markReadGen += 1;
      }
      if (pendingAutoMarkReadConvId === convId) {
        pendingAutoMarkReadConvId = "";
      }
      if (deferredMarkReadConvId === convId) {
        deferredMarkReadConvId = "";
      }
      if (userOpenedConvId === convId) {
        userOpenedConvId = "";
      }
      const fd = new FormData();
      fd.set("csrf_token", pkCsrf);
      try {
        const res = await fetch(`/api/chat/${encodeURIComponent(convId)}/mark-unread`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const data = res.ok && await res.json();
        if (data?.ok && data.conversation_id === convId && data.is_unread) {
          const row = findConvRow(convId);
          setConvRowUnreadUi(convId, true, data.unread_count || 1);
          if (row && queueOrder?.value !== "latest") pollInboxRealtime({ skipActiveConvReload: true });
          showToast("Đã đánh dấu chưa đọc.");
        } else {
          showToast("Không thể đánh dấu chưa đọc. Tải lại hội thoại để kiểm tra.");
        }
      } catch (_) {
        showToast("Chưa xác nhận được dấu chưa đọc. Kiểm tra kết nối.");
      }
    };

    if (pkMarkUnreadBtn) {
      pkMarkUnreadBtn.addEventListener("click", () => {
        if (selectedConvId) markConvUnreadOnServer(selectedConvId);
      });
    }

    /* Slash '/' Quick-Reply Autocomplete, Media Tray, Colored Tags & Internal Notes */
    const pkSlashMenu = $("#pk-slash-menu");
    const pkTriggerSlashBtn = $("#pk-trigger-slash-btn");
    const pkMediaHidden = $("#pk-reply-media-ids");
    const pkMediaTray = $("#pk-attached-media-tray");
    const pkTagBtns = $$("[data-pk-toggle-tag]");
    const pkNoteForm = $("#pk-note-form");
    const pkNoteInput = $("#pk-note-input");
    const pkNotesList = $("#pk-notes-list");
    const pk360Box = $("#pk-customer-360-box");
    const pkQaRetBox = $("#pk-qa-retention-box");
    const pkCollisionBanner = $("#pk-collision-banner");
    const pkHideCmtBtn = $("#pk-hide-cmt-btn");
    const pkTabId = (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function")
      ? crypto.randomUUID()
      : `tab_${Math.random().toString(36).slice(2, 10)}`;
    let lastTypingHeartbeatAt = 0;

    const inboxAttachedMedia = new Map();
    let slashCandidates = [];
    let slashHighlightIdx = 0;

    const LEGACY_UNSCOPED_DRAFT_KEY = "citilap_inbox_drafts_v1";
    const DRAFT_STORAGE_PREFIX = "citilap_inbox_drafts_v1:";
    const DRAFT_SCOPE_META_KEY = "citilap_inbox_drafts_scope_v1";
    const MAX_PERSISTED_DRAFTS = 25;
    const MAX_DRAFT_TEXT_CHARS = 100000;
    const MAX_DRAFT_MEDIA_ITEMS = 4;
    let replyDraftsAuthInvalidated = false;
    const deniedDraftConvIds = new Set();

    const getDraftSessionStorage = () => {
      try {
        const st = window.sessionStorage;
        if (
          st
          && typeof st.getItem === "function"
          && typeof st.setItem === "function"
          && typeof st.removeItem === "function"
        ) {
          return st;
        }
      } catch (_) {
        /* sessionStorage unavailable; fall back to in-memory Map */
      }
      return null;
    };

    const getReplyDraftScope = () => {
      const actor = String(pkRoot.getAttribute("data-actor-id") || "").trim();
      if (!actor) return null;
      const origin = (typeof window !== "undefined" && window.location && window.location.origin)
        ? String(window.location.origin).trim()
        : String(pkRoot.getAttribute("data-server-origin") || "").trim();
      if (!origin) return null;
      return `${origin}::${actor}`;
    };

    const getReplyDraftStorageKey = () => {
      const scope = getReplyDraftScope();
      return scope ? `${DRAFT_STORAGE_PREFIX}${scope}` : null;
    };

    const getAccountIdForConv = (convId) => {
      const cid = String(convId || "").trim();
      if (!cid) return "";
      if (loadedConvId === cid && loadedConvMeta && loadedConvMeta.account_id) {
        return String(loadedConvMeta.account_id).trim();
      }
      const row = typeof findConvRow === "function" ? findConvRow(cid) : null;
      if (row) {
        const acc = String(row.getAttribute("data-conv-account-id") || "").trim();
        if (acc) return acc;
      }
      return "";
    };

    const removeAllReplyDraftStorageKeys = (st) => {
      if (!st) return;
      try {
        st.removeItem(LEGACY_UNSCOPED_DRAFT_KEY);
        for (const k of Object.keys(st)) {
          if (k === LEGACY_UNSCOPED_DRAFT_KEY || k.startsWith(DRAFT_STORAGE_PREFIX)) {
            st.removeItem(k);
          }
        }
      } catch (_) {
        /* ignore storage errors */
      }
    };

    const clearReplyComposerDom = () => {
      commentReplyMode = "comment";
      privateTargetId = "";
      if (pkReplyInput) pkReplyInput.value = "";
      inboxAttachedMedia.clear();
      if (typeof syncInboxMediaTray === "function") syncInboxMediaTray();
      if (typeof closeSlashMenu === "function") closeSlashMenu();
    };

    const clearLocalReplyDraftsCache = ({
      purgeAllStorage = false,
      onlyConvId = null,
      invalidateSession = false,
    } = {}) => {
      const st = getDraftSessionStorage();
      if (purgeAllStorage || invalidateSession) privateMarks.clear();
      else if (onlyConvId) {
        for (const key of privateMarks.keys()) {
          if (JSON.parse(key)[1] === onlyConvId) privateMarks.delete(key);
        }
      }
      if (invalidateSession) {
        replyDraftsAuthInvalidated = true;
      }
      if (onlyConvId) {
        const cleanCid = String(onlyConvId).trim();
        convDrafts.delete(cleanCid);
        if (selectedConvId === cleanCid) {
          clearReplyComposerDom();
        }
        if (st && !replyDraftsAuthInvalidated) {
          persistDraftsToStorage();
        }
        return;
      }
      convDrafts.clear();
      clearReplyComposerDom();
      if (st) {
        if (purgeAllStorage || invalidateSession) {
          removeAllReplyDraftStorageKeys(st);
        } else {
          const key = getReplyDraftStorageKey();
          try {
            st.removeItem(LEGACY_UNSCOPED_DRAFT_KEY);
            if (key) st.removeItem(key);
          } catch (_) {
            /* ignore */
          }
        }
      }
    };

    const isSafeDraftMediaUrl = (rawUrl) => {
      const u = String(rawUrl || "").trim();
      if (!u || u.length > 512) return false;
      if (/^\/api\/media\/files\/[A-Za-z0-9._-]+$/.test(u) && !u.includes("..")) return true;
      try {
        const parsed = new URL(u);
        return parsed.protocol === "https:" || parsed.protocol === "http:";
      } catch (_) {
        return false;
      }
    };

    const sanitizeDraftMediaEntry = (rawId, rawAsset) => {
      if (!rawAsset || typeof rawAsset !== "object" || Array.isArray(rawAsset)) return null;
      const id = String(rawId !== undefined && rawId !== null ? rawId : (rawAsset.id ?? "")).trim();
      if (!id || id.length > 128) return null;
      const url = String(rawAsset.url || "").trim();
      if (!isSafeDraftMediaUrl(url)) return null;
      const title = String(rawAsset.title || id).trim().slice(0, 200) || id;
      return { id, title, url };
    };

    const buildPersistedDraftPayload = (entries) => {
      const draftsObj = {};
      for (const [cid, draft] of entries) {
        if (!cid || !draft) continue;
        const text = typeof draft.text === "string" ? draft.text.slice(0, MAX_DRAFT_TEXT_CHARS) : "";
        const mediaOut = [];
        const seenIds = new Set();
        if (Array.isArray(draft.media)) {
          for (const pair of draft.media) {
            if (!Array.isArray(pair) || pair.length < 2) continue;
            const clean = sanitizeDraftMediaEntry(pair[0], pair[1]);
            if (!clean || seenIds.has(clean.id)) continue;
            seenIds.add(clean.id);
            mediaOut.push(clean);
            if (mediaOut.length >= MAX_DRAFT_MEDIA_ITEMS) break;
          }
        }
        if (!text && mediaOut.length === 0) continue;
        const accountId = String(draft.accountId || getAccountIdForConv(cid) || "").trim();
        draftsObj[cid] = {
          text,
          media: mediaOut,
          privateTargetId: draft.privateTargetId,
          versions: draft.versions,
          accountId,
        };
      }
      return { v: 2, scope: getReplyDraftScope(), drafts: draftsObj };
    };

    const persistDraftsToStorage = () => {
      const st = getDraftSessionStorage();
      if (!st) return;
      try {
        st.removeItem(LEGACY_UNSCOPED_DRAFT_KEY);
      } catch (_) {
        /* ignore */
      }
      if (replyDraftsAuthInvalidated) return;
      const storageKey = getReplyDraftStorageKey();
      if (!storageKey) return;
      try {
        if (convDrafts.size === 0) {
          st.removeItem(storageKey);
          return;
        }
        const recentEntries = Array.from(convDrafts.entries()).slice(-MAX_PERSISTED_DRAFTS);
        const payload = buildPersistedDraftPayload(recentEntries);
        if (Object.keys(payload.drafts).length === 0) {
          st.removeItem(storageKey);
          return;
        }
        st.setItem(storageKey, JSON.stringify(payload));
      } catch (_) {
        // QuotaExceededError or restricted storage: try keeping only active conversation draft, else stay in-memory
        try {
          if (selectedConvId && convDrafts.has(selectedConvId)) {
            const activePayload = buildPersistedDraftPayload([[selectedConvId, convDrafts.get(selectedConvId)]]);
            if (Object.keys(activePayload.drafts).length > 0) {
              st.setItem(storageKey, JSON.stringify(activePayload));
              return;
            }
          }
          st.removeItem(storageKey);
        } catch (_ignored) {
          /* stay in-memory cleanly */
        }
      }
    };

    const enforceReplyDraftScopeBeforeLoad = () => {
      const st = getDraftSessionStorage();
      const scope = getReplyDraftScope();
      if (!st) return false;
      try {
        st.removeItem(LEGACY_UNSCOPED_DRAFT_KEY);
      } catch (_) {
        /* ignore */
      }
      if (!scope) {
        removeAllReplyDraftStorageKeys(st);
        convDrafts.clear();
        return false;
      }
      try {
        const prevScope = st.getItem(DRAFT_SCOPE_META_KEY);
        if (prevScope && prevScope !== scope) {
          removeAllReplyDraftStorageKeys(st);
          convDrafts.clear();
          clearLocalNoteDraftsCache();
          clearLocalSavedViewsCache();
        }
        st.setItem(DRAFT_SCOPE_META_KEY, scope);
      } catch (_) {
        return false;
      }
      return true;
    };

    const loadPersistedDrafts = () => {
      convDrafts.clear();
      if (replyDraftsAuthInvalidated) return;
      if (!enforceReplyDraftScopeBeforeLoad()) return;
      const st = getDraftSessionStorage();
      const storageKey = getReplyDraftStorageKey();
      const expectedScope = getReplyDraftScope();
      if (!st || !storageKey || !expectedScope) return;
      let raw = null;
      try {
        raw = st.getItem(storageKey);
      } catch (_) {
        return;
      }
      if (!raw || typeof raw !== "string") return;
      let parsed = null;
      try {
        parsed = JSON.parse(raw);
      } catch (_) {
        try {
          st.removeItem(storageKey);
        } catch (_ignored) {
          /* ignore */
        }
        return;
      }
      if (
        !parsed
        || typeof parsed !== "object"
        || Array.isArray(parsed)
        || parsed.v !== 2
        || parsed.scope !== expectedScope
        || !parsed.drafts
        || typeof parsed.drafts !== "object"
        || Array.isArray(parsed.drafts)
      ) {
        try {
          st.removeItem(storageKey);
        } catch (_ignored) {
          /* ignore */
        }
        return;
      }
      const forbiddenKeys = new Set(["__proto__", "constructor", "prototype"]);
      let loadedCount = 0;
      for (const [cid, entry] of Object.entries(parsed.drafts)) {
        if (loadedCount >= MAX_PERSISTED_DRAFTS) break;
        const cleanCid = String(cid || "").trim();
        if (!cleanCid || cleanCid.length > 128 || forbiddenKeys.has(cleanCid)) continue;
        if (!entry || typeof entry !== "object" || Array.isArray(entry)) continue;
        const text = typeof entry.text === "string" ? entry.text.slice(0, MAX_DRAFT_TEXT_CHARS) : "";
        const mediaPairs = [];
        const seenIds = new Set();
        if (Array.isArray(entry.media)) {
          for (const item of entry.media) {
            const clean = sanitizeDraftMediaEntry(item && item.id, item);
            if (!clean || seenIds.has(clean.id)) continue;
            seenIds.add(clean.id);
            mediaPairs.push([clean.id, clean]);
            if (mediaPairs.length >= MAX_DRAFT_MEDIA_ITEMS) break;
          }
        }
        if (!text && mediaPairs.length === 0) continue;
        const accountId = typeof entry.accountId === "string" ? entry.accountId.trim().slice(0, 128) : "";
        convDrafts.set(cleanCid, {
          text,
          media: mediaPairs,
          privateTargetId: entry.privateTargetId,
          versions: entry.versions,
          accountId,
        });
        loadedCount += 1;
      }
    };

    loadPersistedDrafts();

    const replyVersions = (convId) => loadedConvId === convId && loadedConvMeta
      ? { context: loadedConvMeta.context_version, handoff: loadedConvMeta.handoff_version }
      : null;
    const attachReplyVersions = (fd, convId) => {
      const current = replyVersions(convId);
      const saved = convDrafts.get(convId)?.versions;
      for (const key of ["context", "handoff"]) {
        const version = Number.isSafeInteger(saved?.[key]) ? saved[key] : current?.[key];
        if (Number.isSafeInteger(version) && version >= 0) fd.set("expected_" + key + "_version", String(version));
      }
    };
    const refreshConflictingReply = async (convId) => {
      showToast("Hội thoại đã thay đổi. Đã giữ nháp, hãy xem lại trước khi gửi.");
      if (selectedConvId !== convId) return;
      const saved = convDrafts.get(convId);
      await loadSelectedConversation(convId, false);
      if (
        !replyDraftsAuthInvalidated
        && !deniedDraftConvIds.has(convId)
        && saved
        && selectedConvId === convId
        && convDrafts.get(convId) === saved
        && replyVersions(convId)
      ) {
        saved.versions = replyVersions(convId);
        persistDraftsToStorage();
      }
    };
    const handleReplyFailure = (status, convId, selection, reason) => {
      if (status === 401) {
        handleSearchAccessDenied(convId, 401);
        return;
      }
      if (!selection || selection !== activeReplyTo?.selection || selectedConvId !== convId) return;
      if ([403, 404, 422].includes(status)) {
        invalidateActiveReplyTo(convId, reason);
        if (status === 422) loadSelectedConversation(convId, false);
      }
    };
    const saveCurrentDraft = (convId) => {
      if (!convId || replyDraftsAuthInvalidated || deniedDraftConvIds.has(convId) || !getReplyDraftStorageKey()) {
        return;
      }
      const text = pkReplyInput ? pkReplyInput.value : "";
      const media = Array.from(inboxAttachedMedia.entries());
      if (!text && media.length === 0) {
        convDrafts.delete(convId);
      } else {
        const versions = convDrafts.get(convId)?.versions || replyVersions(convId);
        const accountId = getAccountIdForConv(convId) || convDrafts.get(convId)?.accountId || "";
        convDrafts.delete(convId);
        const target = commentReplyMode === "private_reply" ? privateTargetId : null;
        convDrafts.set(convId, { text, media, privateTargetId: target, versions, accountId });
        while (convDrafts.size > MAX_PERSISTED_DRAFTS) {
          const oldestKey = convDrafts.keys().next().value;
          if (oldestKey === undefined) break;
          convDrafts.delete(oldestKey);
        }
      }
      persistDraftsToStorage();
    };

    const pruneSentDraftForConv = (convId, submittedRawText, submittedText, submittedMediaIds) => {
      if (!convId) return;
      const saved = convDrafts.get(convId);
      if (!saved) return;
      const sentSet = new Set(submittedMediaIds || []);
      const nextText = (saved.text === submittedRawText || saved.text.trim() === submittedText) ? "" : saved.text;
      const nextMedia = Array.isArray(saved.media)
        ? saved.media.filter(([id]) => !sentSet.has(id))
        : [];
      if (!nextText && nextMedia.length === 0) {
        convDrafts.delete(convId);
      } else {
        convDrafts.delete(convId);
        convDrafts.set(convId, { ...saved, text: nextText, media: nextMedia });
      }
      persistDraftsToStorage();
    };

    const closeSlashMenu = () => {
      if (pkSlashMenu) {
        pkSlashMenu.hidden = true;
        pkSlashMenu.replaceChildren();
      }
      slashCandidates = [];
      slashHighlightIdx = 0;
    };

    const syncInboxMediaTray = () => {
      const ids = Array.from(inboxAttachedMedia.keys());
      if (pkMediaHidden) pkMediaHidden.value = ids.join(",");
      if (!pkMediaTray) return;
      pkMediaTray.replaceChildren();
      if (!ids.length) {
        pkMediaTray.hidden = true;
        return;
      }
      pkMediaTray.hidden = false;
      for (const [id, asset] of inboxAttachedMedia.entries()) {
        const chip = document.createElement("div");
        chip.className = "pk-media-chip";
        const im = document.createElement("img");
        im.src = asset.url;
        im.alt = asset.title || id;
        im.width = 28;
        im.height = 28;
        const sp = document.createElement("span");
        sp.textContent = asset.title || id;
        const rm = document.createElement("button");
        rm.type = "button";
        rm.className = "btn btn-sm";
        rm.style.padding = "1px 5px";
        rm.textContent = "×";
        rm.setAttribute("aria-label", `Bỏ ảnh ${asset.title || id}`);
        rm.addEventListener("click", () => {
          inboxAttachedMedia.delete(id);
          syncInboxMediaTray();
          saveCurrentDraft(selectedConvId);
        });
        chip.append(im, sp, rm);
        pkMediaTray.appendChild(chip);
      }
    };

    const restoreDraftForConv = (convId) => {
      if (replyDraftsAuthInvalidated || !convId || deniedDraftConvIds.has(convId)) {
        clearReplyComposerDom();
        return;
      }
      let saved = convDrafts.get(convId) || null;
      const currentAcc = getAccountIdForConv(convId);
      if (saved && saved.accountId && currentAcc && saved.accountId !== currentAcc) {
        convDrafts.delete(convId);
        persistDraftsToStorage();
        saved = null;
      }
      commentReplyMode = saved?.privateTargetId != null ? "private_reply" : "comment";
      privateTargetId = typeof saved?.privateTargetId === "string" ? saved.privateTargetId : "";
      if (pkReplyInput) {
        pkReplyInput.value = saved ? saved.text : "";
      }
      inboxAttachedMedia.clear();
      if (saved && Array.isArray(saved.media)) {
        for (const [id, asset] of saved.media) {
          inboxAttachedMedia.set(id, asset);
        }
      }
      syncInboxMediaTray();
      closeSlashMenu();
    };

    const renderCustomerProfileCard = (prof) => {
      if (!pkCustProfileInput) return;
      pkCustProfileInput.disabled = !selectedConvId;
      if (pkCustProfileSaveBtn) pkCustProfileSaveBtn.disabled = !selectedConvId;
      if (pkCustProfileRefreshBtn) pkCustProfileRefreshBtn.disabled = !selectedConvId;
      if (!prof || typeof prof !== "object") {
        loadedCustProfileVersion = null;
        if (document.activeElement !== pkCustProfileInput) pkCustProfileInput.value = "";
        if (pkAiPauseReasonBox) {
          pkAiPauseReasonBox.textContent = "";
          pkAiPauseReasonBox.hidden = true;
        }
        if (pkCustProfileMeta) pkCustProfileMeta.textContent = "Chưa có tóm tắt hồ sơ.";
        return;
      }
      const txtVal = prof.profile_text || prof.summary_text || "";
      if (document.activeElement !== pkCustProfileInput) {
        loadedCustProfileVersion = typeof prof.version === "number" ? prof.version : null;
        pkCustProfileInput.value = txtVal;
      }
      if (pkAiPauseReasonBox) {
        const pausedReason = (prof.paused_reason || "").trim();
        if (pausedReason) {
          pkAiPauseReasonBox.textContent = `⏸️ AI đang dừng đợi Sale: ${pausedReason}`;
          pkAiPauseReasonBox.hidden = false;
        } else {
          pkAiPauseReasonBox.textContent = "";
          pkAiPauseReasonBox.hidden = true;
        }
      }
      if (pkCustProfileMeta) {
        const upd = prof.updated_at ? (formatInboxTimestampVn(prof.updated_at) || prof.updated_at) : "";
        pkCustProfileMeta.textContent = (prof.has_profile || Boolean(txtVal)) && upd
          ? `A.I. cập nhật lúc ${upd}`
          : "Chưa có tóm tắt hồ sơ — A.I. sẽ tự tổng hợp khi chat.";
      }
    };

    const resetCrmPanelsForSwitch = () => {
      crmExtrasGen += 1;
      loadedCustProfileVersion = null;
      if (pkCollisionBanner) {
        pkCollisionBanner.hidden = true;
        pkCollisionBanner.textContent = "";
      }
      if (pkHideCmtBtn) pkHideCmtBtn.hidden = true;
      syncCommentModeBarUi(false);
      for (const tb of pkTagBtns) {
        tb.classList.remove("is-selected");
        tb.disabled = true;
      }
      if (pkNoteInput) {
        pkNoteInput.value = "";
        pkNoteInput.disabled = true;
      }
      const noteSubmit = pkNoteForm ? pkNoteForm.querySelector('button[type="submit"]') : null;
      if (noteSubmit) noteSubmit.disabled = true;
      if (pkOutcomeSelect) pkOutcomeSelect.disabled = true;
      if (pkOrderInput) pkOrderInput.disabled = true;
      if (pkCustProfileInput) {
        pkCustProfileInput.value = "";
        pkCustProfileInput.disabled = true;
      }
      if (pkAiPauseReasonBox) {
        pkAiPauseReasonBox.textContent = "";
        pkAiPauseReasonBox.hidden = true;
      }
      if (pkCustProfileSaveBtn) pkCustProfileSaveBtn.disabled = true;
      if (pkCustProfileRefreshBtn) pkCustProfileRefreshBtn.disabled = true;
      if (pkCustProfileMeta) pkCustProfileMeta.textContent = "Đang tải hồ sơ khách...";
      if (pkYieldSelect) pkYieldSelect.disabled = true;
      if (pkNotesList) pkNotesList.replaceChildren();
      if (pk360Box) pk360Box.replaceChildren();
      if (pkQaRetBox) pkQaRetBox.replaceChildren();
    };

    const activateConvItem = (convId, { autoMarkRead = true } = {}) => {
      if (!convId) return;
      if (autoMarkRead) mobileView("chat");
      if (outsideFilter) outsideFilter.hidden = true;
      const prevConvId = selectedConvId;
      const isSwitching = prevConvId !== convId;
      if (isSwitching && prevConvId) {
        saveCurrentDraft(prevConvId);
        saveCurrentNoteDraft(prevConvId);
      }
      if (isSwitching) {
        crmExtrasGen += 1;
        toggleFind(false);
        renderSalesCoach(null);
        clearReplyToPreview();
        deferredMarkReadConvId = "";
        unseenNewCount = 0;
        if (pkPinnedBar) {
          pkPinnedBar.replaceChildren();
          pkPinnedBar.hidden = true;
        }
        if (pk360Box) pk360Box.replaceChildren();
        if (facts) {
          facts.hidden = true;
          $("#pk-fact-values").replaceChildren();
        }
        renderAiActivityBar(null);
      }
      const countBadge = $("#pk-group-count");
      if (countBadge) countBadge.hidden = true;
      const crmAliasBadge = $("#pk-crm-alias");
      if (crmAliasBadge) { crmAliasBadge.hidden = true; crmAliasBadge.textContent = ""; }
      if (isSwitching) resetForward();
      selectedConvId = convId;
      markReadGen += 1;
      pendingAutoMarkReadConvId = autoMarkRead ? convId : "";
      if (autoMarkRead) userOpenedConvId = convId;
      else if (isSwitching) userOpenedConvId = "";
      if (isSwitching || loadedConvId !== convId) {
        loadedConvId = "";
        loadedConvMeta = null;
        loadedMessages = [];
        loadedHasMore = false;
        loadedOldestCursor = "";
        loadedLatestCursor = "";
        loadedHasNewer = false;
        loadedNewerCursor = "";
        isDetachedHistoryView = false;
        searchTimelineAnchor = null;
        quoteJumpReturn = null;
        syncQuoteReturnUi();
        historyRead?.abort();
        newerRead?.abort();
        returnRead?.abort();
        findSearchRead?.abort();
        findAroundRead?.abort();
        cancelPendingCopyRead();
        cancelPendingMediaAction();
        closeLightboxForReset();
        isLoadingOlder = false;
        isLoadingNewer = false;
        olderLoadGen += 1;
        newerLoadGen += 1;
        historyReturnGen += 1;
        renderedMessages = null;
        aiSuggestGen += 1;
        aiSuggestInFlightConv = "";
        handoffReqGen += 1;
        displayedHandoffVersion = null;
        if (unresolvedSend) unresolvedSend.hidden = true;
        slashQueryGen += 1;
        renderComposerSourceBadge(null, "");
        clearAiDraftBanner();
        syncWhoStatusUi(null);
        renderStreamStatusMessage("Đang tải tin nhắn...");
        resetCrmPanelsForSwitch();
        if (isSwitching) {
          restoreDraftForConv(convId);
          restoreNoteDraftForConv(convId);
        }
      }
      pkRoot.setAttribute("data-selected-conv", convId);
      let matchedRow = null;
      for (const el of $$("[data-pk-conv-item]")) {
        const isCur = el.getAttribute("data-pk-conv-item") === convId;
        el.classList.toggle("is-active", isCur);
        if (isCur) {
          matchedRow = el;
          const ch = el.getAttribute("data-conv-channel") || "";
          const acc = el.getAttribute("data-conv-account") || "";
          const src = el.getAttribute("data-conv-source") || "trực tiếp";
          const cwUrl = el.getAttribute("data-conv-cw-url") || "";
          const cwId = el.getAttribute("data-conv-cw-id") || "";
          if (pkNameEl) pkNameEl.textContent = el.getAttribute("data-conv-name") || convId;
          if (pkChannelEl) {
            pkChannelEl.textContent = ch;
            pkChannelEl.hidden = !ch;
          }
          updateActiveSubline({
            account: acc,
            assignedName: el.getAttribute("data-conv-assigned-name") || "",
            assignedConfirmed: true,
            source: src,
          });
          if (pkCwLink) {
            pkCwLink.href = cwUrl || "#";
            pkCwLink.hidden = !cwId;
          }
          syncHandoffButtonsUi(el.getAttribute("data-conv-handoff") || "");
          syncAssignSaleUiFromRow(el, convId);
          syncWhoStatusUi({
            who: el.getAttribute("data-conv-who") || "log",
            who_label: el.getAttribute("data-conv-who-label") || "",
            who_sentence: el.getAttribute("data-conv-who-sentence") || "",
          });
        }
      }
      if (!matchedRow) {
        if (pkNameEl) pkNameEl.textContent = "Đang tải hội thoại...";
        if (pkChannelEl) pkChannelEl.hidden = true;
        if (pkSubEl) pkSubEl.textContent = "Đang xác minh tài khoản gửi và phụ trách...";
        if (pkCwLink) {
          pkCwLink.href = "#";
          pkCwLink.hidden = true;
        }
        syncHandoffButtonsUi("");
        syncAssignSaleUiFromRow(null, convId);
      }
      if (pkReplyForm) pkReplyForm.setAttribute("action", `/api/chat/${encodeURIComponent(convId)}/human-reply`);
      if (pkOutcomeForm) pkOutcomeForm.setAttribute("action", `/api/chat/${encodeURIComponent(convId)}/outcome-form`);
      syncComposerControls();
      loadSelectedConversation(convId, true, { autoMarkRead });
    };

    window.__attachMediaToInbox = (asset) => {
      if (!isConvReadyForSend(selectedConvId)) {
        showToast("Hội thoại chưa tải xong — chưa thể đính kèm ảnh.");
        return;
      }
      if (inboxAttachedMedia.size >= 4) {
        showToast("Tối đa 4 ảnh đính kèm mỗi lần gửi.");
        return;
      }
      inboxAttachedMedia.set(asset.id, asset);
      syncInboxMediaTray();
      saveCurrentDraft(selectedConvId);
      showToast(`Đã đính kèm ảnh "${asset.title}" vào tin nhắn!`);
    };

    const interpolateQuickReply = (rawBody) => {
      const custName = (pkNameEl ? pkNameEl.textContent : "").trim() || "anh/chị";
      return String(rawBody || "").replace(/\{ten_khach\}/g, custName);
    };

    const applySlashCandidate = (cand) => {
      if (!pkReplyInput || !cand || !isConvReadyForSend(selectedConvId)) return;
      const expanded = interpolateQuickReply(cand.body_text);
      const val = pkReplyInput.value;
      const slashPos = val.lastIndexOf("/");
      if (slashPos >= 0) {
        const before = val.slice(0, slashPos);
        pkReplyInput.value = `${before}${expanded} `;
      } else {
        pkReplyInput.value = `${val ? val + "\n" : ""}${expanded}`;
      }
      if (Array.isArray(cand.media_assets) && cand.media_assets.length > 0) {
        for (const ma of cand.media_assets) {
          window.__attachMediaToInbox(ma);
        }
      }
      saveCurrentDraft(selectedConvId);
      closeSlashMenu();
      pkReplyInput.focus();
    };

    const renderSlashMenu = () => {
      if (!pkSlashMenu) return;
      pkSlashMenu.replaceChildren();
      if (!slashCandidates.length) {
        pkSlashMenu.hidden = true;
        return;
      }
      pkSlashMenu.hidden = false;
      slashCandidates.forEach((cand, idx) => {
        const item = document.createElement("button");
        item.type = "button";
        item.className = `pk-slash-item ${idx === slashHighlightIdx ? "is-highlighted" : ""}`;
        item.setAttribute("role", "option");
        item.setAttribute("aria-selected", String(idx === slashHighlightIdx));
        const top = document.createElement("div");
        top.className = "pk-slash-item-top";
        const codeEl = document.createElement("code");
        codeEl.textContent = cand.trigger;
        const titleEl = document.createElement("strong");
        titleEl.textContent = cand.title;
        top.append(codeEl, titleEl);
        const prev = document.createElement("div");
        prev.className = "pk-slash-item-preview";
        prev.textContent = interpolateQuickReply(cand.body_text).replace(/\s+/g, " ").slice(0, 95);
        item.append(top, prev);
        item.addEventListener("click", () => applySlashCandidate(cand));
        pkSlashMenu.appendChild(item);
      });
    };

    const querySlashSuggestions = async (slashQuery) => {
      const targetConvId = selectedConvId;
      slashQueryGen += 1;
      const myGen = slashQueryGen;
      try {
        const res = await fetch(`/api/inbox/quick-replies?q=${encodeURIComponent(slashQuery)}`, {
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        if (!res.ok || myGen !== slashQueryGen || targetConvId !== selectedConvId) return;
        const data = await res.json();
        if (myGen !== slashQueryGen || targetConvId !== selectedConvId) return;
        const sList = Array.isArray(data.shortcuts) ? data.shortcuts : [];
        const pList = Array.isArray(data.photo_packs) ? data.photo_packs : [];
        const cList = Array.isArray(data.catalog_items) ? data.catalog_items : [];
        slashCandidates = [...pList, ...sList, ...cList].slice(0, 12);
        slashHighlightIdx = 0;
        renderSlashMenu();
      } catch (_) {
        /* ignore */
      }
    };

    const renderCollisionBanner = (others) => {
      if (!pkCollisionBanner) return;
      const list = Array.isArray(others) ? others : [];
      if (!list.length) {
        pkCollisionBanner.hidden = true;
        pkCollisionBanner.textContent = "";
        return;
      }
      const typingWho = list.filter((v) => v.is_typing).map((v) => v.viewer || "Sale khác");
      pkCollisionBanner.hidden = false;
      pkCollisionBanner.textContent = typingWho.length
        ? `Cảnh báo: ${typingWho.join(", ")} đang gõ trả lời khách này!`
        : `Đang có ${list.length} tab Sale khác cùng mở hội thoại này`;
    };

    const renderCustomer360 = (c360, convId = selectedConvId) => {
      if (!pk360Box) return;
      pk360Box.replaceChildren();
      const targetConvId = String(convId || selectedConvId || "").trim();
      const phones = (c360 && Array.isArray(c360.phones)) ? c360.phones : [];
      const currentNeeds = (c360 && Array.isArray(c360.current_needs)) ? c360.current_needs : [];
      const budget = (c360 && c360.budget && typeof c360.budget === "object") ? c360.budget : null;
      const owner = (c360 && c360.owner && typeof c360.owner === "object") ? c360.owner : null;
      const linkedOwners = (c360 && Array.isArray(c360.linked_owners)) ? c360.linked_owners : [];
      const linkedProfiles = (c360 && Array.isArray(c360.linked_profiles)) ? c360.linked_profiles : [];
      const linkedConvs = (c360 && Array.isArray(c360.linked_conversations)) ? c360.linked_conversations : [];
      const visibleHistory = (c360 && Array.isArray(c360.visible_history)) ? c360.visible_history : [];
      const linkedOrders = (c360 && Array.isArray(c360.linked_orders)) ? c360.linked_orders : [];
      const linkedPosts = (c360 && Array.isArray(c360.linked_group_posts)) ? c360.linked_group_posts : [];
      const deals = (c360 && Array.isArray(c360.deals)) ? c360.deals : [];
      const links = (c360 && Array.isArray(c360.links)) ? c360.links : [];

      const statusBanner = document.createElement("div");
      statusBanner.className = "inline-row";
      statusBanner.style.justifyContent = "space-between";
      statusBanner.style.flexWrap = "wrap";
      statusBanner.style.gap = "6px";
      const summaryBadge = document.createElement("span");
      summaryBadge.className = `badge ${linkedConvs.length ? "badge-ok" : ""}`;
      summaryBadge.textContent = linkedConvs.length
        ? `360 đã xác minh · ${linkedConvs.length} kênh liên kết`
        : "Hồ sơ độc lập (chưa gộp kênh)";
      statusBanner.appendChild(summaryBadge);

      if (targetConvId) {
        const refreshCoachFor360 = (c360Obj, genToken) => {
          if (!$("#pk-sales-coach")) return;
          const peers = (c360Obj && Array.isArray(c360Obj.linked_conversations)) ? c360Obj.linked_conversations : [];
          renderSalesCoach(null);
          fetch("/api/brain/sales/card/" + encodeURIComponent(targetConvId), { cache: "no-store" })
            .then((r) => (r.ok ? r.json() : null))
            .catch(() => null)
            .then((result) => {
              if (genToken === crmExtrasGen && targetConvId === selectedConvId) {
                renderSalesCoach(result?.card, targetConvId, peers);
              }
            });
        };

        const scanBtn = document.createElement("button");
        scanBtn.type = "button";
        scanBtn.id = "pk-360-scan-btn";
        scanBtn.className = "btn btn-sm";
        scanBtn.textContent = "Quét bằng chứng";
        scanBtn.title = "Tìm gợi ý liên kết theo SĐT hoặc mã đơn (không tự gộp)";
        scanBtn.addEventListener("click", async () => {
          scanBtn.disabled = true;
          crmExtrasGen += 1;
          const myMutGen = crmExtrasGen;
          try {
            const fd = new FormData();
            fd.set("csrf_token", pkCsrf);
            const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/identity-links/propose`, {
              method: "POST",
              body: fd,
              headers: { Accept: "application/json" },
            });
            const payload = await res.json().catch(() => null);
            if (myMutGen !== crmExtrasGen || targetConvId !== selectedConvId) return;
            if (res.status === 401 || res.status === 403) {
              if (pk360Box) pk360Box.replaceChildren();
              renderSalesCoach(null);
              showToast(payload?.detail || "Phiên đăng nhập hoặc quyền truy cập đã thay đổi.");
              return;
            }
            if (!res.ok) {
              showToast(payload?.detail || "Không thể quét bằng chứng liên kết.");
              return;
            }
            if (payload && payload.customer_360) {
              renderCustomer360(payload.customer_360, targetConvId);
              refreshCoachFor360(payload.customer_360, myMutGen);
            }
          } catch (_) {
            if (myMutGen === crmExtrasGen && targetConvId === selectedConvId) {
              showToast("Lỗi kết nối khi quét bằng chứng liên kết.");
            }
          } finally {
            scanBtn.disabled = false;
          }
        });
        statusBanner.appendChild(scanBtn);
      }
      pk360Box.appendChild(statusBanner);

      // Summary metadata (needs, budget, owner) — empty values stay unavailable
      const metaBox = document.createElement("div");
      metaBox.className = "pk-360-item";
      metaBox.style.display = "flex";
      metaBox.style.flexDirection = "column";
      metaBox.style.gap = "4px";

      const addMetaLine = (label, valueText) => {
        const row = document.createElement("div");
        row.style.fontSize = "12px";
        const k = document.createElement("strong");
        k.textContent = `${label}: `;
        const v = document.createElement("span");
        v.textContent = valueText || "Chưa có";
        if (!valueText) v.style.color = "var(--muted)";
        row.appendChild(k);
        row.appendChild(v);
        metaBox.appendChild(row);
      };

      addMetaLine("Nhu cầu", currentNeeds.length ? currentNeeds.join(", ") : "");
      addMetaLine("Ngân sách", budget && budget.display ? String(budget.display) : "");
      const ownerLabel = owner && owner.assigned_display_name
        ? owner.assigned_display_name
        : (linkedOwners.length ? `${linkedOwners[0].assigned_display_name} (${linkedOwners[0].channel_short})` : "");
      addMetaLine("Phụ trách", ownerLabel);
      pk360Box.appendChild(metaBox);

      if (phones.length) {
        const phRow = document.createElement("div");
        phRow.className = "inline-row";
        phRow.style.gap = "4px";
        phRow.style.flexWrap = "wrap";
        for (const ph of phones) {
          const b = document.createElement("span");
          b.className = "badge badge-ok";
          b.textContent = `SĐT: ${ph}`;
          phRow.appendChild(b);
        }
        pk360Box.appendChild(phRow);
      }

      // Verified linked profiles / conversations (strictly VERIFIED + authorized)
      if (linkedConvs.length) {
        const sec = document.createElement("div");
        sec.className = "pk-360-item";
        sec.style.display = "flex";
        sec.style.flexDirection = "column";
        sec.style.gap = "6px";
        const hdr = document.createElement("strong");
        hdr.textContent = `Hồ sơ liên kết đã xác minh (${linkedConvs.length})`;
        sec.appendChild(hdr);
        for (const lc of linkedConvs) {
          const profObj = linkedProfiles.find((p) => p.conversation_id === lc.conversation_id);
          const itemWrap = document.createElement("div");
          itemWrap.style.display = "flex";
          itemWrap.style.flexDirection = "column";
          itemWrap.style.gap = "3px";
          const jumpBtn = document.createElement("button");
          jumpBtn.type = "button";
          jumpBtn.className = "btn btn-sm";
          jumpBtn.style.textAlign = "start";
          jumpBtn.textContent = `${lc.source_badge || lc.channel_short || lc.channel_type}: ${lc.customer_name}`;
          jumpBtn.addEventListener("click", () => {
            const row = pkConvList ? pkConvList.querySelector(`[data-pk-conv-item="${CSS.escape(lc.conversation_id)}"]`) : null;
            if (row) {
              activateConvItem(lc.conversation_id);
              loadCrmExtrasForConv(lc.conversation_id);
            } else {
              window.location.href = `/inbox?conv_id=${encodeURIComponent(lc.conversation_id)}`;
            }
          });
          itemWrap.appendChild(jumpBtn);
          if (profObj && profObj.profile_text) {
            const pTxt = document.createElement("small");
            pTxt.style.color = "var(--muted)";
            pTxt.textContent = String(profObj.profile_text).slice(0, 140);
            itemWrap.appendChild(pTxt);
          }
          sec.appendChild(itemWrap);
        }
        pk360Box.appendChild(sec);
      }

      // Existing linked orders & deals (authorized verified component only)
      if (linkedOrders.length || deals.length) {
        const ordBox = document.createElement("div");
        ordBox.className = "pk-360-item";
        ordBox.style.display = "flex";
        ordBox.style.flexDirection = "column";
        ordBox.style.gap = "4px";
        const hdr = document.createElement("strong");
        hdr.textContent = `Đơn hàng & Cơ hội (${linkedOrders.length || deals.length})`;
        ordBox.appendChild(hdr);
        const rowsToShow = linkedOrders.length ? linkedOrders : deals.map((d) => ({
          kind: "DEAL",
          channel_short: d.channel_short || "",
          order_code: "",
          sku: d.sku || "",
          stage_key: d.stage_key || "",
        }));
        for (const ord of rowsToShow.slice(0, 8)) {
          const line = document.createElement("small");
          const parts = [
            ord.channel_short ? `[${ord.channel_short}]` : "",
            ord.order_code ? `Đơn ${ord.order_code}` : "",
            ord.stage_key ? ord.stage_key : "",
            ord.sku ? ord.sku : "",
          ].filter(Boolean);
          line.textContent = parts.join(" · ");
          ordBox.appendChild(line);
        }
        pk360Box.appendChild(ordBox);
      }

      // Visible history across authorized verified channels (preserving source)
      if (visibleHistory.length && linkedConvs.length) {
        const histBox = document.createElement("div");
        histBox.className = "pk-360-item";
        histBox.style.display = "flex";
        histBox.style.flexDirection = "column";
        histBox.style.gap = "4px";
        const hdr = document.createElement("strong");
        hdr.textContent = "Lịch sử gần đây (giữ nguyên nguồn)";
        histBox.appendChild(hdr);
        for (const h of visibleHistory.slice(0, 5)) {
          const row = document.createElement("small");
          row.style.color = "var(--muted)";
          row.textContent = `[${h.channel_short} · ${h.account_name}] ${h.content_text}`;
          histBox.appendChild(row);
        }
        pk360Box.appendChild(histBox);
      }

      // Explicit Identity Link review controls (PROPOSED / VERIFIED / REJECTED)
      if (links.length) {
        const reviewBox = document.createElement("div");
        reviewBox.className = "pk-360-item";
        reviewBox.style.display = "flex";
        reviewBox.style.flexDirection = "column";
        reviewBox.style.gap = "6px";
        const hdr = document.createElement("strong");
        hdr.textContent = `Duyệt liên kết định danh (${links.length})`;
        reviewBox.appendChild(hdr);

        const mutateLinkStatus = async (lnk, nextStatus) => {
          crmExtrasGen += 1;
          const myMutGen = crmExtrasGen;
          const fd = new FormData();
          fd.set("csrf_token", pkCsrf);
          fd.set("status", nextStatus);
          fd.set("expected_status", lnk.status || "");
          fd.set("expected_updated_at", lnk.updated_at || "");
          fd.set("conversation_id", targetConvId);
          try {
            const res = await fetch(`/api/chat/identity-links/${encodeURIComponent(lnk.id)}/status`, {
              method: "POST",
              body: fd,
              headers: { Accept: "application/json" },
            });
            const payload = await res.json().catch(() => null);
            if (myMutGen !== crmExtrasGen || targetConvId !== selectedConvId) return;
            if (res.status === 401 || res.status === 403) {
              if (pk360Box) pk360Box.replaceChildren();
              renderSalesCoach(null);
              showToast(payload?.detail || "Phiên đăng nhập hoặc quyền truy cập đã thay đổi.");
              return;
            }
            if (res.status === 409) {
              showToast("Liên kết đã thay đổi từ phiên khác — đang tải lại trạng thái mới nhất.");
              await loadCrmExtrasForConv(targetConvId);
              return;
            }
            if (!res.ok) {
              showToast(payload?.detail || "Không thể cập nhật trạng thái liên kết.");
              return;
            }
            if (payload && payload.customer_360) {
              renderCustomer360(payload.customer_360, targetConvId);
              if ($("#pk-sales-coach")) {
                const peers = Array.isArray(payload.customer_360.linked_conversations)
                  ? payload.customer_360.linked_conversations
                  : [];
                renderSalesCoach(null);
                fetch("/api/brain/sales/card/" + encodeURIComponent(targetConvId), { cache: "no-store" })
                  .then((r) => (r.ok ? r.json() : null))
                  .catch(() => null)
                  .then((result) => {
                    if (myMutGen === crmExtrasGen && targetConvId === selectedConvId) {
                      renderSalesCoach(result?.card, targetConvId, peers);
                    }
                  });
              }
            }
          } catch (_) {
            if (myMutGen === crmExtrasGen && targetConvId === selectedConvId) {
              showToast("Lỗi kết nối khi cập nhật trạng thái liên kết.");
            }
          }
        };

        for (const lnk of links) {
          const row = document.createElement("div");
          row.className = "pk-360-link-row";
          row.dataset.linkId = lnk.id;
          row.dataset.linkStatus = lnk.status;
          row.style.display = "flex";
          row.style.flexDirection = "column";
          row.style.gap = "4px";
          row.style.padding = "6px";
          row.style.border = "1px solid var(--border)";
          row.style.borderRadius = "6px";

          const top = document.createElement("div");
          top.className = "inline-row";
          top.style.justifyContent = "space-between";
          top.style.gap = "4px";
          top.style.flexWrap = "wrap";
          const title = document.createElement("span");
          title.style.fontSize = "12px";
          title.textContent = `${lnk.peer_channel_short || lnk.peer_channel_type} · ${lnk.peer_customer_name || lnk.peer_conversation_id}`;
          const stBadge = document.createElement("span");
          const stMap = {
            VERIFIED: ["Đã xác minh", "badge-ok"],
            PROPOSED: ["Đề xuất", "badge-warn"],
            REJECTED: ["Đã gỡ / Từ chối", "badge-danger"],
          };
          const [stLabel, stCls] = stMap[lnk.status] || [lnk.status, ""];
          stBadge.className = `badge ${stCls}`;
          stBadge.textContent = stLabel;
          top.appendChild(title);
          top.appendChild(stBadge);
          row.appendChild(top);

          const actions = document.createElement("div");
          actions.className = "inline-row";
          actions.style.gap = "4px";
          actions.style.flexWrap = "wrap";
          if (lnk.status === "PROPOSED") {
            const btnOk = document.createElement("button");
            btnOk.type = "button";
            btnOk.className = "btn btn-sm btn-primary";
            btnOk.textContent = "Xác nhận liên kết";
            btnOk.addEventListener("click", () => mutateLinkStatus(lnk, "VERIFIED"));
            const btnRej = document.createElement("button");
            btnRej.type = "button";
            btnRej.className = "btn btn-sm";
            btnRej.textContent = "Từ chối";
            btnRej.addEventListener("click", () => mutateLinkStatus(lnk, "REJECTED"));
            actions.appendChild(btnOk);
            actions.appendChild(btnRej);
          } else if (lnk.status === "VERIFIED") {
            const btnUnlink = document.createElement("button");
            btnUnlink.type = "button";
            btnUnlink.className = "btn btn-sm";
            btnUnlink.textContent = "Gỡ liên kết";
            btnUnlink.addEventListener("click", () => mutateLinkStatus(lnk, "REJECTED"));
            actions.appendChild(btnUnlink);
          } else if (lnk.status === "REJECTED") {
            const btnRelink = document.createElement("button");
            btnRelink.type = "button";
            btnRelink.className = "btn btn-sm";
            btnRelink.textContent = "Liên kết lại";
            btnRelink.addEventListener("click", () => mutateLinkStatus(lnk, "VERIFIED"));
            actions.appendChild(btnRelink);
          }
          row.appendChild(actions);
          reviewBox.appendChild(row);
        }
        pk360Box.appendChild(reviewBox);
      }

      // Manual link form (collapsible, CSRF-protected)
      if (targetConvId) {
        const manDet = document.createElement("details");
        manDet.className = "pk-360-item";
        const manSum = document.createElement("summary");
        manSum.textContent = "Liên kết thủ công hội thoại khác";
        manSum.style.cursor = "pointer";
        manSum.style.fontSize = "12px";
        manDet.appendChild(manSum);

        const manForm = document.createElement("form");
        manForm.id = "pk-360-manual-link-form";
        manForm.style.display = "flex";
        manForm.style.flexDirection = "column";
        manForm.style.gap = "6px";
        manForm.style.marginBlockStart = "6px";

        const tgtInput = document.createElement("input");
        tgtInput.type = "text";
        tgtInput.name = "target_conversation_id";
        tgtInput.placeholder = "Mã hội thoại đích (VD: conv_...)";
        tgtInput.setAttribute("aria-label", "Mã hội thoại đích để liên kết");
        tgtInput.required = true;
        tgtInput.style.fontSize = "12px";
        tgtInput.style.padding = "5px 8px";

        const noteInput = document.createElement("input");
        noteInput.type = "text";
        noteInput.name = "evidence_note";
        noteInput.placeholder = "Bằng chứng xác minh (VD: Khách xác nhận đúng mã đơn)";
        noteInput.setAttribute("aria-label", "Ghi chú bằng chứng xác minh");
        noteInput.required = true;
        noteInput.style.fontSize = "12px";
        noteInput.style.padding = "5px 8px";

        const verLbl = document.createElement("label");
        verLbl.style.display = "flex";
        verLbl.style.alignItems = "center";
        verLbl.style.gap = "6px";
        verLbl.style.fontSize = "12px";
        const verChk = document.createElement("input");
        verChk.type = "checkbox";
        verChk.name = "verified";
        verLbl.appendChild(verChk);
        verLbl.appendChild(document.createTextNode("Xác nhận ngay (VERIFIED)"));

        const subBtn = document.createElement("button");
        subBtn.type = "submit";
        subBtn.className = "btn btn-sm";
        subBtn.textContent = "Tạo liên kết";

        manForm.appendChild(tgtInput);
        manForm.appendChild(noteInput);
        manForm.appendChild(verLbl);
        manForm.appendChild(subBtn);
        manForm.addEventListener("submit", async (ev) => {
          ev.preventDefault();
          subBtn.disabled = true;
          crmExtrasGen += 1;
          const myMutGen = crmExtrasGen;
          try {
            const fd = new FormData();
            fd.set("csrf_token", pkCsrf);
            fd.set("target_conversation_id", tgtInput.value.trim());
            fd.set("evidence_note", noteInput.value.trim());
            fd.set("verified", verChk.checked ? "true" : "false");
            const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/identity-links/propose`, {
              method: "POST",
              body: fd,
              headers: { Accept: "application/json" },
            });
            const payload = await res.json().catch(() => null);
            if (myMutGen !== crmExtrasGen || targetConvId !== selectedConvId) return;
            if (res.status === 401 || res.status === 403) {
              if (pk360Box) pk360Box.replaceChildren();
              renderSalesCoach(null);
              showToast(payload?.detail || "Phiên đăng nhập hoặc quyền truy cập đã thay đổi.");
              return;
            }
            if (!res.ok) {
              showToast(payload?.detail || "Không thể tạo liên kết thủ công.");
              return;
            }
            tgtInput.value = "";
            noteInput.value = "";
            verChk.checked = false;
            if (payload && payload.customer_360) {
              renderCustomer360(payload.customer_360, targetConvId);
              if ($("#pk-sales-coach")) {
                const peers = Array.isArray(payload.customer_360.linked_conversations)
                  ? payload.customer_360.linked_conversations
                  : [];
                renderSalesCoach(null);
                fetch("/api/brain/sales/card/" + encodeURIComponent(targetConvId), { cache: "no-store" })
                  .then((r) => (r.ok ? r.json() : null))
                  .catch(() => null)
                  .then((result) => {
                    if (myMutGen === crmExtrasGen && targetConvId === selectedConvId) {
                      renderSalesCoach(result?.card, targetConvId, peers);
                    }
                  });
              }
            }
          } catch (_) {
            if (myMutGen === crmExtrasGen && targetConvId === selectedConvId) {
              showToast("Lỗi kết nối khi tạo liên kết thủ công.");
            }
          } finally {
            subBtn.disabled = false;
          }
        });
        manDet.appendChild(manForm);
        pk360Box.appendChild(manDet);
      }

      for (const lp of linkedPosts) {
        const pBox = document.createElement("div");
        pBox.className = "pk-360-item";
        const lbl = document.createElement("div");
        lbl.textContent = `Bài Group (${lp.group_id}): ${lp.snippet}`;
        pBox.appendChild(lbl);
        if (lp.post_url) {
          const a = document.createElement("a");
          a.href = lp.post_url;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.textContent = "Mở bài Group gốc ↗";
          pBox.appendChild(a);
        }
        pk360Box.appendChild(pBox);
      }
    };

    const sendPresenceHeartbeat = async (isTyping = false) => {
      const targetConvId = selectedConvId;
      if (!targetConvId) return;
      const fd = new FormData();
      fd.set("csrf_token", pkCsrf);
      fd.set("tab_id", pkTabId);
      fd.set("viewer_label", getOperatorSaleName() || "Sale");
      fd.set("is_typing", isTyping ? "true" : "false");
      try {
        const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/heartbeat`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        if (!res.ok || targetConvId !== selectedConvId) return;
        const data = await res.json();
        if (targetConvId !== selectedConvId) return;
        renderCollisionBanner(data.other_viewers || []);
      } catch (_) {
        /* ignore */
      }
    };

    const stockAlerts = $("#pk-stock-alerts");
    let stockGeneration = 0;
    async function changeStock(button, cid, version, action, signature = "") {
      if (button.disabled) return;
      button.disabled = true;
      const body = new FormData();
      body.set("csrf_token", pkCsrf);
      body.set("version", String(version));
      body.set("action", action);
      body.set("signature", signature);
      try {
        const response = await fetch("/api/brain/sales/stock/" + encodeURIComponent(cid), {
          method:"POST", body, headers:{Accept:"application/json"},
        });
        const data = await response.json();
        if (!response.ok || !data.ok) {
          showToast(typeof data.detail === "string" ? data.detail : "Chưa cập nhật được yêu cầu.");
        } else {
          showToast(action === "draft" ? "Đã lưu nháp vào hội thoại. Chưa gửi cho khách." :
            action === "watch" ? "Đã theo dõi yêu cầu báo hàng." : "Đã dừng theo dõi.");
        }
        if (selectedConvId === cid) loadCrmExtrasForConv(cid);
        await loadStockAlerts();
      } catch (_) {
        showToast("Chưa xác nhận được thay đổi. Vui lòng tải lại.");
      } finally { button.disabled = false; }
    }

    async function loadStockAlerts() {
      if (!stockAlerts || document.hidden) return;
      const generation = ++stockGeneration;
      try {
        const res = await fetch("/api/brain/sales/stock", {cache:"no-store",headers:{Accept:"application/json"}});
        if (!res.ok) throw new Error();
        const data = await res.json();
        if (generation !== stockGeneration) return;
        const list = $("#pk-stock-list");
        const items = data.items || [];
        stockAlerts.hidden = !items.length && !data.watching && !data.stale;
        $("#pk-stock-count").textContent = data.stale ? "Báo hàng · Chờ kho cập nhật" :
          "Máy phù hợp · " + items.length + " / " + (data.watching || 0) + " yêu cầu";
        list.replaceChildren();
        if (!items.length) list.textContent = "Chưa có máy phù hợp được xác minh.";
        for (const item of items) {
          const card = document.createElement("article");
          const heading = document.createElement("strong");
          heading.textContent = item.customer + " · " + item.channel + " · " + item.sku;
          const preview = document.createElement("p");
          preview.textContent = item.draft;
          card.append(heading, preview);
          const save = document.createElement("button");
          save.type = "button";
          save.className = "btn btn-sm btn-primary";
          save.textContent = "Lưu nháp báo hàng";
          save.addEventListener("click", () => {
            if (generation !== stockGeneration || !list.contains(card)) return;
            changeStock(save, item.cid, item.version, "draft", item.signature);
          });
          const open = document.createElement("button");
          open.type = "button";
          open.className = "btn btn-sm";
          open.textContent = "Xem khách";
          open.addEventListener("click", () => {
            const row = pkConvList?.querySelector('[data-pk-conv-item="' + CSS.escape(item.cid) + '"]');
            if (row) {
              activateConvItem(item.cid);
              loadCrmExtrasForConv(item.cid);
              row.scrollIntoView({block:"nearest"});
            } else {
              pkConvSearch.value = item.customer;
              pkConvSearch.dispatchEvent(new Event("input", {bubbles:true}));
              showToast("Đang tìm theo tên. Kiểm tra đúng khách và kênh trước khi gửi.");
            }
          });
          card.append(save, open);
          list.appendChild(card);
        }
      } catch (_) {
        if (generation !== stockGeneration) return;
        stockAlerts.hidden = false;
        $("#pk-stock-count").textContent = "Báo hàng · Mất kết nối";
        $("#pk-stock-list").replaceChildren();
      }
    }

    function renderSalesCoach(card, cid, linked = []) {
      const panel = $("#pk-sales-coach");
      if (!panel) return;
      panel.replaceChildren();
      panel.hidden = !card;
      if (!card) return;
      const add = (tag, label, parent = panel) => {
        const node = document.createElement(tag);
        node.textContent = label;
        parent.appendChild(node);
        return node;
      };
      const money = n => Number(n).toLocaleString("vi-VN") + " đ";
      const action = (parent, label, instruction) => {
        const btn = add("button", label, parent);
        btn.type = "button";
        btn.className = "btn btn-sm";
        btn.addEventListener("click", () => {
          if (!panel.contains(btn) || cid !== selectedConvId || !isConvReadyForSend(cid)) return;
          runGuidedAiDraft({ explicitInstruction: instruction });
        });
        return btn;
      };
      const head = add("header", "");
      add("small", "TRỢ LÝ SALE", head);
      add("strong", card.stage, head);
      if (card.budget) add("b", (card.hard_limit ? "Tối đa " : "Khoảng ") + money(card.budget));
      const prefs = [...(card.models || []).map(x => x.toUpperCase()), ...(card.needs || []),
        ...(card.requirements || [])];
      if (prefs.length) add("div", prefs.join(" · "));
      if (card.rejected?.length) add("small", "Đã loại · " + card.rejected.join(", ").toUpperCase());
      const memory = add("details", "");
      add("summary", "Bộ nhớ tư vấn", memory);
      add("p", card.ai_memory
        ? "Chỉ dẫn cho AI trong cuộc chat này đến khi sửa hoặc gỡ. Giữ lịch sử, không gửi lại tin cũ. Ghi chú nội bộ Sale vẫn riêng tư."
        : "Thay đổi sẽ xóa nháp AI, hủy lịch chăm sóc bán hàng đang chờ và đợi tin khách mới.", memory);
      const field = add("textarea", "", memory);
      field.placeholder = card.ai_memory ? "Ví dụ, Sale đã nhận chụp ảnh máy, chưa gửi cho khách." : "Nhập lại toàn bộ nhu cầu";
      field.value = card.instruction || "";
      field.maxLength = 240;
      field.setAttribute("aria-label", card.ai_memory ? "Chỉ dẫn cho AI" : "Nhu cầu mới");
      field.style.width = "100%";
      const tools = add("footer", "", memory);
      let pending = false;
      const change = (label, mode, question, source = "") => {
        const button = add("button", label, tools);
        button.type = "button";
        button.className = "btn btn-sm";
        button.addEventListener("click", async () => {
          if (pending || cid !== selectedConvId || !panel.contains(button)) return;
          if (mode === "edit" && !field.value.trim()) { field.focus(); return; }
          const editing = card.ai_memory && (mode === "edit" || mode === "clear");
          if (!window.confirm(question + (editing ? "\nNháp và lượt AI đang chờ sẽ bị hủy." :
            "\nThao tác này xóa nháp AI và hủy lịch chăm sóc bán hàng đang chờ."))) return;
          pending = true;
          button.disabled = true;
          const body = new FormData();
          body.set("csrf_token", pkCsrf);
          body.set("action", mode);
          body.set("version", String(card.version));
          if (mode === "edit") body.set("correction", field.value.trim());
          if (mode === "import") { body.set("source", source); body.set("confirmed", "true"); }
          try {
            const response = await fetch("/api/brain/sales/memory/" + encodeURIComponent(cid),
              { method: "POST", body, headers: { Accept: "application/json" } });
            const result = await response.json();
            if (cid !== selectedConvId) return;
            if (response.ok && result.ok) {
              aiSuggestGen += 1;
              aiSuggestInFlightConv = null;
              renderAiDraftBanner(cid, "");
              renderAiActivityBar(null);
              syncComposerControls();
              showToast("Đã cập nhật bộ nhớ tư vấn.");
              loadCrmExtrasForConv(cid);
            } else showToast(typeof result.detail === "string" ? result.detail : "Không lưu được thay đổi.");
          } catch (_) {
            if (cid === selectedConvId) showToast("Chưa xác nhận được thay đổi. Hãy tải lại hội thoại.");
          } finally { pending = false; button.disabled = false; }
        });
      };
      if (card.ai_memory) {
        change("Lưu chỉ dẫn cho AI", "edit", "Áp dụng chỉ dẫn cho cuộc trò chuyện này?");
        if (card.instruction) change("Gỡ chỉ dẫn", "clear", "Gỡ chỉ dẫn và giữ mạch chat?");
      } else change("Thay nhu cầu", "edit", "Thay toàn bộ nhu cầu đã nhớ bằng nội dung vừa nhập?");
      change("Quên nhu cầu", "reset", "Đặt lại bộ nhớ và gỡ chỉ dẫn? AI sẽ chỉ đọc tin sau thời điểm này. Lịch sử của Sale và yêu cầu dừng liên hệ vẫn được giữ.");
      for (const peer of linked.slice(0, 15)) {
        const name = peer.channel_type + " · " + (peer.customer_name || peer.conversation_id);
        change("Nhập từ " + name, "import", "Bạn đã xác minh " + name +
          " là cùng khách? Chỉ bổ sung nhu cầu còn thiếu từ hội thoại này.", peer.conversation_id);
      }
      if (card.watch?.active || card.watch?.can_watch) {
        const active = card.watch.active;
        const watch = add("button", active ? "Dừng theo dõi máy" : "Theo dõi khi có máy phù hợp");
        watch.type = "button";
        watch.className = "btn btn-sm";
        add("small", card.watch.expired ? "Yêu cầu cũ đã hết hiệu lực. Dừng theo dõi trước khi đăng ký lại." :
          "Chỉ nhắc Sale khi kho có máy khớp. Yêu cầu hết hiệu lực khi có tin khách mới hoặc sau 30 ngày kể từ lúc khách nhờ báo.");
        watch.addEventListener("click", () => {
          if (cid !== selectedConvId || !panel.contains(watch)) return;
          if (!active && !window.confirm("Khách đã yêu cầu báo khi có máy này? Hệ thống chỉ nhắc Sale, không tự gửi.")) return;
          changeStock(watch, cid, card.version, active ? "cancel" : "watch");
        });
      } else if (card.watch?.done) add("small", "Đã tạo nháp báo hàng cho yêu cầu này.");
      if (card.waiting) {
        add("small", "Đã cập nhật bộ nhớ. Chờ khách nhắn lại để AI tiếp tục.");
        return;
      }
      if (card.concern && !card.blocked) add("small", "Khách từng lưu ý · " + card.concern);
      add("div", card.next);
      if (card.blocked) return;
      if (card.move && card.move !== card.next) add("strong", card.move);
      if (card.guidance?.length) add("small", card.guidance.slice(0, 2).join(" "));
      if (card.stale) add("small", "Chờ kho cập nhật để gợi ý máy.");
      else if (card.choices?.length) {
        add("small", "Chọn máy để soạn nháp và kiểm tra lại giá");
        for (const item of card.choices) {
          const btn = action(panel, item.model,
            "Kiểm tra lại SKU " + item.sku + " trong kho. Nếu phù hợp, nêu một lợi ích và một điểm cần cân nhắc theo nhu cầu khách. Không tự đổi mẫu.");
          btn.classList.add("coach-model");
          add("b", money(item.price), btn);
          add("small", item.sku + " · " + (item.specs || ""), btn);
          if (item.verify?.length) add("small", "Cần kiểm tra · " + item.verify.join(", "), btn);
        }
      } else add("small", "Chưa đủ thông tin hoặc chưa có máy khớp trong kho.");
      const actions = add("footer", "");
      const pair = card.comparison;
      if (pair && !card.stale) {
        const compare = add("details", "");
        add("summary", pair.first + " và " + pair.second + " · Chênh " + money(Math.abs(pair.difference_vnd)), compare);
        for (const [name, values] of Object.entries(pair.differences)) {
          add("div", name + " · " + values.join(" / "), compare);
        }
        if (!Object.keys(pair.differences).length) add("small", "Chưa có thông số khác biệt được xác minh.", compare);
        action(actions, "So sánh 2 máy", "Kiểm tra lại giá và so sánh SKU " + pair.first + " và " + pair.second +
          " theo tác vụ khách cần. Chỉ dùng dữ kiện đã xác minh.");
      }
      action(actions, "Nháp tư vấn", card.ai_memory ? "" : card.next);
      action(actions, "Gỡ băn khoăn", "Bám vào điều khách thực sự lo, đưa cách kiểm chứng. Không hứa giảm giá hay cam kết chưa xác minh.");
      if (card.follow) action(actions, "Nháp chăm sóc", "Viết tin chăm sóc ngắn theo cuộc trò chuyện. Gợi ý nếu phù hợp: " + card.follow);
    }

    const pkSalesCatalogForm = $("#pk-sales-catalog-form");
    const pkSalesCatalogQ = $("#pk-sales-catalog-q");
    const pkSalesCatalogResults = $("#pk-sales-catalog-results");
    const pkOrderDraftForm = $("#pk-order-draft-form");
    const pkOrderDraftsList = $("#pk-order-drafts-list");
    const pkSerialResForm = $("#pk-serial-res-form");
    const pkSerialResList = $("#pk-serial-res-list");
    const pkDepositRecList = $("#pk-deposit-rec-list");
    const pkShipmentForm = $("#pk-shipment-form");
    const pkShipmentsList = $("#pk-shipments-list");
    const pkCommentOriginBox = $("#pk-comment-origin-box");
    const pkCommentOriginCard = $("#pk-comment-origin-card");
    const pkCommentSimBtn = $("#pk-comment-sim-btn");
    let activeCommentOrigin = null;
    const pkSalesStatusBanner = $("#pk-sales-status-banner");
    const pkAiAutonomyCard = $("#pk-ai-autonomy-card");
    let aiVisibilityRevoked = false;
    let lastAiAccountId = "";
    let lastAiStopAll = null;
    let lastAiHandoffState = "";
    let lastAiHandoffVersion = null;
    let lastLiveGrantsFingerprint = "";
    const clearAiAutonomyDom = () => {
      lastAiAccountId = "";
      lastAiStopAll = null;
      lastAiHandoffState = "";
      lastAiHandoffVersion = null;
      if (!pkAiAutonomyCard) return;
      pkAiAutonomyCard.replaceChildren();
      pkAiAutonomyCard.hidden = true;
    };
    const invalidateAiAutonomy = () => {
      salesContextGen += 1;
      clearAiAutonomyDom();
    };
    const invalidateSalesContextAndAi = (bannerMsg, isError = true) => {
      salesContextGen += 1;
      activeSalesAccountId = "";
      clearSalesContextDom(bannerMsg, isError);
    };
    const onSelectedConvMetaForAi = (convId, convMeta) => {
      if (!convId || convId !== selectedConvId || !convMeta) return;
      const metaAcc = String(convMeta.account_id || "").trim();
      if (liveAuthorizedAccountIds !== null && (liveAuthorizedAccountIds.size === 0 || (metaAcc && !liveAuthorizedAccountIds.has(metaAcc)))) {
        invalidateSalesContextAndAi("Tài khoản của hội thoại này không còn trong phạm vi truy cập.", true);
        return;
      }
      if (aiVisibilityRevoked) {
        invalidateAiAutonomy();
        return;
      }
      const handoffChanged =
        (lastAiHandoffState && convMeta.handoff_state && String(convMeta.handoff_state) !== lastAiHandoffState) ||
        (lastAiHandoffVersion !== null && convMeta.handoff_version != null && Number(convMeta.handoff_version) !== lastAiHandoffVersion);
      const accChanged = Boolean(lastAiAccountId && metaAcc && lastAiAccountId !== metaAcc);
      const stopChanged = lastAiStopAll !== null && typeof convMeta.stop_all === "boolean" && convMeta.stop_all !== lastAiStopAll;
      if (handoffChanged || accChanged || stopChanged) {
        clearAiAutonomyDom();
        loadSalesContextForConv(convId);
      }
    };
    const renderAiAutonomyCard = (ai, convId, accountId) => {
      if (!pkAiAutonomyCard) return;
      if (
        aiVisibilityRevoked ||
        !ai ||
        ai.visible !== true ||
        ai.read_only !== true ||
        ai.approval_route_exposed !== false ||
        !Number.isSafeInteger(ai.pending_decisions_count) ||
        ai.pending_decisions_count < 0 ||
        !convId ||
        convId !== selectedConvId ||
        ai.conversation_id !== convId ||
        !accountId ||
        ai.account_id !== accountId ||
        (liveAuthorizedAccountIds !== null && !liveAuthorizedAccountIds.has(accountId))
      ) {
        clearAiAutonomyDom();
        return;
      }
      lastAiAccountId = accountId;
      lastAiStopAll = Boolean(ai.stop_all);
      lastAiHandoffState = String(ai.handoff_state || "");
      lastAiHandoffVersion = ai.handoff_version != null ? Number(ai.handoff_version) : null;
      pkAiAutonomyCard.replaceChildren();
      const head = document.createElement("div");
      head.className = "pk-sales-item-head";
      const title = document.createElement("strong");
      title.textContent = "Trạng thái tự chủ AI (chỉ xem)";
      const badge = document.createElement("span");
      const blocked = ai.effective_status === "BLOCKED";
      badge.className = `badge ${blocked ? "badge-warn" : "badge-info"}`;
      badge.textContent = ai.effective_status_label || ai.effective_status || "Chỉ xem";
      head.append(title, badge);
      pkAiAutonomyCard.appendChild(head);

      const meta = document.createElement("div");
      meta.className = "pk-sales-meta";
      meta.textContent =
        `Tài khoản: ${ai.account_id} · Cấp tự chủ: ${ai.autonomy_level || "ADVISORY"}` +
        ` · Kênh: ${ai.account_messenger_mode || "—"} · Bàn giao: ${ai.handoff_state || "—"}` +
        ` · Đề xuất chờ duyệt (tài khoản này): ${Number(ai.pending_decisions_count || 0)}`;
      pkAiAutonomyCard.appendChild(meta);

      const reasons = Array.isArray(ai.blocked_reasons) ? ai.blocked_reasons : [];
      if (reasons.length) {
        const list = document.createElement("ul");
        list.style.margin = "6px 0 0";
        list.style.paddingInlineStart = "16px";
        list.style.fontSize = "11.5px";
        for (const r of reasons) {
          const li = document.createElement("li");
          li.dataset.aiBlockCode = String(r.code || "");
          li.textContent = r.label || r.code || "";
          list.appendChild(li);
        }
        pkAiAutonomyCard.appendChild(list);
      }

      if (ai.unsupported_note) {
        const note = document.createElement("small");
        note.style.display = "block";
        note.style.marginBlockStart = "6px";
        note.style.color = "var(--muted)";
        note.textContent = ai.unsupported_note;
        pkAiAutonomyCard.appendChild(note);
      }
      pkAiAutonomyCard.hidden = false;
    };
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("citilap:stop-all-changed", () => {
        if (!selectedConvId) {
          invalidateAiAutonomy();
          return;
        }
        clearAiAutonomyDom();
        loadSalesContextForConv(selectedConvId);
      });
    }
    const pkDraftSku = $("#pk-draft-sku");
    const pkDraftExpectedPrice = $("#pk-draft-expected-price");
    const pkDraftExpectedVersion = $("#pk-draft-expected-version");
    const pkDraftPayment = $("#pk-draft-payment");
    const pkDraftInstallmentFields = $("#pk-draft-installment-fields");
    const pkVerifiedWarrantyList = $("#pk-verified-warranty-list");
    const pkAppointmentForm = $("#pk-appointment-form");
    const devicePanel = $("#pk-device-check");
    if (devicePanel?.closest("[role=tabpanel]")) {
      const pane = devicePanel.closest("[role=tabpanel]");
      const video = $("video", devicePanel);
      const meter = $("meter", devicePanel);
      const status = $("[role=status]", devicePanel);
      const stop = $("[data-stop-device]", devicePanel);
      let current = null;
      const visible = () => devicePanel.open && !document.hidden && !pane.hidden
        && devicePanel.isConnected && devicePanel.getClientRects().length > 0
        && devicePanel.offsetWidth > 0 && devicePanel.offsetHeight > 0
        && getComputedStyle(devicePanel).visibility === "visible";
      const release = (message = "Đã dừng kiểm tra.") => {
        const run = current;
        if (!run) return;
        current = null;
        clearTimeout(run.timer);
        cancelAnimationFrame(run.frame);
        run.stream?.getTracks().forEach(track => track.stop());
        run.audio?.close().catch(() => {});
        video.srcObject = null;
        meter.value = 0;
        meter.hidden = video.hidden = stop.disabled = true;
        status.textContent = message;
      };
      const checkVisibility = () => { if (current && !visible()) release(); };
      checkDeviceLayout = checkVisibility;
      devicePanel.addEventListener("toggle", checkVisibility);
      document.addEventListener("visibilitychange", checkVisibility);
      window.addEventListener("pagehide", () => release());
      window.addEventListener("resize", checkVisibility);
      const visibilityObserver = new MutationObserver(checkVisibility);
      for (const parent of [pane, devicePanel.closest(".pk-crm-panel"), pkRoot]) {
        if (parent) visibilityObserver.observe(parent, {
          attributes: true, attributeFilter: ["hidden", "class", "style", "data-mobile-view"],
        });
      }
      if (window.ResizeObserver) new ResizeObserver(checkVisibility).observe(devicePanel);
      stop.addEventListener("click", () => release());
      for (const button of devicePanel.querySelectorAll("[data-device]")) {
        button.addEventListener("click", async () => {
          if (!visible()) return;
          release();
          const kind = button.dataset.device;
          const run = {};
          current = run;
          stop.disabled = false;
          run.timer = setTimeout(() => { if (current === run) release(); }, 10000);
          try {
            if (kind === "speaker") {
              run.audio = new AudioContext();
              await run.audio.resume();
              checkVisibility();
              if (current !== run) return;
              const tone = run.audio.createOscillator();
              const volume = run.audio.createGain();
              volume.gain.value = 0.04;
              tone.connect(volume).connect(run.audio.destination);
              tone.onended = () => { if (current === run) release("Bạn có nghe thấy tiếng bíp không?"); };
              tone.start();
              tone.stop(run.audio.currentTime + 0.45);
              status.textContent = "Đang phát âm thử…";
              return;
            }
            if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
              release("Cần HTTPS hoặc localhost và trình duyệt hỗ trợ thiết bị.");
              return;
            }
            status.textContent = "Chờ trình duyệt cấp quyền…";
            const stream = await navigator.mediaDevices.getUserMedia({ audio: kind === "audio", video: kind === "video" });
            if (current !== run || !visible()) {
              stream.getTracks().forEach(track => track.stop());
              if (current === run) release();
              return;
            }
            run.stream = stream;
            for (const track of stream.getTracks()) {
              track.onended = () => { if (current === run) release("Thiết bị đã ngắt."); };
            }
            if (kind === "video") {
              video.muted = true;
              video.srcObject = stream;
              video.hidden = false;
              await video.play();
              if (current === run) status.textContent = "Xem hình từ camera của máy này.";
            } else {
              run.audio = new AudioContext();
              await run.audio.resume();
              checkVisibility();
              if (current !== run) return;
              const analyser = run.audio.createAnalyser();
              run.audio.createMediaStreamSource(stream).connect(analyser);
              const samples = new Float32Array(analyser.fftSize);
              const measure = () => {
                if (current !== run) return;
                analyser.getFloatTimeDomainData(samples);
                meter.value = Math.sqrt(samples.reduce((sum, x) => sum + x * x, 0) / samples.length);
                run.frame = requestAnimationFrame(measure);
              };
              meter.hidden = false;
              status.textContent = "Nói thử và quan sát thanh tín hiệu mic.";
              measure();
            }
          } catch (error) {
            if (current === run) release(error.name === "NotAllowedError"
              ? "Chưa được phép sử dụng thiết bị." : "Không mở được thiết bị trên máy này.");
          }
        });
      }
    }
    const pkAppointmentsList = $("#pk-appointments-list");
    const appointmentClock = new Intl.DateTimeFormat("vi-VN", {
      timeZone: "Asia/Ho_Chi_Minh", day: "2-digit", month: "2-digit", year: "numeric",
      hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    });
    const appointmentTime = at => {
      const parts = Object.fromEntries(appointmentClock.formatToParts(at).map(part => [part.type, part.value]));
      return `${parts.day}/${parts.month}/${parts.year} ${parts.hour}:${parts.minute} (VN)`;
    };
    function refreshAppointmentReminders() {
      if (!pkAppointmentsList || document.hidden) return;
      const now = Math.floor(Date.now() / 1000);
      for (const badge of pkAppointmentsList.querySelectorAll("[data-appt-due]")) {
        const seconds = Number(badge.dataset.apptDue) - now;
        const label = seconds > 1800 || seconds < -86400 ? ""
          : seconds > 0 ? `Còn ${Math.ceil(seconds / 60)} phút`
          : seconds > -60 ? "Đến giờ hẹn" : `Quá hẹn ${Math.floor(-seconds / 60)} phút`;
        badge.hidden = !label;
        if (badge.textContent !== label) badge.textContent = label;
      }
    }
    if (pkAppointmentsList) {
      setInterval(refreshAppointmentReminders, 15000);
      document.addEventListener("visibilitychange", refreshAppointmentReminders);
    }
    let salesContextGen = 0;
    let activeSalesAccountId = "";
    let lastRenderedSalesConvId = "";
    const draftConfirmKeys = new Map();

    const getSalesCsrf = () => {
      const el =
        (pkOrderDraftForm && pkOrderDraftForm.querySelector('input[name="csrf_token"]')) ||
        (pkAppointmentForm && pkAppointmentForm.querySelector('input[name="csrf_token"]')) ||
        document.querySelector('input[name="csrf_token"]');
      return el ? String(el.value || "") : "";
    };

    const getSelectedConvAccountId = (convId) => {
      if (activeSalesAccountId) return activeSalesAccountId;
      const row = document.querySelector(`.pk-conv-item[data-pk-conv-item="${CSS.escape(convId)}"]`);
      return row ? String(row.getAttribute("data-conv-account-id") || "") : "";
    };

    const extractSalesErrMsg = (payload, fallback) => {
      if (!payload) return fallback;
      if (typeof payload.detail === "string") return payload.detail;
      if (payload.detail && typeof payload.detail.message === "string") return payload.detail.message;
      if (typeof payload.message === "string") return payload.message;
      return fallback;
    };

    const syncDraftSkuExpectedMeta = () => {
      if (!pkDraftSku) return;
      const opt = pkDraftSku.options[pkDraftSku.selectedIndex];
      if (pkDraftExpectedPrice) pkDraftExpectedPrice.value = opt ? (opt.getAttribute("data-price") || "") : "";
      if (pkDraftExpectedVersion) pkDraftExpectedVersion.value = opt ? (opt.getAttribute("data-version") || "") : "";
    };
    if (pkDraftSku) {
      syncDraftSkuExpectedMeta();
      pkDraftSku.addEventListener("change", syncDraftSkuExpectedMeta);
    }
    if (pkDraftPayment && pkDraftInstallmentFields) {
      const syncIns = () => {
        pkDraftInstallmentFields.hidden = pkDraftPayment.value !== "INSTALLMENT";
      };
      syncIns();
      pkDraftPayment.addEventListener("change", syncIns);
    }

    let printingAppointment = false;
    let appointmentScope = 0;
    const printAppointment = async (convId, original, button) => {
      if (printingAppointment || selectedConvId !== convId || !button.isConnected || button.disabled) return;
      const scope = appointmentScope;
      printingAppointment = true;
      button.disabled = true;
      let frame;
      try {
        const res = await fetch(`/api/chat/${encodeURIComponent(convId)}/sales-context`, {
          cache: "no-store", headers: { Accept: "application/json" },
        });
        const fresh = res.ok ? await res.json() : null;
        if (selectedConvId !== convId || scope !== appointmentScope || document.hidden) return;
        // Live refresh may have replaced the button while the same card is still visible.
        const active = Array.from(pkAppointmentsList.querySelectorAll("[data-sales-appt-id]"))
          .filter(card => card.dataset.salesApptId === original.id
            && card.dataset.printVersion === String(original.version));
        if (active.length !== 1 || !active[0].getClientRects().length) return;
        const matches = fresh?.appointments?.filter(row => row.id === original.id) || [];
        const row = matches[0];
        if (fresh?.can_print_appointments !== true || fresh.conversation_id !== convId ||
            fresh.account_id !== original.account_id || matches.length !== 1 ||
            row.conversation_id !== convId || row.account_id !== fresh.account_id ||
            row.version !== original.version || row.internal_only !== true || row.status !== "SCHEDULED") {
          showToast("Lịch hẹn hoặc quyền in đã thay đổi. Vui lòng kiểm tra lại.");
          await loadSalesContextForConv(convId);
          return;
        }
        const lines = [
          "CitiLap · Phiếu hẹn nội bộ", row.purpose_label,
          appointmentTime(new Date(row.scheduled_at)), row.location,
        ];
        frame = document.createElement("iframe");
        frame.title = "Phiếu hẹn nội bộ";
        frame.style.cssText = "position:fixed;width:1px;height:1px;left:-10px;border:0";
        document.body.appendChild(frame);
        const doc = frame.contentDocument;
        doc.title = frame.title;
        for (const [i, line] of lines.entries()) {
          const block = doc.createElement(i === 0 ? "h2" : "p");
          block.textContent = line;
          doc.body.appendChild(block);
        }
        frame.contentWindow.print();
      } catch {
        if (selectedConvId === convId) showToast("Không mở được phiếu hẹn. Vui lòng thử lại.");
      } finally {
        frame?.remove();
        printingAppointment = false;
        button.disabled = false;
      }
    };

    const renderSalesContext = (ctx, convId) => {
      if (!ctx || convId !== selectedConvId) return;
      lastRenderedSalesConvId = convId;
      activeSalesAccountId = String(ctx.account_id || "");
      renderAiAutonomyCard(ctx.ai_autonomy, convId, activeSalesAccountId);

      const enableSalesControls = (enabled) => {
        for (const form of [pkOrderDraftForm, pkAppointmentForm]) {
          if (!form) continue;
          for (const ctl of form.querySelectorAll("input, select, button")) {
            ctl.disabled = !enabled;
          }
        }
      };
      enableSalesControls(Boolean(convId));
      for (const control of pkAppointmentForm?.querySelectorAll("input, select, button") || []) {
        control.disabled = ctx.can_manage_appointments !== true;
      }

      if (pkSalesStatusBanner) {
        pkSalesStatusBanner.replaceChildren();
        const sm = document.createElement("small");
        if (ctx.stop_all) {
          sm.textContent = "STOP_ALL đang bật — tạm khóa xác nhận đơn nháp. Chỉ xem nội bộ.";
          sm.style.color = "var(--danger-text, #f87171)";
        } else if (ctx.catalog_stale) {
          sm.textContent = "Kho máy đang cũ (CATALOG_STALE) — cần làm mới kho trước khi chốt đơn nháp.";
          sm.style.color = "var(--warn-text, #fbbf24)";
        } else {
          sm.textContent = "Đơn nháp cục bộ (chưa đồng bộ hệ thống ngoài · không tự đặt hàng hay gửi tin cho khách).";
        }
        pkSalesStatusBanner.appendChild(sm);
        if (ctx.channel_policy && ctx.channel_policy.policy_label) {
          const cp = ctx.channel_policy;
          const badge = document.createElement("span");
          const warn = !cp.can_send_outbound || cp.reply_window_status === "CLOSING_SOON";
          badge.className = `badge ${warn ? "badge-warn" : "badge-info"}`;
          badge.style.marginInlineStart = "6px";
          badge.textContent = cp.policy_label;
          pkSalesStatusBanner.appendChild(badge);
        }
        if (ctx.verified_ad_context && (ctx.verified_ad_context.ad_id || ctx.verified_ad_context.ctwa_clid)) {
          const ac = ctx.verified_ad_context;
          const adBadge = document.createElement("span");
          adBadge.className = "badge badge-neutral";
          adBadge.style.marginInlineStart = "6px";
          adBadge.textContent = `Ad đã xác minh: ${ac.ad_id || ac.ctwa_clid}`;
          pkSalesStatusBanner.appendChild(adBadge);
        }
      }

      if (pkOrderDraftsList) {
        // A background refresh may land between checking the box and clicking confirm.
        const checkedDrafts = new Set(Array.from(
          pkOrderDraftsList.querySelectorAll("[data-confirm-draft-chk]:checked"),
          (input) => input.dataset.confirmSnapshot,
        ));
        pkOrderDraftsList.replaceChildren();
        const drafts = Array.isArray(ctx.order_drafts) ? ctx.order_drafts : [];
        if (!drafts.length) {
          const empty = document.createElement("small");
          empty.style.color = "var(--muted)";
          empty.textContent = "Chưa có đơn nháp cục bộ cho hội thoại này.";
          pkOrderDraftsList.appendChild(empty);
        } else {
          for (const d of drafts) {
            const card = document.createElement("article");
            card.className = "pk-sales-item";
            card.setAttribute("data-sales-draft-id", d.id);
            card.setAttribute("data-sales-draft-status", d.status);

            const head = document.createElement("div");
            head.className = "pk-sales-item-head";
            const title = document.createElement("strong");
            title.textContent = `${d.sku} · ${d.model_name || d.sku}`;
            const badge = document.createElement("span");
            badge.className = `badge ${d.status === "CONFIRMED_LOCAL" ? "badge-ok" : d.status === "CANCELLED" ? "badge-neutral" : "badge-warn"}`;
            badge.textContent = d.status_label || d.status;
            head.append(title, badge);
            card.appendChild(head);

            const line1 = document.createElement("div");
            line1.textContent = `SL: ${d.quantity} · Giá kho: ${d.quoted_price_display || d.quoted_price_vnd} · Tổng: ${d.total_display || d.total_vnd} · Cọc: ${Number(d.deposit_vnd || 0).toLocaleString("vi-VN")}đ`;
            card.appendChild(line1);

            const line2 = document.createElement("div");
            line2.className = "pk-sales-meta";
            line2.textContent = `Thanh toán: ${d.payment_method} · Nhận: ${d.delivery_mode} · Nguồn: ${d.account_id} · Trạng thái đồng bộ: Chưa kết nối ngoài (${d.remote_sync_status})`;
            card.appendChild(line2);

            if (d.installment_plan) {
              const insLine = document.createElement("div");
              insLine.className = "pk-sales-meta";
              insLine.textContent = `Trả góp ${d.installment_plan.months} tháng (trả trước ${d.installment_plan.down_payment_pct}%): ~${Number(d.installment_plan.monthly_vnd).toLocaleString("vi-VN")}đ/tháng`;
              card.appendChild(insLine);
            }

            if (d.requires_reconfirmation && d.status === "DRAFT") {
              const warn = document.createElement("div");
              warn.className = "pk-sales-warn";
              warn.setAttribute("role", "alert");
              warn.textContent =
                d.live_quote_status === "QUOTE_CHANGED" && d.live_price_vnd
                  ? `Giá kho đã thay đổi (${d.quoted_price_display} → ${Number(d.live_price_vnd).toLocaleString("vi-VN")}đ). Cần cập nhật giá mới trước khi xác nhận.`
                  : `Trạng thái kho đã đổi (${d.live_quote_status}). Cần kiểm tra lại trước khi xác nhận.`;
              card.appendChild(warn);

              if (d.live_quote_status === "QUOTE_CHANGED" && d.live_price_vnd > 0) {
                const refreshBtn = document.createElement("button");
                refreshBtn.type = "button";
                refreshBtn.className = "btn btn-sm";
                refreshBtn.textContent = "Cập nhật giá mới từ kho";
                refreshBtn.addEventListener("click", async () => {
                  const fd = new FormData();
                  fd.append("csrf_token", getSalesCsrf());
                  fd.append("expected_version", String(d.version));
                  fd.append("accept_updated_quote", "true");
                  fd.append("expected_price_vnd", String(d.live_price_vnd));
                  fd.append("expected_account_id", d.account_id || "");
                  const r = await fetch(`/api/chat/${encodeURIComponent(convId)}/order-drafts/${encodeURIComponent(d.id)}/edit`, {
                    method: "POST",
                    body: fd,
                    headers: { Accept: "application/json" },
                  });
                  const body = await r.json().catch(() => ({}));
                  if (r.ok) {
                    showToast("Đã cập nhật đơn nháp theo giá kho mới.");
                    await loadSalesContextForConv(convId);
                  } else {
                    showToast(extractSalesErrMsg(body, "Không cập nhật được giá mới."));
                    if (r.status === 409) await loadSalesContextForConv(convId);
                  }
                });
                card.appendChild(refreshBtn);
              }
            }

            if (d.status === "DRAFT" && d.conversation_id === convId) {
              const confirmWrap = document.createElement("div");
              confirmWrap.className = "pk-sales-item-actions";
              const chkLabel = document.createElement("label");
              chkLabel.className = "pk-sales-confirm-label";
              const chk = document.createElement("input");
              chk.type = "checkbox";
              chk.setAttribute("data-confirm-draft-chk", d.id);
              chk.dataset.confirmSnapshot = JSON.stringify([
                convId, d.account_id, d.id, d.version, d.quoted_price_vnd, d.catalog_item_version,
              ]);
              chk.checked = checkedDrafts.has(chk.dataset.confirmSnapshot);
              const chkText = document.createElement("span");
              chkText.textContent = "Xác nhận lưu đơn nháp cục bộ";
              chkLabel.append(chk, chkText);

              const confirmBtn = document.createElement("button");
              confirmBtn.type = "button";
              confirmBtn.className = "btn btn-ok btn-sm";
              confirmBtn.setAttribute("data-confirm-draft-btn", d.id);
              confirmBtn.textContent = "Xác nhận cục bộ";
              confirmBtn.addEventListener("click", async () => {
                if (!chk.checked) {
                  showToast("Vui lòng tích ô xác nhận trước khi chốt đơn nháp cục bộ.");
                  return;
                }
                const keyBucket = `${d.id}:v${d.version}:p${d.quoted_price_vnd}`;
                if (!draftConfirmKeys.has(keyBucket)) {
                  const suffix = (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function")
                    ? crypto.randomUUID().slice(0, 12)
                    : Math.random().toString(36).slice(2, 12);
                  draftConfirmKeys.set(keyBucket, `web_${d.id}_${suffix}`);
                }
                const fd = new FormData();
                fd.append("csrf_token", getSalesCsrf());
                fd.append("confirm_explicit", "true");
                fd.append("idempotency_key", draftConfirmKeys.get(keyBucket));
                fd.append("expected_version", String(d.version));
                fd.append("expected_price_vnd", String(d.quoted_price_vnd));
                fd.append("expected_item_version", String(d.catalog_item_version || ""));
                fd.append("expected_account_id", d.account_id || "");
                confirmBtn.disabled = true;
                try {
                  const r = await fetch(`/api/chat/${encodeURIComponent(convId)}/order-drafts/${encodeURIComponent(d.id)}/confirm`, {
                    method: "POST",
                    body: fd,
                    headers: { Accept: "application/json" },
                  });
                  const body = await r.json().catch(() => ({}));
                  if (r.ok) {
                    showToast(body.idempotent_replay ? "Đơn nháp đã được xác nhận trước đó (chống trùng)." : "Đã xác nhận đơn nháp cục bộ (chưa đồng bộ ngoài).");
                    await loadSalesContextForConv(convId);
                  } else {
                    showToast(extractSalesErrMsg(body, "Không thể xác nhận đơn nháp."));
                    await loadSalesContextForConv(convId);
                  }
                } finally {
                  confirmBtn.disabled = false;
                }
              });

              const cancelBtn = document.createElement("button");
              cancelBtn.type = "button";
              cancelBtn.className = "btn btn-sm";
              cancelBtn.textContent = "Hủy nháp";
              cancelBtn.addEventListener("click", async () => {
                const fd = new FormData();
                fd.append("csrf_token", getSalesCsrf());
                fd.append("expected_version", String(d.version));
                fd.append("expected_account_id", d.account_id || "");
                const r = await fetch(`/api/chat/${encodeURIComponent(convId)}/order-drafts/${encodeURIComponent(d.id)}/cancel`, {
                  method: "POST",
                  body: fd,
                  headers: { Accept: "application/json" },
                });
                if (r.ok) {
                  showToast("Đã hủy đơn nháp cục bộ.");
                  await loadSalesContextForConv(convId);
                }
              });

              confirmWrap.append(chkLabel, confirmBtn, cancelBtn);
              card.appendChild(confirmWrap);
            }
            pkOrderDraftsList.appendChild(card);
          }
        }
      }

      if (pkSerialResList) {
        pkSerialResList.replaceChildren();
        const sList = Array.isArray(ctx.serial_reservations) ? ctx.serial_reservations : [];
        if (!sList.length) {
          const empty = document.createElement("small");
          empty.style.color = "var(--muted)";
          empty.textContent = "Chưa có phiếu giữ Serial cho hội thoại này.";
          pkSerialResList.appendChild(empty);
        } else {
          for (const sr of sList) {
            const card = document.createElement("article");
            card.className = "pk-sales-item";
            card.setAttribute("data-serial-res-id", sr.id);
            const head = document.createElement("div");
            head.className = "pk-sales-item-head";
            const t = document.createElement("strong");
            t.textContent = `${sr.serial_no} · ${sr.sku}`;
            const b = document.createElement("span");
            b.className = `badge ${sr.status === "ACTIVE" ? "badge-ok" : "badge-neutral"}`;
            b.textContent = sr.status;
            head.append(t, b);
            const meta = document.createElement("div");
            meta.className = "pk-sales-meta";
            meta.textContent = `Hết hạn: ${sr.expires_at}${sr.note ? ` · ${sr.note}` : ""}${sr.release_reason ? ` · ${sr.release_reason}` : ""}`;
            card.append(head, meta);
            if (sr.status === "ACTIVE" && pkSerialResForm) {
              const relBtn = document.createElement("button");
              relBtn.type = "button";
              relBtn.className = "btn btn-sm";
              relBtn.textContent = "Nhả Serial";
              relBtn.addEventListener("click", async () => {
                const fd = new FormData();
                fd.set("csrf_token", getSalesCsrf());
                fd.set("reason", "MANUAL_RELEASE");
                if (activeSalesAccountId) fd.set("expected_account_id", activeSalesAccountId);
                const r = await fetch(`/api/chat/${encodeURIComponent(convId)}/serial-reservations/${encodeURIComponent(sr.id)}/release`, {
                  method: "POST",
                  body: fd,
                  headers: { Accept: "application/json" },
                });
                const body = await r.json().catch(() => ({}));
                if (r.ok) {
                  showToast(`Đã nhả Serial ${sr.serial_no}.`);
                  await loadSalesContextForConv(convId);
                } else {
                  showToast(extractSalesErrMsg(body, "Không thể nhả Serial."));
                }
              });
              card.appendChild(relBtn);
            }
            pkSerialResList.appendChild(card);
          }
        }
      }

      if (pkDepositRecList) {
        pkDepositRecList.replaceChildren();
        const deps = Array.isArray(ctx.deposit_reconciliations) ? ctx.deposit_reconciliations : [];
        if (!deps.length) {
          const empty = document.createElement("small");
          empty.style.color = "var(--muted)";
          empty.textContent = "Chưa có bản ghi đối soát cọc VietQR cho hội thoại này.";
          pkDepositRecList.appendChild(empty);
        } else {
          for (const dep of deps) {
            const card = document.createElement("article");
            card.className = "pk-sales-item";
            const head = document.createElement("div");
            head.className = "pk-sales-item-head";
            const t = document.createElement("strong");
            t.textContent = `Cọc ${Number(dep.amount_vnd || 0).toLocaleString("vi-VN")}đ · ${dep.external_tx_id}`;
            const b = document.createElement("span");
            b.className = `badge ${dep.status === "CONFIRMED" ? "badge-ok" : dep.status === "ACCOUNTING_QUEUE" ? "badge-warn" : dep.status === "REJECTED" ? "badge-danger" : "badge-info"}`;
            b.textContent = dep.status;
            head.append(t, b);
            const meta = document.createElement("div");
            meta.className = "pk-sales-meta";
            meta.textContent = `Nội dung: ${dep.memo_raw || "—"}${dep.queue_reason ? ` · Lý do: ${dep.queue_reason}` : ""} · Không tự báo khách`;
            card.append(head, meta);
            pkDepositRecList.appendChild(card);
          }
        }
      }

      if (pkShipmentsList) {
        pkShipmentsList.replaceChildren();
        const ships = Array.isArray(ctx.shipments) ? ctx.shipments : [];
        if (!ships.length) {
          const empty = document.createElement("small");
          empty.style.color = "var(--muted)";
          empty.textContent = "Chưa có vận đơn cục bộ cho hội thoại này.";
          pkShipmentsList.appendChild(empty);
        } else {
          for (const sh of ships) {
            const card = document.createElement("article");
            card.className = "pk-sales-item";
            const head = document.createElement("div");
            head.className = "pk-sales-item-head";
            const t = document.createElement("strong");
            t.textContent = `${sh.carrier} · ${sh.tracking_code || sh.id}`;
            const b = document.createElement("span");
            b.className = `badge ${sh.status === "DELIVERED" ? "badge-ok" : sh.status === "FAILED_DELIVERY" || sh.status === "RETURNED" ? "badge-warn" : "badge-info"}`;
            b.textContent = `${sh.status} / COD: ${sh.cod_status}`;
            head.append(t, b);
            const meta = document.createElement("div");
            meta.className = "pk-sales-meta";
            meta.textContent = `COD: ${Number(sh.cod_amount_vnd || 0).toLocaleString("vi-VN")}đ (Cọc đã duyệt: ${Number(sh.confirmed_deposit_vnd || 0).toLocaleString("vi-VN")}đ) · Lần giao lại: ${sh.delivery_attempts || 0}`;
            card.append(head, meta);
            pkShipmentsList.appendChild(card);
          }
        }
      }

      if (pkCommentOriginBox && pkCommentOriginCard) {
        const cardData = ctx.comment_origin_card;
        activeCommentOrigin = cardData || null;
        pkCommentOriginCard.replaceChildren();
        if (!cardData) {
          pkCommentOriginBox.hidden = true;
        } else {
          pkCommentOriginBox.hidden = false;
          const postWrap = document.createElement("div");
          postWrap.className = "pk-sales-item";
          const head = document.createElement("strong");
          head.textContent = `Bài gốc: ${cardData.post_ref || cardData.source_tag || "—"}`;
          postWrap.appendChild(head);
          if (cardData.post_excerpt) {
            const ex = document.createElement("div");
            ex.className = "pk-sales-meta";
            ex.textContent = cardData.post_excerpt;
            postWrap.appendChild(ex);
          }
          if (cardData.post_url && /^https?:\/\//i.test(cardData.post_url)) {
            const lnk = document.createElement("a");
            lnk.href = cardData.post_url;
            lnk.target = "_blank";
            lnk.rel = "noopener noreferrer";
            lnk.textContent = "Mở bài gốc ↗";
            lnk.style.fontSize = "11px";
            postWrap.appendChild(lnk);
          }
          const rules = Array.isArray(cardData.matched_rules) ? cardData.matched_rules : [];
          const rm = document.createElement("div");
          rm.className = "pk-sales-meta";
          rm.textContent = rules.length
            ? `Quy tắc khớp (DRY_RUN_DRAFT): SKU ${rules[0].sku} · Từ khóa: ${(rules[0].keywords || []).join(", ")}`
            : "Chưa có quy tắc mô phỏng cho bài gốc này.";
          postWrap.appendChild(rm);
          pkCommentOriginCard.appendChild(postWrap);
        }
      }

      if (pkVerifiedWarrantyList) {
        pkVerifiedWarrantyList.replaceChildren();
        const wRecs = Array.isArray(ctx.warranty_records) ? ctx.warranty_records : [];
        const careRecs = Array.isArray(ctx.post_purchase_care) ? ctx.post_purchase_care : [];
        if (!wRecs.length && !careRecs.length) {
          const empty = document.createElement("small");
          empty.style.color = "var(--muted)";
          empty.textContent = "Chưa có dữ liệu bảo hành đã xác minh cho khách này.";
          pkVerifiedWarrantyList.appendChild(empty);
        } else {
          for (const w of wRecs) {
            const row = document.createElement("div");
            row.className = "pk-sales-item";
            const head = document.createElement("strong");
            head.textContent = `Đơn đã xác minh ${w.order_code || w.record_id}${w.sku ? ` · ${w.sku}` : ""}`;
            const meta = document.createElement("div");
            meta.className = "pk-sales-meta";
            meta.textContent = `${w.warranty_policy_summary} · ${w.return_policy_summary}`;
            row.append(head, meta);
            pkVerifiedWarrantyList.appendChild(row);
          }
          for (const c of careRecs) {
            const row = document.createElement("div");
            row.className = "pk-sales-meta";
            row.textContent = `Lịch chăm sóc sau bán (${c.milestone_type}): ${c.status} · SKU ${c.sku || "—"}`;
            pkVerifiedWarrantyList.appendChild(row);
          }
        }
      }

      if (pkAppointmentsList) {
        pkAppointmentsList.replaceChildren();
        const appts = Array.isArray(ctx.appointments) ? ctx.appointments : [];
        if (!appts.length) {
          const empty = document.createElement("small");
          empty.style.color = "var(--muted)";
          empty.textContent = "Chưa có lịch hẹn nội bộ.";
          pkAppointmentsList.appendChild(empty);
        } else {
          for (const a of appts) {
            const card = document.createElement("article");
            card.className = "pk-sales-item";
            card.setAttribute("data-sales-appt-id", a.id);
            const head = document.createElement("div");
            head.className = "pk-sales-item-head";
            const t = document.createElement("strong");
            t.textContent = `${a.purpose_label || a.purpose} · ${a.location}`;
            const b = document.createElement("span");
            b.className = `badge ${a.status === "COMPLETED" ? "badge-ok" : a.status === "CANCELLED" ? "badge-neutral" : "badge-info"}`;
            b.textContent = a.status_label || a.status;
            head.append(t, b);
            const meta = document.createElement("div");
            meta.className = "pk-sales-meta";
            const at = Date.parse(a.scheduled_at);
            const when = Number.isFinite(at) ? appointmentTime(at) : "Giờ hẹn không hợp lệ";
            meta.textContent = `Giờ hẹn: ${when}${a.sku ? ` · SKU: ${a.sku}` : ""}${a.note ? ` · ${a.note}` : ""}`;
            card.append(head, meta);
            if (a.internal_only === true && a.status === "SCHEDULED" && Number.isFinite(at)) {
              const badge = document.createElement("strong");
              badge.dataset.apptDue = String(Math.floor(at / 1000));
              badge.style.color = "var(--danger-text, #b45309)";
              card.appendChild(badge);
              if (ctx.can_print_appointments === true && a.conversation_id === convId && a.account_id === ctx.account_id) {
                card.dataset.printVersion = String(a.version);
                const print = document.createElement("button");
                print.type = "button";
                print.className = "btn btn-sm";
                print.textContent = "In phiếu hẹn";
                print.addEventListener("click", () => printAppointment(convId, a, print));
                card.appendChild(print);
              }
              if (ctx.can_manage_appointments === true && a.conversation_id === convId && a.account_id === ctx.account_id) {
                const actions = document.createElement("div");
                for (const [status, label] of [["COMPLETED", "Hoàn tất"], ["CANCELLED", "Hủy lịch"]]) {
                  const btn = document.createElement("button");
                  btn.type = "button";
                  btn.className = "btn btn-sm";
                  btn.textContent = label;
                  btn.addEventListener("click", async () => {
                    if (convId !== selectedConvId || !card.isConnected) return;
                    if (status === "CANCELLED" && !window.confirm("Hủy lịch hẹn nội bộ này?")) return;
                    for (const action of actions.children) action.disabled = true;
                    const fd = new FormData();
                    fd.set("csrf_token", getSalesCsrf());
                    fd.set("status", status);
                    fd.set("expected_version", String(a.version));
                    fd.set("expected_account_id", a.account_id);
                    try {
                      const response = await fetch(`/api/chat/${encodeURIComponent(convId)}/appointments/${encodeURIComponent(a.id)}/status`, {
                        method: "POST", body: fd, headers: { Accept: "application/json" },
                      });
                      if (convId !== selectedConvId) return;
                      if (!response.ok) showToast("Không cập nhật được lịch. Đang tải lại trạng thái.");
                    } catch {
                      if (convId === selectedConvId) showToast("Mất kết nối. Kiểm tra lại trạng thái lịch hẹn.");
                    }
                    await loadSalesContextForConv(convId);
                  });
                  actions.appendChild(btn);
                }
                card.appendChild(actions);
              }
            }
            pkAppointmentsList.appendChild(card);
          }
          refreshAppointmentReminders();
        }
      }
    };

    const clearSalesContextDom = (bannerMsg, isError = false) => {
      appointmentScope += 1;
      lastRenderedSalesConvId = "";
      clearAiAutonomyDom();
      if (pkSalesStatusBanner) {
        pkSalesStatusBanner.replaceChildren();
        const sm = document.createElement("small");
        sm.textContent = bannerMsg || "Đang tải dữ liệu đơn nháp, bảo hành và lịch hẹn...";
        sm.style.color = isError ? "var(--danger-text, #f87171)" : "var(--muted)";
        pkSalesStatusBanner.appendChild(sm);
      }
      if (pkOrderDraftsList) {
        pkOrderDraftsList.replaceChildren();
        const empty = document.createElement("small");
        empty.style.color = "var(--muted)";
        empty.textContent = isError
          ? "Không thể tải đơn nháp cho hội thoại này."
          : "Đang tải đơn nháp cục bộ...";
        pkOrderDraftsList.appendChild(empty);
      }
      if (pkSerialResList) {
        pkSerialResList.replaceChildren();
        const empty = document.createElement("small");
        empty.style.color = "var(--muted)";
        empty.textContent = isError
          ? "Không thể tải danh sách giữ Serial."
          : "Đang tải phiếu giữ Serial...";
        pkSerialResList.appendChild(empty);
      }
      if (pkDepositRecList) {
        pkDepositRecList.replaceChildren();
        const empty = document.createElement("small");
        empty.style.color = "var(--muted)";
        empty.textContent = isError
          ? "Không thể tải đối soát cọc."
          : "Đang tải đối soát cọc VietQR...";
        pkDepositRecList.appendChild(empty);
      }
      if (pkShipmentsList) {
        pkShipmentsList.replaceChildren();
        const empty = document.createElement("small");
        empty.style.color = "var(--muted)";
        empty.textContent = isError
          ? "Không thể tải danh sách vận đơn."
          : "Đang tải vận đơn & COD...";
        pkShipmentsList.appendChild(empty);
      }
      if (pkCommentOriginBox && pkCommentOriginCard) {
        activeCommentOrigin = null;
        pkCommentOriginBox.hidden = true;
        pkCommentOriginCard.replaceChildren();
      }
      if (pkVerifiedWarrantyList) {
        pkVerifiedWarrantyList.replaceChildren();
        const empty = document.createElement("small");
        empty.style.color = "var(--muted)";
        empty.textContent = isError
          ? "Không thể tải dữ liệu bảo hành."
          : "Đang tải dữ liệu bảo hành đã xác minh...";
        pkVerifiedWarrantyList.appendChild(empty);
      }
      if (pkAppointmentsList) {
        pkAppointmentsList.replaceChildren();
        const empty = document.createElement("small");
        empty.style.color = "var(--muted)";
        empty.textContent = isError
          ? "Không thể tải lịch hẹn nội bộ."
          : "Đang tải lịch hẹn nội bộ...";
        pkAppointmentsList.appendChild(empty);
      }
    };

    const loadSalesContextForConv = async (convId) => {
      if (convId && convId !== selectedConvId) return;
      if (!convId) {
        activeSalesAccountId = "";
        clearSalesContextDom("Chọn một hội thoại để xem đơn nháp, bảo hành và lịch hẹn.");
        return;
      }
      salesContextGen += 1;
      const myGen = salesContextGen;
      if (convId !== lastRenderedSalesConvId) {
        activeSalesAccountId = "";
        clearSalesContextDom("Đang tải dữ liệu bán hàng của hội thoại hiện tại...");
      }
      try {
        const res = await fetch(`/api/chat/${encodeURIComponent(convId)}/sales-context`, {
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        if (myGen !== salesContextGen || convId !== selectedConvId) return;
        if (!res.ok) {
          const errMsg =
            res.status === 401 || res.status === 403
              ? "Không có quyền xem dữ liệu bán hàng của hội thoại này."
              : `Không thể tải dữ liệu bán hàng (HTTP ${res.status}).`;
          if (res.status === 401 || res.status === 403) {
            invalidateSalesContextAndAi(errMsg, true);
          } else {
            clearSalesContextDom(errMsg, true);
          }
          return;
        }
        const data = await res.json();
        if (myGen !== salesContextGen || convId !== selectedConvId) return;
        renderSalesContext(data, convId);
      } catch (_) {
        if (myGen !== salesContextGen || convId !== selectedConvId) return;
        clearSalesContextDom("Lỗi kết nối khi tải dữ liệu bán hàng của hội thoại.", true);
      }
    };

    if (pkSalesCatalogForm && pkSalesCatalogResults) {
      pkSalesCatalogForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const q = pkSalesCatalogQ ? pkSalesCatalogQ.value.trim() : "";
        const res = await fetch(`/api/chat/catalog/search?q=${encodeURIComponent(q)}&only_in_stock=true&limit=8`, {
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        const data = await res.json().catch(() => ({}));
        pkSalesCatalogResults.replaceChildren();
        if (data.catalog_stale) {
          const w = document.createElement("div");
          w.className = "pk-sales-warn";
          w.textContent = "Kho máy đang cũ (CATALOG_STALE). Không dùng báo giá cũ.";
          pkSalesCatalogResults.appendChild(w);
          return;
        }
        const items = Array.isArray(data.items) ? data.items : [];
        if (!items.length) {
          const empty = document.createElement("small");
          empty.style.color = "var(--muted)";
          empty.textContent = "Không tìm thấy máy CON_HANG khớp từ khóa.";
          pkSalesCatalogResults.appendChild(empty);
          return;
        }
        for (const it of items) {
          const card = document.createElement("article");
          card.className = "pk-sales-item";
          const head = document.createElement("div");
          head.className = "pk-sales-item-head";
          const title = document.createElement("strong");
          title.textContent = `${it.sku} · ${it.model_name}`;
          const price = document.createElement("span");
          price.className = "badge badge-ok";
          price.textContent = it.price_display || `${Number(it.price_vnd).toLocaleString("vi-VN")}đ`;
          head.append(title, price);

          const specs = document.createElement("div");
          specs.className = "pk-sales-meta";
          specs.textContent = `${it.specs_summary}${it.battery_test ? ` · Pin: ${it.battery_test}` : ""}${it.warranty_note ? ` · BH: ${it.warranty_note}` : ""}`;

          const actions = document.createElement("div");
          actions.className = "pk-sales-item-actions";
          const specLink = document.createElement("a");
          specLink.className = "btn btn-sm";
          specLink.href = it.spec_card_url || `/api/autosale/spec-card/${encodeURIComponent(it.sku)}?persona_id=sale_1`;
          specLink.target = "_blank";
          specLink.rel = "noopener noreferrer";
          specLink.textContent = "Xem Spec-Card";

          const useBtn = document.createElement("button");
          useBtn.type = "button";
          useBtn.className = "btn btn-primary btn-sm";
          useBtn.textContent = "Chọn lập đơn nháp";
          useBtn.addEventListener("click", () => {
            if (pkDraftSku) {
              let opt = Array.from(pkDraftSku.options).find((o) => o.value === it.sku);
              if (!opt) {
                opt = document.createElement("option");
                opt.value = it.sku;
                opt.textContent = `${it.sku} · ${it.model_name} (${it.price_display})`;
                pkDraftSku.appendChild(opt);
              }
              opt.setAttribute("data-price", String(it.price_vnd));
              opt.setAttribute("data-version", String(it.item_version || ""));
              pkDraftSku.value = it.sku;
              syncDraftSkuExpectedMeta();
            }
            const dealTab = $("#pk-tab-deal");
            if (dealTab) dealTab.click();
          });

          actions.append(specLink, useBtn);
          card.append(head, specs, actions);
          pkSalesCatalogResults.appendChild(card);
        }
      });
    }

    if (pkOrderDraftForm) {
      pkOrderDraftForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!selectedConvId) return;
        const targetConvId = selectedConvId;
        const fd = new FormData(pkOrderDraftForm);
        const accId = getSelectedConvAccountId(targetConvId);
        if (accId) fd.set("expected_account_id", accId);
        const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/order-drafts`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const body = await res.json().catch(() => ({}));
        if (targetConvId !== selectedConvId) return;
        if (res.ok) {
          showToast("Đã tạo đơn nháp cục bộ (chưa xác nhận).");
          await loadSalesContextForConv(targetConvId);
        } else {
          showToast(extractSalesErrMsg(body, "Không thể tạo đơn nháp."));
        }
      });
    }

    if (pkSerialResForm) {
      pkSerialResForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!selectedConvId) return;
        const targetConvId = selectedConvId;
        const fd = new FormData(pkSerialResForm);
        const accId = getSelectedConvAccountId(targetConvId);
        if (accId) fd.set("expected_account_id", accId);
        const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/serial-reservations`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const body = await res.json().catch(() => ({}));
        if (targetConvId !== selectedConvId) return;
        if (res.ok) {
          showToast("Đã giữ Serial tạm thời theo TTL.");
          await loadSalesContextForConv(targetConvId);
        } else {
          showToast(extractSalesErrMsg(body, "Không thể giữ Serial."));
        }
      });
    }

    if (pkShipmentForm) {
      pkShipmentForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!selectedConvId) return;
        const targetConvId = selectedConvId;
        const fd = new FormData(pkShipmentForm);
        const accId = getSelectedConvAccountId(targetConvId);
        if (accId) fd.set("expected_account_id", accId);
        const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/shipments`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const body = await res.json().catch(() => ({}));
        if (targetConvId !== selectedConvId) return;
        if (res.ok) {
          showToast("Đã tạo vận đơn & COD cục bộ.");
          await loadSalesContextForConv(targetConvId);
        } else {
          showToast(extractSalesErrMsg(body, "Không thể tạo vận đơn."));
        }
      });
    }

    if (pkCommentSimBtn) {
      pkCommentSimBtn.addEventListener("click", async () => {
        if (!selectedConvId || !activeCommentOrigin || !activeCommentOrigin.post_ref) {
          showToast("Không tìm thấy mã bài gốc để mô phỏng bình luận.");
          return;
        }
        const replyInput = $("#pk-reply-input") || $("#human-reply-input") || document.querySelector("textarea[name='text']");
        const sampleComment = (activeCommentOrigin.post_excerpt || "").slice(0, 200) || "cho xin gia";
        const fd = new FormData();
        fd.set("csrf_token", getSalesCsrf());
        fd.set("event_id", `sim_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`);
        fd.set("post_ref", activeCommentOrigin.post_ref);
        fd.set("comment_text", sampleComment);
        const res = await fetch(`/api/chat/${encodeURIComponent(selectedConvId)}/comment-draft-simulate`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const body = await res.json().catch(() => ({}));
        if (res.ok && body.simulation) {
          const sim = body.simulation;
          if (sim.proposed_action === "DRAFT_REPLY" && sim.draft_reply_text) {
            if (replyInput) {
              replyInput.value = sim.draft_reply_text;
              replyInput.focus();
            }
            showToast("Đã tạo nháp trả lời bình luận (chưa gửi).");
          } else {
            showToast(`Mô phỏng: ${sim.proposed_action} (không tự gửi).`);
          }
          await loadSalesContextForConv(selectedConvId);
        } else {
          showToast(extractSalesErrMsg(body, "Không thể mô phỏng bình luận."));
        }
      });
    }

    if (pkAppointmentForm) {
      pkAppointmentForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!selectedConvId) return;
        const targetConvId = selectedConvId;
        const fd = new FormData(pkAppointmentForm);
        const localTime = fd.get("scheduled_at");
        if (localTime) fd.set("scheduled_at", `${localTime}+07:00`);
        const accId = getSelectedConvAccountId(targetConvId);
        if (accId) fd.set("expected_account_id", accId);
        const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/appointments`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const body = await res.json().catch(() => ({}));
        if (targetConvId !== selectedConvId) return;
        if (res.ok) {
          showToast("Đã lưu lịch hẹn nội bộ (không gửi tin cho khách).");
          await loadSalesContextForConv(targetConvId);
        } else {
          showToast(extractSalesErrMsg(body, "Không thể lưu lịch hẹn nội bộ."));
        }
      });
    }

    const loadCrmExtrasForConv = async (convId) => {
      if (!convId) return;
      crmExtrasGen += 1;
      const myGen = crmExtrasGen;
      loadSalesContextForConv(convId);
      try {
        const res = await fetch(`/api/chat/${encodeURIComponent(convId)}/crm-extras?tab_id=${encodeURIComponent(pkTabId)}`, {
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        if (myGen !== crmExtrasGen || convId !== selectedConvId) return;
        if (!res.ok) {
          if (res.status === 401 || res.status === 403) {
            if (pk360Box) pk360Box.replaceChildren();
            renderSalesCoach(null);
            invalidateSalesContextAndAi("Không có quyền xem dữ liệu bán hàng của hội thoại này.", true);
          }
          return;
        }
        const data = await res.json();
        if (myGen !== crmExtrasGen || convId !== selectedConvId) return;
        if (pkNoteInput) pkNoteInput.disabled = false;
        const noteSubmit = pkNoteForm ? pkNoteForm.querySelector('button[type="submit"]') : null;
        if (noteSubmit) noteSubmit.disabled = false;
        const activeKeys = new Set((data.tags || []).map((t) => t.key));
        for (const tb of pkTagBtns) {
          tb.disabled = false;
          tb.classList.toggle("is-selected", activeKeys.has(tb.getAttribute("data-pk-toggle-tag") || ""));
        }
        if ($("#pk-sales-coach")) {
          fetch("/api/brain/sales/card/" + encodeURIComponent(convId), { cache: "no-store" })
            .then(r => r.ok ? r.json() : null)
            .catch(() => null)
            .then(result => {
              if (myGen === crmExtrasGen && convId === selectedConvId) renderSalesCoach(result?.card, convId, data.customer_360?.linked_conversations || []);
            });
        }
        renderNotesList(data.notes || []);
        renderCustomer360(data.customer_360 || null, convId);
        renderQaAndRetention(data.qa_summary || null, data.retention_care || []);
        renderCollisionBanner(data.other_viewers || []);
        renderCustomerProfileCard(data.customer_profile || null);
        if (data.ai_chat_settings && typeof data.ai_chat_settings === "object") {
          syncYieldSelectUi(data.ai_chat_settings.yield_minutes);
          syncWhoStatusUi(data.ai_chat_settings);
        } else {
          syncYieldSelectUi(null);
        }
        syncCommentModeBarUi(Boolean(data.is_fanpage_comment));
        if (pkHideCmtBtn) {
          pkHideCmtBtn.hidden = !data.is_fanpage_comment;
        }
      } catch (_) {
        /* ignore */
      }
    };

    const renderQaAndRetention = (qa, retList) => {
      if (!pkQaRetBox) return;
      pkQaRetBox.replaceChildren();
      if (qa && typeof qa.overall_score === "number") {
        const qaItem = document.createElement("div");
        qaItem.className = "pk-360-item";
        const topRow = document.createElement("div");
        topRow.className = "inline-row";
        topRow.style.justifyContent = "space-between";
        const badge = document.createElement("span");
        badge.className = `badge ${qa.overall_score >= 80 ? "badge-ok" : qa.overall_score >= 65 ? "badge-warn" : "badge-danger"}`;
        badge.textContent = `Điểm QA: ${qa.overall_score}/100`;
        const link = document.createElement("a");
        link.href = "/ai-hub?tab=qa";
        link.style.fontSize = "11px";
        link.textContent = "Chi tiết QA ↗";
        topRow.append(badge, link);
        const tipDiv = document.createElement("div");
        tipDiv.style.fontSize = "11.5px";
        tipDiv.style.color = "var(--muted)";
        tipDiv.textContent = qa.coaching_tip || "";
        qaItem.append(topRow, tipDiv);
        pkQaRetBox.appendChild(qaItem);
      }
      if (Array.isArray(retList) && retList.length > 0) {
        for (const r of retList) {
          const rBox = document.createElement("div");
          rBox.className = "pk-360-item";
          const st = document.createElement("strong");
          st.textContent = `${r.milestone_label} (${r.status})`;
          const dt = document.createElement("small");
          dt.style.color = "var(--muted)";
          dt.textContent = `Hẹn: ${r.due_at}`;
          rBox.append(st, dt);
          pkQaRetBox.appendChild(rBox);
        }
      }
      if (!pkQaRetBox.childNodes.length) {
        const sm = document.createElement("small");
        sm.style.color = "var(--muted)";
        sm.textContent = "Chưa có dữ liệu chấm điểm QA hoặc lịch chăm sóc sau bán.";
        pkQaRetBox.appendChild(sm);
      }
    };

    const renderNotesList = (notes) => {
      if (!pkNotesList) return;
      pkNotesList.replaceChildren();
      if (!notes.length) {
        const sm = document.createElement("small");
        sm.style.color = "var(--muted)";
        sm.textContent = "Chưa có ghi chú nội bộ.";
        pkNotesList.appendChild(sm);
        return;
      }
      for (const n of notes) {
        const box = document.createElement("div");
        box.className = "pk-note-item";
        const hd = document.createElement("div");
        hd.style.fontWeight = "700";
        hd.style.fontSize = "10.5px";
        hd.style.color = "var(--brand)";
        hd.textContent = `${n.author || "Sale"} · ${n.created_at || ""}`;
        const bd = document.createElement("div");
        bd.textContent = n.note_text || "";
        box.append(hd, bd);
        pkNotesList.appendChild(box);
      }
    };

    for (const tb of pkTagBtns) {
      tb.addEventListener("click", async () => {
        const targetConvId = selectedConvId;
        if (!targetConvId) return;
        const key = tb.getAttribute("data-pk-toggle-tag") || "";
        const fd = new FormData();
        fd.set("csrf_token", pkCsrf);
        fd.set("tag_key", key);
        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/tags/toggle`, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          if (!res.ok || targetConvId !== selectedConvId) return;
          const data = await res.json();
          if (targetConvId !== selectedConvId) return;
          if (data && data.ok) {
            const activeKeys = new Set((data.tags || []).map((t) => t.key));
            for (const b of pkTagBtns) {
              b.classList.toggle("is-selected", activeKeys.has(b.getAttribute("data-pk-toggle-tag") || ""));
            }
          }
        } catch (_) {
          /* ignore */
        }
      });
    }

    if (pkNoteForm && pkNoteInput) {
      pkNoteForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const targetConvId = selectedConvId;
        if (!targetConvId || isSavingNote) return;
        const rawNote = pkNoteInput.value;
        const txt = rawNote.trim();
        if (!txt) return;
        isSavingNote = true;
        const fd = new FormData();
        fd.set("csrf_token", pkCsrf);
        fd.set("note_text", txt);
        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/notes`, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          if (!res.ok || targetConvId !== selectedConvId) return;
          const data = await res.json();
          if (targetConvId !== selectedConvId) return;
          if (data && data.ok) {
            if (pkNoteInput.value === rawNote || pkNoteInput.value.trim() === txt) {
              pkNoteInput.value = "";
            }
            renderNotesList(data.notes || []);
            showToast("Đã lưu ghi chú nội bộ Sale!");
          }
        } catch (_) {
          /* ignore */
        } finally {
          isSavingNote = false;
        }
      });
    }

    for (const insBtn of $$("[data-insert-qr-body]")) {
      insBtn.addEventListener("click", () => {
        if (!pkReplyInput || !isConvReadyForSend(selectedConvId)) return;
        const expanded = interpolateQuickReply(insBtn.getAttribute("data-insert-qr-body") || "");
        pkReplyInput.value = expanded;
        saveCurrentDraft(selectedConvId);
        const qrDlg = $("#quick-reply-dialog");
        if (qrDlg && qrDlg.open) qrDlg.close();
        pkReplyInput.focus();
      });
    }

    for (const edBtn of $$("[data-edit-qr]")) {
      edBtn.addEventListener("click", () => {
        const scInp = $("#qr-shortcut-inp");
        const tiInp = $("#qr-title-inp");
        const caInp = $("#qr-cat-inp");
        const boInp = $("#qr-body-inp");
        if (scInp) scInp.value = edBtn.getAttribute("data-qr-shortcut") || "";
        if (tiInp) tiInp.value = edBtn.getAttribute("data-qr-title") || "";
        if (caInp) caInp.value = edBtn.getAttribute("data-qr-cat") || "CHINH_SACH";
        if (boInp) {
          boInp.value = edBtn.getAttribute("data-qr-body") || "";
          boInp.focus();
        }
      });
    }

    if (pkTriggerSlashBtn && pkReplyInput) {
      pkTriggerSlashBtn.addEventListener("click", () => {
        if (pkReplyInput.disabled || !isConvReadyForSend(selectedConvId)) return;
        if (!pkReplyInput.value.endsWith("/")) {
          pkReplyInput.value = (pkReplyInput.value ? pkReplyInput.value + " /" : "/");
        }
        saveCurrentDraft(selectedConvId);
        pkReplyInput.focus();
        querySlashSuggestions("");
      });
    }

    const bindConvSelectButtons = () => {
      for (const btn of $$("[data-select-conv]")) {
        btn.onclick = () => {
          const cid = btn.getAttribute("data-select-conv");
          if (cid) {
            activateConvItem(cid, { autoMarkRead: true });
            loadCrmExtrasForConv(cid);
          }
        };
      }
      for (const uBtn of $$("[data-mark-unread-conv]")) {
        uBtn.onclick = (e) => {
          e.stopPropagation();
          const cid = uBtn.getAttribute("data-mark-unread-conv");
          if (cid) markConvUnreadOnServer(cid);
        };
      }
    };
    bindConvSelectButtons();

    if (selectedConvId) {
      if (convDrafts.has(selectedConvId)) {
        restoreDraftForConv(selectedConvId);
      }
      activateConvItem(selectedConvId, { autoMarkRead: false });
      loadCrmExtrasForConv(selectedConvId);
    }

    const uploadAndAttachQuickImages = async (fileItems) => {
      if (loadedConvMeta?.ctdozlite_mode === "text" && !loadedConvMeta?.ctdozlite_v2) {
        return showToast("Bản ctdozlite v0.1.8 cũ chỉ gửi văn bản — hãy dùng CitiLap Desk v0.2.0.");
      }
      const targetConvId = selectedConvId;
      if (!isConvReadyForSend(targetConvId)) {
        showToast("Hội thoại chưa tải xong — chưa thể tải hoặc dán ảnh.");
        return;
      }
      const files = Array.from(fileItems || []).filter((f) => f && String(f.type || "").startsWith("image/"));
      if (!files.length) return;
      const room = Math.max(0, 4 - inboxAttachedMedia.size);
      if (room <= 0) {
        showToast("Tối đa 4 ảnh đính kèm mỗi lần gửi.");
        return;
      }
      const slice = files.slice(0, room);
      isUploadingQuickMedia = true;
      syncComposerControls();
      showToast(`Đang tải & nén ${slice.length} ảnh đính kèm...`);
      const fd = new FormData();
      fd.set("csrf_token", pkCsrf);
      fd.set("folder_id", "ALL");
      for (const f of slice) {
        fd.append("files", f, f.name || `paste_${Date.now()}.png`);
      }
      try {
        const res = await fetch("/api/media/upload", {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const data = await res.json();
        if (targetConvId !== selectedConvId) return;
        if (res.ok && data && data.ok && Array.isArray(data.uploaded)) {
          for (const up of data.uploaded) {
            window.__attachMediaToInbox(up);
          }
        } else {
          const err = (data && Array.isArray(data.errors) && data.errors[0]) || (data && data.detail) || "Ảnh không hợp lệ.";
          showToast(`Không thể tải ảnh: ${err}`);
        }
      } catch (_) {
        if (targetConvId === selectedConvId) {
          showToast("Lỗi kết nối khi tải ảnh đính kèm.");
        }
      } finally {
        isUploadingQuickMedia = false;
        syncComposerControls();
      }
    };

    if (pkQuickUploadImgBtn && pkInlineImageInp) {
      pkQuickUploadImgBtn.addEventListener("click", () => {
        if (!isConvReadyForSend(selectedConvId) || isUploadingQuickMedia) return;
        pkInlineImageInp.click();
      });
      pkInlineImageInp.addEventListener("change", () => {
        if (pkInlineImageInp.files && pkInlineImageInp.files.length > 0) {
          uploadAndAttachQuickImages(pkInlineImageInp.files);
          pkInlineImageInp.value = "";
        }
      });
    }

    const submitExtendedHumanReply = async ({
      overrideText = null,
      replyMode = "comment",
      learnReply = false,
      reason = "",
      draftInstruction = "",
      originalDraftText = "",
      clearComposerOnSuccess = false,
    } = {}) => {
      const targetConvId = selectedConvId;
      if (!targetConvId || !isConvReadyForSend(targetConvId)) return;
      if (sendingConvIds.has(targetConvId)) return;
      if (activeReplyTo && (activeReplyTo.invalid || !activeReplyTo.id || activeReplyTo.convId !== targetConvId)) {
        showToast(activeReplyTo.invalidReason || "Tin nhắn gốc không còn hợp lệ để trả lời — hãy hủy trích dẫn trước khi gửi tin thường.");
        return;
      }
      if (replyMode === "private_reply" && !privateTargetId) {
        showToast("Chọn lại Nhắn riêng trên bình luận cần trả lời.");
        return;
      }
      const rawText = overrideText !== null ? String(overrideText) : (pkReplyInput ? pkReplyInput.value : "");
      const text = rawText.trim();
      const mediaCsv = overrideText === null && pkMediaHidden ? pkMediaHidden.value.trim() : "";
      const submittedMediaIds = mediaCsv ? mediaCsv.split(",").map((s) => s.trim()).filter(Boolean) : [];
      if (!text && !mediaCsv) return;
      sendingConvIds.add(targetConvId);
      syncComposerControls();
      const fd = new FormData();
      fd.set("csrf_token", pkCsrf);
      fd.set("reply_text", text);
      fd.set("media_asset_ids_csv", mediaCsv);
      attachReplyVersions(fd, targetConvId);
      fd.set("reply_mode", replyMode || "comment");
      if (replyMode === "private_reply") fd.set("private_target_id", privateTargetId);
      const submittedSelection = activeReplyTo?.selection;
      if (activeReplyTo) fd.set("reply_to_id", activeReplyTo.id);
      if (learnReply) fd.set("learn_reply", "true");
      if (learnReply && reason) fd.set("edit_reason", reason);
      if (draftInstruction) fd.set("draft_instruction", draftInstruction);
      if (originalDraftText) fd.set("original_draft_text", originalDraftText);
      const opSaleName = getOperatorSaleName();
      if (opSaleName) fd.set("sender_name", opSaleName);
      try {
        const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/human-reply`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        if (res.status === 409) {
          await refreshConflictingReply(targetConvId);
          return;
        }
        let data = null;
        let jsonParseFailed = false;
        if (res && typeof res.json === "function") {
          try {
            data = await res.json();
          } catch (_) {
            jsonParseFailed = true;
          }
        } else {
          jsonParseFailed = true;
        }
        const validPayload = Boolean(
          res && res.ok && !jsonParseFailed && data && typeof data === "object" && data.ok === true
        );
        const allowedStatuses = new Set(["sent", "queued", "sending", "blocked", "failed", "uncertain", "recorded_only", "ignored"]);
        const rawDeliveryStatus = validPayload && typeof data.delivery_status === "string"
          ? data.delivery_status.trim()
          : "";
        const st = allowedStatuses.has(rawDeliveryStatus) ? rawDeliveryStatus : "";
        if (validPayload && st) {
          const detail = data.dispatch_detail || data.error || "";
          const shouldClearSubmittedDraft = st !== "failed" && st !== "blocked";
          if (shouldClearSubmittedDraft) {
            if (clearComposerOnSuccess && pkReplyInput) {
              pruneSentDraftForConv(targetConvId, rawText, text, submittedMediaIds);
              if (selectedConvId === targetConvId) {
                if (pkReplyInput.value === rawText || pkReplyInput.value.trim() === text) pkReplyInput.value = "";
                for (const mid of submittedMediaIds) inboxAttachedMedia.delete(mid);
                syncInboxMediaTray();
                closeSlashMenu();
                if (submittedSelection && submittedSelection === activeReplyTo?.selection) clearReplyToPreview();
                saveCurrentDraft(targetConvId);
              }
            }
            if (selectedConvId === targetConvId) {
              clearAiDraftBanner();
              await loadSelectedConversation(targetConvId, true);
            }
          }
          if (st === "sent") {
            const learnNote = data.learned === true || data.learned?.learned ? " · Đã lưu mẫu tư vấn" : "";
            showToast(
              replyMode === "private_reply"
                ? `Đã gửi tin nhắn riêng 1-1 từ bình luận Fanpage${learnNote}!`
                : `Đã gửi tin nhắn tới kênh khách${learnNote}.`
            );
          } else if (st === "sending") {
            showToast("Đang gửi, chờ kênh xác nhận. Không gửi lại.");
          } else if (st === "failed") {
            showToast(`Gửi tin nhắn thất bại${detail ? `: ${detail}` : ""} — giữ nguyên bản nháp.`);
          } else if (st === "blocked") {
            showToast(`Tin nhắn đang bị chặn gửi${detail ? ` (${detail})` : ""} — chưa gửi tới khách, giữ nguyên bản nháp.`);
          } else if (st === "uncertain") {
            showToast(`Chưa rõ kết quả gửi (UNCERTAIN${detail ? `: ${detail}` : ""}) — kiểm tra trên kênh gốc trước khi gửi lại.`);
          } else if (st === "recorded_only") {
            showToast("Đã lưu tin nhắn trên Bridge (chưa có xác nhận gửi trực tiếp tới kênh khách).");
          } else if (st === "ignored") {
            showToast("Tin nhắn trùng hoặc bị bỏ qua.");
          } else {
            showToast("Đã đưa tin nhắn vào hàng đợi gửi (chưa xác nhận đã tới khách).");
          }
        } else if (res && res.ok) {
          showToast("Phản hồi máy chủ chưa xác nhận được trạng thái gửi — giữ nguyên bản nháp, vui lòng kiểm tra trước khi gửi lại.");
        } else {
          const errMsg = (data && typeof data === "object" && (data.detail || data.error)) || "";
          handleReplyFailure(res?.status, targetConvId, submittedSelection, errMsg);
          showToast(errMsg ? `Gửi tin nhắn chưa thành công: ${errMsg}` : "Gửi tin nhắn chưa thành công — vui lòng thử lại.");
        }
      } catch (_) {
        showToast("Lỗi mạng khi gửi tin nhắn.");
      } finally {
        sendingConvIds.delete(targetConvId);
        syncComposerControls();
      }
    };

    if (pkAiDraftSendBtn) {
      pkAiDraftSendBtn.addEventListener("click", () => {
        if (!pkReplyInput || !pkReplyForm || !pkAiDraftTextEl || !pkAiDraftBanner) return;
        if (pkAiDraftBanner.getAttribute("data-conv-id") !== selectedConvId) return;
        if (!isConvReadyForSend(selectedConvId) || sendingConvIds.has(selectedConvId)) return;
        const txt = (pkAiDraftEditor ? pkAiDraftEditor.value : (pkAiDraftTextEl.textContent || "")).trim();
        if (!txt) return;
        const wantLearn = Boolean(
          pkAiDraftLearnChk
          && pkAiDraftLearnWrap
          && !pkAiDraftLearnWrap.hidden
          && pkAiDraftLearnChk.checked
        );
        if (wantLearn || commentReplyMode === "private_reply") {
          submitExtendedHumanReply({
            overrideText: txt,
            replyMode: commentReplyMode,
            learnReply: wantLearn,
            reason: editReason?.value,
            draftInstruction: currentDraftInstruction,
            originalDraftText: currentOriginalDraftText,
            clearComposerOnSuccess: false,
          });
          return;
        }
        pkReplyInput.value = txt;
        saveCurrentDraft(selectedConvId);
        clearAiDraftBanner();
        pkReplyForm.requestSubmit();
      });
    }

    if (pkReplyInput && pkReplyForm) {
      pkReplyInput.addEventListener("paste", (e) => {
        const cd = e.clipboardData;
        if (!cd) return;
        const imgFiles = [];
        if (cd.items) {
          for (const item of Array.from(cd.items)) {
            if (item && item.kind === "file" && String(item.type || "").startsWith("image/")) {
              const f = item.getAsFile();
              if (f) imgFiles.push(f);
            }
          }
        }
        if (imgFiles.length > 0) {
          e.preventDefault();
          uploadAndAttachQuickImages(imgFiles);
          return;
        }
        const pastedText = typeof cd.getData === "function" ? cd.getData("text/plain") : "";
        if (pastedText && (pkReplyInput.value.length + pastedText.length) > MAX_DRAFT_TEXT_CHARS) {
          e.preventDefault();
          const remain = Math.max(0, MAX_DRAFT_TEXT_CHARS - pkReplyInput.value.length);
          if (remain > 0) {
            pkReplyInput.value += pastedText.slice(0, remain);
            saveCurrentDraft(selectedConvId);
          }
          showToast(`Nội dung dán vượt giới hạn ${MAX_DRAFT_TEXT_CHARS} ký tự — đã cắt bớt an toàn.`);
        }
      });

      pkReplyForm.addEventListener("dragover", (e) => {
        if (e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files")) {
          e.preventDefault();
          pkReplyForm.classList.add("is-dragover");
        }
      });
      pkReplyForm.addEventListener("dragleave", () => {
        pkReplyForm.classList.remove("is-dragover");
      });
      pkReplyForm.addEventListener("drop", (e) => {
        pkReplyForm.classList.remove("is-dragover");
        if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length > 0) {
          const imgs = Array.from(e.dataTransfer.files).filter((f) => String(f.type || "").startsWith("image/"));
          if (imgs.length > 0) {
            e.preventDefault();
            uploadAndAttachQuickImages(imgs);
          }
        }
      });

      pkReplyInput.addEventListener("input", () => {
        saveCurrentDraft(selectedConvId);
        const nowMs = Date.now();
        if (nowMs - lastTypingHeartbeatAt > 3500) {
          lastTypingHeartbeatAt = nowMs;
          sendPresenceHeartbeat(Boolean(pkReplyInput.value.trim()));
        }
        const val = pkReplyInput.value;
        const m = val.match(/(?:^|\s)\/([^\n]*)$/);
        if (m) {
          querySlashSuggestions(m[1]);
        } else {
          closeSlashMenu();
        }
      });

      pkReplyInput.addEventListener("compositionstart", () => {
        isComposerComposing = true;
      });
      pkReplyInput.addEventListener("compositionend", () => {
        isComposerComposing = false;
      });

      pkReplyInput.addEventListener("keydown", (e) => {
        if (e.isComposing || isComposerComposing || e.keyCode === 229) return;
        if (pkSlashMenu && !pkSlashMenu.hidden && slashCandidates.length > 0) {
          if (e.key === "ArrowDown") {
            e.preventDefault();
            slashHighlightIdx = (slashHighlightIdx + 1) % slashCandidates.length;
            renderSlashMenu();
            return;
          }
          if (e.key === "ArrowUp") {
            e.preventDefault();
            slashHighlightIdx = (slashHighlightIdx - 1 + slashCandidates.length) % slashCandidates.length;
            renderSlashMenu();
            return;
          }
          if (e.key === "Enter" || e.key === "Tab") {
            e.preventDefault();
            applySlashCandidate(slashCandidates[slashHighlightIdx]);
            return;
          }
          if (e.key === "Escape") {
            e.preventDefault();
            closeSlashMenu();
            return;
          }
        }
        if (e.key === "Enter" && !e.shiftKey) {
          if (safeEnter?.checked && !e.ctrlKey && !e.metaKey) return;
          e.preventDefault();
          if (e.repeat) return;
          pkReplyForm.requestSubmit();
        }
      });

      pkReplyForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (commentReplyMode === "private_reply") {
          return submitExtendedHumanReply({ replyMode: "private_reply", clearComposerOnSuccess: true });
        }
        const targetConvId = selectedConvId;
        if (!targetConvId || !pkReplyInput) return;
        if (!isConvReadyForSend(targetConvId)) return;
        if (sendingConvIds.has(targetConvId)) return;
        if (activeReplyTo && (activeReplyTo.invalid || !activeReplyTo.id || activeReplyTo.convId !== targetConvId)) {
          showToast(activeReplyTo.invalidReason || "Tin nhắn gốc không còn hợp lệ để trả lời — hãy hủy trích dẫn trước khi gửi tin thường.");
          return;
        }
        const submittedRawText = pkReplyInput.value;
        const text = submittedRawText.trim();
        const mediaCsv = pkMediaHidden ? pkMediaHidden.value.trim() : "";
        const submittedMediaIds = mediaCsv
          ? mediaCsv.split(",").map((s) => s.trim()).filter(Boolean)
          : [];
        if (!text && !mediaCsv) return;
        sendingConvIds.add(targetConvId);
        syncComposerControls();
        const fd = new FormData();
        fd.set("csrf_token", pkCsrf);
        fd.set("reply_text", text);
        fd.set("media_asset_ids_csv", mediaCsv);
        attachReplyVersions(fd, targetConvId);
        const submittedSelection = activeReplyTo?.selection;
        if (activeReplyTo) fd.set("reply_to_id", activeReplyTo.id);
        const opSaleName = getOperatorSaleName();
        if (opSaleName) fd.set("sender_name", opSaleName);
        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/human-reply`, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          if (res.status === 409) {
            await refreshConflictingReply(targetConvId);
            return;
          }
          let data = null;
          let jsonParseFailed = false;
          if (res && typeof res.json === "function") {
            try {
              data = await res.json();
            } catch (_) {
              jsonParseFailed = true;
            }
          } else {
            jsonParseFailed = true;
          }
          const validPayload = Boolean(
            res && res.ok && !jsonParseFailed && data && typeof data === "object" && data.ok === true
          );
          const allowedStatuses = new Set(["sent", "queued", "sending", "blocked", "failed", "uncertain", "recorded_only", "ignored"]);
          const rawDeliveryStatus = validPayload && typeof data.delivery_status === "string"
            ? data.delivery_status.trim()
            : "";
          const deliveryStatus = allowedStatuses.has(rawDeliveryStatus) ? rawDeliveryStatus : "";
          if (validPayload && deliveryStatus) {
            const dispatchDetail = (data.dispatch_detail || data.error || "");
            const shouldClearSubmittedDraft = deliveryStatus !== "failed" && deliveryStatus !== "blocked";
            if (shouldClearSubmittedDraft) {
              pruneSentDraftForConv(targetConvId, submittedRawText, text, submittedMediaIds);
              if (selectedConvId === targetConvId) {
                if (pkReplyInput.value === submittedRawText || pkReplyInput.value.trim() === text) {
                  pkReplyInput.value = "";
                }
                for (const mid of submittedMediaIds) {
                  inboxAttachedMedia.delete(mid);
                }
                syncInboxMediaTray();
                closeSlashMenu();
                if (submittedSelection && submittedSelection === activeReplyTo?.selection) clearReplyToPreview();
                clearAiDraftBanner();
                saveCurrentDraft(targetConvId);
              }
            }
            if (selectedConvId === targetConvId) {
              await loadSelectedConversation(targetConvId, true);
            }
            if (deliveryStatus === "sent") {
              const cwNote = data.chatwoot_synced === false ? " (chưa đồng bộ Chatwoot)" : "";
              showToast(`Đã gửi tin nhắn tới kênh khách${cwNote}.`);
            } else if (deliveryStatus === "sending") {
              showToast("Đang gửi, chờ kênh xác nhận. Không gửi lại.");
            } else if (deliveryStatus === "uncertain") {
              showToast(`Chưa rõ kết quả gửi (UNCERTAIN${dispatchDetail ? `: ${dispatchDetail}` : ""}) — kiểm tra trên kênh gốc trước khi gửi lại.`);
            } else if (deliveryStatus === "blocked") {
              showToast(`Tin nhắn đang bị chặn gửi${dispatchDetail ? ` (${dispatchDetail})` : ""} — chưa gửi tới khách.`);
            } else if (deliveryStatus === "failed") {
              showToast(`Gửi tin nhắn tới kênh khách thất bại${dispatchDetail ? `: ${dispatchDetail}` : ""} — giữ nguyên bản nháp.`);
            } else if (deliveryStatus === "recorded_only") {
              showToast("Đã lưu tin nhắn trên Bridge (chưa có xác nhận gửi trực tiếp tới kênh khách).");
            } else if (deliveryStatus === "ignored") {
              showToast("Tin nhắn trùng hoặc bị bỏ qua.");
            } else {
              showToast("Đã đưa tin nhắn vào hàng đợi gửi (chưa xác nhận đã tới khách).");
            }
          } else if (res && res.ok) {
            showToast("Phản hồi máy chủ chưa xác nhận được trạng thái gửi — giữ nguyên bản nháp, vui lòng kiểm tra trước khi gửi lại.");
          } else {
            const errMsg = (data && typeof data === "object" && (data.detail || data.error)) || "";
            handleReplyFailure(res?.status, targetConvId, submittedSelection, errMsg);
            showToast(errMsg ? `Gửi tin nhắn chưa thành công: ${errMsg}` : "Gửi tin nhắn chưa thành công — vui lòng thử lại.");
          }
        } catch (_) {
          showToast("Lỗi mạng khi gửi tin nhắn.");
        } finally {
          sendingConvIds.delete(targetConvId);
          syncComposerControls();
          if (selectedConvId === targetConvId && pkReplyInput && !pkReplyInput.disabled) {
            pkReplyInput.focus();
          }
        }
      });
    }

    if (pkSuggestBtn) {
      pkSuggestBtn.addEventListener("click", async () => {
        const targetConvId = selectedConvId;
        if (!targetConvId || !pkReplyInput) return;
        if (!isConvReadyForSend(targetConvId)) return;
        if (aiSuggestInFlightConv === targetConvId) return;
        aiSuggestGen += 1;
        const myGen = aiSuggestGen;
        aiSuggestInFlightConv = targetConvId;
        renderAiActivityBar({
          phase: "drafting",
          level: "working",
          label: "AI đang suy nghĩ & soạn nội dung...",
        });
        syncComposerControls();
        const fd = new FormData();
        fd.set("csrf_token", pkCsrf);
        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/ai-suggest`, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          let data = null;
          if (res && typeof res.json === "function") {
            try {
              data = await res.json();
            } catch (_) {
              data = null;
            }
          }
          if (myGen !== aiSuggestGen || targetConvId !== selectedConvId) return;
          if (data && data.conversation_id && data.conversation_id !== selectedConvId) return;
          if (res && res.ok && data?.ok && data.decision === "wait") {
            renderAiDraftBanner(targetConvId, "");
            renderAiActivityBar(null);
            showToast(["AI chọn chờ", data.reason, data.sale_request].filter(Boolean).join(" · "));
          } else if (res && res.ok && data && data.ok && data.draft_text) {
            renderAiActivityBar(null);
            pkReplyInput.value = data.draft_text;
            saveCurrentDraft(targetConvId);
            pkReplyInput.focus();
            showToast(["Đã điền gợi ý AI. Kiểm tra rồi nhấn Enter để gửi.", data.sale_request].filter(Boolean).join(" · "));
          } else {
            const errMsg = (data && data.error) || "AI chưa thể tạo gợi ý cho hội thoại này.";
            renderAiActivityBar({ phase: "blocked", level: "error", label: errMsg, detail: errMsg });
            showToast(errMsg);
          }
        } catch (_) {
          if (myGen === aiSuggestGen && targetConvId === selectedConvId) {
            showToast("Không thể kết nối AI Gợi ý.");
          }
        } finally {
          if (myGen === aiSuggestGen) {
            aiSuggestInFlightConv = "";
            syncComposerControls();
          }
        }
      });
    }

    const runGuidedAiDraft = async ({ explicitInstruction = null, clearComposerInstruction = false } = {}) => {
      const targetConvId = selectedConvId;
      if (!targetConvId || !isConvReadyForSend(targetConvId)) return;
      if (aiSuggestInFlightConv === targetConvId) return;
      const rawInst = explicitInstruction !== null
        ? String(explicitInstruction)
        : (pkReplyInput ? pkReplyInput.value.trim() : "");
      aiSuggestGen += 1;
      const myGen = aiSuggestGen;
      aiSuggestInFlightConv = targetConvId;
      const workingLabel = rawInst
        ? `AI đang soạn theo ý "${rawInst.slice(0, 60)}" & kiểm giá chuẩn kho...`
        : "AI đang đọc hồ sơ khách & kiểm giá chuẩn kho...";
      if (pkAiWorkingText) {
        pkAiWorkingText.textContent = workingLabel;
      }
      renderAiActivityBar({
        phase: "drafting",
        level: "working",
        label: workingLabel,
      });
      syncComposerControls();
      const fd = new FormData();
      fd.set("csrf_token", pkCsrf);
      fd.set("persist_draft", "true");
      if (rawInst) fd.set("instruction", rawInst);
      try {
        const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/ai-suggest`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        let data = null;
        if (res && typeof res.json === "function") {
          try {
            data = await res.json();
          } catch (_) {
            data = null;
          }
        }
        if (myGen !== aiSuggestGen || targetConvId !== selectedConvId) return;
        if (data && data.conversation_id && data.conversation_id !== selectedConvId) return;
        if (res && res.ok && data?.ok && data.decision === "wait") {
          renderAiDraftBanner(targetConvId, "");
          renderAiActivityBar(null);
          showToast(["AI chọn chờ", data.reason, data.sale_request].filter(Boolean).join(" · "));
        } else if (res && res.ok && data && data.ok && data.draft_text) {
          renderAiActivityBar(null);
          dismissedDraftSig = "";
          renderAiDraftBanner(targetConvId, data.draft_text, {
            instruction: rawInst,
            forceEditor: true,
          });
          showGrade(data.quality, data.draft_text.trim());
          if (clearComposerInstruction && rawInst && pkReplyInput && pkReplyInput.value.trim() === rawInst) {
            pkReplyInput.value = "";
            saveCurrentDraft(targetConvId);
          }
          if (pkAiDraftEditor) pkAiDraftEditor.focus();
          showToast(["Đã soạn nháp. Kiểm tra trước khi gửi.", data.sale_request].filter(Boolean).join(" · "));
        } else {
          const errMsg = (data && data.error) || "A.I. chưa thể soạn nháp cho hội thoại này.";
          renderAiActivityBar({ phase: "blocked", level: "error", label: errMsg, detail: errMsg });
          showToast(errMsg);
        }
        loadCrmExtrasForConv(targetConvId);
      } catch (_) {
        if (myGen === aiSuggestGen && targetConvId === selectedConvId) {
          showToast("Không thể kết nối A.I. soạn nháp.");
        }
      } finally {
        if (myGen === aiSuggestGen) {
          aiSuggestInFlightConv = "";
          syncComposerControls();
        }
      }
    };

    if (pkExpandProfileBtn && pkRoot) {
      pkExpandProfileBtn.addEventListener("click", () => {
        const isWide = pkRoot.classList.toggle("is-profile-wide");
        pkExpandProfileBtn.textContent = isWide ? "⤡ Thu gọn" : "⤢ Mở rộng";
      });
    }

    if (pkInlineAiDraftBtn) {
      pkInlineAiDraftBtn.addEventListener("click", () => {
        runGuidedAiDraft({ clearComposerInstruction: true });
      });
    }

    if (pkAiDraftRedoBtn) {
      pkAiDraftRedoBtn.addEventListener("click", () => {
        runGuidedAiDraft({
          explicitInstruction: currentDraftInstruction || "",
          clearComposerInstruction: false,
        });
      });
    }

    if (pkYieldSelect) {
      pkYieldSelect.addEventListener("change", async () => {
        const targetConvId = selectedConvId;
        if (!targetConvId) return;
        const fd = new FormData();
        fd.set("csrf_token", pkCsrf);
        fd.set("yield_minutes", pkYieldSelect.value);
        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/yield-policy`, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          const data = await res.json();
          if (targetConvId !== selectedConvId) return;
          if (res.ok && data && data.ok) {
            syncWhoStatusUi(data);
            showToast("Đã cập nhật quy tắc A.I. nhường khi Sale nhắn tay!");
          } else {
            showToast((data && (data.detail || data.error)) || "Không thể lưu quy tắc A.I. nhường.");
          }
        } catch (_) {
          if (targetConvId === selectedConvId) {
            showToast("Lỗi mạng khi lưu quy tắc A.I. nhường.");
          }
        }
      });
    }

    const updateCustomerProfileAction = async (actionType) => {
      const targetConvId = selectedConvId;
      if (!targetConvId || !pkCustProfileInput) return;
      if (pkCustProfileSaveBtn) pkCustProfileSaveBtn.disabled = true;
      if (pkCustProfileRefreshBtn) pkCustProfileRefreshBtn.disabled = true;
      const fd = new FormData();
      fd.set("csrf_token", pkCsrf);
      fd.set("action", actionType);
      fd.set("profile_text", pkCustProfileInput.value || "");
      if (loadedCustProfileVersion !== null) {
        fd.set("expected_version", String(loadedCustProfileVersion));
      }
      try {
        const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/customer-profile`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const data = await res.json();
        if (targetConvId !== selectedConvId) return;
        if (res.ok && data && data.ok) {
          if (data.conflict && data.customer_profile) {
            renderCustomerProfileCard(data.customer_profile);
            showToast("Hồ sơ vừa được A.I. cập nhật mới — đã tải bản mới nhất, vui lòng kiểm tra lại.");
          } else {
            if (data.customer_profile) {
              pkCustProfileInput.blur();
              renderCustomerProfileCard(data.customer_profile);
            }
            if (actionType === "save") {
              aiSuggestGen += 1;
              aiSuggestInFlightConv = null;
              clearAiDraftBanner();
              syncComposerControls();
              loadCrmExtrasForConv(targetConvId);
            }
            showToast(
              actionType === "refresh"
                ? "Đã tóm tắt lại hồ sơ khách từ lịch sử tin nhắn!"
                : "Đã lưu hồ sơ khách hàng cho A.I. ghi nhớ!"
            );
          }
        } else {
          showToast((data && (data.detail || data.error)) || "Không thể cập nhật hồ sơ khách hàng.");
        }
      } catch (_) {
        if (targetConvId === selectedConvId) {
          showToast("Lỗi kết nối khi cập nhật hồ sơ khách hàng.");
        }
      } finally {
        if (targetConvId === selectedConvId) {
          if (pkCustProfileSaveBtn) pkCustProfileSaveBtn.disabled = false;
          if (pkCustProfileRefreshBtn) pkCustProfileRefreshBtn.disabled = false;
        }
      }
    };

    if (pkCustProfileSaveBtn) {
      pkCustProfileSaveBtn.addEventListener("click", () => updateCustomerProfileAction("save"));
    }
    if (pkCustProfileRefreshBtn) {
      pkCustProfileRefreshBtn.addEventListener("click", () => updateCustomerProfileAction("refresh"));
    }

    if (pkSyncNowBtn) {
      pkSyncNowBtn.addEventListener("click", async () => {
        pkSyncNowBtn.disabled = true;
        const origLabel = pkSyncNowBtn.textContent;
        pkSyncNowBtn.textContent = "↻ Đang đồng bộ...";
        const fd = new FormData();
        fd.set("csrf_token", pkCsrf);
        try {
          const res = await fetch("/api/inbox/sync-now", {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          const data = await res.json();
          await pollInboxRealtime();
          if (res.ok && data && data.ok) {
            showToast(
              `Đã đồng bộ đa kênh (Meta: +${data.meta_imported || 0} · Pancake: +${data.pancake_imported || 0} · Zalo: +${data.zalo_imported || 0})!`
            );
          } else {
            showToast(data?.errors?.length
              ? "Chưa đồng bộ đủ · " + data.errors.join(", ")
              : "Không đồng bộ được. Kiểm tra kết nối.");
          }
        } catch (_) {
          showToast("Lỗi kết nối khi đồng bộ đa kênh.");
        } finally {
          pkSyncNowBtn.disabled = false;
          pkSyncNowBtn.textContent = origLabel;
        }
      });
    }

    for (const hBtn of handoffBtns) {
      hBtn.addEventListener("click", async () => {
        const targetConvId = selectedConvId;
        if (!isConvReadyForSend(targetConvId) || displayedHandoffVersion === null) return;
        const nextState = hBtn.getAttribute("data-pk-set-handoff") || "HUMAN_ACTIVE";
        handoffReqGen += 1;
        const myGen = handoffReqGen;
        const fd = new FormData();
        fd.set("csrf_token", pkCsrf);
        fd.set("handoff_state", nextState);
        fd.set("expected_handoff_version", String(displayedHandoffVersion));
        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/set-handoff`, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          let data = null;
          if (res && typeof res.json === "function") {
            try {
              data = await res.json();
            } catch (_) {
              data = null;
            }
          }
          if (myGen !== handoffReqGen || targetConvId !== selectedConvId) return;
          if (data && data.conversation_id && data.conversation_id !== selectedConvId) return;
          if (res.status === 409 || (res.ok && data?.ok && data.handoff_version < displayedHandoffVersion)) {
            showToast("Quyền trả lời đã thay đổi. Đang tải lại chế độ hiện tại.");
            loadSelectedConversation(targetConvId, false);
            return;
          }
          if (res && res.ok && data && data.ok) {
            syncHandoffButtonsUi(data.handoff_state, data.handoff_version);
            if (data.ai_draft_text) {
              renderAiDraftBanner(targetConvId, data.ai_draft_text, { forceEditor: true });
              showToast("Đã chuyển sang AI nháp & tự động soạn sẵn gợi ý trả lời!");
            } else if (data.ai_error) {
              clearAiDraftBanner();
              showToast(`Đã chuyển chế độ ${data.handoff_state} nhưng AI chưa soạn được: ${data.ai_error}`);
            } else if (data.ai_action === "AI_AUTO_TASK_QUEUED") {
              showToast("Đã bật AI tự động — đã xếp hàng xử lý tin nhắn khách!");
            } else {
              clearAiDraftBanner();
              showToast(`Đã chuyển hội thoại sang chế độ ${data.handoff_state}.`);
            }
            loadSelectedConversation(targetConvId, false);
            loadSalesContextForConv(targetConvId);
          } else {
            showToast((data && (data.detail || data.error)) || "Không thể cập nhật trạng thái trực hội thoại.");
          }
        } catch (_) {
          if (myGen === handoffReqGen && targetConvId === selectedConvId) {
            showToast("Lỗi kết nối khi đổi trạng thái trực hội thoại.");
          }
        }
      });
    }

    if (pkOutcomeForm) {
      pkOutcomeForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const targetConvId = selectedConvId;
        if (!targetConvId) return;
        const fd = new FormData(pkOutcomeForm);
        fd.set("csrf_token", pkCsrf);
        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/outcome-form`, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          if (res.ok && targetConvId === selectedConvId) {
            showToast("Đã lưu trạng thái đơn hàng!");
          }
        } catch (_) {
          /* ignore */
        }
      });
    }

    const applyWhoClassesToRow = (row, whoKey) => {
      const cleanWho = ["you", "ai", "owner", "log"].includes(whoKey) ? whoKey : "log";
      for (const k of ["you", "ai", "owner", "log"]) {
        row.classList.toggle(`is-who-${k}`, k === cleanWho);
      }
      row.setAttribute("data-conv-who", cleanWho);
    };

    const createConvRowElement = (it) => {
      const row = document.createElement("div");
      row.setAttribute("role", "listitem");
      row.className = "pk-conv-item";
      applyWhoClassesToRow(row, it.who || "log");
      row.setAttribute("data-pk-conv-item", it.id);
      row.setAttribute("data-conv-name", it.customer_name || it.external_thread_id || it.id);
      row.setAttribute("data-conv-channel", it.channel_short || "");
      row.setAttribute("data-conv-peer-kind", it.peer_kind || "PERSON");
      row.setAttribute("data-conv-account", it.account_name || it.account_id || "");
      row.setAttribute("data-conv-account-id", it.account_id || "");
      row.setAttribute("data-conv-handoff", it.handoff_state || "");
      row.setAttribute("data-conv-handoff-version", it.handoff_version != null ? String(it.handoff_version) : "");
      row.setAttribute("data-conv-who-label", it.who_label || "");
      row.setAttribute("data-conv-who-sentence", it.who_sentence || "");
      row.setAttribute("data-conv-outcome", it.lead_outcome || "QUALIFIED");
      row.setAttribute("data-conv-order", it.order_code || "");
      row.setAttribute("data-conv-source", it.source_tag || "trực tiếp");
      row.setAttribute("data-conv-cw-url", it.chatwoot_thread_url || "");
      row.setAttribute("data-conv-cw-id", it.chatwoot_conversation_id ? String(it.chatwoot_conversation_id) : "");

      const selBtn = document.createElement("button");
      selBtn.type = "button";
      selBtn.className = "pk-conv-select-btn";
      selBtn.setAttribute("data-select-conv", it.id);

      const avatar = document.createElement("div");
      avatar.className = "pk-avatar";
      avatar.setAttribute("aria-hidden", "true");
      avatar.textContent = String(it.customer_name || it.external_thread_id || "K").slice(0, 1).toUpperCase();

      const body = document.createElement("div");
      body.className = "pk-conv-body";

      const top = document.createElement("div");
      top.className = "pk-conv-top";
      const nameEl = document.createElement("span");
      nameEl.className = "pk-conv-name";
      nameEl.textContent = it.customer_name || it.external_thread_id || it.id;

      const rightTop = document.createElement("span");
      rightTop.className = "inline-row";
      rightTop.style.gap = "4px";
      rightTop.style.flex = "none";

      const unreadPill = document.createElement("span");
      unreadPill.className = "pk-unread-pill";
      unreadPill.setAttribute("data-conv-unread-badge", "");
      unreadPill.hidden = !it.is_unread;
      unreadPill.textContent = it.unread_count > 0 ? String(it.unread_count) : "Mới";

      const timeEl = document.createElement("span");
      timeEl.className = "pk-conv-time";
      timeEl.setAttribute("data-conv-time", "");
      timeEl.textContent = it.last_message_at || "";

      rightTop.append(unreadPill, timeEl);
      top.append(nameEl, rightTop);

      const snip = document.createElement("div");
      snip.className = "pk-conv-snippet";
      snip.setAttribute("data-conv-snippet", "");
      snip.textContent = formatInboxSnippetText(it.last_message_text);

      const tagsWrap = document.createElement("div");
      tagsWrap.className = "pk-conv-tags";
      const chTag = document.createElement("span");
      chTag.className = `pk-tag pk-tag-${String(it.channel_short || "").toLowerCase()}`;
      chTag.textContent = it.channel_short || "";
      if (it.peer_kind === "GROUP" || it.peer_kind === "COMMENT") {
        chTag.textContent += it.peer_kind === "GROUP" ? " · Nhóm" : " · Bình luận";
      }
      const accPill = document.createElement("span");
      accPill.className = "pk-conv-acc-name";
      accPill.setAttribute("data-conv-acc-pill", "");
      const accDisp = it.account_name || it.account_id || "";
      accPill.hidden = !accDisp;
      accPill.title = accDisp;
      accPill.textContent = accDisp;
      const hoTag = document.createElement("span");
      hoTag.className = `badge badge-${it.handoff_badge || "neutral"}`;
      hoTag.setAttribute("data-conv-handoff-badge", "");
      hoTag.style.fontSize = "10px";
      hoTag.style.padding = "1px 6px";
      hoTag.hidden = Boolean(it.who_label);
      hoTag.textContent = it.handoff_label || it.handoff_state || "";
      const whoPill = document.createElement("span");
      whoPill.className = `pk-who-mini-pill is-who-${it.who || "log"}`;
      whoPill.setAttribute("data-conv-who-badge", "");
      whoPill.hidden = !it.who_label;
      whoPill.textContent = it.who_label || "";
      const aiWorkPill = document.createElement("span");
      aiWorkPill.className = "pk-conv-ai-working";
      aiWorkPill.setAttribute("data-conv-ai-working", "");
      const isWorkingAi = Boolean(it.ai_activity && it.ai_activity.level === "working");
      aiWorkPill.hidden = !isWorkingAi;
      const aiSpin = document.createElement("span");
      aiSpin.className = "pk-ai-spinner is-mini";
      aiSpin.setAttribute("aria-hidden", "true");
      const aiWorkTxt = document.createElement("span");
      aiWorkTxt.setAttribute("data-conv-ai-working-text", "");
      aiWorkTxt.textContent = (it.ai_activity && it.ai_activity.phase === "sending") ? "AI đang gửi..." : "AI đang xử lý...";
      aiWorkPill.append(aiSpin, aiWorkTxt);
      const asgnNameInit = it.assignment?.assigned_display_name || "";
      const asgnPillInit = document.createElement("span");
      asgnPillInit.className = "badge badge-info";
      asgnPillInit.setAttribute("data-conv-assignee-pill", "");
      asgnPillInit.style.fontSize = "10px";
      asgnPillInit.style.padding = "1px 6px";
      asgnPillInit.hidden = !asgnNameInit;
      asgnPillInit.textContent = asgnNameInit ? `Sale: ${asgnNameInit}` : "";
      const nightPillInit = document.createElement("span");
      nightPillInit.className = "badge badge-warn";
      nightPillInit.setAttribute("data-conv-night-pill", "");
      nightPillInit.style.fontSize = "10px";
      nightPillInit.style.padding = "1px 6px";
      nightPillInit.hidden = !Boolean(it.assignment?.is_night_shift_queued);
      nightPillInit.textContent = "Ca đêm";
      tagsWrap.append(chTag, accPill, hoTag, whoPill, aiWorkPill, asgnPillInit, nightPillInit);
      if (Array.isArray(it.tags)) {
        for (const tg of it.tags.slice(0, 2)) {
          if (!tg || !tg.label) continue;
          const tgEl = document.createElement("span");
          tgEl.className = "pk-color-dot-tag";
          tgEl.setAttribute("data-conv-color-tag", "");
          if (tg.color && /^#[0-9a-fA-F]{3,8}$/.test(String(tg.color))) {
            tgEl.style.setProperty("--tag-color", String(tg.color));
          }
          tgEl.textContent = String(tg.label);
          tagsWrap.appendChild(tgEl);
        }
      }

      body.append(top, snip, tagsWrap);
      selBtn.append(avatar, body);

      const rowMore = document.createElement("details");
      rowMore.className = "pk-row-more";
      const rowMoreSum = document.createElement("summary");
      rowMoreSum.setAttribute("aria-label", "Thao tác nhanh");
      rowMoreSum.textContent = "⋯";
      const qActs = document.createElement("div");
      qActs.className = "pk-row-more-menu";
      const unreadBtn = document.createElement("button");
      unreadBtn.type = "button";
      unreadBtn.className = "btn btn-sm";
      unreadBtn.setAttribute("data-mark-unread-conv", it.id);
      unreadBtn.title = "Đánh dấu chưa đọc để đẩy lên đầu cho Sale khác thấy";
      unreadBtn.textContent = "Chưa đọc";
      qActs.appendChild(unreadBtn);
      rowMore.append(rowMoreSum, qActs);

      const chkWrap = document.createElement("label");
      chkWrap.className = "pk-conv-check-wrap";
      chkWrap.title = "Chọn hội thoại để giao hàng loạt";
      const chkInp = document.createElement("input");
      chkInp.type = "checkbox";
      chkInp.className = "pk-bulk-chk";
      chkInp.setAttribute("data-bulk-conv-id", it.id);
      chkInp.setAttribute("aria-label", `Chọn hội thoại ${it.customer_name || it.external_thread_id || it.id}`);
      if (bulkSelectedConvIds.has(it.id)) chkInp.checked = true;
      chkWrap.appendChild(chkInp);

      row.append(chkWrap, selBtn, rowMore);
      return row;
    };

    const syncFilterTabHighlightsAndUrl = () => {
      const ch = pkRoot.getAttribute("data-channel-filter") || "";
      const accId = pkRoot.getAttribute("data-account-filter") || "";
      const whoF = pkRoot.getAttribute("data-who-filter") || "";
      const bucketF = pkRoot.getAttribute("data-bucket-filter") || "";
      const ho = pkRoot.getAttribute("data-handoff-filter") || "";
      const out = pkRoot.getAttribute("data-outcome-filter") || "";
      const tagF = pkRoot.getAttribute("data-tag-filter") || "";
      const qVal = pkRoot.getAttribute("data-search-query") || "";

      for (const tab of $$("[data-pk-channel-tab]")) {
        const tCh = tab.getAttribute("data-pk-channel-tab") || "";
        const isAll = tCh === "" && !ch && !whoF;
        tab.classList.toggle("is-active", isAll || (tCh !== "" && tCh === ch));
      }
      for (const tab of $$("[data-pk-who-tab]")) {
        const tWho = tab.getAttribute("data-pk-who-tab") || "";
        tab.classList.toggle("is-active", Boolean(whoF) && tWho === whoF);
      }
      for (const tab of $$("[data-pk-bucket-tab]")) {
        const tBucket = tab.getAttribute("data-pk-bucket-tab") || "";
        const active = tBucket === bucketF;
        tab.classList.toggle("is-active", active);
        tab.setAttribute("aria-pressed", active ? "true" : "false");
      }
      for (const btn of $$("[data-pk-rail-channel]")) {
        const tCh = btn.getAttribute("data-pk-rail-channel") || "";
        btn.classList.toggle("is-active", tCh === ch);
      }
      for (const btn of $$("[data-pk-rail-account]")) {
        const tAcc = btn.getAttribute("data-pk-rail-account") || "";
        btn.classList.toggle("is-active", Boolean(accId) && tAcc === accId);
      }
      for (const btn of $$("[data-pk-filter-tag]")) {
        const tTag = btn.getAttribute("data-pk-filter-tag") || "";
        const active = tTag === tagF;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-pressed", active ? "true" : "false");
      }
      if (pkFilterAccountSel && pkFilterAccountSel.value !== accId) {
        pkFilterAccountSel.value = accId;
      }

      if (window && window.history && typeof window.history.replaceState === "function") {
        const urlParams = new URLSearchParams();
        if (pkRoot.getAttribute("data-layout") === "classic") urlParams.set("view", "classic");
        if (lite && pkRoot.getAttribute("data-peer")) urlParams.set("peer", pkRoot.getAttribute("data-peer"));
        if (ch) urlParams.set("channel", ch);
        if (accId) urlParams.set("account_id", accId);
        if (whoF) urlParams.set("who", whoF);
        if (bucketF) urlParams.set("bucket", bucketF);
        if (ho) urlParams.set("handoff", ho);
        if (out) urlParams.set("outcome", out);
        if (tagF) urlParams.set("tag", tagF);
        if (qVal) urlParams.set("q", qVal);
        const qs = urlParams.toString();
        window.history.replaceState(null, "", qs ? `/inbox?${qs}` : "/inbox");
      }
    };

    const healthBox = $("#pk-channel-health");
    const renderHealth = (channels) => {
      if (!healthBox) return;
      const summary = healthBox.querySelector("summary");
      const body = healthBox.querySelector("div");
      const names = { meta: "Facebook", pk: "Pancake", zalo: "Zalo" };
      const labels = { OK: "Đã quét", ERROR: "Lỗi quét", PARTIAL: "Chưa đủ tin",
        STALE: "Quét chậm", STARTING: "Đang kết nối", OFFLINE: "Tạm ngừng" };
      const list = Array.isArray(channels) ? channels : [];
      const issues = list.filter(c => c.state !== "OK").length;
      const title = !channels ? "Mất kết nối Inbox" : !list.length ? "Chưa có dữ liệu quét kênh"
        : issues ? `${issues}/${list.length} kênh cần kiểm tra` : `${list.length} kênh đang đồng bộ`;
      if (summary.textContent !== title) summary.textContent = title;
      body.replaceChildren();
      for (const [kind, name] of Object.entries(names)) {
        const matches = list.filter(c => c.kind === kind);
        if (!matches.length) matches.push({ state: "UNKNOWN" });
        for (const c of matches) {
          const line = document.createElement("div");
          line.textContent = [name, c.label, labels[c.state] || "Chưa ghi nhận",
            c.age != null && `Lần thành công cách đây ${c.age}s`,
            c.duration_ms != null && `Lượt quét ${c.duration_ms} ms`].filter(Boolean).join(" · ");
          body.appendChild(line);
        }
      }
    };

    const pollInboxRealtime = async ({ skipActiveConvReload = false } = {}) => {
      livePollGen += 1;
      const myPollGen = livePollGen;
      try {
        const params = new URLSearchParams({
          channel: pkRoot.getAttribute("data-channel-filter") || "",
          account_id: pkRoot.getAttribute("data-account-filter") || "",
          handoff: pkRoot.getAttribute("data-handoff-filter") || "",
          outcome: pkRoot.getAttribute("data-outcome-filter") || "",
          q: pkRoot.getAttribute("data-search-query") || "",
        });
        const whoFilter = pkRoot.getAttribute("data-who-filter") || "";
        const bucketFilter = pkRoot.getAttribute("data-bucket-filter") || "";
        const tagFilter = pkRoot.getAttribute("data-tag-filter") || "";
        if (lite && pkRoot.getAttribute("data-peer")) params.set("peer", pkRoot.getAttribute("data-peer"));
        if (whoFilter) params.set("who", whoFilter);
        if (bucketFilter) params.set("bucket", bucketFilter);
        if (tagFilter) params.set("tag", tagFilter);
        params.set("order", queueOrder?.value === "unread" ? "unread" : "latest");
        const requested = inboxListLimit;
        if (requested > 60) params.set("limit", String(Math.min(300, requested)));
        const res = await fetch(`/api/inbox/live?${params.toString()}`, {
          signal: typeof AbortSignal !== "undefined" && AbortSignal.timeout ? AbortSignal.timeout(12000) : undefined,
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        if (res && (res.status === 401 || res.status === 403)) {
          clearLocalSavedViewsCache();
          clearLocalNoteDraftsCache();
          clearLocalReplyDraftsCache({ purgeAllStorage: true, invalidateSession: res.status === 401 });
          invalidateSalesContextAndAi("Không có quyền xem dữ liệu bán hàng của hội thoại này.", true);
        }
        if (res && res.ok) {
          let data = null;
          let jsonOk = true;
          try {
            data = await res.json();
            // Publish the whole requested window together. A failed tail page must
            // not remove older rows or resurrect a previous account's results.
            const cursors = new Set();
            for (let start = 300; start < requested && data?.ok && data.has_more; start += 300) {
              if (myPollGen !== livePollGen) return;
              const cursor = data.next_cursor;
              if (!cursor || cursors.has(cursor)) throw new Error("Invalid inbox cursor");
              cursors.add(cursor);
              params.set("cursor", cursor);
              params.set("limit", String(Math.min(300, requested - start)));
              const tail = await fetch(`/api/inbox/live?${params.toString()}`, {
                signal: typeof AbortSignal !== "undefined" && AbortSignal.timeout ? AbortSignal.timeout(12000) : undefined,
                headers: { Accept: "application/json" }, cache: "no-store",
              });
              if (tail && (tail.status === 401 || tail.status === 403)) {
                clearLocalSavedViewsCache();
                clearLocalNoteDraftsCache();
                clearLocalReplyDraftsCache({ purgeAllStorage: true, invalidateSession: tail.status === 401 });
                invalidateSalesContextAndAi("Không có quyền xem dữ liệu bán hàng của hội thoại này.", true);
              }
              if (!tail.ok) throw new Error("Inbox page unavailable");
              const page = await tail.json();
              if (page?.ok !== true || !Array.isArray(page.conversations)) throw new Error("Invalid inbox page");
              data.conversations.push(...page.conversations);
              data.next_cursor = page.next_cursor;
              data.has_more = page.has_more;
            }
          } catch (_) {
            jsonOk = false;
          }
          const validSnapshot = Boolean(
            jsonOk
            && data
            && typeof data === "object"
            && data.ok === true
            && Array.isArray(data.conversations)
          );
          if (myPollGen === livePollGen) renderHealth(validSnapshot ? data.channel_health || [] : null);
          if (validSnapshot && myPollGen === livePollGen && myPollGen >= appliedLivePollGen) {
            const validItems = [];
            const keepIds = new Set();
            let allItemsValid = true;
            for (const it of data.conversations) {
              if (!it || typeof it !== "object") {
                allItemsValid = false;
                break;
              }
              const cid = it.id !== undefined && it.id !== null ? String(it.id).trim() : "";
              if (!cid) {
                allItemsValid = false;
                break;
              }
              if (keepIds.has(cid)) continue;
              keepIds.add(cid);
              validItems.push({ ...it, id: cid });
            }
            if (!allItemsValid) {
              // Malformed conversation entries: ignore snapshot and preserve existing list
            } else {
              appliedLivePollGen = myPollGen;
              inboxHasMoreConvs = Boolean(data.has_more);
              if (pkLoadMoreWrap) {
                pkLoadMoreWrap.hidden = !inboxHasMoreConvs;
              }
              if (pkTotalConvCountEl) {
                pkTotalConvCountEl.textContent = String(validItems.length);
              }
              if (data.who_counts && typeof data.who_counts === "object") {
                if (pkWhoYouCountEl && data.who_counts.you !== undefined) {
                  pkWhoYouCountEl.textContent = String(data.who_counts.you);
                }
                if (pkWhoAiCountEl && data.who_counts.ai !== undefined) {
                  pkWhoAiCountEl.textContent = String(data.who_counts.ai);
                }
                if (pkWhoOwnerCountEl && data.who_counts.owner !== undefined) {
                  pkWhoOwnerCountEl.textContent = String(data.who_counts.owner);
                }
              }
              if (data.filter_counts && typeof data.filter_counts === "object") {
                for (const el of $$("[data-pk-bucket-count]")) {
                  const key = el.getAttribute("data-pk-bucket-count") || "";
                  if (key && data.filter_counts[key] !== undefined) {
                    el.textContent = String(data.filter_counts[key]);
                  }
                }
              }
              if (data.channel_counts && typeof data.channel_counts === "object") {
                for (const el of $$("[data-pk-channel-count]")) {
                  const key = el.getAttribute("data-pk-channel-count") || "";
                  if (key && data.channel_counts[key] !== undefined) {
                    el.textContent = String(data.channel_counts[key]);
                  }
                }
              }
              if (Array.isArray(data.authorized_account_ids)) {
                liveAuthorizedAccountIds = new Set(
                  data.authorized_account_ids
                    .map((x) => String(x || "").trim())
                    .filter(Boolean)
                );
                sanitizeActiveAccountFilter(true);
                const selectedRowForAcc = selectedConvId ? findConvRow(selectedConvId) : null;
                const liveSelectedItemForAcc = selectedConvId ? validItems.find((x) => x.id === selectedConvId) : null;
                const activeAccForScope = String(
                  activeSalesAccountId ||
                  lastAiAccountId ||
                  (loadedConvMeta && loadedConvMeta.account_id) ||
                  (liveSelectedItemForAcc && liveSelectedItemForAcc.account_id) ||
                  (selectedRowForAcc && selectedRowForAcc.getAttribute("data-conv-account-id")) ||
                  ""
                ).trim();
                if (
                  liveAuthorizedAccountIds.size === 0 ||
                  (activeAccForScope && !liveAuthorizedAccountIds.has(activeAccForScope))
                ) {
                  invalidateSalesContextAndAi("Tài khoản của hội thoại này không còn trong phạm vi truy cập.", true);
                }
              }
              let needsAiSalesRefresh = false;
              if (data.ai_visibility_allowed === false) {
                aiVisibilityRevoked = true;
                invalidateAiAutonomy();
              } else if (data.ai_visibility_allowed === true) {
                if (aiVisibilityRevoked) {
                  aiVisibilityRevoked = false;
                  needsAiSalesRefresh = true;
                }
              }
              if (
                selectedConvId &&
                !aiVisibilityRevoked &&
                (liveAuthorizedAccountIds === null || liveAuthorizedAccountIds.size > 0)
              ) {
                const liveSelectedItem = validItems.find((x) => x.id === selectedConvId);
                const stopChanged =
                  lastAiStopAll !== null &&
                  typeof data.stop_all === "boolean" &&
                  data.stop_all !== lastAiStopAll;
                const grantsChanged = Boolean(
                  lastLiveGrantsFingerprint &&
                  data.grants_fingerprint &&
                  String(data.grants_fingerprint) !== lastLiveGrantsFingerprint
                );
                const liveHandoffChanged = Boolean(
                  liveSelectedItem &&
                  (
                    (lastAiHandoffState && liveSelectedItem.handoff_state && String(liveSelectedItem.handoff_state) !== lastAiHandoffState) ||
                    (lastAiHandoffVersion !== null && liveSelectedItem.handoff_version != null && Number(liveSelectedItem.handoff_version) !== lastAiHandoffVersion)
                  )
                );
                if (needsAiSalesRefresh || stopChanged || grantsChanged || liveHandoffChanged) {
                  clearAiAutonomyDom();
                  loadSalesContextForConv(selectedConvId);
                }
              }
              if (data.grants_fingerprint) {
                lastLiveGrantsFingerprint = String(data.grants_fingerprint);
              }
              if (data.account_counts && typeof data.account_counts === "object") {
                for (const el of $$("[data-pk-account-count]")) {
                  const key = el.getAttribute("data-pk-account-count") || "";
                  if (key) {
                    el.textContent = String(data.account_counts[key] ?? 0);
                  }
                }
              }
              if (pkConvList) {
                for (const existingRow of Array.from(pkConvList.querySelectorAll("[data-pk-conv-item]"))) {
                  const existingId = existingRow.getAttribute("data-pk-conv-item") || "";
                  if (!keepIds.has(existingId)) {
                    existingRow.remove();
                  }
                }
                if (validItems.length === 0) {
                  if (!pkConvList.querySelector(".pk-empty-list")) {
                    const emptyEl = document.createElement("div");
                    emptyEl.className = "pk-empty-list";
                    emptyEl.textContent = "Chưa có hội thoại khớp bộ lọc. Tin nhắn từ Messenger, Pancake và Zalo sẽ tự xuất hiện tại đây.";
                    pkConvList.appendChild(emptyEl);
                  }
                } else {
                  const emptyBox = pkConvList.querySelector(".pk-empty-list");
                  if (emptyBox) emptyBox.remove();
                  let insertedNew = false;
                  const orderedRows = [];
                  for (const it of validItems) {
                    let row = pkConvList.querySelector(`[data-pk-conv-item="${CSS.escape(it.id)}"]`);
                    if (!row) {
                      row = createConvRowElement(it);
                      insertedNew = true;
                    }
                    applyWhoClassesToRow(row, it.who || "log");
                    row.setAttribute("data-conv-name", it.customer_name || it.external_thread_id || it.id);
                    if (it.account_id) {
                      row.setAttribute("data-conv-account-id", String(it.account_id));
                    }
                    row.setAttribute("data-conv-account", it.account_name || it.account_id || "");
                    row.setAttribute("data-conv-handoff", it.handoff_state || "");
                    if (it.handoff_version != null) {
                      row.setAttribute("data-conv-handoff-version", String(it.handoff_version));
                    }
                    row.setAttribute("data-conv-who-label", it.who_label || "");
                    row.setAttribute("data-conv-who-sentence", it.who_sentence || "");
                    row.setAttribute("data-conv-unread", it.is_unread ? "1" : "0");
                    const itAsgnUid = it.assignment?.assigned_user_id || "";
                    const itAsgnName = it.assignment?.assigned_display_name || "";
                    const itNight = Boolean(it.assignment?.is_night_shift_queued);
                    const itTyping = Array.isArray(it.presence)
                      ? it.presence.filter((p) => p && p.state === "typing" && p.display_name).map((p) => p.display_name).join(", ")
                      : "";
                    row.setAttribute("data-conv-assigned-uid", itAsgnUid);
                    row.setAttribute("data-conv-assigned-name", itAsgnName);
                    row.setAttribute("data-conv-night-queued", itNight ? "1" : "0");
                    row.setAttribute("data-conv-typing-names", itTyping);
                    const asgnPillUpd = row.querySelector("[data-conv-assignee-pill]");
                    if (asgnPillUpd) {
                      asgnPillUpd.hidden = !itAsgnName;
                      asgnPillUpd.textContent = itAsgnName ? `Sale: ${itAsgnName}` : "";
                    }
                    const nightPillUpd = row.querySelector("[data-conv-night-pill]");
                    if (nightPillUpd) nightPillUpd.hidden = !itNight;
                    if (it.id === selectedConvId) syncAssignSaleUiFromRow(row, it.id);
                    row.classList.toggle("is-active", it.id === selectedConvId);
                    row.classList.toggle("is-waiting", it.handoff_state === "WAITING_HUMAN");
                    row.classList.toggle("is-unread", Boolean(it.is_unread));
                    const pill = row.querySelector("[data-conv-unread-badge]");
                    if (pill) {
                      pill.hidden = !it.is_unread;
                      pill.textContent = it.unread_count > 0 ? String(it.unread_count) : "Mới";
                    }
                    const accPill = row.querySelector("[data-conv-acc-pill]");
                    if (accPill) {
                      const accDisp = it.account_name || it.account_id || "";
                      accPill.hidden = !accDisp;
                      accPill.title = accDisp;
                      accPill.textContent = accDisp;
                    }
                    const hoBadge = row.querySelector("[data-conv-handoff-badge]");
                    if (hoBadge) {
                      hoBadge.hidden = Boolean(it.who_label);
                      if (it.handoff_label) {
                        hoBadge.className = `badge badge-${it.handoff_badge || "neutral"}`;
                        hoBadge.textContent = it.handoff_label;
                      }
                    }
                    const whoBadge = row.querySelector("[data-conv-who-badge]");
                    if (whoBadge) {
                      whoBadge.className = `pk-who-mini-pill is-who-${it.who || "log"}`;
                      whoBadge.hidden = !it.who_label;
                      whoBadge.textContent = it.who_label || "";
                    }
                    const aiWorkPill = row.querySelector("[data-conv-ai-working]");
                    if (aiWorkPill) {
                      const isWork = Boolean(it.ai_activity && it.ai_activity.level === "working");
                      aiWorkPill.hidden = !isWork;
                      const aiWorkTxt = aiWorkPill.querySelector("[data-conv-ai-working-text]");
                      if (aiWorkTxt && isWork) {
                        aiWorkTxt.textContent = it.ai_activity.phase === "sending" ? "AI đang gửi..." : "AI đang xử lý...";
                      }
                    }
                    const sn = row.querySelector("[data-conv-snippet]");
                    if (sn) sn.textContent = formatInboxSnippetText(it.last_message_text);
                    if (Array.isArray(it.tags)) {
                      const tagsWrapEl = row.querySelector(".pk-conv-tags");
                      if (tagsWrapEl) {
                        for (const oldTg of Array.from(tagsWrapEl.querySelectorAll(".pk-color-dot-tag"))) {
                          oldTg.remove();
                        }
                        for (const tg of it.tags.slice(0, 2)) {
                          if (!tg || !tg.label) continue;
                          const tgEl = document.createElement("span");
                          tgEl.className = "pk-color-dot-tag";
                          tgEl.setAttribute("data-conv-color-tag", "");
                          if (tg.color && /^#[0-9a-fA-F]{3,8}$/.test(String(tg.color))) {
                            tgEl.style.setProperty("--tag-color", String(tg.color));
                          }
                          tgEl.textContent = String(tg.label);
                          tagsWrapEl.appendChild(tgEl);
                        }
                      }
                    }
                    const tm = row.querySelector("[data-conv-time]");
                    if (tm) tm.textContent = it.last_message_at || "";
                    if (queueOrder) {
                      row.dataset.queueIndex = orderedRows.length;
                      row.setAttribute("data-last-origin", it.last_sender_origin || "");
                      row.setAttribute("data-conv-outcome", it.lead_outcome || "");
                    }
                    orderedRows.push(row);
                  }
                  orderQueue(orderedRows);
                  for (let i = orderedRows.length - 1; i >= 0; i -= 1) {
                    const targetRow = orderedRows[i];
                    const nextSibling = i + 1 < orderedRows.length ? orderedRows[i + 1] : null;
                    if (targetRow.parentNode !== pkConvList || targetRow.nextSibling !== nextSibling) {
                      pkConvList.insertBefore(targetRow, nextSibling);
                    }
                  }
                  if (insertedNew) {
                    bindConvSelectButtons();
                  }
                }
              }
              if (validItems.length > 0 && (!selectedConvId || (filterChangedPendingReselect && !keepIds.has(selectedConvId)))) {
                activateConvItem(validItems[0].id, { autoMarkRead: false });
                loadCrmExtrasForConv(validItems[0].id);
              }
              filterChangedPendingReselect = false;
              if (outsideFilter) outsideFilter.hidden = !selectedConvId || inboxHasMoreConvs || keepIds.has(selectedConvId);
            }
          }
        }
        if (!res?.ok && myPollGen === livePollGen) renderHealth(null);
        if (!skipActiveConvReload && selectedConvId && !isLoadingConv && myPollGen === livePollGen) {
          await loadSelectedConversation(selectedConvId, loadedConvId !== selectedConvId);
        }
      } catch (_) {
        if (myPollGen === livePollGen) renderHealth(null);
      }
    };

    if (pkHideCmtBtn) {
      pkHideCmtBtn.addEventListener("click", async () => {
        const targetConvId = selectedConvId;
        if (!targetConvId) return;
        const fd = new FormData();
        fd.set("csrf_token", pkCsrf);
        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/hide-comment`, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          const data = await res.json();
          if (targetConvId !== selectedConvId) return;
          if (res.ok && data && data.ok) {
            showToast("Đã ẩn bình luận Fanpage để bảo vệ SĐT khách khỏi đối thủ!");
          } else {
            showToast((data && data.error) || "Không thể ẩn bình luận (kiểm tra quyền Page Token).");
          }
        } catch (_) {
          if (targetConvId === selectedConvId) {
            showToast("Lỗi kết nối khi ẩn bình luận Fanpage.");
          }
        }
      });
    }

    if (pkConvSearch) {
      let searchDebounceTimer = null;
      $("#pk-reset-filters")?.addEventListener("click", e => {
        e.preventDefault();
        if (searchDebounceTimer !== null) clearTimeout(searchDebounceTimer);
        for (const field of [pkConvSearch, pkFilterAccountSel, pkFilterHandoffSel, pkFilterOutcomeSel]) {
          if (field) field.value = "";
        }
        for (const key of ["channel-filter", "account-filter", "who-filter", "handoff-filter", "outcome-filter", "bucket-filter", "tag-filter", "search-query"]) {
          pkRoot.setAttribute("data-" + key, "");
        }
        pkRoot.setAttribute("data-peer", "");
        for (const btn of $$("[data-chat-peer]")) btn.setAttribute("aria-pressed", String(!btn.getAttribute("data-chat-peer")));
        $("#pk-adv-filter-popover").open = false;
        runLiveSearchFilter();
      });
      const runLiveSearchFilter = () => {
        pkRoot.setAttribute("data-search-query", (pkConvSearch.value || "").trim());
        inboxListLimit = 60;
        syncFilterTabHighlightsAndUrl();
        pollInboxRealtime();
      };
      pkConvSearch.addEventListener("input", () => {
        if (typeof setTimeout === "function" && typeof clearTimeout === "function") {
          if (searchDebounceTimer !== null) clearTimeout(searchDebounceTimer);
          searchDebounceTimer = setTimeout(runLiveSearchFilter, 280);
        } else {
          runLiveSearchFilter();
        }
      });
    }

    for (const btn of $$("[data-chat-peer]")) {
      btn.addEventListener("click", () => {
        pkRoot.setAttribute("data-peer", btn.getAttribute("data-chat-peer"));
        for (const other of $$("[data-chat-peer]")) other.setAttribute("aria-pressed", String(other === btn));
        filterChangedPendingReselect = true;
        inboxListLimit = 60;
        syncFilterTabHighlightsAndUrl();
        pollInboxRealtime();
      });
    }

    for (const tab of $$("[data-pk-channel-tab]")) {
      tab.addEventListener("click", (e) => {
        e.preventDefault();
        const chVal = tab.getAttribute("data-pk-channel-tab") || "";
        pkRoot.setAttribute("data-channel-filter", chVal);
        pkRoot.setAttribute("data-account-filter", "");
        if (pkFilterAccountSel) pkFilterAccountSel.value = "";
        if (chVal === "") pkRoot.setAttribute("data-who-filter", "");
        filterChangedPendingReselect = true;
        inboxListLimit = 60;
        syncFilterTabHighlightsAndUrl();
        pollInboxRealtime();
      });
    }

    if (pkFilterAccountSel) {
      pkFilterAccountSel.addEventListener("change", () => {
        const nextAccId = pkFilterAccountSel.value || "";
        pkRoot.setAttribute("data-account-filter", nextAccId);
        if (nextAccId) {
          const opt = pkFilterAccountSel.options[pkFilterAccountSel.selectedIndex];
          const optCh = (opt && opt.getAttribute("data-channel")) || "";
          const curCh = pkRoot.getAttribute("data-channel-filter") || "";
          if (curCh && optCh && curCh !== optCh) {
            pkRoot.setAttribute("data-channel-filter", optCh);
          }
        }
        filterChangedPendingReselect = true;
        inboxListLimit = 60;
        syncFilterTabHighlightsAndUrl();
        pollInboxRealtime();
      });
    }

    for (const tab of $$("[data-pk-who-tab]")) {
      tab.addEventListener("click", (e) => {
        e.preventDefault();
        const whoVal = tab.getAttribute("data-pk-who-tab") || "";
        const curWho = pkRoot.getAttribute("data-who-filter") || "";
        pkRoot.setAttribute("data-who-filter", curWho === whoVal ? "" : whoVal);
        filterChangedPendingReselect = true;
        inboxListLimit = 60;
        syncFilterTabHighlightsAndUrl();
        pollInboxRealtime();
      });
    }

    const applyAdvancedFiltersLive = () => {
      if (pkFilterHandoffSel) pkRoot.setAttribute("data-handoff-filter", pkFilterHandoffSel.value || "");
      if (pkFilterOutcomeSel) pkRoot.setAttribute("data-outcome-filter", pkFilterOutcomeSel.value || "");
      if (pkConvSearch) pkRoot.setAttribute("data-search-query", (pkConvSearch.value || "").trim());
      inboxListLimit = 60;
      syncFilterTabHighlightsAndUrl();
      pollInboxRealtime();
    };
    if (pkFilterHandoffSel) pkFilterHandoffSel.addEventListener("change", applyAdvancedFiltersLive);
    if (pkFilterOutcomeSel) pkFilterOutcomeSel.addEventListener("change", applyAdvancedFiltersLive);
    if (pkSearchForm) {
      pkSearchForm.addEventListener("submit", (e) => {
        e.preventDefault();
        const pop = $("#pk-adv-filter-popover");
        if (pop && pop.open) pop.open = false;
        applyAdvancedFiltersLive();
      });
    }

    // ==================== Phase 12: 4-Pane Rail, Buckets, Saved Views, Composer Note Mode, Custom Tags & Bulk Assign ====================
    const enforceSavedViewsScope = () => {
      const scope = getSavedViewsScope();
      try {
        if (typeof window !== "undefined" && window.localStorage) {
          const prevScope = window.localStorage.getItem(SAVED_VIEWS_META_KEY);
          if (prevScope && prevScope !== scope) {
            clearLocalSavedViewsCache();
            clearLocalNoteDraftsCache();
            clearLocalReplyDraftsCache({ purgeAllStorage: true });
          }
          window.localStorage.setItem(SAVED_VIEWS_META_KEY, scope);
        }
      } catch (_) {
        /* ignore storage errors */
      }
    };
    enforceSavedViewsScope();

    const pkOpenChannelsBtn = $("#pk-open-channels-btn");
    const pkBackFromChannelsBtn = $("#pk-back-from-channels");
    if (pkOpenChannelsBtn) {
      pkOpenChannelsBtn.addEventListener("click", () => {
        const isNarrow = typeof window !== "undefined" && window.innerWidth <= 760;
        if (isNarrow) {
          pkRoot.setAttribute("data-mobile-view", "channels");
          pkOpenChannelsBtn.setAttribute("aria-expanded", "true");
        } else {
          const next = !pkRoot.classList.contains("is-rail-open");
          pkRoot.classList.toggle("is-rail-open", next);
          pkOpenChannelsBtn.setAttribute("aria-expanded", next ? "true" : "false");
        }
      });
    }
    if (pkBackFromChannelsBtn) {
      pkBackFromChannelsBtn.addEventListener("click", () => {
        pkRoot.setAttribute("data-mobile-view", "list");
        if (pkOpenChannelsBtn) pkOpenChannelsBtn.setAttribute("aria-expanded", "false");
      });
    }

    const triggerBucketOrRailFilter = () => {
      filterChangedPendingReselect = true;
      inboxListLimit = 60;
      syncFilterTabHighlightsAndUrl();
      if (typeof window !== "undefined" && window.innerWidth <= 760 && pkRoot.getAttribute("data-mobile-view") === "channels") {
        pkRoot.setAttribute("data-mobile-view", "list");
      }
      pollInboxRealtime();
    };

    for (const tab of $$("[data-pk-bucket-tab]")) {
      tab.addEventListener("click", () => {
        const bVal = tab.getAttribute("data-pk-bucket-tab") || "";
        const curB = pkRoot.getAttribute("data-bucket-filter") || "";
        pkRoot.setAttribute("data-bucket-filter", curB === bVal ? "" : bVal);
        triggerBucketOrRailFilter();
      });
    }
    for (const btn of $$("[data-pk-rail-channel]")) {
      btn.addEventListener("click", () => {
        pkRoot.setAttribute("data-channel-filter", btn.getAttribute("data-pk-rail-channel") || "");
        pkRoot.setAttribute("data-account-filter", "");
        triggerBucketOrRailFilter();
      });
    }
    for (const btn of $$("[data-pk-rail-account]")) {
      btn.addEventListener("click", () => {
        const accVal = btn.getAttribute("data-pk-rail-account") || "";
        const curAcc = pkRoot.getAttribute("data-account-filter") || "";
        pkRoot.setAttribute("data-account-filter", curAcc === accVal ? "" : accVal);
        triggerBucketOrRailFilter();
      });
    }
    for (const btn of $$("[data-pk-filter-tag]")) {
      btn.addEventListener("click", () => {
        const tagVal = btn.getAttribute("data-pk-filter-tag") || "";
        const curTag = pkRoot.getAttribute("data-tag-filter") || "";
        pkRoot.setAttribute("data-tag-filter", (tagVal && curTag === tagVal) ? "" : tagVal);
        triggerBucketOrRailFilter();
      });
    }

    const pkSavedViewsList = $("#pk-saved-views-list");
    const pkSaveViewForm = $("#pk-save-view-form");
    const pkSaveViewNameInp = $("#pk-save-view-name");
    const renderSavedViewsList = (views) => {
      if (!pkSavedViewsList) return;
      pkSavedViewsList.replaceChildren();
      const arr = Array.isArray(views) ? views : [];
      if (!arr.length) {
        const small = document.createElement("small");
        small.className = "pk-rail-empty";
        small.textContent = "Chưa có bộ lọc đã lưu.";
        pkSavedViewsList.appendChild(small);
        return;
      }
      for (const sv of arr) {
        const row = document.createElement("div");
        row.className = "pk-saved-view-row";
        row.setAttribute("data-saved-view-id", sv.id);
        const applyBtn = document.createElement("button");
        applyBtn.type = "button";
        applyBtn.className = "pk-rail-btn pk-saved-view-apply";
        applyBtn.setAttribute("data-apply-saved-view", sv.id);
        applyBtn.setAttribute("data-saved-view-filters", JSON.stringify(sv.filters || {}));
        const sp = document.createElement("span");
        sp.textContent = sv.name || sv.id;
        applyBtn.appendChild(sp);
        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "pk-saved-view-del";
        delBtn.setAttribute("data-delete-saved-view", sv.id);
        delBtn.setAttribute("aria-label", `Xóa bộ lọc ${sv.name || ""}`);
        delBtn.textContent = "×";
        row.append(applyBtn, delBtn);
        pkSavedViewsList.appendChild(row);
      }
      try {
        if (typeof window !== "undefined" && window.localStorage) {
          window.localStorage.setItem(`citilap_saved_views_data_${getSavedViewsScope()}`, JSON.stringify(arr));
        }
      } catch (_) {
        /* ignore */
      }
    };
    if (pkSavedViewsList) {
      pkSavedViewsList.addEventListener("click", async (e) => {
        const delBtn = e.target && e.target.closest ? e.target.closest("[data-delete-saved-view]") : null;
        if (delBtn) {
          const vid = delBtn.getAttribute("data-delete-saved-view") || "";
          if (!vid) return;
          try {
            const res = await fetch(`/api/inbox/saved-views/${encodeURIComponent(vid)}`, {
              method: "DELETE",
              headers: { "X-CSRF-Token": pkCsrf, Accept: "application/json" },
            });
            if (res.status === 401 || res.status === 403) {
              clearLocalSavedViewsCache();
              return;
            }
            const data = await res.json().catch(() => null);
            if (res.ok && data && data.ok) {
              renderSavedViewsList(data.views || []);
              showToast("Đã xóa bộ lọc đã lưu.");
            }
          } catch (_) {
            showToast("Lỗi khi xóa bộ lọc.");
          }
          return;
        }
        const applyBtn = e.target && e.target.closest ? e.target.closest("[data-apply-saved-view]") : null;
        if (applyBtn) {
          try {
            const filters = JSON.parse(applyBtn.getAttribute("data-saved-view-filters") || "{}");
            const authState = getAuthorizedAccountsState();
            let nextAccountId = String(filters.account_id || "").trim();
            if (nextAccountId && authState.loaded && !authState.ids.has(nextAccountId)) {
              nextAccountId = "";
              showToast("Đã bỏ bộ lọc tài khoản không còn quyền truy cập.");
            }
            pkRoot.setAttribute("data-channel-filter", filters.channel || "");
            pkRoot.setAttribute("data-account-filter", nextAccountId);
            pkRoot.setAttribute("data-bucket-filter", filters.bucket || "");
            pkRoot.setAttribute("data-who-filter", filters.who || "");
            pkRoot.setAttribute("data-handoff-filter", filters.handoff || "");
            pkRoot.setAttribute("data-outcome-filter", filters.outcome || "");
            pkRoot.setAttribute("data-tag-filter", filters.tag || "");
            pkRoot.setAttribute("data-search-query", filters.q || "");
            if (pkConvSearch) pkConvSearch.value = filters.q || "";
            if (pkFilterAccountSel) pkFilterAccountSel.value = nextAccountId;
            if (pkFilterHandoffSel) pkFilterHandoffSel.value = filters.handoff || "";
            if (pkFilterOutcomeSel) pkFilterOutcomeSel.value = filters.outcome || "";
            triggerBucketOrRailFilter();
          } catch (_) {
            /* ignore malformed saved filter */
          }
        }
      });
    }
    if (pkSaveViewForm) {
      let savingViewInFlight = false;
      pkSaveViewForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (savingViewInFlight || !pkSaveViewNameInp) return;
        const name = pkSaveViewNameInp.value.trim();
        if (!name) return;
        savingViewInFlight = true;
        try {
          const res = await fetch("/api/inbox/saved-views", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-CSRF-Token": pkCsrf, Accept: "application/json" },
            body: JSON.stringify({
              csrf_token: pkCsrf,
              name,
              filters: {
                channel: pkRoot.getAttribute("data-channel-filter") || "",
                account_id: pkRoot.getAttribute("data-account-filter") || "",
                bucket: pkRoot.getAttribute("data-bucket-filter") || "",
                who: pkRoot.getAttribute("data-who-filter") || "",
                handoff: pkRoot.getAttribute("data-handoff-filter") || "",
                outcome: pkRoot.getAttribute("data-outcome-filter") || "",
                tag: pkRoot.getAttribute("data-tag-filter") || "",
                q: pkRoot.getAttribute("data-search-query") || "",
              },
            }),
          });
          if (res.status === 401 || res.status === 403) {
            clearLocalSavedViewsCache();
            return;
          }
          const data = await res.json().catch(() => null);
          if (res.ok && data && data.ok) {
            pkSaveViewNameInp.value = "";
            renderSavedViewsList(data.views || []);
            showToast(`Đã lưu bộ lọc "${name}".`);
          } else {
            showToast((data && data.detail) || "Không thể lưu bộ lọc.");
          }
        } catch (_) {
          showToast("Lỗi khi lưu bộ lọc.");
        } finally {
          savingViewInFlight = false;
        }
      });
    }

    // Composer mode toggle (strictly separated Public Reply form vs Internal Note form)
    const syncComposerModeUi = () => {
      const prevScrollTop = pkMsgsBox ? pkMsgsBox.scrollTop : null;
      const isNote = composerMode === "note";
      if (pkReplyForm) pkReplyForm.hidden = isNote;
      if (pkNoteComposerForm) pkNoteComposerForm.hidden = !isNote;
      for (const btn of $$("[data-pk-composer-mode]")) {
        const active = (btn.getAttribute("data-pk-composer-mode") || "public") === composerMode;
        btn.classList.toggle("is-active", active);
        btn.setAttribute("aria-pressed", active ? "true" : "false");
      }
      renderComposerSourceBadge(
        loadedConvMeta ? (loadedConvMeta.source_refs || null) : null,
        loadedConvMeta ? (loadedConvMeta.send_block_reason || "") : "",
      );
      if (isNote) {
        restoreNoteDraftForConv(selectedConvId);
        syncNoteComposerControls();
      } else {
        syncComposerControls();
      }
      if (pkMsgsBox && prevScrollTop !== null) {
        pkMsgsBox.scrollTop = prevScrollTop;
      }
    };
    for (const btn of $$("[data-pk-composer-mode]")) {
      btn.addEventListener("click", () => {
        if (composerMode === "note" && selectedConvId) {
          saveCurrentNoteDraft(selectedConvId);
        } else if (composerMode === "public" && selectedConvId) {
          saveCurrentDraft(selectedConvId);
        }
        composerMode = (btn.getAttribute("data-pk-composer-mode") === "note") ? "note" : "public";
        syncComposerModeUi();
      });
    }
    if (pkNoteComposerInput) {
      pkNoteComposerInput.addEventListener("input", () => {
        if (selectedConvId) saveCurrentNoteDraft(selectedConvId);
      });
      pkNoteComposerInput.addEventListener("keydown", (e) => {
        if (e.isComposing) return;
        const safeEnter = Boolean($("#pk-safe-enter")?.checked);
        const shouldSubmit = safeEnter
          ? (e.key === "Enter" && (e.ctrlKey || e.metaKey))
          : (e.key === "Enter" && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey);
        if (shouldSubmit) {
          e.preventDefault();
          pkNoteComposerForm?.requestSubmit();
        }
      });
    }
    if (pkNoteComposerForm) {
      pkNoteComposerForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const noteConvId = selectedConvId;
        if (!noteConvId || !pkNoteComposerInput) return;
        if (submittingNoteConvIds.has(noteConvId)) return;
        const noteText = pkNoteComposerInput.value.trim();
        if (!noteText) return;
        submittingNoteConvIds.add(noteConvId);
        syncNoteComposerControls();
        const noteFd = new FormData();
        noteFd.set("csrf_token", pkCsrf);
        noteFd.set("note_text", noteText);
        try {
          const noteRes = await fetch(`/api/chat/${encodeURIComponent(noteConvId)}/notes`, {
            method: "POST",
            body: noteFd,
            headers: { Accept: "application/json" },
          });
          if (noteRes.status === 401 || noteRes.status === 403) {
            clearLocalNoteDraftsCache();
            clearLocalSavedViewsCache();
            if (noteRes.status === 401) {
              clearLocalReplyDraftsCache({ purgeAllStorage: true, invalidateSession: true });
            } else if (noteConvId) {
              deniedDraftConvIds.add(noteConvId);
              clearLocalReplyDraftsCache({ onlyConvId: noteConvId });
            }
            showToast("Phiên đăng nhập không hợp lệ hoặc bị thu hồi.");
            return;
          }
          const noteData = await noteRes.json().catch(() => null);
          if (noteRes.ok && noteData && noteData.ok) {
            convNoteDrafts.delete(noteConvId);
            persistNoteDraftsToStorage();
            if (selectedConvId === noteConvId) {
              pkNoteComposerInput.value = "";
              if (typeof renderCrmExtras === "function") {
                renderCrmExtras(noteData);
              } else if (typeof loadCrmExtrasForConv === "function") {
                loadCrmExtrasForConv(noteConvId);
              }
            }
            showToast("Đã lưu ghi chú nội bộ (không gửi tới khách).");
          } else {
            showToast((noteData && (noteData.detail || noteData.error)) || "Không thể lưu ghi chú nội bộ.");
          }
        } catch (_) {
          showToast("Lỗi kết nối khi lưu ghi chú nội bộ.");
        } finally {
          submittingNoteConvIds.delete(noteConvId);
          syncNoteComposerControls();
        }
      });
    }
    restoreNoteDraftForConv(selectedConvId);
    syncNoteComposerControls();

    // Custom editable tag creation
    const pkCustomTagForm = $("#pk-custom-tag-form");
    const pkCustomTagInput = $("#pk-custom-tag-input");
    const pkCustomTagColor = $("#pk-custom-tag-color");
    if (pkCustomTagForm) {
      let addingTagInFlight = false;
      pkCustomTagForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (addingTagInFlight || !selectedConvId || !pkCustomTagInput) return;
        const label = pkCustomTagInput.value.trim();
        if (!label) return;
        addingTagInFlight = true;
        const targetConvId = selectedConvId;
        const fd = new FormData();
        fd.set("csrf_token", pkCsrf);
        fd.set("tag_key", label);
        fd.set("tag_label", label);
        fd.set("tag_color", (pkCustomTagColor && pkCustomTagColor.value) || "#f59e0b");
        fd.set("action", "add");
        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/tags/toggle`, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          const data = await res.json().catch(() => null);
          if (res.ok && data && data.ok) {
            pkCustomTagInput.value = "";
            if (targetConvId === selectedConvId && typeof loadCrmExtrasForConv === "function") {
              loadCrmExtrasForConv(targetConvId);
            }
            showToast(`Đã gắn nhãn "${label}".`);
          } else {
            showToast((data && data.detail) || "Không thể gắn nhãn.");
          }
        } catch (_) {
          showToast("Lỗi kết nối khi gắn nhãn.");
        } finally {
          addingTagInFlight = false;
        }
      });
    }

    // Multi-select Bulk Assignment with Confirmation, Per-Row Version & Explicit Conflicts
    const pkBulkSelectAll = $("#pk-bulk-select-all");
    const pkBulkBar = $("#pk-bulk-assign-bar");
    const pkBulkCountEl = $("#pk-bulk-count");
    const pkBulkTargetSel = $("#pk-bulk-target-select");
    const pkBulkOpenConfirmBtn = $("#pk-bulk-assign-open-confirm");
    const pkBulkClearBtn = $("#pk-bulk-clear-selection");
    const pkBulkConfirmBox = $("#pk-bulk-confirm-box");
    const pkBulkConfirmText = $("#pk-bulk-confirm-text");
    const pkBulkConfirmCancel = $("#pk-bulk-confirm-cancel");
    const pkBulkConfirmSubmit = $("#pk-bulk-confirm-submit");
    const pkBulkConflictBox = $("#pk-bulk-conflict-box");
    let bulkAssignInFlight = false;

    const syncBulkAssignBar = () => {
      const count = bulkSelectedConvIds.size;
      if (pkBulkCountEl) pkBulkCountEl.textContent = String(count);
      if (pkBulkBar) pkBulkBar.hidden = count === 0;
      if (count === 0 && pkBulkConfirmBox) pkBulkConfirmBox.hidden = true;
      if (pkBulkSelectAll && pkConvList) {
        const allChks = Array.from(pkConvList.querySelectorAll(".pk-bulk-chk"));
        pkBulkSelectAll.checked = allChks.length > 0 && allChks.every((c) => c.checked);
      }
    };

    if (pkConvList) {
      pkConvList.addEventListener("change", (e) => {
        const chk = e.target && e.target.closest ? e.target.closest(".pk-bulk-chk") : null;
        if (!chk) return;
        const cid = chk.getAttribute("data-bulk-conv-id") || "";
        if (!cid) return;
        if (chk.checked) bulkSelectedConvIds.add(cid);
        else bulkSelectedConvIds.delete(cid);
        syncBulkAssignBar();
      });
    }
    if (pkBulkSelectAll) {
      pkBulkSelectAll.addEventListener("change", () => {
        if (!pkConvList) return;
        for (const chk of Array.from(pkConvList.querySelectorAll(".pk-bulk-chk"))) {
          const cid = chk.getAttribute("data-bulk-conv-id") || "";
          if (!cid) continue;
          chk.checked = pkBulkSelectAll.checked;
          if (chk.checked) bulkSelectedConvIds.add(cid);
          else bulkSelectedConvIds.delete(cid);
        }
        syncBulkAssignBar();
      });
    }
    if (pkBulkClearBtn) {
      pkBulkClearBtn.addEventListener("click", () => {
        bulkSelectedConvIds.clear();
        if (pkConvList) {
          for (const chk of Array.from(pkConvList.querySelectorAll(".pk-bulk-chk"))) {
            chk.checked = false;
          }
        }
        if (pkBulkConflictBox) {
          pkBulkConflictBox.hidden = true;
          pkBulkConflictBox.textContent = "";
        }
        syncBulkAssignBar();
      });
    }
    if (pkBulkOpenConfirmBtn) {
      pkBulkOpenConfirmBtn.addEventListener("click", () => {
        if (bulkSelectedConvIds.size === 0 || !pkBulkConfirmBox || !pkBulkConfirmText) return;
        const targetLabel = pkBulkTargetSel && pkBulkTargetSel.selectedOptions && pkBulkTargetSel.selectedOptions[0]
          ? pkBulkTargetSel.selectedOptions[0].textContent.trim()
          : "Sale đã chọn";
        pkBulkConfirmText.textContent = `Xác nhận giao ${bulkSelectedConvIds.size} hội thoại cho "${targetLabel}"? Thao tác này không gửi tin nhắn tới khách.`;
        pkBulkConfirmBox.hidden = false;
      });
    }
    if (pkBulkConfirmCancel) {
      pkBulkConfirmCancel.addEventListener("click", () => {
        if (pkBulkConfirmBox) pkBulkConfirmBox.hidden = true;
      });
    }
    if (pkBulkConfirmSubmit) {
      pkBulkConfirmSubmit.addEventListener("click", async () => {
        if (bulkAssignInFlight || bulkSelectedConvIds.size === 0) return;
        bulkAssignInFlight = true;
        pkBulkConfirmSubmit.disabled = true;
        const items = [];
        for (const cid of bulkSelectedConvIds) {
          const row = pkConvList ? pkConvList.querySelector(`[data-pk-conv-item="${CSS.escape(cid)}"]`) : null;
          const rawV = row ? row.getAttribute("data-conv-handoff-version") : "";
          const parsedV = rawV !== null && rawV !== "" && !Number.isNaN(Number(rawV)) ? Number(rawV) : 0;
          items.push({ conversation_id: cid, expected_handoff_version: parsedV });
        }
        const targetUid = pkBulkTargetSel ? pkBulkTargetSel.value : "__owner__";
        try {
          const res = await fetch("/api/inbox/bulk-assign", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-CSRF-Token": pkCsrf, Accept: "application/json" },
            body: JSON.stringify({
              csrf_token: pkCsrf,
              target_user_id: targetUid,
              confirmed: true,
              items,
            }),
          });
          const data = await res.json().catch(() => null);
          if (!res.ok || !data) {
            if (pkBulkConflictBox) {
              pkBulkConflictBox.textContent = (data && data.detail) || "Giao hàng loạt thất bại — giữ nguyên lựa chọn và bản nháp.";
              pkBulkConflictBox.hidden = false;
            }
            return;
          }
          // Remove only succeeded rows from selection; keep conflicted rows selected without losing drafts!
          for (const okRow of (data.assigned || [])) {
            bulkSelectedConvIds.delete(okRow.conversation_id);
            const domRow = pkConvList ? pkConvList.querySelector(`[data-pk-conv-item="${CSS.escape(okRow.conversation_id)}"]`) : null;
            if (domRow) {
              const chk = domRow.querySelector(".pk-bulk-chk");
              if (chk) chk.checked = false;
              domRow.setAttribute("data-conv-handoff", okRow.handoff_state || "");
              if (typeof okRow.handoff_version === "number") {
                domRow.setAttribute("data-conv-handoff-version", String(okRow.handoff_version));
              }
              if (okRow.assignment) {
                domRow.setAttribute("data-conv-assigned-uid", okRow.assignment.assigned_user_id || "");
                domRow.setAttribute("data-conv-assigned-name", okRow.assignment.assigned_display_name || "");
              }
            }
          }
          if (pkBulkConfirmBox) pkBulkConfirmBox.hidden = true;
          const conflicts = Array.isArray(data.conflicts) ? data.conflicts : [];
          if (conflicts.length > 0 && pkBulkConflictBox) {
            const lines = conflicts.map((cf) => {
              const extra = cf.reason === "version_conflict"
                ? ` (phiên bản ${cf.expected_version} → ${cf.current_version}${cf.current_assignee ? `, đang do ${cf.current_assignee} giữ` : ""})`
                : "";
              return `• ${cf.conversation_id}: ${cf.message || cf.reason}${extra}`;
            });
            pkBulkConflictBox.textContent = `Đã giao ${data.assigned_count || 0} hội thoại; ${conflicts.length} xung đột (giữ nguyên chọn & bản nháp): ${lines.join(" | ")}`;
            pkBulkConflictBox.hidden = false;
          } else if (pkBulkConflictBox) {
            pkBulkConflictBox.hidden = true;
            pkBulkConflictBox.textContent = "";
            showToast(`Đã giao thành công ${data.assigned_count || 0} hội thoại (không gửi tin khách).`);
          }
          syncBulkAssignBar();
          pollInboxRealtime({ skipActiveConvReload: true });
        } catch (_) {
          if (pkBulkConflictBox) {
            pkBulkConflictBox.textContent = "Lỗi mạng khi giao hàng loạt — giữ nguyên lựa chọn và bản nháp.";
            pkBulkConflictBox.hidden = false;
          }
        } finally {
          bulkAssignInFlight = false;
          pkBulkConfirmSubmit.disabled = false;
        }
      });
    }

    const loadMoreInboxConvs = async () => {
      if (!inboxHasMoreConvs || isLoadingMoreConvs) return;
      isLoadingMoreConvs = true;
      if (pkLoadMoreBtn) {
        pkLoadMoreBtn.disabled = true;
        pkLoadMoreBtn.textContent = "Đang tải thêm...";
      }
      inboxListLimit += 60;
      try {
        await pollInboxRealtime();
      } finally {
        isLoadingMoreConvs = false;
        if (pkLoadMoreBtn) {
          pkLoadMoreBtn.disabled = false;
          pkLoadMoreBtn.textContent = "Tải thêm hội thoại cũ ↓";
        }
      }
    };
    if (pkLoadMoreBtn) {
      pkLoadMoreBtn.addEventListener("click", loadMoreInboxConvs);
    }
    if (pkConvList && typeof pkConvList.addEventListener === "function") {
      pkConvList.addEventListener("scroll", () => {
        const remain = (pkConvList.scrollHeight || 0) - (pkConvList.scrollTop || 0) - (pkConvList.clientHeight || 0);
        if (remain < 100 && inboxHasMoreConvs && !isLoadingMoreConvs) {
          loadMoreInboxConvs();
        }
      });
    }

    const vietqrDialog = $("#vietqr-deposit-dialog");
    const vietqrForm = $("#vietqr-deposit-form");
    const vietqrAmtInp = $("#vietqr-amount-inp");
    const vietqrStatus = $("#vietqr-status-msg");
    const vietqrImg = $("#vietqr-result-img");
    const vietqrAttachBtn = $("#vietqr-attach-chat-btn");
    let latestVietqrResult = null;

    for (const preBtn of $$("[data-vietqr-preset]")) {
      preBtn.addEventListener("click", () => {
        if (vietqrAmtInp) vietqrAmtInp.value = preBtn.getAttribute("data-vietqr-preset") || "500000";
      });
    }

    if (vietqrForm) {
      vietqrForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const targetConvId = selectedConvId;
        if (!targetConvId) {
          showToast("Hãy chọn 1 hội thoại bên trái trước khi sinh phiếu cọc.");
          return;
        }
        if (vietqrStatus) vietqrStatus.textContent = "Đang kiểm giá kho & sinh mã VietQR chuẩn EMVCo...";
        const fd = new FormData(vietqrForm);
        fd.set("csrf_token", pkCsrf);
        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(targetConvId)}/vietqr-deposit`, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          const data = await res.json();
          if (targetConvId !== selectedConvId) return;
          if (res.ok && data && data.ok && data.media_asset) {
            latestVietqrResult = { ...data, conversation_id: targetConvId };
            if (vietqrStatus) vietqrStatus.textContent = `Đã tạo phiếu cọc ${data.memo} thành công!`;
            if (vietqrImg) {
              vietqrImg.src = data.media_asset.url;
              vietqrImg.hidden = false;
            }
            if (vietqrAttachBtn) vietqrAttachBtn.hidden = false;
            loadCrmExtrasForConv(targetConvId);
          } else if (vietqrStatus) {
            vietqrStatus.textContent = (data && data.error) || "Chưa tạo được mã VietQR.";
          }
        } catch (_) {
          if (targetConvId === selectedConvId && vietqrStatus) {
            vietqrStatus.textContent = "Lỗi kết nối khi sinh mã VietQR.";
          }
        }
      });
    }

    if (vietqrAttachBtn) {
      vietqrAttachBtn.addEventListener("click", () => {
        if (!latestVietqrResult || !latestVietqrResult.media_asset) return;
        if (latestVietqrResult.conversation_id && latestVietqrResult.conversation_id !== selectedConvId) {
          showToast("Phiếu cọc này thuộc hội thoại khác — vui lòng sinh lại cho khách hiện tại.");
          return;
        }
        if (!isConvReadyForSend(selectedConvId)) {
          showToast("Hội thoại chưa tải xong — chưa thể đính kèm phiếu cọc.");
          return;
        }
        window.__attachMediaToInbox(latestVietqrResult.media_asset);
        if (pkReplyInput) {
          pkReplyInput.value = latestVietqrResult.caption_text || "";
          saveCurrentDraft(selectedConvId);
          pkReplyInput.focus();
        }
        if (vietqrDialog && vietqrDialog.open) vietqrDialog.close();
      });
    }

    if (stockAlerts) {
      loadStockAlerts();
      setInterval(loadStockAlerts, 90000);
      document.addEventListener("visibilitychange", () => { if (!document.hidden) loadStockAlerts(); });
    }
    setInterval(() => {
      if (selectedConvId && !document.hidden && !inMobileList() && Date.now() - lastTypingHeartbeatAt >= 5000) {
        sendPresenceHeartbeat(false);
      }
    }, 15000);
    let streamOnline = false;
    let fallbackTicks = 0;
    setInterval(() => {
      if (document.hidden || (streamOnline && ++fallbackTicks < 4)) return;
      fallbackTicks = 0;
      return pollInboxRealtime();
    }, 2500);

    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
      document.addEventListener("visibilitychange", () => {
        if (!document.hidden) pollInboxRealtime();
      });
    }

    // Keep a periodic snapshot even with SSE, and resume frequent polling on disconnect.
    if (typeof EventSource === "function") {
      try {
        let ssePollTimer = null;
        let ssePendingSameConv = false;
        let sseRefreshing = false;
        let sseDirty = false;
        const inboxSse = new EventSource("/api/inbox/stream");
        inboxSse.addEventListener("error", () => { streamOnline = false; });
        inboxSse.addEventListener("message", (ev) => {
          let payload = null;
          try {
            payload = JSON.parse(ev.data || "{}");
            if (payload && payload.type === "connected") {
              streamOnline = true;
              fallbackTicks = 0;
              if (!document.hidden) pollInboxRealtime();
              return;
            }
            if (payload && payload.type === "auth_revoked") {
              streamOnline = false;
              try { inboxSse.close(); } catch (_) {}
              invalidateSalesContextAndAi("Phiên đăng nhập đã hết hạn hoặc bị thu hồi.", true);
              const msgEl = document.getElementById("pk-live-messages");
              const listEl = document.getElementById("pk-conv-list");
              if (msgEl) msgEl.textContent = "";
              if (listEl) listEl.textContent = "";
              window.location.assign("/login?msg=" + encodeURIComponent("Phiên đăng nhập đã hết hạn hoặc bị thu hồi."));
              return;
            }
            if (payload && payload.type === "resync") {
              loadedLatestCursor = "";
            }
          } catch (_) {}
          if (document.hidden) return;
          const evtCid = payload && payload.conv_id ? String(payload.conv_id) : "";
          if (!evtCid || (selectedConvId && evtCid === selectedConvId)) {
            ssePendingSameConv = true;
          }
          sseDirty = true;
          if (ssePollTimer !== null || sseRefreshing) return;
          const runSseRefresh = async () => {
            ssePollTimer = null;
            if (document.hidden) return;
            sseRefreshing = true;
            sseDirty = false;
            const refreshActive = ssePendingSameConv;
            ssePendingSameConv = false;
            try {
              const list = pollInboxRealtime({ skipActiveConvReload: true });
              if (refreshActive && selectedConvId && !isLoadingConv) {
                const current = loadSelectedConversation(selectedConvId, false);
                loadCrmExtrasForConv(selectedConvId);
                await current;
              } else if (refreshActive && isLoadingConv) {
                ssePendingSameConv = true;
                sseDirty = true;
              }
              await list;
            } finally {
              sseRefreshing = false;
              if (sseDirty && !document.hidden) {
                ssePollTimer = setTimeout(runSseRefresh, isLoadingConv ? 500 : 40);
              }
            }
          };
          if (typeof setTimeout === "function") {
            ssePollTimer = setTimeout(runSseRefresh, 40);
          } else {
            runSseRefresh();
          }
        });
        if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
          window.addEventListener("beforeunload", () => {
            try { inboxSse.close(); } catch (_) {}
          });
        }
      } catch (_) {}
    }
  }

  /* ==================== Global Real-Time Synchronizer & 7-Day Startup Sync Pill ==================== */
  const globalSyncPill = $("#global-sync-pill");
  const globalSyncDot = $("#global-sync-dot");
  const globalSyncText = $("#global-sync-text");
  const renderGlobalSyncStatus = (syncData) => {
    if (!globalSyncPill || !syncData || typeof syncData !== "object") return;
    const isSyncing = Boolean(syncData.running) || syncData.phase === "SYNCING";
    globalSyncPill.classList.toggle("is-syncing", isSyncing);
    if (globalSyncDot) {
      globalSyncDot.classList.toggle("syncing", isSyncing);
      globalSyncDot.classList.toggle("active", !isSyncing && syncData.phase === "SYNCED");
    }
    if (globalSyncText) {
      if (isSyncing) {
        const done = Number(syncData.completed_sources || 0);
        const tot = Number(syncData.total_sources || 0);
        globalSyncText.textContent = tot > 0 ? `Đang đồng bộ 7N (${done}/${tot})...` : "Đang đồng bộ 7N...";
      } else if (syncData.phase === "SYNCED") {
        globalSyncText.textContent = `Đã đồng bộ ${syncData.lookback_days || 7} ngày`;
      } else if (syncData.phase === "PARTIAL_ERROR") {
        globalSyncText.textContent = "Đồng bộ 7N (cần kiểm tra)";
      } else {
        globalSyncText.textContent = `Đồng bộ ${syncData.lookback_days || 7} ngày`;
      }
    }
    const convs = Number(syncData.conversations_synced || 0);
    const msgs = Number(syncData.messages_synced || 0);
    globalSyncPill.title = `Lịch sử 7 ngày: ${convs} hội thoại · ${msgs} tin nhắn (bấm để đồng bộ lại ngay)`;
  };

  const refreshSyncStatus = () => {
    if (!globalSyncPill) return;
    fetch("/api/sync/status", { headers: { Accept: "application/json" }, cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (d && d.ok && d.sync) renderGlobalSyncStatus(d.sync);
      })
      .catch(() => {});
  };

  if (globalSyncPill) {
    refreshSyncStatus();
    globalSyncPill.addEventListener("click", async () => {
      const topbar = $("header.topbar");
      const csrfVal = (topbar && topbar.getAttribute("data-global-csrf")) || "";
      const fd = new FormData();
      fd.set("csrf_token", csrfVal);
      fd.set("lookback_days", "7");
      globalSyncPill.disabled = true;
      try {
        const res = await fetch("/api/sync/trigger", {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const data = await res.json().catch(() => null);
        if (res.ok && data && data.sync) {
          renderGlobalSyncStatus(data.sync);
          showToast("Đã kích hoạt đồng bộ lại lịch sử 7 ngày trên toàn bộ kênh!");
        }
      } catch (_) {
        showToast("Không thể kích hoạt đồng bộ lúc này.");
      } finally {
        globalSyncPill.disabled = false;
      }
    });
  }

  const globalRtPill = $("#global-rt-pill");
  if (globalRtPill) {
    const rtDot = $("#global-rt-dot");
    const rtText = $("#global-rt-text");
    const badgeAcc = $("#rail-badge-accounts");
    const badgeLeads = $("#rail-badge-leads");
    const badgeInbox = $("#rail-badge-inbox");
    const badgeSystem = $("#rail-badge-system");

    const knownSignatures = {};

    const isUserBusyEditing = () => {
      if (document.querySelector("dialog[open]")) return true;
      const active = document.activeElement;
      if (active && ["INPUT", "TEXTAREA", "SELECT"].includes(active.tagName)) return true;
      if (document.querySelector(".action-more[open]")) return true;
      return false;
    };

    const hotSwapRealtimeRegion = async (regionKey) => {
      if (regionKey === "leads" && document.querySelector('#leads-table-container[data-json-live="1"]')) {
        return;
      }
      if (regionKey === "publish") {
        const moreBtn = document.querySelector("#pub-plans-load-more-btn");
        const curOff = Number((moreBtn && moreBtn.getAttribute("data-next-offset")) || "40");
        const srch = document.querySelector("#pub-history-search-inp");
        if (curOff > 40 || (srch && srch.value.trim())) return;
      }
      if (typeof DOMParser !== "function" || isUserBusyEditing()) return;
      const currentEl = document.querySelector(`[data-realtime-region="${regionKey}"]`);
      if (!currentEl) return;
      try {
        const res = await fetch(window.location.href, {
          signal: AbortSignal.timeout(10000),
          headers: { Accept: "text/html" },
          cache: "no-store",
        });
        if (!res.ok) return;
        const html = await res.text();
        const doc = new DOMParser().parseFromString(html, "text/html");
        const freshEl = doc.querySelector(`[data-realtime-region="${regionKey}"]`);
        if (freshEl && !isUserBusyEditing()) {
          currentEl.replaceChildren(...Array.from(freshEl.childNodes).map((n) => document.importNode(n, true)));
          return true;
        }
      } catch (_) {
        /* ignore transient swap error */
      }
    };

    const refreshAccountQuotasInPlace = async () => {
      if (!$("#accounts-live-root")) return;
      try {
        const res = await fetch("/api/health", {
          signal: AbortSignal.timeout(10000),
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        if (!res.ok) return;
        const data = await res.json();
        for (const a of data.accounts || []) {
          const strip = document.querySelector(`[data-acc-quota-strip="${CSS.escape(a.id)}"]`);
          if (!strip) continue;
          const hourEl = strip.querySelector("[data-acc-hour-quota]");
          if (hourEl) hourEl.textContent = `${a.comments_last_hour}/${a.max_comments_per_hour}`;
          const cmtEl = strip.querySelector("[data-acc-cmt-quota]");
          if (cmtEl) cmtEl.textContent = `${a.comments_sent_today}/${a.max_comments_per_day}`;
          const postEl = strip.querySelector("[data-acc-post-quota]");
          if (postEl) postEl.textContent = `${a.posts_sent_today}/${a.max_posts_per_day}`;
          for (const bar of strip.querySelectorAll(".quota-bar-fill")) {
            const isPost = bar.classList.contains("is-post");
            const used = isPost ? a.posts_sent_today : a.comments_sent_today;
            const cap = isPost ? a.max_posts_per_day : a.max_comments_per_day;
            bar.style.width = (cap ? Math.min(100, Math.floor(100 * used / cap)) : 0) + "%";
          }
        }
        return true;
      } catch (_) {
        /* ignore */
      }
    };

    const stopDialog = $("#stop-all-dialog");
    const syncStopState = (stopped, version) => {
      if (!stopDialog || typeof stopped !== "boolean" || !version) return;
      const form = stopDialog.querySelector('form[method="post"]');
      const changed = form.elements.stop_version.value !== version || form.elements.enabled.value !== String(!stopped);
      const badge = $("#stop-all-state");
      if (!changed && !badge.classList.contains("badge-warn")) return;
      if (changed && stopDialog.open) {
        stopDialog.close();
        showToast("Trạng thái đã đổi. Vui lòng xác nhận lại.");
      }
      form.elements.stop_version.value = version;
      form.elements.enabled.value = String(!stopped);
      badge.textContent = stopped ? "STOP_ALL" : "Cho phép gửi";
      badge.className = stopped ? "badge badge-danger" : "badge badge-ok";
      const trigger = $('[data-open-dialog="stop-all-dialog"]');
      const confirm = form.querySelector("button");
      confirm.disabled = false;
      trigger.className = "btn btn-sm " + (stopped ? "btn-ok" : "btn-danger");
      confirm.className = "btn " + (stopped ? "btn-ok" : "btn-danger");
      trigger.textContent = stopped ? "Bật chạy lại" : "Tạm dừng khẩn cấp";
      confirm.textContent = stopped ? "Xác nhận cho chạy" : "Xác nhận tạm dừng ngay";
      $("#stop-all-dialog-title").textContent = stopped ? "Cho phép hệ thống gửi trở lại?" : "Tạm dừng khẩn cấp toàn hệ thống?";
      $("#resume-description").hidden = !stopped;
      $("#stop-description").hidden = stopped;
      if (changed && typeof window !== "undefined" && typeof window.dispatchEvent === "function") {
        window.dispatchEvent(new CustomEvent("citilap:stop-all-changed", { detail: { stopped: Boolean(stopped) } }));
      }
    };

    const region = document.querySelector("[data-realtime-region]:not([data-json-live='1'])");
    const scope = $("#accounts-live-root") ? "accounts" : region?.dataset.realtimeRegion || "badges";
    let pollingState = false;
    const pollGlobalState = async () => {
      if (pollingState || document.hidden) return;
      pollingState = true;
      try {
        const res = await fetch("/api/realtime/state?scope=" + encodeURIComponent(scope), {
          headers: { Accept: "application/json" },
          cache: "no-store",
          signal: AbortSignal.timeout(10000),
        });
        if (!res.ok) throw new Error("state");
        const data = await res.json();
        if (!data || !data.ok) throw new Error("state");

        syncStopState(data.stop_all, data.stop_version);
        const w = data.worker || {};
        if (rtDot) rtDot.classList.toggle("active", Boolean(w.running));
        if (rtText) {
          rtText.textContent = w.running
            ? `Auto Quét (${w.next_tick_in_seconds ?? 0}s)`
            : "Worker tắt";
        }

        const b = data.badges || {};
        if (badgeAcc && b.nav_accounts_count !== undefined) {
          badgeAcc.textContent = String(b.nav_accounts_count);
        }
        if (badgeLeads) {
          const n = Number(b.nav_pending_leads || 0);
          badgeLeads.textContent = String(n);
          badgeLeads.hidden = n <= 0;
        }
        if (badgeInbox) {
          const wCnt = Number(b.waiting_human_count || 0);
          badgeInbox.textContent = String(wCnt);
          badgeInbox.hidden = wCnt <= 0;
        }
        if (badgeSystem) {
          const uCnt = Number(b.nav_uncertain_count || 0);
          badgeSystem.textContent = String(uCnt);
          badgeSystem.hidden = uCnt <= 0;
        }

        const sigs = data.signatures || {};
        for (const [key, sigVal] of Object.entries(sigs)) {
          const prev = knownSignatures[key];
          if (prev && prev !== sigVal) {
            if (key === "accounts") {
              if (!await refreshAccountQuotasInPlace()) continue;
            } else if (!await hotSwapRealtimeRegion(key)) {
              continue;
            }
          }
          knownSignatures[key] = sigVal;
        }
      } catch (_) {
        if (rtText) rtText.textContent = "Mất kết nối";
        if (rtDot) rtDot.classList.remove("active");
        if (stopDialog) {
          const badge = $("#stop-all-state");
          badge.textContent = "Chưa xác minh";
          badge.className = "badge badge-warn";
          const form = stopDialog.querySelector('form[method="post"]');
          form.querySelector("button").disabled = form.elements.enabled.value === "false";
        }
      } finally {
        pollingState = false;
      }
    };

    pollGlobalState();
    document.addEventListener("visibilitychange", pollGlobalState);
    setInterval(pollGlobalState, 5000);

    // Unified global SSE stream across sync, worker, leads, publish & inbox
    if (typeof EventSource === "function") {
      try {
        const globalSse = new EventSource("/api/realtime/stream");
        globalSse.addEventListener("message", (ev) => {
          try {
            const payload = JSON.parse(ev.data || "{}");
            if (!payload || typeof payload !== "object") return;
            if (payload.type === "resync") {
              refreshSyncStatus();
              pollGlobalState();
            }
            if (payload.type === "connected" && payload.data && payload.data.sync) {
              renderGlobalSyncStatus(payload.data.sync);
              return;
            }
            if (payload.topic === "sync" && payload.data) {
              renderGlobalSyncStatus(payload.data);
              return;
            }
            if (typeof window !== "undefined" && typeof window.dispatchEvent === "function") {
              window.dispatchEvent(new CustomEvent("citilap:realtime-event", { detail: payload }));
            }
            if (
              payload.topic === "worker" ||
              payload.topic === "leads" ||
              payload.topic === "publish" ||
              payload.topic === "ai_hub"
            ) {
              pollGlobalState();
            }
          } catch (_) {}
        });
        if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
          window.addEventListener("beforeunload", () => {
            try { globalSse.close(); } catch (_) {}
          });
        }
      } catch (_) {}
    }
  }

  /* ==================== Shared Folder-Based Media Library & Publish Live Preview ==================== */
  const mediaDialog = $("#media-library-dialog");
  if (mediaDialog) {
    const mediaCsrf = mediaDialog.getAttribute("data-csrf") || "";
    const folderListEl = $("#media-folder-list");
    const newFolderForm = $("#media-new-folder-form");
    const newFolderName = $("#media-new-folder-name");
    const uploadForm = $("#media-upload-form");
    const uploadFilesInp = $("#media-upload-files");
    const uploadFolderInp = $("#media-upload-folder-id");
    const uploadSkuInp = $("#media-upload-sku");
    const uploadStatus = $("#media-upload-status");
    const mediaSearchInp = $("#media-search-inp");
    const assetsGrid = $("#media-assets-grid");

    let activeFolderId = "ALL";
    let targetContext = "inbox"; // inbox | publish

    const pubMediaHidden = $("#pub-media-ids-input");
    const pubMediaTray = $("#pub-attached-media-tray");
    const pubAttachedMedia = new Map();

    const syncPubMediaTray = () => {
      const ids = Array.from(pubAttachedMedia.keys());
      if (pubMediaHidden) pubMediaHidden.value = ids.join(",");
      const extraPreviewBox = $("#pub-preview-extra-photos");
      if (extraPreviewBox) {
        extraPreviewBox.replaceChildren();
        extraPreviewBox.hidden = ids.length === 0;
        for (const [mid, mAsset] of pubAttachedMedia.entries()) {
          const pImg = document.createElement("img");
          pImg.src = mAsset.url;
          pImg.alt = mAsset.title || mid;
          pImg.loading = "lazy";
          extraPreviewBox.appendChild(pImg);
        }
      }
      if (!pubMediaTray) return;
      pubMediaTray.replaceChildren();
      pubMediaTray.hidden = ids.length === 0;
      for (const [id, asset] of pubAttachedMedia.entries()) {
        const chip = document.createElement("div");
        chip.className = "pk-media-chip";
        const im = document.createElement("img");
        im.src = asset.url;
        im.alt = asset.title || id;
        im.width = 28;
        im.height = 28;
        const sp = document.createElement("span");
        sp.textContent = asset.title || id;
        const rm = document.createElement("button");
        rm.type = "button";
        rm.className = "btn btn-sm";
        rm.style.padding = "1px 5px";
        rm.textContent = "×";
        rm.addEventListener("click", () => {
          pubAttachedMedia.delete(id);
          syncPubMediaTray();
        });
        chip.append(im, sp, rm);
        pubMediaTray.appendChild(chip);
      }
    };

    window.__attachMediaToPublish = (asset) => {
      if (!asset || !asset.id || pubAttachedMedia.size >= 4) return;
      pubAttachedMedia.set(asset.id, asset);
      syncPubMediaTray();
    };

    const loadMediaLibrary = async () => {
      try {
        const params = new URLSearchParams({
          folder_id: activeFolderId,
          q: mediaSearchInp ? mediaSearchInp.value.trim() : "",
        });
        const res = await fetch(`/api/media/library?${params.toString()}`, {
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        if (!res.ok) return;
        const data = await res.json();
        if (folderListEl && Array.isArray(data.folders)) {
          folderListEl.replaceChildren();
          const allBtn = document.createElement("button");
          allBtn.type = "button";
          allBtn.className = `media-folder-btn ${activeFolderId === "ALL" ? "is-active" : ""}`;
          allBtn.textContent = `Tất cả ảnh (${data.total_assets || 0})`;
          allBtn.addEventListener("click", () => {
            activeFolderId = "ALL";
            loadMediaLibrary();
          });
          folderListEl.appendChild(allBtn);

          for (const fld of data.folders) {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = `media-folder-btn ${activeFolderId === fld.id ? "is-active" : ""}`;
            const dot = document.createElement("span");
            dot.className = "brain-cat-dot";
            dot.style.background = fld.color || "#f59e0b";
            const nm = document.createElement("span");
            nm.style.flex = "1";
            nm.style.textAlign = "start";
            nm.textContent = fld.name;
            const cnt = document.createElement("small");
            cnt.textContent = String(fld.count || 0);
            btn.append(dot, nm, cnt);
            btn.addEventListener("click", () => {
              activeFolderId = fld.id;
              if (uploadFolderInp) uploadFolderInp.value = fld.id;
              loadMediaLibrary();
            });
            folderListEl.appendChild(btn);
          }
          if (uploadFolderInp && (!uploadFolderInp.value || activeFolderId !== "ALL")) {
            if (activeFolderId !== "ALL") uploadFolderInp.value = activeFolderId;
            else if (data.folders[0]) uploadFolderInp.value = data.folders[0].id;
          }
        }

        if (assetsGrid) {
          assetsGrid.replaceChildren();
          const assets = Array.isArray(data.assets) ? data.assets : [];
          if (!assets.length) {
            const emptyP = document.createElement("p");
            emptyP.style.color = "var(--muted)";
            emptyP.style.fontSize = "12.5px";
            emptyP.textContent = "Thư mục này chưa có ảnh. Bấm '+ Tải ảnh lên thư mục' ở trên để thêm ảnh!";
            assetsGrid.appendChild(emptyP);
          } else {
            for (const a of assets) {
              const card = document.createElement("div");
              card.className = "media-asset-card";
              const img = document.createElement("img");
              img.src = a.url;
              img.alt = a.title;
              img.width = 200;
              img.height = 150;
              img.loading = "lazy";

              const body = document.createElement("div");
              body.className = "media-asset-body";
              const titleDiv = document.createElement("div");
              titleDiv.style.fontWeight = "600";
              titleDiv.style.overflow = "hidden";
              titleDiv.style.textOverflow = "ellipsis";
              titleDiv.style.whiteSpace = "nowrap";
              titleDiv.textContent = a.sku ? `[${a.sku}] ${a.title}` : a.title;

              const actRow = document.createElement("div");
              actRow.className = "inline-row";
              actRow.style.justifyContent = "space-between";
              const pickBtn = document.createElement("button");
              pickBtn.type = "button";
              pickBtn.className = "btn btn-primary btn-sm";
              pickBtn.style.padding = "3px 7px";
              pickBtn.textContent = "+ Đính kèm";
              pickBtn.addEventListener("click", () => {
                if (targetContext === "publish") {
                  if (pubAttachedMedia.size >= 4) {
                    showToast("Tối đa 4 ảnh cho mỗi bài đăng.");
                    return;
                  }
                  pubAttachedMedia.set(a.id, a);
                  syncPubMediaTray();
                  showToast(`Đã đính kèm ảnh "${a.title}" vào bài đăng!`);
                } else if (typeof window.__attachMediaToInbox === "function") {
                  window.__attachMediaToInbox(a);
                }
                mediaDialog.close();
              });

              const delBtn = document.createElement("button");
              delBtn.type = "button";
              delBtn.className = "btn btn-sm";
              delBtn.style.padding = "3px 6px";
              delBtn.textContent = "Xóa";
              delBtn.addEventListener("click", async () => {
                const fd = new FormData();
                fd.set("csrf_token", mediaCsrf);
                const r = await fetch(`/api/media/assets/${encodeURIComponent(a.id)}/delete`, {
                  method: "POST",
                  body: fd,
                  headers: { Accept: "application/json" },
                });
                if (r.ok) loadMediaLibrary();
              });

              actRow.append(pickBtn, delBtn);
              body.append(titleDiv, actRow);
              card.append(img, body);
              assetsGrid.appendChild(card);
            }
          }
        }
      } catch (_) {
        /* ignore */
      }
    };

    for (const openBtn of $$("[data-open-media-library]")) {
      openBtn.addEventListener("click", () => {
        targetContext = openBtn.getAttribute("data-open-media-library") || "inbox";
        if (typeof mediaDialog.showModal === "function") mediaDialog.showModal();
        loadMediaLibrary();
      });
    }

    if (newFolderForm && newFolderName) {
      newFolderForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const nameVal = newFolderName.value.trim();
        if (!nameVal) return;
        const fd = new FormData();
        fd.set("csrf_token", mediaCsrf);
        fd.set("name", nameVal);
        const res = await fetch("/api/media/folders", {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        if (res.ok) {
          const data = await res.json();
          newFolderName.value = "";
          if (data && data.folder) activeFolderId = data.folder.id;
          loadMediaLibrary();
          showToast(`Đã tạo thư mục "${nameVal}"!`);
        }
      });
    }

    if (uploadFilesInp && uploadForm) {
      uploadFilesInp.addEventListener("change", async () => {
        if (!uploadFilesInp.files || !uploadFilesInp.files.length) return;
        if (uploadStatus) uploadStatus.textContent = "Đang tải ảnh lên...";
        const fd = new FormData();
        fd.set("csrf_token", mediaCsrf);
        fd.set("folder_id", (uploadFolderInp && uploadFolderInp.value) || activeFolderId);
        fd.set("sku", uploadSkuInp ? uploadSkuInp.value.trim() : "");
        for (const f of Array.from(uploadFilesInp.files)) {
          fd.append("files", f);
        }
        try {
          const res = await fetch("/api/media/upload", {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          const data = await res.json();
          if (res.ok && data && data.ok) {
            const upList = Array.isArray(data.uploaded) ? data.uploaded : [];
            const origTotal = upList.reduce((acc, x) => acc + (Number(x.original_size_bytes) || 0), 0);
            const newTotal = upList.reduce((acc, x) => acc + (Number(x.size_bytes) || 0), 0);
            const savedPct = origTotal > 0 ? Math.max(0, Math.round((1 - newTotal / origTotal) * 100)) : 0;
            const sizeKb = Math.max(1, Math.round(newTotal / 1024));
            if (uploadStatus) {
              uploadStatus.textContent = savedPct > 0
                ? `Đã tải & nén ${upList.length} ảnh (${sizeKb} KB · giảm ${savedPct}%)!`
                : `Đã tải ${upList.length} ảnh (${sizeKb} KB)!`;
            }
            uploadFilesInp.value = "";
            loadMediaLibrary();
          } else {
            if (uploadStatus) uploadStatus.textContent = (data && data.errors && data.errors[0]) || "Lỗi tải ảnh.";
          }
        } catch (_) {
          if (uploadStatus) uploadStatus.textContent = "Lỗi kết nối khi tải ảnh.";
        }
      });
    }

    if (mediaSearchInp) {
      mediaSearchInp.addEventListener("input", loadMediaLibrary);
    }
  }

  /* Live Post & Spec-Card Preview on /publish */
  const pubPreviewBox = $("#pub-live-preview-box");
  const pubPreviewEmpty = $("#pub-preview-empty-state");
  const pubPreviewReady = $("#pub-preview-ready-body");
  const pubPreviewText = $("#pub-live-preview-text");
  const pubSpecCardWrap = $("#pub-speccard-preview-wrap");
  const pubSpecCardImg = $("#pub-speccard-preview-img");
  const pubIntroSel = $("#pub-intro-tpl");
  const pubOutroSel = $("#pub-outro-tpl");
  const pubAttachSc = $("#pub-attach-speccard");
  if (pubPreviewBox && skuHiddenInput) {
    const pubFormEl = $("#publish-create-form");
    const pubCsrfInput = pubFormEl ? pubFormEl.querySelector('input[name="csrf_token"]') : null;
    const pubAccSel = $("#pub-account");

    const refreshPublishPreview = async () => {
      const skusCsv = skuHiddenInput.value.trim();
      if (!skusCsv) {
        if (pubPreviewEmpty) pubPreviewEmpty.hidden = false;
        if (pubPreviewReady) pubPreviewReady.hidden = true;
        return;
      }
      const fd = new FormData();
      fd.set("csrf_token", pubCsrfInput ? pubCsrfInput.value : "");
      fd.set("account_id", pubAccSel ? pubAccSel.value : "acc_sale_1");
      fd.set("skus_csv", skusCsv);
      if (pubIntroSel) fd.set("intro_template_id", pubIntroSel.value);
      if (pubOutroSel) fd.set("outro_template_id", pubOutroSel.value);
      try {
        const res = await fetch("/api/publish-plans/preview", {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const data = await res.json();
        if (res.ok && data && data.ok) {
          if (pubPreviewEmpty) pubPreviewEmpty.hidden = true;
          if (pubPreviewReady) pubPreviewReady.hidden = false;
          if (pubPreviewText) pubPreviewText.textContent = data.rendered_text || "";
          if (pubSpecCardWrap && pubSpecCardImg) {
            const showCard = !pubAttachSc || pubAttachSc.checked;
            pubSpecCardWrap.hidden = !showCard;
            if (showCard && data.spec_card_url) {
              pubSpecCardImg.src = data.spec_card_url;
            }
          }
        }
      } catch (_) {
        /* ignore */
      }
    };

    skuHiddenInput.addEventListener("change", refreshPublishPreview);
    if (pubIntroSel) pubIntroSel.addEventListener("change", refreshPublishPreview);
    if (pubOutroSel) pubOutroSel.addEventListener("change", refreshPublishPreview);
    if (pubAccSel) pubAccSel.addEventListener("change", refreshPublishPreview);
    if (pubAttachSc) {
      pubAttachSc.addEventListener("change", () => {
        if (pubSpecCardWrap) pubSpecCardWrap.hidden = !pubAttachSc.checked;
      });
    }
  }

  /* Publish History Filter Tabs, Instant Search & Pagination (/publish) */
  const pubRegion = $("#publish-plans-live-region");
  if (pubRegion) {
    let activePlanGroupFilter = "ALL";
    const applyPlanCardFilters = () => {
      const qInp = $("#pub-history-search-inp");
      const qStr = (qInp ? qInp.value : "").trim().toLowerCase();
      for (const card of $$("[data-pub-plan-card]", pubRegion)) {
        const grp = card.getAttribute("data-plan-group") || "QUEUED";
        const hay = card.getAttribute("data-plan-search") || "";
        const matchGrp = activePlanGroupFilter === "ALL" || grp === activePlanGroupFilter;
        const matchQ = !qStr || hay.includes(qStr);
        card.hidden = !(matchGrp && matchQ);
      }
    };

    pubRegion.addEventListener("click", async (ev) => {
      const tab = ev.target && ev.target.closest ? ev.target.closest("[data-pub-plan-filter]") : null;
      if (tab) {
        activePlanGroupFilter = tab.getAttribute("data-pub-plan-filter") || "ALL";
        for (const b of $$("[data-pub-plan-filter]", pubRegion)) {
          b.classList.toggle("is-active", (b.getAttribute("data-pub-plan-filter") || "ALL") === activePlanGroupFilter);
        }
        applyPlanCardFilters();
        return;
      }

      const moreBtn = ev.target && ev.target.closest ? ev.target.closest("#pub-plans-load-more-btn") : null;
      if (moreBtn) {
        const listEl = $("#pub-plan-list");
        const moreWrap = $("#pub-plans-load-more-wrap");
        const offsetVal = Number(moreBtn.getAttribute("data-next-offset") || "40");
        moreBtn.disabled = true;
        moreBtn.textContent = "Đang tải thêm...";
        try {
          const res = await fetch(`/api/publish-plans/items?offset=${encodeURIComponent(String(offsetVal))}&limit=40`, {
            headers: { Accept: "application/json" },
            cache: "no-store",
          });
          const data = await res.json();
          if (res.ok && data && data.ok && Array.isArray(data.items) && listEl) {
            for (const item of data.items) {
              if (listEl.querySelector(`[data-pub-plan-card="${CSS.escape(item.id)}"]`)) continue;
              const art = document.createElement("article");
              art.className = "pub-plan-card";
              const stGrp = item.status === "APPROVED"
                ? "APPROVED"
                : (item.status === "PENDING_APPROVAL" || item.status === "SUBMITTED")
                  ? "PENDING_APPROVAL"
                  : (item.needs_sold_out_sync || item.can_retry || item.status === "REJECTED" || item.status === "BLOCKED_CATALOG_CHANGED")
                    ? "ATTENTION"
                    : "QUEUED";
              art.setAttribute("data-pub-plan-card", item.id);
              art.setAttribute("data-plan-group", stGrp);
              art.setAttribute("data-plan-search", `${item.id} ${item.account_id} ${item.target_name} ${(item.rendered_text || "").slice(0, 200)}`.toLowerCase());

              const head = document.createElement("div");
              head.className = "pub-plan-card-head";
              const left = document.createElement("div");
              const topLine = document.createElement("div");
              topLine.className = "inline-row";
              topLine.style.gap = "6px";
              topLine.style.flexWrap = "wrap";
              const tType = document.createElement("span");
              tType.className = "badge badge-neutral";
              tType.textContent = item.target_type === "GROUP" ? "Group" : "Fanpage";
              const tName = document.createElement("strong");
              tName.textContent = item.target_name || item.target_id;
              const pidCode = document.createElement("code");
              pidCode.style.fontSize = "11px";
              pidCode.textContent = item.id;
              topLine.append(tType, tName, pidCode);

              const subLine = document.createElement("div");
              subLine.style.fontSize = "11.5px";
              subLine.style.color = "var(--muted)";
              subLine.style.marginTop = "2px";
              subLine.textContent = `Nick: ${item.account_id}`;
              if (item.external_post_url) {
                const aExt = document.createElement("a");
                aExt.href = item.external_post_url;
                aExt.target = "_blank";
                aExt.rel = "noopener noreferrer";
                aExt.textContent = " · Xem bài đã đăng ↗";
                subLine.appendChild(aExt);
              }
              left.append(topLine, subLine);

              const right = document.createElement("div");
              right.style.textAlign = "end";
              const stBadge = document.createElement("span");
              stBadge.className = `badge badge-${item.status_badge || "neutral"}`;
              stBadge.textContent = item.status_label || item.status;
              right.appendChild(stBadge);
              if (item.task_label) {
                const br = document.createElement("br");
                const tkBadge = document.createElement("span");
                tkBadge.className = `badge badge-${item.task_badge || "neutral"}`;
                tkBadge.style.marginTop = "4px";
                tkBadge.textContent = item.task_label;
                right.append(br, tkBadge);
              }
              head.append(left, right);
              art.appendChild(head);

              if (item.needs_sold_out_sync && Array.isArray(item.sold_out_skus) && item.sold_out_skus.length) {
                const soWrap = document.createElement("div");
                soWrap.style.marginTop = "6px";
                const soBd = document.createElement("span");
                soBd.className = "badge badge-danger";
                soBd.textContent = `Đã bán: ${item.sold_out_skus.join(", ")}`;
                soWrap.appendChild(soBd);
                art.appendChild(soWrap);
              }

              const snip = document.createElement("div");
              snip.className = "pre-box pub-plan-snippet";
              snip.textContent = (item.rendered_text || "").slice(0, 280);
              art.appendChild(snip);

              if (item.needs_sold_out_sync) {
                const actRow = document.createElement("div");
                actRow.className = "pub-plan-actions";
                const soBtn = document.createElement("button");
                soBtn.type = "button";
                soBtn.className = "btn btn-primary btn-sm";
                soBtn.setAttribute("data-soldout-plan", item.id);
                soBtn.textContent = "Báo Đã bán & Gợi ý mẫu sẵn";
                actRow.appendChild(soBtn);
                art.appendChild(actRow);
              }
              listEl.appendChild(art);
            }
            moreBtn.setAttribute("data-next-offset", String(data.next_offset || (offsetVal + data.items.length)));
            if (moreWrap) moreWrap.hidden = !data.has_more;
            applyPlanCardFilters();
          }
        } catch (_) {
          showToast("Không thể tải thêm lịch sử bài đăng.");
        } finally {
          moreBtn.disabled = false;
          moreBtn.textContent = "Tải thêm lịch sử bài đăng cũ ↓";
        }
      }
    });

    pubRegion.addEventListener("input", (ev) => {
      if (ev.target && ev.target.id === "pub-history-search-inp") {
        applyPlanCardFilters();
      }
    });
  }

  /* Sold-Out Post Sync Drafter on /publish (B2) via delegation so hotSwap/pagination preserve it */
  const soldoutDialog = $("#soldout-sync-dialog");
  const soldoutOut = $("#soldout-sync-out");
  if (soldoutDialog && soldoutOut) {
    const soCsrf = soldoutDialog.getAttribute("data-csrf") || "";
    document.addEventListener("click", async (ev) => {
      const btn = ev.target && ev.target.closest ? ev.target.closest("[data-soldout-plan]") : null;
      if (!btn) return;
      const planId = btn.getAttribute("data-soldout-plan") || "";
      if (!planId) return;
      soldoutOut.setAttribute("data-draft-state", "loading");
      soldoutOut.removeAttribute("data-draft-text");
      soldoutOut.textContent = "Đang kiểm tra kho CON_HANG và soạn bình luận cập nhật...";
      syncCopyButtonsForTarget(soldoutOut);
      if (typeof soldoutDialog.showModal === "function" && !soldoutDialog.open) {
        soldoutDialog.showModal();
      }
      const fd = new FormData();
      fd.set("csrf_token", soCsrf);
      try {
        const res = await fetch(`/api/publish-plans/${encodeURIComponent(planId)}/sold-out-sync`, {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const data = await res.json();
        if (res.ok && data && data.ok && data.draft_comment) {
          soldoutOut.setAttribute("data-draft-state", "ready");
          soldoutOut.setAttribute("data-draft-text", data.draft_comment);
          soldoutOut.textContent = data.draft_comment;
        } else {
          soldoutOut.setAttribute("data-draft-state", "error");
          soldoutOut.textContent = (data && data.error) || "Không thể soạn cập nhật Đã bán.";
        }
      } catch (_) {
        soldoutOut.setAttribute("data-draft-state", "error");
        soldoutOut.textContent = "Lỗi kết nối máy chủ.";
      }
      syncCopyButtonsForTarget(soldoutOut);
    });
  }

  /* ==================== Vòng 5: AI Hub Director & Second Brain IDE Helpers ==================== */
  document.addEventListener("click", (e) => {
    const presetBtn = e.target && e.target.closest ? e.target.closest("[data-director-preset]") : null;
    if (presetBtn) {
      const goalInput = $("#director-goal");
      if (goalInput) {
        goalInput.value = presetBtn.getAttribute("data-director-preset") || "";
        goalInput.focus();
      }
      return;
    }

    const decFilterBtn = e.target && e.target.closest ? e.target.closest("[data-ai-dec-filter]") : null;
    if (decFilterBtn) {
      const flt = decFilterBtn.getAttribute("data-ai-dec-filter") || "ALL";
      for (const b of $$("[data-ai-dec-filter]")) {
        b.classList.toggle("btn-primary", b === decFilterBtn);
      }
      for (const row of $$("tr[data-dec-status]")) {
        const st = row.getAttribute("data-dec-status") || "";
        let show = true;
        if (flt === "PROPOSED") show = st === "PROPOSED";
        else if (flt === "EXECUTED") show = st === "EXECUTED" || st === "APPROVED";
        else if (flt === "FAILED") show = st === "FAILED" || st === "UNCERTAIN" || st === "REJECTED";
        row.hidden = !show;
      }
    }
  });

  const brainFileFilter = $("#brain-file-filter-input");
  if (brainFileFilter) {
    brainFileFilter.addEventListener("input", () => {
      const q = brainFileFilter.value.trim().toLowerCase();
      for (const item of $$("[data-brain-file-item]")) {
        const rel = item.getAttribute("data-brain-file-item") || "";
        item.hidden = Boolean(q && !rel.includes(q));
      }
    });
  }

  const brainProfileFilter = $("#brain-profile-filter-input");
  if (brainProfileFilter) {
    brainProfileFilter.addEventListener("input", () => {
      const q = brainProfileFilter.value.trim().toLowerCase();
      for (const card of $$("[data-brain-profile-card]")) {
        const hay = card.getAttribute("data-profile-search") || "";
        card.hidden = Boolean(q && !hay.includes(q));
      }
    });
  }

  const brainEditorSplit = $("#brain-editor-split");
  const brainMdTextarea = $("#file-md-content");
  const brainMdPreview = $("#brain-md-preview-pane");
  if (brainEditorSplit && brainMdTextarea && brainMdPreview) {
    const activeBrainName = brainEditorSplit.getAttribute("data-active-brain") || "";

    const appendInlineWikilinks = (parentEl, lineText) => {
      const wikiRe = /\[\[([^\]]+)\]\]/g;
      let lastIdx = 0;
      let m;
      while ((m = wikiRe.exec(lineText)) !== null) {
        if (m.index > lastIdx) {
          parentEl.appendChild(document.createTextNode(lineText.slice(lastIdx, m.index)));
        }
        const targetRaw = (m[1] || "").trim();
        const targetName = targetRaw.split("|")[0].trim();
        const displayLabel = (targetRaw.split("|")[1] || targetName).trim();
        const link = document.createElement("a");
        link.className = "brain-wikilink-chip";
        link.href = `/brain?brain=${encodeURIComponent(activeBrainName)}&tab=files&q=${encodeURIComponent(targetName)}`;
        link.textContent = `[[${displayLabel}]]`;
        parentEl.appendChild(link);
        lastIdx = wikiRe.lastIndex;
      }
      if (lastIdx < lineText.length) {
        parentEl.appendChild(document.createTextNode(lineText.slice(lastIdx)));
      }
    };

    const renderSafeMarkdownPreview = () => {
      if (brainMdPreview.hidden) return;
      brainMdPreview.replaceChildren();
      const raw = brainMdTextarea.value || "";
      if (!raw.trim()) {
        const emptyP = document.createElement("p");
        emptyP.style.color = "var(--muted)";
        emptyP.textContent = "Chưa có nội dung Markdown để xem trước.";
        brainMdPreview.appendChild(emptyP);
        return;
      }
      const lines = raw.split(/\r?\n/);
      let inCodeBlock = false;
      let codeLines = [];
      let activeUl = null;

      const flushList = () => {
        if (activeUl) {
          brainMdPreview.appendChild(activeUl);
          activeUl = null;
        }
      };

      const flushCode = () => {
        if (codeLines.length > 0) {
          const pre = document.createElement("pre");
          pre.className = "pre-box";
          pre.textContent = codeLines.join("\n");
          brainMdPreview.appendChild(pre);
          codeLines = [];
        }
      };

      for (const line of lines) {
        if (line.trim().startsWith("```")) {
          flushList();
          if (inCodeBlock) {
            flushCode();
            inCodeBlock = false;
          } else {
            inCodeBlock = true;
          }
          continue;
        }
        if (inCodeBlock) {
          codeLines.push(line);
          continue;
        }
        const h3 = line.match(/^###\s+(.+)$/);
        const h2 = !h3 ? line.match(/^##\s+(.+)$/) : null;
        const h1 = !h3 && !h2 ? line.match(/^#\s+(.+)$/) : null;
        if (h1 || h2 || h3) {
          flushList();
          const tag = h1 ? "h1" : (h2 ? "h2" : "h3");
          const hEl = document.createElement(tag);
          hEl.style.fontSize = h1 ? "17px" : (h2 ? "15px" : "13.5px");
          appendInlineWikilinks(hEl, (h1 || h2 || h3)[1]);
          brainMdPreview.appendChild(hEl);
          continue;
        }
        const bullet = line.match(/^\s*[-*]\s+(.+)$/);
        if (bullet) {
          if (!activeUl) {
            activeUl = document.createElement("ul");
            activeUl.style.paddingInlineStart = "18px";
          }
          const li = document.createElement("li");
          appendInlineWikilinks(li, bullet[1]);
          activeUl.appendChild(li);
          continue;
        }
        flushList();
        if (!line.trim()) continue;
        const p = document.createElement("p");
        appendInlineWikilinks(p, line);
        brainMdPreview.appendChild(p);
      }
      flushList();
      if (inCodeBlock) flushCode();
    };

    brainMdTextarea.addEventListener("input", renderSafeMarkdownPreview);
    for (const modeBtn of $$("[data-brain-md-mode]")) {
      modeBtn.addEventListener("click", () => {
        const mode = modeBtn.getAttribute("data-brain-md-mode") || "edit";
        const isSplit = mode === "split";
        brainEditorSplit.classList.toggle("is-split", isSplit);
        brainMdPreview.hidden = !isSplit;
        for (const b of $$("[data-brain-md-mode]")) {
          b.classList.toggle("btn-primary", b === modeBtn);
        }
        if (isSplit) renderSafeMarkdownPreview();
      });
    }
  }

  // Phase 16 · Progressive enhancement for per-nick rollback/restore on /system
  const obsSection = $("#obs-rollout-section");
  if (obsSection) {
    const obsFeedback = $("#obs-action-feedback");
    const showObsFeedback = (msg, kind) => {
      if (!obsFeedback) return;
      obsFeedback.textContent = msg;
      obsFeedback.className = "obs-feedback " + (kind === "danger" ? "is-danger" : kind === "warn" ? "is-warn" : "is-ok");
      obsFeedback.hidden = false;
    };

    obsSection.addEventListener("submit", async (e) => {
      const form = e.target;
      if (!(form instanceof HTMLFormElement) || !form.hasAttribute("data-obs-rollback-form")) return;
      e.preventDefault();
      const actionKind = form.getAttribute("data-obs-rollback-form") || "rollback";
      const connId = form.getAttribute("data-conn-id") || "";
      const btn = form.querySelector('button[type="submit"]');
      if (btn) {
        btn.disabled = true;
        btn.setAttribute("aria-busy", "true");
      }
      try {
        const fd = new FormData(form);
        const csrfInput = form.querySelector('input[name="csrf_token"]');
        const csrfVal = csrfInput ? csrfInput.value : "";
        const resp = await fetch(form.action, {
          method: "POST",
          headers: {
            Accept: "application/json",
            "X-CSRF-Token": csrfVal,
          },
          body: fd,
        });
        const payload = await resp.json().catch(() => ({}));
        if (!resp.ok || !payload.ok) {
          const detail = payload.detail;
          const errMsg =
            typeof detail === "string"
              ? detail
              : (detail && detail.message) || "Thao tác thất bại (" + resp.status + ")";
          showObsFeedback(errMsg, "danger");
          if (btn) {
            btn.disabled = false;
            btn.removeAttribute("aria-busy");
          }
          return;
        }
        const row = form.closest("[data-obs-conn-row]");
        if (row) {
          const badge = row.querySelector("[data-obs-conn-state-badge]");
          if (actionKind === "rollback") {
            if (badge) {
              badge.className = "badge badge-danger";
              badge.textContent = "Đã rollback (Cô lập)";
            }
            form.setAttribute("data-obs-rollback-form", "restore");
            form.action = "/api/system/rollout/connections/" + encodeURIComponent(connId) + "/restore";
            if (btn) {
              btn.className = "btn btn-ok btn-sm";
              btn.textContent = "Mở lại";
            }
            showObsFeedback("Đã cô lập & rollback riêng kết nối " + connId + ".", "warn");
          } else {
            if (badge) {
              badge.className = "badge badge-ok";
              badge.textContent = "Đang bật";
            }
            form.setAttribute("data-obs-rollback-form", "rollback");
            form.action = "/api/system/rollout/connections/" + encodeURIComponent(connId) + "/rollback";
            if (btn) {
              btn.className = "btn btn-danger btn-sm";
              btn.textContent = "Rollback nick";
            }
            showObsFeedback("Đã mở lại kết nối " + connId + ".", "ok");
          }
        }
        if (btn) {
          btn.disabled = false;
          btn.removeAttribute("aria-busy");
        }
      } catch (_err) {
        showObsFeedback("Lỗi kết nối khi cập nhật trạng thái nick.", "danger");
        if (btn) {
          btn.disabled = false;
          btn.removeAttribute("aria-busy");
        }
      }
    });
  }

  for (const form of $$('form[method="post"]')) {
    if (
      form.hasAttribute("data-ajax-mode-form") ||
      form.hasAttribute("data-obs-rollback-form") ||
      (form.id &&
        (form.id.startsWith("copilot-") ||
          form.id === "kb-diagnose-form" ||
          form.id === "brain-reason-ask-form" ||
          form.id === "pk-live-reply-form" ||
          form.id === "pk-outcome-form" ||
          form.id === "pk-note-form" ||
          form.id === "vietqr-deposit-form"))
    ) {
      continue;
    }
    form.addEventListener("submit", (e) => {
      if (e.defaultPrevented) return;
      const btn = form.querySelector('button[type="submit"]');
      if (btn && !btn.disabled) {
        btn.disabled = true;
        btn.setAttribute("aria-busy", "true");
      }
    });
  }

  // P3.1: Safe inbox keyboard shortcuts (NEVER silently submit or send messages)
  if ($("#pancake-inbox-root")) {
    const shortcutsDialog = $("#pk-shortcuts-dialog");
    const isEditableTarget = (el) => {
      if (!el) return false;
      const tag = (el.tagName || "").toLowerCase();
      return tag === "input" || tag === "textarea" || tag === "select" || Boolean(el.isContentEditable);
    };
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && shortcutsDialog && shortcutsDialog.open) {
        shortcutsDialog.close();
        return;
      }
      if (e.altKey && (e.key === "/" || e.key === "?")) {
        e.preventDefault();
        if (shortcutsDialog) {
          if (shortcutsDialog.open) shortcutsDialog.close();
          else if (typeof shortcutsDialog.showModal === "function") shortcutsDialog.showModal();
        }
        return;
      }
      if ((e.altKey && e.key.toLowerCase() === "k") || (!e.altKey && !e.ctrlKey && !e.metaKey && e.key === "/" && !isEditableTarget(e.target))) {
        const searchEl = $("#pk-conv-search") || $("#pk-search-input") || $("#pk-thread-search") || document.querySelector('input[type="search"]');
        if (searchEl) {
          e.preventDefault();
          searchEl.focus();
          if (typeof searchEl.select === "function") searchEl.select();
        }
        return;
      }
      if (e.altKey && e.key.toLowerCase() === "r") {
        const replyEl = $("#pk-live-reply-input") || $("#pk-reply-input") || $("#human-reply-input") || document.querySelector("textarea[name='reply_text'], textarea[name='text']");
        if (replyEl) {
          e.preventDefault();
          replyEl.focus();
        }
        return;
      }
      if (e.altKey && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
        const items = $$(".pk-conv-item, .pk-thread-item").filter((el) => !el.hidden && el.offsetParent !== null);
        if (!items.length) return;
        e.preventDefault();
        const curIdx = items.findIndex((el) => el.classList.contains("is-active") || el.getAttribute("aria-current") === "true");
        const delta = e.key === "ArrowDown" ? 1 : -1;
        const nextIdx = curIdx < 0 ? 0 : (curIdx + delta + items.length) % items.length;
        const nextEl = items[nextIdx];
        if (nextEl) {
          const trigger = nextEl.querySelector("[data-select-conv]") || nextEl;
          trigger.click();
          if (typeof nextEl.scrollIntoView === "function") nextEl.scrollIntoView({ block: "nearest" });
        }
      }
    });
  }
})();

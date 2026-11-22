/**
 * RevidAPI Social — content script.
 *  - Records network requests (fetch + XHR) while "record mode" is on, so the
 *    dashboard can turn a real user action into a reusable operation.
 *  - Runs a request from inside the page (credentials: include) when the local
 *    server would be blocked by signing/SameSite rules.
 */
(() => {
  if (window.__revidapiInstalled) return;
  window.__revidapiInstalled = true;

  const RECORD_LIMIT = 200;
  const records = [];
  let recording = false;

  const now = () => new Date().toISOString();
  const trunc = (s, n = 4000) => (typeof s === "string" && s.length > n ? `${s.slice(0, n)}…` : s);

  function headersToObject(h) {
    const out = {};
    try {
      if (!h) return out;
      if (typeof h.forEach === "function" && !Array.isArray(h)) {
        h.forEach((v, k) => (out[k] = v));
        return out;
      }
      if (Array.isArray(h)) {
        for (const [k, v] of h) out[k] = v;
        return out;
      }
      for (const [k, v] of Object.entries(h)) out[k] = v;
    } catch {
      /* ignore */
    }
    return out;
  }

  function pushRecord(entry) {
    if (!recording) return;
    records.push(entry);
    if (records.length > RECORD_LIMIT) records.splice(0, records.length - RECORD_LIMIT);
  }

  /* ------------------------------- fetch hook ----------------------------- */
  const origFetch = window.fetch;
  window.fetch = async function (input, init = {}) {
    const req = input instanceof Request ? input : null;
    const url = req ? req.url : String(input);
    const method = (init.method || req?.method || "GET").toUpperCase();
    let bodyPreview = init.body ?? null;
    if (bodyPreview && typeof bodyPreview !== "string") {
      try {
        bodyPreview = JSON.stringify(bodyPreview);
      } catch {
        bodyPreview = "[non-serialisable body]";
      }
    }
    if (bodyPreview instanceof FormData || bodyPreview instanceof Blob) bodyPreview = `[${bodyPreview.constructor.name}]`;
    const started = performance.now();
    const response = await origFetch.call(this, input, init);
    if (recording) {
      let text = "";
      try {
        const clone = response.clone();
        text = trunc(await clone.text());
      } catch {
        /* opaque/stream */
      }
      pushRecord({
        at: now(),
        kind: "fetch",
        method,
        url,
        requestHeaders: headersToObject(init.headers || req?.headers),
        requestBody: bodyPreview ? trunc(String(bodyPreview), 4000) : null,
        status: response.status,
        responseType: response.headers.get("content-type") || "",
        responseBody: text,
        durationMs: Math.round(performance.now() - started),
      });
    }
    return response;
  };

  /* -------------------------------- XHR hook ------------------------------ */
  const OrigOpen = XMLHttpRequest.prototype.open;
  const OrigSend = XMLHttpRequest.prototype.send;
  const OrigSetHeader = XMLHttpRequest.prototype.setRequestHeader;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.__rev = { method: String(method || "GET").toUpperCase(), url: String(url), headers: {} };
    return OrigOpen.call(this, method, url, ...rest);
  };
  XMLHttpRequest.prototype.setRequestHeader = function (name, value) {
    if (this.__rev) this.__rev.headers[name] = value;
    return OrigSetHeader.call(this, name, value);
  };
  XMLHttpRequest.prototype.send = function (body) {
    if (this.__rev) {
      const started = performance.now();
      const meta = this.__rev;
      const bodyPreview = body ? trunc(String(body), 4000) : null;
      this.addEventListener("loadend", () => {
        pushRecord({
          at: now(),
          kind: "xhr",
          method: meta.method,
          url: meta.url,
          requestHeaders: meta.headers,
          requestBody: bodyPreview,
          status: this.status,
          responseType: this.getResponseHeader("content-type") || "",
          responseBody: trunc(this.responseText || ""),
          durationMs: Math.round(performance.now() - started),
        });
      });
    }
    return OrigSend.call(this, body);
  };

  /* ----------------------------- page helpers ----------------------------- */

  function pageInfo() {
    const origin = location.origin;
    const out = { origin, href: location.href, title: document.title, platform: null, tokens: {} };
    const host = location.hostname;
    if (host.includes("facebook.com")) out.platform = "facebook";
    else if (host.includes("tiktok.com")) out.platform = "tiktok";
    else if (host.includes("zalo.me")) out.platform = "zalo";

    // Useful tokens embedded in the page for GraphQL-ish APIs.
    const dtsg = document.querySelector('input[name="fb_dtsg"]')?.value;
    if (dtsg) out.tokens.fb_dtsg = dtsg;
    const lsd = document.querySelector('input[name="lsd"]')?.value;
    if (lsd) out.tokens.lsd = lsd;
    const jazoest = document.querySelector('input[name="jazoest"]')?.value;
    if (jazoest) out.tokens.jazoest = jazoest;
    try {
      const scripts = [...document.querySelectorAll("script:not([src])")].map((s) => s.textContent || "");
      for (const text of scripts) {
        const m = text.match(/"DTSGInitialData",\[\],\{"token":"([^"]+)"/);
        if (m && !out.tokens.fb_dtsg) out.tokens.fb_dtsg = m[1];
        const l = text.match(/"LSD",\[\],\{"token":"([^"]+)"/);
        if (l && !out.tokens.lsd) out.tokens.lsd = l[1];
      }
    } catch {
      /* ignore */
    }
    return out;
  }

  async function runFetch({ url, method = "GET", headers = {}, body = null, timeoutMs = 30000 }) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    const started = performance.now();
    try {
      const resp = await origFetch.call(window, url, {
        method,
        headers,
        body: body ?? undefined,
        credentials: "include",
        signal: controller.signal,
      });
      const text = await resp.text();
      const respHeaders = {};
      resp.headers.forEach((v, k) => {
        if (k.toLowerCase() !== "set-cookie") respHeaders[k] = v;
      });
      return {
        ok: resp.ok,
        status: resp.status,
        statusText: resp.statusText,
        headers: respHeaders,
        body: trunc(text, 200000),
        durationMs: Math.round(performance.now() - started),
      };
    } catch (err) {
      return { ok: false, error: err.name === "AbortError" ? `timeout ${timeoutMs}ms` : err.message, durationMs: Math.round(performance.now() - started) };
    } finally {
      clearTimeout(timer);
    }
  }

  /* ------------------------------- messaging ------------------------------ */
  // scan.js chạy ở CÙNG isolated world và cũng nghe chrome.runtime.onMessage.
  // Chỉ trả lời message của mình; trả `false` cho message lạ để nhường lượt cho
  // scan.js — nếu không, "unknown message" của file này sẽ thắng race và scan
  // không bao giờ nhận được SCAN_*.
  const OWNED_MESSAGES = new Set([
    "START_RECORD",
    "STOP_RECORD",
    "GET_RECORDS",
    "CLEAR_RECORDS",
    "RUN_FETCH",
    "PAGE_INFO",
  ]);

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!OWNED_MESSAGES.has(msg?.type)) return false;
    (async () => {
      try {
        switch (msg.type) {
          case "START_RECORD":
            recording = true;
            return sendResponse({ ok: true, recording });
          case "STOP_RECORD":
            recording = false;
            return sendResponse({ ok: true, recording, count: records.length });
          case "GET_RECORDS":
            return sendResponse({ ok: true, recording, records: [...records] });
          case "CLEAR_RECORDS":
            records.length = 0;
            return sendResponse({ ok: true });
          case "RUN_FETCH":
            return sendResponse({ ok: true, result: await runFetch(msg.request || {}) });
          case "PAGE_INFO":
            return sendResponse({ ok: true, info: pageInfo() });
          default:
            return false;
        }
      } catch (err) {
        sendResponse({ ok: false, error: err.message });
      }
    })();
    return true;
  });
})();
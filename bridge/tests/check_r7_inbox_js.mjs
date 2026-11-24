/**
 * Offline Node stdlib behavior verification for R7 (`app.js`):
 * - Conversation modal race (slow A must not overwrite B, change recipient, or clear B's draft)
 * - Conversation modal HTTP & invalid JSON errors keep submit disabled
 * - copyDraftToClipboard when navigator.clipboard is missing or writeText rejects (no false success)
 * - Copy button never copies placeholder / loading / error output; only ready Copilot result
 *
 * Run from `bridge/`: `node tests/check_r7_inbox_js.mjs`
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const APP_JS_PATH = path.resolve(__dirname, "../app/web/static/app.js");
const APP_JS_SRC = fs.readFileSync(APP_JS_PATH, "utf8");

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

async function flushMicrotasks(turns = 8) {
  for (let i = 0; i < turns; i += 1) {
    await Promise.resolve();
  }
}

class FakeClassList {
  constructor() {
    this._set = new Set();
  }
  add(...names) {
    for (const n of names) this._set.add(n);
  }
  remove(...names) {
    for (const n of names) this._set.delete(n);
  }
  contains(name) {
    return this._set.has(name);
  }
  toggle(name, force) {
    if (force === undefined) {
      if (this._set.has(name)) {
        this._set.delete(name);
        return false;
      }
      this._set.add(name);
      return true;
    }
    if (force) {
      this._set.add(name);
      return true;
    }
    this._set.delete(name);
    return false;
  }
}

class FakeElement {
  constructor(tagName, attrs = {}, textContent = "") {
    this.tagName = tagName.toUpperCase();
    this.attrs = new Map();
    this.children = [];
    this.parentNode = null;
    this.listeners = new Map();
    this.style = {};
    this.classList = new FakeClassList();
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this.returnValue = "";
    this.value = "";
    this._textContent = textContent;
    for (const [k, v] of Object.entries(attrs)) {
      this.setAttribute(k, v);
    }
  }
  get id() {
    return this.attrs.get("id") || "";
  }
  set id(v) {
    this.setAttribute("id", String(v));
  }
  get textContent() {
    if (this.children.length > 0) {
      return this.children.map((c) => c.textContent).join("\n");
    }
    return this._textContent;
  }
  set textContent(v) {
    this.children = [];
    this._textContent = String(v ?? "");
  }
  getAttribute(name) {
    return this.attrs.has(name) ? this.attrs.get(name) : null;
  }
  setAttribute(name, val) {
    const s = String(val);
    this.attrs.set(name, s);
    if (name === "disabled") this.disabled = true;
    if (name === "value") this.value = s;
  }
  removeAttribute(name) {
    this.attrs.delete(name);
    if (name === "disabled") this.disabled = false;
  }
  hasAttribute(name) {
    return this.attrs.has(name);
  }
  appendChild(child) {
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatchEvent(evt) {
    const event = {
      type: evt.type,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
      ...evt,
    };
    const fns = this.listeners.get(event.type) || [];
    for (const fn of fns) {
      fn(event);
    }
    return !event.defaultPrevented;
  }
  click() {
    if (this.disabled) return;
    this.dispatchEvent({ type: "click" });
  }
  showModal() {
    this.open = true;
  }
  close() {
    if (!this.open) return;
    this.open = false;
    this.dispatchEvent({ type: "close" });
  }
  showPopover() {
    this.hidden = false;
  }
  matches(sel) {
    const s = sel.trim();
    if (s.startsWith("#")) return this.id === s.slice(1);
    const attrEq = s.match(/^([a-z0-9_-]*)\[([a-z0-9_-]+)="([^"]*)"\]$/i);
    if (attrEq) {
      const [, tag, attr, val] = attrEq;
      if (tag && this.tagName !== tag.toUpperCase()) return false;
      return this.getAttribute(attr) === val;
    }
    const attrOnly = s.match(/^([a-z0-9_-]*)\[([a-z0-9_-]+)\]$/i);
    if (attrOnly) {
      const [, tag, attr] = attrOnly;
      if (tag && this.tagName !== tag.toUpperCase()) return false;
      return this.hasAttribute(attr);
    }
    return this.tagName === s.toUpperCase();
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children) {
        if (ch instanceof FakeElement) {
          if (ch.matches(sel)) out.push(ch);
          walk(ch);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
}

class FakeFormData {
  constructor(form) {
    this._entries = new Map();
    if (form) {
      for (const el of form.querySelectorAll("[name]")) {
        this._entries.set(el.getAttribute("name"), el.value);
      }
    }
  }
  set(k, v) {
    this._entries.set(k, String(v));
  }
  get(k) {
    return this._entries.get(k) ?? null;
  }
}

function buildInboxHarness(fetchImpl, clipboardImpl) {
  const root = new FakeElement("body");
  const live = root.appendChild(new FakeElement("div", { id: "sr-live-region" }));
  const toast = root.appendChild(new FakeElement("div", { id: "app-toast" }));
  const toastText = toast.appendChild(new FakeElement("span", { id: "app-toast-text" }));

  // Copilot drawer
  const copilotRoot = root.appendChild(
    new FakeElement("div", { id: "copilot-root", "data-csrf": "csrf_r7_tok" })
  );
  const cmpForm = copilotRoot.appendChild(
    new FakeElement("form", {
      id: "copilot-compare-form",
      method: "post",
      action: "/api/autosale/copilot/compare",
    })
  );
  cmpForm.appendChild(new FakeElement("select", { id: "inbox-cmp-a", name: "sku_a", value: "SKU-A" }));
  cmpForm.appendChild(new FakeElement("select", { id: "inbox-cmp-b", name: "sku_b", value: "SKU-B" }));
  const cmpSubmit = cmpForm.appendChild(new FakeElement("button", { type: "submit" }, "So sánh ngay"));
  const cmpOut = copilotRoot.appendChild(
    new FakeElement(
      "pre",
      { id: "copilot-compare-out", "data-draft-state": "idle" },
      "Chọn 2 mẫu máy để tạo bảng so sánh."
    )
  );
  const cmpCopyBtn = copilotRoot.appendChild(
    new FakeElement("button", {
      type: "button",
      "data-copy-target": "#copilot-compare-out",
      disabled: "",
    })
  );

  // Conversation modal + open buttons
  const openBtnA = root.appendChild(new FakeElement("button", { "data-open-conv-modal": "conv_a" }, "Xem A"));
  const openBtnB = root.appendChild(new FakeElement("button", { "data-open-conv-modal": "conv_b" }, "Xem B"));
  const openBtnC = root.appendChild(new FakeElement("button", { "data-open-conv-modal": "conv_c" }, "Xem C"));
  const openBtnD = root.appendChild(new FakeElement("button", { "data-open-conv-modal": "conv_d" }, "Xem D"));

  const dialog = root.appendChild(new FakeElement("dialog", { id: "conv-messages-dialog" }));
  const convTitle = dialog.appendChild(new FakeElement("h2", { id: "conv-modal-title" }, "Lịch sử hội thoại"));
  const convMeta = dialog.appendChild(new FakeElement("div", { id: "conv-modal-meta" }));
  const convMsgs = dialog.appendChild(new FakeElement("div", { id: "conv-modal-messages" }));
  const replyForm = dialog.appendChild(
    new FakeElement("form", { id: "conv-modal-reply-form", method: "post", action: "" })
  );
  const replyInput = replyForm.appendChild(
    new FakeElement("textarea", { id: "conv-modal-reply-input", name: "reply_text" })
  );
  const replySubmit = replyForm.appendChild(
    new FakeElement("button", { id: "conv-modal-submit-btn", type: "submit", disabled: "" }, "Gửi tin nhắn Sale")
  );

  const document = {
    querySelector: (sel) => root.querySelector(sel),
    querySelectorAll: (sel) => root.querySelectorAll(sel),
    getElementById: (id) => root.querySelector(`#${id}`),
    createElement: (tag) => new FakeElement(tag),
    createTextNode: (txt) => ({ textContent: String(txt) }),
    addEventListener: () => {},
    activeElement: null,
  };

  const navObj = { clipboard: clipboardImpl };
  const sandbox = {
    document,
    window: { location: { href: "http://127.0.0.1/inbox" }, history: { pushState: () => {} } },
    navigator: navObj,
    fetch: fetchImpl,
    FormData: FakeFormData,
    AbortController,
    URLSearchParams,
    HTMLDialogElement: { prototype: { closedBy: true } },
    CSS: { escape: (s) => String(s) },
    setInterval: () => 0,
    clearInterval: () => {},
    console,
  };

  vm.runInNewContext(APP_JS_SRC, sandbox, { filename: "app.js" });

  return {
    live,
    toastText,
    navigator: navObj,
    cmpForm,
    cmpSubmit,
    cmpOut,
    cmpCopyBtn,
    openBtnA,
    openBtnB,
    openBtnC,
    openBtnD,
    dialog,
    convTitle,
    convMeta,
    convMsgs,
    replyForm,
    replyInput,
    replySubmit,
  };
}

// ==================== TEST 1: Copy refuses placeholder/loading/error & handles clipboard states ====================
async function testCopilotCopyAndClipboard() {
  const fetchQueue = [];
  const fetchCalls = [];
  const fetchImpl = (url, opts) => {
    fetchCalls.push({ url, opts });
    const d = deferred();
    fetchQueue.push({ url, d });
    return d.promise;
  };

  const written = [];
  const clipboard = {
    writeText: async (txt) => {
      written.push(txt);
    },
  };

  const h = buildInboxHarness(fetchImpl, clipboard);

  // 1a. Initial placeholder state: button disabled & forced click must NOT copy placeholder
  assert.equal(h.cmpCopyBtn.disabled, true, "Copy button must be disabled initially on placeholder");
  h.cmpCopyBtn.disabled = false;
  h.cmpCopyBtn.click();
  await flushMicrotasks();
  assert.equal(written.length, 0, "Placeholder text must never be copied to clipboard");
  assert.doesNotMatch(h.toastText.textContent, /Đã sao chép bản nháp/, "Must not toast success on placeholder");

  // 1b. Loading state: submit starts request -> copy disabled & forced click must NOT copy loading text
  h.cmpForm.dispatchEvent({ type: "submit" });
  await flushMicrotasks();
  assert.equal(h.cmpOut.getAttribute("data-draft-state"), "loading");
  assert.equal(h.cmpCopyBtn.disabled, true, "Copy button must stay disabled while loading");
  h.cmpCopyBtn.disabled = false;
  h.cmpCopyBtn.click();
  await flushMicrotasks();
  assert.equal(written.length, 0, "Loading text must never be copied to clipboard");
  assert.doesNotMatch(h.toastText.textContent, /Đã sao chép bản nháp/);

  // 1c. Error state (HTTP 503 CATALOG_STALE): copy stays disabled & forced click must NOT copy error text
  fetchQueue.shift().d.resolve({
    ok: false,
    status: 503,
    json: async () => ({ detail: "CATALOG_STALE" }),
  });
  await flushMicrotasks();
  assert.equal(h.cmpOut.getAttribute("data-draft-state"), "error");
  assert.match(h.cmpOut.textContent, /503.*CATALOG_STALE/);
  assert.equal(h.cmpCopyBtn.disabled, true, "Copy button must stay disabled on HTTP error");
  assert.equal(h.cmpSubmit.disabled, false, "Submit button must re-enable after error");
  h.cmpCopyBtn.disabled = false;
  h.cmpCopyBtn.click();
  await flushMicrotasks();
  assert.equal(written.length, 0, "Error text must never be copied to clipboard");
  assert.doesNotMatch(h.toastText.textContent, /Đã sao chép bản nháp/);

  // 1d. Domain error (HTTP 200 ok:false): still error, copy blocked
  h.cmpForm.dispatchEvent({ type: "submit" });
  await flushMicrotasks();
  fetchQueue.shift().d.resolve({
    ok: true,
    status: 200,
    json: async () => ({ ok: false, error: "SKU_NOT_SELLABLE:SKU-B:DAT_COC" }),
  });
  await flushMicrotasks();
  assert.equal(h.cmpOut.getAttribute("data-draft-state"), "error");
  assert.equal(h.cmpCopyBtn.disabled, true);
  h.cmpCopyBtn.disabled = false;
  h.cmpCopyBtn.click();
  await flushMicrotasks();
  assert.equal(written.length, 0, "Domain error text must never be copied");

  // 1e. Successful Copilot response: draft ready, copy enabled
  h.cmpForm.dispatchEvent({ type: "submit" });
  await flushMicrotasks();
  fetchQueue.shift().d.resolve({
    ok: true,
    status: 200,
    json: async () => ({ ok: true, copy_text: "So sánh 2 mẫu chuẩn kho CitiLap: 10.500.000đ" }),
  });
  await flushMicrotasks();
  assert.equal(h.cmpOut.getAttribute("data-draft-state"), "ready");
  assert.equal(h.cmpCopyBtn.disabled, false, "Copy button must enable on ready draft");

  // 1f. Missing navigator.clipboard -> must NOT report success; instructs manual copy
  h.navigator.clipboard = undefined;
  h.toastText.textContent = "";
  h.cmpCopyBtn.click();
  await flushMicrotasks();
  assert.doesNotMatch(h.toastText.textContent, /Đã sao chép bản nháp/, "Missing clipboard must not toast success");
  assert.match(h.toastText.textContent, /thủ công|Ctrl\+C/i, "Missing clipboard must instruct manual copy");

  // 1g. Rejected clipboard.writeText -> must NOT report success; instructs manual copy
  h.navigator.clipboard = {
    writeText: async () => {
      throw new Error("NotAllowedError");
    },
  };
  h.toastText.textContent = "";
  h.cmpCopyBtn.click();
  await flushMicrotasks();
  assert.doesNotMatch(h.toastText.textContent, /Đã sao chép bản nháp/, "Rejected clipboard must not toast success");
  assert.match(h.toastText.textContent, /thủ công|Ctrl\+C/i, "Rejected clipboard must instruct manual copy");

  // 1h. Pending writeText -> success toast ONLY AFTER writeText resolves
  const writeDef = deferred();
  h.navigator.clipboard = {
    writeText: (txt) => {
      written.push(txt);
      return writeDef.promise;
    },
  };
  h.toastText.textContent = "";
  h.cmpCopyBtn.click();
  await flushMicrotasks();
  assert.equal(written.length, 1);
  assert.equal(written[0], "So sánh 2 mẫu chuẩn kho CitiLap: 10.500.000đ");
  assert.equal(h.toastText.textContent, "", "Must not toast success before writeText resolves");
  writeDef.resolve();
  await flushMicrotasks();
  assert.match(h.toastText.textContent, /Đã sao chép bản nháp/, "Must toast success after writeText resolves");

  // Copy never sends outbound reply
  assert.equal(
    fetchCalls.some((c) => c.url.includes("/human-reply")),
    false,
    "Copilot/Copy must never trigger /human-reply auto-send"
  );
}

// ==================== TEST 2: Modal race (A slow, B fast), draft safety, HTTP/JSON errors ====================
async function testConversationModalRaceAndErrors() {
  const pendingByUrl = new Map();
  const signalsByUrl = new Map();
  const fetchImpl = (url, opts = {}) => {
    const d = deferred();
    pendingByUrl.set(url, d);
    signalsByUrl.set(url, opts.signal);
    return d.promise;
  };

  const h = buildInboxHarness(fetchImpl, undefined);

  // Initial state: reply submit disabled
  assert.equal(h.replySubmit.disabled, true);
  assert.equal(h.replyForm.getAttribute("action"), "");

  // 2a. Open Customer A -> pending; submit stays disabled
  h.openBtnA.click();
  await flushMicrotasks();
  assert.equal(h.dialog.open, true);
  assert.equal(h.replySubmit.disabled, true, "Submit must stay disabled while loading A");
  assert.equal(h.replyForm.getAttribute("action"), "", "Action must stay empty while loading A");
  const reqA = pendingByUrl.get("/api/chat/conv_a/messages");
  const sigA = signalsByUrl.get("/api/chat/conv_a/messages");
  assert.ok(reqA && sigA, "Fetch for A must receive AbortSignal");

  // 2b. Switch to Customer B before A returns -> A aborted, B starts
  h.openBtnB.click();
  await flushMicrotasks();
  assert.equal(sigA.aborted, true, "Switching to B must abort A's in-flight request");
  assert.equal(h.replySubmit.disabled, true, "Submit must stay disabled while loading B");
  const reqB = pendingByUrl.get("/api/chat/conv_b/messages");
  assert.ok(reqB);

  // User starts typing draft for B while B is loading
  h.replyInput.value = "Chào chị B, em gửi báo giá ThinkPad ạ";

  // B resolves first
  reqB.resolve({
    ok: true,
    status: 200,
    json: async () => ({
      ok: true,
      conversation: {
        id: "conv_b",
        customer_name: "Khách B",
        channel_type: "PERSONAL",
        account_id: "acc_sale_1",
        handoff_state: "HUMAN_ACTIVE",
        source_tag: "src:group:grp_1",
      },
      messages: [{ sender_origin: "CUSTOMER", content_text: "Tin nhắn của Khách B", created_at: "2026-11-24T01:00:00" }],
    }),
  });
  await flushMicrotasks();

  assert.equal(h.convTitle.textContent, "Hội thoại: Khách B");
  assert.match(h.convMsgs.textContent, /Tin nhắn của Khách B/);
  assert.equal(h.replyForm.getAttribute("action"), "/api/chat/conv_b/human-reply");
  assert.equal(h.replySubmit.disabled, false, "Submit must enable after B loads successfully");
  assert.equal(
    h.replyInput.value,
    "Chào chị B, em gửi báo giá ThinkPad ạ",
    "Loading B must not clear draft user is typing for B"
  );

  // 2c. Late response of A arrives (even if transport ignored abort!) -> MUST be ignored completely
  reqA.resolve({
    ok: true,
    status: 200,
    json: async () => ({
      ok: true,
      conversation: {
        id: "conv_a",
        customer_name: "Khách A",
        channel_type: "FANPAGE",
        account_id: "acc_sale_2",
        handoff_state: "AI_DRAFT",
      },
      messages: [{ sender_origin: "CUSTOMER", content_text: "Tin nhắn cũ của Khách A", created_at: "2026-11-24T00:00:00" }],
    }),
  });
  await flushMicrotasks();

  assert.equal(h.convTitle.textContent, "Hội thoại: Khách B", "Late response A must NOT overwrite B title");
  assert.match(h.convMsgs.textContent, /Tin nhắn của Khách B/, "Late response A must NOT overwrite B messages");
  assert.doesNotMatch(h.convMsgs.textContent, /Khách A/, "Late response A content must NOT leak into B modal");
  assert.equal(
    h.replyForm.getAttribute("action"),
    "/api/chat/conv_b/human-reply",
    "Late response A must NOT change reply form recipient"
  );
  assert.equal(
    h.replyInput.value,
    "Chào chị B, em gửi báo giá ThinkPad ạ",
    "Late response A must NOT clear user draft for B"
  );
  assert.equal(h.replySubmit.disabled, false, "Late response A must NOT disable B submit");

  // 2d. Open Customer C -> HTTP 500 error keeps submit disabled & displays HTTP error
  h.openBtnC.click();
  await flushMicrotasks();
  pendingByUrl.get("/api/chat/conv_c/messages").resolve({
    ok: false,
    status: 500,
    json: async () => ({ detail: "Database unavailable" }),
  });
  await flushMicrotasks();
  assert.match(h.convMsgs.textContent, /HTTP 500.*Database unavailable/);
  assert.equal(h.replySubmit.disabled, true, "HTTP error must keep submit disabled");
  assert.equal(h.replyForm.getAttribute("action"), "");
  const preventedHttp = !h.replyForm.dispatchEvent({ type: "submit" });
  assert.equal(preventedHttp, true, "Submitting modal form after HTTP error must be prevented");

  // 2e. Open Customer D -> invalid JSON keeps submit disabled & displays JSON error
  h.openBtnD.click();
  await flushMicrotasks();
  pendingByUrl.get("/api/chat/conv_d/messages").resolve({
    ok: true,
    status: 200,
    json: async () => {
      throw new SyntaxError("Unexpected token <");
    },
  });
  await flushMicrotasks();
  assert.match(h.convMsgs.textContent, /JSON không hợp lệ/);
  assert.equal(h.replySubmit.disabled, true, "Invalid JSON must keep submit disabled");
  assert.equal(h.replyForm.getAttribute("action"), "");

  // 2f. Open Customer A, close dialog before response -> late response does not re-enable submit
  h.openBtnA.click();
  await flushMicrotasks();
  const reqA2 = pendingByUrl.get("/api/chat/conv_a/messages");
  const sigA2 = signalsByUrl.get("/api/chat/conv_a/messages");
  h.dialog.close();
  assert.equal(sigA2.aborted, true, "Closing dialog must abort in-flight fetch");
  reqA2.resolve({
    ok: true,
    status: 200,
    json: async () => ({
      ok: true,
      conversation: { id: "conv_a", customer_name: "Khách A" },
      messages: [],
    }),
  });
  await flushMicrotasks();
  assert.equal(h.replySubmit.disabled, true, "Late response after close must not re-enable submit");
  assert.equal(h.replyForm.getAttribute("action"), "");
}

await testCopilotCopyAndClipboard();
await testConversationModalRaceAndErrors();
console.log("R7 JS behavior checks PASS (copilot copy/clipboard + modal race/errors)");

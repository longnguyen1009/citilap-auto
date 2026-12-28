// Run: node tests/test_inbox_web_zalo_parity.mjs
// Offline regression tests for P0/P1/P2 Zalo & Desk Web Inbox parity against real app.js.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../app/web/static/app.js', import.meta.url), 'utf8');
const tzStart = source.indexOf('const _vnInboxTimeFmt =');
const tzEnd = source.indexOf('\n  /* ==================== Toast', tzStart);
assert(tzStart > 0 && tzEnd > tzStart, 'Could not locate helper block in app.js');
const helperSource = source.slice(tzStart, tzEnd);
const start = source.indexOf('const pkRoot = $("#pancake-inbox-root");');
const end = source.indexOf('/* ==================== Global Real-Time Synchronizer', start);
assert(start > 0 && end > start, 'Could not locate pancake inbox block in app.js');

function makeEl(tag = 'div', attrs = {}) {
  const listeners = new Map();
  const attrMap = new Map(Object.entries(attrs));
  const classSet = new Set();
  const styleProps = {};
  const el = {
    tagName: tag.toUpperCase(),
    value: '',
    textContent: '',
    hidden: false,
    disabled: false,
    href: '',
    src: '',
    poster: '',
    className: '',
    scrollTop: 0,
    scrollHeight: 100,
    clientHeight: 0,
    style: Object.assign(styleProps, {
      setProperty(k, v) { styleProps[k] = v; },
    }),
    children: [],
    get childNodes() { return this.children; },
    get dataset() {
      return {
        msgId: this.getAttribute('data-msg-id'),
      };
    },
    getBoundingClientRect() {
      const idx = Number(this.getAttribute('data-mock-top') || 0);
      return { top: idx, height: 40 };
    },
    classList: {
      add(...ks) { for (const k of ks) classSet.add(k); },
      remove(...ks) { for (const k of ks) classSet.delete(k); },
      contains(k) { return classSet.has(k); },
      toggle(k, force) {
        if (force === undefined) {
          if (classSet.has(k)) { classSet.delete(k); return false; }
          classSet.add(k); return true;
        }
        if (force) classSet.add(k); else classSet.delete(k);
        return Boolean(force);
      },
    },
    getAttribute(k) { return attrMap.has(k) ? attrMap.get(k) : null; },
    setAttribute(k, v) { attrMap.set(k, String(v)); },
    removeAttribute(k) { attrMap.delete(k); },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    async dispatch(type, ev = { preventDefault() {} }) {
      for (const fn of (listeners.get(type) || [])) {
        await fn(ev);
      }
    },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    append(...nodes) { this.children.push(...nodes); },
    appendChild(n) { this.children.push(n); return n; },
    insertBefore(n, ref) {
      const idx = this.children.indexOf(n);
      if (idx >= 0) this.children.splice(idx, 1);
      const rIdx = ref ? this.children.indexOf(ref) : -1;
      if (rIdx >= 0) this.children.splice(rIdx, 0, n);
      else this.children.push(n);
      return n;
    },
    querySelector(sel) {
      const found = walk(this).slice(1).find((n) => matchesSimple(n, sel));
      return found || null;
    },
    querySelectorAll(sel) {
      return walk(this).slice(1).filter((n) => matchesSimple(n, sel));
    },
    focus() {},
    requestSubmit() { return this.dispatch('submit', { preventDefault() {} }); },
  };
  return el;
}

function matchesSimple(node, sel) {
  if (!node || typeof node !== 'object' || node.nodeType === 3) return false;
  if (sel.startsWith('.')) {
    const cls = sel.slice(1);
    return String(node.className || '').split(/\s+/).includes(cls) || node.classList?.contains(cls);
  }
  if (sel.startsWith('[') && sel.endsWith(']')) {
    const inner = sel.slice(1, -1);
    const eq = inner.indexOf('=');
    if (eq < 0) return node.getAttribute?.(inner) !== null;
    const k = inner.slice(0, eq);
    const v = inner.slice(eq + 1).replace(/^["']|["']$/g, '');
    return node.getAttribute?.(k) === v;
  }
  return false;
}

function walk(node, out = []) {
  if (!node || typeof node !== 'object') return out;
  out.push(node);
  for (const ch of (node.children || [])) walk(ch, out);
  return out;
}

function collectText(node) {
  if (!node) return '';
  if (typeof node === 'string') return node;
  if (node.nodeType === 3) return node.textContent || '';
  return [node.textContent || '', ...(node.children || []).map(collectText)].join(' ').trim();
}

function okJson(payload) {
  return { ok: true, async json() { return payload; } };
}

function buildHarness({ hasFocusFn = null, clientHeight = 0, scrollHeight = 100, scrollTop = 0 } = {}) {
  const pending = [];
  const toasts = [];
  const winListeners = new Map();
  const docListeners = new Map();

  const convRowA = makeEl('div', {
    'data-pk-conv-item': 'A',
    'data-conv-name': 'CitiGroup',
    'data-conv-channel': 'Zalo',
    'data-conv-account': 'Zalo Long Citilap',
    'data-conv-assigned-name': 'Sale Mai',
    'data-conv-source': 'trực tiếp',
    'data-conv-handoff': 'HUMAN_ACTIVE',
  });
  const convRowB = makeEl('div', {
    'data-pk-conv-item': 'B',
    'data-conv-name': 'Khach B',
    'data-conv-channel': 'Messenger',
    'data-conv-account': 'Page CitiLap',
    'data-conv-assigned-name': '',
    'data-conv-source': 'quảng cáo',
    'data-conv-handoff': 'HUMAN_ACTIVE',
  });
  const btnSelectA = makeEl('button', { 'data-select-conv': 'A' });
  const btnSelectB = makeEl('button', { 'data-select-conv': 'B' });
  const btnSelectOut = makeEl('button', { 'data-select-conv': 'C_OUT' });
  const btnSelectOut2 = makeEl('button', { 'data-select-conv': 'C_OUT_2' });
  const tagFilterVip = makeEl('button', { 'data-pk-filter-tag': 'vip' });
  const modeBtnPublic = makeEl('button', { 'data-pk-composer-mode': 'public' });
  const modeBtnNote = makeEl('button', { 'data-pk-composer-mode': 'note' });
  const railAccAllowed = makeEl('button', { 'data-pk-rail-account': 'acc_ok' });

  const msgsBox = makeEl('div');
  msgsBox.clientHeight = clientHeight;
  msgsBox.scrollHeight = scrollHeight;
  msgsBox.scrollTop = scrollTop;

  const byId = {
    ...Object.fromEntries([
      'find-panel', 'find-query', 'find-toggle', 'find-count', 'find-next',
      'find-prev', 'find-close', 'customer-facts', 'fact-values', 'safe-enter', 'stock-reply',
    ].map((id) => ['#pk-' + id, makeEl('div')])),
    '#pancake-inbox-root': makeEl('section', { 'data-csrf': 'csrf_test', 'data-selected-conv': 'A', 'data-tag-filter': '' }),
    '#pk-conv-list': makeEl('div'),
    '#pk-active-name': makeEl('strong'),
    '#pk-active-channel': makeEl('span'),
    '#pk-active-handoff': makeEl('span'),
    '#pk-active-sub': makeEl('div'),
    '#pk-open-cw-thread': makeEl('a'),
    '#pk-ai-suggest-btn': makeEl('button'),
    '#pk-live-messages': msgsBox,
    '#pk-pinned-bar': makeEl('div'),
    '#pk-jump-latest-btn': makeEl('button'),
    '#pk-quote-return-btn': makeEl('button'),
    '#pk-reply-preview-bar': makeEl('div'),
    '#pk-reply-preview-author': makeEl('strong'),
    '#pk-reply-preview-excerpt': makeEl('span'),
    '#pk-reply-preview-cancel': makeEl('button'),
    '#pk-reply-to-id': makeEl('input'),
    '#pk-live-reply-form': makeEl('form'),
    '#pk-live-reply-input': makeEl('textarea'),
    '#pk-live-send-btn': makeEl('button'),
    '#pk-composer-source-badge': makeEl('div'),
    '#pk-internal-note-composer-form': makeEl('form'),
    '#pk-internal-note-composer': makeEl('textarea'),
    '#pk-internal-note-submit-btn': makeEl('button'),
    '#pk-saved-views-list': makeEl('div'),
    '#pk-sale-assign-badge': makeEl('span'),
    '#pk-handover-warning': makeEl('div'),
    '#pk-outcome-form': makeEl('form'),
    '#pk-outcome-select': makeEl('select'),
    '#pk-order-code': makeEl('input'),
    '#pk-mark-unread-btn': makeEl('button'),
    '#pk-operator-name': makeEl('input'),
    '#pk-ai-draft-banner': makeEl('div'),
    '#pk-ai-draft-text': makeEl('div'),
    '#pk-ai-draft-use-btn': makeEl('button'),
    '#pk-ai-draft-send-btn': makeEl('button'),
    '#pk-ai-draft-dismiss-btn': makeEl('button'),
    '#pk-total-conv-count': makeEl('span'),
    '#pk-slash-menu': makeEl('div'),
    '#pk-trigger-slash-btn': makeEl('button'),
    '#pk-reply-media-ids': makeEl('input'),
    '#pk-attached-media-tray': makeEl('div'),
    '#pk-note-form': makeEl('form'),
    '#pk-note-input': makeEl('input'),
    '#pk-notes-list': makeEl('div'),
    '#pk-customer-360-box': makeEl('div'),
    '#pk-qa-retention-box': makeEl('div'),
    '#pk-collision-banner': makeEl('span'),
    '#pk-hide-cmt-btn': makeEl('button'),
  };
  byId['#pk-pinned-bar'].hidden = true;
  byId['#pk-reply-preview-bar'].hidden = true;
  byId['#pk-jump-latest-btn'].hidden = true;
  byId['#pk-quote-return-btn'].hidden = true;

  const lists = {
    '[data-pk-set-handoff]': [],
    '[data-pk-conv-item]': [convRowA, convRowB],
    '[data-pk-toggle-tag]': [],
    '[data-pk-filter-tag]': [tagFilterVip],
    '[data-pk-composer-mode]': [modeBtnPublic, modeBtnNote],
    '[data-pk-rail-account]': [railAccAllowed],
    '[data-select-conv]': [btnSelectA, btnSelectB, btnSelectOut, btnSelectOut2],
    '[data-mark-unread-conv]': [],
    '[data-insert-qr-body]': [],
    '[data-edit-qr]': [],
    '[data-vietqr-preset]': [],
  };

  const documentStub = {
    hidden: false,
    activeElement: null,
    createElement(tag) { return makeEl(tag); },
    createTextNode(text) { return { nodeType: 3, textContent: String(text) }; },
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    async dispatch(type) {
      for (const fn of (docListeners.get(type) || [])) await fn();
    },
  };
  if (hasFocusFn) documentStub.hasFocus = hasFocusFn;

  const windowStub = {
    location: { href: '' },
    history: { replaceState() {} },
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    async dispatch(type) {
      for (const fn of (winListeners.get(type) || [])) await fn();
    },
  };

  const ctx = {
    $: (sel) => byId[sel] || null,
    $$: (sel, root) => (sel === '.pk-bubble'
      ? root.children.filter((n) => String(n.className).includes('pk-bubble '))
      : (lists[sel] || [])),
    document: documentStub,
    window: windowStub,
    localStorage: { getItem() { return ''; }, setItem() {} },
    CSS: { escape: (s) => s },
    FormData,
    URL,
    URLSearchParams,
    Date,
    Intl,
    Math,
    Number,
    Object,
    String,
    crypto: { randomUUID: () => 'tab_parity_1' },
    setInterval() { return 0; },
    setTimeout(fn) { void fn; return 0; },
    showToast(msg) { toasts.push(msg); },
    fetch(url, opts) {
      return new Promise((resolve, reject) => pending.push({ url, opts, resolve, reject }));
    },
  };

  vm.createContext(ctx);
  vm.runInContext(helperSource + '\n' + source.slice(start, end), ctx);

  async function flushMicrotasks() {
    for (let i = 0; i < 8; i += 1) await Promise.resolve();
  }

  function findReq(substr) {
    const idx = pending.findIndex((p) => p.url.includes(substr));
    assert(idx >= 0, `Expected pending fetch matching "${substr}", got: ${pending.map((p) => p.url).join(', ')}`);
    return pending.splice(idx, 1)[0];
  }

  return {
    byId, convRowA, convRowB, btnSelectA, btnSelectB, btnSelectOut, btnSelectOut2, tagFilterVip,
    modeBtnPublic, modeBtnNote, railAccAllowed,
    msgsBox, documentStub, windowStub, pending, toasts, flushMicrotasks, findReq,
  };
}

const failures = [];
async function check(name, run) {
  try { await run(); console.log('PASS', name); }
  catch (e) { failures.push(name); console.error('FAIL', name, e.message); }
}

await check('P0: Quote renderer shows author & excerpt, tolerates scalar/cli_msg_id, hides recalled content, and locates off-page source', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'CitiGroup', peer_kind: 'GROUP', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      {
        id: 'm_0920',
        external_msg_id: 'srv_920',
        cli_msg_id: 'cli_920',
        sender_origin: 'CUSTOMER',
        sender_id: 'u2',
        sender_name: 'Anh Minh',
        content_text: 'Ok để anh chốt con ThinkPad nhé',
        reply_to: {
          id: 'm_0915',
          external_msg_id: 'srv_915',
          sender_name: 'Chị Lan',
          content_text: 'Báo giá ThinkPad T14 giúp chị',
          content_kind: 'TEXT',
        },
        created_at: '2026-12-26T02:20:00Z',
      },
      {
        id: 'm_0921',
        external_msg_id: 'srv_921',
        sender_origin: 'CUSTOMER',
        sender_id: 'u3',
        sender_name: 'Bình',
        content_text: 'Chốt luôn!',
        reply_to: 'cli_920',
        created_at: '2026-12-26T02:21:00Z',
      },
      {
        id: 'm_0922',
        sender_origin: 'CUSTOMER',
        sender_id: 'u4',
        sender_name: 'Dũng',
        content_text: 'Tin gốc bị thu hồi',
        reply_to: {
          id: 'm_rec',
          sender_name: 'Khách X',
          content_text: 'Nội dung nhạy cảm không được lộ',
          content_kind: 'TEXT',
          is_recalled: true,
        },
        created_at: '2026-12-26T02:22:00Z',
      },
    ],
    has_more: true,
    next_cursor: 'cur_older_1',
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const quotes = walk(h.msgsBox).filter((n) => String(n.className).includes('pk-quote-block'));
  assert.equal(quotes.length, 3);
  assert(collectText(quotes[0]).includes('Chị Lan') && collectText(quotes[0]).includes('Báo giá ThinkPad T14'));
  // Scalar cli_msg_id resolved to loaded m_0920
  assert(collectText(quotes[1]).includes('Anh Minh') && collectText(quotes[1]).includes('chốt con ThinkPad'));
  // Recalled quote MUST NOT expose recalled content
  assert(collectText(quotes[2]).includes('Tin nhắn đã được thu hồi'));
  assert(!collectText(quotes[2]).includes('Nội dung nhạy cảm'));

  // Clicking quote[0] targets off-page m_0915 -> automatically loads older page and highlights m_0915
  const jumpP = quotes[0].dispatch('click');
  const olderReq = h.findReq('/api/chat/A/messages?before=cur_older_1');
  olderReq.resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'CitiGroup', peer_kind: 'GROUP', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      {
        id: 'm_0915',
        external_msg_id: 'srv_915',
        sender_origin: 'CUSTOMER',
        sender_id: 'u1',
        sender_name: 'Chị Lan',
        content_text: 'Báo giá ThinkPad T14 giúp chị',
        created_at: '2026-12-26T02:15:00Z',
      },
    ],
    has_more: false,
    next_cursor: null,
  }));
  await jumpP;
  await h.flushMicrotasks();

  const b915 = walk(h.msgsBox).find((n) => n.getAttribute && n.getAttribute('data-msg-id') === 'm_0915');
  assert(b915, 'Expected off-page source message m_0915 to be loaded');
  assert(b915.classList.contains('pk-quote-jump-hit'), 'Expected source bubble m_0915 to be highlighted');
});

await check('P0: Group senders never merge on missing identity and update cleanly on refresh/late updates', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'CitiGroup', peer_kind: 'GROUP', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      { id: 'g1', sender_origin: 'CUSTOMER', sender_id: 'u1', sender_name: 'Thành viên A', content_text: 'Tin 1', created_at: '2026-12-26T02:00:00Z' },
      { id: 'g2', sender_origin: 'CUSTOMER', sender_id: 'u2', sender_name: 'Thành viên B', content_text: 'Tin 2', created_at: '2026-12-26T02:00:10Z' },
      { id: 'g3', sender_origin: 'CUSTOMER', sender_id: null, sender_name: '', content_text: 'Thiếu danh tính 1', created_at: '2026-12-26T02:00:20Z' },
      { id: 'g4', sender_origin: 'CUSTOMER', sender_id: null, sender_name: '', content_text: 'Thiếu danh tính 2', created_at: '2026-12-26T02:00:30Z' },
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const bubbles = h.msgsBox.children.filter((n) => String(n.className).includes('pk-bubble '));
  assert.equal(bubbles.length, 4);
  assert(collectText(bubbles[0]).includes('Thành viên A'));
  assert(collectText(bubbles[1]).includes('Thành viên B'));
  // Missing sender identity must NOT fall back to group name "CitiGroup" and must NOT group together
  assert(!collectText(bubbles[2]).includes('CitiGroup'));
  assert(collectText(bubbles[2]).includes('Chưa xác định người gửi'));
  assert(!String(bubbles[3].className).includes('is-grouped-prev'), 'Missing sender identity must split bubbles');

  // Late refresh fills in g3 sender_name & sender_id while omitting g1 sender_name -> g3 updates, g1 preserves name!
  h.btnSelectA.onclick();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'CitiGroup', peer_kind: 'GROUP', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      { id: 'g1', sender_origin: 'CUSTOMER', sender_id: '', sender_name: '', content_text: 'Tin 1', created_at: '2026-12-26T02:00:00Z' },
      { id: 'g3', sender_origin: 'CUSTOMER', sender_id: 'u3', sender_name: 'Thành viên C', content_text: 'Thiếu danh tính 1', created_at: '2026-12-26T02:00:20Z' },
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const refreshed = h.msgsBox.children.filter((n) => String(n.className).includes('pk-bubble '));
  const bG3 = refreshed.find((n) => n.getAttribute('data-msg-id') === 'g3');
  assert(bG3 && collectText(bG3).includes('Thành viên C'), 'Late update must reflect resolved group sender');
});

await check('P1: Native attachments (album, file, video, voice, sticker, call) and reactions/edit/recall/pin render safely', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      {
        id: 'm_album',
        sender_origin: 'CUSTOMER',
        content_text: 'Album ảnh máy',
        content_kind: 'IMAGE_LIST',
        attachments: [
          { kind: 'IMAGE', url: 'https://cdn.example.com/1.jpg', name: '1.jpg' },
          { kind: 'IMAGE', url: 'https://cdn.example.com/2.jpg', name: '2.jpg' },
          { kind: 'IMAGE', url: 'https://cdn.example.com/3.jpg', name: '3.jpg' },
        ],
        reactions: [{ icon: '❤️', count: 2, sender_name: 'Long' }],
        is_edited: true,
        is_pinned: true,
      },
      {
        id: 'm_rich',
        sender_origin: 'CUSTOMER',
        content_text: '',
        attachments: [
          { kind: 'FILE', url: 'https://cdn.example.com/baogia.pdf', name: 'baogia.pdf', size_bytes: 20480 },
          { kind: 'VIDEO', url: 'https://cdn.example.com/clip.mp4', thumb_url: 'https://cdn.example.com/t.jpg' },
          { kind: 'AUDIO', url: 'https://cdn.example.com/voice.ogg' },
          { kind: 'STICKER', url: 'https://cdn.example.com/stk.webp' },
          { kind: 'CALL', call_type: 'video', status_label: 'Đã kết thúc', duration_sec: 125 },
        ],
        media_metadata: { duration_seconds: 42 },
      },
      {
        id: 'm_recalled',
        sender_origin: 'CUSTOMER',
        content_text: 'Bi mat khong duoc hien',
        is_recalled: true,
      },
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const allNodes = walk(h.msgsBox);
  const album = allNodes.find((n) => String(n.className).includes('pk-msg-gallery') && n.getAttribute('data-album-count') === '3');
  assert(album && String(album.className).includes('is-count-3'), 'Expected 3-image album grid');
  assert(allNodes.some((n) => String(n.className).includes('pk-file-card') && collectText(n).includes('baogia.pdf') && collectText(n).includes('20.0 KB')));
  assert(allNodes.some((n) => String(n.className).includes('pk-video-card')));
  assert(allNodes.some((n) => String(n.className).includes('pk-voice-card') && collectText(n).includes('0:42')));
  assert(allNodes.some((n) => String(n.className).includes('pk-msg-sticker')));
  assert(allNodes.some((n) => String(n.className).includes('pk-call-card') && collectText(n).includes('Cuộc gọi video') && collectText(n).includes('2:05')));
  assert(allNodes.some((n) => String(n.className).includes('pk-reaction-pill') && collectText(n).includes('❤️ 2')));
  assert(allNodes.some((n) => String(n.className).includes('pk-msg-badge') && collectText(n).includes('Đã sửa')));
  assert.equal(h.byId['#pk-pinned-bar'].hidden, false, 'Pinned bar should appear when a message is pinned');
  assert(collectText(h.byId['#pk-pinned-bar']).includes('Album ảnh máy'));
  assert(!collectText(h.msgsBox).includes('Bi mat khong duoc hien'), 'Recalled text must never be displayed');
  assert(collectText(h.msgsBox).includes('Tin nhắn đã được thu hồi'));
});

await check('P1: Read status marks only visible latest when focused, and preserves scroll when reading history', async () => {
  let focused = false;
  const h = buildHarness({ hasFocusFn: () => focused, clientHeight: 400, scrollHeight: 1000, scrollTop: 100 });
  h.convRowA.classList.add('is-unread');
  h.convRowA.setAttribute('data-conv-unread', '1');

  // Initial load with autoMarkRead=false
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', handoff_state: 'HUMAN_ACTIVE', context_version: 2, is_unread: true },
    messages: [{ id: 'm1', sender_origin: 'CUSTOMER', content_text: 'Cu 1' }],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  // Explicitly select A while window is unfocused & scrolled up -> must NOT send mark-read yet
  h.msgsBox.scrollTop = 100;
  h.msgsBox.scrollHeight = 1000;
  h.msgsBox.clientHeight = 400;
  h.btnSelectA.onclick();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', handoff_state: 'HUMAN_ACTIVE', context_version: 2, is_unread: true },
    messages: [{ id: 'm1', sender_origin: 'CUSTOMER', content_text: 'Cu 1' }],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();
  assert.equal(h.pending.filter((p) => p.url.includes('/mark-read')).length, 0, 'Must not mark-read while unfocused');

  // Focus window, still scrolled up (dist = 500 > 120) -> still must NOT mark-read
  focused = true;
  h.msgsBox.scrollTop = 100;
  await h.windowStub.dispatch('focus');
  assert.equal(h.pending.filter((p) => p.url.includes('/mark-read')).length, 0, 'Must not mark-read while scrolled up');

  // Scroll to bottom -> now latest is visible and focused -> mark-read fires!
  h.msgsBox.scrollTop = 600;
  await h.msgsBox.dispatch('scroll');
  const mrReq = h.findReq('/api/chat/A/mark-read');
  assert.equal(mrReq.opts.body.get('last_seen_message_id'), 'm1');
  mrReq.resolve(okJson({ ok: true, conversation_id: 'A', is_unread: false, stale: false }));
  await h.flushMicrotasks();
  assert(!h.convRowA.classList.contains('is-unread'));
});

await check('P2: Native quote composer sends reply_to_id and colored tag filter queries /api/inbox/live with tag', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      { id: 'm_q1', sender_origin: 'CUSTOMER', sender_name: 'Khách A', content_text: 'Máy còn không?', can_quote: true },
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const replyBtn = walk(h.msgsBox).find((n) => n.getAttribute && n.getAttribute('data-pk-native-quote') === 'm_q1');
  assert(replyBtn, 'Expected native Trả lời button when can_quote=true');
  await replyBtn.dispatch('click');
  assert.equal(h.byId['#pk-reply-preview-bar'].hidden, false);
  assert.equal(h.byId['#pk-reply-to-id'].value, 'm_q1');

  h.byId['#pk-live-reply-input'].value = 'Dạ còn sẵn hàng ạ';
  const sendP = h.byId['#pk-live-reply-form'].requestSubmit();
  const replyReq = h.findReq('/api/chat/A/human-reply');
  assert.equal(replyReq.opts.body.get('reply_to_id'), 'm_q1');
  replyReq.resolve(okJson({ ok: true, delivery_status: 'sent' }));
  await h.flushMicrotasks();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true, conversation: { id: 'A', handoff_state: 'HUMAN_ACTIVE' }, messages: [],
  }));
  await sendP;
  await h.flushMicrotasks();
  assert.equal(h.byId['#pk-reply-preview-bar'].hidden, true, 'Reply preview should clear after send');

  // Colored tag filter click triggers /api/inbox/live?tag=vip
  await h.tagFilterVip.dispatch('click');
  assert.equal(h.byId['#pancake-inbox-root'].getAttribute('data-tag-filter'), 'vip');
  const liveReq = h.findReq('/api/inbox/live');
  assert(liveReq.url.includes('tag=vip'), `Expected tag=vip in ${liveReq.url}`);
});

await check('Regression #2: Group placeholder or group-name sender without sender_id never leaks group name or merges bubbles', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'CitiGroup', peer_kind: 'GROUP', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      { id: 'ga1', sender_origin: 'CUSTOMER', sender_id: null, sender_name: 'CitiGroup', content_text: 'An danh 1', created_at: '2026-12-26T03:00:00Z' },
      { id: 'ga2', sender_origin: 'CUSTOMER', sender_id: null, sender_name: 'CitiGroup', content_text: 'An danh 2', created_at: '2026-12-26T03:00:10Z' },
      { id: 'ga3', sender_origin: 'CUSTOMER', sender_id: null, sender_name: 'Thành viên nhóm', content_text: 'An danh 3', created_at: '2026-12-26T03:00:20Z' },
      { id: 'ga4', sender_origin: 'CUSTOMER', sender_id: null, sender_name: 'Thành viên nhóm', content_text: 'An danh 4', created_at: '2026-12-26T03:00:30Z' },
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const bubbles = h.msgsBox.children.filter((n) => String(n.className).includes('pk-bubble '));
  assert.equal(bubbles.length, 4);
  for (const b of bubbles) {
    assert(!collectText(b).includes('CitiGroup'), 'Group name must never be rendered as sender');
    assert(collectText(b).includes('Chưa xác định người gửi'), 'Placeholder sender should be Chưa xác định người gửi');
    assert(!String(b.className).includes('is-grouped-prev'), 'Missing sender_id in group must never merge bubbles');
  }
});

await check('Regression #3 & #4: Desk same-origin media URLs, call_metadata, and attachment file_name render safely', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      {
        id: 'm_desk_media',
        sender_origin: 'CUSTOMER',
        content_text: '',
        attachments: [
          { kind: 'IMAGE', url: '/api/desk/v1/media/med_abc123/bytes?variant=thumb', file_name: 'may_thinkpad.jpg' },
          { kind: 'IMAGE', url: '/api/desk/v1/media/inbound/inb_0123456789abcdef.jpg' },
          { kind: 'FILE', url: '/api/desk/v1/media/med_pdf9/bytes', file_name: 'hopdong.pdf', size_bytes: 4096 },
          { kind: 'IMAGE', url: '/api/desk/v1/media/../../etc/passwd/bytes' },
        ],
      },
      {
        id: 'm_call_meta',
        sender_origin: 'CUSTOMER',
        content_text: '',
        content_kind: 'CALL',
        call_metadata: { is_video: true, status_label: 'Cuộc gọi nhỡ', duration_seconds: 65 },
      },
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const nodes = walk(h.msgsBox);
  const imgs = nodes.filter((n) => n.tagName === 'IMG');
  assert.equal(imgs.length, 2, 'Valid Desk media URLs should render and traversal URL should be blocked');
  assert.equal(imgs[0].src, '/api/desk/v1/media/med_abc123/bytes?variant=thumb');
  assert.equal(imgs[1].src, '/api/desk/v1/media/inbound/inb_0123456789abcdef.jpg');
  assert(nodes.some((n) => String(n.className).includes('pk-file-card') && collectText(n).includes('hopdong.pdf')));
  assert(nodes.some((n) => String(n.className).includes('pk-call-card') && collectText(n).includes('Cuộc gọi video') && collectText(n).includes('Cuộc gọi nhỡ') && collectText(n).includes('1:05')));
});

await check('Regression #5: Ambiguous scalar quote does not jump to wrong bubble and late append resolves earlier quote', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'CitiGroup', peer_kind: 'GROUP', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      { id: 'd1', cli_msg_id: 'dup_cli', sender_origin: 'CUSTOMER', sender_id: 'u1', sender_name: 'A', content_text: 'Trung 1', created_at: '2026-12-26T04:00:00Z' },
      { id: 'd2', cli_msg_id: 'dup_cli', sender_origin: 'CUSTOMER', sender_id: 'u2', sender_name: 'B', content_text: 'Trung 2', created_at: '2026-12-26T04:01:00Z' },
      { id: 'd3', sender_origin: 'CUSTOMER', sender_id: 'u3', sender_name: 'C', content_text: 'Quote trung', reply_to: 'dup_cli', created_at: '2026-12-26T04:02:00Z' },
      { id: 'd4', sender_origin: 'CUSTOMER', sender_id: 'u4', sender_name: 'D', content_text: 'Quote tre', reply_to: 'late_cli_9', created_at: '2026-12-26T04:03:00Z' },
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const quotes = walk(h.msgsBox).filter((n) => String(n.className).includes('pk-quote-block'));
  assert.equal(quotes.length, 2);
  // Ambiguous scalar quote must NOT claim "Trung 1"
  assert(!collectText(quotes[0]).includes('Trung 1'));
  await quotes[0].dispatch('click');
  assert(h.toasts.some((t) => t.includes('Không thể xác định duy nhất')), 'Clicking ambiguous quote must show honest warning');

  // Late message arrives via poll with cli_msg_id='late_cli_9' -> earlier bubble d4 must re-render with resolved excerpt!
  h.btnSelectA.onclick();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'CitiGroup', peer_kind: 'GROUP', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      { id: 'd5', cli_msg_id: 'late_cli_9', sender_origin: 'CUSTOMER', sender_id: 'u5', sender_name: 'Anh Hùng', content_text: 'Tin gốc đến muộn', created_at: '2026-12-26T04:04:00Z' },
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const bD4 = walk(h.msgsBox).find((n) => n.getAttribute && n.getAttribute('data-msg-id') === 'd4');
  assert(bD4 && collectText(bD4).includes('Anh Hùng') && collectText(bD4).includes('Tin gốc đến muộn'), 'Earlier quote bubble must re-render when late target arrives');
});

await check('Regression #8: Collapsed stream blocks mark-read, and active thread unread update flushes on scroll to bottom', async () => {
  const h = buildHarness({ hasFocusFn: () => true, clientHeight: 0, scrollHeight: 1000, scrollTop: 0 });
  // Simulate collapsed/hidden container (both clientHeight and rect.height === 0)
  h.msgsBox.getBoundingClientRect = () => ({ top: 0, height: 0 });
  h.convRowA.classList.add('is-unread');
  h.convRowA.setAttribute('data-conv-unread', '1');

  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', handoff_state: 'HUMAN_ACTIVE', context_version: 1, is_unread: true },
    messages: [{ id: 'm1', sender_origin: 'CUSTOMER', content_text: 'Hi' }],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  // Explicitly select A while collapsed -> must NOT mark-read
  h.btnSelectA.onclick();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', handoff_state: 'HUMAN_ACTIVE', context_version: 1, is_unread: true },
    messages: [{ id: 'm1', sender_origin: 'CUSTOMER', content_text: 'Hi' }],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();
  assert.equal(h.pending.filter((p) => p.url.includes('/mark-read')).length, 0, 'Collapsed container must not mark-read');

  // Now uncollapse and scroll to bottom -> deferred mark-read flushes!
  h.msgsBox.clientHeight = 400;
  h.msgsBox.scrollHeight = 1000;
  h.msgsBox.scrollTop = 600;
  h.msgsBox.getBoundingClientRect = () => ({ top: 0, height: 400 });
  await h.msgsBox.dispatch('scroll');
  const mr1 = h.findReq('/api/chat/A/mark-read');
  mr1.resolve(okJson({ ok: true, conversation_id: 'A', is_unread: false, stale: false }));
  await h.flushMicrotasks();
  assert(!h.convRowA.classList.contains('is-unread'));
});

await check('Regression #8b: Manual Mark Unread is not reverted on subsequent poll, scroll, or focus', async () => {
  const h = buildHarness({ hasFocusFn: () => true, clientHeight: 400, scrollHeight: 1000, scrollTop: 600 });
  h.msgsBox.getBoundingClientRect = () => ({ top: 0, height: 400 });

  // Initial load + explicit open of A (sets userOpenedConvId = 'A')
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', handoff_state: 'HUMAN_ACTIVE', context_version: 1, is_unread: false },
    messages: [{ id: 'm1', sender_origin: 'CUSTOMER', content_text: 'Hi' }],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  h.btnSelectA.onclick();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', handoff_state: 'HUMAN_ACTIVE', context_version: 1, is_unread: false },
    messages: [{ id: 'm1', sender_origin: 'CUSTOMER', content_text: 'Hi' }],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  // Operator clicks "Đánh dấu chưa đọc"
  const markUnreadP = h.byId['#pk-mark-unread-btn'].dispatch('click');
  const muReq = h.findReq('/api/chat/A/mark-unread');
  muReq.resolve(okJson({ ok: true, conversation_id: 'A', is_unread: true, unread_count: 1 }));
  await markUnreadP;
  await h.flushMicrotasks();
  assert(h.convRowA.classList.contains('is-unread'), 'Row A must be unread after manual mark-unread');

  // Trigger a realtime poll (autoMarkRead=false) via tag filter toggle + live reload
  await h.tagFilterVip.dispatch('click');
  h.findReq('/api/inbox/live?channel=&account_id=&handoff=&outcome=&q=&tag=vip').resolve(okJson({
    ok: true,
    conversations: [{ id: 'A', customer_name: 'CitiGroup', handoff_state: 'HUMAN_ACTIVE', is_unread: true, unread_count: 1 }],
  }));
  await h.flushMicrotasks();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: {
      id: 'A',
      handoff_state: 'HUMAN_ACTIVE',
      context_version: 2,
      is_unread: true,
      marked_unread_manually: true,
    },
    messages: [{ id: 'm1', sender_origin: 'CUSTOMER', content_text: 'Hi' }],
  }));
  await h.flushMicrotasks();

  // Scroll and focus must NOT auto-clear manual unread!
  await h.msgsBox.dispatch('scroll');
  await h.windowStub.dispatch('focus');
  await h.flushMicrotasks();

  assert.equal(
    h.pending.filter((p) => p.url.includes('/mark-read')).length,
    0,
    'Subsequent poll/scroll/focus must NOT send mark-read after manual mark-unread'
  );
  assert(h.convRowA.classList.contains('is-unread'), 'Manual unread state must persist across poll');
});

await check('P0.1: preview_only quote renders non-clickable view-only card, skips fuzzy match, and loses to resolved quote / recall', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'CitiGroup', peer_kind: 'GROUP', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      { id: 'm_orig_1', external_msg_id: '9001', sender_origin: 'CUSTOMER', sender_name: 'Thắng', content_text: 'Tin gốc khác' },
      {
        id: 'm_prev_only',
        external_msg_id: '9002',
        sender_origin: 'CUSTOMER',
        sender_name: 'Vương Phan',
        content_text: 'Trả lời tin đã thiếu đích',
        reply_to: {
          sender_name: 'Thắng',
          content_text: 'Đoạn trích chỉ xem',
          content_kind: 'TEXT',
          preview_only: true,
        },
      },
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const quoteNodes = walk(h.msgsBox).filter((n) => String(n.className || '').includes('pk-quote-block'));
  assert.equal(quoteNodes.length, 1, 'Expected exactly one preview_only quote block');
  const qNode = quoteNodes[0];
  assert.equal(qNode.tagName, 'DIV', 'preview_only quote must render as non-clickable DIV');
  assert(String(qNode.className).includes('is-preview-only'), 'preview_only quote must carry is-preview-only class');
  assert.equal(qNode.getAttribute('data-quote-target-id'), null, 'preview_only quote must not set data-quote-target-id');
  assert.equal(qNode.getAttribute('role'), 'note');
  assert(collectText(qNode).includes('Đoạn trích chỉ xem'));
  // Clicking preview_only must NOT trigger any older-page fetch or highlight jump
  await qNode.dispatch('click');
  assert.equal(h.pending.filter((p) => p.url.includes('before=')).length, 0);
});

await check('P1.1: Mentions, quote thumbnail + return-to-origin, out-of-order album order, and monotonic recall protection', async () => {
  const h = buildHarness({ clientHeight: 400, scrollHeight: 1200, scrollTop: 700 });
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'CitiGroup Anon', peer_kind: 'GROUP', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      {
        id: 'm_p1_img',
        external_msg_id: '7001',
        sender_origin: 'CUSTOMER',
        sender_id: 'u_nam',
        sender_name: 'Anh Nam',
        content_text: 'Album ThinkPad',
        content_kind: 'IMAGE_LIST',
        attachments: [
          { kind: 'IMAGE', url: 'https://cdn.example.com/alb_3.jpg', file_name: '3.jpg', album_index: 2 },
          { kind: 'IMAGE', url: 'https://cdn.example.com/alb_1.jpg', file_name: '1.jpg', album_index: 0 },
          { kind: 'IMAGE', url: 'https://cdn.example.com/alb_2.jpg', file_name: '2.jpg', album_index: 1 },
        ],
      },
      {
        id: 'm_p1_reply',
        external_msg_id: '7002',
        sender_origin: 'CUSTOMER',
        sender_id: 'u_lan',
        sender_name: 'Chị Lan',
        content_text: 'Chào @Anh Nam @Lan [SĐT đã ẩn] xem báo giá [Liên kết: citilap.vn](https://citilap.vn/t14)',
        mentions: [
          { uid: 'u_nam', pos: 5, len: 8, display_name: 'Anh Nam' },
          { uid: 'u_lan', pos: 14, len: 15, display_name: '@Lan [SĐT đã ẩn]' },
        ],
        reply_to: {
          id: 'm_p1_img',
          external_msg_id: '7001',
          sender_name: 'Anh Nam',
          content_text: '{"raw":"json"}',
          content_kind: 'IMAGE',
          thumbnail_url: 'https://cdn.example.com/alb_1.jpg',
        },
      },
      {
        id: 'm_p1_recalled',
        external_msg_id: '7003',
        sender_origin: 'CUSTOMER',
        sender_id: 'u_nam',
        sender_name: 'Anh Nam',
        content_text: '',
        is_recalled: true,
      },
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const nodes = walk(h.msgsBox);
  // Out-of-order album sorted by album_index -> 1, 2, 3
  const galleryImgs = nodes.filter((n) => n.tagName === 'IMG' && String(n.src).includes('alb_'));
  assert.deepEqual(
    galleryImgs.slice(0, 3).map((n) => n.src),
    [
      'https://cdn.example.com/alb_1.jpg',
      'https://cdn.example.com/alb_2.jpg',
      'https://cdn.example.com/alb_3.jpg',
    ],
    'Album images must follow deterministic album_index order'
  );
  // Mention span rendered safely with uid
  const mentionEl = nodes.find((n) => String(n.className).includes('pk-mention'));
  assert(mentionEl && mentionEl.getAttribute('data-mention-uid') === 'u_nam' && collectText(mentionEl) === '@Anh Nam');
  const masked = nodes.find((n) => n.getAttribute?.('data-mention-uid') === 'u_lan');
  assert.equal(collectText(masked), '@Lan [SĐT đã ẩn]');
  h.msgsBox.scrollTop = 200;
  const image = galleryImgs[0];
  assert.equal(image.getAttribute('data-prev-layout-h'), '40');
  image.getBoundingClientRect = () => ({ top: -200, height: 90 });
  await image.dispatch('load');
  assert.equal(h.msgsBox.scrollTop, 250);
  image.getBoundingClientRect = () => ({ top: -200, height: 30 });
  await image.dispatch('load');
  assert.equal(h.msgsBox.scrollTop, 190);
  // Link card rendered cleanly without raw markdown
  assert(nodes.some((n) => String(n.className).includes('pk-link-card') && collectText(n).includes('citilap.vn')));
  // Quote thumbnail rendered and raw JSON stripped from quote excerpt
  const qThumb = nodes.find((n) => String(n.className).includes('pk-quote-thumb'));
  assert(qThumb && qThumb.src === 'https://cdn.example.com/alb_1.jpg');
  const qBlock = nodes.find((n) => String(n.className).includes('pk-quote-block'));
  assert(!collectText(qBlock).includes('{"raw":"json"}'), 'Raw JSON must never appear in quote excerpt');

  // Clicking quote jumps to m_p1_img and reveals Return button; clicking Return goes back to m_p1_reply
  await qBlock.dispatch('click');
  assert.equal(h.byId['#pk-quote-return-btn'].hidden, false, 'Return-to-origin button should appear after quote jump');
  await h.byId['#pk-quote-return-btn'].dispatch('click');
  assert.equal(h.byId['#pk-quote-return-btn'].hidden, true, 'Return button should hide after returning');
  const bReply = walk(h.msgsBox).find((n) => n.getAttribute?.('data-msg-id') === 'm_p1_reply');
  assert(bReply && bReply.classList.contains('pk-quote-jump-hit'), 'Returning from quote must focus origin bubble');

  // Stale refresh with original text/attachments must NEVER revive recalled m_p1_recalled
  h.btnSelectA.onclick();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'CitiGroup Anon', peer_kind: 'GROUP', handoff_state: 'HUMAN_ACTIVE' },
    messages: [
      {
        id: 'm_p1_recalled',
        external_msg_id: '7003',
        sender_origin: 'CUSTOMER',
        sender_id: 'u_nam',
        sender_name: 'Anh Nam',
        content_text: 'NOI DUNG BI REVIVE',
        is_recalled: false,
        attachments: [{ kind: 'IMAGE', url: 'https://cdn.example.com/leaked.jpg' }],
      },
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();
  assert(!collectText(h.msgsBox).includes('NOI DUNG BI REVIVE'), 'Stale packet must never revive recalled message');
  assert(!walk(h.msgsBox).some((n) => n.tagName === 'IMG' && String(n.src).includes('leaked.jpg')));
});

await check('P3.5: A stale draft keeps its snapshot and 409 refresh never resubmits', async () => {
  const h = buildHarness();
  const page = (v) => okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'A', handoff_state: 'HUMAN_ACTIVE',
      context_version: v, handoff_version: v + 1 },
    messages: [{ id: 'm' + v, sender_origin: 'CUSTOMER', content_text: 'hello' }],
  });
  h.findReq('/api/chat/A/messages').resolve(page(3));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();
  const input = h.byId['#pk-live-reply-input'];
  input.value = 'draft A';
  await input.dispatch('input');
  await input.dispatch('keydown', { key: 'Enter', preventDefault() {} });
  const req = h.findReq('/api/chat/A/human-reply');
  assert.equal(req.opts.body.get('expected_context_version'), '3');
  assert.equal(req.opts.body.get('expected_handoff_version'), '4');
  req.resolve({ ok: false, status: 409 });
  await h.flushMicrotasks();
  h.findReq('/api/chat/A/messages').resolve(page(4));
  await h.flushMicrotasks();
  assert.equal(input.value, 'draft A');
  assert(!h.pending.some((p) => p.url.includes('/human-reply')));
  assert(h.toasts.some((s) => String(s).includes('giữ nháp')));
});

await check('P1.1: Composer handles image paste, Enter sends, Shift+Enter keeps draft, and Vietnamese IME blocks Enter send', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE' },
    messages: [{ id: 'm1', sender_origin: 'CUSTOMER', content_text: 'Chào shop' }],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const inp = h.byId['#pk-live-reply-input'];
  inp.value = 'Tiếng Việt thử';

  // 1) Shift+Enter must NOT submit
  let prevented = false;
  await inp.dispatch('keydown', { key: 'Enter', shiftKey: true, isComposing: false, preventDefault() { prevented = true; } });
  assert.equal(prevented, false);
  assert.equal(h.pending.filter((p) => p.url.includes('/human-reply')).length, 0);

  // 2) Vietnamese IME composition (isComposing / compositionstart / keyCode 229) must NOT submit
  await inp.dispatch('compositionstart', {});
  await inp.dispatch('keydown', { key: 'Enter', shiftKey: false, isComposing: false, preventDefault() { prevented = true; } });
  assert.equal(h.pending.filter((p) => p.url.includes('/human-reply')).length, 0, 'compositionstart must suppress Enter send');
  await inp.dispatch('compositionend', {});
  await inp.dispatch('keydown', { key: 'Enter', shiftKey: false, isComposing: true, preventDefault() { prevented = true; } });
  await inp.dispatch('keydown', { key: 'Enter', shiftKey: false, isComposing: false, keyCode: 229, preventDefault() { prevented = true; } });
  assert.equal(h.pending.filter((p) => p.url.includes('/human-reply')).length, 0, 'isComposing / keyCode 229 must suppress Enter send');

  // 3) Paste image triggers quick image upload
  let pastePrevented = false;
  const fakeImgFile = new Blob([new Uint8Array([137, 80, 78, 71])], { type: 'image/png' });
  await inp.dispatch('paste', {
    preventDefault() { pastePrevented = true; },
    clipboardData: {
      items: [{ kind: 'file', type: 'image/png', getAsFile: () => fakeImgFile }],
      getData: () => '',
    },
  });
  assert.equal(pastePrevented, true, 'Pasting an image must be intercepted for upload');
  const upReq = h.findReq('/api/media/upload');
  upReq.resolve(okJson({ ok: true, items: [{ id: 'med_paste_1', url: '/api/media/files/med_paste_1' }] }));
  await h.flushMicrotasks();

  // 4) Plain Enter submits cleanly
  await inp.dispatch('keydown', { key: 'Enter', shiftKey: false, isComposing: false, keyCode: 13, preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  const sendReq = h.findReq('/api/chat/A/human-reply');
  assert.equal(sendReq.opts.body.get('reply_text'), 'Tiếng Việt thử');
  sendReq.resolve(okJson({ ok: true, delivery_status: 'sent' }));
  await h.flushMicrotasks();
});

await check('P2.1: Header separates sending account & assignee, note mode isolates draft/badge/transport, and saved view drops revoked account', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: {
      id: 'A',
      customer_name: 'CitiGroup',
      account_name: 'Zalo Long Citilap',
      channel_short: 'Zalo',
      handoff_state: 'HUMAN_ACTIVE',
      source_refs: { verified: true, badge_text: 'Zalo · Zalo Long Citilap' },
    },
    messages: [{ id: 'm1', sender_origin: 'CUSTOMER', content_text: 'Hỏi máy' }],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  const subText = h.byId['#pk-active-sub'].textContent;
  assert(subText.includes('Tài khoản gửi: Zalo Long Citilap'), `Expected sending account in subline, got: ${subText}`);
  assert(subText.includes('Phụ trách: Sale Mai'), `Expected assignee in subline, got: ${subText}`);
  assert(h.byId['#pk-composer-source-badge'].textContent.includes('✓ Gửi bằng: Zalo · Zalo Long Citilap'));

  // Keep separate drafts across public <-> note toggle and submit ONLY /notes (0 /human-reply)
  h.byId['#pk-live-reply-input'].value = 'Nháp công khai cho khách';
  await h.modeBtnNote.dispatch('click', {});
  assert.equal(h.byId['#pk-live-reply-form'].hidden, true);
  assert.equal(h.byId['#pk-internal-note-composer-form'].hidden, false);
  assert(h.byId['#pk-composer-source-badge'].textContent.includes('Ghi chú nội bộ'));
  assert(!h.byId['#pk-composer-source-badge'].textContent.includes('Gửi bằng:'));

  h.byId['#pk-internal-note-composer'].value = 'Ghi chú nội bộ chỉ Sale thấy';
  const noteSubmitPromise = h.byId['#pk-internal-note-composer-form'].dispatch('submit', { preventDefault() {} });
  assert.equal(h.pending.filter((p) => p.url.includes('/human-reply')).length, 0);
  const noteReq = h.findReq('/api/chat/A/notes');
  assert.equal(noteReq.opts.body.get('note_text'), 'Ghi chú nội bộ chỉ Sale thấy');
  noteReq.resolve(okJson({ ok: true, notes: [] }));
  await noteSubmitPromise;
  await h.flushMicrotasks();

  await h.modeBtnPublic.dispatch('click', {});
  assert.equal(h.byId['#pk-live-reply-input'].value, 'Nháp công khai cho khách');
  assert(h.byId['#pk-composer-source-badge'].textContent.includes('✓ Gửi bằng: Zalo · Zalo Long Citilap'));

  // Applying a saved view referencing a revoked account_id drops account_id cleanly
  const applyBtn = makeEl('button', {
    'data-apply-saved-view': 'sv_revoked',
    'data-saved-view-filters': JSON.stringify({ account_id: 'acc_revoked', channel: 'ZALO', tag: 'vip' }),
  });
  await h.byId['#pk-saved-views-list'].dispatch('click', {
    target: { closest(sel) { return sel === '[data-apply-saved-view]' ? applyBtn : null; } },
  });
  assert.equal(h.byId['#pancake-inbox-root'].getAttribute('data-account-filter'), '');
  assert.equal(h.byId['#pancake-inbox-root'].getAttribute('data-tag-filter'), 'vip');
  assert(h.toasts.some((t) => t.includes('không còn quyền')));
});

await check('P2.1 review: Account filter drops on confirmed-empty permissions, NOT when unloaded or on fetch error', async () => {
  // Build harness WITHOUT preloaded rail accounts or data-accounts-loaded
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'A', customer_name: 'CitiGroup', handoff_state: 'HUMAN_ACTIVE' },
    messages: [{ id: 'm1', sender_origin: 'CUSTOMER', content_text: 'Hi' }],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();

  // Remove rail account so DOM has 0 accounts and data-accounts-loaded is NOT set (unloaded state)
  h.railAccAllowed.setAttribute('data-pk-rail-account', '');
  const applyOldBtn = makeEl('button', {
    'data-apply-saved-view': 'sv_old',
    'data-saved-view-filters': JSON.stringify({ account_id: 'acc_old', channel: 'ZALO' }),
  });

  // 1) Unloaded state must NOT drop account_id prematurely
  await h.byId['#pk-saved-views-list'].dispatch('click', {
    target: { closest(sel) { return sel === '[data-apply-saved-view]' ? applyOldBtn : null; } },
  });
  assert.equal(h.byId['#pancake-inbox-root'].getAttribute('data-account-filter'), 'acc_old');

  // 2) Failed /api/inbox/live response must NOT drop active account_id
  const failedLive = h.findReq('/api/inbox/live');
  failedLive.resolve({ ok: false, status: 500, async json() { return { ok: false }; } });
  await h.flushMicrotasks();
  assert.equal(h.byId['#pancake-inbox-root'].getAttribute('data-account-filter'), 'acc_old');

  // 3) Confirmed-empty SSR (data-accounts-loaded="1" with 0 account options) MUST drop stale account_id
  h.byId['#pancake-inbox-root'].setAttribute('data-accounts-loaded', '1');
  await h.byId['#pk-saved-views-list'].dispatch('click', {
    target: { closest(sel) { return sel === '[data-apply-saved-view]' ? applyOldBtn : null; } },
  });
  assert.equal(h.byId['#pancake-inbox-root'].getAttribute('data-account-filter'), '');
  assert(h.toasts.some((t) => t.includes('không còn quyền')));
  // Drain the live poll triggered by step 3
  h.findReq('/api/inbox/live').resolve(okJson({ ok: true, conversations: [], has_more: false }));
  await h.flushMicrotasks();

  // 4) Live poll returning authorized_account_ids: [] clears an already-active stale account filter
  h.byId['#pancake-inbox-root'].setAttribute('data-accounts-loaded', '');
  await h.byId['#pk-saved-views-list'].dispatch('click', {
    target: { closest(sel) { return sel === '[data-apply-saved-view]' ? applyOldBtn : null; } },
  });
  assert.equal(h.byId['#pancake-inbox-root'].getAttribute('data-account-filter'), 'acc_old');
  const okEmptyLive = h.findReq('/api/inbox/live');
  okEmptyLive.resolve(okJson({
    ok: true,
    conversations: [],
    authorized_account_ids: [],
    has_more: false,
  }));
  await h.flushMicrotasks();
  assert.equal(h.byId['#pancake-inbox-root'].getAttribute('data-account-filter'), '');
});

await check('P2.1 review: Out-of-list conversation clears stale assignee and shows only authorized confirmed assignee', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: {
      id: 'A',
      customer_name: 'CitiGroup',
      account_name: 'Zalo Long',
      handoff_state: 'HUMAN_ACTIVE',
      assignment: { assigned_user_id: 'u_mai', assigned_display_name: 'Sale Mai', is_night_shift_queued: false },
    },
    messages: [{ id: 'm1', sender_origin: 'CUSTOMER', content_text: 'Hi' }],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();
  assert(h.byId['#pk-active-sub'].textContent.includes('Phụ trách: Sale Mai'));
  assert(h.byId['#pk-sale-assign-badge'].textContent.includes('Phụ trách: Sale Mai'));

  // Open an out-of-list conversation C_OUT (not in [data-pk-conv-item])
  h.btnSelectOut.onclick();
  // Before /messages returns, stale "Sale Mai" MUST be cleared
  assert(!h.byId['#pk-active-sub'].textContent.includes('Sale Mai'), 'Stale assignee leaked before out-of-list load');
  assert(!h.byId['#pk-sale-assign-badge'].textContent.includes('Sale Mai'), 'Stale badge leaked before out-of-list load');

  // 1) If out-of-list /messages returns 403, no assignee name may appear
  h.findReq('/api/chat/C_OUT/messages').resolve({ ok: false, status: 403, async json() { return { detail: 'FORBIDDEN' }; } });
  h.findReq('/api/chat/C_OUT/crm-extras').resolve({ ok: false, status: 403, async json() { return {}; } });
  await h.flushMicrotasks();
  assert(!h.byId['#pk-active-sub'].textContent.includes('Sale Mai'));
  assert(!h.byId['#pk-sale-assign-badge'].textContent.includes('Sale Mai'));

  // 2) If out-of-list /messages omits assignment field, show unverified (never stale name)
  h.btnSelectOut.onclick();
  h.findReq('/api/chat/C_OUT/messages').resolve(okJson({
    ok: true,
    conversation: { id: 'C_OUT', customer_name: 'Khách Ngoài DS', account_name: 'Zalo Long', handoff_state: 'HUMAN_ACTIVE' },
    messages: [{ id: 'm_out_1', sender_origin: 'CUSTOMER', content_text: 'Alo' }],
  }));
  h.findReq('/api/chat/C_OUT/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();
  assert(h.byId['#pk-active-sub'].textContent.includes('Phụ trách: Chưa xác minh'));
  assert(!h.byId['#pk-active-sub'].textContent.includes('Sale Mai'));

  // 3) When authorized /messages confirms assignment for C_OUT_2, show the confirmed assignee
  h.btnSelectOut2.onclick();
  h.findReq('/api/chat/C_OUT_2/messages').resolve(okJson({
    ok: true,
    conversation: {
      id: 'C_OUT_2',
      customer_name: 'Khách Ngoài DS 2',
      account_name: 'Zalo Long',
      handoff_state: 'HUMAN_ACTIVE',
      assignment: { assigned_user_id: 'u_lan', assigned_display_name: 'Sale Lan', is_night_shift_queued: false },
    },
    messages: [{ id: 'm_out_2', sender_origin: 'CUSTOMER', content_text: 'Tư vấn' }],
  }));
  h.findReq('/api/chat/C_OUT_2/crm-extras').resolve(okJson({ ok: true, tags: [], notes: [] }));
  await h.flushMicrotasks();
  assert(h.byId['#pk-active-sub'].textContent.includes('Phụ trách: Sale Lan'));
  assert(h.byId['#pk-sale-assign-badge'].textContent.includes('Phụ trách: Sale Lan'));
});

if (failures.length) process.exitCode = 1;

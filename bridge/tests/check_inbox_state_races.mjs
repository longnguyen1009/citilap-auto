// Run: node tests/check_inbox_state_races.mjs. Tests real app.js inbox switch, load error, AI suggest, handoff & CRM races.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../app/web/static/app.js', import.meta.url), 'utf8');
const tzStart = source.indexOf('const _vnInboxTimeFmt =');
const tzEnd = source.indexOf('\n  /* ==================== Toast', tzStart);
assert(tzStart > 0 && tzEnd > tzStart, 'Could not locate formatInboxTimestampVn helper in app.js');
const tzHelperSource = source.slice(tzStart, tzEnd);
const start = source.indexOf('const pkRoot = $("#pancake-inbox-root");');
const end = source.indexOf('/* ==================== Global Real-Time Synchronizer', start);
assert(start > 0 && end > start, 'Could not locate pancake inbox block in app.js');

function makeEl(tag = 'div', attrs = {}) {
  const listeners = new Map();
  const attrMap = new Map(Object.entries(attrs));
  const classSet = new Set();
  const el = {
    tagName: tag.toUpperCase(),
    value: '',
    textContent: '',
    hidden: false,
    disabled: false,
    href: '',
    src: '',
    get dataset() {return {msgId: this.getAttribute('data-msg-id')};},
    getBoundingClientRect() {return {top: 0, height: 100};},
    scrollTop: 0,
    scrollHeight: 100,
    style: {},
    children: [],
    get childNodes() {return this.children;},
    classList: {
      add(k) {classSet.add(k);},
      remove(k) {classSet.delete(k);},
      contains(k) {return classSet.has(k);},
      toggle(k, force) {
        if (force === undefined) {
          if (classSet.has(k)) {classSet.delete(k); return false;}
          classSet.add(k); return true;
        }
        if (force) classSet.add(k); else classSet.delete(k);
        return Boolean(force);
      },
    },
    getAttribute(k) {return attrMap.has(k) ? attrMap.get(k) : null;},
    setAttribute(k, v) {attrMap.set(k, String(v));},
    removeAttribute(k) {attrMap.delete(k);},
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    async dispatch(type, ev = {preventDefault() {}}) {
      for (const fn of (listeners.get(type) || [])) {
        await fn(ev);
      }
    },
    replaceChildren(...nodes) {this.children = [...nodes];},
    append(...nodes) {this.children.push(...nodes);},
    appendChild(n) {this.children.push(n); return n;},
    querySelector(sel) {
      const m = String(sel || '').match(/\[data-msg-id="([^"]+)"\]/);
      if (!m) return null;
      const stack = [...this.children];
      while (stack.length) {
        const node = stack.shift();
        if (!node || typeof node !== 'object') continue;
        if (typeof node.getAttribute === 'function' && node.getAttribute('data-msg-id') === m[1]) return node;
        if (Array.isArray(node.children) && node.children.length) stack.push(...node.children);
      }
      return null;
    },
    scrollIntoView() {},
    focus() {},
    requestSubmit() {return this.dispatch('submit', {preventDefault() {}});},
  };
  return el;
}

function collectText(node) {
  if (!node) return '';
  if (typeof node === 'string') return node;
  if (node.nodeType === 3) return node.textContent || '';
  return [node.textContent || '', ...(node.children || []).map(collectText)].join(' ').trim();
}

function okJson(payload) {
  return {ok: true, async json() {return payload;}};
}

function buildHarness({actorId = 'sale_a', origin = 'http://127.0.0.1:8080'} = {}) {
  const pending = [];
  const toasts = [];
  const docListeners = new Map();
  const timers = new Map();
  let nextTimerId = 1;
  const sessionStore = Object.create(null);
  const sessionStorageStub = new Proxy(sessionStore, {
    get(target, prop) {
      if (prop === 'getItem') return (k) => (Object.prototype.hasOwnProperty.call(target, String(k)) ? target[String(k)] : null);
      if (prop === 'setItem') return (k, v) => { target[String(k)] = String(v); };
      if (prop === 'removeItem') return (k) => { delete target[String(k)]; };
      if (prop === 'clear') return () => { for (const k of Object.keys(target)) delete target[k]; };
      return target[prop];
    },
  });

  const convRowA = makeEl('div', {'data-pk-conv-item': 'A', 'data-conv-name': 'Khach A', 'data-conv-handoff': 'HUMAN_ACTIVE'});
  const convRowB = makeEl('div', {'data-pk-conv-item': 'B', 'data-conv-name': 'Khach B', 'data-conv-handoff': 'HUMAN_ACTIVE'});
  const btnSelectA = makeEl('button', {'data-select-conv': 'A'});
  const btnSelectB = makeEl('button', {'data-select-conv': 'B'});
  const handoffHuman = makeEl('button', {'data-pk-set-handoff': 'HUMAN_ACTIVE'});
  const handoffDraft = makeEl('button', {'data-pk-set-handoff': 'AI_DRAFT'});
  const tagVip = makeEl('button', {'data-pk-toggle-tag': 'vip'});

  const byId = {
    ...Object.fromEntries(['find-panel','find-query','find-toggle','find-count','find-next',
      'find-prev','find-close','customer-facts','fact-values','safe-enter','stock-reply']
      .map(id => ['#pk-' + id, makeEl('div')])),
    '#pancake-inbox-root': makeEl('section', {
      'data-csrf': 'csrf_test',
      'data-selected-conv': 'A',
      ...(actorId ? {'data-actor-id': actorId} : {}),
    }),
    '#pk-conv-list': makeEl('div'),
    '#pk-active-name': makeEl('strong'),
    '#pk-active-channel': makeEl('span'),
    '#pk-active-handoff': makeEl('span'),
    '#pk-active-sub': makeEl('div'),
    '#pk-open-cw-thread': makeEl('a'),
    '#pk-ai-suggest-btn': makeEl('button'),
    '#pk-live-messages': makeEl('div'),
    '#pk-live-reply-form': makeEl('form'),
    '#pk-live-reply-input': makeEl('textarea'),
    '#pk-live-send-btn': makeEl('button'),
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

  const lists = {
    '[data-pk-set-handoff]': [handoffHuman, handoffDraft],
    '[data-pk-conv-item]': [convRowA, convRowB],
    '[data-pk-toggle-tag]': [tagVip],
    '[data-select-conv]': [btnSelectA, btnSelectB],
    '[data-mark-unread-conv]': [],
    '[data-insert-qr-body]': [],
    '[data-edit-qr]': [],
    '[data-vietqr-preset]': [],
  };

  const documentStub = {
    hidden: false,
    activeElement: null,
    createElement(tag) {return makeEl(tag);},
    createTextNode(text) {return {nodeType: 3, textContent: String(text)};},
    querySelector() {return null;},
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
  };

  const windowStub = {location: {href: origin ? `${origin}/inbox` : '', origin}, sessionStorage: sessionStorageStub};
  const ctx = {
    $: (sel) => byId[sel] || null,
    $$: (sel, root) => sel === '.pk-bubble' ? root.children.filter(n => String(n.className).includes('pk-bubble ')) : lists[sel] || [],
    document: documentStub,
    window: windowStub,
    sessionStorage: sessionStorageStub,
    localStorage: {getItem() {return '';}, setItem() {}},
    CSS: {escape: (s) => s},
    AbortController,
    FormData,
    URL,
    URLSearchParams,
    Date,
    Intl,
    Math,
    Number,
    Object,
    String,
    crypto: {randomUUID: () => 'tab_qa_1'},
    setTimeout(fn) {
      const id = nextTimerId++;
      timers.set(id, fn);
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    setInterval() {return 0;},
    showToast(msg) {toasts.push(msg);},
    fetch(url, opts) {
      return new Promise((resolve, reject) => pending.push({url, opts, resolve, reject}));
    },
  };

  vm.createContext(ctx);
  vm.runInContext(tzHelperSource + '\n' + source.slice(start, end), ctx);

  async function flushMicrotasks() {
    for (let i = 0; i < 6; i += 1) await Promise.resolve();
  }

  async function flushTimers() {
    const callbacks = [...timers.values()];
    timers.clear();
    for (const fn of callbacks) fn();
    await flushMicrotasks();
  }

  function findReq(substr) {
    const idx = pending.findIndex((p) => p.url.includes(substr));
    assert(idx >= 0, `Expected pending fetch matching "${substr}", got: ${pending.map(p => p.url).join(', ')}`);
    return pending.splice(idx, 1)[0];
  }

  return {
    byId, btnSelectA, btnSelectB, convRowA, convRowB, handoffHuman, handoffDraft, tagVip,
    pending, toasts, windowStub, sessionStore, flushMicrotasks, flushTimers, findReq,
  };
}

const failures = [];
async function check(name, run) {
  try {await run(); console.log('PASS', name);}
  catch (e) {failures.push(name); console.error('FAIL', name, e.message);}
}

await check('Find Vietnamese text and isolate customer facts and send preferences', async () => {
  const h = buildHarness();
  const el = id => h.byId['#pk-' + id];
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true, conversation: {id:'A', handoff_state:'HUMAN_ACTIVE'},
    messages: [
      {id:'1', sender_origin:'AI', content_text:'R7000P 2021 giá 18tr'},
      {id:'2', sender_origin:'CUSTOMER', content_text:'Tầm 25tr nhé, Y7000 2024'},
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ok:true,tags:[],notes:[]}));
  await h.flushMicrotasks();
  assert.deepEqual(el('fact-values').children.map(n => n.textContent), ['25tr','Y7000 2024']);
  await el('fact-values').children[1].dispatch('click');
  assert.equal(el('find-query').value, 'Y7000 2024');
  assert.equal(el('find-count').textContent, 'Đang tìm…');
  const reqChip = h.findReq('/api/chat/A/messages/search');
  assert.equal(reqChip.opts.method, 'POST');
  assert.equal(reqChip.opts.cache, 'no-store');
  assert.equal(JSON.parse(reqChip.opts.body).query, 'Y7000 2024');
  reqChip.resolve(okJson({
    ok: true, conversation_id: 'A', query: 'Y7000 2024',
    messages: [{id: '2', sender_origin: 'CUSTOMER', content_text: 'Tầm 25tr nhé, Y7000 2024'}],
    next_cursor: null, has_more: false,
  }));
  await h.flushMicrotasks();
  const reqAroundChip = h.findReq('/api/chat/A/messages/around/2');
  assert.equal(reqAroundChip.opts.cache, 'no-store');
  reqAroundChip.resolve(okJson({
    ok: true, conversation: {id: 'A', handoff_state: 'HUMAN_ACTIVE'},
    messages: [
      {id: '1', sender_origin: 'AI', content_text: 'R7000P 2021 giá 18tr'},
      {id: '2', sender_origin: 'CUSTOMER', content_text: 'Tầm 25tr nhé, Y7000 2024'},
    ],
    has_older: false, has_newer: false,
  }));
  await h.flushMicrotasks();
  assert.equal(el('find-count').textContent, '1/1');
  el('find-query').value = 'tam 25tr';
  await el('find-query').dispatch('input');
  assert.equal(el('find-count').textContent, 'Đang tìm…');
  await h.flushTimers();
  const reqInput = h.findReq('/api/chat/A/messages/search');
  assert.equal(reqInput.opts.method, 'POST');
  assert.equal(reqInput.opts.cache, 'no-store');
  assert.equal(JSON.parse(reqInput.opts.body).query, 'tam 25tr');
  reqInput.resolve(okJson({
    ok: true, conversation_id: 'A', query: 'tam 25tr',
    messages: [{id: '2', sender_origin: 'CUSTOMER', content_text: 'Tầm 25tr nhé, Y7000 2024'}],
    next_cursor: null, has_more: false,
  }));
  await h.flushMicrotasks();
  const reqAroundInput = h.findReq('/api/chat/A/messages/around/2');
  assert.equal(reqAroundInput.opts.cache, 'no-store');
  reqAroundInput.resolve(okJson({
    ok: true, conversation: {id: 'A', handoff_state: 'HUMAN_ACTIVE'},
    messages: [
      {id: '1', sender_origin: 'AI', content_text: 'R7000P 2021 giá 18tr'},
      {id: '2', sender_origin: 'CUSTOMER', content_text: 'Tầm 25tr nhé, Y7000 2024'},
    ],
    has_older: false, has_newer: false,
  }));
  await h.flushMicrotasks();
  assert.equal(el('find-count').textContent, '1/1');
  el('safe-enter').checked = true;
  let prevented = false;
  await el('live-reply-input').dispatch('keydown',{key:'Enter',preventDefault(){ prevented=true; }});
  assert.equal(prevented, false);
  h.btnSelectB.onclick();
  assert.equal(el('find-query').value, '');
  assert.equal(el('fact-values').children.length, 0);
});

await check('Switch A -> B saves draft A, clears composer for B, restores A on switch back', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [{id: 'mA1', sender_origin: 'CUSTOMER', content_text: 'Hi A'}],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();

  h.byId['#pk-live-reply-input'].value = 'ban nhap cua A';
  await h.byId['#pk-live-reply-input'].dispatch('input');
  h.windowStub.__attachMediaToInbox({id: 'imgA', title: 'Anh A', url: '/api/media/files/imgA'});
  assert.equal(h.byId['#pk-reply-media-ids'].value, 'imgA');

  h.btnSelectB.onclick();
  assert.equal(h.byId['#pk-live-reply-input'].value, '');
  assert.equal(h.byId['#pk-reply-media-ids'].value, '');

  h.findReq('/api/chat/B/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'B', customer_name: 'Khach B', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [{id: 'mB1', sender_origin: 'CUSTOMER', content_text: 'Hi B'}],
  }));
  h.findReq('/api/chat/B/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();

  h.btnSelectA.onclick();
  assert.equal(h.byId['#pk-live-reply-input'].value, 'ban nhap cua A');
  assert.equal(h.byId['#pk-reply-media-ids'].value, 'imgA');
});

await check('Load error on switch clears A stream and AI draft and keeps send disabled', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'A', customer_name: 'Khach A', handoff_state: 'AI_DRAFT', ai_draft_text: 'Draft rieng cua A'},
    messages: [{id: 'mA1', sender_origin: 'CUSTOMER', content_text: 'Tin nhan rieng cua A'}],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();

  assert.equal(h.byId['#pk-ai-draft-banner'].hidden, false);
  assert(collectText(h.byId['#pk-live-messages']).includes('Tin nhan rieng cua A'));
  assert.equal(h.byId['#pk-live-send-btn'].disabled, false);

  h.btnSelectB.onclick();
  // Immediately cleared & disabled while B is loading
  assert.equal(h.byId['#pk-ai-draft-banner'].hidden, true);
  assert.equal(h.byId['#pk-ai-draft-text'].textContent, '');
  assert(!collectText(h.byId['#pk-live-messages']).includes('Tin nhan rieng cua A'));
  assert.equal(h.byId['#pk-live-send-btn'].disabled, true);

  // B fails with HTTP 500
  h.findReq('/api/chat/B/messages').resolve({ok: false, status: 500});
  h.findReq('/api/chat/B/crm-extras').resolve({ok: false, status: 500});
  await h.flushMicrotasks();

  assert.equal(h.byId['#pk-live-send-btn'].disabled, true);
  assert.equal(h.byId['#pk-live-reply-input'].disabled, true);
  assert.equal(h.byId['#pk-ai-draft-banner'].hidden, true);
  assert(!collectText(h.byId['#pk-live-messages']).includes('Tin nhan rieng cua A'));
  assert(collectText(h.byId['#pk-live-messages']).includes('Không thể tải'));

  // Even programmatic submit while B failed to load must NOT dispatch fetch
  h.byId['#pk-live-reply-input'].value = 'thu gui nham';
  await h.byId['#pk-live-reply-form'].requestSubmit();
  assert.equal(h.pending.filter(p => p.url.includes('/human-reply')).length, 0);
});

await check('Stale takeover response refreshes version without replaying the change', async () => {
  const h = buildHarness();
  const load = version => h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true, conversation: {id: 'A', handoff_state: 'HUMAN_ACTIVE', handoff_version: version}, messages: [],
  }));
  load(3);
  await h.flushMicrotasks();
  const click = h.handoffDraft.dispatch('click');
  const req = h.findReq('/api/chat/A/set-handoff');
  assert.equal(req.opts.body.get('expected_handoff_version'), '3');
  req.resolve({ok: false, status: 409, json: async () => ({detail: 'stale'})});
  await click;
  load(5);
  await h.flushMicrotasks();
  assert(!h.pending.some(p => p.url.includes('set-handoff')));
  h.handoffDraft.dispatch('click');
  assert.equal(h.findReq('/api/chat/A/set-handoff').opts.body.get('expected_handoff_version'), '5');
});

await check('Stale AI suggest, handoff, and CRM extras for A do not overwrite B', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE', handoff_version: 8, ai_draft_text: ''},
    messages: [{id: 'mA1', sender_origin: 'CUSTOMER', content_text: 'Hi A'}],
  }));
  const crmA = h.findReq('/api/chat/A/crm-extras');
  await h.flushMicrotasks();

  // Trigger AI suggest and handoff on A while CRM A is also still pending
  const suggestP = h.byId['#pk-ai-suggest-btn'].dispatch('click');
  const handoffP = h.handoffDraft.dispatch('click');
  const aiReqA = h.findReq('/api/chat/A/ai-suggest');
  const hoReqA = h.findReq('/api/chat/A/set-handoff');
  assert.equal(hoReqA.opts.body.get('expected_handoff_version'), '8');

  // Switch to B and finish loading B cleanly
  h.btnSelectB.onclick();
  h.findReq('/api/chat/B/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'B', customer_name: 'Khach B', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [{id: 'mB1', sender_origin: 'CUSTOMER', content_text: 'Hi B'}],
  }));
  h.findReq('/api/chat/B/crm-extras').resolve(okJson({
    ok: true,
    tags: [],
    notes: [{author: 'Sale', created_at: '08:00', note_text: 'Ghi chu rieng B'}],
  }));
  await h.flushMicrotasks();
  h.byId['#pk-live-reply-input'].value = 'ban nhap B';

  // Now late responses for A arrive!
  aiReqA.resolve(okJson({ok: true, conversation_id: 'A', draft_text: 'Goi y AI cua A'}));
  hoReqA.resolve(okJson({ok: true, conversation_id: 'A', handoff_state: 'AI_DRAFT', ai_draft_text: 'Banner AI cua A'}));
  crmA.resolve(okJson({
    ok: true,
    tags: [{key: 'vip'}],
    notes: [{author: 'Sale', created_at: '07:00', note_text: 'Ghi chu rieng A'}],
  }));
  await Promise.all([suggestP, handoffP]);
  await h.flushMicrotasks();

  assert.equal(h.byId['#pk-live-reply-input'].value, 'ban nhap B');
  assert.equal(h.byId['#pk-ai-draft-banner'].hidden, true);
  assert.equal(h.byId['#pk-ai-draft-text'].textContent, '');
  assert.equal(h.byId['#pk-active-handoff'].textContent, 'Sale đang trực');
  assert.equal(h.tagVip.classList.contains('is-selected'), false);
  assert(collectText(h.byId['#pk-notes-list']).includes('Ghi chu rieng B'));
  assert(!collectText(h.byId['#pk-notes-list']).includes('Ghi chu rieng A'));
});

await check('Message stream renders safe HTTPS images and blocks unsafe attachment URLs', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [
      {
        id: 'm_img_safe',
        attachments: [
          {kind: 'IMAGE', url: 'https://cdn.example.com/lap.png'},
          {kind: 'IMAGE', url: '/api/media/inbound/inb_0123456789abcdef.jpg'},
          {kind: 'IMAGE', url: 'https://127.0.0.1/hidden.png'},
          {kind: 'IMAGE', access_denied: true, url: 'https://cdn.example.com/private.png'},
        ],
        sender_origin: 'CUSTOMER',
        content_text: 'May nay con khong?\n[Ảnh đính kèm: Ảnh Messenger](https://cdn.example.com/lap.png)',
      },
      {
        id: 'm_img_unsafe',
        sender_origin: 'CUSTOMER',
        content_text: '[Ảnh đính kèm: Bad1](javascript:alert(1)) [Ảnh đính kèm: Bad2](https://127.0.0.1/a.png) [Ảnh đính kèm: Bad3](data:image/png;base64,AA)',
      },
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();

  const walk = (node, out = []) => {
    if (!node || typeof node !== 'object') return out;
    out.push(node);
    for (const ch of (node.children || [])) walk(ch, out);
    return out;
  };
  const nodes = walk(h.byId['#pk-live-messages']);
  const imgs = nodes.filter((n) => n.tagName === 'IMG');
  const links = nodes.filter((n) => n.tagName === 'A');
  assert.equal(imgs.length, 2);
  assert.equal(imgs[1].src, '/api/media/inbound/inb_0123456789abcdef.jpg');
  assert.equal(imgs[0].src, 'https://cdn.example.com/lap.png');
  assert.equal(links.length, 2);
  assert.equal(links[0].href, 'https://cdn.example.com/lap.png');
  assert(collectText(h.byId['#pk-live-messages']).includes('May nay con khong?'));
  assert(collectText(h.byId['#pk-live-messages']).includes('URL không an toàn'));
});

await check('JS formatInboxTimestampVn converts UTC, naive UTC, +07, month rollover, and invalid inputs safely', async () => {
  const tzCtx = {Date, Intl, Number, Object, String};
  vm.createContext(tzCtx);
  vm.runInContext(tzHelperSource, tzCtx);
  const fmt = tzCtx.formatInboxTimestampVn;

  assert.equal(fmt('2026-11-28T23:30:00Z'), '06:30 29/11');
  assert.equal(fmt('2026-11-28T23:30:00+00:00'), '06:30 29/11');
  assert.equal(fmt('2026-11-28T23:30:00'), '06:30 29/11');
  assert.equal(fmt('2026-11-29T06:30:00+07:00'), '06:30 29/11');
  assert.equal(fmt('2026-11-30T18:15:00Z'), '01:15 01/12');
  assert.equal(fmt('2026-12-31T19:45:00Z'), '02:45 01/01');
  assert.equal(fmt(''), '');
  assert.equal(fmt(null), '');
  assert.equal(fmt('not-a-date'), '');

  // Also verify stream bubble renders UTC timestamp as VN time without Invalid Date
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [
      {id: 'm_tz_1', sender_origin: 'CUSTOMER', content_text: 'Hi', created_at: '2026-11-28T23:30:00+00:00'},
      {id: 'm_tz_bad', sender_origin: 'CUSTOMER', content_text: 'Bad ts', created_at: 'invalid-ts'},
    ],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();
  const txt = collectText(h.byId['#pk-live-messages']);
  assert(txt.includes('06:30 29/11'));
  assert(!txt.includes('23:30 28/11'));
  assert(!txt.includes('Invalid Date'));
});

await check('Load older messages prepends without duplicates, survives polling, and blocks cross-conv bleed', async () => {
  const walk = (node, out = []) => {
    if (!node || typeof node !== 'object') return out;
    out.push(node);
    for (const ch of (node.children || [])) walk(ch, out);
    return out;
  };
  let pollFn = null;
  const h = buildHarness();
  // Initial load of A with 2 newest messages and has_more=true
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [
      {id: 'mA2', sender_origin: 'CUSTOMER', content_text: 'Tin A2'},
      {id: 'mA3', sender_origin: 'CUSTOMER', content_text: 'Tin A3'},
    ],
    has_more: true,
    next_cursor: 'cur_A_1',
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();

  const loadOlderBtn = walk(h.byId['#pk-live-messages']).find((n) => n.getAttribute && n.getAttribute('data-pk-load-older') !== null);
  assert(loadOlderBtn, 'Expected load-older button when has_more=true');

  // Click load older -> resolves [mA0, mA1] + overlapping mA2 -> deduplicated prepend
  const loadP = loadOlderBtn.dispatch('click');
  h.findReq('/api/chat/A/messages?before=cur_A_1').resolve(okJson({
    ok: true,
    conversation: {id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [
      {id: 'mA0', sender_origin: 'CUSTOMER', content_text: 'Tin A0'},
      {id: 'mA1', sender_origin: 'CUSTOMER', content_text: 'Tin A1'},
      {id: 'mA2', sender_origin: 'CUSTOMER', content_text: 'Tin A2'},
    ],
    has_more: false,
    next_cursor: null,
  }));
  await loadP;
  await h.flushMicrotasks();

  const afterPrepend = collectText(h.byId['#pk-live-messages']);
  assert(afterPrepend.includes('Tin A0') && afterPrepend.includes('Tin A1') && afterPrepend.includes('Tin A3'));
  assert.equal(afterPrepend.split('Tin A2').length - 1, 1, 'Overlapping mA2 must not duplicate');

  // Trigger a refresh on same conversation (simulating poll/post-send): older mA0/mA1 must survive!
  h.byId['#pk-live-reply-input'].value = 'Tin A4';
  const sendP = h.byId['#pk-live-reply-form'].requestSubmit();
  h.findReq('/api/chat/A/human-reply').resolve(okJson({ok: true, delivery_status: 'queued', created_task_id: 'tsk_a4'}));
  await h.flushMicrotasks();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [
      {id: 'mA2', sender_origin: 'CUSTOMER', content_text: 'Tin A2'},
      {id: 'mA3', sender_origin: 'CUSTOMER', content_text: 'Tin A3'},
      {id: 'mA4', sender_origin: 'HUMAN_CHATWOOT', content_text: 'Tin A4'},
    ],
    has_more: true,
    next_cursor: 'cur_A_poll',
  }));
  await sendP;
  await h.flushMicrotasks();
  const afterPoll = collectText(h.byId['#pk-live-messages']);
  assert(afterPoll.includes('Tin A0') && afterPoll.includes('Tin A1') && afterPoll.includes('Tin A4'));

  // Now test switching to B while an older-page fetch for A is in flight -> stale older page for A is ignored!
  const h2 = buildHarness();
  h2.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [{id: 'mA9', sender_origin: 'CUSTOMER', content_text: 'Tin A9'}],
    has_more: true,
    next_cursor: 'cur_A_slow',
  }));
  h2.findReq('/api/chat/A/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h2.flushMicrotasks();
  const olderBtnA = walk(h2.byId['#pk-live-messages']).find((n) => n.getAttribute && n.getAttribute('data-pk-load-older') !== null);
  const slowOlderP = olderBtnA.dispatch('click');
  const slowOlderReq = h2.findReq('/api/chat/A/messages?before=cur_A_slow');

  h2.btnSelectB.onclick();
  h2.findReq('/api/chat/B/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'B', customer_name: 'Khach B', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [{id: 'mB1', sender_origin: 'CUSTOMER', content_text: 'Tin rieng B'}],
    has_more: false,
    next_cursor: null,
  }));
  h2.findReq('/api/chat/B/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h2.flushMicrotasks();

  slowOlderReq.resolve(okJson({
    ok: true,
    conversation: {id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [{id: 'mA0_old', sender_origin: 'CUSTOMER', content_text: 'Tin cu A bi tre'}],
    has_more: false,
    next_cursor: null,
  }));
  await slowOlderP;
  await h2.flushMicrotasks();

  const bStreamText = collectText(h2.byId['#pk-live-messages']);
  assert(bStreamText.includes('Tin rieng B'));
  assert(!bStreamText.includes('Tin cu A bi tre'));
  void pollFn;
});

await check('Failed conversation load preserves unread without sending mark-read', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true, conversation: {id: 'A', handoff_state: 'HUMAN_ACTIVE'}, messages: [],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();
  h.convRowB.classList.add('is-unread');
  h.convRowB.setAttribute('data-conv-unread', '1');
  h.btnSelectB.onclick();
  h.findReq('/api/chat/B/messages').resolve({ok: false, status: 503});
  h.findReq('/api/chat/B/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();
  assert(h.convRowB.classList.contains('is-unread'), 'Unread must survive failed history load');
  assert(!h.pending.some(p => p.url.includes('/api/chat/B/mark-read')), 'Unseen messages must not be marked read');
});

await check('Successful render sends mark-read with watermark; only POST ok clears unread, POST fail keeps unread', async () => {
  const h = buildHarness();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true, conversation: {id: 'A', handoff_state: 'HUMAN_ACTIVE', context_version: 1}, messages: [],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();

  h.convRowB.classList.add('is-unread');
  h.convRowB.setAttribute('data-conv-unread', '1');
  h.btnSelectB.onclick();
  assert(!h.pending.some(p => p.url.includes('/api/chat/B/mark-read')), 'Must not mark-read before GET resolves');

  h.findReq('/api/chat/B/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'B', handoff_state: 'HUMAN_ACTIVE', context_version: 3, is_unread: true},
    messages: [{id: 'mB1', sender_origin: 'CUSTOMER', content_text: 'Hi B'}],
  }));
  h.findReq('/api/chat/B/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();

  // mark-read POST is now in-flight with watermark, UI still unread until POST confirms!
  const mrFailReq = h.findReq('/api/chat/B/mark-read');
  assert.equal(mrFailReq.opts.body.get('expected_context_version'), '3');
  assert.equal(mrFailReq.opts.body.get('last_seen_message_id'), 'mB1');
  assert(h.convRowB.classList.contains('is-unread'), 'Unread stays until mark-read POST succeeds');

  // POST fails -> unread MUST stay
  mrFailReq.resolve({ok: false, status: 500});
  await h.flushMicrotasks();
  assert(h.convRowB.classList.contains('is-unread'), 'Failed mark-read POST must preserve unread');

  // Re-open B -> GET succeeds -> POST succeeds -> unread clears
  h.btnSelectB.onclick();
  h.findReq('/api/chat/B/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'B', handoff_state: 'HUMAN_ACTIVE', context_version: 3, is_unread: true},
    messages: [{id: 'mB1', sender_origin: 'CUSTOMER', content_text: 'Hi B'}],
  }));
  h.findReq('/api/chat/B/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();

  const mrOkReq = h.findReq('/api/chat/B/mark-read');
  mrOkReq.resolve(okJson({ok: true, conversation_id: 'B', is_unread: false, stale: false, marked_read: true}));
  await h.flushMicrotasks();
  assert(!h.convRowB.classList.contains('is-unread'));
  assert.equal(h.convRowB.getAttribute('data-conv-unread'), '0');
});

await check('Switch A->B ignores stale mark-read A and server stale=true keeps unread', async () => {
  const h = buildHarness();
  // Initial load uses autoMarkRead=false -> unread A must NOT be auto-cleared on initial render
  h.convRowA.classList.add('is-unread');
  h.convRowA.setAttribute('data-conv-unread', '1');
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true, conversation: {id: 'A', handoff_state: 'HUMAN_ACTIVE', context_version: 2, is_unread: true},
    messages: [{id: 'mA1', sender_origin: 'CUSTOMER', content_text: 'Hi A'}],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();
  assert(h.convRowA.classList.contains('is-unread'), 'autoMarkRead=false must preserve unread');
  assert(!h.pending.some(p => p.url.includes('/api/chat/A/mark-read')));

  // Explicitly click A -> GET succeeds -> mark-read A in-flight
  h.btnSelectA.onclick();
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true, conversation: {id: 'A', handoff_state: 'HUMAN_ACTIVE', context_version: 2, is_unread: true},
    messages: [{id: 'mA1', sender_origin: 'CUSTOMER', content_text: 'Hi A'}],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();
  const mrA = h.findReq('/api/chat/A/mark-read');

  // Switch to unread B before A's mark-read finishes
  h.convRowB.classList.add('is-unread');
  h.convRowB.setAttribute('data-conv-unread', '1');
  h.btnSelectB.onclick();
  h.findReq('/api/chat/B/messages').resolve(okJson({
    ok: true, conversation: {id: 'B', handoff_state: 'HUMAN_ACTIVE', context_version: 5, is_unread: true},
    messages: [{id: 'mB1', sender_origin: 'CUSTOMER', content_text: 'Hi B'}],
  }));
  h.findReq('/api/chat/B/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();
  const mrB = h.findReq('/api/chat/B/mark-read');

  // Late response for A arrives -> must NOT clear B (and ignored for A since switched)
  mrA.resolve(okJson({ok: true, conversation_id: 'A', is_unread: false, stale: false}));
  await h.flushMicrotasks();
  assert(h.convRowB.classList.contains('is-unread'));

  // Server replies stale=true for B (new message arrived mid-flight) -> B stays unread!
  mrB.resolve(okJson({ok: true, conversation_id: 'B', is_unread: true, unread_count: 2, marked_read: false, stale: true}));
  await h.flushMicrotasks();
  assert(h.convRowB.classList.contains('is-unread'));
});

await check('Fail-closed draft storage refuses persistence when actor or origin is missing', async () => {
  const h = buildHarness({actorId: ''});
  h.findReq('/api/chat/A/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'A', customer_name: 'Khach A', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [{id: 'mA1', sender_origin: 'CUSTOMER', content_text: 'Hi A'}],
  }));
  h.findReq('/api/chat/A/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();

  h.byId['#pk-live-reply-input'].value = 'nhap khong duoc luu';
  await h.byId['#pk-live-reply-input'].dispatch('input');
  assert.deepEqual(Object.keys(h.sessionStore), []);

  h.btnSelectB.onclick();
  h.findReq('/api/chat/B/messages').resolve(okJson({
    ok: true,
    conversation: {id: 'B', customer_name: 'Khach B', handoff_state: 'HUMAN_ACTIVE', ai_draft_text: ''},
    messages: [{id: 'mB1', sender_origin: 'CUSTOMER', content_text: 'Hi B'}],
  }));
  h.findReq('/api/chat/B/crm-extras').resolve(okJson({ok: true, tags: [], notes: []}));
  await h.flushMicrotasks();

  h.btnSelectA.onclick();
  assert.equal(h.byId['#pk-live-reply-input'].value, '');
  assert.deepEqual(Object.keys(h.sessionStore), []);
});

if (failures.length) process.exitCode = 1;

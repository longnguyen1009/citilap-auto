// Run: node tests/check_inbox_send_races.mjs. Uses real submit handler, no network.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const source = fs.readFileSync(new URL('../app/web/static/app.js', import.meta.url), 'utf8');
const start = source.indexOf('pkReplyForm.addEventListener("submit",');
const end = source.indexOf('\n    if (pkSuggestBtn)', start);
assert(start > 0 && end > start);
const extStart = source.indexOf('const submitExtendedHumanReply = async');
const extEnd = source.indexOf('\n    if (pkAiDraftSendBtn)', extStart);
assert(extStart > 0 && extEnd > extStart);

function okJson(payload) {
  return {ok: true, async json() {return payload;}};
}

function fixture({includeExtended = false} = {}) {
  const pending = [];
  const toasts = [];
  const sendingConvIds = new Set();
  const convDrafts = new Map();
  const c = {
    loadedConvMeta: {context_version: 2, handoff_version: 1}, activeReplyTo: null, clearReplyToPreview() {},
    selectedConvId: 'A', loadedConvId: 'A', privateTargetId: 'm1', commentReplyMode: 'comment', pkCsrf: 'test', FormData,
    sendingConvIds, convDrafts, toasts,
    pkReplyInput: {value: 'draft A', disabled: false, focus() {}},
    pkMediaHidden: {value: ''},
    pkSendBtn: {disabled: false, setAttribute() {}, removeAttribute() {}},
    pkReplyForm: {addEventListener(_, fn) {c.submit = fn;}},
    inboxAttachedMedia: new Set(),
    syncInboxMediaTray() {c.pkMediaHidden.value = Array.from(c.inboxAttachedMedia).join(',');},
    closeSlashMenu() {},
    pkAiDraftBanner: {hidden: false},
    clearAiDraftBanner() {c.pkAiDraftBanner.hidden = true;},
    isConvReadyForSend(id) {return Boolean(id) && c.loadedConvId === id;},
    syncComposerControls() {
      const ready = c.isConvReadyForSend(c.selectedConvId);
      const sending = Boolean(c.selectedConvId) && sendingConvIds.has(c.selectedConvId);
      c.pkReplyInput.disabled = !ready;
      c.pkSendBtn.disabled = !ready || sending;
    },
    saveCurrentDraft(convId) {
      if (!convId) return;
      const text = c.pkReplyInput.value;
      const media = Array.from(c.inboxAttachedMedia).map(id => [id, {id}]);
      if (!text && !media.length) convDrafts.delete(convId);
      else convDrafts.set(convId, {text, media});
    },
    pruneSentDraftForConv(convId, rawText, trimmedText, mediaIds) {
      const saved = convDrafts.get(convId);
      if (!saved) return;
      const sent = new Set(mediaIds || []);
      const nextText = (saved.text === rawText || saved.text.trim() === trimmedText) ? '' : saved.text;
      const nextMedia = saved.media.filter(([id]) => !sent.has(id));
      if (!nextText && !nextMedia.length) convDrafts.delete(convId);
      else convDrafts.set(convId, {text: nextText, media: nextMedia});
    },
    getOperatorSaleName() {return 'QA';},
    loadSelectedConversation: async () => {},
    showToast(msg) {toasts.push(msg);},
    fetch(url) {return new Promise(resolve => pending.push({url, resolve}));},
  };
  vm.createContext(c);
  const versions = source.indexOf('const replyVersions =');
  const draft = source.indexOf('const saveCurrentDraft =', versions);
  assert(versions > 0 && draft > versions);
  vm.runInContext(source.slice(versions, draft), c);
  vm.runInContext(source.slice(start, end).replace(/\n    }\s*$/, ''), c);
  if (includeExtended) {
    vm.runInContext(
      `${source.slice(extStart, extEnd)}\nthis.submitExtendedHumanReply = submitExtendedHumanReply;`,
      c,
    );
  }
  return {c, pending, toasts};
}
const failures = [];
async function check(name, run) {
  try {await run(); console.log('PASS', name);} catch(e) {failures.push(name); console.error('FAIL', name, e.message);}
}
await check('Enter twice creates one request', async () => {
  const {c,pending} = fixture();
  const a = c.submit({preventDefault() {}});
  const b = c.submit({preventDefault() {}});
  const count = pending.length;
  pending.forEach(x => x.resolve(okJson({ok: true, delivery_status: 'queued', created_task_id: 'tsk_1'})));
  await Promise.all([a,b]);
  assert.equal(count, 1);
});
await check('Delayed send A preserves draft B', async () => {
  const {c,pending} = fixture();
  const a = c.submit({preventDefault() {}});
  c.selectedConvId = 'B'; c.loadedConvId = 'B'; c.pkReplyInput.value = 'draft B';
  c.inboxAttachedMedia.add('media-B');
  pending[0].resolve(okJson({ok: true, delivery_status: 'queued', created_task_id: 'tsk_1'})); await a;
  assert.equal(c.pkReplyInput.value, 'draft B');
  assert(c.inboxAttachedMedia.has('media-B'));
});
await check('Invalid or incomplete JSON preserves draft without fake success', async () => {
  const {c,pending,toasts} = fixture();
  c.inboxAttachedMedia.add('media-A'); c.syncInboxMediaTray();
  const a = c.submit({preventDefault() {}});
  pending[0].resolve({ok: true, async json() {throw new SyntaxError('bad json');}});
  await a;
  assert.equal(c.pkReplyInput.value, 'draft A');
  assert(c.inboxAttachedMedia.has('media-A'));
  assert(toasts.some(t => t.includes('chưa xác nhận') && t.includes('giữ nguyên')));

  const b = c.submit({preventDefault() {}});
  pending[1].resolve(okJson({ok: true})); // missing delivery_status
  await b;
  assert.equal(c.pkReplyInput.value, 'draft A');
  assert(c.inboxAttachedMedia.has('media-A'));
});
await check('Edits and newly attached media while pending are preserved', async () => {
  const {c,pending} = fixture();
  c.inboxAttachedMedia.add('media-A'); c.syncInboxMediaTray();
  const a = c.submit({preventDefault() {}});
  c.pkReplyInput.value = 'draft A them nua';
  c.inboxAttachedMedia.add('media-new'); c.syncInboxMediaTray();
  pending[0].resolve(okJson({ok: true, delivery_status: 'queued', created_task_id: 'tsk_2'}));
  await a;
  assert.equal(c.pkReplyInput.value, 'draft A them nua');
  assert(!c.inboxAttachedMedia.has('media-A'));
  assert(c.inboxAttachedMedia.has('media-new'));
});
await check('Honest delivery status toasts for queued, sent, blocked, failed, uncertain', async () => {
  const cases = [
    [{ok: true, delivery_status: 'queued', created_task_id: 't1'}, 'hàng đợi', ''],
    [{ok: true, delivery_status: 'sent', created_task_id: 't2'}, 'Đã gửi tin nhắn tới kênh khách', ''],
    [{ok: true, delivery_status: 'blocked', dispatch_detail: 'STOP_ALL', created_task_id: 't3'}, 'chặn gửi', 'draft A'],
    [{ok: true, delivery_status: 'failed', dispatch_detail: 'META_500', created_task_id: 't4'}, 'thất bại', 'draft A'],
    [{ok: true, delivery_status: 'uncertain', dispatch_detail: 'TIMEOUT', created_task_id: 't5'}, 'UNCERTAIN', ''],
  ];
  for (const [payload, expectedToast, expectedInput] of cases) {
    const {c,pending,toasts} = fixture();
    const p = c.submit({preventDefault() {}});
    pending[0].resolve(okJson(payload));
    await p;
    assert(toasts.at(-1)?.includes(expectedToast), `Expected "${expectedToast}" in "${toasts.at(-1)}"`);
    assert.equal(c.pkReplyInput.value, expectedInput);
  }
});
await check('Extended reply preserves composer, media, saved draft, and AI banner on unknown/missing/non-string/invalid JSON/HTTP errors', async () => {
  const unconfirmedResponses = [
    okJson({ok: true, delivery_status: 'unknown_status'}),
    okJson({ok: true}),
    okJson({ok: true, delivery_status: 123}),
    okJson({ok: true, delivery_status: {code: 'sent'}}),
    okJson({ok: true, delivery_status: '   '}),
    {ok: true, async json() {throw new SyntaxError('bad json');}},
    {ok: true}, // missing json()
  ];
  for (const resp of unconfirmedResponses) {
    const {c, pending, toasts} = fixture({includeExtended: true});
    c.inboxAttachedMedia.add('media-A'); c.syncInboxMediaTray(); c.saveCurrentDraft('A');
    const p = c.submitExtendedHumanReply({replyMode: 'private_reply', clearComposerOnSuccess: true});
    pending[0].resolve(resp);
    await p;
    assert.equal(c.pkReplyInput.value, 'draft A');
    assert(c.inboxAttachedMedia.has('media-A'));
    assert.equal(c.convDrafts.get('A')?.text, 'draft A');
    assert.equal(c.pkAiDraftBanner.hidden, false);
    const toast = toasts.at(-1) || '';
    assert(toast.includes('chưa xác nhận') && toast.includes('giữ nguyên'), `Unexpected unconfirmed toast: "${toast}"`);
    assert(!toast.includes('hàng đợi'), `Must not report fake queued: "${toast}"`);
  }

  for (const httpErr of [
    {ok: false, status: 422, async json() {return {detail: 'Ảnh lỗi'};}},
    {ok: false, status: 500, async json() {throw new SyntaxError('html 500');}},
  ]) {
    const {c, pending, toasts} = fixture({includeExtended: true});
    c.inboxAttachedMedia.add('media-A'); c.syncInboxMediaTray(); c.saveCurrentDraft('A');
    const p = c.submitExtendedHumanReply({replyMode: 'private_reply', clearComposerOnSuccess: true});
    pending[0].resolve(httpErr);
    await p;
    assert.equal(c.pkReplyInput.value, 'draft A');
    assert(c.inboxAttachedMedia.has('media-A'));
    assert.equal(c.convDrafts.get('A')?.text, 'draft A');
    assert.equal(c.pkAiDraftBanner.hidden, false);
    assert(toasts.at(-1)?.includes('chưa thành công'));
  }
});
await check('Extended reply preserves composer/media/draft/banner on blocked and failed, and reports honest status toasts', async () => {
  const cases = [
    [{ok: true, delivery_status: 'blocked', dispatch_detail: 'STOP_ALL_ACTIVE'}, 'chặn gửi', 'draft A', true, false],
    [{ok: true, delivery_status: 'failed', dispatch_detail: 'META_500'}, 'thất bại', 'draft A', true, false],
    [{ok: true, delivery_status: 'uncertain', dispatch_detail: 'TIMEOUT'}, 'UNCERTAIN', '', false, true],
    [{ok: true, delivery_status: 'sent', learned: {learned: true}}, 'Đã gửi tin nhắn riêng', '', false, true],
    [{ok: true, delivery_status: 'queued'}, 'hàng đợi', '', false, true],
    [{ok: true, delivery_status: 'recorded_only'}, 'Bridge', '', false, true],
    [{ok: true, delivery_status: 'ignored'}, 'bỏ qua', '', false, true],
  ];
  for (const [payload, expectedToast, expectedInput, keepMedia, bannerHidden] of cases) {
    const {c, pending, toasts} = fixture({includeExtended: true});
    c.inboxAttachedMedia.add('media-A'); c.syncInboxMediaTray(); c.saveCurrentDraft('A');
    const p = c.submitExtendedHumanReply({replyMode: 'private_reply', clearComposerOnSuccess: true});
    pending[0].resolve(okJson(payload));
    await p;
    const toast = toasts.at(-1) || '';
    assert(toast.includes(expectedToast), `Expected "${expectedToast}" in "${toast}"`);
    if (payload.delivery_status === 'recorded_only' || payload.delivery_status === 'ignored') {
      assert(!toast.includes('hàng đợi') && !toast.includes('Đã gửi tin nhắn'), `Misleading toast: "${toast}"`);
    }
    assert.equal(c.pkReplyInput.value, expectedInput);
    assert.equal(c.inboxAttachedMedia.has('media-A'), keepMedia);
    assert.equal(c.convDrafts.has('A'), keepMedia);
    assert.equal(c.pkAiDraftBanner.hidden, bannerHidden);
  }
});
await check('Extended reply guards double-click, A->B switch, concurrent edits/media, and AI overrideText', async () => {
  // Double-click creates only 1 request
  {
    const {c, pending} = fixture({includeExtended: true});
    const a = c.submitExtendedHumanReply({replyMode: 'private_reply', clearComposerOnSuccess: true});
    const b = c.submitExtendedHumanReply({replyMode: 'private_reply', clearComposerOnSuccess: true});
    assert.equal(pending.length, 1);
    pending[0].resolve(okJson({ok: true, delivery_status: 'sent'}));
    await Promise.all([a, b]);
  }
  // Delayed A response preserves B composer, media, and banner
  {
    const {c, pending} = fixture({includeExtended: true});
    c.saveCurrentDraft('A');
    const a = c.submitExtendedHumanReply({replyMode: 'private_reply', clearComposerOnSuccess: true});
    c.selectedConvId = 'B'; c.loadedConvId = 'B';
    c.pkReplyInput.value = 'draft B';
    c.inboxAttachedMedia.add('media-B'); c.syncInboxMediaTray();
    pending[0].resolve(okJson({ok: true, delivery_status: 'sent'}));
    await a;
    assert.equal(c.pkReplyInput.value, 'draft B');
    assert(c.inboxAttachedMedia.has('media-B'));
    assert.equal(c.pkAiDraftBanner.hidden, false);
    assert.equal(c.convDrafts.has('A'), false);
  }
  // Edits & newly attached media while pending are preserved
  {
    const {c, pending} = fixture({includeExtended: true});
    c.inboxAttachedMedia.add('media-A'); c.syncInboxMediaTray(); c.saveCurrentDraft('A');
    const a = c.submitExtendedHumanReply({replyMode: 'private_reply', clearComposerOnSuccess: true});
    c.pkReplyInput.value = 'draft A them nua';
    c.inboxAttachedMedia.add('media-new'); c.syncInboxMediaTray();
    pending[0].resolve(okJson({ok: true, delivery_status: 'queued'}));
    await a;
    assert.equal(c.pkReplyInput.value, 'draft A them nua');
    assert(!c.inboxAttachedMedia.has('media-A'));
    assert(c.inboxAttachedMedia.has('media-new'));
  }
  // AI overrideText send (clearComposerOnSuccess: false) never wipes composer/media/draft
  {
    const {c, pending} = fixture({includeExtended: true});
    c.inboxAttachedMedia.add('media-A'); c.syncInboxMediaTray(); c.saveCurrentDraft('A');
    const a = c.submitExtendedHumanReply({
      overrideText: 'AI goi y gui ngay',
      replyMode: 'comment',
      learnReply: true,
      clearComposerOnSuccess: false,
    });
    pending[0].resolve(okJson({ok: true, delivery_status: 'sent', learned: {learned: true}}));
    await a;
    assert.equal(c.pkReplyInput.value, 'draft A');
    assert(c.inboxAttachedMedia.has('media-A'));
    assert.equal(c.convDrafts.get('A')?.text, 'draft A');
    assert.equal(c.pkAiDraftBanner.hidden, true);
  }
});
await check('Late send results preserve a newly selected quote, even on the same message', async () => {
  for (const extended of [false, true]) {
    for (const status of [200, 403, 404, 422]) {
      const {c, pending} = fixture({includeExtended: true});
      c.activeReplyTo = {convId: 'A', id: 'parent', selection: Symbol()};
      c.clearReplyToPreview = c.invalidateActiveReplyTo = () => {c.activeReplyTo = null;};
      const request = extended ? c.submitExtendedHumanReply({clearComposerOnSuccess: true})
        : c.submit({preventDefault() {}});
      const newer = {...c.activeReplyTo, selection: Symbol()};
      c.activeReplyTo = newer;
      pending[0].resolve({...okJson({ok: status === 200, delivery_status: 'queued'}), status, ok: status === 200});
      await request;
      assert.equal(c.activeReplyTo, newer);
    }
  }
});
if (failures.length) process.exitCode = 1;

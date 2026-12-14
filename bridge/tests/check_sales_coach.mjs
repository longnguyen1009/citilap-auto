// Run with node tests/check_sales_coach.mjs. Exercise actual card handlers without a provider.
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const js = fs.readFileSync(new URL("../app/web/static/app.js", import.meta.url), "utf8");
const start = js.indexOf("function renderSalesCoach(");
const end = js.indexOf("const loadCrmExtrasForConv", start);
assert(start > 0 && end > start);
function element() {
  return {
    children: [], style: {}, classList: { add() {} },
    replaceChildren() { this.children = []; },
    appendChild(child) { this.children.push(child); },
    setAttribute() {},
    addEventListener(name, handler) { this[name] = handler; },
    contains(child) { return child === this || this.children.some(n => n.contains(child)); },
    all() { return [this, ...this.children.flatMap(n => n.all())]; },
  };
}
const root = element();
const get = label => root.all().find(n => n.textContent === label);
const drafts = [];
const requests = [];
const ctx = {
  $: () => root, document: { createElement: element }, selectedConvId: "A", pkCsrf: "test", FormData,
  window: { confirm: () => true }, isConvReadyForSend: () => true,
  runGuidedAiDraft: options => drafts.push(options.explicitInstruction),
  fetch: async (path, options) => {
    requests.push({ path, body: options.body });
    return { ok: true, json: async () => ({ ok: true }) };
  },
  aiSuggestGen: 0, aiSuggestInFlightConv: "", renderAiDraftBanner() {}, renderAiActivityBar() {},
  syncComposerControls() {}, showToast() {}, loadCrmExtrasForConv() {},
};
vm.runInNewContext(js.slice(start, end), ctx);
const card = {
  version: 9, stage: "So sánh", next: "Kiểm tra", choices: [
    { sku: "abc", model: "A", price: 18000000, verify: ["TGP"] },
    { sku: "xyz", model: "B", price: 19000000 },
  ],
  comparison: { first: "abc", second: "xyz", difference_vnd: 1000000, differences: { RAM: ["16GB", "32GB"] } },
};
ctx.renderSalesCoach(card, "A");
assert(get("RAM · 16GB / 32GB"));
assert(get("Cần kiểm tra · TGP"));
get("So sánh 2 máy").click();
assert.match(drafts[0], /abc.*xyz/);
assert.equal(requests.length, 0);
const reset = get("Quên nhu cầu");
ctx.selectedConvId = "B";
await reset.click();
assert.equal(requests.length, 0);
ctx.selectedConvId = "A";
ctx.window.confirm = () => false;
await reset.click();
assert.equal(requests.length, 0);
ctx.window.confirm = () => true;
await reset.click();
assert.equal(requests.length, 1);
assert.equal(requests[0].path, "/api/brain/sales/memory/A");
assert.equal(requests[0].body.get("version"), "9");
assert.equal(requests[0].body.get("action"), "reset");
ctx.renderSalesCoach({ ...card, waiting: true }, "A");
assert(!get("Nháp tư vấn"));
await reset.click();
assert.equal(requests.length, 1);
ctx.renderSalesCoach({ ...card, ai_memory: true, instruction: "Đã nhận chụp ảnh" }, "A");
const instruction = root.all().find(n => n.maxLength === 240);
assert.equal(instruction.value, "Đã nhận chụp ảnh");
instruction.value = "Đang chờ kho";
await get("Lưu chỉ dẫn cho AI").click();
assert.equal(requests[1].body.get("action"), "edit");
assert.equal(requests[1].body.get("correction"), "Đang chờ kho");
await get("Gỡ chỉ dẫn").click();
assert.equal(requests[2].body.get("action"), "clear");
console.log("PASS Sales card comparison, confirmation, context switch and reset.");

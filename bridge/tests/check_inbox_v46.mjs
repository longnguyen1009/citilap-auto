// Run with node tests/check_inbox_v46.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const read = path => fs.readFileSync(new URL("../app/web/" + path, import.meta.url), "utf8");
const js = read("static/app.js");
const html = read("templates/inbox.html");
function block(a,b) {
  const start = js.indexOf(a);
  const end = js.indexOf(b, start);
  assert(start >= 0 && end > start);
  return js.slice(start, end);
}
function el(attrs = {}) {
  return {
    children: [], textContent: "", value: "", hidden: false, classList: { toggle() {} },
    getAttribute(k) {return attrs[k];},
    setAttribute(k,v) {attrs[k] = v;},
    addEventListener(k,f) {this[k] = f;},
    appendChild(child) {this.children.push(child);},
    replaceChildren() {this.children = [];},
    focus() {this.focused = true;},
  };
}
const nodes = {};
const tabs = [...html.matchAll(/role="tab" id="(pk-tab-[a-z]+)" aria-controls="(pk-pane-[a-z]+)"/g)]
  .map(([,id,pane]) => {
    assert(html.includes('id="' + pane + '" aria-labelledby="' + id + '"'));
    nodes["#" + pane] = el();
    const tab = nodes["#" + id] = el({"aria-controls":pane});
    tab.id = id;
    return tab;
  });
assert.equal(tabs.length,5);
nodes["#pk-work-tabs"] = {querySelectorAll: () => tabs, parentElement: {}};
for (const key of ["queue-order","queue-total","grade","grade-label","grade-body"]) nodes["#pk-"+key]=el();
const editor = el();
const ctx = {
  editReason:el(),
  $: id => nodes[id], pkConvList:null, pkReplyInput:el(), pkConvSearch:el(),
  pkAiDraftEditor:editor, pkAiDraftBanner:el(), pkAiDraftTextEl:el(), pkAiDraftLearnWrap:null,
  currentOriginalDraftText:"", currentDraftInstruction:"", selectedConvId:"A", dismissedDraftSig:"",
  document:{ addEventListener(){},createElement:()=>el(),getElementById:id=>nodes["#"+id] },
  localStorage:{getItem:()=>null,setItem(){}},
};
vm.runInNewContext(block("const foldText = text", "const showMatch") +
  block("const workTabs =", "const setLightboxZoomed") +
  block("const grade = ", "if (pkAiDraftEditor) {") +
  "this.render = renderAiDraftBanner;",ctx);
tabs[2].click();
assert(!nodes["#pk-pane-stock"].hidden);
tabs[2].keydown({key:"End",preventDefault(){}});
assert(!nodes["#pk-pane-history"].hidden);
assert.equal(tabs.filter(t=>t.tabIndex===0).length,1);
function row(origin,text,handoff="AI_AUTO") {
  const row = el({"data-last-origin":origin,"data-conv-handoff":handoff});
  row.querySelector = sel=>sel==="[data-conv-snippet]" ? {textContent:text} : null;
  return row;
}
const wait=row("CUSTOMER","vâng","WAITING_HUMAN");
const hot=row("CUSTOMER","chốt đơn nhé");
const cold=row("CUSTOMER","chưa chốt đơn");
const sale=row("AI","chốt đơn nhé");
const queue=[cold,sale,hot,wait];
nodes["#pk-queue-order"].value="priority";
ctx.orderQueue(queue);
assert.deepEqual(queue,[wait,hot,cold,sale]);
nodes["#pk-queue-order"].value="buy";
ctx.orderQueue(queue);
assert.equal(queue[0],hot);
ctx.render("A","bản đầu",{forceEditor:true});
ctx.showGrade({criteria:{style:10},maxima:{style:10},route:"draft",score:85,round:2},"bản đầu");
assert.match(nodes["#pk-grade-label"].textContent,/85\/100/);
editor.value="Sale vừa sửa";
editor.input();
assert(nodes["#pk-grade"].hidden);
ctx.render("A","bản đầu");
assert.equal(editor.value,"Sale vừa sửa");
console.log("PASS tabs, priority, buy intent, score invalidation and edited draft preservation");

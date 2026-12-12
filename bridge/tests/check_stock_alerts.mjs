// Offline contract for the actual inbox watch panel.
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
const src = fs.readFileSync(new URL("../app/web/static/app.js", import.meta.url), "utf8");
const start = src.indexOf("const stockAlerts =");
const end = src.indexOf("function renderSalesCoach(",start);
assert(start > 0 && end > start);
function element() {
  return {
    textContent:"", children:[],
    replaceChildren(){this.children=[];this.textContent="";},
    append(...nodes){this.children.push(...nodes);},
    appendChild(node){this.children.push(node);},
    addEventListener(name,fn){this[name]=fn;},
    contains(child){return this.children.includes(child);},
  };
}
const list=element(), counter=element(), panel=element();
const elements={"#pk-stock-alerts":panel,"#pk-stock-list":list,"#pk-stock-count":counter};
const data={cid:"a",customer:"Test",channel:"ZALO",sku:"SKU",draft:"<test>",version:7,signature:"v"};
let result={watching:1,items:[data]};
const posts=[];
const ctx = {
  $:key=>elements[key], pkCsrf:"local", selectedConvId:"b", FormData,
  document:{hidden:false,createElement:element}, showToast(){},
  fetch:async(path,opts)=>{
    if (opts.method==="POST") {
      posts.push({path,body:opts.body});
      result={items:[],watching:0};
      return {ok:true,json:async()=>({ok:true})};
    }
    return {ok:true,json:async()=>result};
  },
};
vm.runInNewContext(src.slice(start,end),ctx);
await ctx.loadStockAlerts();
assert.equal(posts.length,0);
assert.equal(list.children[0].children[1].textContent,"<test>");
const expired=list.children[0].children[2];
await ctx.loadStockAlerts();
expired.click();
assert.equal(posts.length,0);
const save=list.children[0].children[2];
save.click();
save.click();
await new Promise(resolve=>setImmediate(resolve));
assert.equal(posts.length,1);
assert.equal(posts[0].path,"/api/brain/sales/stock/a");
assert.equal(posts[0].body.get("action"),"draft");
assert.equal(posts[0].body.get("signature"),"v");
assert(panel.hidden);
result={items:[],stale:true};
await ctx.loadStockAlerts();
assert(!panel.hidden);
assert.match(counter.textContent,/Chờ kho/);
console.log("PASS stock alerts preview, stale click, double-click, customer binding and stale catalog");

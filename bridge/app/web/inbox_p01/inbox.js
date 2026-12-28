// P0.1 only: this module never calls a live API or creates a channel operation.
const $ = id => document.getElementById(id);
const el = (tag, text, cls) => {
  const n = document.createElement(tag);
  if (text !== undefined) n.textContent = text;
  if (cls) n.className = cls;
  return n;
};
const data = await fetch("./fixture.json", {cache: "no-store", credentials: "omit"}).then(r => {
  if (!r.ok) throw Error("Không tải được dữ liệu mẫu");
  return r.json();
});
if (data.synthetic !== true || data.schema_version !== "p0.1-fixture-1") throw Error("Chỉ cho phép dữ liệu giả P0.1");
let principal, account, conversation, offline = false, composing = false, note = false, searchAnchor = null;
const drafts = new Map(), attachments = new Map(), sent = new Map(), localTags = new Map();
const selectedTags = {include: new Set(), exclude: new Set()};
const key = () => [principal.id, account, conversation].join("|");
const normal = s => String(s ?? "").normalize("NFD").replace(/\p{Diacritic}/gu,"").replace(/đ/gi,"d").toLowerCase();
const allowed = () => data.conversations.filter(c => principal.accounts.includes(c.account_id) && c.account_id === account);
const current = () => allowed().find(c => c.id === conversation);
const messages = () => {
  if (!current()) return [];
  const unique = new Map();
  for (const m of data.messages) if (m.conversation_id === conversation) unique.set(m.id,m);
  return [...unique.values()].sort((a,b)=>a.sequence-b.sequence || a.id.localeCompare(b.id));
};
function option(select, value, title) {
  const o = el("option",title); o.value=value; select.append(o);
}
function clearAttachments() {
  for (const parts of attachments.values()) for (const p of parts) URL.revokeObjectURL(p.url);
  attachments.clear();
  $("attachment").value="";
}
function closeQuick() {
  $("quick-panel").hidden=true; $("quick-reply").setAttribute("aria-expanded","false");
  $("quick-search").value=""; $("quick-results").replaceChildren();
}
function clearSelection() {
  closeQuick(); setPanel("info");
  if ($("viewer").open) $("viewer").close();
  $("viewer-img").removeAttribute("src"); $("viewer-label").textContent="";
  $("message-search").value=""; $("search-results").replaceChildren(); $("search-panel").hidden=true; searchAnchor=null;
  composing=false;
}
function saveDraft() { if (current()) drafts.set(key(), {text:$("draft").value,note}); }
function restoreDraft() {
  const d=current()? drafts.get(key()):null;
  $("draft").value=d?.text??""; note=d?.note??false;
  $("note").setAttribute("aria-pressed",String(note));
  renderComposer();
}
function choosePrincipal(id) {
  principal=data.users.find(u=>u.id===id);
  if (!principal) throw Error("Unknown synthetic role");
  drafts.clear(); sent.clear(); localTags.clear(); resetTagFilters(); clearAttachments(); clearSelection();
  $("account").replaceChildren();
  for (const a of data.accounts.filter(a=>principal.accounts.includes(a.id))) option($("account"),a.id,a.name);
  account=$("account").value; conversation=allowed()[0]?.id;
  $("list-search").value=""; render(); restoreDraft();
}
function chooseAccount(id) {
  if(!principal.accounts.includes(id)) return;
  saveDraft(); clearSelection();
  account=id; conversation=allowed()[0]?.id; $("list-search").value="";
  render(); restoreDraft();
}
function chooseConversation(id) {
  if(!allowed().some(c=>c.id===id)) return;
  saveDraft(); clearSelection(); conversation=id;
  document.querySelector(".workspace").classList.remove("list-open");
  render(); restoreDraft();
}
function tagsFor(c) {return localTags.get(c.id)??new Set(c.tags??[]);}
function tagChip(tag) {
  const chip=el("span",tag.label,"tag-chip"); chip.dataset.color=tag.color; return chip;
}
function resetTagFilters() {
  selectedTags.include.clear(); selectedTags.exclude.clear();
  $("tag-condition").value="all";
  for(const input of document.querySelectorAll("#tag-filter input"))input.checked=false;
}
function matchesTags(c) {
  const tags=tagsFor(c), include=[...selectedTags.include], exclude=[...selectedTags.exclude];
  const has=(id)=>id==="untagged"?tags.size===0:tags.has(id);
  const mode=$("tag-condition").value;
  return !exclude.some(has)&&(!include.length||(mode==="all"?include.every(has):include.some(has)));
}
function setupTagFilters() {
  for(const mode of ["include","exclude"]){
    for(const t of [{id:"untagged",label:"Không gắn thẻ"},...data.tags]){
      const label=el("label");const input=el("input");input.type="checkbox";input.value=t.id;
      input.dataset.filterMode=mode; input.addEventListener("change",()=>{if(input.checked)selectedTags[mode].add(t.id);else selectedTags[mode].delete(t.id);renderList();});
      label.append(input,document.createTextNode(t.label));$(mode+"-tags").append(label);
    }
  }
}
function renderQuickTags() {
  const c=current(), box=$("quick-tags"), panel=$("info-tags");box.replaceChildren();panel.replaceChildren();
  if(!c)return;
  const active=tagsFor(c);
  for(const t of data.tags){
    const button=el("button",t.label,"tag-chip");button.type="button";button.dataset.color=t.color;
    button.dataset.tagId=t.id;button.setAttribute("aria-pressed",String(active.has(t.id)));
    button.addEventListener("click",()=>{const saved=new Set(tagsFor(c));if(saved.has(t.id))saved.delete(t.id);else saved.add(t.id);localTags.set(c.id,saved);renderList();renderQuickTags();});
    box.append(button);if(active.has(t.id))panel.append(tagChip(t));
  }
}
function renderQuickReplies() {
  const q=normal($("quick-search").value), list=$("quick-results");list.replaceChildren();
  for(const r of data.quick_replies.filter(r=>normal(r.shortcut+" "+r.topic+" "+r.text).includes(q))){
    const b=el("button",r.shortcut+" · "+r.topic+" · "+r.text);b.type="button";b.dataset.shortcut=r.shortcut;
    b.addEventListener("click",()=>{$("draft").value=[$("draft").value.trim(),r.text].filter(Boolean).join(" ");saveDraft();closeQuick();renderComposer();$("draft").focus();});list.append(b);
  }
}
function setPanel(which) {
  const order=which==="order";
  $("info-tab").setAttribute("aria-selected",String(!order)); $("order-tab").setAttribute("aria-selected",String(order));
  $("info-panel").hidden=order; $("order-panel").hidden=!order;
  const c=current();
  const verified=Boolean(c?.kind==="PERSON"&&c.identity_verified===true&&principal.view_phone);
  $("order-policy").textContent=verified?"Danh tính mẫu, chỉ xem bố cục P0.1.":"Cần mở hội thoại cá nhân đã xác minh; không gán số trong nhóm làm khách hàng.";
  $("order-preview").hidden=!verified; $("order-customer").textContent=verified?c.name:"";
}
function renderList() {
  const list=$("conversations"), query=normal($("list-search").value);
  list.replaceChildren();
  const filtered=allowed().filter(c=>matchesTags(c)&&normal([c.name,c.source_name,c.crm_alias,principal.view_phone?c.phone:""].join(" ")).includes(query));
  $("count").textContent=String(filtered.length);
  for(const c of filtered) {
    const b=el("button",undefined,"thread"); b.type="button"; b.dataset.conversationId=c.id;
    b.setAttribute("aria-current",String(c.id===conversation));
    b.append(el("span",c.kind==="GROUP"?"N":"C","avatar"));
    const t=el("span",undefined,"thread-text"); t.append(el("b",c.source_name||c.name),el("small",c.preview)); const chips=el("span",undefined,"thread-tags"); for(const tag of data.tags.filter(t=>tagsFor(c).has(t.id)))chips.append(tagChip(tag)); t.append(chips); b.append(t);
    if(c.unread) b.append(el("span",String(c.unread),"unread"));
    b.addEventListener("click",()=>chooseConversation(c.id)); list.append(b);
  }
}
const rowsFor = n => n===4?[2,2]:n===5?[2,3]:n===9?[3,3,3]:[n];
function completeAlbums(ms) {
  const grouped=new Map(), result=new Map();
  for(const m of ms) {
    const a=m.album;
    if(m.kind!=="IMAGE"||m.revoked||!m.media||!a||typeof a.id!=="string"||!a.id||!Number.isInteger(a.index)||!Number.isInteger(a.total)||a.total<2||a.index<0||a.index>=a.total||!m.sender_id) continue;
    const k=JSON.stringify([m.conversation_id,m.sender_id,a.id,a.total]);
    const group=grouped.get(k)||[]; group.push(m); grouped.set(k,group);
  }
  for(const group of grouped.values()) {
    const total=group[0].album.total;
    if(group.length!==total||new Set(group.map(m=>m.album.index)).size!==total) continue;
    const ordered=[...group].sort((a,b)=>a.album.index-b.album.index);
    result.set(group[0].id, ordered);
  }
  return result;
}
function openMedia(m) {
  if (!principal.read_attachments||!current()||m.conversation_id!==conversation||m.revoked||!m.media) return;
  $("viewer-img").src=m.media.src; $("viewer-img").alt=m.media.alt; $("viewer-label").textContent=m.id;
  $("viewer").showModal();
}
function tile(m) {
  const b=el("button",undefined,"tile"); b.type="button"; b.dataset.messageId=m.id;
  b.setAttribute("aria-label",m.media.alt);
  const img=el("img"); img.src=m.media.src; img.alt=m.media.alt; img.loading="lazy";
  b.append(img); b.addEventListener("click",()=>openMedia(m)); return b;
}
function album(ms) {
  const grid=el("div",undefined,"album"); grid.dataset.albumId=ms[0].album?.id??"single";
  let i=0;
  for(const n of rowsFor(ms.length)) {
    const row=el("div",undefined,"album-row"); row.dataset.count=String(n);
    for(const m of ms.slice(i,i+n)) row.append(tile(m));
    grid.append(row); i+=n;
  }
  if(ms.length>1 && ["album4","album5","album9"].includes(ms[0].album?.id)) {
    const link=el("a","Tải cả album mẫu"); link.href="./"+ms[0].album.id+".zip";
    link.download=ms[0].album.id+".zip"; link.className="album-download"; grid.append(link);
  }
  return grid;
}
function message(m, group) {
  const row=el("article",undefined,"message"); row.id="msg-"+m.id;
  const b=el("div",undefined,"bubble");
  row.append(el("span","N","avatar"),b); b.append(el("span",m.sender_name,"sender"));
  if(m.revoked) b.append(el("p","Tin đã thu hồi"));
  else if(m.kind==="IMAGE") {
    if(principal.read_attachments&&m.media) b.append(album(group??[m]));
    else b.append(el("span","Không có quyền xem tệp"));
  } else b.append(el("span",m.text));
  b.append(el("time",m.timestamp)); return row;
}
function renderTimeline() {
  const list=$("timeline"); list.replaceChildren();
  const ms=messages(), albums=completeAlbums(ms);
  const skipped=new Set([...albums.values()].flatMap(g=>g.slice(1).map(m=>m.id)));
  if(ms.length) list.append(el("p","Hôm nay · Dữ liệu mẫu","sender"));
  for(const m of ms) if(!skipped.has(m.id)) list.append(message(m,albums.get(m.id)));
  for(const m of sent.get(key())??[]) list.append(message(m));
  list.scrollTop=list.scrollHeight;
}
function jump(id) {
  const node=$("timeline").querySelector("#msg-"+CSS.escape(id)) || $("timeline").querySelector('[data-message-id="'+CSS.escape(id)+'"]');
  if(node) {
    const row=node.closest(".message")??node;
    row.scrollIntoView({block:"center"}); row.classList.add("highlight");
    setTimeout(()=>row.classList.remove("highlight"),1500);
  }
}
function renderInfo() {
  const c=current(); $("group-info").replaceChildren(); $("media-grid").replaceChildren();
  $("crm-alias").textContent=c?.crm_alias??"—";
  if(c?.kind==="GROUP") {
    $("group-info").append(el("strong",c.source_name||c.name),el("p",c.member_count===null?"Số thành viên chưa đồng bộ":c.member_count+" thành viên"));
    for(const m of c.members??[]) $("group-info").append(el("div",m.name));
  } else if(c) $("group-info").append(el("strong",c.name),el("p",principal.view_phone?(c.phone??"Chưa có SĐT"):"Không có quyền xem SĐT"));
  if(principal.read_attachments) {
    for(const m of messages().filter(m=>!m.revoked&&m.media).slice(-8)) $("media-grid").append(tile(m));
  } else $("media-grid").append(el("p","Không có quyền xem tệp"));
}
function render() {
  const c=current(); renderList();
  $("conversation-title").textContent=c?.source_name||c?.name||"Chọn hội thoại";
  $("conversation-subtitle").textContent=c? (c.kind==="GROUP"?(c.member_count===null?"Số thành viên chưa đồng bộ":c.member_count+" thành viên"):"Cá nhân") +" · "+account:"";
  const pin=messages().find(m=>m.pinned&&!m.revoked);
  $("pin").replaceChildren(); $("pin").hidden=!pin;
  if(pin){const b=el("button","Ghim · "+pin.text); b.addEventListener("click",()=>jump(pin.id)); $("pin").append(b);}
  renderTimeline(); renderInfo(); renderQuickTags();
}
function renderComposer() {
  const parts=attachments.get(key())??[];
  $("attachment").disabled=!principal.read_attachments;
  document.querySelector(".attach").hidden=!principal.read_attachments;
  $("attachments").textContent=parts.length?parts.length+" ảnh mẫu đã chọn":"";
  $("send").disabled=offline||!current()||(!($("draft").value.trim())&&!parts.length);
  $("send").textContent=note?"Lưu ghi chú mẫu":"Mô phỏng gửi";
  $("status").textContent=offline?"Mất kết nối giả lập · nháp được giữ":"Bản thử offline · không gửi ra kênh";
}
function addFiles(files) {
  if(!current()||!principal.read_attachments) return;
  const parts=attachments.get(key())??[];
  for(const f of files) {
    if(!["image/png","image/jpeg","image/webp"].includes(f.type)||f.size>5*1024*1024) continue;
    const signature=[f.name,f.size,f.lastModified,f.type].join("|");
    if(parts.some(p=>p.signature===signature)||parts.length>=9) continue;
    parts.push({signature,url:URL.createObjectURL(f)});
  }
  attachments.set(key(),parts); renderComposer();
}
function sendDemo() {
  if(composing||$("send").disabled||!current()) return;
  const text=$("draft").value.trim();
  const items=sent.get(key())??[];
  items.push({id:"demo-local-"+items.length,conversation_id:conversation,sender_name:principal.name,kind:"TEXT",text:(note?"[Ghi chú nội bộ] ":"[Mô phỏng, không gửi] ")+(text||"Ảnh đã chọn"),timestamp:"Bản thử"});
  sent.set(key(),items);
  for(const part of attachments.get(key())??[]) URL.revokeObjectURL(part.url);
  attachments.delete(key()); $("draft").value=""; saveDraft(); renderTimeline(); renderComposer();
}
$("principal").addEventListener("change",()=>choosePrincipal($("principal").value));
$("account").addEventListener("change",()=>chooseAccount($("account").value));
$("list-search").addEventListener("input",renderList);
$("tag-condition").addEventListener("change",renderList);
$("clear-tags").addEventListener("click",()=>{resetTagFilters();renderList();});
$("info-tab").addEventListener("click",()=>setPanel("info"));
$("order-tab").addEventListener("click",()=>setPanel("order"));
$("quick-reply").addEventListener("click",()=>{const open=$("quick-panel").hidden;if(!open){closeQuick();return;}$("quick-panel").hidden=false;$("quick-reply").setAttribute("aria-expanded","true");renderQuickReplies();$("quick-search").focus();});
$("quick-search").addEventListener("input",renderQuickReplies);
$("theme").addEventListener("click",()=>{document.documentElement.dataset.theme=document.documentElement.dataset.theme==="dark"?"light":"dark";});
$("connection").addEventListener("click",()=>{offline=!offline;$("connection").textContent=offline?"Mô phỏng nối lại":"Mô phỏng mất mạng";renderComposer();});
$("show-info").addEventListener("click",()=>{const w=document.querySelector(".workspace");let open;if(matchMedia("(max-width:1000px)").matches){open=w.classList.toggle("info-open");}else{open=!w.classList.toggle("info-closed");}$("show-info").setAttribute("aria-expanded",String(open));});
$("show-list").addEventListener("click",()=>document.querySelector(".workspace").classList.toggle("list-open"));
$("show-search").addEventListener("click",()=>{if($("search-panel").hidden)searchAnchor=$("timeline").scrollTop;$("search-panel").hidden=false;$("message-search").focus();});
$("close-search").addEventListener("click",()=>{$("search-panel").hidden=true;$("message-search").value="";$("search-results").replaceChildren();if(searchAnchor!==null)$("timeline").scrollTop=searchAnchor;searchAnchor=null;});
$("message-search").addEventListener("input",()=>{const q=normal($("message-search").value).trim(), output=$("search-results");output.replaceChildren();if(!q)return;for(const m of messages().filter(m=>!m.revoked&&normal(m.text).includes(q))){const b=el("button",m.text);b.dataset.resultId=m.id;b.addEventListener("click",()=>jump(m.id));output.append(b);}});
$("draft").addEventListener("compositionstart",()=>{composing=true;});
$("draft").addEventListener("compositionend",()=>{composing=false;saveDraft();renderComposer();});
$("draft").addEventListener("input",()=>{saveDraft();renderComposer();});
$("draft").addEventListener("keydown",ev=>{if(ev.key==="Enter"&&!ev.shiftKey&&!ev.isComposing&&!composing&&ev.keyCode!==229){ev.preventDefault();sendDemo();}});
$("draft").addEventListener("paste",ev=>{const files=[...(ev.clipboardData?.items??[])].filter(i=>i.kind==="file").map(i=>i.getAsFile()).filter(Boolean);if(files.length){ev.preventDefault();addFiles(files);}});
$("draft").addEventListener("dragover",ev=>ev.preventDefault());
$("draft").addEventListener("drop",ev=>{ev.preventDefault();addFiles(ev.dataTransfer?.files??[]);});
$("attachment").addEventListener("change",()=>{addFiles($("attachment").files??[]);$("attachment").value="";});
$("note").addEventListener("click",()=>{note=!note;$("note").setAttribute("aria-pressed",String(note));saveDraft();renderComposer();});
$("send").addEventListener("click",sendDemo);
$("close-viewer").addEventListener("click",()=>$("viewer").close());
document.addEventListener("keydown",ev=>{if(ev.key==="Escape"){closeQuick();document.querySelector(".workspace").classList.remove("list-open","info-open");if(!$("search-panel").hidden)$("close-search").click();}});
setupTagFilters();
for(const u of data.users) option($("principal"),u.id,u.name);
choosePrincipal($("principal").value);

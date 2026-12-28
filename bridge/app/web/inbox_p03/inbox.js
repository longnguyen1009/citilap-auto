// Trial-only shared v2 client. No connection to a provider API, tokens, or native send path.
const byId = (id) => document.getElementById(id);
const ui = Object.fromEntries(["account","query","search","results","search-status","title","subject","timeline","draft","send","send-status","retry","check","info-account","info-id","info-operation","connection"].map(id => [id, byId(id)]));
const mode = () => document.querySelector('input[name="mode"]:checked').value;
let accounts = new Map(), permissions = {}, active = null, generation = 0, controller = null;
let identity = null, refreshSequence = 0;
const drafts = new Map(), operations = new Map();
const keyOf = (a, c) => JSON.stringify([identity, a, c]);
const currentKey = () => active ? keyOf(active.account_id, active.id) : null;
const csrf = () => document.cookie.split("; ").find(x=>x.startsWith("bridge_csrf="))?.slice("bridge_csrf=".length) || "";
class ApiError extends Error { constructor(status, code) { super(code); this.status=status; } }
async function api(path, {method="GET", body, signal}={}) {
  const headers = {"Accept":"application/json"};
  if (method !== "GET") { headers["Content-Type"]="application/json"; headers["X-CSRF-Token"]=csrf(); }
  const r=await fetch("/api/inbox/v2"+path,{method,headers,body:body===undefined?undefined:JSON.stringify(body),credentials:"same-origin",cache:"no-store",signal});
  if (!r.ok) {
    let detail; try{detail=(await r.json()).detail;}catch{}
    throw new ApiError(r.status,typeof detail==="string"?detail:"REQUEST_FAILED");
  }
  return r.json();
}
function say(el,text){el.textContent=text;}
function clearSearch(){generation++;controller?.abort();controller=null;ui.results.replaceChildren();ui.search.disabled=!ui.account.value;}
function clearChat(){active=null;ui.timeline.replaceChildren();ui.draft.value="";say(ui.title,"Chưa mở hội thoại");say(ui.subject,"Chọn một kết quả tìm kiếm");say(ui["info-account"],"—");say(ui["info-id"],"—");paintControls();}
function revoke(){
  clearSearch();drafts.clear();operations.clear();clearChat();
  ui.account.replaceChildren(new Option("Quyền đã thay đổi",""));ui.search.disabled=true;
  say(ui.connection,"Phiên/quyền đã thay đổi");say(ui["search-status"],"Hãy đăng nhập lại hoặc tải lại quyền.");
}
function statusMessage(err){
  if(err.name==="AbortError")return "";
  if(err.status===429)return "Đã đạt giới hạn tra cứu. Thử lại sau.";
  if(err.status===503)return "Connector ngoại tuyến hoặc chưa sẵn sàng.";
  if(err.status===410)return "Kết quả đã hết hạn. Hãy tra lại.";
  if(err.status===409)return "Yêu cầu xung đột. Hãy làm mới hội thoại.";
  if(err.status===422)return "Thông tin chưa hợp lệ.";
  return "Không nhận được phản hồi. Hãy kiểm tra kết nối.";
}
function paintControls(){
  const k=currentKey(), op=k?operations.get(k):null;
  const busy=op&&["sending","unknown","queued","uncertain","blocked","checking","rejected"].includes(op.state);
  const can=Boolean(active&&permissions.send&&active.capabilities?.send_text&&!busy);
  ui.draft.disabled=!active||Boolean(busy)||!permissions.send;
  ui.send.disabled=!can||!ui.draft.value.trim();
  ui.retry.hidden=!(op?.state==="unknown");ui.check.hidden=!op?.id;
  ui.retry.disabled=op?.state==="sending";ui.check.disabled=op?.state==="checking";
  say(ui["send-status"],op?.label||(active?"Soạn tin rồi bấm Gửi.":"Chưa mở hội thoại."));
  say(ui["info-operation"],op?.id?op.id+" · "+op.label:op?.label||"Chưa có lệnh gửi.");
}
function messageNode(m){
  const node=document.createElement("article");node.className="message"+(m.sender_origin==="CUSTOMER"?"":" staff");
  const name=document.createElement("strong");name.textContent=m.sender_name||"Tin nhắn";node.append(name);
  const p=document.createElement("div");p.textContent=m.content_text||"";node.append(p);
  const time=document.createElement("small");time.textContent=[m.created_at_vn||"",m.delivery_status?opStatus(m.delivery_status):""].filter(Boolean).join(" · ");node.append(time);
  return node;
}
function showHistory(data,aid,cid){
  const c=data.conversation;
  if(!c||c.account_id!==aid||c.id!==cid)throw new ApiError(409,"TARGET_MISMATCH");
  active=c;const k=currentKey();
  if(operations.get(k)?.state==="rejected")operations.delete(k);
  say(ui.title,c.customer_name||"Hội thoại");say(ui.subject,c.account_name||aid);
  say(ui["info-account"],c.account_name||aid);say(ui["info-id"],cid);
  ui.timeline.replaceChildren(...(data.messages||[]).map(messageNode));
  ui.draft.value=drafts.get(k)||"";paintControls();
}
async function openResult(result,gen,aid){
  if(gen!==generation||aid!==ui.account.value)return;
  const local=new AbortController();controller?.abort();controller=local;
  say(ui["search-status"],"Đang mở hội thoại…");
  try{
    let cid=result.id;
    if(result.lookup_id){
      const opened=await api("/zalo/open-conversation",{method:"POST",body:{account_id:aid,lookup_id:result.lookup_id},signal:local.signal});
      if(opened.account_id!==aid)throw new ApiError(409,"TARGET_MISMATCH");
      cid=opened.conversation_id;
    }
    if(gen!==generation||local.signal.aborted)return;
    const history=await api("/conversations/"+encodeURIComponent(cid)+"/messages",{signal:local.signal});
    if(gen!==generation||local.signal.aborted||aid!==ui.account.value)return;
    showHistory(history,aid,cid);say(ui["search-status"],"Đã mở hội thoại.");
  }catch(e){if(gen!==generation||local.signal.aborted)return;if(e.status===401||e.status===403)revoke();else say(ui["search-status"],statusMessage(e));}
}
function resultCard(result,gen,aid,label){
  const card=document.createElement("article");card.className="result";
  const name=document.createElement("strong");name.textContent=result.customer_name||result.display_name||"Khách";
  const sub=document.createElement("small");sub.textContent=label;
  const btn=document.createElement("button");btn.type="button";btn.textContent="Mở hội thoại";
  btn.addEventListener("click",()=>{btn.disabled=true;openResult(result,gen,aid).finally(()=>{btn.disabled=false;});});
  card.append(name,sub,btn);return card;
}
async function search(e){
  e.preventDefault();const aid=ui.account.value,q=ui.query.value.trim(),m=mode();
  clearSearch();const gen=generation;
  if(!aid||!q){say(ui["search-status"],"Chọn nick và nhập nội dung tìm.");return;}
  if(m==="zalo"&&(!permissions.lookup_phone||!accounts.get(aid)?.lookup_available)){say(ui["search-status"],"Nick này chưa có quyền hoặc connector tra cứu.");return;}
  const local=new AbortController();controller=local;ui.search.disabled=true;say(ui["search-status"],"Đang tìm…");
  try{
    if(m==="zalo"){
      const result=await api("/zalo/phone-lookups",{method:"POST",body:{account_id:aid,phone:q,request_id:crypto.randomUUID()},signal:local.signal});
      if(gen!==generation||local.signal.aborted||aid!==ui.account.value)return;
      if(result.account_id!==aid)throw new ApiError(409,"TARGET_MISMATCH");
      if(result.status==="FOUND")ui.results.append(resultCard(result,gen,aid,"Tìm trên Zalo · không tự kết bạn"));
      say(ui["search-status"],result.status==="FOUND"?"Đã tìm thấy. Chọn Mở hội thoại.":"Không tìm thấy tài khoản.");
    }else{
      const result=await api("/crm/search",{method:"POST",body:{account_id:aid,query:q},signal:local.signal});
      if(gen!==generation||local.signal.aborted||aid!==ui.account.value)return;
      for(const row of result.threads||[])if(row.account_id===aid)ui.results.append(resultCard(row,gen,aid,"Trong CRM"));
      say(ui["search-status"],ui.results.childElementCount?"Kết quả trong CRM": "Không tìm thấy trong CRM.");
    }
  }catch(e){if(gen!==generation||local.signal.aborted)return;if(e.status===401||e.status===403)revoke();else say(ui["search-status"],statusMessage(e));}
  finally{if(gen===generation)ui.search.disabled=!ui.account.value;}
}
function opStatus(status){return ({sent:"Đã gửi · biên nhận xác nhận",queued:"Đã xếp hàng · chưa xác nhận gửi",sending:"Đang thực thi · chưa xác nhận",uncertain:"Chưa rõ kết quả · không tự gửi lại",failed:"Thất bại · giữ nháp",blocked:"Bị chặn · cần kiểm tra"})[status]||"Chưa rõ kết quả";}
async function refreshHistory(k,op){
  if(currentKey()!==k)return;
  const c=active, gen=generation, seq=++refreshSequence;
  try{
    const data=await api("/conversations/"+encodeURIComponent(op.cid)+"/messages");
    if(currentKey()!==k||generation!==gen||seq!==refreshSequence||active.id!==c.id)return;
    showHistory(data,c.account_id,c.id);
  }catch(e){
    if(currentKey()===k&&(e.status===401||e.status===403))revoke();
  }
}
function applyReceipt(k,op,r){
  op.id=r.operation_id||r.created_task_id||op.id;
  const status=r.delivery_status||"uncertain";
  op.state=["sent","queued","sending","uncertain","failed","blocked"].includes(status)?status:"uncertain";op.label=opStatus(op.state);
  if(op.state==="sent"&&drafts.get(k)===op.body.text)drafts.set(k,"");
  if(op.state==="sent"&&currentKey()===k){ui.draft.value=drafts.get(k)||"";}
  if(currentKey()===k){paintControls();if(["queued","sending","sent"].includes(op.state))void refreshHistory(k,op);}
}
async function submit(k,op){
  if(op.state==="sending")return;
  op.state="sending";op.label="Đang tạo yêu cầu…";paintControls();
  try{
    const r=await api("/conversations/"+encodeURIComponent(op.cid)+"/messages",{method:"POST",body:op.body});
    if(r.conversation_id!==op.cid)throw new Error("TARGET_MISMATCH");
    applyReceipt(k,op,r);
  }catch(e){
    if(e.status===401||e.status===403){revoke();return;}
    if(e instanceof ApiError&&[409,422].includes(e.status)){op.state="rejected";op.label=statusMessage(e)+" Mở lại hội thoại để kiểm tra; không tự gửi lại.";}
    else if(e instanceof ApiError){op.state="unknown";op.label=statusMessage(e)+" Chỉ gửi lại cùng mã yêu cầu.";}
    else{op.state="unknown";op.label="Mất phản hồi. Chỉ gửi lại cùng mã khi bạn bấm nút.";}
  }
  if(currentKey()===k)paintControls();
}
function send(){
  const k=currentKey();
  if(!k||ui.send.disabled||!ui.draft.value.trim()||!active.capabilities?.send_text)return;
  const op={cid:active.id,body:{request_id:crypto.randomUUID(),text:ui.draft.value,expected_context_version:active.context_version,expected_handoff_version:active.handoff_version,media_ids:[],reply_to_id:""},state:"new"};
  operations.set(k,op);drafts.set(k,ui.draft.value);submit(k,op);
}
async function check(){
  const k=currentKey(),op=operations.get(k);if(!op?.id||op.state==="checking")return;
  const prior=op.state;op.state="checking";paintControls();
  try{const r=await api("/operations/"+encodeURIComponent(op.id));if(r.operation_id!==op.id)throw new Error("RECEIPT_MISMATCH");applyReceipt(k,op,r);}
  catch(e){if(e.status===401||e.status===403){revoke();return;}op.state=prior;op.label="Chưa lấy được biên nhận. Không gửi lại tự động.";}
  if(currentKey()===k)paintControls();
}
byId("search-form").addEventListener("submit",search);
ui.account.addEventListener("change",()=>{clearSearch();clearChat();say(ui["search-status"],"Chọn cách tìm và nhập nội dung.");});
document.querySelectorAll('input[name="mode"]').forEach(x=>x.addEventListener("change",()=>{clearSearch();ui.query.placeholder=mode()==="zalo"?"Số điện thoại Zalo":"Tên hoặc SĐT đã lưu";say(ui["search-status"],"Chọn cách tìm và nhập nội dung.");}));
ui.query.addEventListener("input",clearSearch);
ui.draft.addEventListener("input",()=>{const k=currentKey();if(k)drafts.set(k,ui.draft.value);paintControls();});
ui.draft.addEventListener("keydown",e=>{if(e.key==="Enter"&&!e.shiftKey&&!e.isComposing&&e.keyCode!==229){e.preventDefault();send();}});
ui.send.addEventListener("click",send);
ui.retry.addEventListener("click",()=>{const k=currentKey(),op=operations.get(k);if(op?.state==="unknown")submit(k,op);});
ui.check.addEventListener("click",check);
window.addEventListener("online",()=>{say(ui.connection,"Đã nối lại · không tự gửi");});
window.addEventListener("offline",()=>{say(ui.connection,"Ngoại tuyến · giữ nháp");});
async function start(){
  ui.search.disabled=true;
  try{
    const b=await api("/bootstrap");identity=JSON.stringify([b.user_id,b.grants_fingerprint]);permissions=b.permissions;
    accounts=new Map(b.accounts.map(a=>[a.id,a]));
    for(const a of b.accounts)ui.account.append(new Option(a.name,a.id));
    say(ui.connection,"Quyền đã tải · bản thử");say(ui["search-status"],"Chọn nick trước khi tìm.");
  }catch(e){say(ui.connection,"Không tải được quyền");say(ui["search-status"],statusMessage(e));}
}
start();

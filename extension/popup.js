const $ = (s) => document.querySelector(s);
let ctx = { platform: null, info: null, settings: null };
let recording = false;
let pollTimer = null;
let records = [];

function toast(msg, bad = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.className = `toast show ${bad ? "bad" : ""}`;
  clearTimeout(el._t);
  el._t = setTimeout(() => (el.className = "toast"), 3200);
}

async function bg(type, payload = {}) {
  const res = await chrome.runtime.sendMessage({ type, ...payload });
  if (!res) throw new Error("extension không phản hồi");
  if (!res.ok) throw new Error(res.error || "lỗi không xác định");
  return res;
}

/* ------------------------------ boot / render ----------------------------- */

async function refresh() {
  try {
    ctx = await bg("GET_CONTEXT");
  } catch (err) {
    $("#platform-name").textContent = "Không xác định";
    toast(err.message, true);
    return;
  }
  const info = ctx.info;
  if (ctx.settings?.accountId && $("#account-id")) {
    $("#account-id").value = ctx.settings.accountId;
  }
  $("#platform-name").textContent = info ? `${info.label}` : "Không phải trang hỗ trợ";
  const pill = $("#login-pill");
  if (!info) {
    pill.className = "pill";
    pill.textContent = "—";
    $("#missing").classList.add("hidden");
    $("#btn-sync").disabled = true;
  } else {
    const loggedIn = info.loggedIn;
    pill.className = `pill ${loggedIn ? "ok" : "bad"}`;
    pill.textContent = loggedIn ? `đã đăng nhập · ${info.cookieCount} cookie` : "chưa đăng nhập";
    $("#btn-sync").disabled = !loggedIn;
    const missingEl = $("#missing");
    if (info.missing?.length) {
      missingEl.textContent = `Thiếu cookie bắt buộc: ${info.missing.join(", ")}`;
      missingEl.classList.remove("hidden");
    } else missingEl.classList.add("hidden");
  }

  try {
    const health = await bg("PING_DASHBOARD");
    $("#dot").className = "dot ok";
    const srv = health.settings.serverUrl.replace(/^https?:\/\//, "");
    const stopTag = health.health?.stop_all ? " [STOP_ALL]" : "";
    $("#server-line").textContent = `${srv}${stopTag}`;
  } catch {
    $("#dot").className = "dot bad";
    $("#server-line").textContent = "bridge chưa chạy (cổng 8080)";
  }
}

$("#account-id")?.addEventListener("change", async (e) => {
  const accountId = e.target.value;
  try {
    await bg("SAVE_SETTINGS", { patch: { accountId } });
    toast(`Đã chọn ${accountId}`);
  } catch (err) {
    toast(err.message, true);
  }
});

/* -------------------------------- syncing -------------------------------- */

$("#btn-sync").onclick = async () => {
  const btn = $("#btn-sync");
  btn.disabled = true;
  const original = btn.textContent;
  btn.textContent = "Đang đồng bộ…";
  try {
    const accountId = $("#account-id")?.value || ctx.settings?.accountId || "acc_sale_1";
    const res = await bg("SYNC", {
      platform: ctx.platform,
      accountId,
      label: $("#label").value.trim() || undefined,
    });
    const r = res.result || {};
    toast(
      r.updated
        ? `Đã cập nhật ${r.account?.name || accountId}`
        : `Đã đồng bộ ${r.account?.name || accountId}`,
      false
    );
    await refresh();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
};

$("#btn-sync-all").onclick = async () => {
  try {
    const accountId = $("#account-id")?.value || ctx.settings?.accountId || "acc_sale_1";
    const res = await bg("SYNC_ALL", { accountId });
    const ok = (res.results || []).filter((r) => !r.error).length;
    toast(`Đồng bộ ${ok}/${res.results.length} nền tảng đang đăng nhập`);
    await refresh();
  } catch (err) {
    toast(err.message, true);
  }
};

/* -------------------------------- recorder ------------------------------- */

function renderRecords() {
  const el = $("#records");
  $("#record-actions").classList.toggle("hidden", !records.length);
  if (!records.length) {
    el.classList.add("hidden");
    el.innerHTML = "";
    return;
  }
  el.classList.remove("hidden");
  el.innerHTML = records
    .slice(-25)
    .reverse()
    .map((r, i) => {
      const idx = records.length - 1 - i;
      let path = r.url;
      try {
        path = new URL(r.url).pathname;
      } catch {
        /* keep raw */
      }
      return `<label class="rec">
        <input type="checkbox" data-idx="${idx}" checked />
        <span class="m">${r.method}</span>
        <span class="p" title="${r.url.replace(/"/g, "&quot;")}">${path}</span>
        <span class="s ${r.status >= 400 ? "bad" : ""}">${r.status}</span>
      </label>`;
    })
    .join("");
}

async function pollRecords() {
  try {
    const res = await bg("GET_RECORDS");
    records = res.records || [];
    renderRecords();
  } catch (err) {
    console.warn(err.message);
  }
}

$("#btn-record").onclick = async () => {
  try {
    if (!recording) {
      await bg("START_RECORD");
      recording = true;
      $("#btn-record").textContent = "■ Dừng ghi";
      $("#btn-record").classList.add("primary");
      $("#record-status").textContent = "Đang ghi… thao tác trên trang rồi quay lại đây.";
      pollTimer = setInterval(pollRecords, 1500);
      pollRecords();
    } else {
      const res = await bg("STOP_RECORD");
      recording = false;
      $("#btn-record").textContent = "● Bắt đầu ghi";
      $("#record-status").textContent = `Đã dừng. Bắt được ${res.count ?? records.length} request.`;
      clearInterval(pollTimer);
      pollTimer = null;
      await pollRecords();
    }
  } catch (err) {
    toast(err.message, true);
  }
};

$("#btn-clear-records").onclick = async () => {
  try {
    await bg("CLEAR_RECORDS");
    records = [];
    renderRecords();
  } catch (err) {
    toast(err.message, true);
  }
};

function buildOp(record) {
  const url = new URL(record.url);
  const params = [];
  const vars = {};
  let urlTemplate = `${url.origin}${url.pathname}`;
  const search = [];
  for (const [k, v] of url.searchParams) {
    const name = k.replace(/[^\w]/g, "_");
    params.push({ name, label: k, type: v.length > 60 ? "textarea" : "string", required: false, default: v });
    search.push(`${encodeURIComponent(k)}=%7B%7B${name}%7Curl%7D%7D`);
    vars[name] = v;
  }
  if (search.length) urlTemplate += `?${search.join("&")}`;

  let bodyTemplate = null;
  let contentType = "application/x-www-form-urlencoded";
  const reqHeaders = record.requestHeaders || {};
  if (record.requestBody) {
    const raw = String(record.requestBody);
    if (raw.trim().startsWith("{")) {
      contentType = "application/json";
      let parsed = null;
      try {
        parsed = JSON.parse(raw);
      } catch {
        /* keep raw */
      }
      if (parsed && typeof parsed === "object") {
        bodyTemplate = JSON.stringify(parsed).replace(/"([^"]+)":/g, '"$1":');
        for (const key of Object.keys(parsed)) {
          const name = key.replace(/[^\w]/g, "_");
          if (!params.some((p) => p.name === name)) {
            const val = parsed[key];
            params.push({
              name,
              label: key,
              type: typeof val === "object" ? "json" : "string",
              required: false,
              default: typeof val === "object" ? JSON.stringify(val) : String(val),
            });
          }
          const ph = typeof parsed[key] === "object" ? `{{${name}|json}}` : `{{${name}}}`;
          bodyTemplate = bodyTemplate.replace(
            `"${key}":${JSON.stringify(parsed[key])}`,
            `"${key}":${ph.startsWith("{{") && typeof parsed[key] === "string" ? `"${ph}"` : ph}`
          );
        }
        if (!bodyTemplate.includes("{{")) {
          params.push({ name: "body", label: "Body (JSON)", type: "textarea", required: true, default: raw });
          bodyTemplate = "{{body}}";
        }
      }
    } else {
      const form = new URLSearchParams(raw);
      if ([...form.keys()].length) {
        const parts = [];
        for (const [k, v] of form) {
          const name = k.replace(/[^\w]/g, "_");
          if (!params.some((p) => p.name === name)) {
            params.push({
              name,
              label: k,
              type: v.length > 80 ? "textarea" : "string",
              required: k === "variables" || k === "doc_id",
              default: v,
            });
          }
          parts.push(`${encodeURIComponent(k)}=%7B%7B${name}%7Curl%7D%7D`);
        }
        bodyTemplate = parts.join("&");
      } else {
        bodyTemplate = raw;
      }
    }
  }

  const keepHeaders = {};
  for (const [k, v] of Object.entries(reqHeaders)) {
    const lower = k.toLowerCase();
    if (["cookie", "content-length", "host", "origin", "referer"].includes(lower)) continue;
    keepHeaders[lower] = v;
  }
  keepHeaders["content-type"] ||= contentType;

  let path = url.pathname;
  if (url.pathname.startsWith("/api/graphql")) path = "GraphQL";
  const label = `Ghi ${record.method} ${path}`;

  return {
    platform: ctx.platform,
    label,
    category: "Captured",
    method: record.method,
    url: urlTemplate,
    headers: keepHeaders,
    bodyTemplate,
    params,
    notes: `Ghi từ extension lúc ${record.at}. Trạng thái gốc: ${record.status}. Kiểm tra lại params trước khi chạy.`,
  };
}

$("#btn-save-records").onclick = async () => {
  const checked = [...document.querySelectorAll("#records input[type=checkbox]:checked")].map(
    (c) => records[Number(c.dataset.idx)]
  );
  if (!checked.length) return toast("Chưa chọn request nào", true);
  let saved = 0;
  for (const record of checked) {
    try {
      await bg("SAVE_CUSTOM_OP", { op: buildOp(record) });
      saved += 1;
    } catch (err) {
      toast(`Lỗi lưu: ${err.message}`, true);
    }
  }
  toast(`Đã lưu ${saved} op vào CitiLap Bridge`);
  $("#btn-clear-records").click();
};

/* -------------------------------- misc UI -------------------------------- */

$("#btn-poll-bridge").onclick = async () => {
  const btn = $("#btn-poll-bridge");
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Đang nhận…";
  try {
    const accountId = $("#account-id")?.value || ctx.settings?.accountId || "acc_sale_1";
    const res = await bg("POLL_BRIDGE", { max: 5, accountId });
    toast(res.done ? `Đã chạy ${res.done} tác vụ` : "Không có tác vụ nào đang chờ");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
};

$("#btn-open-dashboard").onclick = () => bg("OPEN_DASHBOARD");
$("#btn-options").onclick = () => chrome.runtime.openOptionsPage();

/* =============================== SĂN KHÁCH =============================== */

const SCAN_PAGE_LABEL = {
  group: "nhóm",
  post: "bài viết",
  home: "trang chủ",
  profile: "trang cá nhân",
  "groups-list": "danh sách nhóm",
  other: "khác",
};

async function refreshScanContext() {
  try {
    const res = await bg("SCAN_DETECT");
    const page = res.result || {};
    $("#scan-page").textContent = page.kind ? SCAN_PAGE_LABEL[page.kind] || page.kind : "—";
    if (page.groupId && !$("#scan-group").value) $("#scan-group").placeholder = page.groupId;
  } catch {
    $("#scan-page").textContent = "—";
  }
  await refreshCaps();
  await refreshRelay();
}

async function refreshCaps() {
  try {
    const res = await bg("CAP_STATUS");
    const caps = res.caps || { fields: [] };
    const el = $("#caps");
    if (!caps.fields?.length) return el.classList.add("hidden");
    el.classList.remove("hidden");
    el.innerHTML = caps.fields
      .map(
        (f) =>
          `<div class="cap ${f.left === 0 ? "full" : ""}"><span>${f.label}</span><span>${f.used}/${f.limit}</span></div>`
      )
      .join("");
  } catch {
    /* bỏ qua */
  }
}

function setScanStatus(text) {
  $("#scan-status").textContent = text;
}

async function refreshRelay() {
  const el = $("#relay-status");
  if (!el) return;
  let res;
  try {
    res = await bg("SCAN_RELAY");
  } catch {
    return el.classList.add("hidden");
  }
  const r = res?.relay || res?.result || {};
  const ops = Array.isArray(r.ops) ? r.ops : [];
  el.classList.remove("hidden");
  if (!r.ready) {
    el.innerHTML = `<span class="dim">GraphQL: không thấy net-hook (đang dùng DOM).</span>`;
    return;
  }
  const n = ops.length;
  const tok = r.hasDtsg ? `<b>fb_dtsg ✓</b>` : `<span class="dim">chưa có fb_dtsg</span>`;
  const learn = n
    ? `<b>đã học ${n} operation</b>`
    : `<span class="dim">chưa học operation nào (dùng DOM)</span>`;
  const top = ops
    .slice(0, 2)
    .map((o) => escapeHtml(o.name || o.friendlyName || o))
    .join(", ");
  el.innerHTML =
    `GraphQL: ${learn} · ${tok}` +
    (top ? `<br><span class="dim">${top}${n > 2 ? ` +${n - 2}` : ""}</span>` : "");
}

function escapeHtml(s) {
  return String(s).replace(/[<>&"]/g, (c) => ({ "<": "&lt;", ">": "&gt;", "&": "&amp;", '"': "&quot;" })[c]);
}

function renderScanLeads(leads, { title = "", stats = null, pushedItems = [] } = {}) {
  const el = $("#scan-result");
  el.classList.remove("hidden");
  const head = stats
    ? `<div class="big">${title}</div>
       <div class="ok">Quét ${stats.scanned ?? 0} bài · giữ ${stats.kept ?? 0} · có SĐT ${stats.withPhone ?? 0}</div>`
    : `<div class="big">${title}</div>`;
  const byText = new Map((pushedItems || []).map((it) => [String(it.content_text || "").slice(0, 60), it]));
  const rows = (leads || [])
    .slice(0, 25)
    .map((l) => {
      const matched = byText.get(String(l.text || "").slice(0, 60));
      const phoneTag = l.phones?.length
        ? `<span class="phone">${escapeHtml(l.phones.join(", "))}</span>`
        : `<span class="phone">${escapeHtml(matched?.status || l.intent || "lead")}</span>`;
      const cmtHtml = matched?.rendered_comment_text
        ? `<span class="cmt-preview">🤖 Guardrail (${matched.lead_score ?? "-"}đ): ${escapeHtml(
            matched.rendered_comment_text.slice(0, 140)
          )}…</span>`
        : "";
      return `<div class="lead">
        ${phoneTag}
        <span class="who"> · ${escapeHtml((l.author || "?").slice(0, 40))}</span>
        <span class="txt">${escapeHtml((l.text || "").slice(0, 130))}…</span>
        ${cmtHtml}
      </div>`;
    })
    .join("");
  el.innerHTML = head + (rows || '<div class="hint">Không có bài phù hợp trong lượt này.</div>');
}

$("#btn-scan-feed").onclick = async () => {
  const btn = $("#btn-scan-feed");
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Đang quét…";
  setScanStatus("Đang cuộn feed, bắt SĐT & chạy Guardrail CitiLap…");
  try {
    const keywords = $("#scan-keywords")
      .value.split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    const accountId = $("#account-id")?.value || ctx.settings?.accountId || "acc_sale_1";
    const res = await bg("SCAN_FEED", {
      options: {
        accountId,
        groupId: $("#scan-group").value.trim() || undefined,
        keywords,
        maxPosts: 30,
        scrollRounds: $("#scan-scroll").checked ? 4 : 0,
        requirePhone: $("#scan-phoneonly").checked,
      },
    });
    const r = res.result || {};
    const pushed = r.pushed || {};
    setScanStatus(
      `Xong. Quét ${r.scanned ?? 0} bài, giữ ${r.kept ?? 0}, có SĐT ${r.withPhone ?? 0}. ` +
        `CitiLap Bridge nhận ${pushed.received ?? 0} bài (mới ${pushed.created ?? 0}).`
    );
    renderScanLeads(r.leads, {
      title: "Kết quả quét nhóm",
      stats: { scanned: r.scanned, kept: r.kept, withPhone: r.withPhone },
      pushedItems: pushed.items || [],
    });
    await refreshCaps();
    await refreshRelay();
  } catch (err) {
    setScanStatus(`Lỗi: ${err.message}`);
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
};

$("#btn-scan-comments").onclick = async () => {
  const btn = $("#btn-scan-comments");
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Đang đọc bình luận…";
  setScanStatus("Mở rộng bình luận và bắt SĐT…");
  try {
    const accountId = $("#account-id")?.value || ctx.settings?.accountId || "acc_sale_1";
    const res = await bg("SCAN_COMMENTS_NOW", { options: { accountId, maxComments: 80, expand: 3 } });
    const r = res.result || {};
    const pushed = r.pushed || {};
    const replyNote = r.replyCheck?.matched_replies
      ? ` · Phát hiện ${r.replyCheck.matched_replies} khách reply comment!`
      : "";
    setScanStatus(
      `Xong. ${r.count ?? 0} bình luận, ${(r.leads || []).length} lead có SĐT. ` +
        `CitiLap Bridge nhận mới ${pushed.created ?? 0}${replyNote}.`
    );
    renderScanLeads(r.leads, { title: "Bình luận bài đang mở", pushedItems: pushed.items || [] });
    await refreshCaps();
    await refreshRelay();
  } catch (err) {
    setScanStatus(`Lỗi: ${err.message}`);
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
};

$("#btn-sync-messenger")?.addEventListener("click", async () => {
  const btn = $("#btn-sync-messenger");
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Đang đồng bộ Messenger…";
  setScanStatus("Đang đọc hội thoại Messenger đang mở & đẩy về Hộp Chat Chung…");
  try {
    const accountId = $("#account-id")?.value || ctx.settings?.accountId || "acc_sale_1";
    const res = await bg("SYNC_MESSENGER_NOW", { accountId, maxMessages: 15 });
    const r = res.result || {};
    const s = r.synced || {};
    setScanStatus(
      `Đã đồng bộ hội thoại "${r.customerName || r.threadId}": ${s.ingested ?? 0}/${r.count ?? 0} tin nhắn mới ` +
        `(Hội thoại: ${s.conversation_id || "-"}).`
    );
    toast(`Đã đồng bộ Messenger (${s.ingested ?? 0} tin mới)`);
  } catch (err) {
    setScanStatus(`Lỗi Messenger: ${err.message}`);
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
});

$("#btn-scan-groups").onclick = async () => {
  const btn = $("#btn-scan-groups");
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Đang lấy danh sách…";
  setScanStatus("Mở trang nhóm đã tham gia và đọc danh sách…");
  try {
    const accountId = $("#account-id")?.value || ctx.settings?.accountId || "acc_sale_1";
    const res = await bg("SCAN_GROUPS_NOW", { options: { max: 400, accountId } });
    const r = res.result || {};
    const el = $("#scan-result");
    el.classList.remove("hidden");
    el.innerHTML =
      `<div class="big">${r.count ?? 0} nhóm đã tham gia</div>` +
      (r.groups || [])
        .slice(0, 60)
        .map(
          (g) =>
            `<div class="lead"><span class="phone">${escapeHtml(g.groupId)}</span> <span class="who">${escapeHtml(
              (g.name || "").slice(0, 50)
            )}</span></div>`
        )
        .join("");
    setScanStatus(`Lấy được ${r.count ?? 0} nhóm (đã đồng bộ về CitiLap Bridge).`);
  } catch (err) {
    setScanStatus(`Lỗi: ${err.message}`);
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
};

$("#btn-bump").onclick = async () => {
  const btn = $("#btn-bump");
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Đang đẩy bài…";
  try {
    const message = $("#bump-message").value.trim() || "ủng hộ bài viết ạ";
    const res = await bg("SCAN_BUMP_NOW", { options: { message } });
    const r = res.result || {};
    setScanStatus(r.sent ? "Đã gửi bình luận đẩy bài." : `Chưa gửi được: ${r.remaining || r.error || "?"}`);
    toast(r.sent ? "Đã đẩy bài" : "Chưa gửi được bình luận", !r.sent);
    await refreshCaps();
    await refreshRelay();
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
};

$("#dot").className = "dot";
refresh();
refreshScanContext();

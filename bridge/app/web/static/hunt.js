(() => {
  const panel = document.querySelector("#hunt-panel");
  if (!panel) return;
  const body = panel.querySelector("[data-shifts]");
  const status = panel.querySelector("[data-shift-status]");
  const dialog = document.querySelector("#hunt-context");
  if (dialog) {
    const output = dialog.querySelector("[data-evidence]");
    let current;
    dialog.querySelector("[data-close-context]").onclick = () => dialog.close();
    dialog.addEventListener("close", () => current?.abort());
    let postId;
    async function openPost(id) {
      postId = id;
      current?.abort();
      const req = current = new AbortController();
      output.textContent = "Đang tải…";
      if (!dialog.open) dialog.showModal();
      try {
        const res = await fetch("/api/leads/context/" + encodeURIComponent(id),
          {signal:req.signal, cache:"no-store", redirect:"error"});
        if (!res.ok) throw new Error();
        const html = await res.text();
        if (current === req) output.innerHTML = html;
      } catch {
        if (!req.signal.aborted) output.textContent = "Không tải được dữ liệu. Vui lòng thử lại.";
      }
    }
    document.addEventListener("click", async event => {
      const link = event.target.closest("[data-care-post]");
      if (link) {
        event.stopPropagation();
        await openPost(link.dataset.carePost);
        return;
      }
      const step = event.target.closest("[data-step]");
      if (step && output.contains(step)) {
        const box = step.closest("[data-journey]");
        const err = box.querySelector("[data-journey-error]");
        const data = new URLSearchParams({
          action:step.dataset.step, latest:box.dataset.latest, csrf_token:dialog.dataset.csrf,
          conversation_id:step.dataset.conversation || "",
          text:step.dataset.step === "turn" ? box.querySelector("[data-turn]").value : "",
          stage:box.querySelector("[data-stage]")?.value || "", expected_stage:step.dataset.current || "",
          sku:step.dataset.sku || "", price:step.dataset.price || "0"
        });
        if (data.get("action") === "stage" && ["WON","LOST"].includes(data.get("stage"))
            && !confirm("Đóng cơ hội và dừng nhắc việc cho bài này?")) return;
        box.querySelectorAll("[data-step]").forEach(b => b.disabled = true);
        try {
          const res = await fetch("/api/leads/journey/" + encodeURIComponent(postId), {
            method:"POST", redirect:"error", body:data
          });
          if (!res.ok) {
            const info = await res.json();
            throw new Error(typeof info.detail === "string" ? info.detail : "Không thể lưu thay đổi.");
          }
          if (dialog.open && output.contains(box)) await openPost(postId);
          refresh();
          document.dispatchEvent(new Event("hunt:care-changed"));
        } catch (e) {
          err.textContent = e.message;
          box.querySelectorAll("[data-step]").forEach(b => b.disabled = false);
        }
        return;
      }
      const action = event.target.closest("[data-action-care]");
      if (!action || !output.contains(action)) return;
      const group = action.closest("[data-reply]");
      group.querySelectorAll("button").forEach(el => el.disabled = true);
      try {
        const res = await fetch("/api/leads/replies/" + encodeURIComponent(group.dataset.reply) + "/action", {
          method:"POST", redirect:"error",
          body:new URLSearchParams({action:action.dataset.actionCare, csrf_token:dialog.dataset.csrf})
        });
        if (!res.ok) throw new Error();
        if (dialog.open && output.contains(group)) await openPost(postId);
        refresh();
        document.dispatchEvent(new Event("hunt:care-changed"));
      } catch {
        group.textContent = "Chưa lưu được. Mở lại phản hồi để kiểm tra.";
      }
    }, true);
    function attach(row) {
      const cell = row.querySelector(".leads-content-col");
      if (!cell || row.querySelector("[data-care-post]")) return;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "btn btn-sm";
      button.dataset.openContext = "1";
      button.textContent = "Chăm sóc · Tư vấn · Ảnh và bình luận";
      button.dataset.carePost = row.dataset.leadRow;
      cell.appendChild(button);
    }
    const rows = document.querySelector("[data-lead-row]")?.parentElement ||
      document.querySelector("#leads-table-body");
    if (rows) {
      rows.querySelectorAll("[data-lead-row]").forEach(attach);
      new MutationObserver(() => rows.querySelectorAll("[data-lead-row]").forEach(attach))
        .observe(rows, {childList:true});
    }
  }
  let busy = false;
  async function refresh() {
    if (!panel.open || document.hidden || busy) return;
    busy = true;
    try {
      const response = await fetch("/api/leads/shift-board", {
        cache: "no-store", redirect: "error", signal: AbortSignal.timeout(9000)
      });
      if (!response.ok) throw new Error();
      const html = await response.text();
      const open = new Set(Array.from(body.querySelectorAll("details[open]"), d => d.dataset.huntLog));
      const active = body.contains(document.activeElement) ? document.activeElement : null;
      const focus = active?.closest("[data-hunt-log]")?.dataset.huntLog;
      const post = active?.dataset.carePost;
      const href = active?.getAttribute("href");
      body.innerHTML = html;
      body.querySelectorAll("details").forEach(d => {
        d.open = open.has(d.dataset.huntLog);
      });
      const section = focus && body.querySelector(`[data-hunt-log="${CSS.escape(focus)}"]`);
      const button = post && (section || body).querySelector(`[data-care-post="${CSS.escape(post)}"]`);
      const link = href && body.querySelector(`a[href="${CSS.escape(href)}"]`);
      (button || link || section?.querySelector("summary"))?.focus({preventScroll:true});
      status.textContent = "Cập nhật " + new Date().toLocaleTimeString("vi-VN");
    } catch {
      status.textContent = "Chưa cập nhật được · đang hiển thị dữ liệu lần trước";
    } finally {
      busy = false;
    }
  }
  panel.addEventListener("toggle", refresh);
  document.addEventListener("visibilitychange", refresh);
  window.setInterval(refresh, 5000);
})();

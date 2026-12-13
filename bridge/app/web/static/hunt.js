(() => {
  const panel = document.querySelector("#hunt-panel");
  if (!panel) return;
  const body = panel.querySelector("[data-shifts]");
  const status = panel.querySelector("[data-shift-status]");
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
      const focus = document.activeElement?.closest("[data-hunt-log]")?.dataset.huntLog;
      body.innerHTML = html;
      body.querySelectorAll("details").forEach(d => {
        d.open = open.has(d.dataset.huntLog);
        if (focus === d.dataset.huntLog) d.querySelector("summary").focus({preventScroll: true});
      });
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

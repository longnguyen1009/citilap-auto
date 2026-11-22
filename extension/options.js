const $ = (s) => document.querySelector(s);
const DEFAULTS = {
  serverUrl: "http://127.0.0.1:8080",
  adminToken: "",
  accountId: "acc_sale_1",
};

async function getSettings() {
  const { settings } = await chrome.storage.local.get("settings");
  return { ...DEFAULTS, ...(settings || {}) };
}

async function setStatus(text, kind = "") {
  const el = $("#status");
  el.textContent = text;
  el.className = `status ${kind}`;
}

async function init() {
  const settings = await getSettings();
  $("#server-url").value = settings.serverUrl;
  $("#admin-token").value = settings.adminToken || "";
  $("#account-id").value = settings.accountId || "acc_sale_1";
  setStatus(`Đang dùng ${settings.serverUrl} · Sale: ${settings.accountId}`);
}

$("#btn-save").onclick = async () => {
  let url = $("#server-url").value.trim();
  if (!/^https?:\/\//.test(url)) url = `http://${url}`;
  url = url.replace(/\/+$/, "");
  const adminToken = $("#admin-token").value.trim();
  const accountId = $("#account-id").value || "acc_sale_1";
  const { settings } = await chrome.storage.local.get("settings");
  await chrome.storage.local.set({
    settings: { ...(settings || {}), serverUrl: url, adminToken, accountId },
  });
  $("#server-url").value = url;
  setStatus(`Đã lưu ${url} (${accountId})`, "ok");
};

$("#btn-test").onclick = async () => {
  setStatus("Đang kiểm tra…");
  try {
    const settings = await getSettings();
    const headers = {};
    if (settings.adminToken) headers["X-Admin-Token"] = settings.adminToken;
    const res = await fetch(`${settings.serverUrl}/api/health`, {
      cache: "no-store",
      headers,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    setStatus(
      `Kết nối OK · pid ${data.pid ?? "-"} · STOP_ALL=${data.stop_all ? "ON" : "OFF"}`,
      "ok"
    );
  } catch (err) {
    setStatus(
      `Không kết nối được: ${err.message} — chạy "uv run python -m app.cli serve --port 8080" trong thư mục bridge.`,
      "err"
    );
  }
};

$("#btn-open").onclick = async () => {
  const settings = await getSettings();
  await chrome.tabs.create({ url: `${settings.serverUrl}/extension` });
};

init();

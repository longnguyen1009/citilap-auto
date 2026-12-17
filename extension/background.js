/**
 * CitiLap Auto × RevidAPI Social — background service worker.
 * Bridges the popup/content script and CitiLap Auto Bridge at 127.0.0.1:8080.
 */

import {
  scanFeed,
  scanComments,
  harvestGroups,
  bumpPost,
  capStatus,
  findScanTab,
} from "./scanner.js";

const DEFAULT_SETTINGS = {
  serverUrl: "http://127.0.0.1:8080",
  adminToken: "",
  accountId: "acc_sale_1",
  autoSyncOnNavigate: false,
  lastSyncAt: null,
  autoScan: {
    enabled: false,
    groups: [],
    keywords: [],
    maxPosts: 30,
    scrollRounds: 3,
    requirePhone: false,
    everyMinutes: 30,
  },
  defaultBumpMessage: "ủng hộ bài viết ạ",
};

export const PLATFORMS = {
  facebook: {
    label: "Facebook",
    cookieDomain: ".facebook.com",
    hosts: ["facebook.com"],
    required: ["c_user", "xs"],
    loginUrl: "https://www.facebook.com/",
  },
  tiktok: {
    label: "TikTok",
    cookieDomain: ".tiktok.com",
    hosts: ["tiktok.com"],
    required: ["sessionid"],
    loginUrl: "https://www.tiktok.com/",
  },
  zalo: {
    label: "Zalo",
    cookieDomain: ".zalo.me",
    hosts: ["zalo.me"],
    required: ["zpsid"],
    loginUrl: "https://chat.zalo.me/",
  },
};

export function platformFromUrl(url) {
  try {
    const host = new URL(url).hostname.replace(/^www\./, "");
    for (const [key, p] of Object.entries(PLATFORMS)) {
      if (p.hosts.some((h) => host === h || host.endsWith(`.${h}`))) return key;
    }
  } catch {
    /* ignore */
  }
  return null;
}

async function getSettings() {
  const stored = await chrome.storage.local.get("settings");
  return { ...DEFAULT_SETTINGS, ...(stored.settings || {}) };
}

async function setSettings(patch) {
  const current = await getSettings();
  const next = { ...current, ...patch };
  await chrome.storage.local.set({ settings: next });
  return next;
}

async function api(method, path, body) {
  const { serverUrl, adminToken } = await getSettings();
  const headers = {};
  if (body) headers["content-type"] = "application/json";
  if (adminToken) headers["X-Admin-Token"] = adminToken;
  const res = await fetch(`${serverUrl}${path}`, {
    method,
    headers: Object.keys(headers).length ? headers : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  let data;
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { raw: text };
  }
  if (!res.ok) throw new Error(data.detail || data.error || `bridge HTTP ${res.status}`);
  return data;
}

async function cookiesFor(platform) {
  const p = PLATFORMS[platform];
  const cookies = await chrome.cookies.getAll({ domain: p.cookieDomain });
  const map = {};
  for (const c of cookies) {
    if (!c.name) continue;
    if (map[c.name] !== undefined && c.domain !== p.cookieDomain) continue;
    map[c.name] = c.value;
  }
  return map;
}

function missingRequired(platform, cookies) {
  return PLATFORMS[platform].required.filter((name) => cookies[name] === undefined);
}

async function syncPlatform(platform, { label, mode = "create", accountId } = {}) {
  const settings = await getSettings();
  const targetAcc = accountId || settings.accountId || "acc_sale_1";
  const cookies = await cookiesFor(platform);
  if (!Object.keys(cookies).length) {
    throw new Error(`Chưa có cookie ${PLATFORMS[platform].label}. Hãy đăng nhập trước.`);
  }
  const missing = missingRequired(platform, cookies);
  // Chỉ gửi danh sách tên cookie + c_user ID để bảo mật, không lộ giá trị cookie nhạy cảm như xs
  const safeCookies = {
    c_user: cookies.c_user || null,
    present_keys: Object.keys(cookies),
  };
  const result = await api("POST", "/api/extension/sync", {
    platform,
    label,
    cookies: safeCookies,
    cookieCount: Object.keys(cookies).length,
    missing,
    userAgent: navigator.userAgent,
    mode,
    accountId: targetAcc,
  });
  await setSettings({ lastSyncAt: new Date().toISOString(), accountId: targetAcc });
  return { ...result, missing, cookieCount: Object.keys(cookies).length, platform };
}

async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab || null;
}

async function sendToTab(tabId, message, file = "content.js") {
  try {
    const reply = await chrome.tabs.sendMessage(tabId, message);
    if (reply !== undefined) return reply;
    throw new Error("no reply");
  } catch {
    await chrome.scripting.executeScript({ target: { tabId }, files: [file] });
    return chrome.tabs.sendMessage(tabId, message);
  }
}

/* --------------------------- Messenger tab (DM) --------------------------- */

const MESSENGER_ROOT = "https://www.facebook.com/messages/";

function waitTabComplete(tabId, timeoutMs = 45000) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (tab) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      chrome.tabs.onUpdated.removeListener(onUpd);
      resolve(tab);
    };
    const onUpd = (id, info, tab) => {
      if (id === tabId && info.status === "complete") finish(tab);
    };
    const timer = setTimeout(() => finish(null), timeoutMs);
    chrome.tabs.onUpdated.addListener(onUpd);
    chrome.tabs
      .get(tabId)
      .then((tab) => {
        if (tab?.status === "complete") finish(tab);
      })
      .catch(() => finish(null));
  });
}

async function findMessengerTab(key) {
  const tabs = await chrome.tabs.query({ url: "https://*.facebook.com/messages*" });
  if (!key) return null;
  return tabs.find((t) => String(t.url || "").includes(key) || String(t.title || "").includes(key)) || null;
}

async function ensureMessengerTab({ tabId, userId, threadId } = {}) {
  const target = threadId || userId;
  if (tabId) {
    const tab = await chrome.tabs.get(tabId);
    const url = String(tab?.url || "");
    if (/facebook\.com\/messages/.test(url)) return tab;
    if (!target) throw new Error("thiếu người nhận nên không mở được hội thoại Messenger");
    const to = `${MESSENGER_ROOT}t/${encodeURIComponent(target)}`;
    await chrome.tabs.update(tabId, { url: to });
    await waitTabComplete(tabId);
    return chrome.tabs.get(tabId);
  }

  if (!target) throw new Error("thiếu người nhận nên không mở được hội thoại Messenger");

  const existing = await findMessengerTab(String(target));
  if (existing) return existing;

  const tab = await chrome.tabs.create({
    url: `${MESSENGER_ROOT}t/${encodeURIComponent(target)}`,
    active: false,
  });
  await waitTabComplete(tab.id);
  return chrome.tabs.get(tab.id);
}

/* --------------------------- browser bridge loop -------------------------- */

async function runScanTask(task) {
  let result;
  try {
    const { serverUrl, adminToken, accountId } = await getSettings();
    const o = task.options || {};
    const acc = task.accountId || o.accountId || accountId;
    if (task.action === "feed") result = await scanFeed({ serverUrl, adminToken, accountId: acc, ...o });
    else if (task.action === "comments") result = await scanComments({ serverUrl, adminToken, accountId: acc, ...o });
    else if (task.action === "groups") result = await harvestGroups({ serverUrl, adminToken, accountId: acc, max: o.max });
    else if (task.action === "bump") result = await bumpPost({ url: o.url, message: o.message });
    else throw new Error("việc lạ: " + task.action);
    result = { ok: result?.ok !== false, ...result };
    delete result.tabId;
  } catch (err) {
    result = { ok: false, error: err.message };
  }
  await api("POST", "/api/bridge/result", {
    taskId: task.id,
    workerId: task.workerId,
    taskLeaseGeneration: task.taskLeaseGeneration,
    accountLockGeneration: task.accountLockGeneration,
    result,
  }).catch(() => {});
}

async function runDmTask(task) {
  const dm = task.dm || {};
  let result;
  try {
    if (!String(dm.text || "").trim()) throw new Error("thiếu nội dung tin nhắn");
    const tab = await ensureMessengerTab({ userId: dm.userId, threadId: dm.threadId });
    const reply = await sendToTab(
      tab.id,
      { type: "SEND_DM", text: dm.text, expect: dm.threadId || dm.userId || null, expectName: dm.author || null },
      "scan.js"
    );
    result =
      reply?.ok === false
        ? { ok: false, sent: false, error: reply.error || "không gửi được" }
        : reply?.result || { ok: false, sent: false, error: "content script không phản hồi" };
  } catch (err) {
    result = { ok: false, sent: false, error: err.message };
  }
  await api("POST", "/api/bridge/result", {
    taskId: task.id,
    workerId: task.workerId,
    taskLeaseGeneration: task.taskLeaseGeneration,
    accountLockGeneration: task.accountLockGeneration,
    result,
  }).catch(() => {});
  await chrome.action.setBadgeText({ text: result?.ok ? "✓" : "!" });
  setTimeout(() => chrome.action.setBadgeText({ text: "" }), 5000);
  return result;
}

export async function pollBridge({ max = 5, accountId } = {}) {
  const settings = await getSettings();
  const acc = accountId || settings.accountId || "acc_sale_1";
  let done = 0;
  for (let i = 0; i < max; i++) {
    let task = null;
    try {
      const res = await api("POST", `/api/bridge/next?account_id=${encodeURIComponent(acc)}&platform=facebook`);
      task = res.task;
    } catch {
      break;
    }
    if (!task) break;

    if (task.kind === "dm") {
      await runDmTask(task);
      done += 1;
      continue;
    }
    if (task.kind === "scan") {
      await runScanTask(task);
      done += 1;
      continue;
    }
  }
  return done;
}

/* --------------------------- Săn khách tự động --------------------------- */

const AUTO_SCAN_ALARM = "auto-scan";

async function syncAutoScanAlarm(settings) {
  const conf = settings?.autoScan || (await getSettings()).autoScan;
  await chrome.alarms.clear(AUTO_SCAN_ALARM);
  if (!conf?.enabled) return { scheduled: false };
  const period = Math.max(15, Number(conf.everyMinutes) || 30);
  await chrome.alarms.create(AUTO_SCAN_ALARM, { periodInMinutes: period, delayInMinutes: 1 });
  return { scheduled: true, periodInMinutes: period };
}

async function runAutoScan(providedSettings) {
  const settings = providedSettings || (await getSettings());
  const conf = settings.autoScan || {};
  if (!conf.enabled) return { skipped: "auto scan đang tắt" };
  const tab = await findScanTab({ preferActive: false });
  if (!tab) return { skipped: "không có tab Facebook nào mở" };

  const groups = (conf.groups || []).filter(Boolean);
  if (!groups.length) return { skipped: "chưa cấu hình nhóm nào để quét" };

  const out = [];
  for (const groupId of groups) {
    try {
      const res = await scanFeed({
        serverUrl: settings.serverUrl,
        adminToken: settings.adminToken,
        accountId: settings.accountId,
        groupId,
        keywords: conf.keywords || [],
        maxPosts: conf.maxPosts || 30,
        scrollRounds: conf.scrollRounds || 3,
        requirePhone: !!conf.requirePhone,
        tabId: tab.id,
      });
      out.push({ groupId, ok: true, scanned: res.scanned, newLeads: res.pushed?.created ?? null });
      if ((res.pushed?.created || 0) > 0) {
        chrome.notifications?.create({
          type: "basic",
          iconUrl: "icons/icon128.png",
          title: "CitiLap Auto Săn khách",
          message: `Nhóm ${groupId}: +${res.pushed.created} bài khách mới`,
        });
      }
    } catch (err) {
      out.push({ groupId, ok: false, error: err.message });
      if (/hạn mức/.test(err.message)) break;
    }
  }
  await chrome.storage.local.set({ lastAutoScanAt: new Date().toISOString(), lastAutoScan: out });
  return { ranAt: new Date().toISOString(), results: out };
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    try {
      switch (msg.type) {
        case "PING":
          return sendResponse({ ok: true, version: chrome.runtime.getManifest().version });
        case "GET_CONTEXT": {
          const tab = await activeTab();
          const platform = tab ? platformFromUrl(tab.url) : null;
          let info = null;
          if (platform) {
            const cookies = await cookiesFor(platform);
            const missing = missingRequired(platform, cookies);
            info = {
              platform,
              label: PLATFORMS[platform].label,
              loginUrl: PLATFORMS[platform].loginUrl,
              tabsUrl: tab.url,
              title: tab.title,
              cookieCount: Object.keys(cookies).length,
              missing,
              loggedIn: missing.length === 0,
            };
          }
          return sendResponse({ ok: true, platform, info, settings: await getSettings() });
        }
        case "SYNC": {
          const result = await syncPlatform(msg.platform, {
            label: msg.label,
            mode: msg.mode,
            accountId: msg.accountId,
          });
          return sendResponse({ ok: true, result });
        }
        case "SYNC_ALL": {
          const out = [];
          for (const platform of Object.keys(PLATFORMS)) {
            try {
              out.push(await syncPlatform(platform, { label: msg.label, accountId: msg.accountId }));
            } catch (err) {
              out.push({ platform, error: err.message });
            }
          }
          return sendResponse({ ok: true, results: out });
        }
        case "PING_DASHBOARD": {
          const health = await api("GET", "/api/health");
          return sendResponse({ ok: true, health, settings: await getSettings() });
        }
        case "SAVE_SETTINGS": {
          return sendResponse({ ok: true, settings: await setSettings(msg.patch || {}) });
        }
        case "OPEN_DASHBOARD": {
          const { serverUrl } = await getSettings();
          await chrome.tabs.create({ url: `${serverUrl}/extension` });
          return sendResponse({ ok: true });
        }
        case "START_RECORD":
        case "STOP_RECORD":
        case "GET_RECORDS":
        case "CLEAR_RECORDS":
        case "RUN_FETCH":
        case "PAGE_INFO": {
          const tab = await activeTab();
          if (!tab) throw new Error("không có tab đang hoạt động");
          const reply = await sendToTab(tab.id, msg);
          return sendResponse(reply);
        }
        case "POLL_BRIDGE": {
          const done = await pollBridge({ max: Number(msg.max || 5), accountId: msg.accountId });
          return sendResponse({ ok: true, done });
        }
        case "SAVE_CUSTOM_OP": {
          const saved = await api("POST", "/api/custom-ops", msg.op);
          return sendResponse({ ok: true, saved });
        }
        case "SCAN_DETECT": {
          const tab = msg.tabId ? await chrome.tabs.get(msg.tabId) : await activeTab();
          if (!tab) throw new Error("không có tab đang hoạt động");
          const reply = await sendToTab(tab.id, { type: "SCAN_DETECT", options: msg.options || {} }, "scan.js");
          return sendResponse(reply);
        }
        case "SCAN_RELAY": {
          const tab = msg.tabId ? await chrome.tabs.get(msg.tabId) : await activeTab();
          if (!tab) throw new Error("không có tab đang hoạt động");
          const reply = await sendToTab(tab.id, { type: "SCAN_RELAY" }, "scan.js");
          return sendResponse(reply);
        }
        case "DM_STATUS": {
          const tab = await findMessengerTab(null).catch(() => null);
          if (!tab) return sendResponse({ ok: true, result: { messenger: false, composer: false } });
          const reply = await sendToTab(tab.id, { type: "DM_STATUS" }, "scan.js");
          return sendResponse(reply);
        }
        case "SEND_DM": {
          const text = String(msg.text || "").trim();
          if (!text) return sendResponse({ ok: false, error: "nội dung tin nhắn trống" });
          const tab = await ensureMessengerTab(msg);
          const reply = await sendToTab(tab.id, { type: "SEND_DM", text }, "scan.js");
          return sendResponse({ ...(reply || { ok: false, error: "không có phản hồi" }), tabId: tab.id });
        }
        case "SCAN_FEED": {
          const { serverUrl, adminToken, accountId } = await getSettings();
          const result = await scanFeed({ serverUrl, adminToken, accountId, ...(msg.options || {}) });
          return sendResponse({ ok: true, result });
        }
        case "SCAN_COMMENTS_NOW": {
          const { serverUrl, adminToken, accountId } = await getSettings();
          const result = await scanComments({ serverUrl, adminToken, accountId, ...(msg.options || {}) });
          return sendResponse({ ok: true, result });
        }
        case "SCAN_GROUPS_NOW": {
          const { serverUrl, adminToken, accountId } = await getSettings();
          const result = await harvestGroups({ serverUrl, adminToken, accountId, ...(msg.options || {}) });
          return sendResponse({ ok: true, result });
        }
        case "SCAN_BUMP_NOW": {
          const result = await bumpPost(msg.options || {});
          return sendResponse({ ok: true, result });
        }
        case "SYNC_MESSENGER_NOW": {
          const { accountId } = await getSettings();
          const targetAcc = msg.accountId || accountId || "acc_sale_1";
          let tab = await findMessengerTab(null).catch(() => null);
          if (!tab) {
            const active = await activeTab();
            if (active && /facebook\.com\/messages/.test(String(active.url || ""))) {
              tab = active;
            }
          }
          if (!tab) {
            throw new Error("Không tìm thấy tab Messenger đang mở (hãy mở facebook.com/messages/t/... trước).");
          }
          const observed = await sendToTab(
            tab.id,
            { type: "OBSERVE_MESSENGER", options: { maxMessages: msg.maxMessages || 15 } },
            "scan.js"
          );
          if (!observed?.ok || !observed?.result?.ok) {
            throw new Error(observed?.result?.error || observed?.error || "Không đọc được hội thoại Messenger.");
          }
          const threadData = observed.result;
          const synced = await api("POST", "/api/extension/messenger-observe", {
            accountId: targetAcc,
            threadId: threadData.threadId,
            customerName: threadData.customerName,
            messages: threadData.messages || [],
          });
          return sendResponse({ ok: true, result: { ...threadData, synced } });
        }
        case "CAP_STATUS":
          return sendResponse({ ok: true, caps: await capStatus() });
        case "CAP_RESET": {
          await chrome.storage.local.remove("caps");
          return sendResponse({ ok: true, caps: await capStatus() });
        }
        case "AUTO_SCAN_SET": {
          const settings = await setSettings({ autoScan: { ...(await getSettings()).autoScan, ...msg.patch } });
          await syncAutoScanAlarm(settings);
          return sendResponse({ ok: true, autoScan: settings.autoScan });
        }
        case "AUTO_SCAN_RUN": {
          const settings = await getSettings();
          const done = await runAutoScan(settings);
          return sendResponse({ ok: true, result: done });
        }
        default:
          return sendResponse({ ok: false, error: `unknown message: ${msg.type}` });
      }
    } catch (err) {
      sendResponse({ ok: false, error: err.message });
    }
  })();
  return true;
});

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create("ping-dashboard", { periodInMinutes: 5 });
  chrome.alarms.create("bridge-poll", { periodInMinutes: 0.5 });
  syncAutoScanAlarm().catch(() => {});
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === AUTO_SCAN_ALARM) {
    await runAutoScan().catch(() => {});
    return;
  }
  if (alarm.name === "bridge-poll") {
    await pollBridge().catch(() => {});
    return;
  }
  if (alarm.name !== "ping-dashboard") return;
  try {
    await api("GET", "/api/health");
    await chrome.action.setBadgeText({ text: "" });
  } catch {
    await chrome.action.setBadgeText({ text: "!" });
    await chrome.action.setBadgeBackgroundColor({ color: "#ef4444" });
  }
});

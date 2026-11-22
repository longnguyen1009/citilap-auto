/**
 * CitiLap Auto × RevidAPI Social — scanner.js
 * Bộ điều phối "Săn khách" phía extension: chọn tab phù hợp, gọi scan.js trong tab,
 * áp hạn mức an toàn trong ngày và đẩy lead về CitiLap Auto Bridge (/api/extension/leads).
 */

export const DAILY_CAPS = {
  readPosts: 1200,
  readComments: 600,
  bumps: 30,
  groupJoins: 10,
};

const CAP_LABELS = {
  readPosts: "Đọc bài",
  readComments: "Đọc bình luận",
  bumps: "Đẩy bài",
  groupJoins: "Vào nhóm",
};

export function todayKey(d = new Date()) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

export async function getCaps() {
  const stored = await chrome.storage.local.get("caps");
  const caps = stored.caps || {};
  if (caps.date !== todayKey()) {
    return { date: todayKey(), readPosts: 0, readComments: 0, bumps: 0, groupJoins: 0 };
  }
  return { date: caps.date, readPosts: 0, readComments: 0, bumps: 0, groupJoins: 0, ...caps };
}

export async function bumpUsage(field, amount = 1) {
  const caps = await getCaps();
  caps[field] = (caps[field] || 0) + amount;
  await chrome.storage.local.set({ caps });
  return caps;
}

export async function capStatus() {
  const caps = await getCaps();
  const out = { date: caps.date, fields: [] };
  for (const [field, limit] of Object.entries(DAILY_CAPS)) {
    const used = caps[field] || 0;
    out.fields.push({ field, label: CAP_LABELS[field], used, limit, left: Math.max(0, limit - used) });
  }
  return out;
}

async function assertCap(field, amount = 1) {
  const caps = await getCaps();
  const used = caps[field] || 0;
  const limit = DAILY_CAPS[field];
  if (used + amount > limit) {
    throw new Error(
      `Đã chạm hạn mức an toàn hôm nay: ${CAP_LABELS[field]} ${used}/${limit}. Mai làm tiếp để tránh bị Facebook gắn cờ.`
    );
  }
  return { used, limit };
}

/* ------------------------------ chọn tab -------------------------------- */

function isFacebookTab(tab) {
  try {
    return new URL(tab.url).hostname.endsWith("facebook.com");
  } catch {
    return false;
  }
}

export async function findScanTab({ preferActive = true } = {}) {
  const tabs = await chrome.tabs.query({ url: ["https://*.facebook.com/*"] });
  if (!tabs.length) return null;
  if (preferActive) {
    const [active] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (active && isFacebookTab(active)) return active;
  }
  const groupTab = tabs.find((t) => /\/groups\/[^/]+/.test(t.url || ""));
  return groupTab || tabs.find((t) => /facebook\.com/.test(t.url || "")) || tabs[0];
}

export async function callScan(tabId, type, options = {}) {
  try {
    return await chrome.tabs.sendMessage(tabId, { type, options });
  } catch {
    await chrome.scripting.executeScript({ target: { tabId }, files: ["fb-parse.js", "scan.js"] });
    return chrome.tabs.sendMessage(tabId, { type, options });
  }
}

/* --------------------------- đẩy lead về Bridge -------------------------- */

export async function pushLeads({ serverUrl, adminToken, accountId, groupId, source, leads, stats }) {
  const headers = { "content-type": "application/json" };
  if (adminToken) headers["X-Admin-Token"] = adminToken;
  const res = await fetch(`${serverUrl}/api/extension/leads`, {
    method: "POST",
    headers,
    body: JSON.stringify({
      platform: "facebook",
      accountId: accountId || "acc_sale_1",
      groupId,
      source,
      leads,
      stats,
    }),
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

/* ------------------------------- hành động ------------------------------ */

export async function scanFeed({
  serverUrl,
  adminToken,
  accountId = "acc_sale_1",
  groupId,
  keywords = [],
  maxPosts = 30,
  scrollRounds = 3,
  requirePhone = false,
  tabId,
} = {}) {
  await assertCap("readPosts", 1);

  let tab = tabId ? await chrome.tabs.get(tabId) : await findScanTab();
  if (!tab) {
    throw new Error("Không có tab Facebook nào đang mở. Mở nhóm cần quét rồi thử lại.");
  }

  if (groupId && /^\d+$/.test(String(groupId))) {
    const want = `https://www.facebook.com/groups/${groupId}/`;
    const currentGroup = (tab.url || "").match(/facebook\.com\/groups\/(\d+)/)?.[1];
    if (currentGroup !== String(groupId)) {
      await chrome.tabs.update(tab.id, { url: want, active: false });
      await waitForTabComplete(tab.id, 25000);
      tab = await chrome.tabs.get(tab.id);
    }
  }

  const reply = await callScan(tab.id, "SCAN_HARVEST", { maxPosts, scrollRounds, keywords, requirePhone });
  if (!reply?.ok) throw new Error(reply?.error || "scan.js không phản hồi");
  const result = reply.result || {};

  const gid = groupId || result.page?.groupId || (tab.url || "").match(/groups\/([^/?#]+)/)?.[1] || "grp_sv";
  const leads = (result.posts || []).map((p) => ({
    author: p.author,
    authorUrl: p.authorUrl || null,
    text: p.text,
    postUrl: p.postUrl,
    phones: p.phones || [],
    groupId: gid,
    intent: p.intent,
    creationTime: p.creationTime || null,
    commentCount: p.commentCount ?? 0,
    source: "extension-feed",
  }));

  await bumpUsage("readPosts", Math.min(result.scanned || 0, DAILY_CAPS.readPosts));

  let pushed = null;
  if (leads.length) {
    pushed = await pushLeads({
      serverUrl,
      adminToken,
      accountId,
      groupId: gid,
      source: "extension-feed",
      leads,
      stats: { scanned: result.scanned, kept: result.kept, withPhone: result.withPhone },
    }).catch((err) => ({ error: err.message }));
  }

  return {
    ok: true,
    tabId: tab.id,
    page: result.page,
    scanned: result.scanned,
    kept: result.kept,
    withPhone: result.withPhone,
    leads,
    pushed,
    caps: await capStatus(),
  };
}

export async function scanComments({
  serverUrl,
  adminToken,
  accountId = "acc_sale_1",
  maxComments = 60,
  expand = 2,
  tabId,
  url,
} = {}) {
  await assertCap("readComments", 1);
  const tab = await openInScanTab(tabId, url);

  const reply = await callScan(tab.id, "SCAN_COMMENTS", { maxComments, expand });
  if (!reply?.ok) throw new Error(reply?.error || "scan.js không phản hồi");
  const result = reply.result || {};

  const leads = [];
  const postPhones = result.postPhones || [];
  if (postPhones.length) {
    leads.push({
      author: "",
      text: result.postText || "",
      postUrl: result.postUrl,
      phones: postPhones,
      source: "extension-comments",
      groupId: null,
      intent: "unknown",
    });
  }
  for (const c of result.comments || []) {
    if (!c.phones?.length) continue;
    leads.push({
      author: c.author,
      authorUrl: c.authorUrl || null,
      text: c.text,
      postUrl: result.postUrl,
      phones: c.phones,
      source: "extension-comments",
      groupId: null,
      intent: "unknown",
      inComments: true,
    });
  }

  await bumpUsage("readComments", Math.max(1, result.count || 0));

  let pushed = null;
  if (leads.length) {
    pushed = await pushLeads({
      serverUrl,
      adminToken,
      accountId,
      groupId: null,
      source: "extension-comments",
      leads,
      stats: { comments: result.count, expandClicks: result.expandClicks },
    }).catch((err) => ({ error: err.message }));
  }

  let replyCheck = null;
  if (serverUrl && Array.isArray(result.comments) && result.comments.length) {
    const headers = { "content-type": "application/json" };
    if (adminToken) headers["X-Admin-Token"] = adminToken;
    replyCheck = await fetch(`${serverUrl}/api/extension/comment-replies`, {
      method: "POST",
      headers,
      body: JSON.stringify({
        accountId,
        postUrl: result.postUrl || url || null,
        comments: result.comments.map((c) => ({
          author: c.author || "",
          authorUrl: c.authorUrl || null,
          text: c.text || "",
        })),
      }),
    })
      .then((r) => (r.ok ? r.json() : null))
      .catch(() => null);
  }

  return {
    ok: true,
    tabId: tab.id,
    postUrl: result.postUrl,
    count: result.count,
    leads,
    pushed,
    replyCheck,
    caps: await capStatus(),
  };
}

async function openInScanTab(tabId, url) {
  let tab = tabId ? await chrome.tabs.get(tabId) : await findScanTab();
  if (!tab && url) tab = await chrome.tabs.create({ url, active: false });
  if (!tab) throw new Error("Không có tab Facebook nào đang mở.");
  if (url && tab.url !== url) {
    await chrome.tabs.update(tab.id, { url, active: false });
    await waitForTabComplete(tab.id, 25000);
    await new Promise((r) => setTimeout(r, 2500));
    tab = await chrome.tabs.get(tab.id);
  }
  return tab;
}

export async function harvestGroups({ tabId, max = 300, serverUrl, adminToken, accountId } = {}) {
  let tab = tabId ? await chrome.tabs.get(tabId) : await findScanTab();
  if (!tab) throw new Error("Không có tab Facebook nào đang mở.");
  if (!/\/groups\/joins/.test(tab.url || "")) {
    await chrome.tabs.update(tab.id, { url: "https://www.facebook.com/groups/joins/?nav_source=navbar", active: false });
    await waitForTabComplete(tab.id, 25000);
    await new Promise((r) => setTimeout(r, 2500));
    tab = await chrome.tabs.get(tab.id);
  }
  const reply = await callScan(tab.id, "SCAN_GROUPS", { max });
  if (!reply?.ok) throw new Error(reply?.error || "scan.js không phản hồi");
  const res = reply.result || {};
  if (serverUrl && Array.isArray(res.groups) && res.groups.length) {
    const headers = { "content-type": "application/json" };
    if (adminToken) headers["X-Admin-Token"] = adminToken;
    await fetch(`${serverUrl}/api/extension/groups`, {
      method: "POST",
      headers,
      body: JSON.stringify({ accountId: accountId || "acc_sale_1", groups: res.groups }),
    }).catch(() => {});
  }
  return res;
}

export async function bumpPost({ message, dryRun = false, tabId, url } = {}) {
  if (!dryRun) await assertCap("bumps", 1);
  const tab = await openInScanTab(tabId, url);
  const reply = await callScan(tab.id, "SCAN_BUMP", { message, dryRun });
  if (!reply?.ok) throw new Error(reply?.error || "scan.js không phản hồi");
  const result = reply.result || {};
  if (!dryRun && result.ok && result.sent) await bumpUsage("bumps", 1);
  return { ...result, tabId: tab.id, caps: await capStatus() };
}

export function waitForTabComplete(tabId, timeoutMs = 20000) {
  return new Promise((resolve) => {
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      chrome.tabs.onUpdated.removeListener(listener);
      clearTimeout(timer);
      resolve(true);
    };
    const listener = (id, info) => {
      if (id === tabId && info.status === "complete") finish();
    };
    chrome.tabs.onUpdated.addListener(listener);
    const timer = setTimeout(finish, timeoutMs);
    chrome.tabs
      .get(tabId)
      .then((t) => {
        if (t?.status === "complete") setTimeout(finish, 800);
      })
      .catch(() => {});
  });
}

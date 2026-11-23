/* CitiLap Auto Web UI — Progressive Enhancement JS */

(function () {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  /* ==================== Toast & ARIA Live Notifications ==================== */
  function showToast(message) {
    const live = $("#sr-live-region");
    if (live) live.textContent = message;
    if (typeof document.ariaNotify === "function") {
      try {
        document.ariaNotify(message);
      } catch (_) {
        /* fallback already updated live region */
      }
    }
    const toast = $("#app-toast");
    const txt = $("#app-toast-text");
    if (!toast || !txt) return;
    txt.textContent = message;
    if (typeof toast.showPopover === "function") {
      try {
        toast.showPopover();
      } catch (_) {
        toast.hidden = false;
      }
    } else {
      toast.hidden = false;
    }
  }

  /* ==================== Native Modal Dialog Helpers ==================== */
  for (const trigger of $$("[data-open-dialog]")) {
    trigger.addEventListener("click", () => {
      const id = trigger.getAttribute("data-open-dialog");
      const dialog = id ? document.getElementById(id) : null;
      if (dialog && typeof dialog.showModal === "function") {
        dialog.showModal();
      }
    });
  }

  for (const dialog of $$("dialog")) {
    dialog.addEventListener("close", () => {
      dialog.returnValue = "";
    });
  }

  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const isOutside = (e, dialog) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    for (const dialog of $$('dialog[closedby="any"]')) {
      let pressedOutside = false;
      dialog.addEventListener("pointerdown", (e) => {
        pressedOutside = isOutside(e, dialog);
      });
      dialog.addEventListener("pointerup", (e) => {
        if (pressedOutside && isOutside(e, dialog)) dialog.close();
      });
    }
  }

  /* ==================== Mobile Sidebar Toggle ==================== */
  const menuBtn = $("#mobile-menu-btn");
  const sidebar = $("#app-sidebar");
  if (menuBtn && sidebar) {
    menuBtn.addEventListener("click", () => {
      const open = sidebar.classList.toggle("is-open");
      menuBtn.setAttribute("aria-expanded", String(open));
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && sidebar.classList.contains("is-open")) {
        sidebar.classList.remove("is-open");
        menuBtn.setAttribute("aria-expanded", "false");
        menuBtn.focus();
      }
    });
  }

  /* ==================== Login Show/Hide Password Toggle ==================== */
  const togglePwBtn = $("#toggle-password-btn");
  const pwInput = $("#password");
  if (togglePwBtn && pwInput) {
    togglePwBtn.addEventListener("click", () => {
      const showing = pwInput.type === "text";
      pwInput.type = showing ? "password" : "text";
      togglePwBtn.textContent = showing ? "Hiện" : "Ẩn";
      togglePwBtn.setAttribute("aria-pressed", String(!showing));
    });
  }

  /* ==================== Publish Page SKU Checkbox Picker ==================== */
  const skuCheckboxes = $$("[data-sku-checkbox]");
  const skuHiddenInput = $("#skus-csv-input");
  const skuCountEl = $("#sku-selected-count");
  if (skuCheckboxes.length && skuHiddenInput) {
    const syncSkus = () => {
      const selected = skuCheckboxes.filter((cb) => cb.checked).map((cb) => cb.value);
      skuHiddenInput.value = selected.join(",");
      if (skuCountEl) {
        skuCountEl.textContent = `Đã chọn ${selected.length} máy`;
      }
    };
    for (const cb of skuCheckboxes) {
      cb.addEventListener("change", syncSkus);
    }
    syncSkus();

    const skuSearchInput = $("#sku-search-input");
    const skuOptions = $$("[data-sku-option]");
    if (skuSearchInput && skuOptions.length) {
      skuSearchInput.addEventListener("input", () => {
        const q = skuSearchInput.value.trim().toLowerCase();
        for (const opt of skuOptions) {
          const hay = (opt.getAttribute("data-sku-search") || opt.textContent || "").toLowerCase();
          opt.hidden = Boolean(q) && !hay.includes(q);
        }
      });
    }
  }

  /* ==================== Accounts Page Live Browser Login Polling ==================== */
  const accountsRoot = $("#accounts-live-root");
  if (accountsRoot) {
    const stateMeta = {
      LOGGED_IN: { label: "Đã đăng nhập Facebook", badge: "badge-ok" },
      WAITING_LOGIN: { label: "Đang chờ đăng nhập trên Chrome…", badge: "badge-warn" },
      CHECKPOINT_REQUIRED: { label: "Cần xác minh Checkpoint / 2FA", badge: "badge-danger" },
      ERROR: { label: "Lỗi mở trình duyệt", badge: "badge-danger" },
      NOT_LOGGED_IN: { label: "Chưa đăng nhập", badge: "badge-neutral" },
    };

    const prevStates = new Map();

    async function pollBrowserStatuses() {
      try {
        const res = await fetch("/api/accounts/browser-status", {
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        if (!res.ok) return;
        const data = await res.json();
        const items = Array.isArray(data.accounts) ? data.accounts : [];
        for (const item of items) {
          const card = document.querySelector(`[data-account-card="${CSS.escape(item.account_id)}"]`);
          if (!card) continue;

          const badgeEl = card.querySelector("[data-login-badge]");
          const meta = stateMeta[item.login_state] || stateMeta.NOT_LOGGED_IN;
          card.setAttribute("data-acc-login", item.login_state || "NOT_LOGGED_IN");
          if (badgeEl) {
            badgeEl.className = `badge ${meta.badge}`;
            badgeEl.textContent = meta.label;
          }

          const identityEl = card.querySelector("[data-fb-identity]");
          if (identityEl) {
            if (item.login_state === "LOGGED_IN" && (item.fb_display_name || item.fb_user_id)) {
              const who = item.fb_display_name
                ? `${item.fb_display_name} (UID: ${item.fb_user_id || "-"})`
                : `Facebook UID: ${item.fb_user_id}`;
              identityEl.textContent = who;
              identityEl.hidden = false;
            } else if (item.browser_running) {
              identityEl.textContent = "Cửa sổ Chrome đang mở — hãy hoàn tất đăng nhập Facebook trên cửa sổ đó.";
              identityEl.hidden = false;
            } else {
              identityEl.textContent = "Chưa có phiên đăng nhập được xác nhận.";
              identityEl.hidden = false;
            }
          }

          const errEl = card.querySelector("[data-browser-error]");
          if (errEl) {
            if (item.last_error) {
              errEl.textContent = item.last_error;
              errEl.hidden = false;
            } else {
              errEl.textContent = "";
              errEl.hidden = true;
            }
          }

          const openForm = card.querySelector("[data-open-browser-form]");
          const closeForm = card.querySelector("[data-close-browser-form]");
          if (openForm && closeForm) {
            openForm.hidden = Boolean(item.browser_running);
            closeForm.hidden = !Boolean(item.browser_running);
          }

          const prev = prevStates.get(item.account_id);
          if (prev && prev !== "LOGGED_IN" && item.login_state === "LOGGED_IN") {
            showToast(`Tài khoản ${item.account_id} đã đăng nhập Facebook thành công!`);
          } else if (prev && prev !== "CHECKPOINT_REQUIRED" && item.login_state === "CHECKPOINT_REQUIRED") {
            showToast(`Cảnh báo: ${item.account_id} cần xác minh Checkpoint / 2FA trên Chrome.`);
          }
          prevStates.set(item.account_id, item.login_state);
        }
      } catch (_) {
        /* ignore transient polling error */
      }
    }

    pollBrowserStatuses();
    setInterval(pollBrowserStatuses, 3000);

    /* Account Search & Status Filter Pills */
    const accSearchInput = $("#account-search-input");
    const accFilterBtns = $$("[data-acc-filter]");
    const accCards = $$("[data-account-card]");
    let currentAccFilter = "ALL";

    const applyAccountFilters = () => {
      const q = (accSearchInput ? accSearchInput.value : "").trim().toLowerCase();
      for (const card of accCards) {
        const statusVal = card.getAttribute("data-acc-status") || "ACTIVE";
        const loginVal = card.getAttribute("data-acc-login") || "NOT_LOGGED_IN";
        const hay = (card.getAttribute("data-acc-search") || card.textContent || "").toLowerCase();
        const matchesQuery = !q || hay.includes(q);
        let matchesFilter = true;
        if (currentAccFilter === "ACTIVE") matchesFilter = statusVal === "ACTIVE";
        else if (currentAccFilter === "STOPPED") matchesFilter = statusVal !== "ACTIVE";
        else if (currentAccFilter === "LOGGED_IN") matchesFilter = loginVal === "LOGGED_IN";
        card.hidden = !(matchesQuery && matchesFilter);
      }
    };

    if (accSearchInput) {
      accSearchInput.addEventListener("input", applyAccountFilters);
    }
    for (const btn of accFilterBtns) {
      btn.addEventListener("click", () => {
        currentAccFilter = btn.getAttribute("data-acc-filter") || "ALL";
        for (const b of accFilterBtns) {
          b.classList.toggle("btn-primary", b === btn);
        }
        applyAccountFilters();
      });
    }
  }

  /* ==================== Real-Time Background Scanner Live Feed (/leads) ==================== */
  const rtRoot = $("#realtime-scanner-root");
  if (rtRoot) {
    let lastTotal = Number(rtRoot.getAttribute("data-initial-total-posts") || "0");
    let lastNewest = rtRoot.getAttribute("data-initial-newest-post") || "";

    const dotEl = $("[data-live-dot]", rtRoot);
    const badgeEl = $("[data-worker-badge]", rtRoot);
    const browsersEl = $("[data-active-browsers]", rtRoot);
    const groupsEl = $("[data-active-groups]", rtRoot);
    const ticksEl = $("[data-ticks-completed]", rtRoot);
    const nextTickEl = $("[data-next-tick]", rtRoot);
    const pendingEl = $("[data-pending-leads]");
    const kpiTotalEl = $("[data-kpi-total]");
    const eventsEl = $("[data-live-events]", rtRoot);
    const bannerEl = $("[data-new-leads-banner]", rtRoot);
    const bannerTxt = $("[data-new-leads-text]", rtRoot);
    const tabCountEl = $("#leads-tab-count");

    async function refreshLeadsListInPlace() {
      const container = $("#leads-table-container");
      if (!container) return false;
      const activeTag = document.activeElement ? document.activeElement.tagName : "";
      if (activeTag === "TEXTAREA" || activeTag === "INPUT") {
        return false;
      }
      try {
        const pageRes = await fetch(window.location.href, {
          headers: { Accept: "text/html" },
          cache: "no-store",
        });
        if (!pageRes.ok) return false;
        const html = await pageRes.text();
        const doc = new DOMParser().parseFromString(html, "text/html");
        const freshContainer = doc.getElementById("leads-table-container");
        if (freshContainer) {
          container.replaceChildren(...Array.from(freshContainer.childNodes).map((n) => document.importNode(n, true)));
          bindBulkCheckboxes();
          return true;
        }
      } catch (_) {
        /* ignore transient refresh failure */
      }
      return false;
    }

    async function pollLiveFeed() {
      try {
        const res = await fetch("/api/worker/live-feed", {
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        if (!res.ok) return;
        const data = await res.json();
        const w = data.worker || {};
        const running = Boolean(w.running);

        rtRoot.classList.toggle("is-running", running);
        if (dotEl) dotEl.classList.toggle("active", running);
        if (badgeEl) {
          badgeEl.className = `badge ${running ? "badge-ok" : "badge-neutral"}`;
          badgeEl.textContent = running ? "ĐANG QUÉT NỀN REAL-TIME" : "Quét nền đang tắt";
        }
        if (browsersEl) browsersEl.textContent = String(data.active_browsers_count ?? 0);
        if (groupsEl) groupsEl.textContent = String(data.active_groups_count ?? 0);
        if (ticksEl) ticksEl.textContent = String(w.ticks_completed ?? 0);
        if (nextTickEl) {
          if (w.next_tick_in_seconds !== null && w.next_tick_in_seconds !== undefined) {
            nextTickEl.textContent = `${w.next_tick_in_seconds}s`;
          } else {
            nextTickEl.textContent = running ? "Đang quét..." : "—";
          }
        }
        if (pendingEl) pendingEl.textContent = String(data.pending_leads_count ?? 0);
        if (kpiTotalEl && data.total_posts_count !== undefined) {
          kpiTotalEl.textContent = String(data.total_posts_count);
        }
        if (tabCountEl && data.total_posts_count !== undefined) {
          tabCountEl.textContent = String(data.total_posts_count);
        }

        if (eventsEl && Array.isArray(w.recent_events)) {
          eventsEl.textContent = "";
          if (w.recent_events.length === 0) {
            const li = document.createElement("li");
            li.style.color = "var(--muted)";
            li.textContent = "Chưa có lượt quét nền nào. Hãy bấm Bật Quét tự động ở trên.";
            eventsEl.appendChild(li);
          } else {
            for (const ev of w.recent_events.slice(0, 8)) {
              const li = document.createElement("li");
              const code = document.createElement("code");
              code.textContent = ev.ts || "--:--:--";
              const strong = document.createElement("strong");
              strong.textContent = ` ${ev.account_id || ""} `;
              li.appendChild(code);
              li.appendChild(strong);
              if (ev.action === "GROUP_SCANNED") {
                const grpLabel = ev.group_name || ev.group_id || "";
                const newCnt = Number(ev.new_posts_count || 0);
                const seenCnt = Number(ev.already_seen_count || 0);
                const extra = ev.created_tasks ? `, tạo ${ev.created_tasks} bình luận` : "";
                const detailTxt =
                  newCnt === 0 && seenCnt > 0
                    ? `0 bài mới · ${seenCnt} bài cũ bỏ qua, không tốn AI`
                    : `${newCnt} bài mới gửi AI · ${seenCnt} bài cũ bỏ qua`;
                li.appendChild(
                  document.createTextNode(
                    `· Quét nhóm ${grpLabel} → ${ev.discovered_count || 0} bài (${detailTxt})${extra}`
                  )
                );
              } else {
                const det = ev.detail ? `: ${ev.detail}` : "";
                li.appendChild(document.createTextNode(`· ${ev.action || ""}${det}`));
              }
              eventsEl.appendChild(li);
            }
          }
        }

        const totalNow = Number(data.total_posts_count ?? 0);
        const newestNow = data.newest_post_id || "";
        if (totalNow > lastTotal || (newestNow && newestNow !== lastNewest)) {
          const diff = Math.max(1, totalNow - lastTotal);
          lastTotal = totalNow;
          lastNewest = newestNow;
          const swapped = await refreshLeadsListInPlace();
          if (swapped) {
            showToast(`Đã tự cập nhật ${diff} bài viết mới xuống danh sách!`);
          } else if (bannerEl) {
            if (bannerTxt) {
              bannerTxt.textContent = `Phát hiện ${diff} bài mới trong lúc quét nền Real-Time!`;
            }
            bannerEl.hidden = false;
            showToast(`Phát hiện ${diff} bài mới trên Group!`);
          }
        }
      } catch (_) {
        /* ignore transient polling error */
      }
    }

    pollLiveFeed();
    setInterval(pollLiveFeed, 3000);

    /* Bulk selection checkboxes & bar (re-bound cleanly after partial DOM swaps) */
    function bindBulkCheckboxes() {
      const bulkBar = $("#bulk-action-bar");
      const bulkCount = $("#bulk-selected-count");
      const selectAll = $("#bulk-select-all");
      const rowCbs = $$("[data-lead-checkbox]");
      const bulkInputs = $$("[data-bulk-ids-input]");
      if (!bulkBar) return;

      const syncBulk = () => {
        const picked = rowCbs.filter((cb) => cb.checked).map((cb) => cb.value);
        if (bulkCount) bulkCount.textContent = String(picked.length);
        for (const inp of bulkInputs) {
          inp.value = picked.join(",");
        }
        bulkBar.hidden = picked.length === 0;
        if (selectAll && rowCbs.length) {
          selectAll.checked = picked.length === rowCbs.length;
        }
      };

      if (selectAll) {
        selectAll.onchange = () => {
          for (const cb of rowCbs) cb.checked = selectAll.checked;
          syncBulk();
        };
      }
      for (const cb of rowCbs) {
        cb.onchange = syncBulk;
      }
      syncBulk();
    }

    async function loadLeadsPartial(targetUrl, pushHistory = true) {
      const container = $("#leads-table-container");
      if (!container) {
        window.location.href = targetUrl;
        return;
      }
      try {
        const res = await fetch(targetUrl, {
          headers: { Accept: "text/html" },
          cache: "no-store",
        });
        if (!res.ok) {
          window.location.href = targetUrl;
          return;
        }
        const html = await res.text();
        const doc = new DOMParser().parseFromString(html, "text/html");
        const freshContainer = doc.getElementById("leads-table-container");
        if (freshContainer) {
          container.replaceChildren(
            ...Array.from(freshContainer.childNodes).map((n) => document.importNode(n, true))
          );
          if (pushHistory) window.history.pushState({}, "", targetUrl);
          bindBulkCheckboxes();
        } else {
          window.location.href = targetUrl;
        }
      } catch (_) {
        window.location.href = targetUrl;
      }
    }

    bindBulkCheckboxes();

    /* Instant partial swap when switching status filter pills or Sale lane cards */
    const filterLinks = $$("[data-leads-filter-link]");
    for (const link of filterLinks) {
      link.addEventListener("click", async (e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        const targetUrl = link.getAttribute("href");
        if (!targetUrl || !$("#leads-table-container")) return;
        e.preventDefault();
        if (link.closest("#leads-status-filters")) {
          for (const l of $$("#leads-status-filters [data-leads-filter-link]")) {
            l.classList.toggle("btn-primary", l === link);
          }
        } else if (link.classList.contains("sale-lane-card")) {
          for (const card of $$(".sale-lane-card")) {
            card.classList.toggle("is-selected", card === link && !card.classList.contains("is-selected"));
          }
        }
        await loadLeadsPartial(targetUrl, true);
      });
    }

    /* Instant partial swap on multi-dimensional search & filter form */
    const filterForm = $("#leads-filter-form");
    if (filterForm) {
      filterForm.addEventListener("submit", async (e) => {
        if (!$("#leads-table-container")) return;
        e.preventDefault();
        const params = new URLSearchParams(new FormData(filterForm));
        await loadLeadsPartial(`/leads?${params.toString()}`, true);
      });
    }
  }

  /* ==================== Group Table Search (/leads?tab=groups) ==================== */
  const groupSearchInput = $("#group-search-input");
  const groupRows = $$("[data-group-row]");
  if (groupSearchInput && groupRows.length) {
    groupSearchInput.addEventListener("input", () => {
      const q = groupSearchInput.value.trim().toLowerCase();
      for (const row of groupRows) {
        const hay = (row.getAttribute("data-group-search") || row.textContent || "").toLowerCase();
        row.hidden = Boolean(q) && !hay.includes(q);
      }
    });
  }

  /* ==================== Publish Template Search, Filter & Quick Edit ==================== */
  const tplSearchInput = $("#tpl-search-input");
  const tplPersonaFilter = $("#tpl-persona-filter");
  const tplRows = $$("[data-tpl-row]");
  if ((tplSearchInput || tplPersonaFilter) && tplRows.length) {
    const applyTplFilter = () => {
      const q = (tplSearchInput ? tplSearchInput.value : "").trim().toLowerCase();
      const persona = tplPersonaFilter ? tplPersonaFilter.value : "";
      for (const row of tplRows) {
        const hay = (row.getAttribute("data-tpl-search") || row.textContent || "").toLowerCase();
        const rp = row.getAttribute("data-tpl-persona") || "";
        const okQ = !q || hay.includes(q);
        const okP = !persona || rp === persona;
        row.hidden = !(okQ && okP);
      }
    };
    if (tplSearchInput) tplSearchInput.addEventListener("input", applyTplFilter);
    if (tplPersonaFilter) tplPersonaFilter.addEventListener("change", applyTplFilter);
  }
  for (const editBtn of $$("[data-edit-tpl]")) {
    editBtn.addEventListener("click", () => {
      const idInp = $("#tpl-id");
      const personaInp = $("#tpl-persona");
      const slotInp = $("#tpl-slot");
      const taskInp = $("#tpl-task");
      const needInp = $("#tpl-need");
      const textInp = $("#tpl-text");
      if (idInp) idInp.value = editBtn.getAttribute("data-tpl-id") || "";
      if (personaInp) personaInp.value = editBtn.getAttribute("data-tpl-persona") || "sale_1";
      if (slotInp) slotInp.value = editBtn.getAttribute("data-tpl-slot") || "INTRO";
      if (taskInp) taskInp.value = editBtn.getAttribute("data-tpl-task") || "comment";
      if (needInp) needInp.value = editBtn.getAttribute("data-tpl-need") || "general";
      if (textInp) {
        textInp.value = editBtn.getAttribute("data-tpl-text") || "";
        textInp.focus();
      }
      showToast(`Đang sửa mẫu câu ${editBtn.getAttribute("data-tpl-id") || ""} — chỉnh nội dung rồi bấm Lưu mẫu câu.`);
    });
  }

  /* ==================== Inbox Conversation Message Viewer Modal ==================== */
  const convDialog = $("#conv-messages-dialog");
  if (convDialog) {
    const convTitle = $("#conv-modal-title");
    const convMeta = $("#conv-modal-meta");
    const convMsgsBox = $("#conv-modal-messages");
    const convReplyForm = $("#conv-modal-reply-form");

    for (const btn of $$("[data-open-conv-modal]")) {
      btn.addEventListener("click", async () => {
        const convId = btn.getAttribute("data-open-conv-modal");
        if (!convId) return;
        if (convTitle) convTitle.textContent = "Đang tải hội thoại...";
        if (convMeta) convMeta.textContent = "";
        if (convMsgsBox) convMsgsBox.textContent = "Đang tải tin nhắn...";
        if (convReplyForm) convReplyForm.setAttribute("action", `/api/chat/${encodeURIComponent(convId)}/human-reply`);
        if (typeof convDialog.showModal === "function") convDialog.showModal();

        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(convId)}/messages`, {
            headers: { Accept: "application/json" },
            cache: "no-store",
          });
          if (!res.ok) throw new Error("HTTP " + res.status);
          const data = await res.json();
          const c = data.conversation || {};
          if (convTitle) convTitle.textContent = `Hội thoại: ${c.customer_name || convId}`;
          if (convMeta) {
            convMeta.textContent = `Kênh: ${c.channel_type || "-"} · Nick: ${c.account_id || "-"} · Quyền: ${c.handoff_state || "-"} · Nguồn: ${c.source_tag || "trực tiếp"}`;
          }
          if (convMsgsBox) {
            convMsgsBox.textContent = "";
            const msgs = Array.isArray(data.messages) ? data.messages : [];
            if (!msgs.length) {
              const p = document.createElement("p");
              p.style.color = "var(--muted)";
              p.style.margin = "0";
              p.textContent = "Chưa có tin nhắn nào được lưu trong Bridge cho hội thoại này.";
              convMsgsBox.appendChild(p);
            } else {
              for (const m of msgs) {
                const bubble = document.createElement("div");
                bubble.style.padding = "8px 10px";
                bubble.style.borderRadius = "8px";
                bubble.style.border = "1px solid var(--border)";
                bubble.style.background =
                  m.sender_origin === "CUSTOMER"
                    ? "var(--surface)"
                    : m.sender_origin === "AI"
                      ? "var(--warn-bg)"
                      : "var(--ok-bg)";
                const hdr = document.createElement("div");
                hdr.style.fontSize = "11px";
                hdr.style.fontWeight = "700";
                hdr.style.color = "var(--muted)";
                hdr.style.marginBottom = "3px";
                hdr.textContent = `${m.sender_origin || "MSG"} · ${m.created_at ? m.created_at.slice(0, 19).replace("T", " ") : ""}`;
                const body = document.createElement("div");
                body.style.whiteSpace = "pre-wrap";
                body.style.fontSize = "13px";
                body.textContent = m.content_text || "";
                bubble.appendChild(hdr);
                bubble.appendChild(body);
                convMsgsBox.appendChild(bubble);
              }
            }
          }
        } catch (_) {
          if (convMsgsBox) convMsgsBox.textContent = "Không thể tải lịch sử tin nhắn. Hãy thử lại.";
        }
      });
    }
  }

  /* ==================== Spec-Card Studio Live Preview (/ai-hub?tab=speccard) ==================== */
  const scStudio = $("#spec-card-studio");
  if (scStudio) {
    const skuSel = $("#sc-sku");
    const personaSel = $("#sc-persona");
    const promoInp = $("#sc-promo");
    const previewImg = $("#sc-preview-img");
    const previewBtn = $("#sc-preview-btn");
    const dlLink = $("#sc-download-link");
    const scStatus = $("#sc-status");

    const buildUrl = (download = false) => {
      const sku = skuSel ? skuSel.value : "";
      const persona = personaSel ? personaSel.value : "sale_1";
      const promo = promoInp ? promoInp.value.trim() : "";
      const params = new URLSearchParams({ persona_id: persona });
      if (promo) params.set("promo_code", promo);
      if (download) params.set("download", "1");
      return `/api/autosale/spec-card/${encodeURIComponent(sku)}?${params.toString()}`;
    };

    const refreshPreview = () => {
      if (!skuSel || !skuSel.value) {
        if (scStatus) scStatus.textContent = "Chưa có mã SKU CON_HANG trong kho để tạo Spec-Card.";
        return;
      }
      if (scStatus) scStatus.textContent = "Đang tạo ảnh Spec-Card từ dữ liệu kho...";
      if (previewImg) {
        previewImg.hidden = false;
        previewImg.src = buildUrl(false);
      }
      if (dlLink) dlLink.href = buildUrl(true);
    };

    if (previewImg) {
      previewImg.addEventListener("load", () => {
        if (scStatus) scStatus.textContent = "Đã tải ảnh Spec-Card khớp dữ liệu kho.";
      });
      previewImg.addEventListener("error", () => {
        previewImg.hidden = true;
        if (scStatus) {
          scStatus.textContent =
            "Không thể tạo ảnh Spec-Card (kho có thể đang cũ CATALOG_STALE hoặc mã máy không còn CON_HANG).";
        }
      });
    }

    if (previewBtn) previewBtn.addEventListener("click", refreshPreview);
    if (skuSel) skuSel.addEventListener("change", refreshPreview);
    if (personaSel) personaSel.addEventListener("change", refreshPreview);
    refreshPreview();
  }

  /* ==================== Sale Copilot Interactive Forms (/ai-hub?tab=copilot) ==================== */
  const copilotRoot = $("#copilot-root");
  if (copilotRoot) {
    const csrfVal = copilotRoot.getAttribute("data-csrf") || "";
    const wireCopilot = (formId, endpoint, outId) => {
      const form = $(formId);
      const out = $(outId);
      if (!form || !out) return;
      const submitBtn = form.querySelector('button[type="submit"]');
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (submitBtn) {
          submitBtn.disabled = true;
          submitBtn.setAttribute("aria-busy", "true");
        }
        out.textContent = "Đang tính toán từ dữ liệu kho...";
        const fd = new FormData(form);
        fd.set("csrf_token", csrfVal);
        try {
          const res = await fetch(endpoint, {
            method: "POST",
            body: fd,
            headers: { Accept: "application/json" },
          });
          let data = null;
          try {
            data = await res.json();
          } catch (_) {
            data = null;
          }
          if (!res.ok) {
            const errDetail = (data && (data.detail || data.error)) || `HTTP ${res.status}`;
            out.textContent = `Lỗi hệ thống (${res.status}): ${errDetail}`;
          } else if (data && data.ok) {
            out.textContent = data.copy_text || JSON.stringify(data, null, 2);
          } else {
            out.textContent = `Lỗi dữ liệu: ${(data && (data.error || data.detail)) || "Không hợp lệ"}`;
          }
        } catch (_) {
          out.textContent = "Không thể kết nối tới Copilot API. Vui lòng thử lại.";
        } finally {
          if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.removeAttribute("aria-busy");
          }
        }
      });
    };
    wireCopilot("#copilot-compare-form", "/api/autosale/copilot/compare", "#copilot-compare-out");
    wireCopilot("#copilot-installment-form", "/api/autosale/copilot/installment", "#copilot-installment-out");
    wireCopilot("#copilot-tradein-form", "/api/autosale/copilot/tradein", "#copilot-tradein-out");
  }

  /* ==================== Copy Draft Only (Never Auto-Send) & Anti-Double-Submit ==================== */
  async function copyDraftToClipboard(text) {
    const clean = (text || "").trim();
    if (!clean) {
      showToast("Chưa có nội dung nháp để sao chép.");
      return;
    }
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(clean);
      }
      showToast("Đã sao chép bản nháp — dán vào Inbox để kiểm tra trước khi gửi (KHÔNG tự động gửi).");
    } catch (_) {
      showToast("Không thể truy cập clipboard — hãy bôi đen và sao chép thủ công.");
    }
  }

  for (const btn of $$("[data-copy-target]")) {
    btn.addEventListener("click", () => {
      const sel = btn.getAttribute("data-copy-target");
      const targetEl = sel ? $(sel) : null;
      copyDraftToClipboard(targetEl ? targetEl.textContent : "");
    });
  }

  for (const btn of $$("[data-copy-text]")) {
    btn.addEventListener("click", () => {
      copyDraftToClipboard(btn.getAttribute("data-copy-text") || "");
    });
  }

  /* ==================== KB Retrieval Diagnostics (/ai-hub?tab=memory) ==================== */
  const kbDiagForm = $("#kb-diagnose-form");
  const kbDiagOut = $("#kb-diagnose-out");
  if (kbDiagForm && kbDiagOut) {
    kbDiagForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = kbDiagForm.querySelector('button[type="submit"]');
      if (btn) {
        btn.disabled = true;
        btn.setAttribute("aria-busy", "true");
      }
      kbDiagOut.textContent = "Đang chẩn đoán truy xuất Semantic KB...";
      const fd = new FormData(kbDiagForm);
      fd.set("csrf_token", kbDiagForm.getAttribute("data-csrf") || "");
      try {
        const res = await fetch("/api/autosale/kb/diagnose", {
          method: "POST",
          body: fd,
          headers: { Accept: "application/json" },
        });
        const data = await res.json();
        if (!res.ok || !data || !data.ok) {
          kbDiagOut.textContent = `Lỗi chẩn đoán: ${(data && (data.detail || data.error)) || `HTTP ${res.status}`}`;
        } else {
          const lines = [
            `Chẩn đoán: ${data.diagnosis} · Tổng mẫu đã duyệt: ${data.total_approved_examples} · Thời gian: ${data.timings_ms ? data.timings_ms.total : 0}ms`,
          ];
          if (data.expected) {
            lines.push(`Kỳ vọng "${data.expected.expected_text}": ${data.expected.verdict}`);
          }
          if (Array.isArray(data.results) && data.results.length > 0) {
            lines.push("");
            for (const r of data.results) {
              const tag = r.passed_threshold ? "PASS" : "BELOW_THRESHOLD";
              lines.push(`#${r.rank} [${tag} · ${(r.similarity * 100).toFixed(1)}% · ${r.category}] Khách: ${r.customer_question} -> CitiLap: ${r.sale_answer}`);
            }
          } else {
            lines.push("Không có mẫu KB nào khớp với truy vấn này.");
          }
          kbDiagOut.textContent = lines.join("\n");
        }
      } catch (_) {
        kbDiagOut.textContent = "Không thể kết nối tới API chẩn đoán KB.";
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.removeAttribute("aria-busy");
        }
      }
    });
  }

  for (const form of $$('form[method="post"]')) {
    if (form.id && (form.id.startsWith("copilot-") || form.id === "kb-diagnose-form")) continue;
    form.addEventListener("submit", () => {
      const btn = form.querySelector('button[type="submit"]');
      if (btn && !btn.disabled) {
        btn.disabled = true;
        btn.setAttribute("aria-busy", "true");
      }
    });
  }
})();

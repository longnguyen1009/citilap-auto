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

  /* ==================== Publish Page: Search-First Product Picker & Target Sync ==================== */
  const skuPickerRoot = $("#sku-picker-root");
  const skuHiddenInput = $("#skus-csv-input");
  const skuCountEl = $("#sku-selected-count");
  if (skuPickerRoot && skuHiddenInput) {
    const skuSearchInput = $("#sku-search-input");
    const skuBrandFilter = $("#sku-brand-filter");
    const skuPriceFilter = $("#sku-price-filter");
    const skuClearBtn = $("#sku-clear-filter-btn");
    const skuStatusEl = $("#sku-search-status");
    const skuResultsGrid = $("#sku-results-grid");
    const skuSelectedTray = $("#sku-selected-tray");
    const skuLoadMoreWrap = $("#sku-load-more-wrap");
    const skuLoadMoreBtn = $("#sku-load-more-btn");
    const catalogDataEl = $("#catalog-items-data");
    const publishForm = $("#publish-create-form");

    let catalogItems = [];
    try {
      catalogItems = catalogDataEl ? JSON.parse(catalogDataEl.textContent || "[]") : [];
    } catch (_) {
      catalogItems = [];
    }
    const itemsBySku = new Map(catalogItems.map((it) => [String(it.sku), it]));
    const selectedSkus = new Set();
    let visibleLimit = 8;
    const MAX_PICK = 3;

    const formatVnd = (amount) => {
      if (amount === null || amount === undefined || Number.isNaN(Number(amount))) return "—";
      return `${Math.round(Number(amount)).toLocaleString("vi-VN")}đ`;
    };

    const syncSelectedUi = () => {
      const arr = Array.from(selectedSkus);
      skuHiddenInput.value = arr.join(",");
      if (skuCountEl) {
        skuCountEl.textContent = `Đã chọn ${arr.length} máy`;
        skuCountEl.className = `badge ${arr.length > 0 ? "badge-ok" : "badge-info"}`;
      }
      if (!skuSelectedTray) return;
      skuSelectedTray.replaceChildren();
      if (arr.length === 0) {
        skuSelectedTray.hidden = true;
        return;
      }
      skuSelectedTray.hidden = false;
      const heading = document.createElement("div");
      heading.className = "selected-sku-tray-title";
      heading.textContent = `Máy đưa vào bài đăng (${arr.length}/${MAX_PICK}):`;
      skuSelectedTray.appendChild(heading);

      const chipsWrap = document.createElement("div");
      chipsWrap.className = "selected-sku-chips";
      for (const sku of arr) {
        const it = itemsBySku.get(sku);
        const chip = document.createElement("div");
        chip.className = "selected-sku-chip";

        const info = document.createElement("span");
        info.textContent = it
          ? `${it.model_name} · ${formatVnd(it.price_vnd)} (${sku})`
          : sku;

        const rmBtn = document.createElement("button");
        rmBtn.type = "button";
        rmBtn.className = "btn btn-sm";
        rmBtn.textContent = "Bỏ";
        rmBtn.setAttribute("aria-label", `Bỏ chọn ${it ? it.model_name : sku}`);
        rmBtn.addEventListener("click", () => {
          selectedSkus.delete(sku);
          syncSelectedUi();
          renderFilteredResults();
        });

        chip.appendChild(info);
        chip.appendChild(rmBtn);
        chipsWrap.appendChild(chip);
      }
      skuSelectedTray.appendChild(chipsWrap);
    };

    const toggleSkuSelection = (sku) => {
      if (selectedSkus.has(sku)) {
        selectedSkus.delete(sku);
      } else {
        if (selectedSkus.size >= MAX_PICK) {
          showToast(`Chỉ nên chọn tối đa ${MAX_PICK} máy mỗi bài để bài đăng gọn đẹp.`);
          return false;
        }
        selectedSkus.add(sku);
      }
      syncSelectedUi();
      return true;
    };

    const getFilteredItems = () => {
      const q = (skuSearchInput ? skuSearchInput.value : "").trim().toLowerCase();
      const tokens = q ? q.split(/\s+/).filter(Boolean) : [];
      const brand = (skuBrandFilter ? skuBrandFilter.value : "").trim().toLowerCase();
      const priceRange = (skuPriceFilter ? skuPriceFilter.value : "").trim();
      const hasAnyFilter = Boolean(tokens.length || brand || priceRange);
      if (!hasAnyFilter) {
        return { hasAnyFilter: false, matches: [] };
      }

      const matches = catalogItems.filter((it) => {
        if (brand && String(it.brand || "").toLowerCase() !== brand) return false;
        const p = Number(it.price_vnd || 0);
        if (priceRange === "under_10" && p >= 10000000) return false;
        if (priceRange === "10_15" && (p < 10000000 || p > 15000000)) return false;
        if (priceRange === "15_20" && (p <= 15000000 || p > 20000000)) return false;
        if (priceRange === "over_20" && p <= 20000000) return false;
        if (tokens.length) {
          const hay = `${it.model_name || ""} ${it.sku || ""} ${it.specs_summary || ""} ${it.battery_test || ""} ${it.brand || ""} ${p}`.toLowerCase();
          if (!tokens.every((tok) => hay.includes(tok))) return false;
        }
        return true;
      });
      return { hasAnyFilter: true, matches };
    };

    const renderFilteredResults = () => {
      const { hasAnyFilter, matches } = getFilteredItems();
      if (skuClearBtn) skuClearBtn.hidden = !hasAnyFilter;

      if (!hasAnyFilter) {
        if (skuResultsGrid) {
          skuResultsGrid.replaceChildren();
          skuResultsGrid.hidden = true;
        }
        if (skuLoadMoreWrap) skuLoadMoreWrap.hidden = true;
        if (skuStatusEl) {
          skuStatusEl.textContent = `Nhập từ khóa hoặc chọn Hãng / Tầm giá ở trên để tìm trong ${catalogItems.length} mẫu laptop đang sẵn hàng.`;
        }
        return;
      }

      if (skuResultsGrid) {
        skuResultsGrid.replaceChildren();
        const slice = matches.slice(0, visibleLimit);
        for (const it of slice) {
          const skuStr = String(it.sku);
          const lbl = document.createElement("label");
          lbl.className = "sku-option";
          lbl.setAttribute("data-sku-option", "");
          lbl.setAttribute(
            "data-sku-search",
            `${it.model_name || ""} ${skuStr} ${it.specs_summary || ""} ${it.price_vnd || ""}`.toLowerCase()
          );

          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.setAttribute("data-sku-checkbox", "");
          cb.value = skuStr;
          cb.checked = selectedSkus.has(skuStr);
          cb.addEventListener("change", () => {
            const changed = toggleSkuSelection(skuStr);
            if (!changed) cb.checked = selectedSkus.has(skuStr);
          });

          const body = document.createElement("div");
          const title = document.createElement("div");
          title.style.fontWeight = "700";
          title.style.fontSize = "13px";
          title.textContent = it.model_name || skuStr;

          const specs = document.createElement("div");
          specs.style.fontSize = "12px";
          specs.style.color = "var(--muted)";
          specs.textContent = it.specs_summary || "";

          const meta = document.createElement("div");
          meta.style.fontSize = "12px";
          meta.style.marginTop = "4px";
          const priceStrong = document.createElement("strong");
          priceStrong.style.color = "var(--ok-text)";
          priceStrong.textContent = formatVnd(it.price_vnd);
          meta.appendChild(priceStrong);
          meta.appendChild(document.createTextNode(` · ${it.battery_test || "Chưa đo pin"} · `));
          const skuCode = document.createElement("code");
          skuCode.textContent = skuStr;
          meta.appendChild(skuCode);

          body.appendChild(title);
          body.appendChild(specs);
          body.appendChild(meta);
          lbl.appendChild(cb);
          lbl.appendChild(body);
          skuResultsGrid.appendChild(lbl);
        }
        skuResultsGrid.hidden = slice.length === 0;
      }

      if (skuLoadMoreWrap) {
        skuLoadMoreWrap.hidden = matches.length <= visibleLimit;
      }
      if (skuStatusEl) {
        if (matches.length === 0) {
          skuStatusEl.textContent = "Không tìm thấy mẫu máy nào khớp bộ lọc. Hãy thử từ khóa ngắn hơn hoặc bỏ bớt điều kiện lọc.";
        } else {
          const shown = Math.min(matches.length, visibleLimit);
          skuStatusEl.textContent = `Tìm thấy ${matches.length} máy khớp bộ lọc (đang hiện ${shown} máy). Tick chọn tối đa ${MAX_PICK} máy để đưa vào bài đăng.`;
        }
      }
    };

    const resetAndRender = () => {
      visibleLimit = 8;
      renderFilteredResults();
    };

    if (skuSearchInput) skuSearchInput.addEventListener("input", resetAndRender);
    if (skuBrandFilter) skuBrandFilter.addEventListener("change", resetAndRender);
    if (skuPriceFilter) skuPriceFilter.addEventListener("change", resetAndRender);
    if (skuClearBtn) {
      skuClearBtn.addEventListener("click", () => {
        if (skuSearchInput) skuSearchInput.value = "";
        if (skuBrandFilter) skuBrandFilter.value = "";
        if (skuPriceFilter) skuPriceFilter.value = "";
        resetAndRender();
        if (skuSearchInput) skuSearchInput.focus();
      });
    }
    if (skuLoadMoreBtn) {
      skuLoadMoreBtn.addEventListener("click", () => {
        visibleLimit += 8;
        renderFilteredResults();
      });
    }

    for (const qBtn of $$("[data-sku-quick-price]")) {
      qBtn.addEventListener("click", () => {
        if (skuPriceFilter) skuPriceFilter.value = qBtn.getAttribute("data-sku-quick-price") || "";
        if (skuBrandFilter) skuBrandFilter.value = "";
        if (skuSearchInput) skuSearchInput.value = "";
        resetAndRender();
      });
    }
    for (const bBtn of $$("[data-sku-quick-brand]")) {
      bBtn.addEventListener("click", () => {
        if (skuBrandFilter) skuBrandFilter.value = bBtn.getAttribute("data-sku-quick-brand") || "";
        if (skuPriceFilter) skuPriceFilter.value = "";
        if (skuSearchInput) skuSearchInput.value = "";
        resetAndRender();
      });
    }
    for (const tBtn of $$("[data-sku-quick-q]")) {
      tBtn.addEventListener("click", () => {
        if (skuSearchInput) skuSearchInput.value = tBtn.getAttribute("data-sku-quick-q") || "";
        if (skuBrandFilter) skuBrandFilter.value = "";
        if (skuPriceFilter) skuPriceFilter.value = "";
        resetAndRender();
      });
    }

    if (publishForm) {
      publishForm.addEventListener("submit", (e) => {
        if (selectedSkus.size === 0) {
          e.preventDefault();
          showToast("Hãy tìm và tick chọn ít nhất 1 mẫu máy còn hàng trước khi tạo bài.");
          if (skuSearchInput) skuSearchInput.focus();
        }
      });
    }

    /* Smart sync between Nơi đăng (GROUP/PAGE), Group/Fanpage đích & Tài khoản phụ trách */
    const targetTypeSel = $("#pub-target-type");
    const targetIdSel = $("#pub-target-id");
    const accountSel = $("#pub-account");
    const readinessHint = $("#publish-readiness-hint");
    const readinessDataEl = $("#publish-account-readiness-data");
    let readinessMap = {};
    try {
      readinessMap = readinessDataEl ? JSON.parse(readinessDataEl.textContent || "{}") : {};
    } catch (_) {
      readinessMap = {};
    }

    const updateReadinessHint = () => {
      if (!readinessHint || !targetTypeSel || !targetIdSel || !accountSel) return;
      const mode = targetTypeSel.value;
      const warnings = [];
      const accInfo = readinessMap[accountSel.value];
      const chosenTargetOpt = targetIdSel.options[targetIdSel.selectedIndex];

      if (mode === "GROUP") {
        if (chosenTargetOpt && chosenTargetOpt.getAttribute("data-allow-post") === "0") {
          warnings.push("Group này đang tắt quyền 'Đăng bài' — hãy vào Săn khách → Danh sách Group để bật lại.");
        }
        if (accInfo) {
          if (accInfo.stop_flag || accInfo.status !== "ACTIVE") {
            warnings.push(`Nick ${accInfo.name} đang tạm dừng.`);
          }
          if (accInfo.group_mode !== "AI_AUTO") {
            warnings.push(`Nick ${accInfo.name} đang ở chế độ Nháp (${accInfo.group_mode}) — cần chuyển sang 'Tự động gửi (AI_AUTO)' ở mục Tài khoản để đăng bài Group.`);
          }
          if (!accInfo.browser_running) {
            warnings.push(`Cửa sổ Chrome của ${accInfo.name} hiện chưa mở — hãy mở Chrome ở mục Tài khoản để đăng bài ngay.`);
          }
        }
      }
      if (warnings.length) {
        readinessHint.textContent = warnings.join(" ");
        readinessHint.hidden = false;
      } else {
        readinessHint.textContent = "";
        readinessHint.hidden = true;
      }
    };

    const syncPublishTargets = () => {
      if (!targetTypeSel || !targetIdSel || !accountSel) return;
      const mode = targetTypeSel.value;
      let firstVisibleTarget = null;
      for (const opt of Array.from(targetIdSel.options)) {
        const kind = opt.getAttribute("data-target-kind") || "GROUP";
        const visible = kind === mode;
        opt.hidden = !visible;
        opt.disabled = !visible;
        if (visible && !firstVisibleTarget) firstVisibleTarget = opt;
      }
      const curTargetOpt = targetIdSel.options[targetIdSel.selectedIndex];
      if (!curTargetOpt || curTargetOpt.hidden) {
        if (firstVisibleTarget) targetIdSel.value = firstVisibleTarget.value;
      }

      const wantChannel = mode === "PAGE" ? "FANPAGE" : "PERSONAL";
      let firstVisibleAcc = null;
      for (const opt of Array.from(accountSel.options)) {
        const ch = opt.getAttribute("data-acc-channel") || "PERSONAL";
        const visible = ch === wantChannel;
        opt.hidden = !visible;
        opt.disabled = !visible;
        if (visible && !firstVisibleAcc) firstVisibleAcc = opt;
      }

      const activeTargetOpt = targetIdSel.options[targetIdSel.selectedIndex];
      const assignedAcc = activeTargetOpt ? (activeTargetOpt.getAttribute("data-assigned-account") || "") : "";
      if (assignedAcc && Array.from(accountSel.options).some((o) => o.value === assignedAcc && !o.hidden)) {
        accountSel.value = assignedAcc;
      } else if (!accountSel.options[accountSel.selectedIndex] || accountSel.options[accountSel.selectedIndex].hidden) {
        if (firstVisibleAcc) accountSel.value = firstVisibleAcc.value;
      }
      updateReadinessHint();
    };

    if (targetTypeSel) targetTypeSel.addEventListener("change", syncPublishTargets);
    if (targetIdSel) targetIdSel.addEventListener("change", syncPublishTargets);
    if (accountSel) accountSel.addEventListener("change", updateReadinessHint);

    syncSelectedUi();
    syncPublishTargets();
    renderFilteredResults();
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
    const convReplyInput = $("#conv-modal-reply-input");
    const convSubmitBtn = convReplyForm ? convReplyForm.querySelector('button[type="submit"]') : null;

    let convRequestGen = 0;
    let convAbortController = null;
    let activeConvId = "";
    let lastOpenedConvId = "";

    const setConvReplyReady = (convId) => {
      const ready = Boolean(convId);
      if (convReplyForm) {
        if (ready) {
          convReplyForm.setAttribute("action", `/api/chat/${encodeURIComponent(convId)}/human-reply`);
          convReplyForm.setAttribute("data-loaded-conv-id", convId);
        } else {
          convReplyForm.setAttribute("action", "");
          convReplyForm.removeAttribute("data-loaded-conv-id");
        }
      }
      if (convSubmitBtn) {
        convSubmitBtn.disabled = !ready;
        if (!ready) convSubmitBtn.removeAttribute("aria-busy");
      }
    };

    setConvReplyReady("");

    convDialog.addEventListener("close", () => {
      convRequestGen += 1;
      activeConvId = "";
      if (convAbortController) {
        convAbortController.abort();
        convAbortController = null;
      }
      setConvReplyReady("");
    });

    if (convReplyForm) {
      convReplyForm.addEventListener("submit", (e) => {
        const loadedId = convReplyForm.getAttribute("data-loaded-conv-id") || "";
        const action = convReplyForm.getAttribute("action") || "";
        if (!loadedId || !action || loadedId !== activeConvId || (convSubmitBtn && convSubmitBtn.disabled)) {
          e.preventDefault();
          showToast("Hội thoại chưa tải thành công — chưa thể gửi tin nhắn.");
        }
      });
    }

    for (const btn of $$("[data-open-conv-modal]")) {
      btn.addEventListener("click", async () => {
        const convId = btn.getAttribute("data-open-conv-modal");
        if (!convId) return;

        convRequestGen += 1;
        const myGen = convRequestGen;
        if (convAbortController) {
          convAbortController.abort();
        }
        convAbortController = typeof AbortController === "function" ? new AbortController() : null;
        const signal = convAbortController ? convAbortController.signal : undefined;

        if (lastOpenedConvId && lastOpenedConvId !== convId && convReplyInput) {
          convReplyInput.value = "";
        }
        activeConvId = convId;
        lastOpenedConvId = convId;
        setConvReplyReady("");

        if (convTitle) convTitle.textContent = "Đang tải hội thoại...";
        if (convMeta) convMeta.textContent = "";
        if (convMsgsBox) convMsgsBox.textContent = "Đang tải tin nhắn...";
        if (typeof convDialog.showModal === "function" && !convDialog.open) {
          convDialog.showModal();
        }

        try {
          const res = await fetch(`/api/chat/${encodeURIComponent(convId)}/messages`, {
            headers: { Accept: "application/json" },
            cache: "no-store",
            signal,
          });
          if (myGen !== convRequestGen) return;

          let data = null;
          let jsonErr = false;
          try {
            data = await res.json();
          } catch (_) {
            jsonErr = true;
            data = null;
          }
          if (myGen !== convRequestGen) return;

          if (!res.ok) {
            const errDetail = data && (data.detail || data.error);
            if (convTitle) convTitle.textContent = "Không thể tải hội thoại";
            if (convMeta) convMeta.textContent = "";
            if (convMsgsBox) {
              convMsgsBox.textContent = `Lỗi tải lịch sử tin nhắn (HTTP ${res.status}${errDetail ? `: ${errDetail}` : ""}).`;
            }
            setConvReplyReady("");
            return;
          }

          if (jsonErr || !data || data.ok !== true || !data.conversation || typeof data.conversation !== "object") {
            const errDetail = (data && (data.detail || data.error)) || (jsonErr ? "JSON không hợp lệ" : "thiếu dữ liệu hội thoại");
            if (convTitle) convTitle.textContent = "Không thể tải hội thoại";
            if (convMeta) convMeta.textContent = "";
            if (convMsgsBox) {
              convMsgsBox.textContent = `Lỗi phản hồi máy chủ: ${errDetail}.`;
            }
            setConvReplyReady("");
            return;
          }

          const c = data.conversation;
          const returnedId = c.id !== undefined && c.id !== null ? String(c.id) : "";
          if (returnedId && returnedId !== convId) {
            if (convTitle) convTitle.textContent = "Không thể tải hội thoại";
            if (convMeta) convMeta.textContent = "";
            if (convMsgsBox) {
              convMsgsBox.textContent = "Dữ liệu hội thoại trả về không khớp người nhận đã chọn.";
            }
            setConvReplyReady("");
            return;
          }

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
          setConvReplyReady(convId);
        } catch (err) {
          if (myGen !== convRequestGen || (err && err.name === "AbortError")) return;
          if (convTitle) convTitle.textContent = "Không thể tải hội thoại";
          if (convMeta) convMeta.textContent = "";
          if (convMsgsBox) convMsgsBox.textContent = "Không thể tải lịch sử tin nhắn. Hãy thử lại.";
          setConvReplyReady("");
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

  /* ==================== Sale Copilot Interactive Forms (/ai-hub?tab=copilot & /inbox) ==================== */
  function syncCopyButtonsForTarget(outEl) {
    if (!outEl || !outEl.id) return;
    const isReady = outEl.getAttribute("data-draft-state") === "ready";
    const expectedSel = `#${outEl.id}`;
    for (const btn of $$("[data-copy-target]")) {
      if (btn.getAttribute("data-copy-target") === expectedSel) {
        btn.disabled = !isReady;
      }
    }
  }

  const copilotRoot = $("#copilot-root");
  if (copilotRoot) {
    const csrfVal = copilotRoot.getAttribute("data-csrf") || "";
    const wireCopilot = (formId, endpoint, outId) => {
      const form = $(formId);
      const out = $(outId);
      if (!form || !out) return;
      const submitBtn = form.querySelector('button[type="submit"]');
      if (!out.hasAttribute("data-draft-state")) {
        out.setAttribute("data-draft-state", "idle");
      }
      syncCopyButtonsForTarget(out);

      let copilotReqGen = 0;
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (submitBtn && submitBtn.disabled) return;
        copilotReqGen += 1;
        const myGen = copilotReqGen;
        if (submitBtn) {
          submitBtn.disabled = true;
          submitBtn.setAttribute("aria-busy", "true");
        }
        out.setAttribute("data-draft-state", "loading");
        out.removeAttribute("data-draft-text");
        out.textContent = "Đang tính toán từ dữ liệu kho...";
        syncCopyButtonsForTarget(out);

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
          if (myGen !== copilotReqGen) return;
          if (!res.ok) {
            const errDetail = (data && (data.detail || data.error)) || `HTTP ${res.status}`;
            out.setAttribute("data-draft-state", "error");
            out.removeAttribute("data-draft-text");
            out.textContent = `Lỗi hệ thống (${res.status}): ${errDetail}`;
          } else if (data && data.ok === true && typeof data.copy_text === "string" && data.copy_text.trim()) {
            const draftText = data.copy_text.trim();
            out.setAttribute("data-draft-state", "ready");
            out.setAttribute("data-draft-text", draftText);
            out.textContent = draftText;
          } else {
            out.setAttribute("data-draft-state", "error");
            out.removeAttribute("data-draft-text");
            out.textContent = `Lỗi dữ liệu: ${(data && (data.error || data.detail)) || "Không hợp lệ"}`;
          }
          syncCopyButtonsForTarget(out);
        } catch (_) {
          if (myGen !== copilotReqGen) return;
          out.setAttribute("data-draft-state", "error");
          out.removeAttribute("data-draft-text");
          out.textContent = "Không thể kết nối tới Copilot API. Vui lòng thử lại.";
          syncCopyButtonsForTarget(out);
        } finally {
          if (myGen === copilotReqGen && submitBtn) {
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
      return false;
    }
    if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
      showToast("Trình duyệt không hỗ trợ Clipboard API — hãy bôi đen nội dung nháp và sao chép thủ công (Ctrl+C).");
      return false;
    }
    try {
      await navigator.clipboard.writeText(clean);
      showToast("Đã sao chép bản nháp — dán vào Inbox để kiểm tra trước khi gửi (KHÔNG tự động gửi).");
      return true;
    } catch (_) {
      showToast("Không thể truy cập clipboard — hãy bôi đen nội dung nháp và sao chép thủ công (Ctrl+C).");
      return false;
    }
  }

  for (const btn of $$("[data-copy-target]")) {
    btn.addEventListener("click", () => {
      const sel = btn.getAttribute("data-copy-target");
      const targetEl = sel ? $(sel) : null;
      if (!targetEl) {
        showToast("Chưa có nội dung nháp để sao chép.");
        return;
      }
      const state = targetEl.getAttribute("data-draft-state");
      if (state !== "ready") {
        if (state === "loading") {
          showToast("Đang tải bản nháp — vui lòng đợi kết quả xong trước khi sao chép.");
        } else if (state === "error") {
          showToast("Không thể sao chép vì kết quả đang lỗi — hãy tạo nháp lại.");
        } else {
          showToast("Chưa có bản nháp hợp lệ để sao chép — hãy tạo kết quả thành công trước.");
        }
        return;
      }
      const draft = targetEl.getAttribute("data-draft-text") || targetEl.textContent || "";
      copyDraftToClipboard(draft);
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
    form.addEventListener("submit", (e) => {
      if (e.defaultPrevented) return;
      const btn = form.querySelector('button[type="submit"]');
      if (btn && !btn.disabled) {
        btn.disabled = true;
        btn.setAttribute("aria-busy", "true");
      }
    });
  }
})();

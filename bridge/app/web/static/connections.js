/*
 * CitiLap Connections Hub Client Logic (Meta OAuth Popup, Meta Ads Insights, Zalo QR Login Modal).
 * Uses safe DOM node creation (createElement / textContent) — zero raw innerHTML XSS surface.
 */
(function () {
  "use strict";

  function getCsrfToken() {
    var el = document.getElementById("connections-root");
    return el ? (el.getAttribute("data-csrf") || "") : "";
  }

  function setupCopyButtons() {
    document.querySelectorAll("[data-copy-text]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var text = btn.getAttribute("data-copy-text") || "";
        if (!text || !navigator.clipboard) return;
        navigator.clipboard.writeText(text).then(function () {
          var orig = btn.textContent;
          btn.textContent = "Đã chép";
          setTimeout(function () { btn.textContent = orig; }, 1400);
        });
      });
    });
  }

  /* ==================== Meta Facebook Login OAuth ==================== */
  function setupMetaOAuth() {
    var startBtn = document.getElementById("meta-oauth-start-btn");
    if (!startBtn) return;

    var appIdEl = document.getElementById("meta-oauth-app-id");
    var appSecretEl = document.getElementById("meta-oauth-app-secret");
    var insightsEl = document.getElementById("meta-oauth-insights");
    var statusEl = document.getElementById("meta-oauth-status");
    var pickerBox = document.getElementById("meta-oauth-pages-box");
    var pagesList = document.getElementById("meta-oauth-pages-list");
    var finishBtn = document.getElementById("meta-oauth-finish-btn");
    var commentModeEl = document.getElementById("meta-oauth-comment-mode");

    var currentState = "";
    var pollTimer = null;

    function stopPoll() {
      if (pollTimer) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    }

    function renderPages(pages) {
      if (!pagesList || !pickerBox) return;
      pagesList.replaceChildren();
      (pages || []).forEach(function (p) {
        var lbl = document.createElement("label");
        lbl.style.display = "flex";
        lbl.style.alignItems = "center";
        lbl.style.gap = "8px";
        lbl.style.padding = "6px 8px";
        var cb = document.createElement("input");
        cb.type = "checkbox";
        cb.value = String(p.id || "");
        cb.checked = true;
        var span = document.createElement("span");
        span.textContent = (p.name || p.id) + " (ID: " + p.id + ")";
        lbl.appendChild(cb);
        lbl.appendChild(span);
        pagesList.appendChild(lbl);
      });
      pickerBox.hidden = false;
    }

    startBtn.addEventListener("click", function () {
      stopPoll();
      if (pickerBox) pickerBox.hidden = true;
      if (statusEl) statusEl.textContent = "Đang kiểm tra App ID / App Secret với Meta...";
      startBtn.disabled = true;

      fetch("/api/connections/meta/oauth/start", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Accept": "application/json",
          "X-CSRF-Token": getCsrfToken()
        },
        body: JSON.stringify({
          app_id: appIdEl ? appIdEl.value.trim() : "",
          app_secret: appSecretEl ? appSecretEl.value.trim() : "",
          include_insights: !!(insightsEl && insightsEl.checked),
          include_ads: false
        })
      })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (!data.ok) {
            if (statusEl) statusEl.textContent = "Lỗi: " + (data.error || "Không khởi tạo được OAuth");
            return;
          }
          currentState = data.state;
          if (statusEl) statusEl.textContent = "Đã mở cửa sổ Đăng nhập Facebook — hãy tick Fanpage và đồng ý quyền...";
          window.open(data.url, "citilap_meta_oauth", "width=620,height=720");

          pollTimer = setInterval(function () {
            fetch("/api/connections/meta/oauth/result?state=" + encodeURIComponent(currentState), {
              headers: { Accept: "application/json" }
            })
              .then(function (r) { return r.json(); })
              .then(function (res) {
                if (res.status === "ready") {
                  stopPoll();
                  if (statusEl) statusEl.textContent = "Đăng nhập thành công! Chọn các Fanpage cần nối bên dưới:";
                  renderPages(res.pages || []);
                } else if (res.status === "error" || res.status === "expired") {
                  stopPoll();
                  if (statusEl) statusEl.textContent = "Lỗi: " + (res.error || "Phiên đã hết hạn");
                }
              })
              .catch(function () {});
          }, 2000);
        })
        .catch(function (err) {
          if (statusEl) statusEl.textContent = "Lỗi kết nối: " + err.message;
        })
        .finally(function () {
          startBtn.disabled = false;
        });
    });

    if (finishBtn) {
      finishBtn.addEventListener("click", function () {
        if (!currentState || !pagesList) return;
        var selected = [];
        pagesList.querySelectorAll('input[type="checkbox"]:checked').forEach(function (cb) {
          selected.push(cb.value);
        });
        if (!selected.length) {
          if (statusEl) statusEl.textContent = "Hãy tick ít nhất 1 Fanpage.";
          return;
        }
        finishBtn.disabled = true;
        if (statusEl) statusEl.textContent = "Đang lấy Page token vĩnh viễn và đăng ký Webhook...";
        fetch("/api/connections/meta/oauth/finish", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-CSRF-Token": getCsrfToken()
          },
          body: JSON.stringify({
            state: currentState,
            page_ids: selected,
            comment_mode: commentModeEl ? commentModeEl.value : "inbox_only"
          })
        })
          .then(function (r) { return r.json(); })
          .then(function (res) {
            if (res.ok) {
              window.location.href = "/connections?tab=meta&msg=" + encodeURIComponent("Đã kết nối Fanpage qua Facebook OAuth!") + "&kind=ok";
            } else {
              if (statusEl) statusEl.textContent = "Một số Fanpage không kết nối được, hãy kiểm tra quyền.";
            }
          })
          .catch(function (err) {
            if (statusEl) statusEl.textContent = "Lỗi: " + err.message;
          })
          .finally(function () {
            finishBtn.disabled = false;
          });
      });
    }
  }

  /* ==================== Meta Ads Insights Loader ==================== */
  function setupMetaAdsLoader() {
    var loadBtn = document.getElementById("ads-load-insights-btn");
    var presetEl = document.getElementById("ads-date-preset");
    var outputBox = document.getElementById("ads-insights-output");
    if (!loadBtn || !outputBox) return;

    loadBtn.addEventListener("click", function () {
      var preset = presetEl ? presetEl.value : "last_7d";
      outputBox.textContent = "Đang đọc số liệu Meta Ads (Chỉ đọc)...";
      fetch("/api/connections/ads/insights?date_preset=" + encodeURIComponent(preset), {
        headers: { Accept: "application/json" }
      })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          outputBox.textContent = JSON.stringify(data, null, 2);
        })
        .catch(function (err) {
          outputBox.textContent = "Lỗi: " + err.message;
        });
    });
  }

  /* ==================== Zalo Agent MCP QR Modal ==================== */
  function setupZaloQrModal() {
    var startBtn = document.getElementById("zalo-qr-start-btn");
    var dialog = document.getElementById("zalo-qr-dialog");
    var labelInput = document.getElementById("zalo-qr-label");
    var qrImg = document.getElementById("zalo-qr-image");
    var qrStatus = document.getElementById("zalo-qr-status");
    var cancelBtn = document.getElementById("zalo-qr-cancel-btn");
    if (!startBtn || !dialog) return;

    var activeSid = "";
    var pollTimer = null;

    function stopPoll() {
      if (pollTimer) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    }

    function cancelSession() {
      stopPoll();
      if (!activeSid) return;
      var sidToCancel = activeSid;
      activeSid = "";
      fetch("/api/connections/zalo/qr/" + encodeURIComponent(sidToCancel) + "/cancel", {
        method: "POST",
        headers: { "Accept": "application/json", "X-CSRF-Token": getCsrfToken() }
      }).catch(function () {});
    }

    dialog.addEventListener("close", function () {
      dialog.returnValue = "";
      cancelSession();
    });

    if (cancelBtn) {
      cancelBtn.addEventListener("click", function () {
        cancelSession();
        dialog.close();
      });
    }

    startBtn.addEventListener("click", function () {
      cancelSession();
      if (qrImg) {
        qrImg.hidden = true;
        qrImg.removeAttribute("src");
      }
      if (qrStatus) qrStatus.textContent = "Đang khởi chạy tiến trình javis-zalo (Node.js) để lấy mã QR...";
      dialog.showModal();

      fetch("/api/connections/zalo/qr/start", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Accept": "application/json",
          "X-CSRF-Token": getCsrfToken()
        },
        body: JSON.stringify({ label: labelInput ? labelInput.value.trim() : "" })
      })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (!data.ok) {
            if (qrStatus) qrStatus.textContent = "Lỗi: " + (data.error || "Không khởi chạy được javis-zalo");
            return;
          }
          activeSid = data.sid;
          pollTimer = setInterval(function () {
            if (!activeSid) return;
            fetch("/api/connections/zalo/qr/" + encodeURIComponent(activeSid), {
              headers: { Accept: "application/json" }
            })
              .then(function (r) { return r.json(); })
              .then(function (st) {
                if (st.state === "qr" && st.qr && qrImg) {
                  qrImg.src = st.qr;
                  qrImg.hidden = false;
                  if (qrStatus) qrStatus.textContent = "Mở app Zalo trên điện thoại → Quét mã QR này để kết nối.";
                } else if (st.state === "done") {
                  stopPoll();
                  activeSid = "";
                  if (qrStatus) qrStatus.textContent = "Đăng nhập Zalo thành công (" + (st.label || "Zalo") + ")!";
                  setTimeout(function () {
                    window.location.href = "/connections?tab=zalo&msg=" + encodeURIComponent("Đã kết nối tài khoản Zalo '" + (st.label || "Zalo") + "'!") + "&kind=ok";
                  }, 700);
                } else if (st.state === "error") {
                  stopPoll();
                  activeSid = "";
                  if (qrStatus) qrStatus.textContent = "Lỗi: " + (st.error || "Đăng nhập thất bại");
                }
              })
              .catch(function () {});
          }, 1500);
        })
        .catch(function (err) {
          if (qrStatus) qrStatus.textContent = "Lỗi kết nối: " + err.message;
        });
    });
  }

  /* ==================== Pancake Hội thoại (Discover, Preview, Toggle Secret, Confirm) ==================== */
  function setupSecretToggles() {
    document.querySelectorAll("[data-toggle-secret]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var targetId = btn.getAttribute("data-toggle-secret") || "";
        var input = targetId ? document.getElementById(targetId) : null;
        if (!input) return;
        var isHidden = input.type === "password";
        input.type = isHidden ? "text" : "password";
        btn.setAttribute("aria-pressed", isHidden ? "true" : "false");
        btn.textContent = isHidden ? "Ẩn token" : "Hiện token";
      });
    });
  }

  function setupConfirmForms() {
    document.querySelectorAll("form[data-confirm-message]").forEach(function (form) {
      form.addEventListener("submit", function (ev) {
        var msg = form.getAttribute("data-confirm-message") || "Xác nhận thao tác?";
        if (!window.confirm(msg)) {
          ev.preventDefault();
        }
      });
    });
  }

  function setupPancakeTools() {
    var discoverBtn = document.getElementById("pancake-discover-btn");
    var discoverInput = document.getElementById("pancake-discover-token");
    var discoverStatus = document.getElementById("pancake-discover-status");
    var discoverList = document.getElementById("pancake-discover-list");
    var pageIdField = document.getElementById("pk-page-id");
    var labelField = document.getElementById("pk-label");
    var userTokField = document.getElementById("pk-user-token");

    if (discoverBtn && discoverInput) {
      discoverBtn.addEventListener("click", function () {
        var tok = discoverInput.value.trim();
        if (!tok) {
          if (discoverStatus) discoverStatus.textContent = "Hãy dán Pancake User Access Token trước.";
          return;
        }
        discoverBtn.disabled = true;
        if (discoverStatus) discoverStatus.textContent = "Đang gọi pages.fm để lấy danh sách Trang...";
        if (discoverList) {
          discoverList.replaceChildren();
          discoverList.hidden = true;
        }
        fetch("/api/connections/pancake/discover", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-CSRF-Token": getCsrfToken()
          },
          body: JSON.stringify({ user_access_token: tok })
        })
          .then(function (r) { return r.json(); })
          .then(function (data) {
            if (!data.ok) {
              if (discoverStatus) discoverStatus.textContent = "Lỗi: " + (data.error || "Không quét được trang Pancake");
              return;
            }
            var pages = data.pages || [];
            if (!pages.length) {
              if (discoverStatus) discoverStatus.textContent = "Không tìm thấy trang nào thuộc tài khoản Pancake này.";
              return;
            }
            if (discoverStatus) discoverStatus.textContent = "Tìm thấy " + pages.length + " trang. Bấm 'Chọn' để điền nhanh xuống form kết nối:";
            if (discoverList) {
              pages.forEach(function (p) {
                var row = document.createElement("div");
                row.style.display = "flex";
                row.style.alignItems = "center";
                row.style.justifyContent = "space-between";
                row.style.gap = "10px";
                row.style.padding = "8px 10px";
                row.style.border = "1px solid var(--border)";
                row.style.borderRadius = "8px";

                var info = document.createElement("span");
                info.textContent = (p.name || p.id) + " (ID: " + p.id + " · " + (p.platform || "facebook") + ")";

                var pickBtn = document.createElement("button");
                pickBtn.type = "button";
                pickBtn.className = "btn btn-sm btn-primary";
                pickBtn.textContent = "Chọn trang này";
                pickBtn.addEventListener("click", function () {
                  if (pageIdField) pageIdField.value = String(p.id || "");
                  if (labelField) labelField.value = String(p.name || "");
                  if (userTokField) userTokField.value = tok;
                  if (pageIdField) pageIdField.focus();
                });

                row.appendChild(info);
                row.appendChild(pickBtn);
                discoverList.appendChild(row);
              });
              discoverList.hidden = false;
            }
          })
          .catch(function (err) {
            if (discoverStatus) discoverStatus.textContent = "Lỗi kết nối: " + err.message;
          })
          .finally(function () {
            discoverBtn.disabled = false;
          });
      });
    }

    var previewPanel = document.getElementById("pancake-preview-panel");
    var previewTitle = document.getElementById("pancake-preview-title");
    var previewStatus = document.getElementById("pancake-preview-status");
    var previewList = document.getElementById("pancake-preview-list");

    document.querySelectorAll("[data-pancake-preview]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var connId = btn.getAttribute("data-pancake-preview") || "";
        if (!connId || !previewPanel || !previewList) return;
        previewPanel.hidden = false;
        previewList.replaceChildren();
        if (previewStatus) previewStatus.textContent = "Đang tải hội thoại mới từ Pancake...";
        fetch("/api/connections/pancake/" + encodeURIComponent(connId) + "/conversations?limit=15", {
          headers: { Accept: "application/json" }
        })
          .then(function (r) { return r.json(); })
          .then(function (data) {
            if (!data.ok) {
              if (previewStatus) previewStatus.textContent = "Lỗi: " + (data.error || "Không đọc được hội thoại");
              return;
            }
            if (previewTitle) previewTitle.textContent = "Hội thoại mới — " + (data.label || data.page_id || "");
            var convs = data.conversations || [];
            if (previewStatus) previewStatus.textContent = "Đã tải " + convs.length + " hội thoại (bấm 'Điền ID' để trả lời nhanh)";
            if (!convs.length) {
              var empty = document.createElement("p");
              empty.style.color = "var(--muted)";
              empty.textContent = "Chưa có hội thoại nào.";
              previewList.appendChild(empty);
              return;
            }
            convs.forEach(function (c) {
              var card = document.createElement("div");
              card.style.padding = "8px 10px";
              card.style.border = "1px solid var(--border)";
              card.style.borderRadius = "8px";
              card.style.display = "flex";
              card.style.justifyContent = "space-between";
              card.style.alignItems = "center";
              card.style.gap = "10px";

              var left = document.createElement("div");
              var title = document.createElement("div");
              var strong = document.createElement("strong");
              strong.textContent = c.customer_name || "Khách Pancake";
              title.appendChild(strong);
              var meta = document.createElement("small");
              meta.style.color = "var(--muted)";
              meta.style.marginLeft = "8px";
              meta.textContent = "ID: " + c.id + (c.unread_count ? " · Chưa đọc: " + c.unread_count : "");
              title.appendChild(meta);

              var snip = document.createElement("div");
              snip.style.fontSize = "12.5px";
              snip.style.color = "var(--muted)";
              snip.textContent = c.snippet || "(Không có trích đoạn)";

              left.appendChild(title);
              left.appendChild(snip);

              var fillBtn = document.createElement("button");
              fillBtn.type = "button";
              fillBtn.className = "btn btn-sm";
              fillBtn.textContent = "Điền ID";
              fillBtn.addEventListener("click", function () {
                var cidInput = document.getElementById("pk-cid-" + connId);
                if (cidInput) {
                  cidInput.value = String(c.id || "");
                  cidInput.focus();
                }
              });

              card.appendChild(left);
              card.appendChild(fillBtn);
              previewList.appendChild(card);
            });
          })
          .catch(function (err) {
            if (previewStatus) previewStatus.textContent = "Lỗi: " + err.message;
          });
      });
    });
  }

  /* ==================== Zalo OA & TikTok 1-Click OAuth ==================== */
  function setupSimpleOAuthButton(opts) {
    var btn = document.getElementById(opts.buttonId);
    if (!btn) return;
    var statusEl = document.getElementById(opts.statusId);
    btn.addEventListener("click", function () {
      var payload = {};
      opts.fields.forEach(function (f) {
        var el = document.getElementById(f.inputId);
        payload[f.param] = el ? el.value.trim() : "";
      });
      if (statusEl) statusEl.textContent = "Đang khởi tạo OAuth 1-chạm...";
      btn.disabled = true;
      fetch(opts.startUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Accept": "application/json",
          "X-CSRF-Token": getCsrfToken()
        },
        body: JSON.stringify(payload)
      })
        .then(function (r) { return r.json(); })
        .then(function (data) {
          if (!data.ok || !data.url) {
            if (statusEl) statusEl.textContent = "Lỗi: " + (data.error || "Không mở được OAuth");
            return;
          }
          if (statusEl) statusEl.textContent = "Đã mở cửa sổ cấp quyền — hãy xác nhận để hoàn tất...";
          window.open(data.url, opts.windowName, "width=620,height=720");
        })
        .catch(function (err) {
          if (statusEl) statusEl.textContent = "Lỗi kết nối: " + err.message;
        })
        .finally(function () {
          btn.disabled = false;
        });
    });
  }

  function initAll() {
    setupCopyButtons();
    setupSecretToggles();
    setupConfirmForms();
    setupMetaOAuth();
    setupMetaAdsLoader();
    setupZaloQrModal();
    setupPancakeTools();
    setupSimpleOAuthButton({
      buttonId: "zalo-oa-oauth-start-btn",
      statusId: "zalo-oa-oauth-status",
      startUrl: "/api/connections/zalo-oa/oauth/start",
      windowName: "citilap_zalo_oa_oauth",
      fields: [
        { inputId: "zalo-oa-app-id", param: "app_id" },
        { inputId: "zalo-oa-app-secret", param: "app_secret" }
      ]
    });
    setupSimpleOAuthButton({
      buttonId: "tiktok-oauth-start-btn",
      statusId: "tiktok-oauth-status",
      startUrl: "/api/connections/tiktok/oauth/start",
      windowName: "citilap_tiktok_oauth",
      fields: [
        { inputId: "tiktok-client-key", param: "client_key" },
        { inputId: "tiktok-client-secret", param: "client_secret" }
      ]
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }
})();

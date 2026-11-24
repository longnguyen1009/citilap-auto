/*
 * CitiLap Second Brain Knowledge Graph & Inline Note Editor
 * Adapted from Javis OS dashboard/graph.js (MIT License, Copyright (c) 2026 Nguyen Minh Quy).
 */
(function () {
  "use strict";

  var CAT_COLORS = [
    "#8b93ff", "#3fdc9a", "#f0a24a", "#ff7a9c", "#4aa8ff", "#b98cff",
    "#f0c853", "#5ad1c4", "#e07ad1", "#7ed957", "#ff9f6b", "#9fb0cf"
  ];

  var glowCache = Object.create(null);

  function hexAlpha(hex, alpha) {
    var m = String(hex || "#8b93ff").replace("#", "");
    var r = parseInt(m.substring(0, 2), 16) || 139;
    var g = parseInt(m.substring(2, 4), 16) || 147;
    var b = parseInt(m.substring(4, 6), 16) || 255;
    return "rgba(" + r + "," + g + "," + b + "," + alpha + ")";
  }

  function getGlowSprite(color) {
    if (glowCache[color]) return glowCache[color];
    var size = 64;
    var cv = document.createElement("canvas");
    cv.width = size;
    cv.height = size;
    var ctx = cv.getContext("2d");
    var grad = ctx.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
    grad.addColorStop(0, "rgba(255,255,255,0.95)");
    grad.addColorStop(0.28, hexAlpha(color, 0.88));
    grad.addColorStop(0.62, hexAlpha(color, 0.28));
    grad.addColorStop(1, hexAlpha(color, 0));
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, size, size);
    glowCache[color] = cv;
    return cv;
  }

  function categoryOfNode(node) {
    var segs = String(node.path || "").split("/");
    var cat = segs.length >= 2 ? segs[segs.length - 2] : "root";
    return cat.replace(/^\d+\s*[-_.]\s*/, "").trim().toLowerCase() || "root";
  }

  function setupClosedByFallback() {
    if ("closedBy" in HTMLDialogElement.prototype) return;
    function isOutside(e, dialog) {
      var rect = dialog.getBoundingClientRect();
      return e.clientX < rect.left || e.clientX > rect.right || e.clientY < rect.top || e.clientY > rect.bottom;
    }
    document.querySelectorAll('dialog[closedby="any"]').forEach(function (dialog) {
      var pressedOutside = false;
      dialog.addEventListener("pointerdown", function (e) {
        pressedOutside = isOutside(e, dialog);
      });
      dialog.addEventListener("pointerup", function (e) {
        if (pressedOutside && isOutside(e, dialog)) dialog.close();
      });
    });
  }

  function initBrainGraph() {
    setupClosedByFallback();

    var stage = document.getElementById("brain-graph-stage");
    if (!stage) return;

    var brainName = stage.getAttribute("data-brain") || "";
    var csrfToken = stage.getAttribute("data-csrf") || "";
    var statsEl = document.getElementById("brain-graph-stats");
    var catBar = document.getElementById("brain-graph-categories");
    var fitBtn = document.getElementById("brain-graph-fit");
    var timelapseBtn = document.getElementById("brain-graph-timelapse");
    var orphansToggle = document.getElementById("brain-graph-orphans");

    var noteDialog = document.getElementById("brain-note-dialog");
    var noteTitleEl = document.getElementById("brain-note-dialog-title");
    var notePathEl = document.getElementById("brain-note-path");
    var noteTextarea = document.getElementById("brain-note-content");
    var noteSaveBtn = document.getElementById("brain-note-save-btn");
    var noteStatusEl = document.getElementById("brain-note-status");
    var noteOpenFullLink = document.getElementById("brain-note-open-full");

    if (noteDialog) {
      noteDialog.addEventListener("close", function () {
        noteDialog.returnValue = "";
      });
    }

    if (typeof window.ForceGraph !== "function") {
      if (statsEl) statsEl.textContent = "Không tải được thư viện ForceGraph nội bộ.";
      return;
    }

    var state = {
      allNodes: [],
      allLinks: [],
      hoverId: null,
      neighbors: new Set(),
      catFilter: null,
      catMap: Object.create(null),
      timelapseTimer: null,
      currentPath: ""
    };

    var fg = window.ForceGraph()(stage)
      .backgroundColor("#0d1117")
      .width(stage.clientWidth || 720)
      .height(stage.clientHeight || 480)
      .nodeRelSize(4)
      .cooldownTicks(180)
      .d3VelocityDecay(0.32)
      .linkColor(function (link) {
        var sid = typeof link.source === "object" ? link.source.id : link.source;
        var tid = typeof link.target === "object" ? link.target.id : link.target;
        if (state.hoverId) {
          return (sid === state.hoverId || tid === state.hoverId)
            ? "rgba(175, 155, 255, 0.55)"
            : "rgba(140, 140, 200, 0.03)";
        }
        if (state.catFilter) {
          var sNode = typeof link.source === "object" ? link.source : null;
          var tNode = typeof link.target === "object" ? link.target : null;
          if (sNode && tNode && (sNode.__cat === state.catFilter || tNode.__cat === state.catFilter)) {
            return "rgba(175, 155, 255, 0.35)";
          }
          return "rgba(140, 140, 200, 0.02)";
        }
        return "rgba(150, 140, 220, 0.14)";
      })
      .linkWidth(function (link) {
        if (!state.hoverId) return 0.9;
        var sid = typeof link.source === "object" ? link.source.id : link.source;
        var tid = typeof link.target === "object" ? link.target.id : link.target;
        return (sid === state.hoverId || tid === state.hoverId) ? 1.8 : 0.4;
      })
      .nodeCanvasObject(function (node, ctx, globalScale) {
        var r = node.__r || 5;
        var color = node.__c || "#8b93ff";
        var isHover = state.hoverId === node.id;
        var isNeighbor = state.hoverId && state.neighbors.has(node.id);
        var dim = false;
        if (state.hoverId && !isHover && !isNeighbor) dim = true;
        if (state.catFilter && node.__cat !== state.catFilter) dim = true;

        ctx.save();
        ctx.globalAlpha = dim ? 0.14 : 1.0;

        var sprite = getGlowSprite(color);
        var glowSize = r * (isHover ? 5.2 : 3.6);
        ctx.drawImage(sprite, node.x - glowSize / 2, node.y - glowSize / 2, glowSize, glowSize);

        ctx.beginPath();
        ctx.arc(node.x, node.y, isHover ? r * 1.25 : r, 0, Math.PI * 2, false);
        ctx.fillStyle = isHover ? "#ffffff" : color;
        ctx.fill();

        if (isHover || isNeighbor || node.__hub || globalScale >= 1.65) {
          var label = String(node.label || node.id || "");
          var fontSize = Math.max(9, Math.min(14, 12 / Math.sqrt(globalScale)));
          ctx.font = "500 " + fontSize + "px system-ui, -apple-system, sans-serif";
          ctx.textAlign = "center";
          ctx.textBaseline = "top";
          ctx.fillStyle = "rgba(4, 6, 12, 0.85)";
          ctx.fillText(label, node.x + 1, node.y + r + 4);
          ctx.fillStyle = "rgba(235, 238, 248, 0.96)";
          ctx.fillText(label, node.x, node.y + r + 3);
        }
        ctx.restore();
      })
      .nodePointerAreaPaint(function (node, color, ctx) {
        var r = Math.max(8, (node.__r || 5) + 4);
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(node.x, node.y, r, 0, Math.PI * 2, false);
        ctx.fill();
      })
      .onNodeHover(function (node) {
        stage.style.cursor = node ? "pointer" : "grab";
        state.hoverId = node ? node.id : null;
        state.neighbors.clear();
        if (node) {
          state.allLinks.forEach(function (l) {
            var s = typeof l.source === "object" ? l.source.id : l.source;
            var t = typeof l.target === "object" ? l.target.id : l.target;
            if (s === node.id) state.neighbors.add(t);
            if (t === node.id) state.neighbors.add(s);
          });
        }
      })
      .onNodeClick(function (node) {
        if (node && node.path) {
          openNoteDialog(node.path, node.label || node.path);
        }
      });

    function prepNodes(nodes) {
      var catIdx = Object.create(null);
      var nextIdx = 0;
      var sortedByLinks = nodes.slice().sort(function (a, b) {
        return (b.links || 0) - (a.links || 0);
      });
      var hubs = new Set(sortedByLinks.slice(0, 5).map(function (n) { return n.id; }));
      nodes.forEach(function (n) {
        var cat = categoryOfNode(n);
        if (!(cat in catIdx)) {
          catIdx[cat] = nextIdx++;
        }
        n.__cat = cat;
        n.__c = CAT_COLORS[catIdx[cat] % CAT_COLORS.length];
        n.__r = 3.5 + Math.sqrt(Math.min(40, n.links || 0)) * 1.9;
        n.__hub = hubs.has(n.id);
      });
      state.catMap = catIdx;
    }

    function renderCategoryPills(categories) {
      if (!catBar) return;
      catBar.replaceChildren();
      var allBtn = document.createElement("button");
      allBtn.type = "button";
      allBtn.className = "brain-cat-pill" + (state.catFilter === null ? " is-active" : "");
      allBtn.textContent = "Tất cả";
      allBtn.addEventListener("click", function () {
        state.catFilter = null;
        renderCategoryPills(categories);
      });
      catBar.appendChild(allBtn);

      (categories || []).forEach(function (c) {
        var key = String(c.name || "").toLowerCase();
        var idx = key in state.catMap ? state.catMap[key] : 0;
        var color = CAT_COLORS[idx % CAT_COLORS.length];
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "brain-cat-pill" + (state.catFilter === key ? " is-active" : "");
        var dot = document.createElement("span");
        dot.className = "brain-cat-dot";
        dot.style.background = color;
        btn.appendChild(dot);
        btn.appendChild(document.createTextNode(c.name + " (" + c.count + ")"));
        btn.addEventListener("click", function () {
          state.catFilter = state.catFilter === key ? null : key;
          renderCategoryPills(categories);
        });
        catBar.appendChild(btn);
      });
    }

    function stopTimelapse() {
      if (state.timelapseTimer) {
        clearInterval(state.timelapseTimer);
        state.timelapseTimer = null;
      }
      if (timelapseBtn) timelapseBtn.textContent = "Timelapse";
    }

    function loadGraph() {
      stopTimelapse();
      var includeOrphans = orphansToggle && !orphansToggle.checked ? 0 : 1;
      var url = "/api/brain/graph?brain=" + encodeURIComponent(brainName) + "&orphans=" + includeOrphans;
      if (statsEl) statsEl.textContent = "Đang tải đồ thị tri thức...";
      fetch(url, { headers: { Accept: "application/json" } })
        .then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          return r.json();
        })
        .then(function (data) {
          var nodes = data.nodes || [];
          var edges = data.edges || [];
          prepNodes(nodes);
          state.allNodes = nodes;
          state.allLinks = edges;
          fg.graphData({ nodes: nodes, links: edges });
          renderCategoryPills(data.categories || []);
          if (statsEl) {
            var st = data.stats || {};
            statsEl.textContent =
              (st.total_notes || nodes.length) + " ghi chú · " +
              (st.total_links || edges.length) + " liên kết [[wikilink]] · " +
              (st.orphans || 0) + " note độc lập";
          }
          setTimeout(function () {
            fg.zoomToFit(450, 48);
          }, 500);
        })
        .catch(function (err) {
          if (statsEl) statsEl.textContent = "Lỗi tải đồ thị: " + err.message;
        });
    }

    function openNoteDialog(relPath, label) {
      if (!noteDialog || !noteTextarea) return;
      state.currentPath = relPath;
      if (noteTitleEl) noteTitleEl.textContent = label || relPath;
      if (notePathEl) notePathEl.textContent = relPath;
      if (noteStatusEl) noteStatusEl.textContent = "Đang đọc ghi chú...";
      if (noteOpenFullLink) {
        noteOpenFullLink.href = "/brain?brain=" + encodeURIComponent(brainName) + "&tab=files&file=" + encodeURIComponent(relPath);
      }
      noteTextarea.value = "";
      noteDialog.showModal();

      fetch("/api/brain/file?brain=" + encodeURIComponent(brainName) + "&path=" + encodeURIComponent(relPath), {
        headers: { Accept: "application/json" }
      })
        .then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          return r.json();
        })
        .then(function (data) {
          noteTextarea.value = data.content || "";
          if (noteStatusEl) noteStatusEl.textContent = "Sẵn sàng chỉnh sửa (hỗ trợ [[wikilink]])";
        })
        .catch(function (err) {
          if (noteStatusEl) noteStatusEl.textContent = "Lỗi đọc file: " + err.message;
        });
    }

    if (noteSaveBtn && noteTextarea) {
      noteSaveBtn.addEventListener("click", function () {
        if (!state.currentPath) return;
        noteSaveBtn.disabled = true;
        if (noteStatusEl) noteStatusEl.textContent = "Đang lưu...";
        fetch("/api/brain/file/json", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-CSRF-Token": csrfToken
          },
          body: JSON.stringify({
            brain: brainName,
            path: state.currentPath,
            content: noteTextarea.value
          })
        })
          .then(function (r) {
            if (!r.ok) throw new Error("HTTP " + r.status);
            return r.json();
          })
          .then(function () {
            if (noteStatusEl) noteStatusEl.textContent = "Đã lưu thành công!";
            loadGraph();
          })
          .catch(function (err) {
            if (noteStatusEl) noteStatusEl.textContent = "Lỗi lưu: " + err.message;
          })
          .finally(function () {
            noteSaveBtn.disabled = false;
          });
      });
    }

    if (fitBtn) {
      fitBtn.addEventListener("click", function () {
        fg.zoomToFit(400, 48);
      });
    }

    if (orphansToggle) {
      orphansToggle.addEventListener("change", loadGraph);
    }

    if (timelapseBtn) {
      timelapseBtn.addEventListener("click", function () {
        if (state.timelapseTimer) {
          stopTimelapse();
          fg.graphData({ nodes: state.allNodes, links: state.allLinks });
          return;
        }
        var ordered = state.allNodes.slice().sort(function (a, b) {
          return (a.t || 0) - (b.t || 0);
        });
        if (!ordered.length) return;
        var shown = [];
        var shownIds = new Set();
        var cursor = 0;
        timelapseBtn.textContent = "Dừng Timelapse";
        fg.graphData({ nodes: [], links: [] });
        state.timelapseTimer = setInterval(function () {
          if (cursor >= ordered.length) {
            stopTimelapse();
            return;
          }
          var nextNode = ordered[cursor++];
          shown.push(nextNode);
          shownIds.add(nextNode.id);
          var visibleLinks = state.allLinks.filter(function (l) {
            var s = typeof l.source === "object" ? l.source.id : l.source;
            var t = typeof l.target === "object" ? l.target.id : l.target;
            return shownIds.has(s) && shownIds.has(t);
          });
          fg.graphData({ nodes: shown.slice(), links: visibleLinks });
        }, 180);
      });
    }

    if (typeof ResizeObserver === "function") {
      var ro = new ResizeObserver(function () {
        if (stage.clientWidth > 0 && stage.clientHeight > 0) {
          fg.width(stage.clientWidth).height(stage.clientHeight);
        }
      });
      ro.observe(stage);
    }

    loadGraph();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initBrainGraph);
  } else {
    initBrainGraph();
  }
})();

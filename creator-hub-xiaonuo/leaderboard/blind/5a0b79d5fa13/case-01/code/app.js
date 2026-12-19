/* 林澈个人顾问主页与选型排期工作台 · 核心前端逻辑 */
(function initLincheApp() {
  "use strict";

  var API = window.LincheMockAPI;
  if (!API) return;

  var STORAGE_KEY = "linche_workbench_state_v1";
  var COMPARE_COLORS = ["#1b5263", "#c26d1f", "#6b46c1"];
  var COMPARE_COLORS_DARK = ["#4fb3cc", "#f59e0b", "#a78bfa"];

  var state = {
    bootstrap: null,
    theme: "light",
    query: "",
    category: "all",
    sortBy: "featured",
    favoritesOnly: false,
    favorites: [],
    comparedIds: [],
    projectsCache: {},
    catalog: { projects: [], articles: [] },
    plan: null,
    planResult: null,
    formDraft: { name: "", email: "", message: "" },
    submitting: false,
    errorField: null,
    route: { view: "main", type: null, id: null },
    originFocusEl: null,
    savedScrollY: 0,
    compareOriginEl: null,
    undoStack: [],
    redoStack: []
  };

  // 独立异步通道（AbortController + 单调递增序号防倒灌）
  var channels = {
    catalog: { seq: 0, ctrl: null },
    detail: { seq: 0, ctrl: null },
    plan: { seq: 0, ctrl: null }
  };

  function $(sel, root) {
    return (root || document).querySelector(sel);
  }

  function $$(sel, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(sel));
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function clone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  // ---- 本地持久化 ----
  function loadPersisted() {
    try {
      var raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return null;
      return JSON.parse(raw);
    } catch (_e) {
      return null;
    }
  }

  function savePersisted() {
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          theme: state.theme,
          favorites: state.favorites,
          comparedIds: state.comparedIds,
          plan: state.plan,
          formDraft: state.formDraft,
          category: state.category,
          sortBy: state.sortBy,
          favoritesOnly: state.favoritesOnly
        })
      );
    } catch (_e) {}
  }

  // ---- Toast 提示 ----
  var toastTimer = null;
  function showToast(msg) {
    var el = $("#toast");
    if (!el) return;
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.hidden = true;
    }, 2400);
  }

  // ---- 主题切换 ----
  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    var btn = $("[data-testid='theme-toggle']");
    if (btn) {
      btn.textContent = state.theme === "dark" ? "浅色" : "深色";
      btn.setAttribute("aria-pressed", state.theme === "dark" ? "true" : "false");
    }
    if (!$("#compare-backdrop").hidden) {
      renderCompareModal();
    }
    savePersisted();
  }

  // ---- 工作台撤销 / 重做历史栈 ----
  function snapshotWorkbench() {
    return clone({
      comparedIds: state.comparedIds,
      plan: state.plan
    });
  }

  function pushUndoSnapshot() {
    state.undoStack.push(snapshotWorkbench());
    if (state.undoStack.length > 40) state.undoStack.shift();
    state.redoStack = [];
    updateHistoryButtons();
  }

  function updateHistoryButtons() {
    var undoBtn = $("[data-testid='workbench-undo']");
    var redoBtn = $("[data-testid='workbench-redo']");
    if (undoBtn) undoBtn.disabled = state.undoStack.length === 0;
    if (redoBtn) redoBtn.disabled = state.redoStack.length === 0;
  }

  function restoreWorkbenchSnapshot(snap) {
    state.comparedIds = Array.isArray(snap.comparedIds) ? snap.comparedIds.slice(0, 3) : [];
    state.plan = clone(snap.plan);
    savePersisted();
    renderProjects();
    renderCompareBar();
    renderPlannerControls();
    runEvaluatePlan();
    updateHistoryButtons();
  }

  function handleUndo() {
    if (state.undoStack.length === 0) return;
    state.redoStack.push(snapshotWorkbench());
    var prev = state.undoStack.pop();
    restoreWorkbenchSnapshot(prev);
    showToast("已撤销上一步工作台操作");
  }

  function handleRedo() {
    if (state.redoStack.length === 0) return;
    state.undoStack.push(snapshotWorkbench());
    var next = state.redoStack.pop();
    restoreWorkbenchSnapshot(next);
    showToast("已重做工作台操作");
  }

  function isTextInputFocused() {
    var el = document.activeElement;
    if (!el) return false;
    var tag = el.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || el.isContentEditable;
  }

  // ---- 异步通道执行器 ----
  function startChannel(name) {
    var ch = channels[name];
    if (ch.ctrl) {
      try {
        ch.ctrl.abort();
      } catch (_e) {}
    }
    var ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    ch.ctrl = ctrl;
    ch.seq += 1;
    return { seq: ch.seq, signal: ctrl ? ctrl.signal : undefined };
  }

  function isCurrentChannel(name, seq) {
    return channels[name].seq === seq;
  }

  // ---- 渲染首屏与字典 ----
  function renderBootstrap() {
    var b = state.bootstrap;
    var p = b.profile;
    $("#brand-name").textContent = p.name + " · 顾问工作台";
    $("#demo-notice-text").textContent = p.demoNotice;
    $("#demo-email-note").textContent = p.contactEmail + "（" + p.contactEmailNote + "）";
    $("#hero-location").textContent = p.location;
    $("#hero-title").textContent = p.name + " · " + p.title;
    $("#hero-tagline").textContent = p.tagline;
    $("#hero-bio").textContent = p.bio;
    $("#sidebar-email").textContent = p.contactEmail;
    $("#sidebar-email-note").textContent = p.contactEmailNote;

    $("#hero-metrics").innerHTML = p.metrics
      .map(function (m) {
        return (
          '<div class="metric-card">' +
          '<div class="metric-label">' + escapeHtml(m.label) + "</div>" +
          '<div class="metric-value">' + escapeHtml(m.value) + "</div>" +
          "</div>"
        );
      })
      .join("");

    // 分类筛选
    var catWrap = $("[data-testid='category-filter']");
    catWrap.innerHTML = b.categories
      .map(function (c) {
        var active = c.id === state.category;
        return (
          '<button type="button" class="btn btn-sm" data-testid="category-option" data-category="' +
          escapeHtml(c.id) +
          '" aria-pressed="' + (active ? "true" : "false") +
          '" data-active="' + (active ? "true" : "false") + '">' +
          escapeHtml(c.label) +
          "</button>"
        );
      })
      .join("");

    // 排序
    var sortSel = $("[data-testid='sort-control']");
    sortSel.innerHTML = b.sortOptions
      .map(function (o) {
        return '<option value="' + escapeHtml(o.id) + '">' + escapeHtml(o.label) + "</option>";
      })
      .join("");
    sortSel.value = state.sortBy;

    // 收藏开关
    var favBtn = $("[data-testid='favorite-filter']");
    favBtn.setAttribute("aria-pressed", state.favoritesOnly ? "true" : "false");
    favBtn.setAttribute("data-active", state.favoritesOnly ? "true" : "false");
  }

  // ---- 目录检索与渲染 ----
  function runQueryCatalog() {
    var token = startChannel("catalog");
    var loadingEl = $("#catalog-loading");
    var projList = $("[data-testid='project-list']");
    var artList = $("[data-testid='article-list']");
    if (loadingEl) loadingEl.hidden = false;
    if (projList) projList.classList.add("is-loading");
    if (artList) artList.classList.add("is-loading");

    API.queryCatalog(
      {
        query: state.query,
        category: state.category,
        sortBy: state.sortBy,
        favoritesOnly: state.favoritesOnly,
        favoriteIds: state.favorites
      },
      { signal: token.signal }
    )
      .then(function (res) {
        if (!isCurrentChannel("catalog", token.seq)) return;
        state.catalog = { projects: res.projects || [], articles: res.articles || [] };
        state.catalog.projects.forEach(function (p) {
          state.projectsCache[p.id] = p;
        });
        renderCatalog();
      })
      .catch(function (err) {
        if (err && err.code === "ABORTED") return;
        if (!isCurrentChannel("catalog", token.seq)) return;
        showToast("列表加载失败，请稍后重试");
      })
      .finally(function () {
        if (!isCurrentChannel("catalog", token.seq)) return;
        if (loadingEl) loadingEl.hidden = true;
        if (projList) projList.classList.remove("is-loading");
        if (artList) artList.classList.remove("is-loading");
      });
  }

  function renderCatalog() {
    var total = state.catalog.projects.length + state.catalog.articles.length;
    var emptyEl = $("[data-testid='empty-state']");
    emptyEl.hidden = total > 0;
    renderProjects();
    renderArticles();
    renderCompareBar();
  }

  function renderProjects() {
    var listEl = $("[data-testid='project-list']");
    var countEl = $("#project-count");
    var items = state.catalog.projects;
    countEl.textContent = "共 " + items.length + " 份";

    if (items.length === 0) {
      listEl.innerHTML = "";
      return;
    }

    listEl.innerHTML = items
      .map(function (p) {
        var isFav = state.favorites.indexOf(p.id) !== -1;
        var isCmp = state.comparedIds.indexOf(p.id) !== -1;
        return (
          '<article class="card" data-testid="project-card" data-id="' + escapeHtml(p.id) + '">' +
          '<div class="card-meta">' +
          '<span class="badge">' + escapeHtml(p.categoryLabel) + "</span>" +
          "<span>" + escapeHtml(p.date) + " · " + escapeHtml(p.durationHint) + "</span>" +
          "</div>" +
          '<h3 class="card-title">' + escapeHtml(p.title) + "</h3>" +
          '<p class="card-summary">' + escapeHtml(p.summary) + "</p>" +
          '<div class="tag-list">' +
          p.tags.map(function (t) { return '<span class="tag">' + escapeHtml(t) + "</span>"; }).join("") +
          "</div>" +
          '<div class="card-actions">' +
          '<button type="button" class="btn btn-primary btn-sm" data-testid="project-open" data-id="' + escapeHtml(p.id) + '">查看方案详情</button>' +
          '<div class="card-action-group">' +
          '<button type="button" class="btn btn-sm" data-testid="favorite-btn" data-id="' + escapeHtml(p.id) +
          '" aria-pressed="' + (isFav ? "true" : "false") + '" data-favorited="' + (isFav ? "true" : "false") + '">' +
          (isFav ? "已收藏" : "收藏") +
          "</button>" +
          '<button type="button" class="btn btn-sm" data-testid="compare-toggle" data-id="' + escapeHtml(p.id) +
          '" aria-pressed="' + (isCmp ? "true" : "false") + '" data-compared="' + (isCmp ? "true" : "false") + '">' +
          (isCmp ? "已加入对比" : "加入对比") +
          "</button>" +
          "</div></div></article>"
        );
      })
      .join("");
  }

  function renderArticles() {
    var listEl = $("[data-testid='article-list']");
    var countEl = $("#article-count");
    var items = state.catalog.articles;
    countEl.textContent = "共 " + items.length + " 篇";

    if (items.length === 0) {
      listEl.innerHTML = "";
      return;
    }

    listEl.innerHTML = items
      .map(function (a) {
        return (
          '<article class="card" data-testid="article-card" data-id="' + escapeHtml(a.id) + '">' +
          '<div class="card-meta">' +
          '<span class="badge">' + escapeHtml(a.category) + "</span>" +
          "<span>" + escapeHtml(a.date) + " · 约 " + escapeHtml(a.readingMinutes) + " 分钟</span>" +
          "</div>" +
          '<h3 class="card-title">' + escapeHtml(a.title) + "</h3>" +
          '<p class="card-summary">' + escapeHtml(a.summary) + "</p>" +
          '<div class="tag-list">' +
          a.tags.map(function (t) { return '<span class="tag">' + escapeHtml(t) + "</span>"; }).join("") +
          "</div>" +
          '<div class="card-actions">' +
          '<button type="button" class="btn btn-primary btn-sm" data-testid="article-open" data-id="' + escapeHtml(a.id) + '">阅读全文</button>' +
          '<span class="card-meta">' + escapeHtml(a.tocCount) + " 个章节</span>" +
          "</div></article>"
        );
      })
      .join("");
  }

  // ---- 对比篮与原生 SVG 雷达图 ----
  function renderCompareBar() {
    var bar = $("#compare-bar");
    var itemsEl = $("#compare-bar-items");
    if (state.comparedIds.length === 0) {
      bar.hidden = true;
      document.body.classList.remove("has-compare-bar");
      return;
    }
    bar.hidden = false;
    document.body.classList.add("has-compare-bar");

    var pills = state.comparedIds
      .map(function (id) {
        var proj = state.projectsCache[id];
        var label = proj ? proj.title : id;
        return (
          '<span class="compare-pill"><span>' +
          escapeHtml(label) +
          '</span><button type="button" data-remove-compare="' + escapeHtml(id) + '" aria-label="移出对比">×</button></span>'
        );
      })
      .join("");

    itemsEl.innerHTML = "<strong>已选对比 (" + state.comparedIds.length + "/3)</strong>" + pills;
  }

  function openCompareModal(triggerEl) {
    if (state.comparedIds.length === 0) return;
    state.compareOriginEl = triggerEl || document.activeElement;
    renderCompareModal();
    $("#compare-backdrop").hidden = false;
    $("[data-testid='compare-close']").focus();
  }

  function closeCompareModal() {
    $("#compare-backdrop").hidden = true;
    if (state.compareOriginEl && typeof state.compareOriginEl.focus === "function") {
      state.compareOriginEl.focus();
    }
  }

  function renderCompareModal() {
    var projects = state.comparedIds
      .map(function (id) { return state.projectsCache[id]; })
      .filter(Boolean);
    if (projects.length === 0) return;

    var axes = projects[0].radarAxes || [];
    var svg = $("#compare-chart");
    var colors = state.theme === "dark" ? COMPARE_COLORS_DARK : COMPARE_COLORS;
    var gridStroke = state.theme === "dark" ? "#3b4959" : "#d6d3cb";
    var labelColor = state.theme === "dark" ? "#dbe4ee" : "#25303b";

    var cx = 260;
    var cy = 170;
    var maxR = 112;
    var n = axes.length || 4;

    function pt(axisIdx, ratio) {
      var angle = -Math.PI / 2 + (axisIdx * 2 * Math.PI) / n;
      return {
        x: cx + Math.cos(angle) * maxR * ratio,
        y: cy + Math.sin(angle) * maxR * ratio
      };
    }

    var parts = [];
    // 同心网格
    [0.25, 0.5, 0.75, 1].forEach(function (r) {
      var pts = [];
      for (var i = 0; i < n; i++) {
        var p = pt(i, r);
        pts.push(p.x.toFixed(1) + "," + p.y.toFixed(1));
      }
      parts.push('<polygon points="' + pts.join(" ") + '" fill="none" stroke="' + gridStroke + '" stroke-width="1" />');
    });

    // 轴线与标签
    for (var i = 0; i < n; i++) {
      var outer = pt(i, 1);
      parts.push('<line x1="' + cx + '" y1="' + cy + '" x2="' + outer.x.toFixed(1) + '" y2="' + outer.y.toFixed(1) + '" stroke="' + gridStroke + '" stroke-width="1" />');
      var lp = pt(i, 1.24);
      var anchor = Math.abs(lp.x - cx) < 10 ? "middle" : lp.x > cx ? "start" : "end";
      var dy = lp.y < cy - 20 ? "-2" : lp.y > cy + 20 ? "12" : "4";
      parts.push(
        '<text x="' + lp.x.toFixed(1) + '" y="' + lp.y.toFixed(1) + '" dy="' + dy +
        '" text-anchor="' + anchor + '" fill="' + labelColor + '" font-size="13" font-weight="600">' +
        escapeHtml(axes[i]) + "</text>"
      );
    }

    // 项目多边形与顶点
    projects.forEach(function (proj, idx) {
      var color = colors[idx % colors.length];
      var polyPts = [];
      for (var k = 0; k < n; k++) {
        var score = Number(proj.metrics && proj.metrics[axes[k]]) || 0;
        var p = pt(k, Math.max(0, Math.min(100, score)) / 100);
        polyPts.push(p.x.toFixed(1) + "," + p.y.toFixed(1));
      }
      parts.push(
        '<polygon points="' + polyPts.join(" ") + '" fill="' + color + '" fill-opacity="0.18" stroke="' + color + '" stroke-width="2.2" />'
      );
      for (var m = 0; m < n; m++) {
        var sc = Number(proj.metrics && proj.metrics[axes[m]]) || 0;
        var mp = pt(m, Math.max(0, Math.min(100, sc)) / 100);
        parts.push('<circle cx="' + mp.x.toFixed(1) + '" cy="' + mp.y.toFixed(1) + '" r="4" fill="' + color + '" />');
      }
    });

    svg.innerHTML = parts.join("");

    // 图例
    $("#compare-legend").innerHTML = projects
      .map(function (proj, idx) {
        var color = colors[idx % colors.length];
        return (
          '<span class="legend-item">' +
          '<span class="legend-swatch" style="background:' + color + '"></span>' +
          "<span>" + escapeHtml(proj.title) + "</span></span>"
        );
      })
      .join("");

    // 并排对比表
    var thead =
      "<thead><tr><th>对比维度</th>" +
      projects.map(function (p) { return "<th>" + escapeHtml(p.title) + "</th>"; }).join("") +
      "</tr></thead>";

    var rows = [
      ["业务方向", projects.map(function (p) { return p.categoryLabel; })],
      ["参考周期", projects.map(function (p) { return p.durationHint; })],
      ["适用场景", projects.map(function (p) { return p.scenario; })],
      [
        "核心交付物",
        projects.map(function (p) {
          return "<ul style='margin:0;padding-left:16px'>" +
            p.deliverables.map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; }).join("") +
            "</ul>";
        }),
        true
      ]
    ];

    axes.forEach(function (ax) {
      rows.push([
        ax,
        projects.map(function (p) { return String(p.metrics[ax]) + " / 100"; })
      ]);
    });

    var tbody =
      "<tbody>" +
      rows
        .map(function (r) {
          var isHtml = Boolean(r[2]);
          return (
            "<tr><th>" + escapeHtml(r[0]) + "</th>" +
            r[1]
              .map(function (val) {
                return "<td>" + (isHtml ? val : escapeHtml(val)) + "</td>";
              })
              .join("") +
            "</tr>"
          );
        })
        .join("") +
      "</tbody>";

    $("#compare-table").innerHTML = thead + tbody;
  }

  // ---- 详情视图与深链接路由 ----
  function parseHash() {
    var h = (location.hash || "").replace(/^#\/?/, "");
    if (h.indexOf("project/") === 0) {
      return { view: "detail", type: "project", id: decodeURIComponent(h.slice(8)) };
    }
    if (h.indexOf("article/") === 0) {
      return { view: "detail", type: "article", id: decodeURIComponent(h.slice(8)) };
    }
    return { view: "main", type: null, id: null };
  }

  function navigateToDetail(type, id, triggerEl) {
    if (state.route.view === "main") {
      state.savedScrollY = window.scrollY || 0;
      state.originFocusEl = triggerEl || document.activeElement;
    }
    var targetHash = "#/" + type + "/" + encodeURIComponent(id);
    if (location.hash === targetHash) {
      loadDetail(type, id);
    } else {
      location.hash = targetHash;
    }
  }

  function navigateBackToList() {
    if (location.hash && location.hash !== "#/") {
      location.hash = "#/";
    } else {
      showMainView(true);
    }
  }

  function showMainView(restorePos) {
    state.route = { view: "main", type: null, id: null };
    $("[data-testid='detail-view']").hidden = true;
    $("#main-view").hidden = false;
    if (restorePos) {
      window.scrollTo(0, state.savedScrollY || 0);
      if (state.originFocusEl && document.body.contains(state.originFocusEl)) {
        try {
          state.originFocusEl.focus({ preventScroll: true });
        } catch (_e) {}
      }
    }
  }

  function loadDetail(type, id) {
    state.route = { view: "detail", type: type, id: id };
    $("#main-view").hidden = true;
    var dv = $("[data-testid='detail-view']");
    dv.hidden = false;

    var token = startChannel("detail");
    API.getDetail({ type: type, id: id }, { signal: token.signal })
      .then(function (res) {
        if (!isCurrentChannel("detail", token.seq)) return;
        renderDetail(res);
        window.scrollTo(0, 0);
        updateReadingProgress();
      })
      .catch(function (err) {
        if (err && err.code === "ABORTED") return;
        if (!isCurrentChannel("detail", token.seq)) return;
        $("[data-testid='detail-title']").textContent = "内容未找到";
        $("[data-testid='detail-body']").innerHTML = "<p>" + escapeHtml((err && err.message) || "无法加载该条目。") + "</p>";
      });
  }

  function renderDetail(res) {
    var item = res.item;
    $("[data-testid='detail-title']").textContent = item.title;
    $("#detail-tags").innerHTML = (item.tags || [])
      .map(function (t) { return '<span class="tag">' + escapeHtml(t) + "</span>"; })
      .join("");

    var layout = $("#detail-layout");
    var tocBox = $("[data-testid='article-toc']");
    var tocList = $("#toc-list");
    var bodyEl = $("[data-testid='detail-body']");
    var prevBtn = $("[data-testid='article-prev']");
    var nextBtn = $("[data-testid='article-next']");

    if (res.type === "article") {
      $("#detail-meta").textContent = item.category + " · " + item.date + " · 约 " + item.readingMinutes + " 分钟";
      tocBox.hidden = false;
      layout.classList.remove("no-toc");
      tocList.innerHTML = (item.toc || [])
        .map(function (sec, idx) {
          return (
            '<li><a class="toc-link' + (idx === 0 ? " is-active" : "") +
            '" href="#' + escapeHtml(sec.id) + '" data-toc-id="' + escapeHtml(sec.id) + '">' +
            escapeHtml(sec.title) + "</a></li>"
          );
        })
        .join("");

      bodyEl.innerHTML = item.bodyHtml || "";
      // 自动包裹宽表格防止窄屏横向撑破
      $$("table", bodyEl).forEach(function (tbl) {
        var wrap = document.createElement("div");
        wrap.className = "table-scroll";
        tbl.parentNode.insertBefore(wrap, tbl);
        wrap.appendChild(tbl);
      });

      if (item.prevArticle) {
        prevBtn.hidden = false;
        prevBtn.textContent = "← 上一篇：" + item.prevArticle.title;
        prevBtn.setAttribute("data-nav-id", item.prevArticle.id);
      } else {
        prevBtn.hidden = true;
      }
      if (item.nextArticle) {
        nextBtn.hidden = false;
        nextBtn.textContent = "下一篇：" + item.nextArticle.title + " →";
        nextBtn.setAttribute("data-nav-id", item.nextArticle.id);
      } else {
        nextBtn.hidden = true;
      }
    } else {
      $("#detail-meta").textContent = item.categoryLabel + " · " + item.date + " · " + item.durationHint;
      tocBox.hidden = true;
      layout.classList.add("no-toc");
      prevBtn.hidden = true;
      nextBtn.hidden = true;

      bodyEl.innerHTML =
        "<p><strong>核心摘要：</strong>" + escapeHtml(item.summary) + "</p>" +
        "<p><strong>适用场景：</strong>" + escapeHtml(item.scenario) + "</p>" +
        "<h2>方案设计与落地背景</h2>" +
        (item.detailParagraphs || []).map(function (p) { return "<p>" + escapeHtml(p) + "</p>"; }).join("") +
        "<h2>核心交付物清单</h2><ul>" +
        (item.deliverables || []).map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; }).join("") +
        "</ul>" +
        "<h2>架构与工程要点</h2><p>" + escapeHtml(item.architectureNotes) + "</p>";
    }
  }

  // 阅读进度与目录高亮（滚动节流，无 rAF 空转）
  var scrollTicking = false;
  function updateReadingProgress() {
    if (state.route.view !== "detail") return;
    var fill = $("#read-progress-fill");
    var docH = document.documentElement.scrollHeight - window.innerHeight;
    var pct = docH > 0 ? Math.max(0, Math.min(100, (window.scrollY / docH) * 100)) : 100;
    if (fill) fill.style.width = pct.toFixed(1) + "%";

    if (state.route.type === "article") {
      var headings = $$("h2[id]", $("[data-testid='detail-body']"));
      var activeId = headings.length > 0 ? headings[0].id : null;
      for (var i = 0; i < headings.length; i++) {
        if (headings[i].getBoundingClientRect().top <= 120) {
          activeId = headings[i].id;
        }
      }
      $$(".toc-link", $("#toc-list")).forEach(function (a) {
        a.classList.toggle("is-active", a.getAttribute("data-toc-id") === activeId);
      });
    }
  }

  window.addEventListener(
    "scroll",
    function () {
      if (state.route.view !== "detail" || scrollTicking) return;
      scrollTicking = true;
      setTimeout(function () {
        scrollTicking = false;
        updateReadingProgress();
      }, 60);
    },
    { passive: true }
  );

  // ---- 排期与预算规划台 ----
  function renderPlannerControls() {
    var cat = state.bootstrap.plannerCatalog;
    var p = state.plan;

    // 合作模式
    $("#est-modes-container").innerHTML = cat.modes
      .map(function (m) {
        var active = m.id === p.modeId;
        return (
          '<button type="button" class="option-card" data-testid="est-type" data-mode="' + escapeHtml(m.id) +
          '" aria-pressed="' + (active ? "true" : "false") + '" data-active="' + (active ? "true" : "false") + '">' +
          '<span class="option-card-title">' + escapeHtml(m.label) + "</span>" +
          '<span class="option-card-meta">基础 ' + m.baseWeeks + " 周 · ¥" + m.baseMinK + "k–" + m.baseMaxK + "k</span>" +
          "</button>"
        );
      })
      .join("");

    // 附加模块
    $("#est-addons-container").innerHTML = cat.addons
      .map(function (a) {
        var active = p.addonIds.indexOf(a.id) !== -1;
        return (
          '<button type="button" class="option-card" data-testid="est-addon" data-addon="' + escapeHtml(a.id) +
          '" aria-pressed="' + (active ? "true" : "false") + '" data-active="' + (active ? "true" : "false") + '">' +
          '<span class="option-card-title">' + escapeHtml(a.label) + "</span>" +
          '<span class="option-card-meta">+' + a.addWeeks + " 周 · +¥" + a.addMinK + "k–" + a.addMaxK + "k</span>" +
          "</button>"
        );
      })
      .join("");

    // 业务规模
    var scaleSel = $("[data-testid='est-scale']");
    if (scaleSel.options.length === 0) {
      scaleSel.innerHTML = cat.scales
        .map(function (s) {
          return '<option value="' + escapeHtml(s.id) + '">' + escapeHtml(s.label) + "</option>";
        })
        .join("");
    }
    scaleSel.value = p.scaleId;

    // 期望启动周
    var weekSel = $("[data-testid='est-start-week']");
    if (weekSel.options.length === 0) {
      weekSel.innerHTML = cat.calendarWeeks
        .filter(function (w) { return w.selectableAsStart; })
        .map(function (w) {
          var suffix = w.busy ? "（已约满·忙碌）" : "（空闲可约）";
          return '<option value="' + escapeHtml(w.week) + '">' + escapeHtml(w.label + " " + suffix) + "</option>";
        })
        .join("");
    }
    weekSel.value = p.startWeek;
  }

  function findNearestFreeStartWeek(totalWeeks) {
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks;
    for (var i = 0; i < weeks.length; i++) {
      if (!weeks[i].selectableAsStart) continue;
      if (i + totalWeeks > weeks.length) continue;
      var ok = true;
      for (var j = 0; j < totalWeeks; j++) {
        if (weeks[i + j].busy) {
          ok = false;
          break;
        }
      }
      if (ok) return weeks[i];
    }
    return null;
  }

  function runEvaluatePlan() {
    var token = startChannel("plan");
    var loadingEl = $("#plan-loading");
    if (loadingEl) loadingEl.hidden = false;

    API.evaluatePlan(clone(state.plan), { signal: token.signal })
      .then(function (res) {
        if (!isCurrentChannel("plan", token.seq)) return;
        state.planResult = res;
        renderPlanResult();
      })
      .catch(function (err) {
        if (err && err.code === "ABORTED") return;
        if (!isCurrentChannel("plan", token.seq)) return;
        showToast("排期测算失败，请重试");
      })
      .finally(function () {
        if (!isCurrentChannel("plan", token.seq)) return;
        if (loadingEl) loadingEl.hidden = true;
      });
  }

  function renderPlanResult() {
    var r = state.planResult;
    if (!r) return;

    $("#res-weeks").textContent = r.totalWeeks + " 周";
    $("#res-budget").textContent = "¥" + r.budgetMinK + "k – " + r.budgetMaxK + "k";
    $("#res-range").textContent =
      "排期窗口：" + r.startWeekLabel + " 至 " + r.endWeekLabel + "（" + r.modeLabel + " · " + r.scaleLabel + "）";

    // 14 周忙闲日历条高亮
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks;
    var startIdx = weeks.findIndex(function (w) { return w.week === r.startWeek; });
    $("#calendar-strip").innerHTML = weeks
      .map(function (w, idx) {
        var inSpan = startIdx >= 0 && idx >= startIdx && idx < startIdx + r.totalWeeks;
        var cls = "cal-week";
        if (inSpan && w.busy) cls += " is-conflict";
        else if (inSpan) cls += " is-planned";
        else if (w.busy) cls += " is-busy";
        return (
          '<div class="' + cls + '" title="' + escapeHtml(w.label + (w.busy ? "：" + w.busyReason : "：空闲")) + '">' +
          escapeHtml(w.label.replace("月第", "月W").replace("周", "")) +
          "</div>"
        );
      })
      .join("");

    // 冲突提示与一键顺延
    var conflictBox = $("#conflict-box");
    if (r.conflict && r.conflict.hasConflict) {
      conflictBox.hidden = false;
      $("#conflict-text").textContent = r.conflict.message;
      var freeWeek = findNearestFreeStartWeek(r.totalWeeks);
      var shiftBtn = $("#conflict-shift-btn");
      if (freeWeek) {
        shiftBtn.hidden = false;
        shiftBtn.textContent = "一键顺延至最近空闲档期（" + freeWeek.label + "起）";
        shiftBtn.setAttribute("data-target-week", freeWeek.week);
      } else {
        shiftBtn.hidden = true;
      }
    } else {
      conflictBox.hidden = true;
    }

    // 分阶段里程碑
    $("#est-milestones").innerHTML = (r.milestones || [])
      .map(function (m) {
        return (
          '<li class="milestone-item">' +
          '<div class="milestone-head"><strong>' + escapeHtml(m.phase) + "</strong><span>" +
          escapeHtml(m.weekRangeLabel) + "（" + m.weeks + "周）</span></div>" +
          '<div class="milestone-title">' + escapeHtml(m.title) + "</div>" +
          '<div class="milestone-deliv">交付产物：' + escapeHtml(m.deliverable) + "</div>" +
          "</li>"
        );
      })
      .join("");
  }

  // ---- 非破坏性带入合作咨询表单 ----
  function applyPlanToContact() {
    var r = state.planResult;
    if (!r) return;
    if (r.conflict && r.conflict.hasConflict) {
      showToast("当前排期存在忙碌周冲突，请先点击「一键顺延」消解冲突后再带入");
      return;
    }

    var comparedNames = state.comparedIds
      .map(function (id) { return state.projectsCache[id] ? state.projectsCache[id].title : id; })
      .filter(Boolean);

    var lines = [
      "【工作台方案摘要】",
      "合作模式：" + r.modeLabel + "（" + r.scaleLabel + "）",
      "期望档期：" + r.startWeekLabel + "起共" + r.totalWeeks + "周（预算约¥" + r.budgetMinK + "k-" + r.budgetMaxK + "k）"
    ];
    if (r.addonLabels && r.addonLabels.length > 0) {
      lines.push("叠加模块：" + r.addonLabels.join("、"));
    }
    if (comparedNames.length > 0) {
      lines.push("意向参考项目：" + comparedNames.join("；"));
    }
    var summaryBlock = lines.join("\n");

    var textarea = $("[data-testid='contact-message']");
    var current = textarea.value || "";
    var marker = "【工作台方案摘要】";
    var idx = current.indexOf(marker);
    var nextVal;
    if (idx !== -1) {
      var prefix = current.slice(0, idx).trim();
      nextVal = prefix ? prefix + "\n\n" + summaryBlock : summaryBlock;
    } else if (current.trim().length > 0) {
      nextVal = current.trim() + "\n\n" + summaryBlock;
    } else {
      nextVal = summaryBlock;
    }

    if (nextVal.length > 500) {
      nextVal = nextVal.slice(0, 500);
    }

    textarea.value = nextVal;
    state.formDraft.message = nextVal;
    updateCharCount();
    clearFieldErrorIfValid("message");
    savePersisted();

    $("#contact-section").scrollIntoView({ behavior: "smooth" });
    showToast("已将排期方案与对比项目带入留言（保留了您原有手写内容）");
  }

  // ---- 合作咨询表单校验与提交 ----
  function updateCharCount() {
    var len = ($("[data-testid='contact-message']").value || "").length;
    $("#message-char-count").textContent = len + " / 500";
  }

  function showFormError(msg, field) {
    var errEl = $("[data-testid='contact-error']");
    errEl.textContent = msg;
    errEl.hidden = false;
    state.errorField = field || null;
  }

  function hideFormError() {
    var errEl = $("[data-testid='contact-error']");
    errEl.textContent = "";
    errEl.hidden = true;
    state.errorField = null;
  }

  function clearFieldErrorIfValid(field) {
    if (!state.errorField || state.errorField !== field) return;
    var name = ($("[data-testid='contact-name']").value || "").trim();
    var email = ($("[data-testid='contact-email']").value || "").trim();
    var message = ($("[data-testid='contact-message']").value || "").trim();
    if (field === "name" && name.length >= 1 && name.length <= 60) hideFormError();
    if (field === "email" && /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email)) hideFormError();
    if (field === "message" && message.length >= 10 && message.length <= 500) hideFormError();
  }

  function handleFormSubmit(e) {
    e.preventDefault();
    if (state.submitting) return;

    var name = ($("[data-testid='contact-name']").value || "").trim();
    var email = ($("[data-testid='contact-email']").value || "").trim();
    var message = ($("[data-testid='contact-message']").value || "").trim();

    if (!name || name.length > 60) {
      showFormError("请填写有效的姓名或团队称呼（1～60 字）。", "name");
      return;
    }
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email)) {
      showFormError("请填写格式正确的回复邮箱地址。", "email");
      return;
    }
    if (message.length < 10 || message.length > 500) {
      showFormError("合作留言需在 10～500 字之间（当前 " + message.length + " 字）。", "message");
      return;
    }

    hideFormError();
    state.submitting = true;
    var submitBtn = $("[data-testid='contact-submit']");
    submitBtn.disabled = true;
    submitBtn.textContent = "提交中…";

    API.submitInquiry({
      name: name,
      email: email,
      message: message,
      comparedProjectIds: state.comparedIds.slice(),
      planSnapshot: state.plan ? clone(state.plan) : undefined
    })
      .then(function (res) {
        hideFormError();
        var receipt = $("[data-testid='contact-receipt']");
        $("#receipt-heading").textContent = "合作咨询单已受理 · 回执单号：" + res.inquiryId;
        $("#receipt-summary").textContent = res.formattedSummary;
        receipt.hidden = false;
        showToast("提交成功！回执单号：" + res.inquiryId);
      })
      .catch(function (err) {
        var msg = (err && err.message) || "提交失败，请稍后重试。";
        if (err && err.code === "SERVICE_BUSY") {
          showFormError(msg + "（已完整保留您填写的内容，请直接再次点击提交）", null);
        } else {
          showFormError(msg, err && err.field);
        }
      })
      .finally(function () {
        state.submitting = false;
        submitBtn.disabled = false;
        submitBtn.textContent = "提交合作咨询单";
      });
  }

  function copyReceiptSummary() {
    var text = $("#receipt-summary").textContent || "";
    var btn = $("[data-testid='contact-copy']");
    if (!text) return;

    function markCopied() {
      btn.textContent = "已复制回执摘要";
      showToast("已复制回执摘要到剪贴板");
      setTimeout(function () {
        btn.textContent = "复制回执摘要";
      }, 2000);
    }

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).then(markCopied).catch(function () {
        fallbackCopy(text);
        markCopied();
      });
    } else {
      fallbackCopy(text);
      markCopied();
    }
  }

  function fallbackCopy(text) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
    } catch (_e) {}
    document.body.removeChild(ta);
  }

  // ---- 事件绑定 ----
  function bindEvents() {
    // 主题切换
    $("[data-testid='theme-toggle']").addEventListener("click", function () {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });

    // 撤销 / 重做
    $("[data-testid='workbench-undo']").addEventListener("click", handleUndo);
    $("[data-testid='workbench-redo']").addEventListener("click", handleRedo);

    // 全局键盘快捷键（输入框内绝不劫持 Ctrl+Z/Y；模态框焦点闭环与 Escape）
    document.addEventListener("keydown", function (e) {
      var modalOpen = !$("#compare-backdrop").hidden;
      if (modalOpen) {
        if (e.key === "Escape") {
          e.preventDefault();
          closeCompareModal();
          return;
        }
        if (e.key === "Tab") {
          var focusables = $$(
            'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
            $("[data-testid='compare-panel']")
          );
          if (focusables.length > 0) {
            var first = focusables[0];
            var last = focusables[focusables.length - 1];
            if (e.shiftKey && document.activeElement === first) {
              e.preventDefault();
              last.focus();
            } else if (!e.shiftKey && document.activeElement === last) {
              e.preventDefault();
              first.focus();
            }
          }
          return;
        }
      }

      if (isTextInputFocused()) return;
      var mod = e.ctrlKey || e.metaKey;
      if (mod && e.key.toLowerCase() === "z" && !e.shiftKey) {
        e.preventDefault();
        handleUndo();
      } else if ((mod && e.key.toLowerCase() === "y") || (mod && e.shiftKey && e.key.toLowerCase() === "z")) {
        e.preventDefault();
        handleRedo();
      }
    });

    // 搜索输入
    var searchInput = $("[data-testid='search-input']");
    var clearBtn = $("#search-clear-btn");
    searchInput.addEventListener("input", function () {
      state.query = searchInput.value;
      clearBtn.hidden = !state.query;
      runQueryCatalog();
    });
    clearBtn.addEventListener("click", function () {
      searchInput.value = "";
      state.query = "";
      clearBtn.hidden = true;
      runQueryCatalog();
      searchInput.focus();
    });

    // 分类筛选
    $("[data-testid='category-filter']").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-testid='category-option']");
      if (!btn) return;
      state.category = btn.getAttribute("data-category") || "all";
      $$("[data-testid='category-option']").forEach(function (el) {
        var active = el.getAttribute("data-category") === state.category;
        el.setAttribute("aria-pressed", active ? "true" : "false");
        el.setAttribute("data-active", active ? "true" : "false");
      });
      savePersisted();
      runQueryCatalog();
    });

    // 排序
    $("[data-testid='sort-control']").addEventListener("change", function (e) {
      state.sortBy = e.target.value;
      savePersisted();
      runQueryCatalog();
    });

    // 只看已收藏
    $("[data-testid='favorite-filter']").addEventListener("click", function (e) {
      state.favoritesOnly = !state.favoritesOnly;
      e.currentTarget.setAttribute("aria-pressed", state.favoritesOnly ? "true" : "false");
      e.currentTarget.setAttribute("data-active", state.favoritesOnly ? "true" : "false");
      savePersisted();
      runQueryCatalog();
    });

    // 空状态恢复与建议词
    $("#empty-reset-btn").addEventListener("click", function () {
      state.query = "";
      state.category = "all";
      state.favoritesOnly = false;
      searchInput.value = "";
      clearBtn.hidden = true;
      renderBootstrap();
      savePersisted();
      runQueryCatalog();
    });
    $("[data-testid='empty-state']").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-suggest]");
      if (!btn) return;
      state.query = btn.getAttribute("data-suggest") || "";
      state.category = "all";
      state.favoritesOnly = false;
      searchInput.value = state.query;
      clearBtn.hidden = false;
      renderBootstrap();
      runQueryCatalog();
    });

    // 项目列表委托
    $("[data-testid='project-list']").addEventListener("click", function (e) {
      var openBtn = e.target.closest("[data-testid='project-open']");
      if (openBtn) {
        navigateToDetail("project", openBtn.getAttribute("data-id"), openBtn);
        return;
      }
      var favBtn = e.target.closest("[data-testid='favorite-btn']");
      if (favBtn) {
        var fid = favBtn.getAttribute("data-id");
        var fIdx = state.favorites.indexOf(fid);
        if (fIdx === -1) state.favorites.push(fid);
        else state.favorites.splice(fIdx, 1);
        savePersisted();
        if (state.favoritesOnly) runQueryCatalog();
        else renderProjects();
        return;
      }
      var cmpBtn = e.target.closest("[data-testid='compare-toggle']");
      if (cmpBtn) {
        var cid = cmpBtn.getAttribute("data-id");
        var cIdx = state.comparedIds.indexOf(cid);
        if (cIdx === -1 && state.comparedIds.length >= 3) {
          showToast("最多同时对比 3 份代表项目，请先移出 1 项");
          return;
        }
        pushUndoSnapshot();
        if (cIdx === -1) state.comparedIds.push(cid);
        else state.comparedIds.splice(cIdx, 1);
        savePersisted();
        renderProjects();
        renderCompareBar();
      }
    });

    // 长文列表委托
    $("[data-testid='article-list']").addEventListener("click", function (e) {
      var openBtn = e.target.closest("[data-testid='article-open']");
      if (openBtn) {
        navigateToDetail("article", openBtn.getAttribute("data-id"), openBtn);
      }
    });

    // 详情返回与上下篇
    $("[data-testid='detail-back']").addEventListener("click", navigateBackToList);
    $("[data-testid='article-prev']").addEventListener("click", function (e) {
      var id = e.currentTarget.getAttribute("data-nav-id");
      if (id) navigateToDetail("article", id);
    });
    $("[data-testid='article-next']").addEventListener("click", function (e) {
      var id = e.currentTarget.getAttribute("data-nav-id");
      if (id) navigateToDetail("article", id);
    });
    $("#toc-list").addEventListener("click", function (e) {
      var link = e.target.closest("[data-toc-id]");
      if (!link) return;
      e.preventDefault();
      var target = document.getElementById(link.getAttribute("data-toc-id"));
      if (target) target.scrollIntoView({ behavior: "smooth" });
    });

    // 对比栏与弹窗
    $("#compare-bar").addEventListener("click", function (e) {
      var rem = e.target.closest("[data-remove-compare]");
      if (rem) {
        pushUndoSnapshot();
        var rid = rem.getAttribute("data-remove-compare");
        state.comparedIds = state.comparedIds.filter(function (x) { return x !== rid; });
        savePersisted();
        renderProjects();
        renderCompareBar();
      }
    });
    $("[data-testid='compare-clear']").addEventListener("click", function () {
      if (state.comparedIds.length === 0) return;
      pushUndoSnapshot();
      state.comparedIds = [];
      savePersisted();
      renderProjects();
      renderCompareBar();
    });
    $("[data-testid='compare-open']").addEventListener("click", function (e) {
      openCompareModal(e.currentTarget);
    });
    $("[data-testid='compare-close']").addEventListener("click", closeCompareModal);
    $("#compare-backdrop").addEventListener("click", function (e) {
      if (e.target === e.currentTarget) closeCompareModal();
    });

    // 规划台事件
    $("#est-modes-container").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-testid='est-type']");
      if (!btn) return;
      var modeId = btn.getAttribute("data-mode");
      if (modeId === state.plan.modeId) return;
      pushUndoSnapshot();
      state.plan.modeId = modeId;
      savePersisted();
      renderPlannerControls();
      runEvaluatePlan();
    });

    $("#est-addons-container").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-testid='est-addon']");
      if (!btn) return;
      var aid = btn.getAttribute("data-addon");
      pushUndoSnapshot();
      var idx = state.plan.addonIds.indexOf(aid);
      if (idx === -1) state.plan.addonIds.push(aid);
      else state.plan.addonIds.splice(idx, 1);
      savePersisted();
      renderPlannerControls();
      runEvaluatePlan();
    });

    $("[data-testid='est-scale']").addEventListener("change", function (e) {
      pushUndoSnapshot();
      state.plan.scaleId = e.target.value;
      savePersisted();
      runEvaluatePlan();
    });

    $("[data-testid='est-start-week']").addEventListener("change", function (e) {
      pushUndoSnapshot();
      state.plan.startWeek = e.target.value;
      savePersisted();
      runEvaluatePlan();
    });

    $("#conflict-shift-btn").addEventListener("click", function (e) {
      var targetWeek = e.currentTarget.getAttribute("data-target-week");
      if (!targetWeek) return;
      pushUndoSnapshot();
      state.plan.startWeek = targetWeek;
      savePersisted();
      renderPlannerControls();
      runEvaluatePlan();
      showToast("已为您顺延至最近连续空闲档期");
    });

    $("[data-testid='est-reset']").addEventListener("click", function () {
      pushUndoSnapshot();
      state.plan = clone(state.bootstrap.defaultPlan);
      savePersisted();
      renderPlannerControls();
      runEvaluatePlan();
      showToast("已重置为默认测算配置");
    });

    $("[data-testid='est-apply-to-contact']").addEventListener("click", applyPlanToContact);

    // 表单草稿实时保存与即时消错
    $("[data-testid='contact-name']").addEventListener("input", function (e) {
      state.formDraft.name = e.target.value;
      clearFieldErrorIfValid("name");
      savePersisted();
    });
    $("[data-testid='contact-email']").addEventListener("input", function (e) {
      state.formDraft.email = e.target.value;
      clearFieldErrorIfValid("email");
      savePersisted();
    });
    $("[data-testid='contact-message']").addEventListener("input", function (e) {
      state.formDraft.message = e.target.value;
      updateCharCount();
      clearFieldErrorIfValid("message");
      savePersisted();
    });

    $("#contact-form").addEventListener("submit", handleFormSubmit);
    $("[data-testid='contact-copy']").addEventListener("click", copyReceiptSummary);

    // Hash 路由监听（支持浏览器前进/后退与刷新）
    window.addEventListener("hashchange", function () {
      var r = parseHash();
      if (r.view === "detail") {
        loadDetail(r.type, r.id);
      } else {
        showMainView(true);
      }
    });
  }

  // ---- 初始化启动 ----
  function boot() {
    var saved = loadPersisted();
    if (saved) {
      if (saved.theme) state.theme = saved.theme;
      if (Array.isArray(saved.favorites)) state.favorites = saved.favorites;
      if (Array.isArray(saved.comparedIds)) state.comparedIds = saved.comparedIds.slice(0, 3);
      if (saved.category) state.category = saved.category;
      if (saved.sortBy) state.sortBy = saved.sortBy;
      if (typeof saved.favoritesOnly === "boolean") state.favoritesOnly = saved.favoritesOnly;
      if (saved.formDraft && typeof saved.formDraft === "object") {
        state.formDraft = {
          name: saved.formDraft.name || "",
          email: saved.formDraft.email || "",
          message: saved.formDraft.message || ""
        };
      }
    }

    applyTheme(state.theme);
    $("[data-testid='contact-name']").value = state.formDraft.name;
    $("[data-testid='contact-email']").value = state.formDraft.email;
    $("[data-testid='contact-message']").value = state.formDraft.message;
    updateCharCount();
    bindEvents();

    API.getBootstrap().then(function (b) {
      state.bootstrap = b;
      state.plan = saved && saved.plan ? clone(saved.plan) : clone(b.defaultPlan);
      renderBootstrap();
      renderPlannerControls();
      runQueryCatalog();
      runEvaluatePlan();
      updateHistoryButtons();

      var initialRoute = parseHash();
      if (initialRoute.view === "detail") {
        loadDetail(initialRoute.type, initialRoute.id);
      }
    });
  }

  boot();
})();

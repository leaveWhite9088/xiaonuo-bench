(function () {
  "use strict";

  var STORAGE_KEY = "linche_hub_state_v1";
  var MAX_COMPARE = 3;
  var MAX_HISTORY = 40;
  var PLAN_BLOCK_START = "【意向方案】";
  var PLAN_BLOCK_END = "【/意向方案】";
  var CHART_COLORS = ["var(--chart-s1)", "var(--chart-s2)", "var(--chart-s3)"];
  var CHART_DASHES = ["", "6 3", "2.5 3"];

  var api = window.LincheMockAPI;
  if (!api) {
    document.body.innerHTML =
      '<div style="padding:2rem;font-family:sans-serif">未能加载本地模拟服务 mock_backend.js。</div>';
    return;
  }

  /* =========================================================
     1. Utility Helpers
     ========================================================= */
  function $(id) {
    return document.getElementById(id);
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function clone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function isAbortError(err) {
    return Boolean(err && (err.name === "AbortError" || err.code === "ABORTED"));
  }

  function isEditableTarget(el) {
    if (!el || !el.tagName) return false;
    var tag = el.tagName.toUpperCase();
    return (
      tag === "INPUT" ||
      tag === "TEXTAREA" ||
      tag === "SELECT" ||
      el.isContentEditable
    );
  }

  function normalizePlan(plan, fallback) {
    var base = fallback || {
      modeId: "diag",
      addonIds: [],
      scaleId: "standard",
      startWeek: "2026-W49"
    };
    var p = plan && typeof plan === "object" ? plan : base;
    var addons = Array.isArray(p.addonIds) ? p.addonIds.slice().sort() : [];
    return {
      modeId: String(p.modeId || base.modeId),
      addonIds: addons,
      scaleId: String(p.scaleId || base.scaleId),
      startWeek: String(p.startWeek || base.startWeek)
    };
  }

  function snapshotEquals(a, b) {
    if (!a || !b) return false;
    return JSON.stringify(a) === JSON.stringify(b);
  }

  /* =========================================================
     2. Persistent State & Application Store
     ========================================================= */
  function loadPersisted() {
    try {
      var raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return {};
      var parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch (_e) {
      return {};
    }
  }

  var persisted = loadPersisted();

  var state = {
    theme: persisted.theme === "dark" ? "dark" : "light",
    bootstrap: null,
    defaultPlan: null,

    // Catalog filters
    query: "",
    category: "all",
    sortBy: "featured",
    favoritesOnly: false,

    // Loaded data
    projects: [],
    articles: [],
    projectMap: {},

    // User selections
    favoriteIds: Array.isArray(persisted.favoriteIds)
      ? Array.from(new Set(persisted.favoriteIds))
      : [],
    comparedIds: Array.isArray(persisted.comparedIds)
      ? Array.from(new Set(persisted.comparedIds)).slice(0, MAX_COMPARE)
      : [],
    plan: normalizePlan(persisted.plan, null),
    planResult: null,

    // Workbench Undo/Redo history (comparedIds + plan only)
    historyPast: [],
    historyFuture: [],

    // Contact form & draft
    draft: {
      name: persisted.draft && typeof persisted.draft.name === "string" ? persisted.draft.name : "",
      email: persisted.draft && typeof persisted.draft.email === "string" ? persisted.draft.email : "",
      message: persisted.draft && typeof persisted.draft.message === "string" ? persisted.draft.message : "",
      planAttached: Boolean(persisted.draft && persisted.draft.planAttached)
    },
    formErrors: { name: "", email: "", message: "" },
    bannerErrorCode: "",
    isSubmitting: false,
    retryMode: false,

    // Route & detail state
    route: { view: "catalog", type: null, id: null },
    currentDetail: null,
    inAppDepth: 0,
    originStack: [],
    tocHeadings: [],

    // Modal state
    modalOpen: false,
    modalTriggerEl: null,

    // Independent async channels
    catalogCtrl: null,
    catalogSeq: 0,
    detailCtrl: null,
    detailSeq: 0,
    planCtrl: null,
    planSeq: 0
  };

  function persist() {
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          theme: state.theme,
          favoriteIds: state.favoriteIds,
          comparedIds: state.comparedIds,
          plan: state.plan,
          draft: state.draft
        })
      );
    } catch (_e) {}
  }

  function makeWorkbenchSnapshot() {
    return {
      comparedIds: state.comparedIds.slice(),
      plan: normalizePlan(state.plan, state.defaultPlan)
    };
  }

  function recordWorkbenchChange(prevSnap) {
    var nextSnap = makeWorkbenchSnapshot();
    if (snapshotEquals(prevSnap, nextSnap)) return;
    state.historyPast.push(prevSnap);
    if (state.historyPast.length > MAX_HISTORY) {
      state.historyPast.shift();
    }
    state.historyFuture = [];
    updateHistoryButtons();
  }

  function updateHistoryButtons() {
    var undoBtn = $("btn-undo");
    var redoBtn = $("btn-redo");
    undoBtn.disabled = state.historyPast.length === 0;
    redoBtn.disabled = state.historyFuture.length === 0;
    undoBtn.title =
      state.historyPast.length > 0
        ? "撤销工作台操作 (Ctrl+Z，剩余 " + state.historyPast.length + " 步)"
        : "暂无可撤销的工作台操作";
    redoBtn.title =
      state.historyFuture.length > 0
        ? "重做工作台操作 (Ctrl+Shift+Z，可恢复 " + state.historyFuture.length + " 步)"
        : "暂无可重做的工作台操作";
  }

  function applyWorkbenchSnapshot(snap) {
    state.comparedIds = Array.isArray(snap.comparedIds)
      ? snap.comparedIds.slice(0, MAX_COMPARE)
      : [];
    state.plan = normalizePlan(snap.plan, state.defaultPlan);
    persist();
    syncEstimatorControls();
    renderProjects();
    renderCompareBar();
    renderAttachedContext();
    if (state.modalOpen) renderCompareModal();
    requestPlanEvaluation();
    updateHistoryButtons();
  }

  function undoWorkbench() {
    if (state.historyPast.length === 0) return;
    state.historyFuture.push(makeWorkbenchSnapshot());
    var target = state.historyPast.pop();
    applyWorkbenchSnapshot(target);
    showToast("已撤销上一步工作台操作");
  }

  function redoWorkbench() {
    if (state.historyFuture.length === 0) return;
    state.historyPast.push(makeWorkbenchSnapshot());
    var target = state.historyFuture.pop();
    applyWorkbenchSnapshot(target);
    showToast("已重做工作台操作");
  }

  /* =========================================================
     3. Toast Feedback
     ========================================================= */
  var toastTimer = null;
  function showToast(msg) {
    var el = $("toast");
    el.textContent = msg;
    el.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.hidden = true;
    }, 1800);
  }

  /* =========================================================
     4. Theme Management
     ========================================================= */
  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    var label = $("theme-label");
    if (label) label.textContent = state.theme === "dark" ? "浅色" : "深色";
    var btn = $("btn-theme");
    if (btn) {
      btn.setAttribute(
        "aria-label",
        state.theme === "dark" ? "切换为浅色主题" : "切换为深色主题"
      );
    }
    persist();
  }

  /* =========================================================
     5. Bootstrap & Static Chrome Population
     ========================================================= */
  function renderBootstrap(data) {
    state.bootstrap = data;
    state.defaultPlan = normalizePlan(data.defaultPlan);
    if (!persisted.plan) {
      state.plan = clone(state.defaultPlan);
    } else {
      state.plan = normalizePlan(state.plan, state.defaultPlan);
    }

    var prof = data.profile || {};
    $("header-name").textContent = prof.name || "林澈";
    $("hero-studio").textContent = prof.studio || "";
    $("hero-name").textContent = prof.name || "林澈";
    $("hero-role").textContent = prof.title || "";
    $("hero-tagline").textContent = prof.tagline || "";
    $("hero-bio").textContent = prof.bio || "";
    $("hero-location").textContent = prof.location || "";
    $("hero-email").textContent = prof.contactEmail || "";
    $("hero-email-note").textContent = prof.contactEmailNote || "";
    $("demo-notice-text").textContent = prof.demoNotice || "";
    $("contact-recipient").textContent = prof.contactEmail || "";
    $("contact-recipient-note").textContent = prof.contactEmailNote || "";
    $("footer-studio").textContent = (prof.studio || "") + " · " + (prof.location || "");

    var metricsHtml = (prof.metrics || [])
      .map(function (m) {
        return (
          '<div class="dossier-metric-row"><dt>' +
          escapeHtml(m.label) +
          "</dt><dd>" +
          escapeHtml(m.value) +
          "</dd></div>"
        );
      })
      .join("");
    $("hero-metrics").innerHTML = metricsHtml;

    // Categories
    var catWrap = $("category-filter");
    catWrap.innerHTML = (data.categories || [])
      .map(function (cat) {
        var active = cat.id === state.category;
        return (
          '<button type="button" class="chip-btn" data-testid="category-option" data-category="' +
          escapeHtml(cat.id) +
          '" aria-pressed="' +
          String(active) +
          '" data-active="' +
          String(active) +
          '">' +
          escapeHtml(cat.label) +
          "</button>"
        );
      })
      .join("");

    // Sort options
    var sortSel = $("sort-control");
    sortSel.innerHTML = (data.sortOptions || [])
      .map(function (opt) {
        return (
          '<option value="' +
          escapeHtml(opt.id) +
          '">' +
          escapeHtml(opt.label) +
          "</option>"
        );
      })
      .join("");
    sortSel.value = state.sortBy;

    // Estimator controls from backend catalog
    renderEstimatorStaticOptions(data.plannerCatalog);
    syncEstimatorControls();
    updateFavoriteFilterBadge();
    hydrateDraftInputs();
    updateHistoryButtons();
  }

  /* =========================================================
     6. Async Channel 1: Catalog Query (Projects & Articles)
     ========================================================= */
  function setCatalogLoading(isLoading) {
    $("query-indicator").hidden = !isLoading;
    $("catalog-async-bar").classList.toggle("active", isLoading);
    $("project-list").classList.toggle("is-loading", isLoading);
    $("article-list").classList.toggle("is-loading", isLoading);
    $("project-list").setAttribute("aria-busy", String(isLoading));
    $("article-list").setAttribute("aria-busy", String(isLoading));
  }

  function requestCatalog() {
    if (state.catalogCtrl) {
      state.catalogCtrl.abort();
    }
    var ctrl = new AbortController();
    state.catalogCtrl = ctrl;
    var seq = ++state.catalogSeq;
    setCatalogLoading(true);

    return api
      .queryCatalog(
        {
          query: state.query,
          category: state.category,
          sortBy: state.sortBy,
          favoritesOnly: state.favoritesOnly,
          favoriteIds: state.favoriteIds.slice()
        },
        { signal: ctrl.signal }
      )
      .then(function (res) {
        if (seq !== state.catalogSeq) return;
        state.projects = Array.isArray(res.projects) ? res.projects : [];
        state.articles = Array.isArray(res.articles) ? res.articles : [];

        // Keep full metadata map updated so compare panel / contact apply work even when filtered
        state.projects.forEach(function (p) {
          state.projectMap[p.id] = p;
        });

        setCatalogLoading(false);
        renderCatalogResults();
        renderCompareBar();
        renderAttachedContext();
        if (state.modalOpen) renderCompareModal();
      })
      .catch(function (err) {
        if (isAbortError(err) || seq !== state.catalogSeq) return;
        setCatalogLoading(false);
        $("result-summary").textContent = "加载失败，请重试";
      });
  }

  function renderCatalogResults() {
    var totalProj = state.projects.length;
    var totalArt = state.articles.length;
    var hasFilter =
      Boolean(state.query.trim()) ||
      state.category !== "all" ||
      state.favoritesOnly;

    var parts = ["项目 " + totalProj + " 份", "手记 " + totalArt + " 篇"];
    if (hasFilter) parts.push("已筛选");
    $("result-summary").textContent = parts.join(" · ");

    var bothEmpty = totalProj === 0 && totalArt === 0;
    $("empty-state-wrap").hidden = !bothEmpty;
    $("projects-section").hidden = bothEmpty;
    $("articles-section").hidden = bothEmpty;

    if (bothEmpty) {
      if (state.favoritesOnly && state.favoriteIds.length === 0) {
        $("empty-desc").textContent =
          "你还没有收藏任何项目。清空筛选回到全部内容后，可点击项目卡片上的“收藏”按钮加入。";
      } else if (state.query.trim()) {
        $("empty-desc").textContent =
          "未找到同时匹配“" + state.query.trim() + "”的项目或手记，试试减少关键词或点击下方推荐词。";
      } else {
        $("empty-desc").textContent =
          "当前分类或筛选条件下暂无结果，点击下方按钮即可一键恢复全部内容。";
      }
      return;
    }

    $("projects-empty-inline").hidden = totalProj > 0;
    $("articles-empty-inline").hidden = totalArt > 0;
    renderProjects();
    renderArticles();
  }

  function renderProjects() {
    var container = $("project-list");
    container.innerHTML = state.projects
      .map(function (p) {
        var isFav = state.favoriteIds.indexOf(p.id) !== -1;
        var isCmp = state.comparedIds.indexOf(p.id) !== -1;
        var metricsHtml = (p.metricList || [])
          .map(function (m) {
            return (
              '<div class="mini-metric">' +
              '<div class="mini-metric-head"><span>' +
              escapeHtml(m.axis) +
              "</span><strong>" +
              escapeHtml(m.score) +
              "</strong></div>" +
              '<div class="mini-bar-track"><div class="mini-bar-fill" style="width:' +
              Math.max(0, Math.min(100, Number(m.score) || 0)) +
              '%"></div></div>' +
              "</div>"
            );
          })
          .join("");
        var tagsHtml = (p.tags || [])
          .map(function (t) {
            return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
          })
          .join("");

        return (
          '<article class="project-card' +
          (isCmp ? " is-compared" : "") +
          '" data-testid="project-card" data-id="' +
          escapeHtml(p.id) +
          '">' +
          '<div class="card-meta-row">' +
          '<span class="badge">' +
          escapeHtml(p.categoryLabel) +
          "</span>" +
          '<span class="meta-text">' +
          escapeHtml(p.date) +
          " · " +
          escapeHtml(p.durationHint) +
          "</span>" +
          "</div>" +
          '<h3 class="card-title"><button type="button" class="card-title-btn" data-open-type="project" data-open-id="' +
          escapeHtml(p.id) +
          '">' +
          escapeHtml(p.title) +
          "</button></h3>" +
          '<p class="card-summary">' +
          escapeHtml(p.summary) +
          "</p>" +
          '<p class="card-scenario">' +
          escapeHtml(p.scenario) +
          "</p>" +
          '<div class="mini-metrics">' +
          metricsHtml +
          "</div>" +
          '<div class="tag-row">' +
          tagsHtml +
          "</div>" +
          '<div class="card-footer">' +
          '<button type="button" class="btn btn-secondary btn-sm" data-testid="project-open" data-open-type="project" data-open-id="' +
          escapeHtml(p.id) +
          '">查看方案详情</button>' +
          '<div class="card-footer-actions">' +
          '<button type="button" class="toggle-btn" data-testid="favorite-btn" data-fav-id="' +
          escapeHtml(p.id) +
          '" aria-pressed="' +
          String(isFav) +
          '" data-favorited="' +
          String(isFav) +
          '">' +
          (isFav ? "★ 已收藏" : "☆ 收藏") +
          "</button>" +
          '<button type="button" class="toggle-btn" data-testid="compare-toggle" data-cmp-id="' +
          escapeHtml(p.id) +
          '" aria-pressed="' +
          String(isCmp) +
          '" data-compared="' +
          String(isCmp) +
          '">' +
          (isCmp ? "✓ 已加入对比" : "+ 加入对比") +
          "</button>" +
          "</div>" +
          "</div>" +
          "</article>"
        );
      })
      .join("");
  }

  function renderArticles() {
    var container = $("article-list");
    container.innerHTML = state.articles
      .map(function (a) {
        var tagsHtml = (a.tags || [])
          .map(function (t) {
            return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
          })
          .join("");
        return (
          '<article class="article-card" data-testid="article-card" data-id="' +
          escapeHtml(a.id) +
          '">' +
          '<div class="card-meta-row">' +
          '<span class="badge">' +
          escapeHtml(a.category) +
          "</span>" +
          '<div class="article-meta-stats"><span>' +
          escapeHtml(a.date) +
          "</span><span>" +
          escapeHtml(a.readingMinutes) +
          " 分钟</span><span>" +
          escapeHtml(a.tocCount) +
          " 节</span></div>" +
          "</div>" +
          '<h3 class="card-title"><button type="button" class="card-title-btn" data-open-type="article" data-open-id="' +
          escapeHtml(a.id) +
          '">' +
          escapeHtml(a.title) +
          "</button></h3>" +
          '<p class="card-summary">' +
          escapeHtml(a.summary) +
          "</p>" +
          '<div class="tag-row">' +
          tagsHtml +
          "</div>" +
          '<div class="card-footer">' +
          '<button type="button" class="btn btn-secondary btn-sm" data-testid="article-open" data-open-type="article" data-open-id="' +
          escapeHtml(a.id) +
          '">阅读全文 →</button>' +
          "</div>" +
          "</article>"
        );
      })
      .join("");
  }

  function updateCategoryButtons() {
    var buttons = document.querySelectorAll("[data-testid='category-option']");
    buttons.forEach(function (btn) {
      var active = btn.getAttribute("data-category") === state.category;
      btn.setAttribute("aria-pressed", String(active));
      btn.setAttribute("data-active", String(active));
    });
  }

  function updateFavoriteFilterBadge() {
    var btn = $("btn-favorite-filter");
    btn.setAttribute("aria-pressed", String(state.favoritesOnly));
    btn.setAttribute("data-active", String(state.favoritesOnly));
    $("fav-count-badge").textContent = String(state.favoriteIds.length);
  }

  function resetAllFilters() {
    state.query = "";
    state.category = "all";
    state.favoritesOnly = false;
    $("search-input").value = "";
    $("btn-search-clear").hidden = true;
    updateCategoryButtons();
    updateFavoriteFilterBadge();
    requestCatalog();
  }

  /* =========================================================
     7. Favorites & Compare Basket / Native SVG Radar Chart
     ========================================================= */
  function toggleFavorite(id) {
    var idx = state.favoriteIds.indexOf(id);
    if (idx === -1) {
      state.favoriteIds.push(id);
      showToast("已加入收藏");
    } else {
      state.favoriteIds.splice(idx, 1);
      showToast("已取消收藏");
    }
    persist();
    updateFavoriteFilterBadge();
    if (state.favoritesOnly) {
      requestCatalog();
    } else {
      renderProjects();
    }
    syncDetailActions();
  }

  function toggleCompare(id) {
    var idx = state.comparedIds.indexOf(id);
    var prev = makeWorkbenchSnapshot();
    if (idx === -1) {
      if (state.comparedIds.length >= MAX_COMPARE) {
        showToast("最多同时对比 " + MAX_COMPARE + " 份代表项目");
        return;
      }
      state.comparedIds.push(id);
      showToast("已加入对比（" + state.comparedIds.length + "/" + MAX_COMPARE + "）");
    } else {
      state.comparedIds.splice(idx, 1);
      showToast("已移出对比");
    }
    recordWorkbenchChange(prev);
    persist();
    renderProjects();
    renderCompareBar();
    renderAttachedContext();
    syncDetailActions();
    if (state.modalOpen) {
      if (state.comparedIds.length === 0) closeCompareModal();
      else renderCompareModal();
    }
  }

  function clearCompare() {
    if (state.comparedIds.length === 0) return;
    var prev = makeWorkbenchSnapshot();
    state.comparedIds = [];
    recordWorkbenchChange(prev);
    persist();
    renderProjects();
    renderCompareBar();
    renderAttachedContext();
    syncDetailActions();
    if (state.modalOpen) closeCompareModal();
    showToast("已清空对比篮");
  }

  function getComparedProjects() {
    return state.comparedIds
      .map(function (id) {
        return state.projectMap[id] || null;
      })
      .filter(Boolean);
  }

  function ensurePersistedComparedMetadata() {
    if (state.comparedIds.length === 0) return;
    var missing = state.comparedIds.some(function (id) {
      return !state.projectMap[id];
    });
    if (!missing) return;
    api
      .queryCatalog({ category: "all", sortBy: "featured" })
      .then(function (res) {
        (res.projects || []).forEach(function (p) {
          state.projectMap[p.id] = p;
        });
        renderCompareBar();
        renderAttachedContext();
        if (state.modalOpen) renderCompareModal();
      })
      .catch(function () {});
  }

  function renderCompareBar() {
    var count = state.comparedIds.length;
    var bar = $("compare-bar");
    var visible = count > 0 && state.route.view === "catalog";
    bar.hidden = !visible;
    document.body.classList.toggle("has-compare-bar", visible);
    if (!visible) return;

    $("compare-count-pill").textContent = "已选 " + count + " / " + MAX_COMPARE;
    $("btn-compare-open").textContent = "对比 " + count + " 份方案";

    var chipsHtml = state.comparedIds
      .map(function (id) {
        var p = state.projectMap[id];
        var label = p ? p.title : id;
        return (
          '<span class="compare-chip">' +
          '<span class="compare-chip-title" title="' +
          escapeHtml(label) +
          '">' +
          escapeHtml(label) +
          "</span>" +
          '<button type="button" class="compare-chip-remove" data-remove-cmp="' +
          escapeHtml(id) +
          '" aria-label="移出 ' +
          escapeHtml(label) +
          '">×</button>' +
          "</span>"
        );
      })
      .join("");
    $("compare-bar-chips").innerHTML = chipsHtml;
  }

  function buildRadarSvgContent(items, width, height) {
    if (!items || items.length === 0) return "";
    var axes = items[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var n = axes.length;
    var cx = width / 2;
    var cy = height / 2;
    var radius = Math.min(width, height) * 0.35;
    var levels = [25, 50, 75, 100];

    function pt(angleIdx, valueRatio) {
      var angle = -Math.PI / 2 + (Math.PI * 2 * angleIdx) / n;
      return {
        x: cx + Math.cos(angle) * radius * valueRatio,
        y: cy + Math.sin(angle) * radius * valueRatio,
        angle: angle
      };
    }

    var parts = [
      "<title>代表项目量化能力维度雷达对比图</title>"
    ];

    // Concentric grid rings + diagonal scale labels (zero dot collision)
    var diagAngle = -Math.PI * 0.75;
    levels.forEach(function (lv) {
      var ratio = lv / 100;
      var poly = [];
      for (var i = 0; i < n; i++) {
        var p = pt(i, ratio);
        poly.push(p.x.toFixed(1) + "," + p.y.toFixed(1));
      }
      parts.push(
        '<polygon points="' +
          poly.join(" ") +
          '" fill="none" stroke="var(--chart-grid)" stroke-width="' +
          (lv === 100 ? "1.4" : "1") +
          '"' +
          (lv === 100 ? "" : ' stroke-dasharray="3 3"') +
          " />"
      );
      var lblR = radius * ratio * 0.71;
      parts.push(
        '<text x="' +
          (cx + Math.cos(diagAngle) * lblR - 10).toFixed(1) +
          '" y="' +
          (cy + Math.sin(diagAngle) * lblR - 4).toFixed(1) +
          '" text-anchor="end" fill="var(--ink-muted)" font-size="10.5" font-family="var(--font-mono)">' +
          lv +
          "</text>"
      );
    });

    // Spokes & well-spaced axis labels (never clipped!)
    for (var i = 0; i < n; i++) {
      var outer = pt(i, 1);
      parts.push(
        '<line x1="' +
          cx.toFixed(1) +
          '" y1="' +
          cy.toFixed(1) +
          '" x2="' +
          outer.x.toFixed(1) +
          '" y2="' +
          outer.y.toFixed(1) +
          '" stroke="var(--chart-grid)" stroke-width="1" />'
      );
      var lp = pt(i, 1.19);
      var cos = Math.cos(outer.angle);
      var sin = Math.sin(outer.angle);
      var anchor = Math.abs(cos) < 0.2 ? "middle" : cos > 0 ? "start" : "end";
      var dy = Math.abs(sin) < 0.2 ? 4 : sin > 0 ? 10 : -2;
      parts.push(
        '<text x="' +
          lp.x.toFixed(1) +
          '" y="' +
          (lp.y + dy).toFixed(1) +
          '" text-anchor="' +
          anchor +
          '" fill="var(--chart-label)" font-size="13" font-weight="600" font-family="var(--font-sans)">' +
          escapeHtml(axes[i]) +
          "</text>"
      );
    }

    // Series polygons
    items.forEach(function (item, sIdx) {
      var color = CHART_COLORS[sIdx % CHART_COLORS.length];
      var dash = CHART_DASHES[sIdx % CHART_DASHES.length];
      var polyPts = [];
      var dots = [];
      for (var j = 0; j < n; j++) {
        var val = Math.max(0, Math.min(100, Number(item.metrics && item.metrics[axes[j]]) || 0));
        var point = pt(j, val / 100);
        polyPts.push(point.x.toFixed(1) + "," + point.y.toFixed(1));
        dots.push(
          '<circle cx="' +
            point.x.toFixed(1) +
            '" cy="' +
            point.y.toFixed(1) +
            '" r="4.2" fill="' +
            color +
            '" stroke="var(--surface)" stroke-width="1.6"><title>' +
            escapeHtml(item.title + " · " + axes[j] + ": " + val) +
            "</title></circle>"
        );
      }
      parts.push(
        '<polygon points="' +
          polyPts.join(" ") +
          '" fill="' +
          color +
          '" fill-opacity="0.16" stroke="' +
          color +
          '" stroke-width="2.2"' +
          (dash ? ' stroke-dasharray="' + dash + '"' : "") +
          ' stroke-linejoin="round" />'
      );
      parts.push(dots.join(""));
    });

    return parts.join("");
  }

  function renderCompareModal() {
    var items = getComparedProjects();
    var legendEl = $("compare-chart-legend");
    var svgEl = $("compare-chart");
    var tableEl = $("compare-table");

    if (items.length === 0) {
      legendEl.innerHTML = "";
      svgEl.innerHTML = "";
      tableEl.innerHTML =
        '<tbody><tr><td style="text-align:center;padding:24px">请先在项目列表中勾选至少 1 份代表项目进行对比。</td></tr></tbody>';
      return;
    }

    legendEl.innerHTML = items
      .map(function (p, idx) {
        return (
          '<span class="chart-legend-item">' +
          '<i class="chart-swatch" style="background:' +
          CHART_COLORS[idx % CHART_COLORS.length] +
          '"></i>' +
          escapeHtml(p.title) +
          "</span>"
        );
      })
      .join("");

    svgEl.innerHTML = buildRadarSvgContent(items, 540, 360);

    var axes = items[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var headCols = items
      .map(function (p, idx) {
        return (
          '<th><div style="display:flex;align-items:flex-start;justify-content:space-between;gap:8px">' +
          '<span><i style="display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:6px;background:' +
          CHART_COLORS[idx % CHART_COLORS.length] +
          '"></i>' +
          escapeHtml(p.title) +
          "</span>" +
          '<button type="button" class="compare-chip-remove" data-remove-cmp="' +
          escapeHtml(p.id) +
          '" aria-label="移出对比">×</button></div></th>'
        );
      })
      .join("");

    function row(label, fn) {
      return "<tr><th>" + escapeHtml(label) + "</th>" + items.map(fn).join("") + "</tr>";
    }

    var metricRows = axes
      .map(function (ax) {
        var maxVal = Math.max.apply(
          null,
          items.map(function (p) {
            return Number(p.metrics && p.metrics[ax]) || 0;
          })
        );
        return row(ax, function (p) {
          var v = Number(p.metrics && p.metrics[ax]) || 0;
          var best = items.length > 1 && v === maxVal;
          return (
            '<td class="' +
            (best ? "score-best" : "") +
            '" style="font-family:var(--font-mono)">' +
            v +
            (best ? " ★" : "") +
            "</td>"
          );
        });
      })
      .join("");

    tableEl.innerHTML =
      "<thead><tr><th>对比维度</th>" +
      headCols +
      "</tr></thead><tbody>" +
      row("业务方向", function (p) {
        return '<td><span class="badge">' + escapeHtml(p.categoryLabel) + "</span></td>";
      }) +
      row("更新时间 / 周期", function (p) {
        return "<td>" + escapeHtml(p.date) + " · " + escapeHtml(p.durationHint) + "</td>";
      }) +
      row("工程复杂度", function (p) {
        return '<td style="font-family:var(--font-mono)">' + escapeHtml(p.depthScore) + " / 100</td>";
      }) +
      metricRows +
      row("适用场景", function (p) {
        return "<td>" + escapeHtml(p.scenario) + "</td>";
      }) +
      row("核心交付物", function (p) {
        return (
          "<td><ul>" +
          (p.deliverables || [])
            .map(function (d) {
              return "<li>" + escapeHtml(d) + "</li>";
            })
            .join("") +
          "</ul></td>"
        );
      }) +
      row("快捷操作", function (p) {
        return (
          '<td><button type="button" class="btn btn-secondary btn-sm" data-modal-open-detail="' +
          escapeHtml(p.id) +
          '">查看完整方案</button></td>'
        );
      }) +
      "</tbody>";
  }

  function openCompareModal(triggerEl) {
    if (state.comparedIds.length === 0) {
      showToast("请先勾选需要对比的代表项目");
      return;
    }
    $("toast").hidden = true;
    state.modalTriggerEl = triggerEl || document.activeElement;
    state.modalOpen = true;
    renderCompareModal();
    $("compare-modal-backdrop").hidden = false;
    document.body.classList.add("modal-open");
    $("compare-panel").focus();
  }

  function closeCompareModal() {
    if (!state.modalOpen) return;
    state.modalOpen = false;
    $("compare-modal-backdrop").hidden = true;
    document.body.classList.remove("modal-open");
    var origin = state.modalTriggerEl;
    state.modalTriggerEl = null;
    if (origin && document.contains(origin) && typeof origin.focus === "function") {
      origin.focus({ preventScroll: true });
    }
  }

  function trapModalFocus(e) {
    if (!state.modalOpen || e.key !== "Tab") return;
    var panel = $("compare-panel");
    var focusables = panel.querySelectorAll(
      'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    );
    if (focusables.length === 0) return;
    var first = focusables[0];
    var last = focusables[focusables.length - 1];
    if (e.shiftKey) {
      if (document.activeElement === first || document.activeElement === panel) {
        e.preventDefault();
        last.focus();
      }
    } else if (document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  }

  /* =========================================================
     8. Async Channel 2: Routing, Detail View & TOC Scroll-Spy
     ========================================================= */
  function parseHash(hashStr) {
    var h = String(hashStr || "").replace(/^#/, "");
    var m = h.match(/^(project|article)\/([^/]+)$/);
    if (m) {
      return { view: "detail", type: m[1], id: decodeURIComponent(m[2]) };
    }
    return { view: "catalog", type: null, id: null };
  }

  function navigateToDetail(type, id, triggerEl) {
    var originInfo = null;
    if (state.route.view === "catalog") {
      var selector = "";
      if (triggerEl && triggerEl.getAttribute) {
        var openType = triggerEl.getAttribute("data-open-type");
        var openId = triggerEl.getAttribute("data-open-id");
        if (openType && openId) {
          selector =
            '[data-testid="' +
            (openType === "article" ? "article-open" : "project-open") +
            '"][data-open-id="' +
            openId.replace(/"/g, '\\"') +
            '"]';
        }
      }
      originInfo = { scrollY: window.scrollY, selector: selector };
      state.originStack.push(originInfo);
    }

    var newHash = "#" + type + "/" + encodeURIComponent(id);
    if (window.location.hash !== newHash) {
      state.inAppDepth += 1;
      history.pushState({ inApp: true, type: type, id: id }, "", newHash);
    }
    applyRoute({ view: "detail", type: type, id: id }, true);
  }

  function returnToCatalog() {
    var origin = state.originStack.pop() || null;
    if (state.inAppDepth > 0) {
      state.inAppDepth -= 1;
      // Cleanly return to root hash without blindly escaping the page if opened directly
      history.replaceState({ inApp: true, view: "catalog" }, "", "#");
    } else if (window.location.hash) {
      history.replaceState({ inApp: true, view: "catalog" }, "", "#");
    }
    applyRoute({ view: "catalog", type: null, id: null }, false);

    if (origin) {
      window.scrollTo({ top: origin.scrollY, behavior: "instant" });
      if (origin.selector) {
        var target = document.querySelector(origin.selector);
        if (target && typeof target.focus === "function") {
          target.focus({ preventScroll: true });
        }
      }
    }
  }

  function applyRoute(route, scrollTop) {
    state.route = route;
    $("toast").hidden = true;
    var isDetail = route.view === "detail";
    $("catalog-view").hidden = isDetail;
    $("detail-view").hidden = !isDetail;
    $("reading-progress").hidden = !(isDetail && route.type === "article");
    renderCompareBar();

    if (!isDetail) {
      if (state.detailCtrl) {
        state.detailCtrl.abort();
        state.detailCtrl = null;
      }
      state.tocHeadings = [];
      return;
    }

    if (scrollTop) {
      window.scrollTo({ top: 0, behavior: "instant" });
    }
    loadDetail(route.type, route.id);
  }

  function loadDetail(type, id) {
    if (state.detailCtrl) {
      state.detailCtrl.abort();
    }
    var ctrl = new AbortController();
    state.detailCtrl = ctrl;
    var seq = ++state.detailSeq;

    $("detail-error").hidden = true;
    $("detail-loading").hidden = false;
    $("detail-shell").classList.add("is-loading");
    $("detail-type-badge").textContent = type === "article" ? "实测手记" : "代表项目方案";

    api
      .getDetail({ type: type, id: id }, { signal: ctrl.signal })
      .then(function (res) {
        if (seq !== state.detailSeq) return;
        $("detail-loading").hidden = true;
        $("detail-shell").classList.remove("is-loading");
        $("detail-shell").hidden = false;
        state.currentDetail = res;
        if (res.type === "project") {
          state.projectMap[res.item.id] = res.item;
          renderProjectDetail(res.item);
        } else {
          renderArticleDetail(res.item);
        }
        updateReadingProgress();
      })
      .catch(function (err) {
        if (isAbortError(err) || seq !== state.detailSeq) return;
        $("detail-loading").hidden = true;
        $("detail-shell").classList.remove("is-loading");
        $("detail-shell").hidden = true;
        $("detail-error").hidden = false;
        $("detail-error-msg").textContent = (err && err.message) || "无法读取该内容，可能已被移除。";
      });
  }

  function syncDetailActions() {
    if (
      state.route.view !== "detail" ||
      !state.currentDetail ||
      state.currentDetail.type !== "project"
    ) {
      return;
    }
    var p = state.currentDetail.item;
    var isFav = state.favoriteIds.indexOf(p.id) !== -1;
    var isCmp = state.comparedIds.indexOf(p.id) !== -1;
    $("detail-actions").innerHTML =
      '<button type="button" class="toggle-btn" data-fav-id="' +
      escapeHtml(p.id) +
      '" aria-pressed="' +
      String(isFav) +
      '" data-favorited="' +
      String(isFav) +
      '">' +
      (isFav ? "★ 已收藏" : "☆ 收藏此项目") +
      "</button>" +
      '<button type="button" class="toggle-btn" data-cmp-id="' +
      escapeHtml(p.id) +
      '" aria-pressed="' +
      String(isCmp) +
      '" data-compared="' +
      String(isCmp) +
      '">' +
      (isCmp ? "✓ 已加入对比" : "+ 加入横向对比") +
      "</button>" +
      '<button type="button" class="btn btn-primary btn-sm" id="btn-detail-to-estimator">去测算档期与预算</button>';
  }

  function renderProjectDetail(p) {
    $("detail-meta").innerHTML =
      '<span class="badge">' +
      escapeHtml(p.categoryLabel) +
      "</span>" +
      "<span>更新：" +
      escapeHtml(p.date) +
      "</span>" +
      "<span>周期参考：" +
      escapeHtml(p.durationHint) +
      "</span>" +
      "<span>工程复杂度：" +
      escapeHtml(p.depthScore) +
      " / 100</span>";
    $("detail-title").textContent = p.title;
    $("detail-summary").textContent = p.summary;
    $("detail-tags").innerHTML = (p.tags || [])
      .map(function (t) {
        return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
      })
      .join("");
    syncDetailActions();

    $("detail-toc-col").hidden = true;
    $("detail-layout").classList.remove("has-toc");
    $("article-pager").hidden = true;
    state.tocHeadings = [];

    var paragraphs = (p.detailParagraphs || [])
      .map(function (para) {
        return "<p>" + escapeHtml(para) + "</p>";
      })
      .join("");
    var deliverables = (p.deliverables || [])
      .map(function (d) {
        return "<li>" + escapeHtml(d) + "</li>";
      })
      .join("");

    $("detail-body").innerHTML =
      paragraphs +
      '<div class="project-detail-box"><h3>适用场景</h3><p style="margin:0">' +
      escapeHtml(p.scenario) +
      "</p></div>" +
      '<div class="project-detail-box"><h3>核心交付清单</h3><ul>' +
      deliverables +
      "</ul></div>" +
      '<div class="project-detail-box"><h3>架构与解耦说明</h3><p style="margin:0">' +
      escapeHtml(p.architectureNotes) +
      "</p></div>" +
      '<div class="detail-chart-wrap"><svg viewBox="0 0 460 310" role="img" aria-label="项目能力维度图">' +
      buildRadarSvgContent([p], 460, 310) +
      "</svg></div>";
  }

  function renderArticleDetail(a) {
    $("detail-meta").innerHTML =
      '<span class="badge">' +
      escapeHtml(a.category) +
      "</span>" +
      "<span>发布：" +
      escapeHtml(a.date) +
      "</span>" +
      "<span>约 " +
      escapeHtml(a.readingMinutes) +
      " 分钟阅读</span>";
    $("detail-title").textContent = a.title;
    $("detail-summary").textContent = a.summary;
    $("detail-tags").innerHTML = (a.tags || [])
      .map(function (t) {
        return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
      })
      .join("");
    $("detail-actions").innerHTML = "";

    // Render body HTML from trusted mock backend, wrapping every <table> in .table-scroll
    var bodyEl = $("detail-body");
    bodyEl.innerHTML = a.bodyHtml || "";
    bodyEl.querySelectorAll("table").forEach(function (tbl) {
      if (tbl.parentElement && tbl.parentElement.classList.contains("table-scroll")) {
        return;
      }
      var wrap = document.createElement("div");
      wrap.className = "table-scroll";
      tbl.parentNode.insertBefore(wrap, tbl);
      wrap.appendChild(tbl);
    });

    // TOC
    var toc = Array.isArray(a.toc) ? a.toc : [];
    var hasToc = toc.length > 0;
    $("detail-toc-col").hidden = !hasToc;
    $("detail-layout").classList.toggle("has-toc", hasToc);
    $("article-toc").innerHTML = toc
      .map(function (item, idx) {
        return (
          '<a href="#' +
          escapeHtml(item.id) +
          '" class="toc-link' +
          (idx === 0 ? " is-active" : "") +
          '" data-toc-target="' +
          escapeHtml(item.id) +
          '">' +
          escapeHtml(item.title) +
          "</a>"
        );
      })
      .join("");
    state.tocHeadings = toc
      .map(function (item) {
        return { id: item.id, el: bodyEl.querySelector("#" + CSS.escape(item.id)) };
      })
      .filter(function (x) {
        return Boolean(x.el);
      });

    // Prev / Next pager
    $("article-pager").hidden = false;
    var prevBtn = $("btn-article-prev");
    var nextBtn = $("btn-article-next");
    if (a.prevArticle && a.prevArticle.id) {
      prevBtn.disabled = false;
      prevBtn.setAttribute("data-nav-article", a.prevArticle.id);
      $("pager-prev-title").textContent = a.prevArticle.title;
    } else {
      prevBtn.disabled = true;
    }
    if (a.nextArticle && a.nextArticle.id) {
      nextBtn.disabled = false;
      nextBtn.setAttribute("data-nav-article", a.nextArticle.id);
      $("pager-next-title").textContent = a.nextArticle.title;
    } else {
      nextBtn.disabled = true;
    }
  }

  var scrollTicking = false;
  function updateReadingProgress() {
    if (state.route.view !== "detail" || state.route.type !== "article") return;
    var shell = $("detail-shell");
    if (!shell || shell.hidden) return;

    var rect = shell.getBoundingClientRect();
    var total = Math.max(1, shell.offsetHeight - window.innerHeight * 0.65);
    var scrolled = Math.max(0, Math.min(total, -rect.top + 80));
    var pct = Math.max(0, Math.min(100, (scrolled / total) * 100));
    $("reading-progress-fill").style.width = pct.toFixed(1) + "%";

    // Active TOC section highlight
    if (state.tocHeadings.length > 0) {
      var activeId = state.tocHeadings[0].id;
      for (var i = 0; i < state.tocHeadings.length; i++) {
        var h = state.tocHeadings[i];
        if (h.el.getBoundingClientRect().top <= 140) {
          activeId = h.id;
        }
      }
      document.querySelectorAll(".toc-link").forEach(function (link) {
        link.classList.toggle(
          "is-active",
          link.getAttribute("data-toc-target") === activeId
        );
      });
    }
  }

  /* =========================================================
     9. Async Channel 3: Estimator & Conflict Auto-Resolution
     ========================================================= */
  function renderEstimatorStaticOptions(catalog) {
    if (!catalog) return;

    // Modes
    $("est-modes").innerHTML = (catalog.modes || [])
      .map(function (m) {
        return (
          '<button type="button" class="mode-option" data-testid="est-type" data-mode-id="' +
          escapeHtml(m.id) +
          '" aria-pressed="false" data-active="false">' +
          '<div class="mode-top"><span class="mode-title">' +
          escapeHtml(m.label) +
          '</span><span class="mode-meta">' +
          escapeHtml(m.baseWeeks) +
          " 周 · " +
          escapeHtml(m.baseMinK) +
          "k–" +
          escapeHtml(m.baseMaxK) +
          "k</span></div>" +
          '<span class="mode-desc">' +
          escapeHtml(m.description) +
          "</span></button>"
        );
      })
      .join("");

    // Addons
    $("est-addons").innerHTML = (catalog.addons || [])
      .map(function (a) {
        return (
          '<button type="button" class="addon-option" data-testid="est-addon" data-addon-id="' +
          escapeHtml(a.id) +
          '" aria-pressed="false" data-active="false">' +
          '<span class="addon-title">' +
          escapeHtml(a.label) +
          "</span>" +
          '<span class="addon-meta">+' +
          escapeHtml(a.addWeeks) +
          " 周 · +" +
          escapeHtml(a.addMinK) +
          "k–" +
          escapeHtml(a.addMaxK) +
          "k</span></button>"
        );
      })
      .join("");

    // Scale select
    $("est-scale").innerHTML = (catalog.scales || [])
      .map(function (s) {
        var extra =
          s.weekDelta > 0
            ? "（+" + s.weekDelta + "周 · ×" + s.priceMultiplier + "）"
            : "（基准档位）";
        return (
          '<option value="' +
          escapeHtml(s.id) +
          '">' +
          escapeHtml(s.label + extra) +
          "</option>"
        );
      })
      .join("");

    // Start week select (selectableAsStart only)
    $("est-start-week").innerHTML = (catalog.calendarWeeks || [])
      .filter(function (w) {
        return w.selectableAsStart;
      })
      .map(function (w) {
        var suffix = w.busy ? " · 已约满" : " · 空闲";
        return (
          '<option value="' +
          escapeHtml(w.week) +
          '">' +
          escapeHtml(w.label + "（" + w.week + "）" + suffix) +
          "</option>"
        );
      })
      .join("");
  }

  function syncEstimatorControls() {
    document.querySelectorAll("[data-testid='est-type']").forEach(function (btn) {
      var active = btn.getAttribute("data-mode-id") === state.plan.modeId;
      btn.setAttribute("aria-pressed", String(active));
      btn.setAttribute("data-active", String(active));
    });
    document.querySelectorAll("[data-testid='est-addon']").forEach(function (btn) {
      var active = state.plan.addonIds.indexOf(btn.getAttribute("data-addon-id")) !== -1;
      btn.setAttribute("aria-pressed", String(active));
      btn.setAttribute("data-active", String(active));
    });
    $("est-scale").value = state.plan.scaleId;
    $("est-start-week").value = state.plan.startWeek;
    renderWeekStrip();
  }

  function renderWeekStrip() {
    var weeks = (state.bootstrap && state.bootstrap.plannerCatalog.calendarWeeks) || [];
    var startIdx = weeks.findIndex(function (w) {
      return w.week === state.plan.startWeek;
    });
    var totalWeeks = state.planResult ? state.planResult.totalWeeks : 0;

    $("week-strip").innerHTML = weeks
      .map(function (w, idx) {
        var inSpan = totalWeeks > 0 && startIdx >= 0 && idx >= startIdx && idx < startIdx + totalWeeks;
        var isStart = startIdx === idx;
        var isConflict = inSpan && w.busy;
        var cls = ["week-cell"];
        if (w.busy) cls.push("is-busy");
        if (inSpan) cls.push("is-in-span");
        if (isStart) cls.push("is-start");
        if (isConflict) cls.push("is-conflict");

        var statusText = isConflict
          ? "冲突"
          : w.busy
          ? "约满"
          : isStart
          ? "启动"
          : inSpan
          ? "占用"
          : "空闲";
        var shortWeek = w.week.replace(/^\d{4}-/, "");
        var title = w.label + "（" + w.week + "）" + (w.busy ? " · " + w.busyReason : " · 可排期");
        return (
          '<button type="button" class="' +
          cls.join(" ") +
          '" data-pick-week="' +
          escapeHtml(w.week) +
          '" title="' +
          escapeHtml(title) +
          '"' +
          (w.selectableAsStart ? "" : " disabled") +
          ">" +
          '<span class="wc-code">' +
          escapeHtml(shortWeek) +
          "</span>" +
          '<span class="wc-label">' +
          escapeHtml(w.label) +
          "</span>" +
          '<span class="wc-status">' +
          statusText +
          "</span></button>"
        );
      })
      .join("");
  }

  function findNearestAvailableStartWeek(totalWeeks) {
    var weeks = (state.bootstrap && state.bootstrap.plannerCatalog.calendarWeeks) || [];
    for (var i = 0; i < weeks.length; i++) {
      if (!weeks[i].selectableAsStart) break;
      if (i + totalWeeks > weeks.length) break;
      var ok = true;
      for (var j = i; j < i + totalWeeks; j++) {
        if (weeks[j].busy) {
          ok = false;
          break;
        }
      }
      if (ok) return weeks[i];
    }
    return null;
  }

  function setPlanLoading(isLoading) {
    $("plan-loading").hidden = !isLoading;
    $("plan-async-bar").classList.toggle("active", isLoading);
    $("est-result").classList.toggle("is-loading", isLoading);
  }

  function requestPlanEvaluation() {
    if (state.planCtrl) {
      state.planCtrl.abort();
    }
    var ctrl = new AbortController();
    state.planCtrl = ctrl;
    var seq = ++state.planSeq;
    setPlanLoading(true);

    return api
      .evaluatePlan(clone(state.plan), { signal: ctrl.signal })
      .then(function (res) {
        if (seq !== state.planSeq) return;
        state.planResult = res;
        setPlanLoading(false);
        renderPlanResult(res);
        renderWeekStrip();
        renderAttachedContext();
      })
      .catch(function (err) {
        if (isAbortError(err) || seq !== state.planSeq) return;
        setPlanLoading(false);
      });
  }

  function renderPlanResult(res) {
    $("est-weeks").textContent = res.totalWeeks + " 周";
    $("est-budget").textContent = res.budgetMinK + "k – " + res.budgetMaxK + "k";
    $("est-summary-line").textContent =
      res.modeLabel +
      " · " +
      res.scaleLabel +
      " · " +
      res.startWeekLabel +
      " 至 " +
      res.endWeekLabel;

    // Conflict warning & smart reschedule button
    var cBox = $("est-conflict-box");
    var hasConflict = Boolean(res.conflict && res.conflict.hasConflict);
    cBox.hidden = !hasConflict;
    if (hasConflict) {
      $("est-conflict-msg").textContent = res.conflict.message;
      var suggested = findNearestAvailableStartWeek(res.totalWeeks);
      var autoBtn = $("btn-auto-reschedule");
      var unresEl = $("conflict-unresolvable");
      if (suggested) {
        autoBtn.hidden = false;
        autoBtn.setAttribute("data-target-week", suggested.week);
        autoBtn.textContent = "一键顺延至 " + suggested.label + "（无冲突）";
        unresEl.hidden = true;
      } else {
        autoBtn.hidden = true;
        unresEl.hidden = false;
        unresEl.textContent =
          "当前 14 周窗口内暂无连续 " + res.totalWeeks + " 周空闲档期，请酌情减少附加模块或调低规模。";
      }
    }

    // Milestones
    $("est-milestones").innerHTML = (res.milestones || [])
      .map(function (m) {
        return (
          '<li class="milestone-item">' +
          '<div class="ms-top"><span class="ms-phase">' +
          escapeHtml(m.phase) +
          " · " +
          escapeHtml(m.weeks) +
          ' 周</span><span class="ms-range">' +
          escapeHtml(m.weekRangeLabel) +
          "</span></div>" +
          '<div class="ms-title">' +
          escapeHtml(m.title) +
          "</div>" +
          '<p class="ms-deliverable">交付物：' +
          escapeHtml(m.deliverable) +
          "</p></li>"
        );
      })
      .join("");
  }

  function mutatePlan(mutator) {
    var prev = makeWorkbenchSnapshot();
    mutator(state.plan);
    state.plan = normalizePlan(state.plan, state.defaultPlan);
    recordWorkbenchChange(prev);
    persist();
    syncEstimatorControls();
    requestPlanEvaluation();
  }

  function rescheduleToNearestFree() {
    if (!state.planResult) return;
    var suggested = findNearestAvailableStartWeek(state.planResult.totalWeeks);
    if (!suggested) {
      showToast("当前 14 周内暂无足够的连续空闲周次");
      return;
    }
    mutatePlan(function (p) {
      p.startWeek = suggested.week;
    });
    showToast("已顺延至 " + suggested.label + "（无档期冲突）");
  }

  /* =========================================================
     10. Contact Form, Non-Destructive Apply & Fault Recovery
     ========================================================= */
  function hydrateDraftInputs() {
    $("contact-name").value = state.draft.name;
    $("contact-email").value = state.draft.email;
    $("contact-message").value = state.draft.message;
    updateMessageCounter();
    renderAttachedContext();
  }

  function updateMessageCounter() {
    var len = ($("contact-message").value || "").length;
    var el = $("message-counter");
    el.textContent = len + " / 500";
    el.classList.toggle("is-warn", len >= 440 && len <= 500);
    el.classList.toggle("is-over", len > 500);
  }

  function renderAttachedContext() {
    var cmpItems = getComparedProjects();
    if (cmpItems.length > 0) {
      $("attached-projects").textContent = cmpItems
        .map(function (p) {
          return p.title;
        })
        .join(" / ");
    } else if (state.comparedIds.length > 0) {
      $("attached-projects").textContent = "已选 " + state.comparedIds.length + " 份项目";
    } else {
      $("attached-projects").textContent = "暂未选择对比项目";
    }

    var res = state.planResult;
    if (state.draft.planAttached && res) {
      var addonText =
        res.addonLabels && res.addonLabels.length > 0
          ? " + " + res.addonLabels.join("、")
          : "";
      $("attached-plan").textContent =
        res.modeLabel +
        addonText +
        "｜" +
        res.scaleLabel +
        "｜" +
        res.startWeekLabel +
        "起共 " +
        res.totalWeeks +
        " 周（" +
        res.budgetMinK +
        "k–" +
        res.budgetMaxK +
        "k）";
      $("attached-conflict-note").hidden = !(res.conflict && res.conflict.hasConflict);
    } else {
      $("attached-plan").textContent = "尚未带入测算方案";
      $("attached-conflict-note").hidden = true;
    }
  }

  function buildContextBlockText() {
    var lines = [];
    var cmpItems = getComparedProjects();
    if (cmpItems.length > 0) {
      lines.push(
        "参考对比项目：" +
          cmpItems
            .map(function (p) {
              return p.title;
            })
            .join(" / ")
      );
    }
    var res = state.planResult;
    if (res) {
      var addons =
        res.addonLabels && res.addonLabels.length > 0
          ? "；附加：" + res.addonLabels.join("、")
          : "";
      var conflictTag =
        res.conflict && res.conflict.hasConflict ? "（注意：当前档期存在冲突）" : "";
      lines.push(
        "意向排期：" +
          res.modeLabel +
          addons +
          "｜" +
          res.scaleLabel +
          "｜" +
          res.startWeekLabel +
          "启动，共" +
          res.totalWeeks +
          "周，预算 " +
          res.budgetMinK +
          "k–" +
          res.budgetMaxK +
          "k" +
          conflictTag
      );
    }
    return PLAN_BLOCK_START + "\n" + lines.join("\n") + "\n" + PLAN_BLOCK_END;
  }

  function applyWorkbenchToContact() {
    state.draft.planAttached = true;
    var existing = $("contact-message").value || "";
    var block = buildContextBlockText();

    // Non-destructively replace ONLY a previous auto-generated block, keeping visitor notes intact
    var blockRegex = /【意向方案】[\s\S]*?【\/意向方案】/;
    var nextMsg = "";
    if (blockRegex.test(existing)) {
      nextMsg = existing.replace(blockRegex, block);
    } else if (existing.trim().length > 0) {
      nextMsg = existing.trimEnd() + "\n\n" + block;
    } else {
      nextMsg = block + "\n补充需求：";
    }

    if (nextMsg.length > 500) {
      var preserved = existing.replace(blockRegex, "").trim();
      var avail = Math.max(0, 500 - preserved.length - 4);
      nextMsg = avail >= 24 ? preserved + "\n\n" + block.slice(0, avail) : preserved.slice(0, 500);
      showToast("已保留原有留言并尽量合并方案摘要（500 字上限）");
    } else {
      showToast("已将对比项目与排期方案非破坏带入咨询单");
    }

    $("contact-message").value = nextMsg;
    state.draft.message = nextMsg;
    persist();
    updateMessageCounter();
    clearFieldError("message");
    renderAttachedContext();

    // Show form if user previously viewed a receipt
    $("contact-form").hidden = false;
    $("contact-receipt").hidden = true;

    $("contact-section").scrollIntoView({ behavior: "smooth", block: "start" });
    setTimeout(function () {
      if (!$("contact-name").value.trim()) $("contact-name").focus({ preventScroll: true });
      else if (!$("contact-email").value.trim()) $("contact-email").focus({ preventScroll: true });
      else $("contact-message").focus({ preventScroll: true });
    }, 260);
  }

  function setFieldError(field, msg) {
    state.formErrors[field] = msg || "";
    var input = $("contact-" + field);
    var errEl = $("err-" + field);
    if (input) input.classList.toggle("is-invalid", Boolean(msg));
    if (errEl) {
      errEl.textContent = msg || "";
      errEl.hidden = !msg;
    }
  }

  function clearFieldError(field) {
    if (!state.formErrors[field]) return;
    setFieldError(field, "");
    if (
      state.bannerErrorCode === "VALIDATION_ERROR" &&
      !state.formErrors.name &&
      !state.formErrors.email &&
      !state.formErrors.message
    ) {
      hideBannerError();
    }
  }

  function showBannerError(msg, code, retryable) {
    state.bannerErrorCode = code || "ERROR";
    var banner = $("contact-error");
    banner.textContent = msg;
    banner.classList.toggle("is-retryable", Boolean(retryable));
    banner.hidden = false;
  }

  function hideBannerError() {
    state.bannerErrorCode = "";
    var banner = $("contact-error");
    banner.textContent = "";
    banner.classList.remove("is-retryable");
    banner.hidden = true;
  }

  function validateFieldLocal(field) {
    var val = ($("contact-" + field).value || "").trim();
    if (field === "name" && val.length >= 1 && val.length <= 60) {
      clearFieldError("name");
    } else if (field === "email" && /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(val)) {
      clearFieldError("email");
    } else if (field === "message" && val.length >= 10 && val.length <= 500) {
      clearFieldError("message");
    }
  }

  function handleContactSubmit(e) {
    e.preventDefault();
    if (state.isSubmitting) return;

    var name = ($("contact-name").value || "").trim();
    var email = ($("contact-email").value || "").trim();
    var message = ($("contact-message").value || "").trim();

    state.draft.name = name;
    state.draft.email = email;
    state.draft.message = message;
    persist();

    // Acquire concurrency lock immediately
    state.isSubmitting = true;
    var btn = $("btn-contact-submit");
    btn.disabled = true;
    btn.textContent = "正在提交…";

    var payload = {
      name: name,
      email: email,
      message: message,
      comparedProjectIds: state.comparedIds.slice(),
      planSnapshot: state.draft.planAttached ? clone(state.plan) : undefined
    };

    api
      .submitInquiry(payload)
      .then(function (receipt) {
        hideBannerError();
        setFieldError("name", "");
        setFieldError("email", "");
        setFieldError("message", "");
        state.retryMode = false;

        $("receipt-id").textContent = receipt.inquiryId;
        $("receipt-time").textContent = receipt.receivedAt;
        $("receipt-summary").textContent = receipt.formattedSummary;
        $("contact-form").hidden = true;
        $("contact-receipt").hidden = false;

        // Archive draft only AFTER receipt is confirmed
        state.draft = { name: "", email: "", message: "", planAttached: false };
        persist();
        renderAttachedContext();
        showToast("咨询单已提交，回执编号 " + receipt.inquiryId);
      })
      .catch(function (err) {
        var code = (err && err.code) || "ERROR";
        var msg = (err && err.message) || "提交失败，请稍后重试。";
        var retryable = Boolean(err && err.retryable);

        if (code === "VALIDATION_ERROR") {
          var field = err.field;
          if (field === "name" || field === "email" || field === "message") {
            setFieldError(field, msg);
            var el = $("contact-" + field);
            if (el) el.focus();
          }
          showBannerError(msg, code, false);
        } else if (code === "SCHEDULE_CONFLICT") {
          showBannerError(msg, code, false);
          renderAttachedContext();
        } else if (code === "SERVICE_BUSY" || retryable) {
          state.retryMode = true;
          showBannerError(msg, code, true);
        } else {
          showBannerError(msg, code, false);
        }
      })
      .finally(function () {
        state.isSubmitting = false;
        btn.disabled = false;
        btn.textContent = state.retryMode ? "重试提交咨询单" : "提交合作咨询单";
      });
  }

  function copyTextSyncFallback(text) {
    var copied = false;
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      copied = document.execCommand("copy");
      document.body.removeChild(ta);
    } catch (_e) {}
    return copied;
  }

  var copyResetTimer = null;
  function handleCopyWithInstantFeedback(btn, text, doneLabel, defaultLabel) {
    // Synchronous optimistic feedback within <10ms
    btn.textContent = doneLabel;
    if (copyResetTimer) clearTimeout(copyResetTimer);
    copyResetTimer = setTimeout(function () {
      btn.textContent = defaultLabel;
    }, 2400);

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).catch(function () {
        copyTextSyncFallback(text);
      });
    } else {
      copyTextSyncFallback(text);
    }
    showToast(doneLabel);
  }

  /* =========================================================
     11. Event Wiring
     ========================================================= */
  function bindEvents() {
    // Theme toggle
    $("btn-theme").addEventListener("click", function () {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });

    // Brand home link
    $("brand-home").addEventListener("click", function (e) {
      if (state.route.view === "detail") {
        e.preventDefault();
        returnToCatalog();
      }
    });

    // Undo / Redo buttons
    $("btn-undo").addEventListener("click", undoWorkbench);
    $("btn-redo").addEventListener("click", redoWorkbench);

    // Search input (immediate abort+refetch for zero stale lag)
    $("search-input").addEventListener("input", function (e) {
      state.query = e.target.value;
      $("btn-search-clear").hidden = !state.query;
      requestCatalog();
    });

    $("btn-search-clear").addEventListener("click", function () {
      state.query = "";
      $("search-input").value = "";
      $("btn-search-clear").hidden = true;
      $("search-input").focus();
      requestCatalog();
    });

    // Category filter
    $("category-filter").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-testid='category-option']");
      if (!btn) return;
      var nextCat = btn.getAttribute("data-category");
      if (nextCat === state.category) return;
      state.category = nextCat;
      updateCategoryButtons();
      requestCatalog();
    });

    // Favorite filter
    $("btn-favorite-filter").addEventListener("click", function () {
      state.favoritesOnly = !state.favoritesOnly;
      updateFavoriteFilterBadge();
      requestCatalog();
    });

    // Sort control
    $("sort-control").addEventListener("change", function (e) {
      state.sortBy = e.target.value;
      requestCatalog();
    });

    // Empty state reset & suggestions
    $("btn-empty-reset").addEventListener("click", resetAllFilters);
    $("btn-projects-inline-reset").addEventListener("click", resetAllFilters);
    $("btn-articles-inline-reset").addEventListener("click", function () {
      state.query = "";
      $("search-input").value = "";
      $("btn-search-clear").hidden = true;
      requestCatalog();
    });
    $("empty-state").addEventListener("click", function (e) {
      var chip = e.target.closest("[data-suggest]");
      if (!chip) return;
      var term = chip.getAttribute("data-suggest");
      state.query = term;
      state.category = "all";
      state.favoritesOnly = false;
      $("search-input").value = term;
      $("btn-search-clear").hidden = false;
      updateCategoryButtons();
      updateFavoriteFilterBadge();
      requestCatalog();
    });

    // Delegated clicks for cards, detail actions, compare chips
    document.addEventListener("click", function (e) {
      var favBtn = e.target.closest("[data-fav-id]");
      if (favBtn) {
        toggleFavorite(favBtn.getAttribute("data-fav-id"));
        return;
      }

      var cmpBtn = e.target.closest("[data-cmp-id]");
      if (cmpBtn) {
        toggleCompare(cmpBtn.getAttribute("data-cmp-id"));
        return;
      }

      var remBtn = e.target.closest("[data-remove-cmp]");
      if (remBtn) {
        toggleCompare(remBtn.getAttribute("data-remove-cmp"));
        return;
      }

      var openBtn = e.target.closest("[data-open-id][data-open-type]");
      if (openBtn) {
        navigateToDetail(
          openBtn.getAttribute("data-open-type"),
          openBtn.getAttribute("data-open-id"),
          openBtn
        );
        return;
      }

      var modalDetailBtn = e.target.closest("[data-modal-open-detail]");
      if (modalDetailBtn) {
        var pid = modalDetailBtn.getAttribute("data-modal-open-detail");
        closeCompareModal();
        navigateToDetail("project", pid, null);
        return;
      }

      if (e.target.closest("#btn-detail-to-estimator")) {
        returnToCatalog();
        setTimeout(function () {
          $("estimator-section").scrollIntoView({ behavior: "smooth", block: "start" });
        }, 60);
        return;
      }

      var tocLink = e.target.closest("[data-toc-target]");
      if (tocLink) {
        e.preventDefault();
        var targetId = tocLink.getAttribute("data-toc-target");
        var heading = $("detail-body").querySelector("#" + CSS.escape(targetId));
        if (heading) {
          heading.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      }
    });

    // Detail view buttons
    $("btn-detail-back").addEventListener("click", returnToCatalog);
    $("btn-detail-error-back").addEventListener("click", returnToCatalog);
    $("btn-detail-copy-link").addEventListener("click", function () {
      handleCopyWithInstantFeedback(
        $("btn-detail-copy-link"),
        window.location.href,
        "已复制链接",
        "复制本文链接"
      );
    });
    $("btn-article-prev").addEventListener("click", function () {
      var id = this.getAttribute("data-nav-article");
      if (id) navigateToDetail("article", id, null);
    });
    $("btn-article-next").addEventListener("click", function () {
      var id = this.getAttribute("data-nav-article");
      if (id) navigateToDetail("article", id, null);
    });

    // Compare bar & modal
    $("btn-compare-clear").addEventListener("click", clearCompare);
    $("btn-compare-open").addEventListener("click", function () {
      openCompareModal(this);
    });
    $("btn-compare-close").addEventListener("click", closeCompareModal);
    $("btn-compare-done").addEventListener("click", closeCompareModal);
    $("btn-compare-to-plan").addEventListener("click", function () {
      closeCompareModal();
      $("estimator-section").scrollIntoView({ behavior: "smooth", block: "start" });
    });
    $("compare-modal-backdrop").addEventListener("click", function (e) {
      if (e.target === this) closeCompareModal();
    });

    // Estimator controls
    $("est-modes").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-mode-id]");
      if (!btn) return;
      var modeId = btn.getAttribute("data-mode-id");
      if (modeId === state.plan.modeId) return;
      mutatePlan(function (p) {
        p.modeId = modeId;
      });
    });

    $("est-addons").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-addon-id]");
      if (!btn) return;
      var addonId = btn.getAttribute("data-addon-id");
      mutatePlan(function (p) {
        var i = p.addonIds.indexOf(addonId);
        if (i === -1) p.addonIds.push(addonId);
        else p.addonIds.splice(i, 1);
      });
    });

    $("est-scale").addEventListener("change", function (e) {
      mutatePlan(function (p) {
        p.scaleId = e.target.value;
      });
    });

    $("est-start-week").addEventListener("change", function (e) {
      mutatePlan(function (p) {
        p.startWeek = e.target.value;
      });
    });

    $("week-strip").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-pick-week]");
      if (!btn || btn.disabled) return;
      var week = btn.getAttribute("data-pick-week");
      if (week === state.plan.startWeek) return;
      mutatePlan(function (p) {
        p.startWeek = week;
      });
    });

    $("btn-auto-reschedule").addEventListener("click", rescheduleToNearestFree);
    $("btn-attached-fix").addEventListener("click", rescheduleToNearestFree);

    $("btn-est-reset").addEventListener("click", function () {
      if (!state.defaultPlan) return;
      mutatePlan(function (p) {
        p.modeId = state.defaultPlan.modeId;
        p.addonIds = state.defaultPlan.addonIds.slice();
        p.scaleId = state.defaultPlan.scaleId;
        p.startWeek = state.defaultPlan.startWeek;
      });
      showToast("已重置为默认测算配置");
    });

    $("btn-apply-to-contact").addEventListener("click", applyWorkbenchToContact);

    // Contact form
    $("contact-name").addEventListener("input", function (e) {
      state.draft.name = e.target.value;
      persist();
      validateFieldLocal("name");
    });
    $("contact-email").addEventListener("input", function (e) {
      state.draft.email = e.target.value;
      persist();
      validateFieldLocal("email");
    });
    $("contact-message").addEventListener("input", function (e) {
      state.draft.message = e.target.value;
      persist();
      updateMessageCounter();
      validateFieldLocal("message");
    });

    $("contact-form").addEventListener("submit", handleContactSubmit);

    $("btn-contact-clear-draft").addEventListener("click", function () {
      state.draft = { name: "", email: "", message: "", planAttached: false };
      persist();
      hydrateDraftInputs();
      setFieldError("name", "");
      setFieldError("email", "");
      setFieldError("message", "");
      hideBannerError();
      state.retryMode = false;
      $("btn-contact-submit").textContent = "提交合作咨询单";
      showToast("已清空表单草稿");
    });

    $("btn-contact-copy").addEventListener("click", function () {
      handleCopyWithInstantFeedback(
        $("btn-contact-copy"),
        $("receipt-summary").textContent || "",
        "已复制回执摘要",
        "复制回执摘要"
      );
    });

    $("btn-new-inquiry").addEventListener("click", function () {
      $("contact-receipt").hidden = true;
      $("contact-form").hidden = false;
      hydrateDraftInputs();
      hideBannerError();
      $("contact-name").focus();
    });

    // Global keyboard shortcuts (never hijack native undo inside inputs!)
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && state.modalOpen) {
        e.preventDefault();
        closeCompareModal();
        return;
      }

      if (state.modalOpen && e.key === "Tab") {
        trapModalFocus(e);
        return;
      }

      if ((e.ctrlKey || e.metaKey) && !e.altKey && !isEditableTarget(e.target)) {
        var key = String(e.key || "").toLowerCase();
        if (key === "z" && !e.shiftKey) {
          e.preventDefault();
          undoWorkbench();
        } else if ((key === "z" && e.shiftKey) || key === "y") {
          e.preventDefault();
          redoWorkbench();
        }
      }
    });

    // Browser history sync
    window.addEventListener("popstate", function () {
      var parsed = parseHash(window.location.hash);
      applyRoute(parsed, parsed.view === "detail");
    });

    // Reading progress scroll spy (single passive tick, no infinite rAF!)
    window.addEventListener(
      "scroll",
      function () {
        if (scrollTicking || state.route.view !== "detail") return;
        scrollTicking = true;
        window.requestAnimationFrame(function () {
          scrollTicking = false;
          updateReadingProgress();
        });
      },
      { passive: true }
    );
  }

  /* =========================================================
     12. Init
     ========================================================= */
  function init() {
    applyTheme(state.theme);
    bindEvents();

    api
      .getBootstrap()
      .then(function (data) {
        renderBootstrap(data);
        var initialRoute = parseHash(window.location.hash);
        if (initialRoute.view === "detail") {
          applyRoute(initialRoute, true);
        }
        // Always load catalog so project metadata & list are ready immediately
        requestCatalog().then(function () {
          ensurePersistedComparedMetadata();
        });
        requestPlanEvaluation();
      })
      .catch(function () {
        $("result-summary").textContent = "初始化模拟后端失败，请刷新重试。";
      });
  }

  init();
})();

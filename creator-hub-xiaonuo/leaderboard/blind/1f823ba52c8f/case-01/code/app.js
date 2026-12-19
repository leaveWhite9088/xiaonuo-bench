/* ==========================================================================
 * 林澈 · 个人顾问主页与选型排期工作台（app.js）
 * 零外网依赖 · 全异步竞态防护 · 14周忙闲避冲突 · 不可变撤销栈 · 原生SVG对比图
 * ========================================================================== */
(function initLincheApp() {
  "use strict";

  var API = window.LincheMockAPI;
  var STORAGE_KEY = "linche_workbench_state_v1";
  var PLAN_MARKER_START = "【已关联意向方案】";
  var PLAN_MARKER_END = "【以上为工作台自动附带】";
  var MAX_COMPARE = 3;
  var MAX_HISTORY = 40;

  var CHART_COLORS = [
    { varName: "--chart-c1", fallback: "#1d4e5f" },
    { varName: "--chart-c2", fallback: "#b85d38" },
    { varName: "--chart-c3", fallback: "#2d7a5e" }
  ];

  // ------------------------------------------------------------------------
  // DOM Helpers
  // ------------------------------------------------------------------------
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

  function deepClone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function isTextEditable(el) {
    if (!el || el.nodeType !== 1) return false;
    var tag = el.tagName;
    if (tag === "TEXTAREA" || tag === "SELECT") return true;
    if (tag === "INPUT") {
      var type = (el.type || "").toLowerCase();
      return type !== "checkbox" && type !== "radio" && type !== "button" && type !== "submit" && type !== "reset";
    }
    return Boolean(el.isContentEditable);
  }

  function readStorage() {
    try {
      var raw = window.localStorage.getItem(STORAGE_KEY);
      if (!raw) return null;
      var parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_) {
      return null;
    }
  }

  function writeStorage() {
    try {
      var payload = {
        theme: state.theme,
        favorites: state.favorites,
        comparedIds: state.comparedIds,
        plan: state.plan,
        draft: state.draft
      };
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(payload));
    } catch (_) {
      // 隐私模式或存储受限时静默降级
    }
  }

  function normalizePlan(plan, bootstrap) {
    var def = bootstrap.defaultPlan;
    var cat = bootstrap.plannerCatalog;
    var validMode = cat.modes.some(function (m) { return m.id === plan.modeId; }) ? plan.modeId : def.modeId;
    var validScale = cat.scales.some(function (s) { return s.id === plan.scaleId; }) ? plan.scaleId : def.scaleId;
    var startWeeks = cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; });
    var validStart = startWeeks.some(function (w) { return w.week === plan.startWeek; })
      ? plan.startWeek
      : (startWeeks[0] ? startWeeks[0].week : def.startWeek);
    var addonSet = new Set(cat.addons.map(function (a) { return a.id; }));
    var validAddons = Array.isArray(plan.addonIds)
      ? Array.from(new Set(plan.addonIds.filter(function (id) { return addonSet.has(id); }))).sort()
      : [];
    return {
      modeId: validMode,
      addonIds: validAddons,
      scaleId: validScale,
      startWeek: validStart
    };
  }

  function snapshotWorkbench() {
    return deepClone({
      comparedIds: state.comparedIds,
      plan: state.plan
    });
  }

  function snapshotsEqual(a, b) {
    if (!a || !b) return false;
    return JSON.stringify(a) === JSON.stringify(b);
  }

  // ------------------------------------------------------------------------
  // State
  // ------------------------------------------------------------------------
  var saved = readStorage() || {};

  var state = {
    theme: saved.theme === "dark" ? "dark" : "light",
    bootstrap: null,
    projectsAll: new Map(), // id -> summary 缓存，便于对比栏/表单回显
    projects: [],
    articles: [],

    query: "",
    category: "all",
    sortBy: "featured",
    favoritesOnly: false,
    favorites: Array.isArray(saved.favorites) ? Array.from(new Set(saved.favorites)) : [],

    comparedIds: Array.isArray(saved.comparedIds) ? Array.from(new Set(saved.comparedIds)).slice(0, MAX_COMPARE) : [],
    plan: saved.plan && typeof saved.plan === "object"
      ? deepClone(saved.plan)
      : null,
    planEval: null,

    undoStack: [],
    redoStack: [],

    route: { view: "catalog", type: null, id: null },
    detailData: null,
    savedScrollY: 0,
    compareModalOpen: false,
    compareTriggerEl: null,

    draft: saved.draft && typeof saved.draft === "object"
      ? {
          name: typeof saved.draft.name === "string" ? saved.draft.name : "",
          email: typeof saved.draft.email === "string" ? saved.draft.email : "",
          message: typeof saved.draft.message === "string" ? saved.draft.message : ""
        }
      : { name: "", email: "", message: "" },
    formErrors: { name: "", email: "", message: "", banner: "" },
    submitting: false,
    lastSubmitErrorCode: null,
    receipt: null,

    // 独立异步竞态控制器
    channels: {
      catalog: { seq: 0, controller: null },
      detail: { seq: 0, controller: null },
      plan: { seq: 0, controller: null }
    }
  };

  var toastTimer = null;
  var searchDebounceTimer = null;
  var copyFeedbackTimer = null;
  var tocObserver = null;

  // ------------------------------------------------------------------------
  // Toast & Theme
  // ------------------------------------------------------------------------
  function showToast(message) {
    var el = $("toast");
    if (!el) return;
    el.textContent = message;
    el.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.hidden = true;
    }, 2400);
  }

  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    var label = $("theme-label");
    if (label) {
      label.textContent = state.theme === "dark" ? "浅色" : "深色";
    }
    var toggleBtn = $("btn-theme-toggle");
    if (toggleBtn) {
      toggleBtn.setAttribute("aria-label", state.theme === "dark" ? "切换为浅色主题" : "切换为深色主题");
      toggleBtn.setAttribute("aria-pressed", state.theme === "dark" ? "true" : "false");
    }
    writeStorage();
    if (state.compareModalOpen) {
      renderCompareChart();
    }
  }

  // ------------------------------------------------------------------------
  // Async Channel Helper (AbortController + Generation Seq Guard)
  // ------------------------------------------------------------------------
  function beginChannel(name) {
    var ch = state.channels[name];
    if (ch.controller) {
      try { ch.controller.abort(); } catch (_) {}
    }
    var seq = ++ch.seq;
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    ch.controller = controller;
    return {
      seq: seq,
      signal: controller ? controller.signal : undefined,
      isCurrent: function () {
        return ch.seq === seq && (!controller || !controller.signal.aborted);
      }
    };
  }

  function isAbortError(err) {
    return Boolean(err && (err.name === "AbortError" || err.code === "ABORT_ERR" || err.code === "ABORTED"));
  }

  // ------------------------------------------------------------------------
  // History (Undo / Redo)
  // ------------------------------------------------------------------------
  function updateHistoryButtons() {
    var undoBtn = $("btn-undo");
    var redoBtn = $("btn-redo");
    if (undoBtn) undoBtn.disabled = state.undoStack.length === 0;
    if (redoBtn) redoBtn.disabled = state.redoStack.length === 0;
  }

  function commitWorkbenchChange(mutator) {
    var before = snapshotWorkbench();
    mutator();
    var after = snapshotWorkbench();
    if (snapshotsEqual(before, after)) return false;
    state.undoStack.push(before);
    if (state.undoStack.length > MAX_HISTORY) {
      state.undoStack.shift();
    }
    state.redoStack = [];
    updateHistoryButtons();
    writeStorage();
    return true;
  }

  function applyWorkbenchSnapshot(snap) {
    var prevPlanKey = JSON.stringify(state.plan);
    state.comparedIds = Array.isArray(snap.comparedIds) ? snap.comparedIds.slice(0, MAX_COMPARE) : [];
    if (state.bootstrap) {
      state.plan = normalizePlan(snap.plan, state.bootstrap);
    } else {
      state.plan = deepClone(snap.plan);
    }
    writeStorage();
    renderProjects();
    renderCompareBar();
    if (state.compareModalOpen) {
      if (state.comparedIds.length === 0) {
        closeCompareModal();
      } else {
        renderCompareModal();
      }
    }
    renderEstimatorControls();
    updateAttachedPreviews();
    if (JSON.stringify(state.plan) !== prevPlanKey) {
      requestEvaluatePlan();
    }
    if (state.route.view === "detail" && state.route.type === "project") {
      updateDetailProjectActions();
    }
  }

  function handleUndo() {
    if (state.undoStack.length === 0) return;
    var current = snapshotWorkbench();
    var prev = state.undoStack.pop();
    state.redoStack.push(current);
    updateHistoryButtons();
    applyWorkbenchSnapshot(prev);
    showToast("已撤销上一步工作台操作");
  }

  function handleRedo() {
    if (state.redoStack.length === 0) return;
    var current = snapshotWorkbench();
    var next = state.redoStack.pop();
    state.undoStack.push(current);
    updateHistoryButtons();
    applyWorkbenchSnapshot(next);
    showToast("已重做工作台操作");
  }

  // ------------------------------------------------------------------------
  // Bootstrap & Hero Rendering
  // ------------------------------------------------------------------------
  function renderBootstrap() {
    var boot = state.bootstrap;
    if (!boot) return;
    var p = boot.profile;

    $("header-brand-name").textContent = p.name;
    $("header-brand-sub").textContent = "应用研究与工程顾问";
    $("hero-location").textContent = p.location;
    $("hero-tagline").textContent = p.tagline;
    $("hero-role").textContent = p.title;
    $("hero-bio").textContent = p.bio;
    $("hero-studio").textContent = p.studio;
    $("hero-email").textContent = p.contactEmail;
    $("demo-notice-text").textContent = p.demoNotice;

    $("contact-email-display").textContent = p.contactEmail;
    $("contact-email-note").textContent = p.contactEmailNote;
    $("footer-studio").textContent = p.studio;
    $("footer-email").textContent = p.contactEmail;
    $("footer-demo-note").textContent = p.demoNotice + "（" + p.contactEmailNote + "）";

    var metricsEl = $("hero-metrics");
    metricsEl.innerHTML = p.metrics.map(function (m) {
      return (
        '<div class="metric-row">' +
          "<dt>" + escapeHtml(m.label) + "</dt>" +
          "<dd>" + escapeHtml(m.value) + "</dd>" +
        "</div>"
      );
    }).join("");

    // 分类筛选
    var catWrap = $("category-filter");
    catWrap.innerHTML = boot.categories.map(function (c) {
      var active = state.category === c.id;
      return (
        '<button type="button" class="chip-btn" data-testid="category-option" data-category="' + escapeHtml(c.id) + '" ' +
        'aria-pressed="' + (active ? "true" : "false") + '" data-active="' + (active ? "true" : "false") + '">' +
        escapeHtml(c.label) +
        "</button>"
      );
    }).join("");

    // 排序选项
    var sortEl = $("sort-control");
    sortEl.innerHTML = boot.sortOptions.map(function (s) {
      return '<option value="' + escapeHtml(s.id) + '">' + escapeHtml(s.label) + "</option>";
    }).join("");
    sortEl.value = state.sortBy;

    // 规模档位与启动周
    var scaleEl = $("est-scale");
    scaleEl.innerHTML = boot.plannerCatalog.scales.map(function (s) {
      return '<option value="' + escapeHtml(s.id) + '">' + escapeHtml(s.label) + "</option>";
    }).join("");

    var startEl = $("est-start-week");
    var selectable = boot.plannerCatalog.calendarWeeks.filter(function (w) { return w.selectableAsStart; });
    startEl.innerHTML = selectable.map(function (w) {
      var status = w.busy ? "（该周已占用）" : "（空闲）";
      return '<option value="' + escapeHtml(w.week) + '">' + escapeHtml(w.label + " " + status) + "</option>";
    }).join("");

    renderEstimatorControls();
  }

  // ------------------------------------------------------------------------
  // Catalog Query & Rendering
  // ------------------------------------------------------------------------
  function setCatalogLoading(loading) {
    var bar = $("catalog-loading-bar");
    if (bar) bar.hidden = !loading;
    var projList = $("project-list");
    var artList = $("article-list");
    if (projList) projList.classList.toggle("is-refreshing", loading);
    if (artList) artList.classList.toggle("is-refreshing", loading);
  }

  function requestCatalog() {
    var token = beginChannel("catalog");
    setCatalogLoading(true);
    var params = {
      query: state.query,
      category: state.category,
      sortBy: state.sortBy,
      favoritesOnly: state.favoritesOnly,
      favoriteIds: state.favorites.slice()
    };

    return API.queryCatalog(params, { signal: token.signal })
      .then(function (res) {
        if (!token.isCurrent()) return;
        state.projects = res.projects || [];
        state.articles = res.articles || [];
        state.projects.forEach(function (proj) {
          state.projectsAll.set(proj.id, proj);
        });
        setCatalogLoading(false);
        renderCatalogStatus();
        renderProjects();
        renderArticles();
        renderEmptyState();
        renderCompareBar();
        updateAttachedPreviews();
      })
      .catch(function (err) {
        if (isAbortError(err) || !token.isCurrent()) return;
        setCatalogLoading(false);
        $("catalog-status").textContent = "加载失败，请稍后重试";
      });
  }

  function renderFilterStates() {
    var buttons = document.querySelectorAll("[data-testid='category-option']");
    buttons.forEach(function (btn) {
      var active = btn.getAttribute("data-category") === state.category;
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      btn.setAttribute("data-active", active ? "true" : "false");
    });

    var favBtn = $("btn-favorite-filter");
    if (favBtn) {
      favBtn.setAttribute("aria-pressed", state.favoritesOnly ? "true" : "false");
      favBtn.setAttribute("data-active", state.favoritesOnly ? "true" : "false");
    }
    var favCount = $("favorite-count");
    if (favCount) {
      favCount.textContent = String(state.favorites.length);
    }

    var clearBtn = $("search-clear");
    if (clearBtn) {
      clearBtn.hidden = !state.query;
    }
  }

  function renderCatalogStatus() {
    var el = $("catalog-status");
    if (!el) return;
    el.textContent = "共 " + state.projects.length + " 份项目 · " + state.articles.length + " 篇手记";
  }

  function renderEmptyState() {
    var empty = $("empty-state");
    var hasResults = state.projects.length > 0 || state.articles.length > 0;
    empty.hidden = hasResults;

    var projSec = $("projects-section");
    var artSec = $("articles-section");
    projSec.hidden = !hasResults && state.projects.length === 0;
    artSec.hidden = !hasResults && state.articles.length === 0;

    if (!hasResults) {
      var desc = [];
      if (state.query) desc.push("关键词“" + state.query + "”");
      if (state.category !== "all") {
        var catObj = state.bootstrap && state.bootstrap.categories.find(function (c) { return c.id === state.category; });
        desc.push("分类“" + (catObj ? catObj.label : state.category) + "”");
      }
      if (state.favoritesOnly) desc.push("“只看已收藏”");
      $("empty-title").textContent = "当前条件下暂无匹配结果";
      $("empty-desc").textContent = desc.length
        ? "在 " + desc.join(" + ") + " 组合下未找到内容，可尝试点击建议词或重置筛选。"
        : "没有找到可展示的项目或长文，请点击下方按钮恢复默认列表。";
      $("btn-empty-clear-query").hidden = !state.query;
    } else {
      projSec.hidden = state.projects.length === 0;
      artSec.hidden = state.articles.length === 0;
    }
  }

  function renderProjects() {
    var list = $("project-list");
    if (!list) return;
    var favSet = new Set(state.favorites);
    var cmpSet = new Set(state.comparedIds);

    list.innerHTML = state.projects.map(function (proj) {
      var isFav = favSet.has(proj.id);
      var isCmp = cmpSet.has(proj.id);
      var tagsHtml = proj.tags.map(function (t) {
        return '<span class="tag">' + escapeHtml(t) + "</span>";
      }).join("");

      return (
        '<article class="project-card" data-testid="project-card" data-id="' + escapeHtml(proj.id) + '">' +
          '<div class="project-card-top">' +
            '<span class="cat-badge">' + escapeHtml(proj.categoryLabel) + "</span>" +
            '<span class="card-meta-date">' + escapeHtml(proj.date) + "</span>" +
          "</div>" +
          '<h3 class="project-title">' +
            '<button type="button" class="project-title-btn" data-action="open-project" data-id="' + escapeHtml(proj.id) + '">' +
              escapeHtml(proj.title) +
            "</button>" +
          "</h3>" +
          '<p class="project-summary">' + escapeHtml(proj.summary) + "</p>" +
          '<div class="project-tags">' + tagsHtml + "</div>" +
          '<div class="project-stats">' +
            "<span>参考周期：<strong>" + escapeHtml(proj.durationHint) + "</strong></span>" +
            "<span>工程复杂度：<strong>" + escapeHtml(proj.depthScore) + "</strong></span>" +
          "</div>" +
          '<div class="project-actions">' +
            '<div class="action-pair">' +
              '<button type="button" class="toggle-btn" data-testid="favorite-btn" data-id="' + escapeHtml(proj.id) + '" ' +
                'aria-pressed="' + (isFav ? "true" : "false") + '" data-favorited="' + (isFav ? "true" : "false") + '">' +
                (isFav ? "★ 已收藏" : "☆ 收藏") +
              "</button>" +
              '<button type="button" class="toggle-btn" data-testid="compare-toggle" data-id="' + escapeHtml(proj.id) + '" ' +
                'aria-pressed="' + (isCmp ? "true" : "false") + '" data-compared="' + (isCmp ? "true" : "false") + '">' +
                (isCmp ? "✓ 已加对比" : "+ 对比") +
              "</button>" +
            "</div>" +
            '<button type="button" class="btn btn-secondary btn-sm" data-testid="project-open" data-id="' + escapeHtml(proj.id) + '">' +
              "查看方案" +
            "</button>" +
          "</div>" +
        "</article>"
      );
    }).join("");
  }

  function renderArticles() {
    var list = $("article-list");
    if (!list) return;
    list.innerHTML = state.articles.map(function (art) {
      var tagsHtml = art.tags.map(function (t) {
        return '<span class="tag">' + escapeHtml(t) + "</span>";
      }).join("");
      return (
        '<article class="article-card" data-testid="article-card" data-id="' + escapeHtml(art.id) + '">' +
          '<div class="article-card-body">' +
            '<div class="article-meta">' +
              '<span class="cat-badge">' + escapeHtml(art.category) + "</span>" +
              "<span>" + escapeHtml(art.date) + "</span>" +
              "<span>约 " + escapeHtml(art.readingMinutes) + " 分钟阅读</span>" +
              "<span>" + escapeHtml(art.tocCount) + " 个章节</span>" +
            "</div>" +
            '<h3 class="article-title">' +
              '<button type="button" class="article-title-btn" data-action="open-article" data-id="' + escapeHtml(art.id) + '">' +
                escapeHtml(art.title) +
              "</button>" +
            "</h3>" +
            '<p class="article-summary">' + escapeHtml(art.summary) + "</p>" +
            '<div class="project-tags" style="margin-bottom:0">' + tagsHtml + "</div>" +
          "</div>" +
          '<button type="button" class="btn btn-secondary btn-sm" data-testid="article-open" data-id="' + escapeHtml(art.id) + '">' +
            "阅读全文" +
          "</button>" +
        "</article>"
      );
    }).join("");
  }

  // ------------------------------------------------------------------------
  // Favorites & Compare Bar / Modal / Native SVG Radar Chart
  // ------------------------------------------------------------------------
  function toggleFavorite(id) {
    var idx = state.favorites.indexOf(id);
    if (idx >= 0) {
      state.favorites.splice(idx, 1);
      showToast("已取消收藏");
    } else {
      state.favorites.push(id);
      showToast("已加入收藏");
    }
    writeStorage();
    renderFilterStates();
    if (state.favoritesOnly) {
      requestCatalog();
    } else {
      renderProjects();
    }
    if (state.route.view === "detail" && state.route.type === "project") {
      updateDetailProjectActions();
    }
  }

  function toggleCompare(id) {
    var idx = state.comparedIds.indexOf(id);
    if (idx >= 0) {
      commitWorkbenchChange(function () {
        state.comparedIds.splice(idx, 1);
      });
      showToast("已从对比篮移除");
    } else {
      if (state.comparedIds.length >= MAX_COMPARE) {
        showToast("最多同时对比 " + MAX_COMPARE + " 份方案，请先移除一项");
        return;
      }
      commitWorkbenchChange(function () {
        state.comparedIds.push(id);
      });
      showToast("已加入对比篮（" + state.comparedIds.length + "/" + MAX_COMPARE + "）");
    }
    renderProjects();
    renderCompareBar();
    updateAttachedPreviews();
    if (state.route.view === "detail" && state.route.type === "project") {
      updateDetailProjectActions();
    }
  }

  function syncCompareBarOffset() {
    var bar = $("compare-bar");
    var h = bar && !bar.hidden ? Math.ceil(bar.getBoundingClientRect().height) : 0;
    document.documentElement.style.setProperty("--compare-bar-h", h + "px");
  }

  function renderCompareBar() {
    var bar = $("compare-bar");
    if (!bar) return;
    // 详情阅读视图下自动收起底部悬浮条，避免在手机端遮挡正文与翻页按钮
    var shouldShow = state.comparedIds.length > 0 && state.route.view === "catalog";
    bar.hidden = !shouldShow;
    $("compare-count").textContent = String(state.comparedIds.length);

    var chipsEl = $("compare-bar-chips");
    chipsEl.innerHTML = state.comparedIds.map(function (id) {
      var proj = state.projectsAll.get(id);
      var title = proj ? proj.title : id;
      return (
        '<span class="cmp-chip" title="' + escapeHtml(title) + '">' +
          "<span>" + escapeHtml(title) + "</span>" +
          '<button type="button" data-action="remove-compare" data-id="' + escapeHtml(id) + '" aria-label="移除 ' + escapeHtml(title) + '">×</button>' +
        "</span>"
      );
    }).join("");

    syncCompareBarOffset();
  }

  function openCompareModal(triggerEl) {
    if (state.comparedIds.length === 0) {
      showToast("请先勾选至少 1 份代表项目");
      return;
    }
    state.compareModalOpen = true;
    state.compareTriggerEl = triggerEl || document.activeElement;
    $("compare-backdrop").hidden = false;
    document.body.style.overflow = "hidden";
    renderCompareModal();
    setTimeout(function () {
      var closeBtn = $("btn-compare-close");
      if (closeBtn) closeBtn.focus();
    }, 0);
  }

  function closeCompareModal() {
    if (!state.compareModalOpen) return;
    state.compareModalOpen = false;
    $("compare-backdrop").hidden = true;
    document.body.style.overflow = "";
    if (state.compareTriggerEl && typeof state.compareTriggerEl.focus === "function") {
      try { state.compareTriggerEl.focus(); } catch (_) {}
    }
    state.compareTriggerEl = null;
  }

  function getSelectedProjects() {
    return state.comparedIds
      .map(function (id) { return state.projectsAll.get(id); })
      .filter(Boolean);
  }

  function cssVar(name, fallback) {
    var val = window.getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return val || fallback;
  }

  function renderCompareChart() {
    var svg = $("compare-chart");
    var legendEl = $("compare-chart-legend");
    if (!svg || !legendEl) return;

    var items = getSelectedProjects();
    if (items.length === 0) {
      svg.innerHTML = "";
      legendEl.innerHTML = "";
      return;
    }

    var axes = (items[0].radarAxes && items[0].radarAxes.length) ? items[0].radarAxes : Object.keys(items[0].metrics || {});
    var n = axes.length;
    var cx = 230;
    var cy = 160;
    var radius = 104;
    var gridColor = cssVar("--chart-grid", "#d8d1c5");
    var labelColor = cssVar("--chart-label", "#3a414c");

    function pointAt(idx, ratio) {
      var angle = -Math.PI / 2 + (idx * 2 * Math.PI) / n;
      return [cx + Math.cos(angle) * radius * ratio, cy + Math.sin(angle) * radius * ratio];
    }

    var parts = [];
    // 同心网格与刻度
    [0.25, 0.5, 0.75, 1].forEach(function (level) {
      var pts = axes.map(function (_, i) {
        var pt = pointAt(i, level);
        return pt[0].toFixed(1) + "," + pt[1].toFixed(1);
      }).join(" ");
      parts.push(
        '<polygon points="' + pts + '" fill="none" stroke="' + escapeHtml(gridColor) + '" stroke-width="1" stroke-dasharray="' + (level === 1 ? "0" : "3 3") + '" />'
      );
      var tickY = cy - radius * level - 4;
      parts.push(
        '<text x="' + (cx + 6) + '" y="' + tickY.toFixed(1) + '" font-size="10" fill="' + escapeHtml(labelColor) + '" opacity="0.72">' + Math.round(level * 100) + "</text>"
      );
    });

    // 轴线与文字标签
    axes.forEach(function (axis, i) {
      var end = pointAt(i, 1);
      parts.push(
        '<line x1="' + cx + '" y1="' + cy + '" x2="' + end[0].toFixed(1) + '" y2="' + end[1].toFixed(1) + '" stroke="' + escapeHtml(gridColor) + '" stroke-width="1" />'
      );
      var lp = pointAt(i, 1.24);
      var anchor = "middle";
      if (Math.abs(lp[0] - cx) > 25) {
        anchor = lp[0] > cx ? "start" : "end";
      }
      var dy = lp[1] < cy - 20 ? -2 : (lp[1] > cy + 20 ? 12 : 4);
      parts.push(
        '<text x="' + lp[0].toFixed(1) + '" y="' + (lp[1] + dy).toFixed(1) + '" text-anchor="' + anchor + '" font-size="12" font-weight="600" fill="' + escapeHtml(labelColor) + '">' + escapeHtml(axis) + "</text>"
      );
    });

    // 项目数据多边形与端点
    legendEl.innerHTML = items.map(function (proj, pIdx) {
      var cDef = CHART_COLORS[pIdx % CHART_COLORS.length];
      var color = cssVar(cDef.varName, cDef.fallback);
      var pts = axes.map(function (axis, i) {
        var score = Math.max(0, Math.min(100, Number((proj.metrics && proj.metrics[axis]) || 0)));
        var pt = pointAt(i, score / 100);
        return pt;
      });
      var polyPoints = pts.map(function (pt) { return pt[0].toFixed(1) + "," + pt[1].toFixed(1); }).join(" ");
      parts.push(
        '<polygon points="' + polyPoints + '" fill="' + escapeHtml(color) + '" fill-opacity="0.18" stroke="' + escapeHtml(color) + '" stroke-width="2.2" />'
      );
      pts.forEach(function (pt) {
        parts.push(
          '<circle cx="' + pt[0].toFixed(1) + '" cy="' + pt[1].toFixed(1) + '" r="4" fill="' + escapeHtml(color) + '" />'
        );
      });
      return (
        '<span class="legend-item">' +
          '<i class="legend-swatch" style="background:' + escapeHtml(color) + '"></i>' +
          "<span>" + escapeHtml(proj.title) + "</span>" +
        "</span>"
      );
    }).join("");

    svg.innerHTML = parts.join("");
  }

  function renderCompareModal() {
    var items = getSelectedProjects();
    renderCompareChart();

    var table = $("compare-table");
    if (!table || items.length === 0) return;

    var axes = (items[0].radarAxes && items[0].radarAxes.length) ? items[0].radarAxes : Object.keys(items[0].metrics || {});
    var head = "<thead><tr><th>对比维度</th>" + items.map(function (p, idx) {
      var color = cssVar(CHART_COLORS[idx % CHART_COLORS.length].varName, CHART_COLORS[idx % CHART_COLORS.length].fallback);
      return '<th><span style="color:' + escapeHtml(color) + '">● </span>' + escapeHtml(p.title) + "</th>";
    }).join("") + "</tr></thead>";

    var rows = [];
    rows.push("<tr><th>业务方向</th>" + items.map(function (p) { return "<td>" + escapeHtml(p.categoryLabel) + "</td>"; }).join("") + "</tr>");
    rows.push("<tr><th>参考周期</th>" + items.map(function (p) { return "<td>" + escapeHtml(p.durationHint) + "</td>"; }).join("") + "</tr>");
    rows.push("<tr><th>工程复杂度</th>" + items.map(function (p) { return "<td><strong>" + escapeHtml(p.depthScore) + "</strong> / 100</td>"; }).join("") + "</tr>");
    rows.push("<tr><th>适用场景</th>" + items.map(function (p) { return "<td>" + escapeHtml(p.scenario) + "</td>"; }).join("") + "</tr>");
    axes.forEach(function (axis) {
      rows.push(
        "<tr><th>" + escapeHtml(axis) + "</th>" +
        items.map(function (p, idx) {
          var score = Number((p.metrics && p.metrics[axis]) || 0);
          var color = cssVar(CHART_COLORS[idx % CHART_COLORS.length].varName, CHART_COLORS[idx % CHART_COLORS.length].fallback);
          return (
            '<td><div class="score-meter">' +
              '<div class="score-bar"><div class="score-bar-fill" style="width:' + score + "%;background:" + escapeHtml(color) + '"></div></div>' +
              "<strong>" + score + "</strong>" +
            "</div></td>"
          );
        }).join("") +
        "</tr>"
      );
    });
    rows.push("<tr><th>核心交付物</th>" + items.map(function (p) {
      return "<td><ul style='margin:0;padding-left:1.1rem'>" +
        p.deliverables.map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; }).join("") +
        "</ul></td>";
    }).join("") + "</tr>");

    table.innerHTML = head + "<tbody>" + rows.join("") + "</tbody>";
  }

  // ------------------------------------------------------------------------
  // Detail View (Project & Article) + Hash History + Scroll Restore
  // ------------------------------------------------------------------------
  function parseHashRoute() {
    var raw = (window.location.hash || "").replace(/^#/, "");
    var matchProj = raw.match(/^\/?project\/([a-zA-Z0-9_-]+)$/);
    if (matchProj) return { view: "detail", type: "project", id: matchProj[1] };
    var matchArt = raw.match(/^\/?article\/([a-zA-Z0-9_-]+)$/);
    if (matchArt) return { view: "detail", type: "article", id: matchArt[1] };
    return { view: "catalog", type: null, id: null };
  }

  function updateHash(route, mode) {
    var targetHash = "#/";
    if (route.view === "detail" && route.type && route.id) {
      targetHash = "#/" + route.type + "/" + encodeURIComponent(route.id);
    }
    if (window.location.hash === targetHash) return;
    try {
      if (mode === "replace") {
        window.history.replaceState({ route: route }, "", targetHash);
      } else {
        window.history.pushState({ route: route }, "", targetHash);
      }
    } catch (_) {
      window.location.hash = targetHash;
    }
  }

  function openDetail(type, id, options) {
    var opts = options || {};
    if (state.route.view === "catalog" && !opts.fromPopState) {
      state.savedScrollY = window.scrollY || window.pageYOffset || 0;
    }
    state.route = { view: "detail", type: type, id: id };
    if (!opts.fromPopState) {
      updateHash(state.route, opts.replace ? "replace" : "push");
    }

    $("catalog-view").hidden = true;
    $("detail-view").hidden = false;
    $("detail-loading-pill").hidden = false;
    $("detail-main").classList.add("is-refreshing");
    renderCompareBar();

    var token = beginChannel("detail");
    return API.getDetail({ type: type, id: id }, { signal: token.signal })
      .then(function (res) {
        if (!token.isCurrent()) return;
        state.detailData = res;
        $("detail-loading-pill").hidden = true;
        $("detail-main").classList.remove("is-refreshing");
        renderDetailContent(res);
        window.scrollTo({ top: 0, behavior: "auto" });
        updateReadingProgress();
      })
      .catch(function (err) {
        if (isAbortError(err) || !token.isCurrent()) return;
        $("detail-loading-pill").hidden = true;
        $("detail-main").classList.remove("is-refreshing");
        $("detail-title").textContent = "未能找到对应内容";
        $("detail-summary").textContent = (err && err.message) || "该条目可能已下线或链接有误。";
        $("detail-body").innerHTML = "";
        $("detail-toc-col").hidden = true;
        $("detail-layout").classList.remove("has-toc");
        $("article-pager").hidden = true;
        $("detail-project-actions").hidden = true;
      });
  }

  function returnToCatalog(fromPopState) {
    // 中断可能还在途的详情请求，避免退回后旧响应闪烁
    beginChannel("detail");
    state.route = { view: "catalog", type: null, id: null };
    if (!fromPopState) {
      updateHash(state.route, "push");
    }
    if (tocObserver) {
      tocObserver.disconnect();
      tocObserver = null;
    }
    $("detail-view").hidden = true;
    $("catalog-view").hidden = false;
    $("reading-progress-bar").style.width = "0%";
    renderCompareBar();

    var targetY = state.savedScrollY || 0;
    window.requestAnimationFrame(function () {
      window.scrollTo({ top: targetY, behavior: "auto" });
    });
  }

  function wrapProseTables(container) {
    var tables = container.querySelectorAll("table");
    tables.forEach(function (tbl) {
      if (tbl.parentElement && tbl.parentElement.classList.contains("table-wrap")) return;
      var wrap = document.createElement("div");
      wrap.className = "table-wrap";
      tbl.parentNode.insertBefore(wrap, tbl);
      wrap.appendChild(tbl);
    });
  }

  function setupTocTracking() {
    if (tocObserver) {
      tocObserver.disconnect();
      tocObserver = null;
    }
    var links = Array.from(document.querySelectorAll(".toc-link"));
    if (links.length === 0) return;

    function setActive(id) {
      links.forEach(function (a) {
        a.classList.toggle("is-active", a.getAttribute("data-toc-id") === id);
      });
    }
    setActive(links[0].getAttribute("data-toc-id"));

    if (typeof IntersectionObserver !== "function") return;
    var headings = links
      .map(function (a) { return document.getElementById(a.getAttribute("data-toc-id")); })
      .filter(Boolean);

    tocObserver = new IntersectionObserver(function (entries) {
      var visible = entries.filter(function (e) { return e.isIntersecting; });
      if (visible.length > 0) {
        setActive(visible[0].target.id);
      }
    }, { rootMargin: "-76px 0px -65% 0px", threshold: 0.05 });

    headings.forEach(function (h) { tocObserver.observe(h); });
  }

  function updateDetailProjectActions() {
    if (!state.detailData || state.detailData.type !== "project") return;
    var id = state.detailData.item.id;
    var isFav = state.favorites.indexOf(id) >= 0;
    var isCmp = state.comparedIds.indexOf(id) >= 0;
    $("btn-detail-fav").textContent = isFav ? "★ 已收藏方案" : "☆ 收藏方案";
    $("btn-detail-compare").textContent = isCmp ? "✓ 已加入对比" : "+ 加入对比篮";
  }

  function renderDetailContent(res) {
    var item = res.item;
    var badgesEl = $("detail-badges");
    var metaEl = $("detail-meta-row");
    var bodyEl = $("detail-body");
    var tocCol = $("detail-toc-col");
    var layout = $("detail-layout");
    var pager = $("article-pager");
    var projActions = $("detail-project-actions");

    $("detail-title").textContent = item.title;
    $("detail-summary").textContent = item.summary || "";

    if (res.type === "project") {
      state.projectsAll.set(item.id, item);
      badgesEl.innerHTML =
        '<span class="cat-badge">' + escapeHtml(item.categoryLabel) + "</span>" +
        (item.tags || []).map(function (t) { return '<span class="tag">' + escapeHtml(t) + "</span>"; }).join("");
      metaEl.innerHTML =
        "<span>更新：" + escapeHtml(item.date) + "</span>" +
        "<span>参考周期：" + escapeHtml(item.durationHint) + "</span>" +
        "<span>工程复杂度：" + escapeHtml(item.depthScore) + " / 100</span>";

      var metricsHtml = (item.metricList || []).map(function (m) {
        return "<li><strong>" + escapeHtml(m.axis) + "</strong>：" + escapeHtml(m.score) + " / 100</li>";
      }).join("");

      bodyEl.innerHTML =
        (item.detailParagraphs || []).map(function (p) { return "<p>" + escapeHtml(p) + "</p>"; }).join("") +
        '<div class="project-detail-grid">' +
          '<div class="detail-info-box"><h3>适用场景</h3><p>' + escapeHtml(item.scenario) + "</p></div>" +
          '<div class="detail-info-box"><h3>核心交付物</h3><ul>' +
            (item.deliverables || []).map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; }).join("") +
          "</ul></div>" +
          '<div class="detail-info-box"><h3>架构与工程说明</h3><p>' + escapeHtml(item.architectureNotes) + "</p></div>" +
          '<div class="detail-info-box"><h3>量化能力指标</h3><ul>' + metricsHtml + "</ul></div>" +
        "</div>";

      tocCol.hidden = true;
      layout.classList.remove("has-toc");
      pager.hidden = true;
      projActions.hidden = false;
      updateDetailProjectActions();
    } else {
      badgesEl.innerHTML =
        '<span class="cat-badge">' + escapeHtml(item.category) + "</span>" +
        (item.tags || []).map(function (t) { return '<span class="tag">' + escapeHtml(t) + "</span>"; }).join("");
      metaEl.innerHTML =
        "<span>发布：" + escapeHtml(item.date) + "</span>" +
        "<span>预计阅读：" + escapeHtml(item.readingMinutes) + " 分钟</span>" +
        "<span>章节数：" + escapeHtml((item.toc || []).length) + "</span>";

      bodyEl.innerHTML = item.bodyHtml || "";
      wrapProseTables(bodyEl);

      var tocList = $("toc-list");
      var tocItems = item.toc || [];
      if (tocItems.length > 0) {
        tocList.innerHTML = tocItems.map(function (t) {
          return (
            '<li><a href="#' + escapeHtml(t.id) + '" class="toc-link toc-level-' + escapeHtml(t.level || 2) + '" data-toc-id="' + escapeHtml(t.id) + '">' +
              escapeHtml(t.title) +
            "</a></li>"
          );
        }).join("");
        tocCol.hidden = false;
        layout.classList.add("has-toc");
        setupTocTracking();
      } else {
        tocCol.hidden = true;
        layout.classList.remove("has-toc");
      }

      projActions.hidden = true;
      pager.hidden = false;
      $("pager-prev-title").textContent = item.prevArticle ? item.prevArticle.title : "";
      $("btn-article-prev").setAttribute("data-id", item.prevArticle ? item.prevArticle.id : "");
      $("pager-next-title").textContent = item.nextArticle ? item.nextArticle.title : "";
      $("btn-article-next").setAttribute("data-id", item.nextArticle ? item.nextArticle.id : "");
    }
  }

  function updateReadingProgress() {
    var bar = $("reading-progress-bar");
    if (!bar) return;
    if (state.route.view !== "detail" || !state.detailData || state.detailData.type !== "article") {
      bar.style.width = "0%";
      return;
    }
    var doc = document.documentElement;
    var maxScroll = Math.max(1, doc.scrollHeight - window.innerHeight);
    var pct = Math.max(0, Math.min(100, (window.scrollY / maxScroll) * 100));
    bar.style.width = pct.toFixed(1) + "%";
  }

  // ------------------------------------------------------------------------
  // Estimator & 14-Week Calendar & One-Click Shift
  // ------------------------------------------------------------------------
  function renderEstimatorControls() {
    if (!state.bootstrap || !state.plan) return;
    var cat = state.bootstrap.plannerCatalog;

    $("est-modes").innerHTML = cat.modes.map(function (m) {
      var active = state.plan.modeId === m.id;
      return (
        '<button type="button" class="mode-card" data-testid="est-type" data-mode="' + escapeHtml(m.id) + '" ' +
          'aria-pressed="' + (active ? "true" : "false") + '" data-active="' + (active ? "true" : "false") + '">' +
          '<span class="mode-name">' + escapeHtml(m.label) + "</span>" +
          '<span class="mode-price">' + escapeHtml(m.baseWeeks) + " 周起 · " + escapeHtml(m.baseMinK) + "k–" + escapeHtml(m.baseMaxK) + "k</span>" +
          '<span class="mode-desc">' + escapeHtml(m.description) + "</span>" +
        "</button>"
      );
    }).join("");

    var addonSet = new Set(state.plan.addonIds || []);
    $("est-addons").innerHTML = cat.addons.map(function (a) {
      var active = addonSet.has(a.id);
      return (
        '<button type="button" class="addon-btn" data-testid="est-addon" data-addon="' + escapeHtml(a.id) + '" ' +
          'aria-pressed="' + (active ? "true" : "false") + '" data-active="' + (active ? "true" : "false") + '">' +
          '<span class="addon-check" aria-hidden="true">✓</span>' +
          '<span class="addon-info">' +
            '<span class="addon-title">' + escapeHtml(a.label) + "</span>" +
            '<span class="addon-meta">+' + escapeHtml(a.addWeeks) + " 周 · +" + escapeHtml(a.addMinK) + "k–" + escapeHtml(a.addMaxK) + "k</span>" +
          "</span>" +
        "</button>"
      );
    }).join("");

    $("est-scale").value = state.plan.scaleId;
    $("est-start-week").value = state.plan.startWeek;
    renderCalendarStrip();
  }

  function renderCalendarStrip() {
    if (!state.bootstrap || !state.plan) return;
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks;
    var startIdx = weeks.findIndex(function (w) { return w.week === state.plan.startWeek; });
    var totalWeeks = state.planEval ? state.planEval.totalWeeks : 2;
    var endIdx = startIdx >= 0 ? Math.min(weeks.length - 1, startIdx + totalWeeks - 1) : -1;

    $("calendar-strip").innerHTML = weeks.map(function (w, idx) {
      var inPlan = startIdx >= 0 && idx >= startIdx && idx <= endIdx;
      var isStart = idx === startIdx;
      var isConflict = inPlan && w.busy;
      var cls = ["week-cell"];
      if (w.busy) cls.push("is-busy");
      if (inPlan) cls.push("is-in-plan");
      if (isStart) cls.push("is-start");
      if (isConflict) cls.push("is-conflict");

      var statusText = isConflict ? "撞期" : (isStart ? "启动" : (w.busy ? "已占" : (inPlan ? "排期中" : "空闲")));
      var title = w.label + (w.busy ? " · " + w.busyReason : " · 空闲可排期");
      var tag = w.selectableAsStart ? "button" : "div";
      var extra = w.selectableAsStart ? ' type="button" data-week="' + escapeHtml(w.week) + '"' : "";

      return (
        "<" + tag + ' class="' + cls.join(" ") + '" role="listitem" title="' + escapeHtml(title) + '"' + extra + ">" +
          '<span class="wk-label">' + escapeHtml(w.label.replace(" 周", "")) + "</span>" +
          '<span class="wk-status">' + escapeHtml(statusText) + "</span>" +
        "</" + tag + ">"
      );
    }).join("");
  }

  function requestEvaluatePlan() {
    if (!state.plan) return;
    var token = beginChannel("plan");
    $("est-sync-badge").hidden = false;
    $("est-result").classList.add("is-refreshing");

    return API.evaluatePlan(deepClone(state.plan), { signal: token.signal })
      .then(function (res) {
        if (!token.isCurrent()) return;
        state.planEval = res;
        $("est-sync-badge").hidden = true;
        $("est-result").classList.remove("is-refreshing");
        renderPlanOutput(res);
        renderCalendarStrip();
        updateAttachedPreviews();
      })
      .catch(function (err) {
        if (isAbortError(err) || !token.isCurrent()) return;
        $("est-sync-badge").hidden = true;
        $("est-result").classList.remove("is-refreshing");
      });
  }

  function renderPlanOutput(res) {
    $("est-plan-title").textContent = res.modeLabel + (res.addonLabels.length ? " + " + res.addonLabels.length + " 项附加模块" : "");
    $("est-total-weeks").textContent = res.totalWeeks + " 周";
    $("est-week-range").textContent = res.startWeekLabel + " → " + res.endWeekLabel;
    $("est-budget").textContent = res.budgetMinK + "k – " + res.budgetMaxK + "k";
    $("est-scale-meta").textContent = res.scaleLabel + "（人民币参考区间）";

    var conflictBox = $("est-conflict-box");
    var conflictOk = $("est-conflict-ok");
    if (res.conflict && res.conflict.hasConflict) {
      conflictBox.hidden = false;
      conflictOk.hidden = true;
      $("est-conflict-msg").textContent = res.conflict.message;
      $("est-conflict-list").innerHTML = res.conflict.busyWeeks.map(function (bw) {
        return "<li><strong>" + escapeHtml(bw.label) + "</strong>：" + escapeHtml(bw.reason) + "</li>";
      }).join("");
      var nearest = findNearestAvailableStartWeek(res.totalWeeks);
      var shiftBtn = $("btn-shift-available");
      if (nearest) {
        shiftBtn.disabled = false;
        shiftBtn.textContent = "一键顺延至 " + nearest.label + "（连续空闲）";
      } else {
        shiftBtn.disabled = true;
        shiftBtn.textContent = "当前周期内暂无连续空闲档期";
      }
    } else {
      conflictBox.hidden = true;
      conflictOk.hidden = false;
      $("est-conflict-ok-text").textContent = "已核对 14 周忙闲表：" + res.startWeekLabel + " 至 " + res.endWeekLabel + " 连续空闲。";
    }

    $("est-milestones").innerHTML = (res.milestones || []).map(function (ms) {
      return (
        '<li class="milestone-item">' +
          '<span class="ms-phase">' + escapeHtml(ms.phase) + "</span>" +
          "<div>" +
            '<div class="ms-title"><span>' + escapeHtml(ms.title) + '</span><span class="ms-weeks">' + escapeHtml(ms.weekRangeLabel) + "</span></div>" +
            '<p class="ms-deliverable">' + escapeHtml(ms.deliverable) + "</p>" +
          "</div>" +
        "</li>"
      );
    }).join("");
  }

  function findNearestAvailableStartWeek(totalWeeks) {
    if (!state.bootstrap) return null;
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks;
    for (var i = 0; i < weeks.length; i++) {
      if (!weeks[i].selectableAsStart) continue;
      if (i + totalWeeks > weeks.length) continue;
      var hasBusy = false;
      for (var j = i; j < i + totalWeeks; j++) {
        if (weeks[j].busy) {
          hasBusy = true;
          break;
        }
      }
      if (!hasBusy) return weeks[i];
    }
    return null;
  }

  function shiftToNearestAvailable() {
    if (!state.planEval) return;
    var target = findNearestAvailableStartWeek(state.planEval.totalWeeks);
    if (!target) {
      showToast("当前 14 周内暂无足够的连续空闲周，可尝试减少附加模块");
      return;
    }
    commitWorkbenchChange(function () {
      state.plan.startWeek = target.week;
    });
    renderEstimatorControls();
    requestEvaluatePlan();
    showToast("已顺延至最近空闲档期：" + target.label);
  }

  // ------------------------------------------------------------------------
  // Contact Form, Non-destructive Apply, Validation & Fault Recovery
  // ------------------------------------------------------------------------
  function updateAttachedPreviews() {
    var projPreview = $("attached-projects-preview");
    if (projPreview) {
      var selected = getSelectedProjects();
      if (selected.length === 0) {
        projPreview.innerHTML = '<span class="muted-text">尚未勾选对比项目</span>';
      } else {
        projPreview.innerHTML = selected.map(function (p) {
          return '<span class="attached-chip">' + escapeHtml(p.title) + "</span>";
        }).join("");
      }
    }

    var planPreview = $("attached-plan-preview");
    if (planPreview && state.planEval) {
      var p = state.planEval;
      var conflictNote = (p.conflict && p.conflict.hasConflict) ? "（注意：存在撞期冲突）" : "（档期空闲）";
      planPreview.textContent = p.modeLabel + " · " + p.startWeekLabel + " 启动 · " + p.totalWeeks + " 周 · " + p.budgetMinK + "k–" + p.budgetMaxK + "k " + conflictNote;
    }
  }

  function buildPlanSummaryBlock() {
    var lines = [PLAN_MARKER_START];
    var selected = getSelectedProjects();
    if (selected.length > 0) {
      lines.push("参考对比项目：" + selected.map(function (p) { return p.title; }).join("、"));
    }
    if (state.planEval) {
      var r = state.planEval;
      lines.push("合作模式：" + r.modeLabel + "（" + r.scaleLabel + "）");
      if (r.addonLabels && r.addonLabels.length) {
        lines.push("附加模块：" + r.addonLabels.join("、"));
      }
      lines.push("期望启动：" + r.startWeekLabel + "｜预计 " + r.totalWeeks + " 周｜参考预算 " + r.budgetMinK + "k–" + r.budgetMaxK + "k");
      if (r.conflict && r.conflict.hasConflict) {
        lines.push("档期状态：存在冲突，待协商调整");
      }
    }
    lines.push(PLAN_MARKER_END);
    return lines.join("\n");
  }

  function applyWorkbenchToContact() {
    if (state.compareModalOpen) closeCompareModal();
    if (state.route.view === "detail") returnToCatalog(false);

    var block = buildPlanSummaryBlock();
    var msgEl = $("contact-message");
    var existing = msgEl.value || "";

    // 非破坏性合并：若已有自动标记块则仅替换标记块，否则追加并完整保留用户已输入文字
    var startIdx = existing.indexOf(PLAN_MARKER_START);
    var endIdx = existing.indexOf(PLAN_MARKER_END);
    var nextText;
    if (startIdx >= 0 && endIdx > startIdx) {
      var before = existing.slice(0, startIdx).trimEnd();
      var after = existing.slice(endIdx + PLAN_MARKER_END.length).trimStart();
      nextText = [before, block, after].filter(Boolean).join("\n\n");
    } else if (existing.trim().length > 0) {
      nextText = existing.trimEnd() + "\n\n" + block;
    } else {
      nextText = block;
    }

    if (nextText.length > 500) {
      showToast("附带后超过 500 字上限，已保留原有留言未做截断");
    } else {
      msgEl.value = nextText;
      state.draft.message = nextText;
      writeStorage();
      updateMessageCounter();
      validateSingleField("message", false);
    }

    updateAttachedPreviews();
    var section = $("contact-section");
    if (section) {
      section.scrollIntoView({ behavior: "smooth", block: "start" });
    }
    if (!$("contact-name").value.trim()) {
      $("contact-name").focus({ preventScroll: true });
    } else {
      msgEl.focus({ preventScroll: true });
    }

    if (state.planEval && state.planEval.conflict && state.planEval.conflict.hasConflict) {
      showToast("已带入方案并保留原有留言，请留意先顺延消解档期冲突");
    } else {
      showToast("已将对比项目与排期方案合并带入留言框");
    }
  }

  function updateMessageCounter() {
    var len = ($("contact-message").value || "").length;
    var counter = $("message-counter");
    counter.textContent = len + " / 500 字";
    counter.classList.toggle("is-invalid", len > 0 && (len < 10 || len > 500));
  }

  function setFieldError(field, msg) {
    state.formErrors[field] = msg || "";
    var errEl = $("err-" + field);
    var inputEl = $("contact-" + field);
    if (errEl) {
      errEl.textContent = msg || "";
      errEl.hidden = !msg;
    }
    if (inputEl) {
      inputEl.setAttribute("aria-invalid", msg ? "true" : "false");
    }
    refreshFormErrorBanner();
  }

  function setBannerError(msg, code) {
    state.formErrors.banner = msg || "";
    state.lastSubmitErrorCode = code || null;
    refreshFormErrorBanner();
  }

  function refreshFormErrorBanner() {
    var banner = $("contact-error");
    if (!banner) return;
    var activeBanner = state.formErrors.banner;
    if (!activeBanner) {
      banner.textContent = "";
      banner.hidden = true;
      return;
    }
    banner.textContent = activeBanner;
    banner.hidden = false;
  }

  function validateSingleField(field, showIfInvalid) {
    var name = ($("contact-name").value || "").trim();
    var email = ($("contact-email").value || "").trim();
    var msg = ($("contact-message").value || "").trim();

    if (field === "name") {
      var okName = name.length >= 1 && name.length <= 60;
      if (okName) {
        setFieldError("name", "");
        if (state.lastSubmitErrorCode === "VALIDATION_ERROR") setBannerError("", null);
      } else if (showIfInvalid) {
        setFieldError("name", "请填写有效的姓名或团队称呼（1～60 字）。");
      }
      return okName;
    }

    if (field === "email") {
      var okEmail = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email);
      if (okEmail) {
        setFieldError("email", "");
        if (state.lastSubmitErrorCode === "VALIDATION_ERROR") setBannerError("", null);
      } else if (showIfInvalid) {
        setFieldError("email", "请填写格式正确的回复邮箱地址。");
      }
      return okEmail;
    }

    if (field === "message") {
      var okMsg = msg.length >= 10 && msg.length <= 500;
      if (okMsg) {
        setFieldError("message", "");
        if (state.lastSubmitErrorCode === "VALIDATION_ERROR") setBannerError("", null);
      } else if (showIfInvalid) {
        setFieldError("message", "合作留言需在 10～500 字之间（当前 " + msg.length + " 字）。");
      }
      return okMsg;
    }
    return true;
  }

  function handleFormSubmit(ev) {
    ev.preventDefault();
    if (state.submitting) return;

    var okName = validateSingleField("name", true);
    var okEmail = validateSingleField("email", true);
    var okMsg = validateSingleField("message", true);
    if (!okName || !okEmail || !okMsg) {
      setBannerError("请先修正表单中标红的必填项后再提交。", "VALIDATION_ERROR");
      return;
    }

    state.submitting = true;
    var submitBtn = $("btn-contact-submit");
    submitBtn.disabled = true;
    submitBtn.textContent = "提交中...";
    setBannerError("", null);

    var payload = {
      name: $("contact-name").value.trim(),
      email: $("contact-email").value.trim(),
      message: $("contact-message").value.trim(),
      comparedProjectIds: state.comparedIds.slice(),
      planSnapshot: state.plan ? deepClone(state.plan) : undefined
    };

    API.submitInquiry(payload)
      .then(function (receipt) {
        state.receipt = receipt;
        state.formErrors = { name: "", email: "", message: "", banner: "" };
        state.lastSubmitErrorCode = null;
        setFieldError("name", "");
        setFieldError("email", "");
        setFieldError("message", "");
        setBannerError("", null);

        $("receipt-id").textContent = receipt.inquiryId;
        $("receipt-meta").textContent = "已登记收件人：" + receipt.recipientEmail + "（演示占位）· " + receipt.receivedAt.replace("T", " ").slice(0, 16);
        $("receipt-summary").textContent = receipt.formattedSummary;
        $("contact-receipt").hidden = false;

        submitBtn.textContent = "重新提交新咨询";
        showToast("咨询单已提交，回执单号 " + receipt.inquiryId);
      })
      .catch(function (err) {
        var code = (err && err.code) || "UNKNOWN";
        var msg = (err && err.message) || "提交失败，请稍后重试。";
        if (code === "VALIDATION_ERROR" && err.field) {
          setFieldError(err.field, msg);
        }
        setBannerError(msg, code);
        if (err && err.retryable) {
          submitBtn.textContent = "重试提交";
        } else {
          submitBtn.textContent = "提交合作咨询单";
        }
      })
      .finally(function () {
        state.submitting = false;
        submitBtn.disabled = false;
      });
  }

  function copyTextInstant(text, btn, defaultLabel, doneLabel) {
    // 0ms 同步切换反馈，避免等待 clipboard Promise 才更新 UI
    if (btn) {
      btn.textContent = doneLabel;
      btn.setAttribute("data-copied", "true");
      if (copyFeedbackTimer) clearTimeout(copyFeedbackTimer);
      copyFeedbackTimer = setTimeout(function () {
        btn.textContent = defaultLabel;
        btn.removeAttribute("data-copied");
      }, 2000);
    }

    function fallbackCopy() {
      try {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      } catch (_) {}
    }

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).catch(fallbackCopy);
    } else {
      fallbackCopy();
    }
    showToast("已复制到剪贴板");
  }

  // ------------------------------------------------------------------------
  // Event Binding
  // ------------------------------------------------------------------------
  function bindEvents() {
    $("btn-theme-toggle").addEventListener("click", function () {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });

    $("btn-undo").addEventListener("click", handleUndo);
    $("btn-redo").addEventListener("click", handleRedo);

    $("brand-link").addEventListener("click", function (ev) {
      if (state.route.view === "detail") {
        ev.preventDefault();
        returnToCatalog(false);
        window.scrollTo({ top: 0, behavior: "smooth" });
      }
    });

    document.querySelectorAll(".nav-link").forEach(function (link) {
      link.addEventListener("click", function () {
        if (state.route.view === "detail") {
          returnToCatalog(false);
        }
      });
    });

    // 搜索框与清空
    $("search-input").addEventListener("input", function (ev) {
      state.query = ev.target.value;
      renderFilterStates();
      if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
      searchDebounceTimer = setTimeout(function () {
        requestCatalog();
      }, 90);
    });

    $("search-clear").addEventListener("click", function () {
      state.query = "";
      $("search-input").value = "";
      renderFilterStates();
      requestCatalog();
      $("search-input").focus();
    });

    // 分类筛选
    $("category-filter").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-testid='category-option']");
      if (!btn) return;
      var cat = btn.getAttribute("data-category");
      if (!cat || cat === state.category) return;
      state.category = cat;
      renderFilterStates();
      requestCatalog();
    });

    // 只看已收藏
    $("btn-favorite-filter").addEventListener("click", function () {
      state.favoritesOnly = !state.favoritesOnly;
      renderFilterStates();
      requestCatalog();
    });

    // 排序
    $("sort-control").addEventListener("change", function (ev) {
      state.sortBy = ev.target.value;
      requestCatalog();
    });

    // 空状态恢复
    $("btn-empty-clear-query").addEventListener("click", function () {
      state.query = "";
      $("search-input").value = "";
      renderFilterStates();
      requestCatalog();
    });

    $("btn-empty-reset-all").addEventListener("click", function () {
      state.query = "";
      state.category = "all";
      state.favoritesOnly = false;
      state.sortBy = "featured";
      $("search-input").value = "";
      $("sort-control").value = "featured";
      renderFilterStates();
      requestCatalog();
    });

    document.querySelectorAll(".suggestion-chip").forEach(function (chip) {
      chip.addEventListener("click", function () {
        var kw = chip.getAttribute("data-suggest") || "";
        state.query = kw;
        state.category = "all";
        state.favoritesOnly = false;
        $("search-input").value = kw;
        renderFilterStates();
        requestCatalog();
      });
    });

    // 项目列表代理事件
    $("project-list").addEventListener("click", function (ev) {
      var favBtn = ev.target.closest("[data-testid='favorite-btn']");
      if (favBtn) {
        toggleFavorite(favBtn.getAttribute("data-id"));
        return;
      }
      var cmpBtn = ev.target.closest("[data-testid='compare-toggle']");
      if (cmpBtn) {
        toggleCompare(cmpBtn.getAttribute("data-id"));
        return;
      }
      var openEl = ev.target.closest("[data-testid='project-open'], [data-action='open-project']");
      if (openEl) {
        openDetail("project", openEl.getAttribute("data-id"));
      }
    });

    // 长文列表代理事件
    $("article-list").addEventListener("click", function (ev) {
      var openEl = ev.target.closest("[data-testid='article-open'], [data-action='open-article']");
      if (openEl) {
        openDetail("article", openEl.getAttribute("data-id"));
      }
    });

    // 详情视图事件
    $("btn-detail-back").addEventListener("click", function () {
      returnToCatalog(false);
    });

    $("btn-detail-copy-link").addEventListener("click", function (ev) {
      copyTextInstant(window.location.href, ev.currentTarget, "复制当前链接", "已复制链接");
    });

    $("btn-detail-fav").addEventListener("click", function () {
      if (state.detailData && state.detailData.type === "project") {
        toggleFavorite(state.detailData.item.id);
      }
    });

    $("btn-detail-compare").addEventListener("click", function () {
      if (state.detailData && state.detailData.type === "project") {
        toggleCompare(state.detailData.item.id);
      }
    });

    $("btn-detail-goto-est").addEventListener("click", function () {
      returnToCatalog(false);
    });

    $("btn-article-prev").addEventListener("click", function (ev) {
      var id = ev.currentTarget.getAttribute("data-id");
      if (id) openDetail("article", id, { replace: true });
    });

    $("btn-article-next").addEventListener("click", function (ev) {
      var id = ev.currentTarget.getAttribute("data-id");
      if (id) openDetail("article", id, { replace: true });
    });

    $("toc-list").addEventListener("click", function (ev) {
      var a = ev.target.closest(".toc-link");
      if (!a) return;
      ev.preventDefault();
      var target = document.getElementById(a.getAttribute("data-toc-id"));
      if (target) {
        target.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });

    // 对比栏与弹窗
    $("compare-bar-chips").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-action='remove-compare']");
      if (btn) toggleCompare(btn.getAttribute("data-id"));
    });

    $("btn-compare-clear").addEventListener("click", function () {
      if (state.comparedIds.length === 0) return;
      commitWorkbenchChange(function () {
        state.comparedIds = [];
      });
      renderProjects();
      renderCompareBar();
      updateAttachedPreviews();
      showToast("已清空对比篮");
    });

    $("btn-compare-open").addEventListener("click", function (ev) {
      openCompareModal(ev.currentTarget);
    });

    $("btn-compare-close").addEventListener("click", closeCompareModal);
    $("btn-compare-apply-contact").addEventListener("click", applyWorkbenchToContact);

    $("compare-backdrop").addEventListener("click", function (ev) {
      if (ev.target === $("compare-backdrop")) {
        closeCompareModal();
      }
    });

    // 排期测算控件
    $("est-modes").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-testid='est-type']");
      if (!btn) return;
      var modeId = btn.getAttribute("data-mode");
      if (!modeId || modeId === state.plan.modeId) return;
      commitWorkbenchChange(function () {
        state.plan.modeId = modeId;
      });
      renderEstimatorControls();
      requestEvaluatePlan();
    });

    $("est-addons").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-testid='est-addon']");
      if (!btn) return;
      var addonId = btn.getAttribute("data-addon");
      if (!addonId) return;
      commitWorkbenchChange(function () {
        var idx = state.plan.addonIds.indexOf(addonId);
        if (idx >= 0) {
          state.plan.addonIds.splice(idx, 1);
        } else {
          state.plan.addonIds.push(addonId);
          state.plan.addonIds.sort();
        }
      });
      renderEstimatorControls();
      requestEvaluatePlan();
    });

    $("est-scale").addEventListener("change", function (ev) {
      var val = ev.target.value;
      if (val === state.plan.scaleId) return;
      commitWorkbenchChange(function () {
        state.plan.scaleId = val;
      });
      requestEvaluatePlan();
    });

    $("est-start-week").addEventListener("change", function (ev) {
      var val = ev.target.value;
      if (val === state.plan.startWeek) return;
      commitWorkbenchChange(function () {
        state.plan.startWeek = val;
      });
      renderCalendarStrip();
      requestEvaluatePlan();
    });

    $("calendar-strip").addEventListener("click", function (ev) {
      var cell = ev.target.closest("button[data-week]");
      if (!cell) return;
      var wk = cell.getAttribute("data-week");
      if (!wk || wk === state.plan.startWeek) return;
      commitWorkbenchChange(function () {
        state.plan.startWeek = wk;
      });
      renderEstimatorControls();
      requestEvaluatePlan();
    });

    $("btn-shift-available").addEventListener("click", shiftToNearestAvailable);

    $("btn-est-reset").addEventListener("click", function () {
      if (!state.bootstrap) return;
      var def = deepClone(state.bootstrap.defaultPlan);
      commitWorkbenchChange(function () {
        state.plan = normalizePlan(def, state.bootstrap);
      });
      renderEstimatorControls();
      requestEvaluatePlan();
      showToast("已重置回默认排期测算配置");
    });

    $("btn-apply-to-contact").addEventListener("click", applyWorkbenchToContact);

    // 表单草稿与即时校验消错
    ["name", "email", "message"].forEach(function (field) {
      var el = $("contact-" + field);
      el.addEventListener("input", function () {
        state.draft[field] = el.value;
        writeStorage();
        if (field === "message") updateMessageCounter();
        // 输入即刻消错，绝不让改对后的字段继续挂着红字
        validateSingleField(field, false);
      });
      el.addEventListener("blur", function () {
        if (el.value.trim().length > 0) {
          validateSingleField(field, true);
        }
      });
    });

    $("contact-form").addEventListener("submit", handleFormSubmit);

    $("btn-contact-clear-draft").addEventListener("click", function () {
      state.draft = { name: "", email: "", message: "" };
      $("contact-name").value = "";
      $("contact-email").value = "";
      $("contact-message").value = "";
      updateMessageCounter();
      setFieldError("name", "");
      setFieldError("email", "");
      setFieldError("message", "");
      setBannerError("", null);
      writeStorage();
      showToast("已清空表单草稿");
    });

    $("btn-contact-copy").addEventListener("click", function (ev) {
      var summary = $("receipt-summary").textContent || "";
      copyTextInstant(summary, ev.currentTarget, "复制回执摘要", "已复制摘要");
    });

    // 全局键盘：Esc 关闭对比窗；Ctrl+Z / Y 仅在非文本输入框下操控工作台历史
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") {
        if (state.compareModalOpen) {
          ev.preventDefault();
          closeCompareModal();
        }
        return;
      }

      if (isTextEditable(ev.target)) return;
      var mod = ev.ctrlKey || ev.metaKey;
      if (!mod) return;
      var key = ev.key.toLowerCase();
      if (key === "z" && !ev.shiftKey) {
        if (state.undoStack.length > 0) {
          ev.preventDefault();
          handleUndo();
        }
      } else if ((key === "z" && ev.shiftKey) || key === "y") {
        if (state.redoStack.length > 0) {
          ev.preventDefault();
          handleRedo();
        }
      }
    });

    // 浏览器后退 / 前进同步路由
    window.addEventListener("popstate", function () {
      var next = parseHashRoute();
      if (next.view === "detail") {
        openDetail(next.type, next.id, { fromPopState: true });
      } else {
        returnToCatalog(true);
      }
    });

    window.addEventListener("hashchange", function () {
      var next = parseHashRoute();
      if (next.view === "detail") {
        if (state.route.view !== "detail" || state.route.type !== next.type || state.route.id !== next.id) {
          openDetail(next.type, next.id, { fromPopState: true });
        }
      } else if (state.route.view !== "catalog") {
        returnToCatalog(true);
      }
    });

    window.addEventListener("scroll", updateReadingProgress, { passive: true });
    window.addEventListener("resize", syncCompareBarOffset, { passive: true });
  }

  // ------------------------------------------------------------------------
  // Init
  // ------------------------------------------------------------------------
  function init() {
    applyTheme(state.theme);

    // 回填草稿
    $("contact-name").value = state.draft.name;
    $("contact-email").value = state.draft.email;
    $("contact-message").value = state.draft.message;
    updateMessageCounter();

    bindEvents();
    updateHistoryButtons();

    if (!API || typeof API.getBootstrap !== "function") {
      $("demo-notice-text").textContent = "未能加载本地模拟后端 mock_backend.js，请确认文件完整。";
      return;
    }

    API.getBootstrap()
      .then(function (boot) {
        state.bootstrap = boot;
        state.plan = normalizePlan(state.plan || boot.defaultPlan, boot);
        renderBootstrap();
        renderFilterStates();

        var initialRoute = parseHashRoute();
        return Promise.all([requestCatalog(), requestEvaluatePlan()]).then(function () {
          if (initialRoute.view === "detail") {
            return openDetail(initialRoute.type, initialRoute.id, { fromPopState: true });
          }
        });
      })
      .catch(function (err) {
        $("demo-notice-text").textContent = "初始化模拟服务失败：" + ((err && err.message) || "未知错误");
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();

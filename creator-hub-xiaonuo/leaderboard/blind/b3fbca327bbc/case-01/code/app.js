/* eslint-disable no-var */
/**
 * 林澈顾问工作台 · 前端核心状态、异步防竞态、历史栈与交互引擎 (app.js)
 */
(function initLincheWorkbenchApp() {
  "use strict";

  var STORAGE_KEYS = {
    THEME: "linche_theme",
    FAVORITES: "linche_favorites",
    COMPARED: "linche_compared",
    PLAN: "linche_plan",
    DRAFT: "linche_contact_draft",
    LIST_CTX: "linche_list_ctx"
  };

  var DEFAULT_PLAN = {
    modeId: "diag",
    addonIds: [],
    scaleId: "standard",
    startWeek: "2026-W49"
  };

  // 全局集中状态树
  var state = {
    theme: "light",
    profile: null,
    categories: [
      { id: "all", label: "全部方向" },
      { id: "eval", label: "评测基准" },
      { id: "agent", label: "智能体工程" },
      { id: "tool", label: "离线研究工具" }
    ],
    sortOptions: [
      { id: "featured", label: "综合推荐顺序" },
      { id: "latest", label: "按更新时间最新" },
      { id: "depth", label: "按工程复杂度优先" }
    ],
    plannerCatalog: {
      modes: [],
      addons: [],
      scales: [],
      calendarWeeks: []
    },

    // 目录检索与筛选上下文
    query: "",
    category: "all",
    sortBy: "featured",
    favoritesOnly: false,

    // 持久化工作台数据
    favoriteIds: [],
    comparedIds: [],
    plan: {
      modeId: DEFAULT_PLAN.modeId,
      addonIds: [],
      scaleId: DEFAULT_PLAN.scaleId,
      startWeek: DEFAULT_PLAN.startWeek
    },

    // 缓存与当前渲染列表
    projectCacheById: {},
    currentProjects: [],
    currentArticles: [],
    lastPlanResult: null,

    // 详情视图与返回锚点栈
    activeView: "list", // 'list' | 'detail'
    activeDetailType: null, // 'project' | 'article'
    activeDetailId: null,
    currentDetailData: null,
    savedScrollY: 0,
    lastOriginElement: null,
    lastOriginSelector: null,

    // 对比弹窗焦点记忆
    compareModalOpen: false,
    compareOriginElement: null,

    // 工作台撤销/重做历史栈（仅追踪对比篮与排期配置，不劫持输入框）
    undoStack: [],
    redoStack: [],

    // 合作咨询表单与错误跟踪
    activeErrorField: null, // 'name' | 'email' | 'message' | 'startWeek' | 'general'
    isSubmitting: false,
    isInvalidSubmitInFlight: false,
    lastReceipt: null
  };

  // 三条独立异步通道的中止控制器与单调递增序号
  var queryAbortCtrl = null;
  var querySeq = 0;

  var detailAbortCtrl = null;
  var detailSeq = 0;

  var planAbortCtrl = null;
  var planSeq = 0;

  var submitAbortCtrl = null;

  // ==========================================================================
  // 工具与本地存储辅助函数
  // ==========================================================================

  function deepClone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeGetStorage(key, fallback, useSession) {
    try {
      var store = useSession ? window.sessionStorage : window.localStorage;
      var raw = store.getItem(key);
      if (!raw) return fallback;
      return JSON.parse(raw);
    } catch (_e) {
      return fallback;
    }
  }

  function safeSetStorage(key, val, useSession) {
    try {
      var store = useSession ? window.sessionStorage : window.localStorage;
      store.setItem(key, JSON.stringify(val));
    } catch (_e) {}
  }

  function loadPersistedState() {
    try {
      var savedTheme = window.localStorage.getItem(STORAGE_KEYS.THEME);
      if (savedTheme === "dark" || savedTheme === "light") {
        state.theme = savedTheme;
      } else {
        var attrTheme = document.documentElement.getAttribute("data-theme");
        state.theme = attrTheme === "dark" ? "dark" : "light";
      }
    } catch (_e) {}

    var favs = safeGetStorage(STORAGE_KEYS.FAVORITES, []);
    if (Array.isArray(favs)) {
      state.favoriteIds = favs.filter(function (x) { return typeof x === "string"; });
    }

    var cmps = safeGetStorage(STORAGE_KEYS.COMPARED, []);
    if (Array.isArray(cmps)) {
      state.comparedIds = cmps
        .filter(function (x) { return typeof x === "string"; })
        .slice(0, 3);
    }

    var savedPlan = safeGetStorage(STORAGE_KEYS.PLAN, null);
    if (savedPlan && typeof savedPlan === "object") {
      state.plan = {
        modeId: typeof savedPlan.modeId === "string" ? savedPlan.modeId : DEFAULT_PLAN.modeId,
        addonIds: Array.isArray(savedPlan.addonIds) ? savedPlan.addonIds.slice() : [],
        scaleId: typeof savedPlan.scaleId === "string" ? savedPlan.scaleId : DEFAULT_PLAN.scaleId,
        startWeek: typeof savedPlan.startWeek === "string" ? savedPlan.startWeek : DEFAULT_PLAN.startWeek
      };
    }

    var draft = safeGetStorage(STORAGE_KEYS.DRAFT, null);
    if (draft && typeof draft === "object") {
      var nameInput = document.getElementById("contact-name-input");
      var emailInput = document.getElementById("contact-email-input");
      var msgInput = document.getElementById("contact-message-input");
      if (nameInput && typeof draft.name === "string") nameInput.value = draft.name;
      if (emailInput && typeof draft.email === "string") emailInput.value = draft.email;
      if (msgInput && typeof draft.message === "string") msgInput.value = draft.message;
      updateContactCharCounter();
    }

    // 若当前在详情页刷新，则从 sessionStorage 恢复列表筛选上下文
    var route = parseHashRoute(window.location.hash);
    if (route) {
      var listCtx = safeGetStorage(STORAGE_KEYS.LIST_CTX, null, true);
      if (listCtx && typeof listCtx === "object") {
        if (typeof listCtx.query === "string") state.query = listCtx.query;
        if (typeof listCtx.category === "string") state.category = listCtx.category;
        if (typeof listCtx.sortBy === "string") state.sortBy = listCtx.sortBy;
        if (typeof listCtx.favoritesOnly === "boolean") state.favoritesOnly = listCtx.favoritesOnly;
        if (typeof listCtx.savedScrollY === "number") state.savedScrollY = listCtx.savedScrollY;
        if (typeof listCtx.lastOriginSelector === "string") state.lastOriginSelector = listCtx.lastOriginSelector;
      }
    }
  }

  function saveContactDraft() {
    var nameInput = document.getElementById("contact-name-input");
    var emailInput = document.getElementById("contact-email-input");
    var msgInput = document.getElementById("contact-message-input");
    safeSetStorage(STORAGE_KEYS.DRAFT, {
      name: nameInput ? nameInput.value : "",
      email: emailInput ? emailInput.value : "",
      message: msgInput ? msgInput.value : ""
    });
  }

  function saveListContextToSession() {
    safeSetStorage(
      STORAGE_KEYS.LIST_CTX,
      {
        query: state.query,
        category: state.category,
        sortBy: state.sortBy,
        favoritesOnly: state.favoritesOnly,
        savedScrollY: state.savedScrollY,
        lastOriginSelector: state.lastOriginSelector
      },
      true
    );
  }

  // ==========================================================================
  // 主题切换 (Light / Dark)
  // ==========================================================================

  function applyTheme(theme) {
    var target = theme === "dark" ? "dark" : "light";
    state.theme = target;
    document.documentElement.setAttribute("data-theme", target);
    try {
      window.localStorage.setItem(STORAGE_KEYS.THEME, target);
    } catch (_e) {}

    var btn = document.getElementById("btn-theme-toggle");
    if (btn) {
      btn.textContent = target === "dark" ? "☀ 浅色模式" : "◐ 深色模式";
      btn.setAttribute("aria-pressed", target === "dark" ? "true" : "false");
      btn.setAttribute("data-theme-current", target);
    }
  }

  // ==========================================================================
  // 工作台历史栈 (Undo / Redo) —— 严禁污染输入框 Ctrl+Z
  // ==========================================================================

  function captureWorkbenchSnapshot() {
    return {
      comparedIds: state.comparedIds.slice(),
      plan: {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      }
    };
  }

  function snapshotsEqual(a, b) {
    if (!a || !b) return false;
    return JSON.stringify(a) === JSON.stringify(b);
  }

  function recordWorkbenchAction() {
    var snap = captureWorkbenchSnapshot();
    var top = state.undoStack.length > 0 ? state.undoStack[state.undoStack.length - 1] : null;
    if (!snapshotsEqual(snap, top)) {
      state.undoStack.push(snap);
      if (state.undoStack.length > 40) state.undoStack.shift();
    }
    state.redoStack = [];
    updateHistoryButtonsUI();
  }

  function applyWorkbenchSnapshot(snap) {
    if (!snap) return;
    state.comparedIds = Array.isArray(snap.comparedIds) ? snap.comparedIds.slice(0, 3) : [];
    state.plan = {
      modeId: snap.plan.modeId,
      addonIds: Array.isArray(snap.plan.addonIds) ? snap.plan.addonIds.slice() : [],
      scaleId: snap.plan.scaleId,
      startWeek: snap.plan.startWeek
    };

    safeSetStorage(STORAGE_KEYS.COMPARED, state.comparedIds);
    safeSetStorage(STORAGE_KEYS.PLAN, state.plan);

    renderProjectCardsCompareState();
    renderCompareBar();
    renderComparePanelContent();
    renderEstimatorControlsState();
    runEvaluatePlan();
    updateContactContextPreview();
    updateHistoryButtonsUI();
  }

  function undoWorkbench() {
    if (state.undoStack.length === 0) return;
    var currentSnap = captureWorkbenchSnapshot();
    var prevSnap = state.undoStack.pop();
    state.redoStack.push(currentSnap);
    applyWorkbenchSnapshot(prevSnap);
  }

  function redoWorkbench() {
    if (state.redoStack.length === 0) return;
    var currentSnap = captureWorkbenchSnapshot();
    var nextSnap = state.redoStack.pop();
    state.undoStack.push(currentSnap);
    applyWorkbenchSnapshot(nextSnap);
  }

  function updateHistoryButtonsUI() {
    var undoBtn = document.getElementById("btn-undo");
    var redoBtn = document.getElementById("btn-redo");
    if (undoBtn) {
      var canUndo = state.undoStack.length > 0;
      undoBtn.disabled = !canUndo;
      undoBtn.setAttribute("aria-disabled", canUndo ? "false" : "true");
      undoBtn.textContent = canUndo ? ("↶ 撤销 (" + state.undoStack.length + ")") : "↶ 撤销";
    }
    if (redoBtn) {
      var canRedo = state.redoStack.length > 0;
      redoBtn.disabled = !canRedo;
      redoBtn.setAttribute("aria-disabled", canRedo ? "false" : "true");
      redoBtn.textContent = canRedo ? ("↷ 重做 (" + state.redoStack.length + ")") : "↷ 重做";
    }
  }

  // ==========================================================================
  // 首屏初始化与个人信息渲染
  // ==========================================================================

  function renderProfileAndCatalogMeta(bootData) {
    if (!bootData) return;
    if (bootData.profile) {
      state.profile = bootData.profile;
      var p = bootData.profile;
      var studioEl = document.getElementById("header-studio-name");
      var locEl = document.getElementById("header-location");
      var demoText = document.getElementById("demo-notice-text");
      var demoEmail = document.getElementById("demo-email-badge");
      var heroLoc = document.getElementById("hero-location-tag");
      var heroTitle = document.getElementById("hero-title-el");
      var heroTagline = document.getElementById("hero-tagline-el");
      var heroBio = document.getElementById("hero-bio-el");
      var heroEmailHint = document.getElementById("hero-email-hint");
      var metricsContainer = document.getElementById("hero-metrics-list");

      if (studioEl) studioEl.textContent = p.studio;
      if (locEl) locEl.textContent = p.location;
      if (demoText) demoText.textContent = p.demoNotice;
      if (demoEmail) {
        demoEmail.textContent = "联系邮箱：" + p.contactEmail + "（" + p.contactEmailNote + "）";
      }
      if (heroLoc) heroLoc.textContent = p.location + " · " + p.studio;
      if (heroTitle) heroTitle.textContent = p.name + " — " + p.title;
      if (heroTagline) heroTagline.textContent = p.tagline;
      if (heroBio) heroBio.textContent = p.bio;
      if (heroEmailHint) {
        heroEmailHint.textContent = "演示邮箱：" + p.contactEmail + "（" + p.contactEmailNote + "）";
      }
      if (metricsContainer && Array.isArray(p.metrics)) {
        metricsContainer.innerHTML = p.metrics
          .map(function (m) {
            return (
              '<div class="metric-item">' +
              '<span class="metric-label">' + escapeHtml(m.label) + "</span>" +
              '<span class="metric-value">' + escapeHtml(m.value) + "</span>" +
              "</div>"
            );
          })
          .join("");
      }
    }

    if (Array.isArray(bootData.categories) && bootData.categories.length > 0) {
      state.categories = bootData.categories;
      renderCategoryOptions();
    }

    if (Array.isArray(bootData.sortOptions) && bootData.sortOptions.length > 0) {
      state.sortOptions = bootData.sortOptions;
      renderSortOptions();
    }

    if (bootData.plannerCatalog) {
      state.plannerCatalog = bootData.plannerCatalog;
      renderEstimatorCatalogControls();
    }
  }

  function renderCategoryOptions() {
    var container = document.getElementById("category-filter-container");
    if (!container) return;
    container.innerHTML = state.categories
      .map(function (cat) {
        var isActive = state.category === cat.id;
        return (
          '<button type="button" class="filter-pill" data-testid="category-option" data-category="' +
          escapeHtml(cat.id) +
          '" aria-pressed="' +
          (isActive ? "true" : "false") +
          '" data-active="' +
          (isActive ? "true" : "false") +
          '">' +
          escapeHtml(cat.label) +
          "</button>"
        );
      })
      .join("");
  }

  function renderSortOptions() {
    var selectEl = document.getElementById("sort-select-el");
    if (!selectEl) return;
    selectEl.innerHTML = state.sortOptions
      .map(function (opt) {
        var selected = state.sortBy === opt.id ? " selected" : "";
        return (
          '<option value="' + escapeHtml(opt.id) + '"' + selected + ">" +
          escapeHtml(opt.label) +
          "</option>"
        );
      })
      .join("");
    selectEl.value = state.sortBy;
  }

  function syncToolbarControlsUI() {
    var searchInput = document.getElementById("search-input-el");
    var clearBtn = document.getElementById("btn-search-clear");
    if (searchInput && searchInput.value !== state.query) {
      searchInput.value = state.query;
    }
    if (clearBtn) {
      clearBtn.hidden = !state.query;
    }

    var catBtns = document.querySelectorAll("[data-testid='category-option']");
    catBtns.forEach(function (btn) {
      var catId = btn.getAttribute("data-category");
      var active = catId === state.category;
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      btn.setAttribute("data-active", active ? "true" : "false");
    });

    var favFilterBtn = document.getElementById("btn-favorite-filter");
    var favCountNum = document.getElementById("fav-count-num");
    if (favFilterBtn) {
      favFilterBtn.setAttribute("aria-pressed", state.favoritesOnly ? "true" : "false");
      favFilterBtn.setAttribute("data-active", state.favoritesOnly ? "true" : "false");
    }
    if (favCountNum) {
      favCountNum.textContent = String(state.favoriteIds.length);
    }

    var sortSelect = document.getElementById("sort-select-el");
    if (sortSelect && sortSelect.value !== state.sortBy) {
      sortSelect.value = state.sortBy;
    }
  }

  // ==========================================================================
  // 异步通道 1：跨项目与长文全文检索 (queryCatalog)
  // ==========================================================================

  function runCatalogQuery() {
    syncToolbarControlsUI();

    if (queryAbortCtrl) {
      queryAbortCtrl.abort();
    }
    var ctrl = new AbortController();
    queryAbortCtrl = ctrl;
    var seq = ++querySeq;

    var statusEl = document.getElementById("catalog-status-text");
    if (statusEl) {
      statusEl.textContent = "正在检索匹配内容...";
    }

    window.LincheMockAPI.queryCatalog(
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
        if (seq !== querySeq) return;
        var projects = Array.isArray(res.projects) ? res.projects : [];
        var articles = Array.isArray(res.articles) ? res.articles : [];

        projects.forEach(function (p) {
          state.projectCacheById[p.id] = deepClone(p);
        });

        state.currentProjects = projects;
        state.currentArticles = articles;

        renderCatalogResults(projects, articles);
        renderCompareBar();
        renderComparePanelContent();
        updateContactContextPreview();
      })
      .catch(function (err) {
        if (err && (err.code === "ABORTED" || err.name === "AbortError")) return;
        if (seq !== querySeq) return;
        if (statusEl) {
          statusEl.textContent = "检索加载出现异常，请重试。";
        }
      });
  }

  function renderCatalogResults(projects, articles) {
    var projContainer = document.getElementById("project-list-container");
    var artContainer = document.getElementById("article-list-container");
    var projBadge = document.getElementById("project-count-badge");
    var artBadge = document.getElementById("article-count-badge");
    var emptyBox = document.getElementById("empty-state-box");
    var emptyDesc = document.getElementById("empty-state-desc");
    var statusEl = document.getElementById("catalog-status-text");

    if (projBadge) projBadge.textContent = "匹配 " + projects.length + " 份代表方案";
    if (artBadge) artBadge.textContent = "匹配 " + articles.length + " 篇实测长文";

    var hasNoProjects = projects.length === 0;
    var hasNoArticles = articles.length === 0;
    var showEmpty = (hasNoProjects && hasNoArticles) || (hasNoProjects && (state.query || state.favoritesOnly || state.category !== "all"));

    if (emptyBox) {
      emptyBox.hidden = !showEmpty;
      if (showEmpty && emptyDesc) {
        var reasons = [];
        if (state.query) reasons.push("关键词“" + state.query + "”");
        if (state.category !== "all") reasons.push("方向“" + state.category + "”");
        if (state.favoritesOnly) reasons.push("“只看已收藏”");
        emptyDesc.textContent =
          "当前筛选条件（" +
          (reasons.length ? reasons.join(" + ") : "组合过滤") +
          "）下未找到匹配的代表方案。您可以点击下方按钮一键重置筛选并恢复全部列表，或点选推荐技术词重新检索：";
      }
    }

    if (statusEl) {
      statusEl.textContent =
        "已加载 " + projects.length + " 份项目方案 · " + articles.length + " 篇实测长文";
    }

    if (projContainer) {
      projContainer.innerHTML = projects
        .map(function (p) {
          var isFav = state.favoriteIds.indexOf(p.id) !== -1;
          var isCmp = state.comparedIds.indexOf(p.id) !== -1;
          var metricsHtml = (p.metricList || [])
            .map(function (m) {
              return (
                '<div class="mini-metric">' +
                '<div class="mini-metric-head"><span>' +
                escapeHtml(m.axis) +
                "</span><span>" +
                escapeHtml(m.score) +
                "</span></div>" +
                '<div class="mini-bar-track"><div class="mini-bar-fill" style="width:' +
                Math.min(100, Math.max(0, Number(m.score) || 0)) +
                '%"></div></div>' +
                "</div>"
              );
            })
            .join("");

          var delivHtml = (p.deliverables || [])
            .map(function (d) {
              return "<li>" + escapeHtml(d) + "</li>";
            })
            .join("");

          var tagsHtml = (p.tags || [])
            .map(function (t) {
              return '<span class="tag-chip">' + escapeHtml(t) + "</span>";
            })
            .join("");

          return (
            '<article class="project-card" data-testid="project-card" data-id="' +
            escapeHtml(p.id) +
            '" data-compared="' +
            (isCmp ? "true" : "false") +
            '">' +
            "<div>" +
            '<div class="card-meta-row">' +
            '<span class="badge-cat">' +
            escapeHtml(p.categoryLabel) +
            "</span>" +
            '<div style="display:flex;gap:0.35rem;flex-wrap:wrap;">' +
            '<span class="badge-meta">' +
            escapeHtml(p.durationHint) +
            "</span>" +
            '<span class="badge-meta">复杂度 ' +
            escapeHtml(p.depthScore) +
            "</span>" +
            '<span class="badge-meta">' +
            escapeHtml(p.date) +
            "</span>" +
            "</div>" +
            "</div>" +
            '<h3 class="card-title">' +
            escapeHtml(p.title) +
            "</h3>" +
            '<p class="card-summary">' +
            escapeHtml(p.summary) +
            "</p>" +
            '<div class="card-body-split">' +
            '<div class="card-split-left">' +
            '<div class="scenario-box"><strong>适用场景：</strong>' +
            escapeHtml(p.scenario) +
            "</div>" +
            '<ul class="deliverables-list">' +
            delivHtml +
            "</ul>" +
            "</div>" +
            '<div class="card-split-right">' +
            '<div class="mini-metrics-grid">' +
            metricsHtml +
            "</div>" +
            '<div class="tag-row">' +
            tagsHtml +
            "</div>" +
            "</div>" +
            "</div>" +
            "</div>" +
            '<div class="card-footer-actions">' +
            '<button type="button" class="btn-primary" data-testid="project-open" data-id="' +
            escapeHtml(p.id) +
            '">查看方案详情 →</button>' +
            '<div class="card-btn-group">' +
            '<button type="button" class="btn-card-action" data-testid="favorite-btn" data-id="' +
            escapeHtml(p.id) +
            '" aria-pressed="' +
            (isFav ? "true" : "false") +
            '" data-favorited="' +
            (isFav ? "true" : "false") +
            '">' +
            (isFav ? "★ 已收藏" : "☆ 收藏") +
            "</button>" +
            '<button type="button" class="btn-card-action" data-testid="compare-toggle" data-id="' +
            escapeHtml(p.id) +
            '" aria-pressed="' +
            (isCmp ? "true" : "false") +
            '" data-compared="' +
            (isCmp ? "true" : "false") +
            '">' +
            (isCmp ? "✓ 已入对比" : "+ 加入对比") +
            "</button>" +
            "</div>" +
            "</div>" +
            "</article>"
          );
        })
        .join("");
    }

    if (artContainer) {
      artContainer.innerHTML = articles
        .map(function (a) {
          var tagsHtml = (a.tags || [])
            .map(function (t) {
              return '<span class="tag-chip">' + escapeHtml(t) + "</span>";
            })
            .join("");

          return (
            '<article class="article-card" data-testid="article-card" data-id="' +
            escapeHtml(a.id) +
            '">' +
            "<div>" +
            '<div class="card-meta-row">' +
            '<span class="badge-cat">' +
            escapeHtml(a.category) +
            "</span>" +
            '<div style="display:flex;gap:0.4rem;">' +
            '<span class="badge-meta">' +
            escapeHtml(a.date) +
            "</span>" +
            '<span class="badge-meta">约 ' +
            escapeHtml(a.readingMinutes) +
            " 分钟阅读 · " +
            escapeHtml(a.tocCount) +
            " 节</span>" +
            "</div>" +
            "</div>" +
            '<h3 class="card-title">' +
            escapeHtml(a.title) +
            "</h3>" +
            '<p class="card-summary">' +
            escapeHtml(a.summary) +
            "</p>" +
            "</div>" +
            '<div class="card-footer-actions">' +
            '<div class="tag-row">' +
            tagsHtml +
            "</div>" +
            '<button type="button" class="btn-secondary" data-testid="article-open" data-id="' +
            escapeHtml(a.id) +
            '">阅读全文与实测数据 →</button>' +
            "</div>" +
            "</article>"
          );
        })
        .join("");
    }
  }

  function renderProjectCardsCompareState() {
    var cards = document.querySelectorAll("[data-testid='project-card']");
    cards.forEach(function (card) {
      var pid = card.getAttribute("data-id");
      var isCmp = state.comparedIds.indexOf(pid) !== -1;
      card.setAttribute("data-compared", isCmp ? "true" : "false");
      var cmpBtn = card.querySelector("[data-testid='compare-toggle']");
      if (cmpBtn) {
        cmpBtn.setAttribute("aria-pressed", isCmp ? "true" : "false");
        cmpBtn.setAttribute("data-compared", isCmp ? "true" : "false");
        cmpBtn.textContent = isCmp ? "✓ 已入对比" : "+ 加入对比";
      }
    });
  }

  function renderProjectCardsFavoriteState() {
    var cards = document.querySelectorAll("[data-testid='project-card']");
    cards.forEach(function (card) {
      var pid = card.getAttribute("data-id");
      var isFav = state.favoriteIds.indexOf(pid) !== -1;
      var favBtn = card.querySelector("[data-testid='favorite-btn']");
      if (favBtn) {
        favBtn.setAttribute("aria-pressed", isFav ? "true" : "false");
        favBtn.setAttribute("data-favorited", isFav ? "true" : "false");
        favBtn.textContent = isFav ? "★ 已收藏" : "☆ 收藏";
      }
    });
    var favCountNum = document.getElementById("fav-count-num");
    if (favCountNum) {
      favCountNum.textContent = String(state.favoriteIds.length);
    }
  }

  function toggleFavorite(projectId) {
    if (!projectId) return;
    var idx = state.favoriteIds.indexOf(projectId);
    if (idx === -1) {
      state.favoriteIds.push(projectId);
    } else {
      state.favoriteIds.splice(idx, 1);
    }
    safeSetStorage(STORAGE_KEYS.FAVORITES, state.favoriteIds);
    renderProjectCardsFavoriteState();
    if (state.favoritesOnly) {
      runCatalogQuery();
    }
  }

  function toggleCompare(projectId) {
    if (!projectId) return;
    var idx = state.comparedIds.indexOf(projectId);
    if (idx === -1) {
      if (state.comparedIds.length >= 3) {
        var statusEl = document.getElementById("catalog-status-text");
        if (statusEl) {
          statusEl.textContent = "提示：最多可同时横向对比 3 份项目方案，请先移除一项后再添加。";
        }
        return;
      }
      recordWorkbenchAction();
      state.comparedIds.push(projectId);
    } else {
      recordWorkbenchAction();
      state.comparedIds.splice(idx, 1);
    }
    safeSetStorage(STORAGE_KEYS.COMPARED, state.comparedIds);
    renderProjectCardsCompareState();
    renderCompareBar();
    renderComparePanelContent();
    updateContactContextPreview();
  }

  function clearCompareBasket() {
    if (state.comparedIds.length === 0) return;
    recordWorkbenchAction();
    state.comparedIds = [];
    safeSetStorage(STORAGE_KEYS.COMPARED, state.comparedIds);
    renderProjectCardsCompareState();
    renderCompareBar();
    renderComparePanelContent();
    updateContactContextPreview();
    if (state.compareModalOpen) {
      closeComparePanel();
    }
  }

  // ==========================================================================
  // 对比状态栏与原生 <svg> 多维能力对比图 + 并排规格表
  // ==========================================================================

  function getComparedProjectsList() {
    return state.comparedIds
      .map(function (id) {
        return state.projectCacheById[id] || null;
      })
      .filter(Boolean);
  }

  function renderCompareBar() {
    var bar = document.getElementById("compare-bar-el");
    var countText = document.getElementById("compare-count-text");
    var pillsBox = document.getElementById("compare-pills-container");
    if (!bar) return;

    var count = state.comparedIds.length;
    if (count === 0) {
      bar.hidden = true;
      return;
    }

    bar.hidden = false;
    if (countText) {
      countText.textContent = "已选 " + count + " / 3 份对比方案";
    }
    if (pillsBox) {
      var list = getComparedProjectsList();
      pillsBox.innerHTML = list
        .map(function (p) {
          return (
            '<span class="compare-pill">' +
            escapeHtml(p.title) +
            '<button type="button" data-remove-compare="' +
            escapeHtml(p.id) +
            '" style="background:transparent;border:none;color:inherit;font-weight:800;padding:0 0.2rem;" aria-label="移除对比项 ' +
            escapeHtml(p.title) +
            '">✕</button>' +
            "</span>"
          );
        })
        .join("");
    }
  }

  function openComparePanel(triggerEl) {
    if (state.comparedIds.length === 0) return;
    state.compareOriginElement = triggerEl || document.activeElement;
    state.compareModalOpen = true;
    renderComparePanelContent();

    var modal = document.getElementById("compare-panel-modal");
    if (modal) {
      modal.hidden = false;
      var closeBtn = document.getElementById("btn-compare-close");
      if (closeBtn) {
        closeBtn.focus({ preventScroll: true });
      }
    }
  }

  function closeComparePanel() {
    state.compareModalOpen = false;
    var modal = document.getElementById("compare-panel-modal");
    if (modal) {
      modal.hidden = true;
    }
    if (state.compareOriginElement && typeof state.compareOriginElement.focus === "function") {
      try {
        state.compareOriginElement.focus({ preventScroll: true });
      } catch (_e) {}
    }
  }

  function renderComparePanelContent() {
    var svg = document.getElementById("compare-chart-svg");
    var tableWrap = document.getElementById("compare-table-container");
    if (!svg || !tableWrap) return;

    var items = getComparedProjectsList();
    if (items.length === 0) {
      svg.innerHTML =
        '<text x="420" y="160" text-anchor="middle" fill="var(--text-muted)" font-size="14">尚未选择对比项目</text>';
      tableWrap.innerHTML = "";
      return;
    }

    var axes = items[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var palette = ["var(--chart-c1)", "var(--chart-c2)", "var(--chart-c3)"];

    // 左侧四维雷达图 (cx=175, cy=166, r=86)
    var cx = 175;
    var cy = 166;
    var maxR = 86;
    var angles = [-Math.PI / 2, 0, Math.PI / 2, Math.PI];

    var svgParts = [];

    // 标题
    svgParts.push(
      '<text x="175" y="24" text-anchor="middle" fill="var(--text-primary)" font-size="13" font-weight="700">四维量化能力雷达图谱</text>'
    );
    svgParts.push(
      '<text x="605" y="24" text-anchor="middle" fill="var(--text-primary)" font-size="13" font-weight="700">分维度量化得分横向对照 (0–100)</text>'
    );

    // 雷达同心网格 (25, 50, 75, 100)
    [0.25, 0.5, 0.75, 1].forEach(function (ratio) {
      var r = maxR * ratio;
      var pts = angles
        .map(function (ang) {
          return (cx + r * Math.cos(ang)).toFixed(1) + "," + (cy + r * Math.sin(ang)).toFixed(1);
        })
        .join(" ");
      svgParts.push(
        '<polygon points="' +
          pts +
          '" fill="none" stroke="var(--chart-grid)" stroke-width="1" stroke-dasharray="' +
          (ratio === 1 ? "none" : "3,3") +
          '" />'
      );
    });

    // 雷达轴线与轴标签
    var labelPos = [
      { x: cx, y: cy - maxR - 14, anchor: "middle" },
      { x: cx + maxR + 12, y: cy + 4, anchor: "start" },
      { x: cx, y: cy + maxR + 22, anchor: "middle" },
      { x: cx - maxR - 12, y: cy + 4, anchor: "end" }
    ];

    angles.forEach(function (ang, idx) {
      var x2 = (cx + maxR * Math.cos(ang)).toFixed(1);
      var y2 = (cy + maxR * Math.sin(ang)).toFixed(1);
      svgParts.push(
        '<line x1="' + cx + '" y1="' + cy + '" x2="' + x2 + '" y2="' + y2 + '" stroke="var(--chart-axis)" stroke-width="1" />'
      );
      var lp = labelPos[idx];
      svgParts.push(
        '<text x="' +
          lp.x +
          '" y="' +
          lp.y +
          '" text-anchor="' +
          lp.anchor +
          '" fill="var(--text-primary)" font-size="12" font-weight="700">' +
          escapeHtml(axes[idx] || "") +
          "</text>"
      );
    });

    // 雷达多边形与顶点
    items.forEach(function (proj, pIdx) {
      var color = palette[pIdx % palette.length];
      var coords = angles.map(function (ang, aIdx) {
        var axisName = axes[aIdx];
        var score = (proj.metrics && Number(proj.metrics[axisName])) || 0;
        var r = maxR * (Math.min(100, Math.max(0, score)) / 100);
        return {
          x: (cx + r * Math.cos(ang)).toFixed(1),
          y: (cy + r * Math.sin(ang)).toFixed(1),
          score: score
        };
      });
      var polyPoints = coords.map(function (c) { return c.x + "," + c.y; }).join(" ");
      svgParts.push(
        '<polygon points="' +
          polyPoints +
          '" fill="' +
          color +
          '" fill-opacity="0.18" stroke="' +
          color +
          '" stroke-width="2.5" />'
      );
      coords.forEach(function (c) {
        svgParts.push(
          '<circle cx="' + c.x + '" cy="' + c.y + '" r="4" fill="' + color + '" />'
        );
      });
    });

    // 右侧图例栏 (x=385..820, y=46)
    items.forEach(function (proj, pIdx) {
      var color = palette[pIdx % palette.length];
      var lx = 385 + pIdx * 148;
      var shortTitle = proj.title.length > 10 ? proj.title.slice(0, 10) + "…" : proj.title;
      svgParts.push(
        '<rect x="' + lx + '" y="38" width="12" height="12" rx="3" fill="' + color + '" />'
      );
      svgParts.push(
        '<text x="' +
          (lx + 17) +
          '" y="48" fill="var(--text-primary)" font-size="11.5" font-weight="700">' +
          escapeHtml(shortTitle) +
          "</text>"
      );
    });

    // 右侧四维分组水平条形图 (y=72..285)
    var barStartX = 485;
    var barMaxW = 290;
    axes.forEach(function (axisName, aIdx) {
      var groupY = 74 + aIdx * 58;
      svgParts.push(
        '<text x="475" y="' +
          (groupY + 20) +
          '" text-anchor="end" fill="var(--text-primary)" font-size="12" font-weight="700">' +
          escapeHtml(axisName) +
          "</text>"
      );

      items.forEach(function (proj, pIdx) {
        var color = palette[pIdx % palette.length];
        var score = (proj.metrics && Number(proj.metrics[axisName])) || 0;
        var w = Math.round((Math.min(100, Math.max(0, score)) / 100) * barMaxW);
        var by = groupY + pIdx * 14;
        svgParts.push(
          '<rect x="' +
            barStartX +
            '" y="' +
            by +
            '" width="' +
            barMaxW +
            '" height="10" rx="5" fill="var(--chart-grid)" fill-opacity="0.45" />'
        );
        svgParts.push(
          '<rect x="' +
            barStartX +
            '" y="' +
            by +
            '" width="' +
            w +
            '" height="10" rx="5" fill="' +
            color +
            '" />'
        );
        svgParts.push(
          '<text x="' +
            (barStartX + w + 8) +
            '" y="' +
            (by + 9) +
            '" fill="var(--text-primary)" font-size="11" font-weight="700">' +
            escapeHtml(score) +
            "</text>"
        );
      });
    });

    svg.innerHTML = svgParts.join("");

    // 构建并排对比表格
    var headCols = items
      .map(function (p) {
        return (
          "<th>" +
          '<div style="font-size:0.95rem;font-weight:800;margin-bottom:0.25rem;">' +
          escapeHtml(p.title) +
          "</div>" +
          '<div style="display:flex;gap:0.35rem;flex-wrap:wrap;align-items:center;">' +
          '<span class="badge-cat">' +
          escapeHtml(p.categoryLabel) +
          "</span>" +
          '<button type="button" class="btn-tool" data-remove-compare="' +
          escapeHtml(p.id) +
          '">移除</button>' +
          "</div>" +
          "</th>"
        );
      })
      .join("");

    function buildRow(label, renderCellFn) {
      return (
        "<tr><th>" +
        escapeHtml(label) +
        "</th>" +
        items.map(renderCellFn).join("") +
        "</tr>"
      );
    }

    var rowsHtml = [
      buildRow("工程复杂度与周期", function (p) {
        return (
          "<td><strong>复杂度 " +
          escapeHtml(p.depthScore) +
          " / 100</strong> · " +
          escapeHtml(p.durationHint) +
          "（更新于 " +
          escapeHtml(p.date) +
          "）</td>"
        );
      }),
      buildRow("四维能力量化得分", function (p) {
        var lines = axes
          .map(function (ax) {
            return escapeHtml(ax) + "：<strong>" + escapeHtml(p.metrics[ax]) + "</strong>";
          })
          .join(" ｜ ");
        return "<td>" + lines + "</td>";
      }),
      buildRow("适用团队场景", function (p) {
        return "<td>" + escapeHtml(p.scenario) + "</td>";
      }),
      buildRow("核心交付物清单", function (p) {
        var lis = (p.deliverables || [])
          .map(function (d) {
            return "<li>" + escapeHtml(d) + "</li>";
          })
          .join("");
        return '<td><ul style="margin:0;padding-left:1.1rem;">' + lis + "</ul></td>";
      }),
      buildRow("关键技术标签", function (p) {
        return "<td>" + escapeHtml((p.tags || []).join(" / ")) + "</td>";
      })
    ].join("");

    tableWrap.innerHTML =
      '<table class="compare-table">' +
      "<thead><tr><th>对比维度</th>" +
      headCols +
      "</tr></thead>" +
      "<tbody>" +
      rowsHtml +
      "</tbody></table>";
  }

  // ==========================================================================
  // 异步通道 2：详情阅读视图、路由同步、阅读进度与目录高亮 (getDetail)
  // ==========================================================================

  function parseHashRoute(hashStr) {
    var raw = String(hashStr || "").replace(/^#\/?/, "").trim();
    if (!raw) return null;
    var parts = raw.split("/");
    if (parts[0] === "detail" && parts.length >= 3) {
      return { type: parts[1], id: decodeURIComponent(parts[2]) };
    }
    if ((parts[0] === "article" || parts[0] === "project") && parts.length >= 2) {
      return { type: parts[0], id: decodeURIComponent(parts[1]) };
    }
    return null;
  }

  function openDetailView(type, id, triggerEl, skipHistoryPush) {
    if (!type || !id) return;

    if (state.activeView === "list") {
      state.savedScrollY = window.scrollY || document.documentElement.scrollTop || 0;
      if (triggerEl) {
        state.lastOriginElement = triggerEl;
        state.lastOriginSelector =
          "[data-testid='" +
          (type === "article" ? "article-card" : "project-card") +
          "'][data-id='" +
          id +
          "'] [data-testid='" +
          (type === "article" ? "article-open" : "project-open") +
          "']";
      }
      saveListContextToSession();
    }

    state.activeView = "detail";
    state.activeDetailType = type;
    state.activeDetailId = id;

    if (!skipHistoryPush) {
      var targetHash = "#" + type + "/" + encodeURIComponent(id);
      if (window.location.hash !== targetHash) {
        try {
          window.history.pushState({ view: "detail", type: type, id: id }, "", targetHash);
        } catch (_e) {
          window.location.hash = targetHash;
        }
      }
    }

    var detailSection = document.getElementById("detail-view-section");
    var mainFlow = document.getElementById("workbench-main-flow");
    if (detailSection) detailSection.hidden = false;
    if (mainFlow) mainFlow.hidden = true;

    window.scrollTo(0, 0);
    fetchAndRenderDetail(type, id);
  }

  function closeDetailView(skipHistoryPush) {
    if (detailAbortCtrl) {
      detailAbortCtrl.abort();
      detailAbortCtrl = null;
    }
    detailSeq += 1;

    state.activeView = "list";
    state.activeDetailType = null;
    state.activeDetailId = null;

    var detailSection = document.getElementById("detail-view-section");
    var mainFlow = document.getElementById("workbench-main-flow");
    if (detailSection) detailSection.hidden = true;
    if (mainFlow) mainFlow.hidden = false;

    if (!skipHistoryPush) {
      try {
        window.history.pushState(
          { view: "list" },
          "",
          window.location.pathname + window.location.search
        );
      } catch (_e) {}
    }

    window.scrollTo(0, state.savedScrollY || 0);

    var targetEl = state.lastOriginElement;
    if ((!targetEl || !document.body.contains(targetEl)) && state.lastOriginSelector) {
      try {
        targetEl = document.querySelector(state.lastOriginSelector);
      } catch (_e) {}
    }
    if (targetEl && typeof targetEl.focus === "function") {
      try {
        targetEl.focus({ preventScroll: true });
      } catch (_e) {}
    }
  }

  function fetchAndRenderDetail(type, id) {
    if (detailAbortCtrl) {
      detailAbortCtrl.abort();
    }
    var ctrl = new AbortController();
    detailAbortCtrl = ctrl;
    var seq = ++detailSeq;

    var prevBtn = document.getElementById("btn-article-prev");
    var nextBtn = document.getElementById("btn-article-next");
    var prevBtnBot = document.getElementById("btn-article-prev-bottom");
    var nextBtnBot = document.getElementById("btn-article-next-bottom");

    // 先根据缓存立即预填充标题，防止连续快速切换时画面空白闪烁
    var titleEl = document.getElementById("detail-title-el");
    if (type === "project" && state.projectCacheById[id] && titleEl) {
      titleEl.textContent = state.projectCacheById[id].title;
    }

    window.LincheMockAPI.getDetail({ type: type, id: id }, { signal: ctrl.signal })
      .then(function (res) {
        if (seq !== detailSeq || state.activeView !== "detail") return;
        state.currentDetailData = res;
        renderDetailContent(res);
      })
      .catch(function (err) {
        if (err && (err.code === "ABORTED" || err.name === "AbortError")) return;
        if (seq !== detailSeq || state.activeView !== "detail") return;
        var bodyEl = document.getElementById("detail-body-el");
        if (titleEl) titleEl.textContent = "无法加载指定内容";
        if (bodyEl) {
          bodyEl.innerHTML =
            "<p>" + escapeHtml((err && err.message) || "找不到请求的项目或文章。") + "</p>";
        }
        if (prevBtn) prevBtn.hidden = true;
        if (nextBtn) nextBtn.hidden = true;
        if (prevBtnBot) prevBtnBot.hidden = true;
        if (nextBtnBot) nextBtnBot.hidden = true;
      });
  }

  function renderDetailContent(res) {
    if (!res || !res.item) return;
    var item = res.item;
    var metaRow = document.getElementById("detail-meta-row");
    var titleEl = document.getElementById("detail-title-el");
    var summaryEl = document.getElementById("detail-summary-el");
    var tocList = document.getElementById("article-toc-list");
    var bodyEl = document.getElementById("detail-body-el");
    var prevBtn = document.getElementById("btn-article-prev");
    var nextBtn = document.getElementById("btn-article-next");
    var prevBtnBot = document.getElementById("btn-article-prev-bottom");
    var nextBtnBot = document.getElementById("btn-article-next-bottom");

    if (titleEl) titleEl.textContent = item.title;
    if (summaryEl) summaryEl.textContent = item.summary;

    if (res.type === "article") {
      if (metaRow) {
        metaRow.innerHTML =
          '<span class="badge-cat">' +
          escapeHtml(item.category) +
          "</span>" +
          '<span class="badge-meta">发布于 ' +
          escapeHtml(item.date) +
          " · 约 " +
          escapeHtml(item.readingMinutes) +
          " 分钟阅读</span>";
      }

      var tocItems = Array.isArray(item.toc) ? item.toc : [];
      if (tocList) {
        tocList.innerHTML = tocItems
          .map(function (t, idx) {
            return (
              "<li>" +
              '<button type="button" class="toc-btn' +
              (idx === 0 ? " active" : "") +
              '" data-toc-id="' +
              escapeHtml(t.id) +
              '" data-active="' +
              (idx === 0 ? "true" : "false") +
              '">' +
              escapeHtml(t.title) +
              "</button>" +
              "</li>"
            );
          })
          .join("");
      }

      if (bodyEl) {
        bodyEl.innerHTML = item.bodyHtml || "";
        // 为正文内所有宽表格包裹局部横向滚动容器，杜绝窄屏撑破视口
        var tables = bodyEl.querySelectorAll("table");
        tables.forEach(function (tbl) {
          if (tbl.parentElement && tbl.parentElement.classList.contains("table-scroll-wrap")) {
            return;
          }
          var wrapper = document.createElement("div");
          wrapper.className = "table-scroll-wrap";
          tbl.parentNode.insertBefore(wrapper, tbl);
          wrapper.appendChild(tbl);
        });
      }

      var hasPrev = Boolean(item.prevArticle && item.prevArticle.id);
      var hasNext = Boolean(item.nextArticle && item.nextArticle.id);

      [prevBtn, prevBtnBot].forEach(function (btn) {
        if (!btn) return;
        btn.hidden = !hasPrev;
        if (hasPrev) {
          btn.setAttribute("data-target-id", item.prevArticle.id);
          btn.textContent = "← 上一篇：" + item.prevArticle.title.slice(0, 12) + "…";
        }
      });

      [nextBtn, nextBtnBot].forEach(function (btn) {
        if (!btn) return;
        btn.hidden = !hasNext;
        if (hasNext) {
          btn.setAttribute("data-target-id", item.nextArticle.id);
          btn.textContent = "下一篇：" + item.nextArticle.title.slice(0, 12) + "… →";
        }
      });
    } else if (res.type === "project") {
      if (metaRow) {
        metaRow.innerHTML =
          '<span class="badge-cat">' +
          escapeHtml(item.categoryLabel) +
          "</span>" +
          '<span class="badge-meta">' +
          escapeHtml(item.durationHint) +
          " · 工程复杂度 " +
          escapeHtml(item.depthScore) +
          "</span>";
      }

      var projToc = [
        { id: "proj-sec-bg", title: "一、业务痛点与方案设计背景" },
        { id: "proj-sec-deliv", title: "二、核心工程交付物与适用场景" },
        { id: "proj-sec-arch", title: "三、架构解耦说明与四维能力指标" }
      ];
      if (tocList) {
        tocList.innerHTML = projToc
          .map(function (t, idx) {
            return (
              "<li>" +
              '<button type="button" class="toc-btn' +
              (idx === 0 ? " active" : "") +
              '" data-toc-id="' +
              escapeHtml(t.id) +
              '" data-active="' +
              (idx === 0 ? "true" : "false") +
              '">' +
              escapeHtml(t.title) +
              "</button>" +
              "</li>"
            );
          })
          .join("");
      }

      if (bodyEl) {
        var paras = (item.detailParagraphs || [])
          .map(function (p) { return "<p>" + escapeHtml(p) + "</p>"; })
          .join("");
        var delivs = (item.deliverables || [])
          .map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; })
          .join("");
        var metricRows = (item.metricList || [])
          .map(function (m) {
            return (
              "<tr><td>" +
              escapeHtml(m.axis) +
              "</td><td><strong>" +
              escapeHtml(m.score) +
              " / 100</strong></td></tr>"
            );
          })
          .join("");

        bodyEl.innerHTML =
          '<h2 id="proj-sec-bg">一、业务痛点与方案设计背景</h2>' +
          paras +
          '<h2 id="proj-sec-deliv">二、核心工程交付物与适用场景</h2>' +
          "<blockquote>适用团队场景：" +
          escapeHtml(item.scenario) +
          "</blockquote>" +
          "<ul>" +
          delivs +
          "</ul>" +
          '<h2 id="proj-sec-arch">三、架构解耦说明与四维能力指标</h2>' +
          "<p>" +
          escapeHtml(item.architectureNotes) +
          "</p>" +
          '<div class="table-scroll-wrap"><table><thead><tr><th>量化评估维度</th><th>方案实测得分</th></tr></thead><tbody>' +
          metricRows +
          "</tbody></table></div>";
      }

      [prevBtn, nextBtn, prevBtnBot, nextBtnBot].forEach(function (btn) {
        if (btn) btn.hidden = true;
      });
    }

    updateReadingProgressAndToc();
  }

  function updateReadingProgressAndToc() {
    if (state.activeView !== "detail") return;
    var detailSection = document.getElementById("detail-view-section");
    if (!detailSection || detailSection.hidden) return;

    var scrollY = window.scrollY || document.documentElement.scrollTop || 0;
    var maxScroll = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
    var pct = Math.min(100, Math.max(0, Math.round((scrollY / maxScroll) * 100)));

    var labelEl = document.getElementById("reading-progress-label");
    var barEl = document.getElementById("reading-progress-bar");
    var trackEl = document.getElementById("reading-progress-track");
    if (labelEl) labelEl.textContent = pct + "%";
    if (barEl) barEl.style.width = pct + "%";
    if (trackEl) trackEl.setAttribute("aria-valuenow", String(pct));

    var bodyEl = document.getElementById("detail-body-el");
    var tocList = document.getElementById("article-toc-list");
    if (!bodyEl || !tocList) return;

    var headings = bodyEl.querySelectorAll("h2[id], h3[id]");
    if (headings.length === 0) return;

    var activeId = headings[0].id;
    var threshold = window.innerHeight * 0.48;
    for (var i = 0; i < headings.length; i++) {
      var rect = headings[i].getBoundingClientRect();
      if (rect.top <= threshold) {
        activeId = headings[i].id;
      }
    }
    if (scrollY + window.innerHeight >= document.documentElement.scrollHeight - 25) {
      activeId = headings[headings.length - 1].id;
    }

    var tocBtns = tocList.querySelectorAll("[data-toc-id]");
    tocBtns.forEach(function (btn) {
      var isCurrent = btn.getAttribute("data-toc-id") === activeId;
      btn.setAttribute("data-active", isCurrent ? "true" : "false");
      if (isCurrent) {
        btn.classList.add("active");
        btn.setAttribute("aria-current", "location");
      } else {
        btn.classList.remove("active");
        btn.removeAttribute("aria-current");
      }
    });
  }

  // ==========================================================================
  // 异步通道 3：排期与预算测算规划台 + 14周忙闲冲突消解 (evaluatePlan)
  // ==========================================================================

  function renderEstimatorCatalogControls() {
    var cat = state.plannerCatalog;
    var modesBox = document.getElementById("est-modes-container");
    var addonsBox = document.getElementById("est-addons-container");
    var scalesBox = document.getElementById("est-scale-container");
    var weeksBox = document.getElementById("est-start-week-container");

    if (modesBox && Array.isArray(cat.modes)) {
      modesBox.innerHTML = cat.modes
        .map(function (m) {
          var active = state.plan.modeId === m.id;
          return (
            '<button type="button" class="est-option-card" data-testid="est-type" data-mode="' +
            escapeHtml(m.id) +
            '" data-id="' +
            escapeHtml(m.id) +
            '" data-value="' +
            escapeHtml(m.id) +
            '" role="radio" aria-checked="' +
            (active ? "true" : "false") +
            '" aria-pressed="' +
            (active ? "true" : "false") +
            '" data-active="' +
            (active ? "true" : "false") +
            '">' +
            '<div class="est-opt-title">' +
            escapeHtml(m.label) +
            "</div>" +
            '<div class="est-opt-meta">基础 ' +
            escapeHtml(m.baseWeeks) +
            " 周 · ¥" +
            escapeHtml(m.baseMinK) +
            "k–" +
            escapeHtml(m.baseMaxK) +
            "k</div>" +
            '<div class="est-opt-desc">' +
            escapeHtml(m.description) +
            "</div>" +
            "</button>"
          );
        })
        .join("");
    }

    if (addonsBox && Array.isArray(cat.addons)) {
      addonsBox.innerHTML = cat.addons
        .map(function (a) {
          var active = state.plan.addonIds.indexOf(a.id) !== -1;
          return (
            '<button type="button" class="est-option-card" data-testid="est-addon" data-addon="' +
            escapeHtml(a.id) +
            '" data-id="' +
            escapeHtml(a.id) +
            '" data-value="' +
            escapeHtml(a.id) +
            '" role="checkbox" aria-checked="' +
            (active ? "true" : "false") +
            '" aria-pressed="' +
            (active ? "true" : "false") +
            '" data-active="' +
            (active ? "true" : "false") +
            '">' +
            '<div class="est-opt-title">' +
            (active ? "☑ " : "☐ ") +
            escapeHtml(a.label) +
            "</div>" +
            '<div class="est-opt-meta">+' +
            escapeHtml(a.addWeeks) +
            " 周 · +¥" +
            escapeHtml(a.addMinK) +
            "k–" +
            escapeHtml(a.addMaxK) +
            "k</div>" +
            "</button>"
          );
        })
        .join("");
    }

    if (scalesBox && Array.isArray(cat.scales)) {
      scalesBox.innerHTML = cat.scales
        .map(function (s) {
          var active = state.plan.scaleId === s.id;
          return (
            '<button type="button" class="est-option-card" data-scale="' +
            escapeHtml(s.id) +
            '" data-id="' +
            escapeHtml(s.id) +
            '" data-value="' +
            escapeHtml(s.id) +
            '" role="radio" aria-checked="' +
            (active ? "true" : "false") +
            '" aria-pressed="' +
            (active ? "true" : "false") +
            '" data-active="' +
            (active ? "true" : "false") +
            '">' +
            '<div class="est-opt-title">' +
            escapeHtml(s.label) +
            "</div>" +
            '<div class="est-opt-meta">周期 +' +
            escapeHtml(s.weekDelta) +
            " 周 · 系数 ×" +
            escapeHtml(s.priceMultiplier) +
            "</div>" +
            "</button>"
          );
        })
        .join("");
    }

    if (weeksBox && Array.isArray(cat.calendarWeeks)) {
      var selectableWeeks = cat.calendarWeeks.filter(function (w) {
        return w.selectableAsStart;
      });
      weeksBox.innerHTML = selectableWeeks
        .map(function (w) {
          var active = state.plan.startWeek === w.week;
          return (
            '<button type="button" class="week-slot-btn" data-week="' +
            escapeHtml(w.week) +
            '" data-id="' +
            escapeHtml(w.week) +
            '" data-value="' +
            escapeHtml(w.week) +
            '" data-busy="' +
            (w.busy ? "true" : "false") +
            '" role="radio" aria-checked="' +
            (active ? "true" : "false") +
            '" aria-pressed="' +
            (active ? "true" : "false") +
            '" data-active="' +
            (active ? "true" : "false") +
            '" title="' +
            escapeHtml(w.busy ? w.busyReason : "可预约空闲启动周") +
            '">' +
            '<span class="week-slot-code">' +
            escapeHtml(w.week) +
            "</span>" +
            '<span class="week-slot-label">' +
            escapeHtml(w.label) +
            "</span>" +
            '<span class="week-slot-status">' +
            (w.busy ? "⚠ 已约满" : "● 空闲可约") +
            "</span>" +
            "</button>"
          );
        })
        .join("");
    }
  }

  function renderEstimatorControlsState() {
    var modeBtns = document.querySelectorAll("[data-testid='est-type']");
    modeBtns.forEach(function (btn) {
      var active = btn.getAttribute("data-mode") === state.plan.modeId;
      btn.setAttribute("aria-checked", active ? "true" : "false");
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      btn.setAttribute("data-active", active ? "true" : "false");
    });

    var addonBtns = document.querySelectorAll("[data-testid='est-addon']");
    addonBtns.forEach(function (btn) {
      var aid = btn.getAttribute("data-addon");
      var active = state.plan.addonIds.indexOf(aid) !== -1;
      btn.setAttribute("aria-checked", active ? "true" : "false");
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      btn.setAttribute("data-active", active ? "true" : "false");
      var titleEl = btn.querySelector(".est-opt-title");
      if (titleEl) {
        var cleanLabel = titleEl.textContent.replace(/^[☑☐]\s*/, "");
        titleEl.textContent = (active ? "☑ " : "☐ ") + cleanLabel;
      }
    });

    var scaleBtns = document.querySelectorAll("#est-scale-container [data-scale]");
    scaleBtns.forEach(function (btn) {
      var active = btn.getAttribute("data-scale") === state.plan.scaleId;
      btn.setAttribute("aria-checked", active ? "true" : "false");
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      btn.setAttribute("data-active", active ? "true" : "false");
    });

    var weekBtns = document.querySelectorAll("#est-start-week-container [data-week]");
    weekBtns.forEach(function (btn) {
      var active = btn.getAttribute("data-week") === state.plan.startWeek;
      btn.setAttribute("aria-checked", active ? "true" : "false");
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      btn.setAttribute("data-active", active ? "true" : "false");
    });
  }

  function findConflictFreeStartWeeks(totalWeeks, currentStartWeek) {
    var weeks = state.plannerCatalog.calendarWeeks || [];
    if (weeks.length === 0) return [];
    var currentIdx = weeks.findIndex(function (w) { return w.week === currentStartWeek; });
    var valid = [];

    weeks.forEach(function (w, idx) {
      if (!w.selectableAsStart) return;
      if (idx + totalWeeks > weeks.length) return;
      var span = weeks.slice(idx, idx + totalWeeks);
      var hasBusy = span.some(function (sw) { return sw.busy; });
      if (!hasBusy) {
        valid.push(w);
      }
    });

    // 优先排序在当前所选周次之后的最近连续空闲周
    valid.sort(function (a, b) {
      var aAfter = a.index > currentIdx ? 0 : 1;
      var bAfter = b.index > currentIdx ? 0 : 1;
      if (aAfter !== bAfter) return aAfter - bAfter;
      return a.index - b.index;
    });
    return valid;
  }

  function runEvaluatePlan() {
    if (planAbortCtrl) {
      planAbortCtrl.abort();
    }
    var ctrl = new AbortController();
    planAbortCtrl = ctrl;
    var seq = ++planSeq;

    window.LincheMockAPI.evaluatePlan(
      {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      },
      { signal: ctrl.signal }
    )
      .then(function (res) {
        if (seq !== planSeq) return;
        state.lastPlanResult = res;
        renderEstimatorResult(res);
        updateContactContextPreview();

        // 若此前因为档期冲突报错，当用户调整到无冲突周次后自动消除错误条
        if (
          res &&
          res.conflict &&
          !res.conflict.hasConflict &&
          state.activeErrorField === "startWeek"
        ) {
          clearContactError();
        }
      })
      .catch(function (err) {
        if (err && (err.code === "ABORTED" || err.name === "AbortError")) return;
      });
  }

  function renderEstimatorResult(res) {
    if (!res) return;
    var resultBox = document.getElementById("est-result-container");
    var milestonesBox = document.getElementById("est-milestones-container");
    var spanHint = document.getElementById("est-span-hint");
    var ribbonBox = document.getElementById("calendar-ribbon-cells");

    if (spanHint) {
      spanHint.textContent = res.startWeekLabel + " 至 " + res.endWeekLabel + "（共 " + res.totalWeeks + " 周）";
    }

    // 渲染 14 周全局连续忙闲与排期覆盖时间轴
    var weeks = state.plannerCatalog.calendarWeeks || [];
    var startIdx = weeks.findIndex(function (w) { return w.week === res.startWeek; });
    if (ribbonBox && weeks.length > 0) {
      ribbonBox.innerHTML = weeks
        .map(function (w, idx) {
          var inSpan = startIdx >= 0 && idx >= startIdx && idx < startIdx + res.totalWeeks;
          var conflictHit = inSpan && w.busy;
          var statusText = conflictHit
            ? "⚡ 撞期冲突"
            : inSpan
              ? "▶ 排期覆盖"
              : w.busy
                ? "已约满"
                : "空闲";
          return (
            '<div class="ribbon-cell" data-busy="' +
            (w.busy ? "true" : "false") +
            '" data-in-span="' +
            (inSpan ? "true" : "false") +
            '" data-conflict-hit="' +
            (conflictHit ? "true" : "false") +
            '" title="' +
            escapeHtml(w.busy ? w.busyReason : w.label) +
            '">' +
            "<div><strong>" +
            escapeHtml(w.label) +
            "</strong></div>" +
            "<div>" +
            escapeHtml(statusText) +
            "</div>" +
            "</div>"
          );
        })
        .join("");
    }

    var conflictHtml = "";
    if (res.conflict && res.conflict.hasConflict) {
      var freeWeeks = findConflictFreeStartWeeks(res.totalWeeks, res.startWeek);
      var primaryRec = freeWeeks.length > 0 ? freeWeeks[0] : null;
      var altBtnsHtml = freeWeeks
        .slice(1, 3)
        .map(function (fw) {
          return (
            '<button type="button" class="btn-secondary" data-resolve-week="' +
            escapeHtml(fw.week) +
            '" style="padding:0.35rem 0.65rem;font-size:0.78rem;">改选 ' +
            escapeHtml(fw.label) +
            "</button>"
          );
        })
        .join("");

      conflictHtml =
        '<div class="conflict-alert-box" data-testid="est-conflict-alert" role="alert">' +
        '<div class="conflict-alert-title">⚠ 排期档期冲突预警</div>' +
        '<p class="conflict-alert-msg">' +
        escapeHtml(res.conflict.message) +
        "</p>" +
        (primaryRec
          ? '<div class="conflict-actions-row">' +
            '<button type="button" class="btn-resolve-conflict" data-testid="est-resolve-conflict" data-action="resolve-conflict" data-resolve-week="' +
            escapeHtml(primaryRec.week) +
            '">一键顺延至推荐连续空闲周（' +
            escapeHtml(primaryRec.label) +
            " 起 · 无冲突）</button>" +
            altBtnsHtml +
            "</div>"
          : "") +
        "</div>";
    } else {
      conflictHtml =
        '<div class="schedule-ok-box">✓ 档期核验通过：' +
        escapeHtml(res.startWeekLabel) +
        " 至 " +
        escapeHtml(res.endWeekLabel) +
        "（连续 " +
        escapeHtml(res.totalWeeks) +
        " 周）均为可用空闲档期，无撞期冲突。</div>";
    }

    if (resultBox) {
      var addonsDesc =
        res.addonLabels && res.addonLabels.length > 0
          ? "叠加模块：" + res.addonLabels.join("、")
          : "未勾选附加交付模块";

      resultBox.innerHTML =
        '<div class="est-kpi-row">' +
        '<div class="est-kpi-box">' +
        '<div class="kpi-label">预计总交付周期</div>' +
        '<div class="kpi-value">' +
        escapeHtml(res.totalWeeks) +
        " 周</div>" +
        '<div class="kpi-sub">' +
        escapeHtml(res.startWeekLabel) +
        " – " +
        escapeHtml(res.endWeekLabel) +
        "</div>" +
        "</div>" +
        '<div class="est-kpi-box">' +
        '<div class="kpi-label">参考预算区间 (RMB)</div>' +
        '<div class="kpi-value">¥ ' +
        escapeHtml(res.budgetMinK) +
        "k – " +
        escapeHtml(res.budgetMaxK) +
        "k</div>" +
        '<div class="kpi-sub">' +
        escapeHtml(res.modeLabel) +
        " · " +
        escapeHtml(res.scaleLabel) +
        "</div>" +
        "</div>" +
        "</div>" +
        '<div style="font-size:0.8rem;color:var(--text-secondary);margin-top:0.65rem;margin-bottom:0.65rem;">' +
        escapeHtml(addonsDesc) +
        "</div>" +
        conflictHtml;
    }

    if (milestonesBox && Array.isArray(res.milestones)) {
      milestonesBox.innerHTML = res.milestones
        .map(function (ms) {
          return (
            '<div class="milestone-item">' +
            '<div class="milestone-head">' +
            '<span class="milestone-phase">' +
            escapeHtml(ms.phase) +
            "（" +
            escapeHtml(ms.weeks) +
            " 周）</span>" +
            '<span class="milestone-range">' +
            escapeHtml(ms.weekRangeLabel) +
            "</span>" +
            "</div>" +
            '<div class="milestone-title">' +
            escapeHtml(ms.title) +
            "</div>" +
            '<div class="milestone-deliv">交付产物：' +
            escapeHtml(ms.deliverable) +
            "</div>" +
            "</div>"
          );
        })
        .join("");
    }
  }

  function updatePlanConfig(mutatorFn) {
    recordWorkbenchAction();
    mutatorFn(state.plan);
    safeSetStorage(STORAGE_KEYS.PLAN, state.plan);
    renderEstimatorControlsState();
    runEvaluatePlan();
  }

  function resetPlanToDefault() {
    var alreadyDefault =
      state.plan.modeId === DEFAULT_PLAN.modeId &&
      state.plan.addonIds.length === 0 &&
      state.plan.scaleId === DEFAULT_PLAN.scaleId &&
      state.plan.startWeek === DEFAULT_PLAN.startWeek;
    if (!alreadyDefault) {
      recordWorkbenchAction();
    }
    state.plan = {
      modeId: DEFAULT_PLAN.modeId,
      addonIds: [],
      scaleId: DEFAULT_PLAN.scaleId,
      startWeek: DEFAULT_PLAN.startWeek
    };
    safeSetStorage(STORAGE_KEYS.PLAN, state.plan);
    renderEstimatorControlsState();
    runEvaluatePlan();
  }

  // ==========================================================================
  // 非破坏式一键带入咨询表单 + 字段即时消错 + 503 重试与回执复制
  // ==========================================================================

  function buildWorkbenchSummaryBlock() {
    var cmpProjects = getComparedProjectsList();
    var cmpTitles = cmpProjects.map(function (p) { return p.title; });
    var cmpLine =
      cmpTitles.length > 0
        ? "已选对比项目：" + cmpTitles.join(" / ")
        : "已选对比项目：暂未勾选特定对比方案";

    var planRes = state.lastPlanResult;
    var planLine = "";
    if (planRes) {
      var addonPart =
        planRes.addonLabels && planRes.addonLabels.length > 0
          ? "（含" + planRes.addonLabels.join("、") + "）"
          : "";
      planLine =
        "意向排期方案：" +
        planRes.modeLabel +
        addonPart +
        "｜" +
        planRes.scaleLabel +
        "｜" +
        planRes.startWeekLabel +
        "启动（共" +
        planRes.totalWeeks +
        "周，参考预算 " +
        planRes.budgetMinK +
        "k–" +
        planRes.budgetMaxK +
        "k）";
    } else {
      planLine =
        "意向排期方案：模式 " + state.plan.modeId + "｜启动周 " + state.plan.startWeek;
    }

    return "【工作台选型与排期方案】\n- " + cmpLine + "\n- " + planLine;
  }

  function applyWorkbenchToContactForm() {
    var msgInput = document.getElementById("contact-message-input");
    if (!msgInput) return;

    var summaryBlock = buildWorkbenchSummaryBlock();
    var marker = "【工作台选型与排期方案】";
    var existing = msgInput.value || "";

    var markerIdx = existing.indexOf(marker);
    var nextVal = "";
    if (markerIdx !== -1) {
      var userPrefix = existing.slice(0, markerIdx).trimEnd();
      nextVal = userPrefix ? (userPrefix + "\n\n" + summaryBlock) : summaryBlock;
    } else {
      var trimmed = existing.trim();
      if (trimmed.length > 0) {
        nextVal = trimmed + "\n\n" + summaryBlock;
      } else {
        nextVal = "您好，我们团队希望结合以下选型与排期方案预约合作沟通：\n\n" + summaryBlock;
      }
    }

    if (nextVal.length > 490) {
      nextVal = nextVal.slice(0, 490);
    }

    msgInput.value = nextVal;
    saveContactDraft();
    updateContactCharCounter();
    updateContactContextPreview();

    if (state.activeErrorField === "message" && nextVal.trim().length >= 10) {
      clearContactError();
    }

    var feedbackEl = document.getElementById("est-apply-feedback");
    if (feedbackEl) {
      feedbackEl.textContent = "✓ 已将对比方案与排期测算非破坏带入下方咨询留言框";
    }
  }

  function updateContactContextPreview() {
    var previewEl = document.getElementById("contact-context-summary");
    if (!previewEl) return;
    var cmpProjects = getComparedProjectsList();
    var cmpText =
      cmpProjects.length > 0
        ? cmpProjects.map(function (p) { return p.title; }).join(" / ")
        : "未勾选对比项目";

    var planRes = state.lastPlanResult;
    var planText = planRes
      ? planRes.modeLabel +
        " · " +
        planRes.startWeekLabel +
        "起（共 " +
        planRes.totalWeeks +
        " 周，预算 " +
        planRes.budgetMinK +
        "k–" +
        planRes.budgetMaxK +
        "k" +
        (planRes.conflict && planRes.conflict.hasConflict ? " · ⚠存在档期冲突" : " · ✓档期可用") +
        "）"
      : "正在测算排期...";

    previewEl.innerHTML =
      "<div><strong>关联对比方案：</strong>" +
      escapeHtml(cmpText) +
      "</div>" +
      '<div style="margin-top:0.25rem;"><strong>关联排期快照：</strong>' +
      escapeHtml(planText) +
      "</div>";
  }

  function updateContactCharCounter() {
    var msgInput = document.getElementById("contact-message-input");
    var counterEl = document.getElementById("contact-char-counter");
    if (!msgInput || !counterEl) return;
    var len = msgInput.value.trim().length;
    counterEl.textContent = len + " / 500 字（需 10～500 字）";
  }

  function showContactError(message, field) {
    var errBox = document.getElementById("contact-error-box");
    state.activeErrorField = field || "general";

    var nameInput = document.getElementById("contact-name-input");
    var emailInput = document.getElementById("contact-email-input");
    var msgInput = document.getElementById("contact-message-input");

    if (nameInput) nameInput.setAttribute("aria-invalid", field === "name" ? "true" : "false");
    if (emailInput) emailInput.setAttribute("aria-invalid", field === "email" ? "true" : "false");
    if (msgInput) msgInput.setAttribute("aria-invalid", field === "message" ? "true" : "false");

    if (errBox) {
      errBox.textContent = message;
      errBox.hidden = false;
    }
  }

  function clearContactError() {
    state.activeErrorField = null;
    var errBox = document.getElementById("contact-error-box");
    if (errBox) {
      errBox.hidden = true;
      errBox.textContent = "";
    }
    var nameInput = document.getElementById("contact-name-input");
    var emailInput = document.getElementById("contact-email-input");
    var msgInput = document.getElementById("contact-message-input");
    if (nameInput) nameInput.removeAttribute("aria-invalid");
    if (emailInput) emailInput.removeAttribute("aria-invalid");
    if (msgInput) msgInput.removeAttribute("aria-invalid");

    if (state.isInvalidSubmitInFlight && submitAbortCtrl) {
      submitAbortCtrl.abort();
      submitAbortCtrl = null;
      state.isInvalidSubmitInFlight = false;
      state.isSubmitting = false;
      var submitBtn = document.getElementById("btn-contact-submit");
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.removeAttribute("data-loading");
        submitBtn.textContent = "提交合作咨询单";
      }
    }
  }

  function checkFieldValidAndClearError(changedField) {
    var nameInput = document.getElementById("contact-name-input");
    var emailInput = document.getElementById("contact-email-input");
    var msgInput = document.getElementById("contact-message-input");

    var nameVal = nameInput ? nameInput.value.trim() : "";
    var emailVal = emailInput ? emailInput.value.trim() : "";
    var msgVal = msgInput ? msgInput.value.trim() : "";

    var isNameOk = nameVal.length >= 1 && nameVal.length <= 60;
    var isEmailOk = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(emailVal);
    var isMsgOk = msgVal.length >= 10 && msgVal.length <= 500;

    if (changedField === "name" && isNameOk) {
      if (nameInput) nameInput.removeAttribute("aria-invalid");
      if (state.activeErrorField === "name" || (isEmailOk && isMsgOk)) {
        clearContactError();
      }
    } else if (changedField === "email" && isEmailOk) {
      if (emailInput) emailInput.removeAttribute("aria-invalid");
      if (state.activeErrorField === "email" || (isNameOk && isMsgOk)) {
        clearContactError();
      }
    } else if (changedField === "message" && isMsgOk) {
      if (msgInput) msgInput.removeAttribute("aria-invalid");
      if (state.activeErrorField === "message" || (isNameOk && isEmailOk)) {
        clearContactError();
      }
    }
  }

  function handleContactSubmit(evt) {
    if (evt && typeof evt.preventDefault === "function") {
      evt.preventDefault();
    }

    // 若前一次无效校验请求仍在途，先主动作废以释放后端锁；若有效请求在途则防连点拦截
    if (state.isSubmitting) {
      if (state.isInvalidSubmitInFlight && submitAbortCtrl) {
        submitAbortCtrl.abort();
        submitAbortCtrl = null;
        state.isInvalidSubmitInFlight = false;
        state.isSubmitting = false;
      } else {
        return;
      }
    }

    var nameInput = document.getElementById("contact-name-input");
    var emailInput = document.getElementById("contact-email-input");
    var msgInput = document.getElementById("contact-message-input");
    var submitBtn = document.getElementById("btn-contact-submit");

    var nameVal = nameInput ? nameInput.value.trim() : "";
    var emailVal = emailInput ? emailInput.value.trim() : "";
    var msgVal = msgInput ? msgInput.value.trim() : "";

    var preErrorMsg = null;
    var preErrorField = null;
    if (!nameVal || nameVal.length > 60) {
      preErrorMsg = "请填写有效的姓名或团队称呼（1～60 字）。";
      preErrorField = "name";
    } else if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(emailVal)) {
      preErrorMsg = "请填写格式正确的回复邮箱地址。";
      preErrorField = "email";
    } else if (msgVal.length < 10 || msgVal.length > 500) {
      preErrorMsg = "合作留言需在 10～500 字之间（当前 " + msgVal.length + " 字）。";
      preErrorField = "message";
    } else if (
      state.lastPlanResult &&
      state.lastPlanResult.conflict &&
      state.lastPlanResult.conflict.hasConflict
    ) {
      preErrorMsg =
        "提交被拦截：所选排期仍存在繁忙周冲突（" +
        state.lastPlanResult.conflict.message +
        "），请先调整至空闲档期。";
      preErrorField = "startWeek";
    }

    if (preErrorMsg) {
      showContactError(preErrorMsg, preErrorField);
      state.isInvalidSubmitInFlight = true;
    } else {
      clearContactError();
      state.isInvalidSubmitInFlight = false;
    }

    state.isSubmitting = true;
    if (submitBtn && !preErrorMsg) {
      submitBtn.disabled = true;
      submitBtn.setAttribute("data-loading", "true");
      submitBtn.textContent = "正在提交咨询单...";
    }

    var ctrl = new AbortController();
    submitAbortCtrl = ctrl;

    var payload = {
      name: nameVal,
      email: emailVal,
      message: msgVal,
      comparedProjectIds: state.comparedIds.slice(),
      planSnapshot: {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      }
    };

    window.LincheMockAPI.submitInquiry(payload, { signal: ctrl.signal })
      .then(function (res) {
        // 提交成功：彻底隐藏任何残留报错条，渲染回执单号与摘要
        clearContactError();
        state.lastReceipt = res;

        var receiptBox = document.getElementById("contact-receipt-box");
        var receiptIdEl = document.getElementById("receipt-id-text");
        var receiptPre = document.getElementById("receipt-summary-pre");
        var copyBtn = document.getElementById("btn-contact-copy");
        var copyStatus = document.getElementById("receipt-copy-status");

        if (receiptIdEl) receiptIdEl.textContent = res.inquiryId;
        if (receiptPre) receiptPre.textContent = res.formattedSummary;
        if (copyBtn) {
          copyBtn.textContent = "复制回执摘要";
          copyBtn.removeAttribute("data-copied");
        }
        if (copyStatus) {
          copyStatus.textContent =
            "回执已生成（单号 " + res.inquiryId + "），点击上方按钮即可一键复制留底。";
        }
        if (receiptBox) {
          receiptBox.hidden = false;
        }
      })
      .catch(function (err) {
        if (err && (err.code === "ABORTED" || err.name === "AbortError")) return;
        var field = (err && err.field) || (err && err.code === "SCHEDULE_CONFLICT" ? "startWeek" : "general");
        var msg = (err && err.message) || "提交咨询单时遇到异常，请稍后重试。";
        showContactError(msg, field);
      })
      .finally(function () {
        if (submitAbortCtrl === ctrl) {
          state.isSubmitting = false;
          state.isInvalidSubmitInFlight = false;
          submitAbortCtrl = null;
          if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.removeAttribute("data-loading");
            submitBtn.textContent = "提交合作咨询单";
          }
        }
      });
  }

  function handleCopyReceipt() {
    var receiptPre = document.getElementById("receipt-summary-pre");
    var copyBtn = document.getElementById("btn-contact-copy");
    var copyStatus = document.getElementById("receipt-copy-status");
    var text =
      (state.lastReceipt && state.lastReceipt.formattedSummary) ||
      (receiptPre ? receiptPre.textContent : "");
    if (!text) return;

    // 100ms 内（同步 0ms）立即更新按钮与状态反馈
    if (copyBtn) {
      copyBtn.textContent = "✓ 已复制回执摘要";
      copyBtn.setAttribute("data-copied", "true");
    }
    if (copyStatus) {
      copyStatus.textContent = "✓ 已成功复制回执单号与完整咨询摘要至剪贴板！";
    }

    // 兼容 file:// 环境的剪贴板写入
    try {
      var tempArea = document.createElement("textarea");
      tempArea.value = text;
      tempArea.setAttribute("readonly", "readonly");
      tempArea.style.position = "fixed";
      tempArea.style.left = "-9999px";
      document.body.appendChild(tempArea);
      tempArea.select();
      document.execCommand("copy");
      document.body.removeChild(tempArea);
    } catch (_e) {}

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        navigator.clipboard.writeText(text).catch(function () {});
      } catch (_e2) {}
    }
  }

  // ==========================================================================
  // 事件绑定与键盘无障碍焦点闭环
  // ==========================================================================

  function bindEvents() {
    // 1. 主题切换
    var themeBtn = document.getElementById("btn-theme-toggle");
    if (themeBtn) {
      themeBtn.addEventListener("click", function () {
        applyTheme(state.theme === "dark" ? "light" : "dark");
      });
    }

    // 2. 工作台撤销/重做按钮
    var undoBtn = document.getElementById("btn-undo");
    var redoBtn = document.getElementById("btn-redo");
    if (undoBtn) undoBtn.addEventListener("click", undoWorkbench);
    if (redoBtn) redoBtn.addEventListener("click", redoWorkbench);

    // 3. 顶部导航锚点（若当前在详情视图则先退回主列表）
    document.querySelectorAll(".header-nav .nav-link").forEach(function (link) {
      link.addEventListener("click", function () {
        if (state.activeView === "detail") {
          closeDetailView(false);
        }
      });
    });

    // 4. 搜索输入框与清空按钮
    var searchInput = document.getElementById("search-input-el");
    var clearBtn = document.getElementById("btn-search-clear");
    if (searchInput) {
      searchInput.addEventListener("input", function () {
        state.query = searchInput.value;
        if (state.activeView === "detail") {
          closeDetailView(false);
        }
        runCatalogQuery();
      });
    }
    if (clearBtn) {
      clearBtn.addEventListener("click", function () {
        state.query = "";
        if (searchInput) searchInput.value = "";
        runCatalogQuery();
      });
    }

    // 5. 分类筛选、只看收藏、排序下拉框
    var catContainer = document.getElementById("category-filter-container");
    if (catContainer) {
      catContainer.addEventListener("click", function (e) {
        var btn = e.target.closest("[data-testid='category-option']");
        if (!btn) return;
        var nextCat = btn.getAttribute("data-category") || "all";
        state.category = nextCat;
        runCatalogQuery();
      });
    }

    var favFilterBtn = document.getElementById("btn-favorite-filter");
    if (favFilterBtn) {
      favFilterBtn.addEventListener("click", function () {
        state.favoritesOnly = !state.favoritesOnly;
        runCatalogQuery();
      });
    }

    var sortSelect = document.getElementById("sort-select-el");
    if (sortSelect) {
      sortSelect.addEventListener("change", function () {
        state.sortBy = sortSelect.value || "featured";
        runCatalogQuery();
      });
    }

    // 6. 空搜索状态恢复与推荐词点击
    var emptyBox = document.getElementById("empty-state-box");
    if (emptyBox) {
      emptyBox.addEventListener("click", function (e) {
        var resetBtn = e.target.closest("#btn-empty-reset, [data-testid='empty-reset']");
        if (resetBtn) {
          state.query = "";
          state.category = "all";
          state.favoritesOnly = false;
          runCatalogQuery();
          return;
        }
        var suggestBtn = e.target.closest("[data-suggest]");
        if (suggestBtn) {
          var kw = suggestBtn.getAttribute("data-suggest") || "";
          state.query = kw;
          state.category = "all";
          state.favoritesOnly = false;
          runCatalogQuery();
        }
      });
    }

    // 7. 项目卡片与文章卡片委托事件
    var projList = document.getElementById("project-list-container");
    if (projList) {
      projList.addEventListener("click", function (e) {
        var openBtn = e.target.closest("[data-testid='project-open']");
        if (openBtn) {
          var pid = openBtn.getAttribute("data-id");
          openDetailView("project", pid, openBtn, false);
          return;
        }
        var favBtn = e.target.closest("[data-testid='favorite-btn']");
        if (favBtn) {
          toggleFavorite(favBtn.getAttribute("data-id"));
          return;
        }
        var cmpBtn = e.target.closest("[data-testid='compare-toggle']");
        if (cmpBtn) {
          toggleCompare(cmpBtn.getAttribute("data-id"));
        }
      });
    }

    var artList = document.getElementById("article-list-container");
    if (artList) {
      artList.addEventListener("click", function (e) {
        var openBtn = e.target.closest("[data-testid='article-open']");
        var card = e.target.closest("[data-testid='article-card']");
        if (openBtn || card) {
          var aid = (openBtn && openBtn.getAttribute("data-id")) || (card && card.getAttribute("data-id"));
          openDetailView("article", aid, openBtn || card, false);
        }
      });
    }

    // 8. 详情视图返回、目录跳转与上下篇切换
    var backBtn = document.getElementById("btn-detail-back");
    var backBtnBot = document.getElementById("btn-detail-back-bottom");
    if (backBtn) {
      backBtn.addEventListener("click", function () {
        closeDetailView(false);
      });
    }
    if (backBtnBot) {
      backBtnBot.addEventListener("click", function () {
        closeDetailView(false);
      });
    }

    function handleAdjacentArticleClick(e) {
      var btn = e.currentTarget;
      var targetId = btn && btn.getAttribute("data-target-id");
      if (targetId) {
        openDetailView("article", targetId, null, false);
      }
    }

    ["btn-article-prev", "btn-article-next", "btn-article-prev-bottom", "btn-article-next-bottom"].forEach(
      function (id) {
        var el = document.getElementById(id);
        if (el) el.addEventListener("click", handleAdjacentArticleClick);
      }
    );

    var tocContainer = document.getElementById("article-toc-container");
    if (tocContainer) {
      tocContainer.addEventListener("click", function (e) {
        var tocBtn = e.target.closest("[data-toc-id]");
        if (!tocBtn) return;
        var secId = tocBtn.getAttribute("data-toc-id");
        var targetHeading = document.getElementById(secId);
        if (targetHeading) {
          targetHeading.scrollIntoView({ behavior: "auto", block: "start" });
          var allBtns = tocContainer.querySelectorAll("[data-toc-id]");
          allBtns.forEach(function (b) {
            var active = b === tocBtn;
            b.setAttribute("data-active", active ? "true" : "false");
            b.classList.toggle("active", active);
          });
        }
      });
    }

    // 9. 对比状态栏与对比模态框事件
    var cmpBar = document.getElementById("compare-bar-el");
    if (cmpBar) {
      cmpBar.addEventListener("click", function (e) {
        var rmBtn = e.target.closest("[data-remove-compare]");
        if (rmBtn) {
          toggleCompare(rmBtn.getAttribute("data-remove-compare"));
          return;
        }
        var openBtn = e.target.closest("[data-testid='compare-open']");
        if (openBtn) {
          openComparePanel(openBtn);
          return;
        }
        var clearBtn2 = e.target.closest("[data-testid='compare-clear']");
        if (clearBtn2) {
          clearCompareBasket();
        }
      });
    }

    var cmpModal = document.getElementById("compare-panel-modal");
    if (cmpModal) {
      cmpModal.addEventListener("click", function (e) {
        if (e.target === cmpModal) {
          closeComparePanel();
          return;
        }
        var closeBtn = e.target.closest("[data-testid='compare-close']");
        if (closeBtn) {
          closeComparePanel();
          return;
        }
        var applyBtn = e.target.closest("#btn-compare-apply-contact");
        if (applyBtn) {
          applyWorkbenchToContactForm();
          closeComparePanel();
          var contactSec = document.getElementById("section-contact");
          if (contactSec) contactSec.scrollIntoView({ behavior: "auto", block: "start" });
          return;
        }
        var rmBtn = e.target.closest("[data-remove-compare]");
        if (rmBtn) {
          toggleCompare(rmBtn.getAttribute("data-remove-compare"));
          if (state.comparedIds.length === 0) {
            closeComparePanel();
          }
        }
      });
    }

    // 10. 排期与预算测算规划台事件
    var estSection = document.getElementById("section-estimator");
    if (estSection) {
      estSection.addEventListener("click", function (e) {
        var modeBtn = e.target.closest("[data-testid='est-type']");
        if (modeBtn) {
          var nextMode = modeBtn.getAttribute("data-mode");
          if (nextMode && nextMode !== state.plan.modeId) {
            updatePlanConfig(function (p) { p.modeId = nextMode; });
          }
          return;
        }

        var addonBtn = e.target.closest("[data-testid='est-addon']");
        if (addonBtn) {
          var aid = addonBtn.getAttribute("data-addon");
          if (aid) {
            updatePlanConfig(function (p) {
              var idx = p.addonIds.indexOf(aid);
              if (idx === -1) p.addonIds.push(aid);
              else p.addonIds.splice(idx, 1);
            });
          }
          return;
        }

        var scaleBtn = e.target.closest("#est-scale-container [data-scale]");
        if (scaleBtn) {
          var nextScale = scaleBtn.getAttribute("data-scale");
          if (nextScale && nextScale !== state.plan.scaleId) {
            updatePlanConfig(function (p) { p.scaleId = nextScale; });
          }
          return;
        }

        var weekBtn = e.target.closest("#est-start-week-container [data-week]");
        if (weekBtn) {
          var nextWeek = weekBtn.getAttribute("data-week");
          if (nextWeek && nextWeek !== state.plan.startWeek) {
            updatePlanConfig(function (p) { p.startWeek = nextWeek; });
          }
          return;
        }

        var resolveBtn = e.target.closest("[data-resolve-week]");
        if (resolveBtn) {
          var targetWeek = resolveBtn.getAttribute("data-resolve-week");
          if (targetWeek && targetWeek !== state.plan.startWeek) {
            updatePlanConfig(function (p) { p.startWeek = targetWeek; });
          }
          return;
        }

        var resetEstBtn = e.target.closest("[data-testid='est-reset']");
        if (resetEstBtn) {
          resetPlanToDefault();
          return;
        }

        var applyContactBtn = e.target.closest("[data-testid='est-apply-to-contact']");
        if (applyContactBtn) {
          applyWorkbenchToContactForm();
        }
      });
    }

    // 11. 合作咨询表单输入监听（单字段改对即时消错 + 草稿持久化）与提交
    var nameInput = document.getElementById("contact-name-input");
    var emailInput = document.getElementById("contact-email-input");
    var msgInput = document.getElementById("contact-message-input");
    var contactForm = document.getElementById("contact-form");
    var copyBtn = document.getElementById("btn-contact-copy");

    if (nameInput) {
      nameInput.addEventListener("input", function () {
        saveContactDraft();
        checkFieldValidAndClearError("name");
      });
    }
    if (emailInput) {
      emailInput.addEventListener("input", function () {
        saveContactDraft();
        checkFieldValidAndClearError("email");
      });
    }
    if (msgInput) {
      msgInput.addEventListener("input", function () {
        saveContactDraft();
        updateContactCharCounter();
        checkFieldValidAndClearError("message");
      });
    }
    if (contactForm) {
      contactForm.addEventListener("submit", handleContactSubmit);
    }
    if (copyBtn) {
      copyBtn.addEventListener("click", handleCopyReceipt);
    }

    // 12. 全局键盘快捷键（弹窗焦点闭环 Escape/Tab + 工作台 Ctrl+Z/Ctrl+Y，绝不劫持输入框）
    document.addEventListener("keydown", function (e) {
      // 模态弹窗 Escape 关闭与 Tab 焦点环闭环
      if (state.compareModalOpen) {
        if (e.key === "Escape") {
          e.preventDefault();
          closeComparePanel();
          return;
        }
        if (e.key === "Tab") {
          var modal = document.getElementById("compare-panel-modal");
          if (modal && !modal.hidden) {
            var focusables = Array.prototype.slice.call(
              modal.querySelectorAll(
                "button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex='-1'])"
              )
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
          }
          return;
        }
      }

      // 若焦点位于任何文本输入框、下拉框或可编辑区域内，严禁劫持原生 Ctrl+Z / Ctrl+Y
      var target = e.target || document.activeElement;
      if (target) {
        var tag = (target.tagName || "").toUpperCase();
        if (
          tag === "INPUT" ||
          tag === "TEXTAREA" ||
          tag === "SELECT" ||
          target.isContentEditable
        ) {
          return;
        }
      }

      var isMod = e.ctrlKey || e.metaKey;
      if (!isMod) return;

      var keyLower = (e.key || "").toLowerCase();
      if (keyLower === "z" && !e.shiftKey) {
        e.preventDefault();
        undoWorkbench();
      } else if ((keyLower === "z" && e.shiftKey) || keyLower === "y") {
        e.preventDefault();
        redoWorkbench();
      }
    });

    // 13. 浏览器前进/后退与 URL Hash 路由同步
    function syncViewWithLocationHash() {
      var route = parseHashRoute(window.location.hash);
      if (route) {
        if (
          state.activeView !== "detail" ||
          state.activeDetailType !== route.type ||
          state.activeDetailId !== route.id
        ) {
          openDetailView(route.type, route.id, null, true);
        }
      } else if (state.activeView === "detail") {
        closeDetailView(true);
      }
    }

    window.addEventListener("popstate", syncViewWithLocationHash);
    window.addEventListener("hashchange", syncViewWithLocationHash);

    // 14. 详情页被动滚动监听（零 rAF 空转，仅在滚动事件发生时更新进度与目录高亮）
    window.addEventListener("scroll", updateReadingProgressAndToc, { passive: true });
    window.addEventListener("resize", updateReadingProgressAndToc, { passive: true });
  }

  // ==========================================================================
  // 启动入口
  // ==========================================================================

  function boot() {
    loadPersistedState();
    applyTheme(state.theme);
    renderCategoryOptions();
    renderSortOptions();
    syncToolbarControlsUI();
    updateHistoryButtonsUI();
    bindEvents();

    if (!window.LincheMockAPI) {
      return;
    }

    // 并行拉取首屏元数据与默认排期测算，就绪后一次性同步渲染目录与工作台
    var bootPromise = window.LincheMockAPI.getBootstrap().catch(function () { return null; });
    bootPromise.then(function (bootData) {
      if (bootData) {
        renderProfileAndCatalogMeta(bootData);
      }
      runEvaluatePlan();
      runCatalogQuery();

      // 若初始 URL 带有详情路由 Hash（如刷新详情页或新窗口直开分享链接），直接同步进入该详情页
      var initRoute = parseHashRoute(window.location.hash);
      if (initRoute) {
        openDetailView(initRoute.type, initRoute.id, null, true);
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();

/* eslint-disable no-var */
/**
 * 林澈 · 个人顾问主页与项目选型排期工作台 (app.js)
 * 离线经典脚本 | 三路独立异步时序保护 | 工作台不可变撤销栈 | 非破坏草稿合并
 */
(function initLincheWorkbenchApp() {
  "use strict";

  var STORAGE_KEY = "linche_workbench_v1";
  var SESSION_KEY = "linche_session_ctx_v1";
  var SUMMARY_START_MARKER = "--- [工作台选型与排期意向] ---";
  var SUMMARY_END_MARKER = "------------------------------";
  var SVG_NS = "http://www.w3.org/2000/svg";

  /* ==================== 安全本地存储封装 ==================== */
  function readJsonStorage(store, key) {
    try {
      var raw = store.getItem(key);
      return raw ? JSON.parse(raw) : null;
    } catch (_e) {
      return null;
    }
  }

  function writeJsonStorage(store, key, data) {
    try {
      store.setItem(key, JSON.stringify(data));
    } catch (_e) {}
  }

  function deepClone(val) {
    return JSON.parse(JSON.stringify(val));
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  /* ==================== 全局集中状态 ==================== */
  var savedPersist = readJsonStorage(window.localStorage, STORAGE_KEY) || {};
  var savedSession = readJsonStorage(window.sessionStorage, SESSION_KEY) || {};

  var state = {
    theme: savedPersist.theme === "dark" ? "dark" : "light",
    bootstrap: null,

    // 列表检索与过滤上下文
    query: typeof savedSession.query === "string" ? savedSession.query : "",
    category: typeof savedSession.category === "string" ? savedSession.category : "all",
    sortBy: typeof savedSession.sortBy === "string" ? savedSession.sortBy : "featured",
    favoritesOnly: Boolean(savedSession.favoritesOnly),

    // 持久化个人偏好与工作台配置
    favoriteIds: Array.isArray(savedPersist.favoriteIds) ? savedPersist.favoriteIds.slice(0, 20) : [],
    comparedIds: Array.isArray(savedPersist.comparedIds) ? savedPersist.comparedIds.slice(0, 3) : [],
    plan: savedPersist.plan && typeof savedPersist.plan === "object" ? deepClone(savedPersist.plan) : null,

    // 缓存与当前列表结果
    projectCache: {},
    allArticlesRing: [],
    projects: [],
    articles: [],
    planResult: null,

    // 视图与模态状态
    activeDetail: null, // { type: 'project' | 'article', id: string, data: object | null }
    compareModalOpen: false,
    compareOriginEl: null,
    listOriginCtx: savedSession.listOriginCtx || { scrollY: 0, focusSelector: "" },

    // 工作台撤销/重做栈（仅跟踪对比选型与排期参数，绝不干扰输入框文字）
    historyStack: [],
    historyIndex: -1,

    // 表单草稿、字段级错误、幂等提交锁与回执
    formDraft: {
      name: savedPersist.formDraft && typeof savedPersist.formDraft.name === "string" ? savedPersist.formDraft.name : "",
      email: savedPersist.formDraft && typeof savedPersist.formDraft.email === "string" ? savedPersist.formDraft.email : "",
      message: savedPersist.formDraft && typeof savedPersist.formDraft.message === "string" ? savedPersist.formDraft.message : ""
    },
    fieldErrors: {
      name: "",
      email: "",
      message: "",
      general: "",
      generalCode: ""
    },
    submitting: false,
    lastReceipt: null
  };

  /* 三条独立异步防竞态通道 */
  var channels = {
    query: { seq: 0, ctrl: null },
    detail: { seq: 0, ctrl: null },
    plan: { seq: 0, ctrl: null }
  };

  var toastTimer = null;
  var copyFeedbackTimer = null;
  var scrollTicking = false;
  var suppressHashHandler = false;

  /* ==================== DOM 引用缓存 ==================== */
  var dom = {};
  function cacheDom() {
    var ids = [
      "brand-home-btn", "header-brand-name", "header-brand-sub",
      "workbench-undo-btn", "workbench-redo-btn", "theme-toggle-btn",
      "reading-progress-track", "reading-progress-bar",
      "demo-notice-bar", "demo-notice-text", "demo-email-display",
      "list-view-root", "hero-location-pill", "hero-tagline", "hero-role-title", "hero-bio",
      "aside-studio-name", "aside-schedule-pill", "hero-metrics-list",
      "search-input", "search-clear-btn", "favorite-filter-btn", "fav-count-badge",
      "category-filter", "sort-control", "query-result-summary", "compare-hint-inline",
      "empty-state", "empty-state-reason", "empty-reset-all-btn",
      "project-list", "article-list",
      "est-reset-btn", "est-modes-wrap", "est-addons-wrap", "est-scale", "est-start-week",
      "calendar-14-grid", "est-result", "est-milestone-span-hint", "est-milestones", "est-apply-btn",
      "contact-attached-bar", "contact-error", "inquiry-form",
      "contact-name-input", "contact-email-input", "contact-message-input", "message-char-counter",
      "err-field-name", "err-field-email", "err-field-message", "contact-submit-btn",
      "contact-receipt", "receipt-id-text", "receipt-summary-pre", "contact-copy-btn",
      "side-contact-email", "side-contact-note", "footer-studio-text",
      "detail-view", "detail-back-btn", "detail-topbar-extra", "detail-layout",
      "detail-category-badge", "detail-meta-info", "detail-title", "detail-summary", "detail-tags",
      "detail-body", "article-adjacent-nav", "article-prev-btn", "article-prev-title",
      "article-next-btn", "article-next-title", "article-toc", "detail-read-pct", "article-toc-list",
      "compare-bar", "compare-bar-count", "compare-pill-list", "compare-clear-btn", "compare-open-btn",
      "compare-panel", "compare-dialog-box", "compare-close-btn", "compare-chart",
      "compare-chart-legend", "compare-apply-contact-btn", "compare-table-wrap",
      "toast-notice", "a11y-announcer"
    ];
    for (var i = 0; i < ids.length; i++) {
      dom[ids[i]] = document.getElementById(ids[i]);
    }
  }

  /* ==================== 持久化与提示工具 ==================== */
  function persistState() {
    writeJsonStorage(window.localStorage, STORAGE_KEY, {
      theme: state.theme,
      favoriteIds: state.favoriteIds,
      comparedIds: state.comparedIds,
      plan: state.plan,
      formDraft: state.formDraft
    });
  }

  function persistSession() {
    writeJsonStorage(window.sessionStorage, SESSION_KEY, {
      query: state.query,
      category: state.category,
      sortBy: state.sortBy,
      favoritesOnly: state.favoritesOnly,
      listOriginCtx: state.listOriginCtx
    });
  }

  function announce(msg) {
    if (dom["a11y-announcer"]) {
      dom["a11y-announcer"].textContent = "";
      setTimeout(function () {
        if (dom["a11y-announcer"]) dom["a11y-announcer"].textContent = msg;
      }, 10);
    }
  }

  function showToast(msg) {
    var el = dom["toast-notice"];
    if (!el) return;
    el.textContent = msg;
    el.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.hidden = true;
    }, 1100);
    announce(msg);
  }

  /* ==================== 主题管理 ==================== */
  function applyTheme(theme) {
    if (dom["toast-notice"]) dom["toast-notice"].hidden = true;
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    if (dom["theme-toggle-btn"]) {
      var isDark = state.theme === "dark";
      dom["theme-toggle-btn"].textContent = isDark ? "☀ 浅色模式" : "☾ 深色模式";
      dom["theme-toggle-btn"].setAttribute("aria-pressed", isDark ? "true" : "false");
    }
    persistState();
    if (state.compareModalOpen) {
      renderCompareChartAndTable();
    }
  }

  /* ==================== 工作台撤销 / 重做历史栈 ==================== */
  function makeWorkbenchSnapshot() {
    return {
      comparedIds: state.comparedIds.slice(),
      plan: deepClone(state.plan)
    };
  }

  function snapshotsEqual(a, b) {
    if (!a || !b) return false;
    return JSON.stringify(a) === JSON.stringify(b);
  }

  function pushWorkbenchHistory() {
    if (!state.plan) return;
    var snap = makeWorkbenchSnapshot();
    var current = state.historyStack[state.historyIndex];
    if (current && snapshotsEqual(current, snap)) {
      syncHistoryButtons();
      return;
    }
    state.historyStack = state.historyStack.slice(0, state.historyIndex + 1);
    state.historyStack.push(snap);
    if (state.historyStack.length > 50) {
      state.historyStack.shift();
    }
    state.historyIndex = state.historyStack.length - 1;
    syncHistoryButtons();
  }

  function syncHistoryButtons() {
    var canUndo = state.historyIndex > 0;
    var canRedo = state.historyIndex >= 0 && state.historyIndex < state.historyStack.length - 1;
    if (dom["workbench-undo-btn"]) {
      dom["workbench-undo-btn"].disabled = !canUndo;
      dom["workbench-undo-btn"].setAttribute("aria-disabled", canUndo ? "false" : "true");
    }
    if (dom["workbench-redo-btn"]) {
      dom["workbench-redo-btn"].disabled = !canRedo;
      dom["workbench-redo-btn"].setAttribute("aria-disabled", canRedo ? "false" : "true");
    }
  }

  function applyWorkbenchSnapshot(snap, actionLabel) {
    if (!snap) return;
    state.comparedIds = snap.comparedIds.slice(0, 3);
    state.plan = deepClone(snap.plan);
    persistState();
    syncHistoryButtons();

    renderProjectCards();
    renderCompareBar();
    if (state.compareModalOpen) {
      renderCompareChartAndTable();
    }
    if (state.activeDetail && state.activeDetail.type === "project") {
      renderDetailTopbarExtra();
    }
    renderPlannerControlsState();
    renderAttachedContextBar();
    runPlanEvaluation();
    if (actionLabel) {
      showToast(actionLabel);
    }
  }

  function undoWorkbench() {
    if (state.historyIndex <= 0) return;
    state.historyIndex -= 1;
    applyWorkbenchSnapshot(state.historyStack[state.historyIndex], "已撤销上一步工作台配置");
  }

  function redoWorkbench() {
    if (state.historyIndex >= state.historyStack.length - 1) return;
    state.historyIndex += 1;
    applyWorkbenchSnapshot(state.historyStack[state.historyIndex], "已重做工作台配置");
  }

  /* ==================== 首屏字典对齐与渲染 ==================== */
  function normalizeStateWithBootstrap(boot) {
    var catSet = {};
    boot.categories.forEach(function (c) { catSet[c.id] = true; });
    if (!catSet[state.category]) state.category = "all";

    var sortSet = {};
    boot.sortOptions.forEach(function (s) { sortSet[s.id] = true; });
    if (!sortSet[state.sortBy]) state.sortBy = boot.sortOptions[0] ? boot.sortOptions[0].id : "featured";

    var defPlan = boot.defaultPlan;
    var catalog = boot.plannerCatalog;
    var modeIds = catalog.modes.map(function (m) { return m.id; });
    var addonIdsAllowed = catalog.addons.map(function (a) { return a.id; });
    var scaleIds = catalog.scales.map(function (s) { return s.id; });
    var selectableWeeks = catalog.calendarWeeks
      .filter(function (w) { return w.selectableAsStart; })
      .map(function (w) { return w.week; });

    if (!state.plan || typeof state.plan !== "object") {
      state.plan = deepClone(defPlan);
    } else {
      if (modeIds.indexOf(state.plan.modeId) === -1) state.plan.modeId = defPlan.modeId;
      if (scaleIds.indexOf(state.plan.scaleId) === -1) state.plan.scaleId = defPlan.scaleId;
      if (selectableWeeks.indexOf(state.plan.startWeek) === -1) state.plan.startWeek = defPlan.startWeek;
      if (!Array.isArray(state.plan.addonIds)) {
        state.plan.addonIds = defPlan.addonIds.slice();
      } else {
        state.plan.addonIds = state.plan.addonIds.filter(function (id) {
          return addonIdsAllowed.indexOf(id) !== -1;
        });
      }
    }
  }

  function renderProfileAndToolbar(boot) {
    var prof = boot.profile;
    dom["header-brand-name"].textContent = prof.name;
    dom["header-brand-sub"].textContent = prof.studio;
    dom["footer-studio-text"].textContent = prof.studio;

    dom["demo-notice-text"].textContent = prof.demoNotice;
    dom["demo-email-display"].textContent = prof.contactEmail + " · " + prof.contactEmailNote;
    dom["side-contact-email"].textContent = prof.contactEmail;
    dom["side-contact-note"].textContent = prof.contactEmailNote;

    dom["hero-location-pill"].textContent = prof.location;
    dom["hero-tagline"].textContent = prof.tagline;
    dom["hero-role-title"].textContent = prof.name + " · " + prof.title;
    dom["hero-bio"].textContent = prof.bio;
    dom["aside-studio-name"].textContent = prof.studio;

    var freeStartCount = boot.plannerCatalog.calendarWeeks.filter(function (w) {
      return w.selectableAsStart && !w.busy;
    }).length;
    dom["aside-schedule-pill"].textContent = "近8周 " + freeStartCount + " 周空闲";

    dom["hero-metrics-list"].innerHTML = prof.metrics.map(function (m) {
      return (
        '<div class="metric-row">' +
          '<span class="metric-label">' + escapeHtml(m.label) + "</span>" +
          '<span class="metric-value">' + escapeHtml(m.value) + "</span>" +
        "</div>"
      );
    }).join("");

    // 搜索与收藏过滤初始同步
    dom["search-input"].value = state.query;
    dom["search-clear-btn"].hidden = !state.query;
    syncFavoriteFilterBtn();

    // 分类筛选按钮
    dom["category-filter"].innerHTML = boot.categories.map(function (c) {
      var active = state.category === c.id;
      return (
        '<button type="button" class="chip-btn" data-testid="category-option"' +
        ' data-category="' + escapeHtml(c.id) + '"' +
        ' aria-pressed="' + (active ? "true" : "false") + '"' +
        ' data-active="' + (active ? "true" : "false") + '">' +
        escapeHtml(c.label) +
        "</button>"
      );
    }).join("");

    // 排序分段控件
    dom["sort-control"].innerHTML = boot.sortOptions.map(function (s) {
      var active = state.sortBy === s.id;
      return (
        '<button type="button" class="seg-btn"' +
        ' data-sort="' + escapeHtml(s.id) + '"' +
        ' data-value="' + escapeHtml(s.id) + '"' +
        ' aria-pressed="' + (active ? "true" : "false") + '"' +
        ' data-active="' + (active ? "true" : "false") + '">' +
        escapeHtml(s.label) +
        "</button>"
      );
    }).join("");
  }

  function syncFavoriteFilterBtn() {
    var btn = dom["favorite-filter-btn"];
    if (!btn) return;
    btn.setAttribute("aria-pressed", state.favoritesOnly ? "true" : "false");
    btn.setAttribute("data-active", state.favoritesOnly ? "true" : "false");
    if (dom["fav-count-badge"]) {
      dom["fav-count-badge"].textContent = "(" + state.favoriteIds.length + ")";
    }
  }

  function syncToolbarSelectionUI() {
    dom["search-input"].value = state.query;
    dom["search-clear-btn"].hidden = !state.query;
    syncFavoriteFilterBtn();

    var catBtns = dom["category-filter"].querySelectorAll("[data-testid='category-option']");
    for (var i = 0; i < catBtns.length; i++) {
      var isCat = catBtns[i].getAttribute("data-category") === state.category;
      catBtns[i].setAttribute("aria-pressed", isCat ? "true" : "false");
      catBtns[i].setAttribute("data-active", isCat ? "true" : "false");
    }

    var sortBtns = dom["sort-control"].querySelectorAll("[data-sort]");
    for (var j = 0; j < sortBtns.length; j++) {
      var isSort = sortBtns[j].getAttribute("data-sort") === state.sortBy;
      sortBtns[j].setAttribute("aria-pressed", isSort ? "true" : "false");
      sortBtns[j].setAttribute("data-active", isSort ? "true" : "false");
    }
  }

  /* ==================== 异步通道 1：项目与手记跨内容检索 ==================== */
  function runCatalogQuery() {
    if (channels.query.ctrl) {
      channels.query.ctrl.abort();
    }
    var ctrl = new AbortController();
    channels.query.ctrl = ctrl;
    var seq = ++channels.query.seq;

    dom["project-list"].classList.add("is-loading-subtle");
    dom["article-list"].classList.add("is-loading-subtle");

    return window.LincheMockAPI.queryCatalog(
      {
        query: state.query,
        category: state.category,
        sortBy: state.sortBy,
        favoritesOnly: state.favoritesOnly,
        favoriteIds: state.favoriteIds.slice()
      },
      { signal: ctrl.signal }
    ).then(function (res) {
      if (seq !== channels.query.seq) return;
      dom["project-list"].classList.remove("is-loading-subtle");
      dom["article-list"].classList.remove("is-loading-subtle");

      state.projects = res.projects || [];
      state.articles = res.articles || [];
      if (!state.query.trim() && state.sortBy === "featured" && state.articles.length > 0) {
        state.allArticlesRing = state.articles.map(function (a) {
          return { id: a.id, title: a.title };
        });
      } else if (state.allArticlesRing.length === 0 && state.articles.length > 0) {
        state.allArticlesRing = state.articles.map(function (a) {
          return { id: a.id, title: a.title };
        });
      }

      for (var i = 0; i < state.projects.length; i++) {
        var p = state.projects[i];
        state.projectCache[p.id] = p;
      }

      renderQueryStatusAndEmpty();
      renderProjectCards();
      renderArticleCards();
      renderCompareBar();
      renderAttachedContextBar();
    }).catch(function (err) {
      if (err && (err.name === "AbortError" || err.code === "ABORTED")) return;
      if (seq !== channels.query.seq) return;
      dom["project-list"].classList.remove("is-loading-subtle");
      dom["article-list"].classList.remove("is-loading-subtle");
      dom["query-result-summary"].textContent = "检索服务暂时响应异常，请重试或重置条件。";
    });
  }

  function renderQueryStatusAndEmpty() {
    var pLen = state.projects.length;
    var aLen = state.articles.length;
    var parts = [];
    if (state.query.trim()) parts.push("关键词「" + state.query.trim() + "」");
    if (state.category !== "all" && state.bootstrap) {
      var foundCat = state.bootstrap.categories.find(function (c) { return c.id === state.category; });
      if (foundCat) parts.push("方向：" + foundCat.label);
    }
    if (state.favoritesOnly) parts.push("仅看已收藏");

    var prefix = parts.length > 0 ? ("当前筛选（" + parts.join(" · ") + "）：") : "全量目录：";
    dom["query-result-summary"].textContent = prefix + "匹配代表方案 " + pLen + " 份，实测手记 " + aLen + " 篇";

    var bothEmpty = pLen === 0 && aLen === 0;
    var favEmptyBlocking = state.favoritesOnly && pLen === 0 && !state.query.trim();

    if (bothEmpty || favEmptyBlocking) {
      dom["empty-state"].hidden = false;
      if (favEmptyBlocking && state.favoriteIds.length === 0) {
        dom["empty-state-reason"].textContent = "您当前开启了「只看已收藏」，但尚未收藏任何项目方案。点击下方按钮即可恢复浏览全部项目。";
      } else {
        dom["empty-state-reason"].textContent = "未找到匹配「" + (state.query.trim() || "当前组合条件") + "」的内容，可点选下方推荐技术热词或一键清空过滤恢复全部。";
      }
    } else {
      dom["empty-state"].hidden = true;
    }
  }

  function resetAllFilters() {
    state.query = "";
    state.category = "all";
    state.favoritesOnly = false;
    state.sortBy = "featured";
    persistSession();
    syncToolbarSelectionUI();
    runCatalogQuery();
  }

  /* ==================== 项目卡片与对比篮渲染 ==================== */
  function renderProjectCards() {
    var container = dom["project-list"];
    if (!container) return;

    if (state.projects.length === 0) {
      container.innerHTML =
        '<div class="sub-empty-hint">' +
          "<span>当前检索或收藏过滤条件下暂无匹配的代表项目方案。</span>" +
          '<button type="button" class="btn btn-secondary btn-sm" data-action="reset-project-filters">恢复全部项目方案</button>' +
        "</div>";
      return;
    }

    container.innerHTML = state.projects.map(function (p) {
      var isFav = state.favoriteIds.indexOf(p.id) !== -1;
      var isCmp = state.comparedIds.indexOf(p.id) !== -1;

      var metricsHtml = (p.metricList || []).map(function (m) {
        return (
          '<div class="mini-metric-item">' +
            "<span>" + escapeHtml(m.axis) + "</span>" +
            '<span class="mini-metric-val">' + escapeHtml(m.score) + "</span>" +
          "</div>"
        );
      }).join("");

      var tagsHtml = (p.tags || []).map(function (t) {
        return '<span class="tag-item">' + escapeHtml(t) + "</span>";
      }).join("");

      return (
        '<article class="project-card' + (isCmp ? " is-compared" : "") + '" data-testid="project-card" data-id="' + escapeHtml(p.id) + '">' +
          "<div>" +
            '<div class="card-meta-top">' +
              '<span class="badge-cat">' + escapeHtml(p.categoryLabel) + "</span>" +
              '<span class="meta-inline">' + escapeHtml(p.date) + " · 复杂度 " + escapeHtml(p.depthScore) + " · " + escapeHtml(p.durationHint) + "</span>" +
            "</div>" +
            '<h3 class="card-title">' + escapeHtml(p.title) + "</h3>" +
            '<p class="card-summary">' + escapeHtml(p.summary) + "</p>" +
            '<div class="card-scenario"><strong>适用场景：</strong>' + escapeHtml(p.scenario) + "</div>" +
            '<div class="mini-metrics-grid">' + metricsHtml + "</div>" +
            '<div class="tag-list">' + tagsHtml + "</div>" +
          "</div>" +
          '<div class="card-footer-actions">' +
            '<div class="card-action-left">' +
              '<button type="button" class="toggle-action-btn" data-testid="favorite-btn" data-project-id="' + escapeHtml(p.id) + '"' +
              ' aria-pressed="' + (isFav ? "true" : "false") + '" data-favorited="' + (isFav ? "true" : "false") + '">' +
                (isFav ? "★ 已收藏" : "☆ 收藏") +
              "</button>" +
              '<button type="button" class="toggle-action-btn" data-testid="compare-toggle" data-project-id="' + escapeHtml(p.id) + '"' +
              ' aria-pressed="' + (isCmp ? "true" : "false") + '" data-compared="' + (isCmp ? "true" : "false") + '">' +
                (isCmp ? "✓ 已入对比" : "+ 加入对比") +
              "</button>" +
            "</div>" +
            '<button type="button" class="btn btn-secondary btn-sm" data-testid="project-open" data-project-id="' + escapeHtml(p.id) + '">' +
              "方案详情 →" +
            "</button>" +
          "</div>" +
        "</article>"
      );
    }).join("");
  }

  function renderArticleCards() {
    var container = dom["article-list"];
    if (!container) return;

    if (state.articles.length === 0) {
      container.innerHTML =
        '<div class="sub-empty-hint">' +
          "<span>当前关键词下暂无匹配的实测手记长文。</span>" +
          '<button type="button" class="btn btn-secondary btn-sm" data-action="reset-project-filters">清空搜索词查看全部手记</button>' +
        "</div>";
      return;
    }

    container.innerHTML = state.articles.map(function (art) {
      var tagsHtml = (art.tags || []).map(function (t) {
        return '<span class="tag-item">' + escapeHtml(t) + "</span>";
      }).join("");

      return (
        '<article class="article-card" data-testid="article-card" data-id="' + escapeHtml(art.id) + '">' +
          "<div>" +
            '<div class="card-meta-top">' +
              '<span class="badge-cat">' + escapeHtml(art.category) + "</span>" +
              '<span class="meta-inline">' + escapeHtml(art.date) + " · 约 " + escapeHtml(art.readingMinutes) + " 分钟阅读 · " + escapeHtml(art.tocCount) + " 节</span>" +
            "</div>" +
            '<h3 class="card-title">' + escapeHtml(art.title) + "</h3>" +
            '<p class="card-summary">' + escapeHtml(art.summary) + "</p>" +
            '<div class="tag-list">' + tagsHtml + "</div>" +
          "</div>" +
          '<div class="article-card-footer">' +
            '<span class="meta-inline">含实测数据对照与工程结论</span>' +
            '<button type="button" class="btn btn-secondary btn-sm" data-testid="article-open" data-article-id="' + escapeHtml(art.id) + '">' +
              "阅读全文 →" +
            "</button>" +
          "</div>" +
        "</article>"
      );
    }).join("");
  }

  function toggleFavorite(projectId) {
    var idx = state.favoriteIds.indexOf(projectId);
    if (idx === -1) {
      state.favoriteIds.push(projectId);
      showToast("已加入本地收藏夹");
    } else {
      state.favoriteIds.splice(idx, 1);
      showToast("已从收藏夹移除");
    }
    persistState();
    syncFavoriteFilterBtn();
    if (state.favoritesOnly) {
      runCatalogQuery();
    } else {
      renderProjectCards();
    }
  }

  function toggleCompare(projectId) {
    var idx = state.comparedIds.indexOf(projectId);
    if (idx === -1) {
      if (state.comparedIds.length >= 3) {
        showToast("对比篮最多同时对比 3 份方案，请先移除一项再添加");
        return;
      }
      state.comparedIds.push(projectId);
    } else {
      state.comparedIds.splice(idx, 1);
    }
    persistState();
    pushWorkbenchHistory();
    renderProjectCards();
    renderCompareBar();
    renderAttachedContextBar();
    if (state.compareModalOpen) {
      if (state.comparedIds.length === 0) {
        closeCompareModal();
      } else {
        renderCompareChartAndTable();
      }
    }
    if (state.activeDetail && state.activeDetail.type === "project") {
      renderDetailTopbarExtra();
    }
  }

  function clearCompareAll() {
    if (state.comparedIds.length === 0) return;
    state.comparedIds = [];
    persistState();
    pushWorkbenchHistory();
    renderProjectCards();
    renderCompareBar();
    renderAttachedContextBar();
    if (state.compareModalOpen) {
      closeCompareModal();
    }
    if (state.activeDetail && state.activeDetail.type === "project") {
      renderDetailTopbarExtra();
    }
  }

  function renderCompareBar() {
    var bar = dom["compare-bar"];
    if (!bar) return;
    var count = state.comparedIds.length;
    var inDetailView = Boolean(state.activeDetail);

    // 在沉浸详情阅读视图或无对比项时收起悬浮条，杜绝窄屏遮挡长文
    if (count === 0 || inDetailView) {
      bar.hidden = true;
      document.body.classList.remove("has-compare-bar");
      return;
    }

    bar.hidden = false;
    document.body.classList.add("has-compare-bar");
    dom["compare-bar-count"].textContent = "已选对比 (" + count + "/3)";
    dom["compare-hint-inline"].textContent = "已选 " + count + "/3 份方案，可随时打开横向对比或带入咨询单";

    dom["compare-pill-list"].innerHTML = state.comparedIds.map(function (pid) {
      var proj = state.projectCache[pid];
      var title = proj ? proj.title : pid;
      return (
        '<span class="compare-pill">' +
          '<span class="compare-pill-text">' + escapeHtml(title) + "</span>" +
          '<button type="button" class="compare-pill-rm" data-remove-compare="' + escapeHtml(pid) + '" aria-label="移除对比项 ' + escapeHtml(title) + '">✕</button>' +
        "</span>"
      );
    }).join("");
  }

  /* ==================== 横向对比模态面板与原生 SVG 雷达图 ==================== */
  function ensureComparedProjectsCached() {
    var missingIds = state.comparedIds.filter(function (id) { return !state.projectCache[id]; });
    if (missingIds.length === 0) return Promise.resolve();
    return Promise.all(
      missingIds.map(function (id) {
        return window.LincheMockAPI.getDetail({ type: "project", id: id }).then(function (res) {
          if (res && res.item) state.projectCache[id] = res.item;
        }).catch(function () {});
      })
    );
  }

  function openCompareModal(triggerEl) {
    if (state.comparedIds.length === 0) {
      showToast("请先在项目卡片中勾选至少 1 份对比方案");
      return;
    }
    state.compareOriginEl = triggerEl || document.activeElement;
    state.compareModalOpen = true;
    dom["compare-panel"].hidden = false;
    document.body.classList.add("modal-open");

    ensureComparedProjectsCached().then(function () {
      if (!state.compareModalOpen) return;
      renderCompareChartAndTable();
      if (dom["compare-close-btn"]) {
        dom["compare-close-btn"].focus({ preventScroll: true });
      }
    });
  }

  function closeCompareModal() {
    if (!state.compareModalOpen) return;
    state.compareModalOpen = false;
    dom["compare-panel"].hidden = true;
    document.body.classList.remove("modal-open");
    var origin = state.compareOriginEl;
    state.compareOriginEl = null;
    if (origin && typeof origin.focus === "function" && document.contains(origin)) {
      origin.focus({ preventScroll: true });
    }
  }

  function createSvgEl(tag, attrs) {
    var el = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        el.setAttribute(k, String(attrs[k]));
      });
    }
    return el;
  }

  function renderCompareChartAndTable() {
    var svg = dom["compare-chart"];
    var legendWrap = dom["compare-chart-legend"];
    var tableWrap = dom["compare-table-wrap"];
    if (!svg || !legendWrap || !tableWrap) return;

    var items = state.comparedIds
      .map(function (id) { return state.projectCache[id]; })
      .filter(Boolean);

    while (svg.firstChild) svg.removeChild(svg.firstChild);

    var styles = window.getComputedStyle(document.documentElement);
    var gridColor = styles.getPropertyValue("--chart-grid").trim() || "#cbd5e1";
    var textColor = styles.getPropertyValue("--text-primary").trim() || "#15181f";
    var mutedColor = styles.getPropertyValue("--text-muted").trim() || "#525b6d";
    var palette = [
      styles.getPropertyValue("--chart-c1").trim() || "#1d4ed8",
      styles.getPropertyValue("--chart-c2").trim() || "#047857",
      styles.getPropertyValue("--chart-c3").trim() || "#b45309"
    ];

    if (items.length === 0) {
      var emptyTxt = createSvgEl("text", {
        x: 300, y: 175, "text-anchor": "middle", fill: mutedColor, "font-size": "14"
      });
      emptyTxt.textContent = "暂无参比项目数据";
      svg.appendChild(emptyTxt);
      legendWrap.innerHTML = "";
      tableWrap.innerHTML = "";
      return;
    }

    var axes = items[0].radarAxes && items[0].radarAxes.length >= 3
      ? items[0].radarAxes
      : ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];

    var cx = 300;
    var cy = 175;
    var maxR = 106;
    var n = axes.length;

    function polarPoint(axisIdx, ratio) {
      var angle = -Math.PI / 2 + (axisIdx * 2 * Math.PI) / n;
      return {
        x: +(cx + Math.cos(angle) * maxR * ratio).toFixed(1),
        y: +(cy + Math.sin(angle) * maxR * ratio).toFixed(1),
        angle: angle
      };
    }

    // 绘制 4 层刻度网格多边形
    var levels = [0.25, 0.5, 0.75, 1.0];
    levels.forEach(function (lv) {
      var pts = [];
      for (var i = 0; i < n; i++) {
        var pt = polarPoint(i, lv);
        pts.push(pt.x + "," + pt.y);
      }
      svg.appendChild(createSvgEl("polygon", {
        points: pts.join(" "),
        fill: "none",
        stroke: gridColor,
        "stroke-width": lv === 1.0 ? "1.5" : "1",
        "stroke-dasharray": lv < 1.0 ? "3,3" : "none"
      }));

      if (lv === 0.5 || lv === 1.0) {
        var tickPt = polarPoint(0, lv);
        var tickLabel = createSvgEl("text", {
          x: tickPt.x + 8,
          y: tickPt.y + 12,
          fill: mutedColor,
          "font-size": "11"
        });
        tickLabel.textContent = String(Math.round(lv * 100));
        svg.appendChild(tickLabel);
      }
    });

    // 绘制轴线与外部留白充足的维度标题（绝不重叠）
    for (var aIdx = 0; aIdx < n; aIdx++) {
      var outer = polarPoint(aIdx, 1.0);
      svg.appendChild(createSvgEl("line", {
        x1: cx, y1: cy, x2: outer.x, y2: outer.y,
        stroke: gridColor, "stroke-width": "1"
      }));

      var labelPos = polarPoint(aIdx, 1.24);
      var cosVal = Math.cos(outer.angle);
      var sinVal = Math.sin(outer.angle);
      var anchor = "middle";
      var lx = labelPos.x;
      var ly = labelPos.y;
      if (cosVal > 0.35) {
        anchor = "start";
        lx = outer.x + 16;
      } else if (cosVal < -0.35) {
        anchor = "end";
        lx = outer.x - 16;
      }
      if (sinVal < -0.5) ly = outer.y - 16;
      else if (sinVal > 0.5) ly = outer.y + 24;
      else ly = outer.y + 5;

      var axisText = createSvgEl("text", {
        x: lx,
        y: ly,
        "text-anchor": anchor,
        fill: textColor,
        "font-size": "13",
        "font-weight": "700"
      });
      axisText.textContent = axes[aIdx];
      svg.appendChild(axisText);
    }

    // 绘制各对比方案的多边形与顶点
    items.forEach(function (proj, pIdx) {
      var color = palette[pIdx % palette.length];
      var polyPts = [];
      var coords = [];
      for (var i = 0; i < n; i++) {
        var score = Number(proj.metrics && proj.metrics[axes[i]]) || 0;
        var ratio = Math.max(0.05, Math.min(1, score / 100));
        var pt = polarPoint(i, ratio);
        polyPts.push(pt.x + "," + pt.y);
        coords.push({ x: pt.x, y: pt.y, score: score });
      }

      svg.appendChild(createSvgEl("polygon", {
        points: polyPts.join(" "),
        fill: color,
        "fill-opacity": "0.16",
        stroke: color,
        "stroke-width": "2.6",
        "stroke-linejoin": "round"
      }));

      coords.forEach(function (c) {
        svg.appendChild(createSvgEl("circle", {
          cx: c.x, cy: c.y, r: "4.5",
          fill: color,
          stroke: "#ffffff",
          "stroke-width": "1.5"
        }));
      });
    });

    // 渲染图例
    legendWrap.innerHTML = items.map(function (proj, pIdx) {
      var color = palette[pIdx % palette.length];
      return (
        '<div class="chart-legend-item">' +
          '<span class="legend-swatch" style="background-color:' + escapeHtml(color) + ';"></span>' +
          '<div style="flex:1; min-width:0;">' +
            '<div style="font-size:0.84rem; font-weight:700; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">' + escapeHtml(proj.title) + "</div>" +
            '<div class="meta-inline">' + escapeHtml(proj.categoryLabel) + " · 复杂度 " + escapeHtml(proj.depthScore) + " · " + escapeHtml(proj.durationHint) + "</div>" +
          "</div>" +
          '<button type="button" class="btn btn-secondary btn-sm" data-remove-compare="' + escapeHtml(proj.id) + '" aria-label="从对比移除 ' + escapeHtml(proj.title) + '">移除</button>' +
        "</div>"
      );
    }).join("");

    // 渲染并排差异对比表（自动高亮每项最高得分）
    var thCols = items.map(function (proj) {
      return "<th>" + escapeHtml(proj.title) + "</th>";
    }).join("");

    var metricRows = axes.map(function (ax) {
      var scores = items.map(function (p) { return Number(p.metrics && p.metrics[ax]) || 0; });
      var maxVal = Math.max.apply(null, scores);
      var tds = items.map(function (p) {
        var val = Number(p.metrics && p.metrics[ax]) || 0;
        var isBest = items.length > 1 && val === maxVal;
        return (
          "<td><strong>" + escapeHtml(val) + "</strong> / 100" +
          (isBest ? '<span class="best-score-badge">最高</span>' : "") +
          "</td>"
        );
      }).join("");
      return "<tr><td>" + escapeHtml(ax) + "</td>" + tds + "</tr>";
    }).join("");

    var depthMax = Math.max.apply(null, items.map(function (p) { return Number(p.depthScore) || 0; }));
    var depthCells = items.map(function (p) {
      var isBest = items.length > 1 && p.depthScore === depthMax;
      return "<td><strong>" + escapeHtml(p.depthScore) + "</strong>" + (isBest ? '<span class="best-score-badge">最深</span>' : "") + "</td>";
    }).join("");

    var durationCells = items.map(function (p) { return "<td>" + escapeHtml(p.durationHint) + "</td>"; }).join("");
    var scenarioCells = items.map(function (p) { return "<td>" + escapeHtml(p.scenario) + "</td>"; }).join("");
    var delivCells = items.map(function (p) {
      var lis = (p.deliverables || []).map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; }).join("");
      return '<td><ul style="margin:0; padding-left:16px;">' + lis + "</ul></td>";
    }).join("");

    tableWrap.innerHTML =
      '<table class="compare-table">' +
        "<thead><tr><th>对比维度</th>" + thCols + "</tr></thead>" +
        "<tbody>" +
          "<tr><td>参考接入周期</td>" + durationCells + "</tr>" +
          "<tr><td>工程复杂度</td>" + depthCells + "</tr>" +
          metricRows +
          "<tr><td>适用团队场景</td>" + scenarioCells + "</tr>" +
          "<tr><td>核心交付清单</td>" + delivCells + "</tr>" +
        "</tbody>" +
      "</table>";
  }

  /* ==================== 异步通道 2：详情阅读视图与 URL 哈希路由 ==================== */
  function parseHashRoute() {
    var h = (window.location.hash || "").replace(/^#\/?/, "").trim();
    if (!h) return null;
    var m = h.match(/^(article|project)\/([a-zA-Z0-9_-]+)$/);
    if (m) {
      return { type: m[1], id: m[2] };
    }
    return null;
  }

  function setRouteHashSilently(hashStr) {
    suppressHashHandler = true;
    if (hashStr) {
      window.history.pushState({ route: hashStr }, "", "#" + hashStr);
    } else {
      window.history.pushState({ route: "" }, "", window.location.pathname + window.location.search);
    }
    setTimeout(function () {
      suppressHashHandler = false;
    }, 0);
  }

  function saveListOriginBeforeOpen(triggerSelector) {
    if (!state.activeDetail) {
      state.listOriginCtx = {
        scrollY: window.scrollY || window.pageYOffset || 0,
        focusSelector: triggerSelector || ""
      };
      persistSession();
    }
  }

  function openDetailView(type, id, options) {
    var opts = options || {};
    if (!opts.fromRouter) {
      saveListOriginBeforeOpen(opts.triggerSelector || "");
      setRouteHashSilently(type + "/" + id);
    }

    if (channels.detail.ctrl) {
      channels.detail.ctrl.abort();
    }
    var ctrl = new AbortController();
    channels.detail.ctrl = ctrl;
    var seq = ++channels.detail.seq;

    var wasAlreadyInDetail = Boolean(state.activeDetail);
    state.activeDetail = { type: type, id: id, data: state.activeDetail ? state.activeDetail.data : null };

    // 若在文章间快速连续切换，请求发出瞬间即乐观推算相邻文章指针，确保毫秒级连点不卡旧指针
    if (type === "article" && state.allArticlesRing.length > 1) {
      var ringIdx = state.allArticlesRing.findIndex(function (x) { return x.id === id; });
      if (ringIdx >= 0) {
        var rLen = state.allArticlesRing.length;
        var optPrev = state.allArticlesRing[(ringIdx - 1 + rLen) % rLen];
        var optNext = state.allArticlesRing[(ringIdx + 1) % rLen];
        dom["article-adjacent-nav"].hidden = false;
        dom["article-prev-btn"].setAttribute("data-adj-id", optPrev.id);
        dom["article-prev-title"].textContent = optPrev.title;
        dom["article-next-btn"].setAttribute("data-adj-id", optNext.id);
        dom["article-next-title"].textContent = optNext.title;
      }
    }

    dom["list-view-root"].hidden = true;
    dom["detail-view"].hidden = false;
    dom["reading-progress-track"].hidden = type !== "article";
    renderCompareBar();

    if (!wasAlreadyInDetail) {
      window.scrollTo(0, 0);
      dom["detail-title"].textContent = "正在加载内容详情…";
      dom["detail-body"].innerHTML = '<p class="meta-inline">正在从本地顾问文档库读取完整内容…</p>';
    } else {
      dom["detail-body"].classList.add("is-loading-subtle");
    }

    return window.LincheMockAPI.getDetail({ type: type, id: id }, { signal: ctrl.signal })
      .then(function (res) {
        if (seq !== channels.detail.seq) return;
        dom["detail-body"].classList.remove("is-loading-subtle");
        state.activeDetail = { type: res.type, id: res.item.id, data: res.item };
        if (res.type === "project") {
          state.projectCache[res.item.id] = res.item;
        }
        renderDetailContent(res.type, res.item);
        window.scrollTo(0, 0);
        updateReadingProgressAndToc();
      })
      .catch(function (err) {
        if (err && (err.name === "AbortError" || err.code === "ABORTED")) return;
        if (seq !== channels.detail.seq) return;
        dom["detail-body"].classList.remove("is-loading-subtle");
        dom["detail-title"].textContent = "未找到对应的文档或方案";
        dom["detail-summary"].textContent = (err && err.message) ? err.message : "目标链接可能已变更，请返回主页列表重新选择。";
        dom["detail-body"].innerHTML =
          '<p><button type="button" class="btn btn-primary" data-action="back-to-list">返回顾问工作台列表</button></p>';
        dom["article-toc"].hidden = true;
        dom["article-adjacent-nav"].hidden = true;
      });
  }

  function renderDetailTopbarExtra() {
    var wrap = dom["detail-topbar-extra"];
    if (!wrap || !state.activeDetail || !state.activeDetail.data) {
      if (wrap) wrap.innerHTML = "";
      return;
    }
    if (state.activeDetail.type === "project") {
      var pid = state.activeDetail.id;
      var isCmp = state.comparedIds.indexOf(pid) !== -1;
      var isFav = state.favoriteIds.indexOf(pid) !== -1;
      wrap.innerHTML =
        '<button type="button" class="toggle-action-btn" data-detail-fav="' + escapeHtml(pid) + '" aria-pressed="' + (isFav ? "true" : "false") + '">' +
          (isFav ? "★ 已收藏" : "☆ 收藏方案") +
        "</button>" +
        '<button type="button" class="toggle-action-btn" data-detail-cmp="' + escapeHtml(pid) + '" aria-pressed="' + (isCmp ? "true" : "false") + '">' +
          (isCmp ? "✓ 已在对比篮" : "+ 加入对比篮") +
        "</button>";
    } else {
      wrap.innerHTML = '<span class="meta-inline">支持复制地址栏链接直接分享当前手记</span>';
    }
  }

  function wrapProseTables(containerEl) {
    var tables = containerEl.querySelectorAll("table");
    for (var i = 0; i < tables.length; i++) {
      var tbl = tables[i];
      if (tbl.parentElement && tbl.parentElement.classList.contains("table-scroll-wrap")) continue;
      var wrapper = document.createElement("div");
      wrapper.className = "table-scroll-wrap";
      tbl.parentNode.insertBefore(wrapper, tbl);
      wrapper.appendChild(tbl);
    }
  }

  function renderDetailContent(type, item) {
    renderDetailTopbarExtra();
    dom["detail-title"].textContent = item.title;
    dom["detail-summary"].textContent = item.summary || "";
    dom["detail-tags"].innerHTML = (item.tags || []).map(function (t) {
      return '<span class="tag-item">' + escapeHtml(t) + "</span>";
    }).join("");

    if (type === "article") {
      dom["detail-layout"].classList.remove("is-project-detail");
      dom["detail-category-badge"].textContent = item.category;
      dom["detail-meta-info"].textContent = item.date + " · 预计阅读 " + item.readingMinutes + " 分钟";
      dom["detail-body"].innerHTML = item.bodyHtml || "";
      wrapProseTables(dom["detail-body"]);

      // 渲染章节目录
      var toc = item.toc || [];
      dom["article-toc"].hidden = toc.length === 0;
      dom["article-toc-list"].innerHTML = toc.map(function (sec, idx) {
        return (
          "<li>" +
            '<button type="button" class="toc-link-btn' + (idx === 0 ? " is-active" : "") + '"' +
            ' data-toc-target="' + escapeHtml(sec.id) + '"' +
            (idx === 0 ? ' aria-current="location"' : "") + ">" +
            escapeHtml(sec.title) +
            "</button>" +
          "</li>"
        );
      }).join("");

      // 上下篇切换
      dom["article-adjacent-nav"].hidden = false;
      if (item.prevArticle) {
        dom["article-prev-btn"].setAttribute("data-adj-id", item.prevArticle.id);
        dom["article-prev-title"].textContent = item.prevArticle.title;
      }
      if (item.nextArticle) {
        dom["article-next-btn"].setAttribute("data-adj-id", item.nextArticle.id);
        dom["article-next-title"].textContent = item.nextArticle.title;
      }
    } else {
      // 项目完整方案详情
      dom["detail-layout"].classList.add("is-project-detail");
      dom["detail-category-badge"].textContent = item.categoryLabel;
      dom["detail-meta-info"].textContent = item.date + " · 工程复杂度 " + item.depthScore + " · " + item.durationHint;
      dom["article-toc"].hidden = true;
      dom["article-adjacent-nav"].hidden = true;
      dom["reading-progress-track"].hidden = true;

      var paras = (item.detailParagraphs || []).map(function (p) {
        return "<p>" + escapeHtml(p) + "</p>";
      }).join("");

      var delivs = (item.deliverables || []).map(function (d) {
        return "<li>" + escapeHtml(d) + "</li>";
      }).join("");

      var metricRows = (item.metricList || []).map(function (m) {
        return "<tr><td>" + escapeHtml(m.axis) + "</td><td><strong>" + escapeHtml(m.score) + "</strong> / 100</td></tr>";
      }).join("");

      dom["detail-body"].innerHTML =
        "<h2>一、方案背景与核心设计逻辑</h2>" +
        paras +
        "<blockquote><strong>适用团队场景：</strong>" + escapeHtml(item.scenario) + "</blockquote>" +
        "<h2>二、架构解耦与离线运行说明</h2>" +
        "<p>" + escapeHtml(item.architectureNotes || "") + "</p>" +
        "<h2>三、核心交付产物与量化能力评估</h2>" +
        "<ul>" + delivs + "</ul>" +
        '<div class="table-scroll-wrap">' +
          "<table><thead><tr><th>量化评估维度</th><th>基准实测分值</th></tr></thead><tbody>" +
          metricRows +
          "</tbody></table>" +
        "</div>";
    }
  }

  function closeDetailToHome(options) {
    var opts = options || {};
    if (channels.detail.ctrl) {
      channels.detail.ctrl.abort();
    }
    channels.detail.seq += 1;
    state.activeDetail = null;

    if (!opts.fromRouter) {
      setRouteHashSilently("");
    }

    dom["detail-view"].hidden = true;
    dom["reading-progress-track"].hidden = true;
    dom["list-view-root"].hidden = false;
    renderCompareBar();

    var savedY = (state.listOriginCtx && Number(state.listOriginCtx.scrollY)) || 0;
    var focusSel = state.listOriginCtx && state.listOriginCtx.focusSelector;

    window.scrollTo(0, savedY);
    if (focusSel) {
      var targetEl = document.querySelector(focusSel);
      if (targetEl && typeof targetEl.focus === "function") {
        targetEl.focus({ preventScroll: true });
      }
    }
  }

  function updateReadingProgressAndToc() {
    if (!state.activeDetail || state.activeDetail.type !== "article") return;
    var docEl = document.documentElement;
    var scrollTop = window.scrollY || docEl.scrollTop || 0;
    var maxScroll = Math.max(1, docEl.scrollHeight - window.innerHeight);
    var pct = Math.max(0, Math.min(100, Math.round((scrollTop / maxScroll) * 100)));

    if (dom["reading-progress-bar"]) {
      dom["reading-progress-bar"].style.width = pct + "%";
    }
    if (dom["detail-read-pct"]) {
      dom["detail-read-pct"].textContent = pct + "%";
    }

    var tocBtns = dom["article-toc-list"].querySelectorAll("[data-toc-target]");
    if (tocBtns.length === 0) return;

    var activeId = tocBtns[0].getAttribute("data-toc-target");
    for (var i = 0; i < tocBtns.length; i++) {
      var secId = tocBtns[i].getAttribute("data-toc-target");
      var heading = document.getElementById(secId);
      if (heading) {
        var rect = heading.getBoundingClientRect();
        if (rect.top <= 150) {
          activeId = secId;
        }
      }
    }
    if (scrollTop + window.innerHeight >= docEl.scrollHeight - 24) {
      activeId = tocBtns[tocBtns.length - 1].getAttribute("data-toc-target");
    }

    for (var j = 0; j < tocBtns.length; j++) {
      var isCurrent = tocBtns[j].getAttribute("data-toc-target") === activeId;
      tocBtns[j].classList.toggle("is-active", isCurrent);
      if (isCurrent) {
        tocBtns[j].setAttribute("aria-current", "location");
      } else {
        tocBtns[j].removeAttribute("aria-current");
      }
    }
  }

  /* ==================== 异步通道 3：合作范围、14 周档期与预算测算 ==================== */
  function renderPlannerControlsInitial(boot) {
    var cat = boot.plannerCatalog;

    dom["est-modes-wrap"].innerHTML = cat.modes.map(function (m) {
      return (
        '<button type="button" class="option-card" role="radio" data-testid="est-type"' +
        ' data-mode-id="' + escapeHtml(m.id) + '" data-value="' + escapeHtml(m.id) + '">' +
          "<div>" +
            '<div class="opt-title">' + escapeHtml(m.label) + "</div>" +
            '<div class="opt-desc">' + escapeHtml(m.description) + "</div>" +
          "</div>" +
          '<div class="opt-meta">' + escapeHtml(m.baseWeeks) + " 周｜" + escapeHtml(m.baseMinK) + "k–" + escapeHtml(m.baseMaxK) + "k</div>" +
        "</button>"
      );
    }).join("");

    dom["est-addons-wrap"].innerHTML = cat.addons.map(function (a) {
      return (
        '<button type="button" class="addon-btn" data-testid="est-addon"' +
        ' data-addon-id="' + escapeHtml(a.id) + '" data-value="' + escapeHtml(a.id) + '">' +
          '<span style="font-size:0.85rem;">' + escapeHtml(a.label) + "</span>" +
          '<span class="opt-meta">+' + escapeHtml(a.addWeeks) + "周 · +" + escapeHtml(a.addMinK) + "–" + escapeHtml(a.addMaxK) + "k</span>" +
        "</button>"
      );
    }).join("");

    dom["est-scale"].innerHTML = cat.scales.map(function (s) {
      var deltaTxt = s.weekDelta > 0 ? ("+" + s.weekDelta + "周 · ") : "标准周期 · ";
      return (
        '<button type="button" class="scale-btn" role="radio"' +
        ' data-scale="' + escapeHtml(s.id) + '" data-value="' + escapeHtml(s.id) + '">' +
          '<div style="font-size:0.84rem; font-weight:700;">' + escapeHtml(s.label) + "</div>" +
          '<div class="opt-meta">' + escapeHtml(deltaTxt) + escapeHtml(s.priceMultiplier) + "x</div>" +
        "</button>"
      );
    }).join("");

    var startWeeks = cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; });
    dom["est-start-week"].innerHTML = startWeeks.map(function (w) {
      return (
        '<button type="button" class="week-btn' + (w.busy ? " is-busy-slot" : "") + '" role="radio"' +
        ' data-week="' + escapeHtml(w.week) + '" data-value="' + escapeHtml(w.week) + '">' +
          '<span class="week-btn-label">' + escapeHtml(w.label) + "</span>" +
          '<span class="week-btn-tag">' + (w.busy ? "当周已约满" : "当周可启动") + "</span>" +
        "</button>"
      );
    }).join("");

    renderPlannerControlsState();
  }

  function renderPlannerControlsState() {
    if (!state.plan) return;
    var modeBtns = dom["est-modes-wrap"].querySelectorAll("[data-testid='est-type']");
    for (var i = 0; i < modeBtns.length; i++) {
      var mActive = modeBtns[i].getAttribute("data-mode-id") === state.plan.modeId;
      modeBtns[i].setAttribute("aria-pressed", mActive ? "true" : "false");
      modeBtns[i].setAttribute("aria-checked", mActive ? "true" : "false");
      modeBtns[i].setAttribute("data-active", mActive ? "true" : "false");
    }

    var addonBtns = dom["est-addons-wrap"].querySelectorAll("[data-testid='est-addon']");
    for (var j = 0; j < addonBtns.length; j++) {
      var aid = addonBtns[j].getAttribute("data-addon-id");
      var aActive = state.plan.addonIds.indexOf(aid) !== -1;
      addonBtns[j].setAttribute("aria-pressed", aActive ? "true" : "false");
      addonBtns[j].setAttribute("data-active", aActive ? "true" : "false");
    }

    var scaleBtns = dom["est-scale"].querySelectorAll("[data-scale]");
    for (var k = 0; k < scaleBtns.length; k++) {
      var sActive = scaleBtns[k].getAttribute("data-scale") === state.plan.scaleId;
      scaleBtns[k].setAttribute("aria-pressed", sActive ? "true" : "false");
      scaleBtns[k].setAttribute("aria-checked", sActive ? "true" : "false");
      scaleBtns[k].setAttribute("data-active", sActive ? "true" : "false");
    }

    var weekBtns = dom["est-start-week"].querySelectorAll("[data-week]");
    for (var w = 0; w < weekBtns.length; w++) {
      var wActive = weekBtns[w].getAttribute("data-week") === state.plan.startWeek;
      weekBtns[w].setAttribute("aria-pressed", wActive ? "true" : "false");
      weekBtns[w].setAttribute("aria-checked", wActive ? "true" : "false");
      weekBtns[w].setAttribute("data-active", wActive ? "true" : "false");
    }
  }

  /**
   * 基于后端返回的 14 周日历动态搜寻无冲突连续空闲启动周
   */
  function findRecommendedIdleStartWeek(totalWeeks, currentWeekId) {
    if (!state.bootstrap) return null;
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks;
    var curIdx = weeks.findIndex(function (w) { return w.week === currentWeekId; });
    var candidates = [];

    for (var i = 0; i < weeks.length; i++) {
      if (!weeks[i].selectableAsStart) continue;
      if (i + totalWeeks > weeks.length) continue;
      var spanOk = true;
      for (var s = i; s < i + totalWeeks; s++) {
        if (weeks[s].busy) {
          spanOk = false;
          break;
        }
      }
      if (spanOk) {
        candidates.push(weeks[i]);
      }
    }

    if (candidates.length === 0) return null;
    // 优先推荐顺延在当前所选周之后的最近空闲周，若之后没有则选最早可行周
    var forward = candidates.find(function (c) { return c.index > curIdx; });
    return {
      recommended: forward || candidates[0],
      allFeasible: candidates
    };
  }

  function runPlanEvaluation() {
    if (!state.plan) return Promise.resolve();
    if (channels.plan.ctrl) {
      channels.plan.ctrl.abort();
    }
    var ctrl = new AbortController();
    channels.plan.ctrl = ctrl;
    var seq = ++channels.plan.seq;

    dom["est-result"].classList.add("is-loading-subtle");

    return window.LincheMockAPI.evaluatePlan(deepClone(state.plan), { signal: ctrl.signal })
      .then(function (res) {
        if (seq !== channels.plan.seq) return;
        dom["est-result"].classList.remove("is-loading-subtle");
        state.planResult = res;
        renderPlanResultAndCalendar(res);
        renderAttachedContextBar();
        // 若之前因排期冲突报过提交拦截且现在已消解冲突，即时消除该报错
        if (!res.conflict.hasConflict && state.fieldErrors.generalCode === "SCHEDULE_CONFLICT") {
          state.fieldErrors.general = "";
          state.fieldErrors.generalCode = "";
          renderFormErrors();
        }
      })
      .catch(function (err) {
        if (err && (err.name === "AbortError" || err.code === "ABORTED")) return;
        if (seq !== channels.plan.seq) return;
        dom["est-result"].classList.remove("is-loading-subtle");
      });
  }

  function renderPlanResultAndCalendar(res) {
    var weeks = state.bootstrap ? state.bootstrap.plannerCatalog.calendarWeeks : [];
    var startIdx = weeks.findIndex(function (w) { return w.week === res.startWeek; });
    var endExclusive = startIdx >= 0 ? startIdx + res.totalWeeks : -1;

    // 渲染 14 周可视化忙闲全景格
    dom["calendar-14-grid"].innerHTML = weeks.map(function (w, idx) {
      var inSpan = startIdx >= 0 && idx >= startIdx && idx < endExclusive;
      var cls = "cal-cell";
      var stateLabel = "空闲";
      if (inSpan && w.busy) {
        cls += " is-conflict";
        stateLabel = "冲突·已满";
      } else if (inSpan) {
        cls += " is-planned";
        stateLabel = "计划排期";
      } else if (w.busy) {
        cls += " is-busy";
        stateLabel = "存量占用";
      }
      var tip = w.busy ? (w.label + "：" + w.busyReason) : (w.label + "：空闲可排");
      return (
        '<div class="' + cls + '" title="' + escapeHtml(tip) + '">' +
          '<span class="cal-cell-week">' + escapeHtml(w.label) + "</span>" +
          '<span class="cal-cell-state">' + escapeHtml(stateLabel) + "</span>" +
        "</div>"
      );
    }).join("");

    // 渲染周期、预算区间与冲突顺延动作
    var conflictHtml = "";
    if (res.conflict && res.conflict.hasConflict) {
      var suggestion = findRecommendedIdleStartWeek(res.totalWeeks, res.startWeek);
      var resolveBtnHtml = "";
      if (suggestion && suggestion.recommended) {
        resolveBtnHtml =
          '<div style="margin-top:10px; display:flex; flex-wrap:wrap; gap:8px; align-items:center;">' +
            '<button type="button" class="btn btn-primary btn-sm" data-resolve-week="' + escapeHtml(suggestion.recommended.week) + '">' +
              "⚡ 一键顺延至可行空闲档期：" + escapeHtml(suggestion.recommended.label) + "启动" +
            "</button>" +
          "</div>";
      } else {
        resolveBtnHtml =
          '<div style="margin-top:8px; font-size:0.8rem;">当前叠加模块总周数较长（' + escapeHtml(res.totalWeeks) + " 周），建议精简 1～2 项附加模块以匹配连续空闲窗口。</div>";
      }

      conflictHtml =
        '<div class="conflict-alert" role="status">' +
          "<div><strong>⚠ 档期占用冲突提醒：</strong>" + escapeHtml(res.conflict.message) + "</div>" +
          resolveBtnHtml +
        "</div>";
    } else {
      conflictHtml =
        '<div class="conflict-ok-banner">' +
          "✓ 档期校验通过：" + escapeHtml(res.startWeekLabel) + " 至 " + escapeHtml(res.endWeekLabel) + " 连续 " + escapeHtml(res.totalWeeks) + " 周均空闲可约" +
        "</div>";
    }

    var addonsDesc = res.addonLabels && res.addonLabels.length > 0
      ? res.addonLabels.join("、")
      : "未叠加附加模块（标准基础交付）";

    dom["est-result"].innerHTML =
      '<div class="budget-kpi-row">' +
        '<div class="kpi-tile">' +
          '<div class="kpi-label">预计总交付周期</div>' +
          '<div class="kpi-number">' + escapeHtml(res.totalWeeks) + " 周</div>" +
          '<div class="meta-inline">' + escapeHtml(res.startWeekLabel) + " → " + escapeHtml(res.endWeekLabel) + "</div>" +
        "</div>" +
        '<div class="kpi-tile">' +
          '<div class="kpi-label">参考合作预算区间</div>' +
          '<div class="kpi-number">' + escapeHtml(res.budgetMinK) + "k – " + escapeHtml(res.budgetMaxK) + "k</div>" +
          '<div class="meta-inline">人民币（含税演示估算）</div>' +
        "</div>" +
      "</div>" +
      '<div style="font-size:0.825rem; color:var(--text-secondary);">' +
        "<div><strong>模式与规模：</strong>" + escapeHtml(res.modeLabel) + " · " + escapeHtml(res.scaleLabel) + "</div>" +
        '<div style="margin-top:3px;"><strong>包含模块：</strong>' + escapeHtml(addonsDesc) + "</div>" +
      "</div>" +
      conflictHtml;

    dom["est-milestone-span-hint"].textContent = "共 " + (res.milestones ? res.milestones.length : 0) + " 个阶段";
    dom["est-milestones"].innerHTML = (res.milestones || []).map(function (ms) {
      return (
        '<li class="milestone-item">' +
          '<div class="ms-top">' +
            '<span class="ms-phase">' + escapeHtml(ms.phase) + "（" + escapeHtml(ms.weeks) + " 周）</span>" +
            '<span class="ms-range">' + escapeHtml(ms.weekRangeLabel) + "</span>" +
          "</div>" +
          '<div class="ms-title">' + escapeHtml(ms.title) + "</div>" +
          '<div class="ms-deliv">交付物：' + escapeHtml(ms.deliverable) + "</div>" +
        "</li>"
      );
    }).join("");
  }

  function updatePlanField(mutator) {
    if (!state.plan) return;
    mutator(state.plan);
    persistState();
    pushWorkbenchHistory();
    renderPlannerControlsState();
    runPlanEvaluation();
  }

  function resetPlanToDefault() {
    if (!state.bootstrap) return;
    state.plan = deepClone(state.bootstrap.defaultPlan);
    persistState();
    pushWorkbenchHistory();
    renderPlannerControlsState();
    runPlanEvaluation();
    showToast("已恢复默认排期测算配置");
  }

  /* ==================== 非破坏性方案带入与合作咨询提交 ==================== */
  function buildWorkbenchSummaryBlock() {
    var lines = [SUMMARY_START_MARKER];
    if (state.comparedIds.length > 0) {
      var titles = state.comparedIds.map(function (id) {
        return state.projectCache[id] ? state.projectCache[id].title : id;
      });
      lines.push("• 参考对比方案：" + titles.join(" / "));
    }
    if (state.planResult) {
      var r = state.planResult;
      var addonPart = r.addonLabels && r.addonLabels.length > 0 ? ("＋" + r.addonLabels.join("/")) : "";
      lines.push("• 意向合作范围：" + r.modeLabel + "（" + r.scaleLabel + addonPart + "）");
      lines.push("• 期望排期预算：" + r.startWeekLabel + "启动，共 " + r.totalWeeks + " 周，预算 " + r.budgetMinK + "k–" + r.budgetMaxK + "k");
    }
    lines.push(SUMMARY_END_MARKER);
    return lines.join("\n");
  }

  /**
   * 非破坏性合并：
   * 1) 若留言中已有定界块，仅原地更新定界块，完整保留访客前后手写内容；
   * 2) 若访客已手写背景说明，保留手写文字在最前，在末尾追加定界块并守护 500 字上限；
   * 3) 若留言为空，填入定界块与补充引导词。
   */
  function applyWorkbenchToContactForm() {
    var block = buildWorkbenchSummaryBlock();
    var currentMsg = dom["contact-message-input"].value || "";
    var startPos = currentMsg.indexOf(SUMMARY_START_MARKER);
    var endPos = currentMsg.indexOf(SUMMARY_END_MARKER);
    var nextMsg = "";

    if (startPos !== -1 && endPos !== -1 && endPos > startPos) {
      var before = currentMsg.slice(0, startPos).replace(/\s+$/, "");
      var after = currentMsg.slice(endPos + SUMMARY_END_MARKER.length).replace(/^\s+/, "");
      var segments = [];
      if (before) segments.push(before);
      segments.push(block);
      if (after) segments.push(after);
      nextMsg = segments.join("\n\n");
    } else if (currentMsg.trim().length > 0) {
      var userNote = currentMsg.replace(/\s+$/, "");
      var combined = userNote + "\n\n" + block;
      if (combined.length > 496) {
        var compact = SUMMARY_START_MARKER + "\n" +
          (state.planResult ? (state.planResult.modeLabel + "｜" + state.planResult.startWeekLabel + "共" + state.planResult.totalWeeks + "周") : "已附工作台方案") +
          "\n" + SUMMARY_END_MARKER;
        combined = (userNote + "\n" + compact).slice(0, 498);
      }
      nextMsg = combined;
    } else {
      nextMsg = block + "\n\n团队背景与补充诉求：希望能结合上述选型与排期进一步沟通落地方案。";
    }

    if (nextMsg.length > 500) {
      nextMsg = nextMsg.slice(0, 500);
    }

    dom["contact-message-input"].value = nextMsg;
    state.formDraft.message = nextMsg;
    persistState();
    updateMessageCounter();
    revalidateSingleField("message");
    renderAttachedContextBar();

    var contactEl = document.getElementById("contact-anchor");
    if (contactEl) {
      contactEl.scrollIntoView({ behavior: "smooth", block: "start" });
    }
    showToast("已将对比方案与排期合并至咨询留言（保留原有手写内容）");
  }

  function renderAttachedContextBar() {
    var bar = dom["contact-attached-bar"];
    if (!bar) return;

    var cmpCount = state.comparedIds.length;
    var cmpPart = cmpCount > 0
      ? ("已关联对比方案 " + cmpCount + " 份")
      : "暂未勾选对比方案（可选）";

    if (!state.planResult) {
      bar.innerHTML = "<strong>随单工作台快照：</strong>" + escapeHtml(cmpPart) + " · 正在同步排期测算…";
      return;
    }

    var r = state.planResult;
    if (r.conflict && r.conflict.hasConflict) {
      var sug = findRecommendedIdleStartWeek(r.totalWeeks, r.startWeek);
      var quickBtn = sug && sug.recommended
        ? (' <button type="button" class="btn btn-primary btn-sm" style="margin-left:8px;" data-resolve-week="' + escapeHtml(sug.recommended.week) + '">一键顺延至' + escapeHtml(sug.recommended.label) + "</button>")
        : "";
      bar.innerHTML =
        "<strong>⚠ 当前排期含档期冲突：</strong>" +
        escapeHtml(r.modeLabel + "（" + r.startWeekLabel + "起 " + r.totalWeeks + " 周）与忙碌周重叠，请顺延至空闲周后再提交。") +
        quickBtn;
    } else {
      bar.innerHTML =
        "<strong>已就绪工作台快照：</strong>" +
        escapeHtml(cmpPart + " ｜ " + r.modeLabel + " · " + r.startWeekLabel + "启动（" + r.totalWeeks + "周，" + r.budgetMinK + "k–" + r.budgetMaxK + "k）");
    }
  }

  /* ==================== 表单即时校验、提交锁与回执复制 ==================== */
  function updateMessageCounter() {
    var val = dom["contact-message-input"].value || "";
    var len = val.trim().length;
    var counter = dom["message-char-counter"];
    if (!counter) return;
    counter.textContent = len + " / 500 字";
    counter.classList.toggle("is-invalid", len > 0 && (len < 10 || len > 500));
  }

  function checkFieldRule(field) {
    var name = (dom["contact-name-input"].value || "").trim();
    var email = (dom["contact-email-input"].value || "").trim();
    var msg = (dom["contact-message-input"].value || "").trim();

    if (field === "name") {
      if (!name || name.length > 60) return "请填写有效的姓名或团队称呼（1～60 字）。";
      return "";
    }
    if (field === "email") {
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email)) return "请填写格式正确的回复邮箱地址（如 name@company.com）。";
      return "";
    }
    if (field === "message") {
      if (msg.length < 10 || msg.length > 500) {
        return "合作留言需在 10～500 字之间（当前有效字数 " + msg.length + " 字）。";
      }
      return "";
    }
    return "";
  }

  function revalidateSingleField(field) {
    // 只有当该字段已有错误时，才在输入过程中即时消错，避免刚敲第 1 个字就标红干扰输入
    if (state.fieldErrors[field]) {
      var errMsg = checkFieldRule(field);
      if (!errMsg) {
        state.fieldErrors[field] = "";
        if (state.fieldErrors.generalCode === "VALIDATION_ERROR") {
          state.fieldErrors.general = "";
          state.fieldErrors.generalCode = "";
        }
        renderFormErrors();
      } else {
        state.fieldErrors[field] = errMsg;
        renderFormErrors();
      }
    }
  }

  function renderFormErrors() {
    var fields = [
      { key: "name", input: dom["contact-name-input"], errEl: dom["err-field-name"] },
      { key: "email", input: dom["contact-email-input"], errEl: dom["err-field-email"] },
      { key: "message", input: dom["contact-message-input"], errEl: dom["err-field-message"] }
    ];

    var activeMessages = [];
    fields.forEach(function (f) {
      var msg = state.fieldErrors[f.key] || "";
      if (msg) {
        f.input.setAttribute("aria-invalid", "true");
        f.errEl.textContent = msg;
        f.errEl.hidden = false;
        activeMessages.push(msg);
      } else {
        f.input.removeAttribute("aria-invalid");
        f.errEl.textContent = "";
        f.errEl.hidden = true;
      }
    });

    if (state.fieldErrors.general) {
      activeMessages.unshift(state.fieldErrors.general);
    }

    var banner = dom["contact-error"];
    if (activeMessages.length === 0) {
      banner.hidden = true;
      banner.innerHTML = "";
      return;
    }

    banner.hidden = false;
    var extraActionHtml = "";
    if (state.fieldErrors.generalCode === "SERVICE_BUSY") {
      extraActionHtml =
        '<div style="margin-top:8px;">' +
          '<button type="button" class="btn btn-primary btn-sm" data-action="retry-submit">↻ 立即重试提交（已填草稿完好保留）</button>' +
        "</div>";
    } else if (state.fieldErrors.generalCode === "SCHEDULE_CONFLICT" && state.planResult) {
      var sug = findRecommendedIdleStartWeek(state.planResult.totalWeeks, state.planResult.startWeek);
      if (sug && sug.recommended) {
        extraActionHtml =
          '<div style="margin-top:8px;">' +
            '<button type="button" class="btn btn-primary btn-sm" data-resolve-week="' + escapeHtml(sug.recommended.week) + '">⚡ 顺延至空闲周（' + escapeHtml(sug.recommended.label) + "）消解冲突</button>" +
          "</div>";
      }
    }

    banner.innerHTML =
      "<div><strong>提交提醒：</strong>" + escapeHtml(activeMessages[0]) + "</div>" +
      extraActionHtml;
  }

  function handleInquirySubmit(evt) {
    if (evt) evt.preventDefault();
    if (state.submitting) return;

    var nameErr = checkFieldRule("name");
    var emailErr = checkFieldRule("email");
    var msgErr = checkFieldRule("message");

    state.fieldErrors.name = nameErr;
    state.fieldErrors.email = emailErr;
    state.fieldErrors.message = msgErr;
    state.fieldErrors.general = "";
    state.fieldErrors.generalCode = "";

    if (nameErr || emailErr || msgErr) {
      state.fieldErrors.generalCode = "VALIDATION_ERROR";
      renderFormErrors();
      if (nameErr) dom["contact-name-input"].focus();
      else if (emailErr) dom["contact-email-input"].focus();
      else dom["contact-message-input"].focus();
      return;
    }

    renderFormErrors();

    state.submitting = true;
    var submitBtn = dom["contact-submit-btn"];
    submitBtn.disabled = true;
    submitBtn.setAttribute("aria-busy", "true");
    submitBtn.textContent = "正在提交咨询单…";

    var payload = {
      name: dom["contact-name-input"].value.trim(),
      email: dom["contact-email-input"].value.trim(),
      message: dom["contact-message-input"].value.trim(),
      comparedProjectIds: state.comparedIds.slice(),
      planSnapshot: state.plan ? deepClone(state.plan) : undefined
    };

    window.LincheMockAPI.submitInquiry(payload)
      .then(function (receipt) {
        // 成功后彻底清除所有旧报错（包括此前可能出现过的 503 繁忙提示）
        state.fieldErrors = { name: "", email: "", message: "", general: "", generalCode: "" };
        renderFormErrors();

        state.lastReceipt = receipt;
        dom["receipt-id-text"].textContent = receipt.inquiryId;
        dom["receipt-summary-pre"].textContent = receipt.formattedSummary;
        dom["contact-receipt"].hidden = false;

        // 重置复制按钮标签
        dom["contact-copy-btn"].textContent = "复制回执摘要";
        dom["contact-copy-btn"].removeAttribute("data-copied");

        showToast("合作咨询单提交成功！回执号：" + receipt.inquiryId);
      })
      .catch(function (err) {
        var code = (err && err.code) || "UNKNOWN_ERROR";
        var message = (err && err.message) || "提交遇到异常，您的草稿已保留，请稍后重试。";
        if (code === "VALIDATION_ERROR" && err && err.field) {
          state.fieldErrors[err.field] = message;
          state.fieldErrors.generalCode = "VALIDATION_ERROR";
        } else {
          state.fieldErrors.general = message;
          state.fieldErrors.generalCode = code;
        }
        renderFormErrors();
      })
      .finally(function () {
        state.submitting = false;
        submitBtn.disabled = false;
        submitBtn.removeAttribute("aria-busy");
        submitBtn.textContent = state.fieldErrors.generalCode === "SERVICE_BUSY"
          ? "重新提交合作咨询单"
          : "提交合作咨询单";
      });
  }

  function copyReceiptSummary() {
    if (!state.lastReceipt || !state.lastReceipt.formattedSummary) return;
    var text = state.lastReceipt.formattedSummary;
    var copyBtn = dom["contact-copy-btn"];

    // 同步零延迟切换视觉确认态（<10ms 瞬时响应）
    copyBtn.textContent = "✓ 已复制回执摘要";
    copyBtn.setAttribute("data-copied", "true");
    announce("已将合作咨询回执摘要复制到剪贴板");

    if (copyFeedbackTimer) clearTimeout(copyFeedbackTimer);
    copyFeedbackTimer = setTimeout(function () {
      if (copyBtn) {
        copyBtn.textContent = "复制回执摘要";
        copyBtn.removeAttribute("data-copied");
      }
    }, 2200);

    // 双通道复制保障离线 file:// 兼容
    var fallbackCopy = function () {
      try {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "readonly");
        ta.style.position = "fixed";
        ta.style.left = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      } catch (_e) {}
    };

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).catch(fallbackCopy);
    } else {
      fallbackCopy();
    }
  }

  /* ==================== 全局事件委托与键盘无障碍闭环 ==================== */
  function bindEvents() {
    // 顶部品牌返回主页首屏
    dom["brand-home-btn"].addEventListener("click", function () {
      if (state.activeDetail) {
        closeDetailToHome();
      }
      window.scrollTo({ top: 0, behavior: "smooth" });
    });

    // 锚点导航（若处于详情页则先退回主页列表再定位锚点）
    document.addEventListener("click", function (e) {
      var navLink = e.target.closest("[data-nav-scroll]");
      if (navLink) {
        e.preventDefault();
        var targetId = navLink.getAttribute("data-nav-scroll");
        if (state.activeDetail) {
          closeDetailToHome();
        }
        var targetSec = document.getElementById(targetId);
        if (targetSec) {
          targetSec.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      }
    });

    // 主题切换与撤销重做按钮
    dom["theme-toggle-btn"].addEventListener("click", function () {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });
    dom["workbench-undo-btn"].addEventListener("click", undoWorkbench);
    dom["workbench-redo-btn"].addEventListener("click", redoWorkbench);

    // 搜索框实时检索（直连 AbortController 防竞态，不吞慢请求取消信号）
    dom["search-input"].addEventListener("input", function (e) {
      state.query = e.target.value || "";
      dom["search-clear-btn"].hidden = !state.query;
      persistSession();
      runCatalogQuery();
    });

    dom["search-clear-btn"].addEventListener("click", function () {
      state.query = "";
      dom["search-input"].value = "";
      dom["search-clear-btn"].hidden = true;
      dom["search-input"].focus();
      persistSession();
      runCatalogQuery();
    });

    dom["favorite-filter-btn"].addEventListener("click", function () {
      state.favoritesOnly = !state.favoritesOnly;
      persistSession();
      syncFavoriteFilterBtn();
      runCatalogQuery();
    });

    dom["category-filter"].addEventListener("click", function (e) {
      var btn = e.target.closest("[data-testid='category-option']");
      if (!btn) return;
      var cat = btn.getAttribute("data-category");
      if (!cat || cat === state.category) return;
      state.category = cat;
      persistSession();
      syncToolbarSelectionUI();
      runCatalogQuery();
    });

    dom["sort-control"].addEventListener("click", function (e) {
      var btn = e.target.closest("[data-sort]");
      if (!btn) return;
      var sortId = btn.getAttribute("data-sort");
      if (!sortId || sortId === state.sortBy) return;
      state.sortBy = sortId;
      persistSession();
      syncToolbarSelectionUI();
      runCatalogQuery();
    });

    dom["empty-reset-all-btn"].addEventListener("click", resetAllFilters);

    // 空状态建议热词与通用动作委托
    document.addEventListener("click", function (e) {
      var sugBtn = e.target.closest("[data-suggest-query]");
      if (sugBtn) {
        state.query = sugBtn.getAttribute("data-suggest-query") || "";
        state.category = "all";
        state.favoritesOnly = false;
        persistSession();
        syncToolbarSelectionUI();
        runCatalogQuery();
        return;
      }

      var resetSub = e.target.closest("[data-action='reset-project-filters']");
      if (resetSub) {
        resetAllFilters();
        return;
      }

      var backAction = e.target.closest("[data-action='back-to-list']");
      if (backAction) {
        closeDetailToHome();
        return;
      }

      var retryAction = e.target.closest("[data-action='retry-submit']");
      if (retryAction) {
        handleInquirySubmit();
        return;
      }

      var resolveBtn = e.target.closest("[data-resolve-week]");
      if (resolveBtn) {
        var targetWeek = resolveBtn.getAttribute("data-resolve-week");
        if (targetWeek) {
          updatePlanField(function (plan) { plan.startWeek = targetWeek; });
          showToast("已顺延至连续空闲档期：" + targetWeek);
        }
        return;
      }

      var rmCmp = e.target.closest("[data-remove-compare]");
      if (rmCmp) {
        var rmId = rmCmp.getAttribute("data-remove-compare");
        if (rmId) toggleCompare(rmId);
      }
    });

    // 项目卡片交互委托
    dom["project-list"].addEventListener("click", function (e) {
      var favBtn = e.target.closest("[data-testid='favorite-btn']");
      if (favBtn) {
        toggleFavorite(favBtn.getAttribute("data-project-id"));
        return;
      }
      var cmpBtn = e.target.closest("[data-testid='compare-toggle']");
      if (cmpBtn) {
        toggleCompare(cmpBtn.getAttribute("data-project-id"));
        return;
      }
      var openBtn = e.target.closest("[data-testid='project-open']");
      if (openBtn) {
        var pid = openBtn.getAttribute("data-project-id");
        openDetailView("project", pid, {
          triggerSelector: "[data-testid='project-card'][data-id='" + pid + "'] [data-testid='project-open']"
        });
      }
    });

    // 长文卡片交互委托
    dom["article-list"].addEventListener("click", function (e) {
      var openBtn = e.target.closest("[data-testid='article-open']");
      if (openBtn) {
        var aid = openBtn.getAttribute("data-article-id");
        openDetailView("article", aid, {
          triggerSelector: "[data-testid='article-card'][data-id='" + aid + "'] [data-testid='article-open']"
        });
      }
    });

    // 详情页返回、目录跳转、上下篇切换与收藏对比
    dom["detail-back-btn"].addEventListener("click", function () {
      closeDetailToHome();
    });

    dom["detail-topbar-extra"].addEventListener("click", function (e) {
      var dfav = e.target.closest("[data-detail-fav]");
      if (dfav) {
        toggleFavorite(dfav.getAttribute("data-detail-fav"));
        renderDetailTopbarExtra();
        return;
      }
      var dcmp = e.target.closest("[data-detail-cmp]");
      if (dcmp) {
        toggleCompare(dcmp.getAttribute("data-detail-cmp"));
      }
    });

    dom["article-toc-list"].addEventListener("click", function (e) {
      var tocBtn = e.target.closest("[data-toc-target]");
      if (!tocBtn) return;
      var secId = tocBtn.getAttribute("data-toc-target");
      var secEl = document.getElementById(secId);
      if (secEl) {
        secEl.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });

    dom["article-prev-btn"].addEventListener("click", function () {
      var prevId = dom["article-prev-btn"].getAttribute("data-adj-id");
      if (prevId) {
        setRouteHashSilently("article/" + prevId);
        openDetailView("article", prevId, { fromRouter: true });
      }
    });

    dom["article-next-btn"].addEventListener("click", function () {
      var nextId = dom["article-next-btn"].getAttribute("data-adj-id");
      if (nextId) {
        setRouteHashSilently("article/" + nextId);
        openDetailView("article", nextId, { fromRouter: true });
      }
    });

    // 对比状态栏与模态面板控制
    dom["compare-open-btn"].addEventListener("click", function (e) {
      openCompareModal(e.currentTarget);
    });
    dom["compare-clear-btn"].addEventListener("click", clearCompareAll);
    dom["compare-close-btn"].addEventListener("click", closeCompareModal);
    dom["compare-panel"].addEventListener("click", function (e) {
      if (e.target === dom["compare-panel"]) {
        closeCompareModal();
      }
    });
    dom["compare-apply-contact-btn"].addEventListener("click", function () {
      closeCompareModal();
      applyWorkbenchToContactForm();
    });

    // 排期规划台四组控件交互
    dom["est-modes-wrap"].addEventListener("click", function (e) {
      var btn = e.target.closest("[data-testid='est-type']");
      if (!btn) return;
      var mid = btn.getAttribute("data-mode-id");
      if (!mid || (state.plan && state.plan.modeId === mid)) return;
      updatePlanField(function (plan) { plan.modeId = mid; });
    });

    dom["est-addons-wrap"].addEventListener("click", function (e) {
      var btn = e.target.closest("[data-testid='est-addon']");
      if (!btn) return;
      var aid = btn.getAttribute("data-addon-id");
      if (!aid) return;
      updatePlanField(function (plan) {
        var idx = plan.addonIds.indexOf(aid);
        if (idx === -1) plan.addonIds.push(aid);
        else plan.addonIds.splice(idx, 1);
      });
    });

    dom["est-scale"].addEventListener("click", function (e) {
      var btn = e.target.closest("[data-scale]");
      if (!btn) return;
      var sid = btn.getAttribute("data-scale");
      if (!sid || (state.plan && state.plan.scaleId === sid)) return;
      updatePlanField(function (plan) { plan.scaleId = sid; });
    });

    dom["est-start-week"].addEventListener("click", function (e) {
      var btn = e.target.closest("[data-week]");
      if (!btn) return;
      var wid = btn.getAttribute("data-week");
      if (!wid || (state.plan && state.plan.startWeek === wid)) return;
      updatePlanField(function (plan) { plan.startWeek = wid; });
    });

    dom["est-reset-btn"].addEventListener("click", resetPlanToDefault);
    dom["est-apply-btn"].addEventListener("click", applyWorkbenchToContactForm);

    // 合作咨询表单草稿实时持久化与改对即时消错
    dom["contact-name-input"].addEventListener("input", function (e) {
      state.formDraft.name = e.target.value;
      persistState();
      revalidateSingleField("name");
    });

    dom["contact-email-input"].addEventListener("input", function (e) {
      state.formDraft.email = e.target.value;
      persistState();
      revalidateSingleField("email");
    });

    dom["contact-message-input"].addEventListener("input", function (e) {
      state.formDraft.message = e.target.value;
      persistState();
      updateMessageCounter();
      revalidateSingleField("message");
    });

    dom["inquiry-form"].addEventListener("submit", handleInquirySubmit);
    dom["contact-copy-btn"].addEventListener("click", copyReceiptSummary);

    // 键盘无障碍：模态弹窗 Esc/Tab 焦点环绕 + 工作台快捷键隔离（不劫持输入框原生 Ctrl+Z）
    document.addEventListener("keydown", function (e) {
      if (state.compareModalOpen) {
        if (e.key === "Escape") {
          e.preventDefault();
          closeCompareModal();
          return;
        }
        if (e.key === "Tab") {
          var focusables = dom["compare-dialog-box"].querySelectorAll(
            'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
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

      // 若焦点在文本输入控件中，100% 放行浏览器原生文本撤销/重做，绝不劫持
      var tgt = e.target;
      var tag = tgt && tgt.tagName ? tgt.tagName.toUpperCase() : "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (tgt && tgt.isContentEditable)) {
        return;
      }

      var isMod = e.ctrlKey || e.metaKey;
      if (isMod && !e.altKey) {
        var keyLower = (e.key || "").toLowerCase();
        if (keyLower === "z" && !e.shiftKey) {
          if (state.historyIndex > 0) {
            e.preventDefault();
            undoWorkbench();
          }
        } else if ((keyLower === "z" && e.shiftKey) || (keyLower === "y" && !e.shiftKey)) {
          if (state.historyIndex >= 0 && state.historyIndex < state.historyStack.length - 1) {
            e.preventDefault();
            redoWorkbench();
          }
        }
      }
    });

    // 浏览器前进/后退历史同步
    function handleRouteChange() {
      if (suppressHashHandler) return;
      var parsed = parseHashRoute();
      if (parsed) {
        openDetailView(parsed.type, parsed.id, { fromRouter: true });
      } else if (state.activeDetail) {
        closeDetailToHome({ fromRouter: true });
      }
    }
    window.addEventListener("popstate", handleRouteChange);
    window.addEventListener("hashchange", handleRouteChange);

    // 被动单帧节流滚动监听（零无限空转 rAF）
    window.addEventListener("scroll", function () {
      if (!state.activeDetail || state.activeDetail.type !== "article") return;
      if (scrollTicking) return;
      scrollTicking = true;
      window.requestAnimationFrame(function () {
        scrollTicking = false;
        updateReadingProgressAndToc();
      });
    }, { passive: true });
  }

  /* ==================== 启动入口 ==================== */
  function bootstrapApp() {
    cacheDom();
    applyTheme(state.theme);

    // 恢复本地未提交表单草稿
    dom["contact-name-input"].value = state.formDraft.name;
    dom["contact-email-input"].value = state.formDraft.email;
    dom["contact-message-input"].value = state.formDraft.message;
    updateMessageCounter();

    bindEvents();

    if (!window.LincheMockAPI) {
      dom["demo-notice-text"].textContent = "未能加载本地模拟后端服务 mock_backend.js，请检查文件完整性。";
      return;
    }

    window.LincheMockAPI.getBootstrap()
      .then(function (boot) {
        state.bootstrap = boot;
        normalizeStateWithBootstrap(boot);
        persistState();

        // 初始化撤销栈基线快照
        state.historyStack = [makeWorkbenchSnapshot()];
        state.historyIndex = 0;
        syncHistoryButtons();

        renderProfileAndToolbar(boot);
        renderPlannerControlsInitial(boot);

        // 并行触发目录检索与排期预算测算
        runCatalogQuery();
        runPlanEvaluation();

        // 若打开链接即带有详情路由，直接同步进入详情阅读并保留列表上下文
        var initialRoute = parseHashRoute();
        if (initialRoute) {
          openDetailView(initialRoute.type, initialRoute.id, { fromRouter: true });
        }
      })
      .catch(function (err) {
        dom["demo-notice-text"].textContent = "初始化模拟后端失败：" + (err && err.message ? err.message : "未知异常");
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrapApp);
  } else {
    bootstrapApp();
  }
})();

(function initLincheWorkbench() {
  "use strict";

  var STORAGE_KEY = "linche_workbench_v1";
  var MAX_COMPARE = 3;
  var MAX_HISTORY = 50;
  var PLAN_BLOCK_START = "【工作台意向方案】";
  var PLAN_BLOCK_END = "【/工作台意向方案】";
  var SERIES_COLORS = ["var(--series-1)", "var(--series-2)", "var(--series-3)"];
  var EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;

  var api = window.LincheMockAPI;
  if (!api) {
    return;
  }

  /* ========================================================================
   * 异步通道工具（独立 AbortController + 单调递增序号防慢请求倒灌）
   * ======================================================================== */
  function createAsyncChannel() {
    var seq = 0;
    var controller = null;
    return {
      run: function (taskFn) {
        if (controller) {
          try {
            controller.abort();
          } catch (_e) {}
        }
        controller = typeof AbortController !== "undefined" ? new AbortController() : null;
        var currentSeq = ++seq;
        var signal = controller ? controller.signal : undefined;
        return Promise.resolve()
          .then(function () {
            return taskFn(signal);
          })
          .then(function (data) {
            return { stale: currentSeq !== seq, data: data };
          })
          .catch(function (err) {
            var isAbort = err && (err.name === "AbortError" || err.code === "ABORTED");
            if (isAbort || currentSeq !== seq) {
              return { stale: true, aborted: true };
            }
            throw err;
          });
      },
      abort: function () {
        seq += 1;
        if (controller) {
          try {
            controller.abort();
          } catch (_e) {}
          controller = null;
        }
      }
    };
  }

  var catalogChannel = createAsyncChannel();
  var detailChannel = createAsyncChannel();
  var planChannel = createAsyncChannel();

  /* ========================================================================
   * 状态与持久化
   * ======================================================================== */
  function loadPersisted() {
    try {
      var raw = window.localStorage.getItem(STORAGE_KEY);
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
    projectDirectory: {},
    catalog: {
      query: "",
      category: "all",
      sortBy: "featured",
      favoritesOnly: false,
      projects: [],
      articles: [],
      loading: false,
      initialized: false
    },
    favorites: Array.isArray(persisted.favorites) ? persisted.favorites.slice() : [],
    compareIds: Array.isArray(persisted.compareIds) ? persisted.compareIds.slice(0, MAX_COMPARE) : [],
    compareModalOpen: false,
    compareTriggerEl: null,
    plan: persisted.plan && typeof persisted.plan === "object"
      ? {
          modeId: persisted.plan.modeId || "diag",
          addonIds: Array.isArray(persisted.plan.addonIds) ? persisted.plan.addonIds.slice() : [],
          scaleId: persisted.plan.scaleId || "standard",
          startWeek: persisted.plan.startWeek || "2026-W49"
        }
      : {
          modeId: "diag",
          addonIds: [],
          scaleId: "standard",
          startWeek: "2026-W49"
        },
    planResult: null,
    planLoading: false,
    history: {
      stack: [],
      index: -1
    },
    route: {
      view: "home",
      type: null,
      id: null
    },
    detail: {
      type: null,
      item: null,
      loading: false,
      error: null
    },
    lastListContext: null,
    contactDraft: persisted.contactDraft && typeof persisted.contactDraft === "object"
      ? {
          name: typeof persisted.contactDraft.name === "string" ? persisted.contactDraft.name : "",
          email: typeof persisted.contactDraft.email === "string" ? persisted.contactDraft.email : "",
          message: typeof persisted.contactDraft.message === "string" ? persisted.contactDraft.message : ""
        }
      : { name: "", email: "", message: "" },
    contactError: null,
    fieldErrors: { name: "", email: "", message: "" },
    isSubmitting: false,
    lastReceipt: null
  };

  function persistState() {
    try {
      window.localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          theme: state.theme,
          favorites: state.favorites,
          compareIds: state.compareIds,
          plan: state.plan,
          contactDraft: state.contactDraft
        })
      );
    } catch (_e) {}
  }

  function clonePlan(p) {
    return {
      modeId: p.modeId,
      addonIds: Array.isArray(p.addonIds) ? p.addonIds.slice().sort() : [],
      scaleId: p.scaleId,
      startWeek: p.startWeek
    };
  }

  function makeWorkbenchSnapshot() {
    return {
      compareIds: state.compareIds.slice(),
      plan: clonePlan(state.plan)
    };
  }

  function snapshotsEqual(a, b) {
    if (!a || !b) return false;
    return JSON.stringify(a) === JSON.stringify(b);
  }

  function pushWorkbenchHistory() {
    var snap = makeWorkbenchSnapshot();
    var current = state.history.stack[state.history.index];
    if (snapshotsEqual(current, snap)) {
      updateHistoryButtons();
      return;
    }
    if (state.history.index < state.history.stack.length - 1) {
      state.history.stack = state.history.stack.slice(0, state.history.index + 1);
    }
    state.history.stack.push(snap);
    if (state.history.stack.length > MAX_HISTORY) {
      state.history.stack.shift();
    }
    state.history.index = state.history.stack.length - 1;
    updateHistoryButtons();
  }

  function applyWorkbenchSnapshot(snap) {
    if (!snap) return;
    state.compareIds = snap.compareIds.slice(0, MAX_COMPARE);
    state.plan = clonePlan(snap.plan);
    persistState();
    renderProjects();
    renderCompareBar();
    if (state.compareModalOpen) {
      if (state.compareIds.length === 0) {
        closeCompareModal();
      } else {
        renderCompareModal();
      }
    }
    renderPlannerControls();
    evaluateCurrentPlan();
    renderAttachedContext();
    updateHistoryButtons();
  }

  function undoWorkbench() {
    if (state.history.index <= 0) return;
    state.history.index -= 1;
    applyWorkbenchSnapshot(state.history.stack[state.history.index]);
    showToast("已撤销上一步工作台操作");
  }

  function redoWorkbench() {
    if (state.history.index >= state.history.stack.length - 1) return;
    state.history.index += 1;
    applyWorkbenchSnapshot(state.history.stack[state.history.index]);
    showToast("已重做工作台操作");
  }

  /* ========================================================================
   * DOM 缓存与辅助工具
   * ======================================================================== */
  function qs(sel, root) {
    return (root || document).querySelector(sel);
  }

  function qsa(sel, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(sel));
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  var dom = {
    html: document.documentElement,
    body: document.body,
    topbar: qs("#topbar"),
    brandHomeLink: qs("#brand-home-link"),
    brandName: qs("#brand-name"),
    undoBtn: qs("[data-testid='workbench-undo']"),
    redoBtn: qs("[data-testid='workbench-redo']"),
    themeBtn: qs("[data-testid='theme-toggle']"),
    themeIcon: qs("#theme-icon"),
    themeLabel: qs("#theme-label"),
    readingProgress: qs("#reading-progress"),
    readingProgressFill: qs("#reading-progress-fill"),

    homeView: qs("#home-view"),
    heroLocation: qs("#hero-location"),
    heroTitle: qs("#hero-title"),
    heroTagline: qs("#hero-tagline"),
    heroBio: qs("#hero-bio"),
    heroStudio: qs("#hero-studio"),
    heroMetrics: qs("#hero-metrics"),
    heroEmail: qs("#hero-email"),
    demoNoticeText: qs("#demo-notice-text"),

    searchInput: qs("[data-testid='search-input']"),
    searchClearBtn: qs("#search-clear-btn"),
    catalogStatus: qs("#catalog-status"),
    categoryFilter: qs("[data-testid='category-filter']"),
    favoriteFilter: qs("[data-testid='favorite-filter']"),
    favoriteCount: qs("#favorite-count"),
    sortControl: qs("[data-testid='sort-control']"),
    emptyState: qs("[data-testid='empty-state']"),
    emptyStateDesc: qs("#empty-state-desc"),
    emptyResetBtn: qs("#empty-reset-btn"),
    emptySuggestChips: qs("#empty-suggest-chips"),

    projectsSection: qs("#section-projects"),
    projectsCountLabel: qs("#projects-count-label"),
    projectInlineEmpty: qs("#project-inline-empty"),
    projectInlineEmptyText: qs("#project-inline-empty-text"),
    projectInlineReset: qs("#project-inline-reset"),
    projectList: qs("[data-testid='project-list']"),

    articlesSection: qs("#section-articles"),
    articlesCountLabel: qs("#articles-count-label"),
    articleInlineEmpty: qs("#article-inline-empty"),
    articleList: qs("[data-testid='article-list']"),

    estModes: qs("#est-modes-container"),
    estAddons: qs("#est-addons-container"),
    estScale: qs("[data-testid='est-scale']"),
    estStartWeek: qs("[data-testid='est-start-week']"),
    estCalendarStrip: qs("#est-calendar-strip"),
    estSyncBadge: qs("#est-sync-badge"),
    estBudgetText: qs("#est-budget-text"),
    estWeeksText: qs("#est-weeks-text"),
    estWindowRow: qs("#est-window-row"),
    estTagsRow: qs("#est-tags-row"),
    estConflictBox: qs("#est-conflict-box"),
    estConflictMsg: qs("#est-conflict-msg"),
    estConflictActions: qs("#est-conflict-actions"),
    estOkBox: qs("#est-ok-box"),
    estOkMsg: qs("#est-ok-msg"),
    estMilestones: qs("[data-testid='est-milestones']"),
    estResetBtn: qs("[data-testid='est-reset']"),
    estApplyBtn: qs("[data-testid='est-apply-to-contact']"),

    contactAttachedBody: qs("#contact-attached-body"),
    contactSyncPlanBtn: qs("#contact-sync-plan-btn"),
    contactForm: qs("#contact-form"),
    contactName: qs("[data-testid='contact-name']"),
    contactEmail: qs("[data-testid='contact-email']"),
    contactMessage: qs("[data-testid='contact-message']"),
    contactCharCounter: qs("#contact-char-counter"),
    hintName: qs("#hint-name"),
    hintEmail: qs("#hint-email"),
    hintMessage: qs("#hint-message"),
    contactError: qs("[data-testid='contact-error']"),
    contactSubmit: qs("[data-testid='contact-submit']"),
    draftStatus: qs("#draft-status"),
    contactReceipt: qs("[data-testid='contact-receipt']"),
    receiptId: qs("#receipt-id"),
    receiptMeta: qs("#receipt-meta"),
    receiptSummary: qs("#receipt-summary"),
    contactCopyBtn: qs("[data-testid='contact-copy']"),
    copyFeedback: qs("#copy-feedback"),
    contactDemoEmail: qs("#contact-demo-email"),
    contactDemoEmailNote: qs("#contact-demo-email-note"),

    detailView: qs("[data-testid='detail-view']"),
    detailBack: qs("[data-testid='detail-back']"),
    detailLoadingPill: qs("#detail-loading-pill"),
    detailCopyLink: qs("#detail-copy-link"),
    detailMetaRow: qs("#detail-meta-row"),
    detailTitle: qs("[data-testid='detail-title']"),
    detailSummary: qs("#detail-summary"),
    detailTags: qs("#detail-tags"),
    detailBody: qs("[data-testid='detail-body']"),
    articlePager: qs("#article-pager"),
    articlePrev: qs("[data-testid='article-prev']"),
    articlePrevTitle: qs("#article-prev-title"),
    articleNext: qs("[data-testid='article-next']"),
    articleNextTitle: qs("#article-next-title"),
    articleTocCard: qs("#article-toc-card"),
    articleToc: qs("[data-testid='article-toc']"),
    tocProgressText: qs("#toc-progress-text"),
    projectAsideCard: qs("#project-aside-card"),

    compareBar: qs("[data-testid='compare-bar']"),
    compareCountBadge: qs("#compare-count-badge"),
    compareChips: qs("#compare-chips"),
    compareOpenBtn: qs("[data-testid='compare-open']"),
    compareClearBtn: qs("[data-testid='compare-clear']"),
    comparePanel: qs("[data-testid='compare-panel']"),
    compareDialog: qs("#compare-modal-dialog"),
    compareCloseBtn: qs("[data-testid='compare-close']"),
    compareApplyBtn: qs("#compare-apply-btn"),
    compareLegend: qs("#compare-legend"),
    compareChart: qs("[data-testid='compare-chart']"),
    compareTable: qs("#compare-table"),

    toast: qs("#app-toast")
  };

  var toastTimer = null;
  function hideToast() {
    if (toastTimer) {
      clearTimeout(toastTimer);
      toastTimer = null;
    }
    if (dom.toast) dom.toast.hidden = true;
  }

  function showToast(msg) {
    if (!dom.toast) return;
    dom.toast.textContent = msg;
    dom.toast.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      dom.toast.hidden = true;
      toastTimer = null;
    }, 2000);
  }

  function copyTextSyncFallback(text) {
    var copied = false;
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      try {
        navigator.clipboard.writeText(text).catch(function () {});
        copied = true;
      } catch (_e) {}
    }
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.top = "-9999px";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
      copied = true;
    } catch (_e) {}
    return copied;
  }

  /* ========================================================================
   * 主题与历史按钮状态
   * ======================================================================== */
  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    dom.html.setAttribute("data-theme", state.theme);
    var isDark = state.theme === "dark";
    dom.themeIcon.textContent = isDark ? "☀" : "☾";
    dom.themeLabel.textContent = isDark ? "浅色" : "深色";
    dom.themeBtn.setAttribute("aria-label", isDark ? "切换至浅色主题" : "切换至深色主题");
    dom.themeBtn.setAttribute("aria-pressed", String(isDark));
    persistState();
  }

  function updateHistoryButtons() {
    dom.undoBtn.disabled = state.history.index <= 0;
    dom.redoBtn.disabled = state.history.index >= state.history.stack.length - 1;
  }

  /* ========================================================================
   * 首屏档案与字典渲染
   * ======================================================================== */
  function renderBootstrapMeta() {
    var b = state.bootstrap;
    if (!b) return;
    var p = b.profile;

    dom.brandName.textContent = p.name;
    dom.heroLocation.textContent = p.location;
    dom.heroTitle.textContent = p.name + " · " + p.title;
    dom.heroTagline.textContent = p.tagline;
    dom.heroBio.textContent = p.bio;
    dom.heroStudio.textContent = p.studio;
    dom.heroEmail.textContent = p.contactEmail + " · " + p.contactEmailNote;
    dom.demoNoticeText.textContent = p.demoNotice + " 演示邮箱：" + p.contactEmail + " · " + p.contactEmailNote;
    dom.contactDemoEmail.textContent = p.contactEmail;
    dom.contactDemoEmailNote.textContent = p.contactEmailNote;

    dom.heroMetrics.innerHTML = p.metrics
      .map(function (m) {
        return (
          '<div class="hero-metric-item">' +
          "<dt>" + escapeHtml(m.label) + "</dt>" +
          "<dd>" + escapeHtml(m.value) + "</dd>" +
          "</div>"
        );
      })
      .join("");

    // 渲染分类选项
    dom.categoryFilter.innerHTML = b.categories
      .map(function (cat) {
        var active = state.catalog.category === cat.id;
        return (
          '<button type="button" class="filter-chip" data-testid="category-option"' +
          ' data-category="' + escapeHtml(cat.id) + '"' +
          ' aria-pressed="' + String(active) + '"' +
          ' data-active="' + String(active) + '">' +
          escapeHtml(cat.label) +
          "</button>"
        );
      })
      .join("");

    // 渲染排序选项（确保初始值与后端字典完全同步）
    dom.sortControl.innerHTML = b.sortOptions
      .map(function (opt) {
        return '<option value="' + escapeHtml(opt.id) + '">' + escapeHtml(opt.label) + "</option>";
      })
      .join("");
    var validSort = b.sortOptions.some(function (o) { return o.id === state.catalog.sortBy; });
    if (!validSort && b.sortOptions.length > 0) {
      state.catalog.sortBy = b.sortOptions[0].id;
    }
    dom.sortControl.value = state.catalog.sortBy;

    // 校验本地持久化的 plan 参数是否在后端合法字典中
    sanitizePlanAgainstCatalog();
    renderPlannerControls();
    updateFavoriteFilterUi();
  }

  function sanitizePlanAgainstCatalog() {
    var cat = state.bootstrap && state.bootstrap.plannerCatalog;
    var def = state.bootstrap && state.bootstrap.defaultPlan;
    if (!cat || !def) return;

    if (!cat.modes.some(function (m) { return m.id === state.plan.modeId; })) {
      state.plan.modeId = def.modeId;
    }
    var validAddons = {};
    cat.addons.forEach(function (a) { validAddons[a.id] = true; });
    state.plan.addonIds = state.plan.addonIds.filter(function (id) { return validAddons[id]; });

    if (!cat.scales.some(function (s) { return s.id === state.plan.scaleId; })) {
      state.plan.scaleId = def.scaleId;
    }
    var startWeeks = cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; });
    if (!startWeeks.some(function (w) { return w.week === state.plan.startWeek; })) {
      state.plan.startWeek = def.startWeek;
    }
  }

  /* ========================================================================
   * 检索、筛选与目录渲染（无闪屏 Stale-While-Revalidate + 序号/Abort 防倒灌）
   * ======================================================================== */
  function updateCategoryButtonsUi() {
    qsa("[data-testid='category-option']", dom.categoryFilter).forEach(function (btn) {
      var active = btn.getAttribute("data-category") === state.catalog.category;
      btn.setAttribute("aria-pressed", String(active));
      btn.setAttribute("data-active", String(active));
    });
  }

  function updateFavoriteFilterUi() {
    var active = state.catalog.favoritesOnly;
    dom.favoriteFilter.setAttribute("aria-pressed", String(active));
    dom.favoriteFilter.setAttribute("data-active", String(active));
    dom.favoriteCount.textContent = String(state.favorites.length);
  }

  function queryCatalogNow() {
    state.catalog.loading = true;
    dom.catalogStatus.textContent = "正在检索匹配结果…";
    dom.catalogStatus.classList.add("is-loading");
    dom.projectList.setAttribute("aria-busy", "true");
    dom.articleList.setAttribute("aria-busy", "true");

    var params = {
      query: state.catalog.query,
      category: state.catalog.category,
      sortBy: state.catalog.sortBy,
      favoritesOnly: state.catalog.favoritesOnly,
      favoriteIds: state.favorites.slice()
    };

    return catalogChannel
      .run(function (signal) {
        return api.queryCatalog(params, { signal: signal });
      })
      .then(function (outcome) {
        if (outcome.stale) return;
        var res = outcome.data;
        state.catalog.loading = false;
        state.catalog.initialized = true;
        state.catalog.projects = res.projects || [];
        state.catalog.articles = res.articles || [];

        state.catalog.projects.forEach(function (p) {
          state.projectDirectory[p.id] = p;
        });

        dom.projectList.removeAttribute("aria-busy");
        dom.articleList.removeAttribute("aria-busy");
        dom.catalogStatus.classList.remove("is-loading");
        dom.catalogStatus.textContent =
          "匹配 " + state.catalog.projects.length + " 份方案 · " + state.catalog.articles.length + " 篇手记";

        renderCatalogLists();
        renderCompareBar();
        renderAttachedContext();
      })
      .catch(function (err) {
        state.catalog.loading = false;
        dom.projectList.removeAttribute("aria-busy");
        dom.articleList.removeAttribute("aria-busy");
        dom.catalogStatus.classList.remove("is-loading");
        dom.catalogStatus.textContent = "检索失败：" + (err && err.message ? err.message : "请稍后重试");
      });
  }

  function renderCatalogLists() {
    var pLen = state.catalog.projects.length;
    var aLen = state.catalog.articles.length;
    var totalEmpty = pLen === 0 && aLen === 0;

    if (totalEmpty) {
      dom.emptyState.hidden = false;
      var parts = [];
      if (state.catalog.query.trim()) {
        parts.push("关键词“" + state.catalog.query.trim() + "”");
      }
      if (state.catalog.category !== "all") {
        var catObj = state.bootstrap && state.bootstrap.categories.find(function (c) { return c.id === state.catalog.category; });
        parts.push("方向“" + (catObj ? catObj.label : state.catalog.category) + "”");
      }
      if (state.catalog.favoritesOnly) {
        parts.push("仅看已收藏");
      }
      dom.emptyStateDesc.textContent =
        (parts.length ? "在「" + parts.join(" + ") + "」条件下暂无匹配项。" : "暂无匹配项。") +
        "您可以一键恢复全部列表，或点击下方常用技术词快速检索。";
    } else {
      dom.emptyState.hidden = true;
    }

    renderProjects(totalEmpty);
    renderArticles(totalEmpty);
  }

  function renderProjects(hideInlineEmpty) {
    var items = state.catalog.projects;
    dom.projectsCountLabel.textContent = "共 " + items.length + " 份代表方案";

    if (items.length === 0) {
      dom.projectList.innerHTML = "";
      if (!hideInlineEmpty) {
        dom.projectInlineEmpty.hidden = false;
        dom.projectInlineEmptyText.textContent = state.catalog.favoritesOnly
          ? "当前收藏夹下暂无匹配项目，可取消“只看已收藏”或在方案卡片点亮星标。"
          : "当前筛选与搜索条件下暂无匹配的项目方案。";
      } else {
        dom.projectInlineEmpty.hidden = true;
      }
      return;
    }

    dom.projectInlineEmpty.hidden = true;
    dom.projectList.innerHTML = items
      .map(function (p) {
        var isFav = state.favorites.indexOf(p.id) !== -1;
        var isCmp = state.compareIds.indexOf(p.id) !== -1;
        var metricsHtml = (p.metricList || [])
          .map(function (m) {
            return (
              '<div class="mini-metric">' +
              '<div class="mini-metric-top">' +
              "<span>" + escapeHtml(m.axis) + "</span>" +
              '<span class="mini-metric-score">' + escapeHtml(m.score) + "</span>" +
              "</div>" +
              '<div class="mini-bar-track"><div class="mini-bar-fill" style="width:' + Math.min(100, Math.max(0, Number(m.score) || 0)) + '%"></div></div>' +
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
          '<article class="project-card' + (isCmp ? " is-compared" : "") + '" data-testid="project-card" data-id="' + escapeHtml(p.id) + '">' +
          '<div class="card-meta">' +
          '<div class="card-meta-left">' +
          '<span class="cat-badge">' + escapeHtml(p.categoryLabel) + "</span>" +
          '<span class="mono-meta">' + escapeHtml(p.date) + "</span>" +
          '<span class="mono-meta">· ' + escapeHtml(p.durationHint) + "</span>" +
          "</div>" +
          '<span class="mono-meta">复杂度 ' + escapeHtml(p.depthScore) + "</span>" +
          "</div>" +
          '<h3 class="card-title">' +
          '<button type="button" class="card-title-btn" data-testid="project-open" data-id="' + escapeHtml(p.id) + '">' +
          escapeHtml(p.title) +
          "</button>" +
          "</h3>" +
          '<p class="card-summary">' + escapeHtml(p.summary) + "</p>" +
          '<p class="card-scenario"><strong>适用团队：</strong>' + escapeHtml(p.scenario) + "</p>" +
          '<div class="mini-metrics">' + metricsHtml + "</div>" +
          '<div class="tag-list">' + tagsHtml + "</div>" +
          '<div class="card-footer">' +
          '<div class="card-actions">' +
          '<button type="button" class="action-toggle fav-active" data-testid="favorite-btn" data-id="' + escapeHtml(p.id) + '"' +
          ' aria-pressed="' + String(isFav) + '" data-favorited="' + String(isFav) + '">' +
          '<span aria-hidden="true">' + (isFav ? "★" : "☆") + "</span>" +
          "<span>" + (isFav ? "已收藏" : "收藏") + "</span>" +
          "</button>" +
          '<button type="button" class="action-toggle" data-testid="compare-toggle" data-id="' + escapeHtml(p.id) + '"' +
          ' aria-pressed="' + String(isCmp) + '" data-compared="' + String(isCmp) + '">' +
          '<span aria-hidden="true">' + (isCmp ? "✓" : "+") + "</span>" +
          "<span>" + (isCmp ? "已加入对比" : "加入对比") + "</span>" +
          "</button>" +
          "</div>" +
          '<button type="button" class="link-btn" data-action="open-project-detail" data-id="' + escapeHtml(p.id) + '">方案详情 →</button>' +
          "</div>" +
          "</article>"
        );
      })
      .join("");
  }

  function renderArticles(hideInlineEmpty) {
    var items = state.catalog.articles;
    dom.articlesCountLabel.textContent = "共 " + items.length + " 篇实测手记";

    if (items.length === 0) {
      dom.articleList.innerHTML = "";
      dom.articleInlineEmpty.hidden = Boolean(hideInlineEmpty);
      return;
    }

    dom.articleInlineEmpty.hidden = true;
    dom.articleList.innerHTML = items
      .map(function (a) {
        var tagsHtml = (a.tags || [])
          .map(function (t) {
            return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
          })
          .join("");

        return (
          '<article class="article-card" data-testid="article-card" data-id="' + escapeHtml(a.id) + '">' +
          '<div class="card-meta">' +
          '<div class="card-meta-left">' +
          '<span class="cat-badge">' + escapeHtml(a.category) + "</span>" +
          '<span class="mono-meta">' + escapeHtml(a.date) + "</span>" +
          "</div>" +
          '<span class="mono-meta">约 ' + escapeHtml(a.readingMinutes) + " 分钟 · " + escapeHtml(a.tocCount) + " 节</span>" +
          "</div>" +
          '<h3 class="card-title">' +
          '<button type="button" class="card-title-btn" data-testid="article-open" data-id="' + escapeHtml(a.id) + '">' +
          escapeHtml(a.title) +
          "</button>" +
          "</h3>" +
          '<p class="card-summary">' + escapeHtml(a.summary) + "</p>" +
          '<div class="tag-list">' + tagsHtml + "</div>" +
          '<div class="card-footer">' +
          '<span class="meta-label">支持目录定位与直达链接分享</span>' +
          '<button type="button" class="link-btn" data-action="open-article-detail" data-id="' + escapeHtml(a.id) + '">沉浸阅读 →</button>' +
          "</div>" +
          "</article>"
        );
      })
      .join("");
  }

  function resetCatalogFilters() {
    state.catalog.query = "";
    state.catalog.category = "all";
    state.catalog.favoritesOnly = false;
    dom.searchInput.value = "";
    dom.searchClearBtn.hidden = true;
    updateCategoryButtonsUi();
    updateFavoriteFilterUi();
    queryCatalogNow();
  }

  /* ========================================================================
   * 收藏与横向对比（含原生 <svg> 雷达图与模态焦点闭环）
   * ======================================================================== */
  function toggleFavorite(id) {
    var idx = state.favorites.indexOf(id);
    if (idx === -1) {
      state.favorites.push(id);
    } else {
      state.favorites.splice(idx, 1);
    }
    persistState();
    updateFavoriteFilterUi();
    if (state.catalog.favoritesOnly) {
      queryCatalogNow();
    } else {
      renderProjects();
    }
    if (state.route.view === "detail" && state.detail.type === "project" && state.detail.item && state.detail.item.id === id) {
      renderProjectAside(state.detail.item);
    }
  }

  function toggleCompare(id) {
    var idx = state.compareIds.indexOf(id);
    if (idx !== -1) {
      state.compareIds.splice(idx, 1);
    } else {
      if (state.compareIds.length >= MAX_COMPARE) {
        showToast("最多同时对比 " + MAX_COMPARE + " 份代表方案，请先移出 1 份");
        return;
      }
      state.compareIds.push(id);
    }
    persistState();
    pushWorkbenchHistory();
    renderProjects();
    renderCompareBar();
    renderAttachedContext();
    if (state.compareModalOpen) {
      if (state.compareIds.length === 0) {
        closeCompareModal();
      } else {
        renderCompareModal();
      }
    }
    if (state.route.view === "detail" && state.detail.type === "project" && state.detail.item && state.detail.item.id === id) {
      renderProjectAside(state.detail.item);
    }
  }

  function clearCompare() {
    if (state.compareIds.length === 0) return;
    state.compareIds = [];
    persistState();
    pushWorkbenchHistory();
    renderProjects();
    renderCompareBar();
    renderAttachedContext();
    if (state.compareModalOpen) {
      closeCompareModal();
    }
  }

  function getComparedProjects() {
    return state.compareIds
      .map(function (id) {
        return state.projectDirectory[id];
      })
      .filter(Boolean);
  }

  function renderCompareBar() {
    var selected = getComparedProjects();
    var hasItems = state.compareIds.length > 0;
    dom.compareBar.hidden = !hasItems;
    dom.body.classList.toggle("has-compare-bar", hasItems);

    if (!hasItems) return;

    dom.compareCountBadge.textContent = "已选 " + state.compareIds.length + " / " + MAX_COMPARE;
    dom.compareChips.innerHTML = selected
      .map(function (p) {
        return (
          '<span class="compare-chip">' +
          '<span class="compare-chip-text">' + escapeHtml(p.title) + "</span>" +
          '<button type="button" class="compare-chip-remove" data-remove-compare="' + escapeHtml(p.id) + '" aria-label="从对比篮移出 ' + escapeHtml(p.title) + '">×</button>' +
          "</span>"
        );
      })
      .join("");
  }

  function renderCompareSvg(projects) {
    var svg = dom.compareChart;
    if (!svg) return;
    if (!projects || projects.length === 0) {
      svg.innerHTML = "";
      return;
    }

    var axes = projects[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var cx = 300;
    var cy = 172;
    var R = 108;
    var levels = [25, 50, 75, 100];

    function polarPoint(axisIdx, val) {
      var angle = -Math.PI / 2 + (axisIdx * 2 * Math.PI) / axes.length;
      var ratio = Math.max(0, Math.min(100, Number(val) || 0)) / 100;
      return {
        x: cx + R * ratio * Math.cos(angle),
        y: cy + R * ratio * Math.sin(angle)
      };
    }

    var parts = [];

    // 同心网格多边形
    levels.forEach(function (lv) {
      var pts = axes
        .map(function (_ax, idx) {
          var pt = polarPoint(idx, lv);
          return pt.x.toFixed(1) + "," + pt.y.toFixed(1);
        })
        .join(" ");
      parts.push(
        '<polygon points="' + pts + '" fill="none" stroke="var(--svg-grid)" stroke-width="' + (lv === 100 ? "1.4" : "1") + '"' +
        (lv < 100 ? ' stroke-dasharray="3 3"' : "") + " />"
      );
      var tickPt = polarPoint(0, lv);
      parts.push(
        '<text x="' + (tickPt.x + 6).toFixed(1) + '" y="' + (tickPt.y + 4).toFixed(1) +
        '" fill="var(--svg-score)" font-size="10" font-family="var(--font-mono)">' + lv + "</text>"
      );
    });

    // 坐标轴线与外侧文字标签（四向留白充分，绝不重叠）
    var labelSpecs = [
      { x: cx, y: 32, sy: 48, anchor: "middle" },
      { x: cx + R + 18, y: cy - 2, sy: cy + 16, anchor: "start" },
      { x: cx, y: cy + R + 28, sy: cy + R + 44, anchor: "middle" },
      { x: cx - R - 18, y: cy - 2, sy: cy + 16, anchor: "end" }
    ];

    axes.forEach(function (ax, idx) {
      var outer = polarPoint(idx, 100);
      parts.push(
        '<line x1="' + cx + '" y1="' + cy + '" x2="' + outer.x.toFixed(1) + '" y2="' + outer.y.toFixed(1) +
        '" stroke="var(--svg-axis)" stroke-width="1" />'
      );

      var spec = labelSpecs[idx] || { x: outer.x, y: outer.y, sy: outer.y + 16, anchor: "middle" };
      parts.push(
        '<text x="' + spec.x + '" y="' + spec.y + '" text-anchor="' + spec.anchor +
        '" fill="var(--svg-label)" font-size="13" font-weight="700">' + escapeHtml(ax) + "</text>"
      );

      var scoreSummary = projects
        .map(function (p) {
          return String((p.metrics && p.metrics[ax]) != null ? p.metrics[ax] : "-");
        })
        .join(" / ");
      parts.push(
        '<text x="' + spec.x + '" y="' + spec.sy + '" text-anchor="' + spec.anchor +
        '" fill="var(--svg-score)" font-size="11" font-family="var(--font-mono)">' + escapeHtml(scoreSummary) + "</text>"
      );
    });

    // 各项目多边形与顶点
    projects.forEach(function (p, pIdx) {
      var color = SERIES_COLORS[pIdx % SERIES_COLORS.length];
      var coords = axes.map(function (ax, aIdx) {
        return polarPoint(aIdx, p.metrics ? p.metrics[ax] : 0);
      });
      var polyPoints = coords
        .map(function (pt) {
          return pt.x.toFixed(1) + "," + pt.y.toFixed(1);
        })
        .join(" ");

      parts.push(
        '<polygon points="' + polyPoints + '" fill="' + color + '" fill-opacity="0.16" stroke="' + color + '" stroke-width="2.4" stroke-linejoin="round">' +
        "<title>" + escapeHtml(p.title) + "</title>" +
        "</polygon>"
      );

      coords.forEach(function (pt, aIdx) {
        var score = p.metrics ? p.metrics[axes[aIdx]] : 0;
        parts.push(
          '<circle cx="' + pt.x.toFixed(1) + '" cy="' + pt.y.toFixed(1) + '" r="4.5" fill="' + color + '" stroke="var(--surface)" stroke-width="1.8">' +
          "<title>" + escapeHtml(p.title + " · " + axes[aIdx] + "：" + score) + "</title>" +
          "</circle>"
        );
      });
    });

    svg.innerHTML = parts.join("");
  }

  function renderCompareModal() {
    var projects = getComparedProjects();
    if (projects.length === 0) return;

    dom.compareLegend.innerHTML = projects
      .map(function (p, idx) {
        var color = SERIES_COLORS[idx % SERIES_COLORS.length];
        return (
          '<span class="legend-pill">' +
          '<span class="legend-swatch" style="background:' + color + '"></span>' +
          "<span>" + escapeHtml(p.title) + "</span>" +
          "</span>"
        );
      })
      .join("");

    renderCompareSvg(projects);

    var axes = projects[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var headCols = projects
      .map(function (p, idx) {
        var color = SERIES_COLORS[idx % SERIES_COLORS.length];
        return (
          "<th>" +
          '<div style="display:flex;align-items:center;gap:6px;margin-bottom:4px;">' +
          '<span class="legend-swatch" style="background:' + color + '"></span>' +
          "<span>" + escapeHtml(p.title) + "</span>" +
          "</div>" +
          '<div style="display:flex;gap:10px;font-weight:500;font-size:0.76rem;">' +
          '<button type="button" class="link-btn" data-compare-open-detail="' + escapeHtml(p.id) + '">查看详情</button>' +
          '<button type="button" class="link-btn" data-remove-compare="' + escapeHtml(p.id) + '">移出对比</button>' +
          "</div>" +
          "</th>"
        );
      })
      .join("");

    var axisRows = axes
      .map(function (ax) {
        var maxScore = Math.max.apply(
          null,
          projects.map(function (p) {
            return Number((p.metrics && p.metrics[ax]) || 0);
          })
        );
        var cells = projects
          .map(function (p, idx) {
            var val = Number((p.metrics && p.metrics[ax]) || 0);
            var isBest = projects.length > 1 && val === maxScore;
            var color = SERIES_COLORS[idx % SERIES_COLORS.length];
            return (
              "<td>" +
              '<div class="compare-score-cell">' +
              '<span class="compare-score-num' + (isBest ? " is-best" : "") + '">' + val + "</span>" +
              '<div class="compare-score-bar"><div class="compare-score-fill" style="width:' + val + "%;background:" + color + '"></div></div>' +
              "</div>" +
              "</td>"
            );
          })
          .join("");
        return "<tr><th>" + escapeHtml(ax) + "</th>" + cells + "</tr>";
      })
      .join("");

    function makeTextRow(label, getter) {
      var cells = projects
        .map(function (p) {
          return "<td>" + getter(p) + "</td>";
        })
        .join("");
      return "<tr><th>" + escapeHtml(label) + "</th>" + cells + "</tr>";
    }

    dom.compareTable.innerHTML =
      "<thead><tr><th>对比维度</th>" + headCols + "</tr></thead>" +
      "<tbody>" +
      makeTextRow("业务方向", function (p) { return '<span class="cat-badge">' + escapeHtml(p.categoryLabel) + "</span>"; }) +
      makeTextRow("参考周期", function (p) { return '<span class="mono-meta">' + escapeHtml(p.durationHint) + "</span>"; }) +
      makeTextRow("工程复杂度", function (p) { return '<span class="mono-meta">' + escapeHtml(p.depthScore) + " / 100</span>"; }) +
      axisRows +
      makeTextRow("适用场景", function (p) { return escapeHtml(p.scenario); }) +
      makeTextRow("核心交付物", function (p) {
        return (
          '<ul class="compare-deliverables">' +
          (p.deliverables || []).map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; }).join("") +
          "</ul>"
        );
      }) +
      "</tbody>";
  }

  function openCompareModal(triggerEl) {
    if (state.compareIds.length === 0) return;
    hideToast();
    state.compareTriggerEl = triggerEl || document.activeElement;
    state.compareModalOpen = true;
    renderCompareModal();
    dom.comparePanel.hidden = false;
    dom.body.classList.add("modal-open");
    dom.compareCloseBtn.focus();
  }

  function closeCompareModal() {
    if (!state.compareModalOpen) return;
    state.compareModalOpen = false;
    dom.comparePanel.hidden = true;
    dom.body.classList.remove("modal-open");

    var target = state.compareTriggerEl;
    state.compareTriggerEl = null;
    if (target && document.contains(target) && target.offsetParent !== null) {
      target.focus({ preventScroll: true });
    } else if (!dom.compareBar.hidden) {
      dom.compareOpenBtn.focus({ preventScroll: true });
    }
  }

  function trapCompareFocus(e) {
    if (!state.compareModalOpen || e.key !== "Tab") return;
    var focusables = qsa(
      'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
      dom.compareDialog
    ).filter(function (el) {
      return el.offsetParent !== null;
    });
    if (focusables.length === 0) return;
    var first = focusables[0];
    var last = focusables[focusables.length - 1];
    if (e.shiftKey) {
      if (document.activeElement === first || !dom.compareDialog.contains(document.activeElement)) {
        e.preventDefault();
        last.focus();
      }
    } else {
      if (document.activeElement === last || !dom.compareDialog.contains(document.activeElement)) {
        e.preventDefault();
        first.focus();
      }
    }
  }

  /* ========================================================================
   * 排期与预算测算工作台（含 14 周日历透视与一键顺延冲突消解）
   * ======================================================================== */
  function renderPlannerControls() {
    var cat = state.bootstrap && state.bootstrap.plannerCatalog;
    if (!cat) return;

    dom.estModes.innerHTML = cat.modes
      .map(function (m) {
        var active = state.plan.modeId === m.id;
        return (
          '<button type="button" class="mode-card" data-testid="est-type"' +
          ' data-mode-id="' + escapeHtml(m.id) + '"' +
          ' aria-pressed="' + String(active) + '" data-active="' + String(active) + '">' +
          '<span class="mode-card-title">' + escapeHtml(m.label) + "</span>" +
          '<span class="mode-card-meta">基础 ' + m.baseWeeks + " 周 · ¥" + m.baseMinK + "k–" + m.baseMaxK + "k</span>" +
          '<span class="mode-card-desc">' + escapeHtml(m.description) + "</span>" +
          "</button>"
        );
      })
      .join("");

    dom.estAddons.innerHTML = cat.addons
      .map(function (a) {
        var active = state.plan.addonIds.indexOf(a.id) !== -1;
        return (
          '<button type="button" class="addon-card" data-testid="est-addon"' +
          ' data-addon-id="' + escapeHtml(a.id) + '"' +
          ' aria-pressed="' + String(active) + '" data-active="' + String(active) + '">' +
          '<span class="addon-name">' + (active ? "✓ " : "+ ") + escapeHtml(a.label) + "</span>" +
          '<span class="addon-delta">+' + a.addWeeks + "周 / +" + a.addMinK + "–" + a.addMaxK + "k</span>" +
          "</button>"
        );
      })
      .join("");

    dom.estScale.innerHTML = cat.scales
      .map(function (s) {
        var extra = s.weekDelta > 0 ? "（+" + s.weekDelta + "周 · ×" + s.priceMultiplier + "）" : "（标准系数）";
        return '<option value="' + escapeHtml(s.id) + '">' + escapeHtml(s.label + extra) + "</option>";
      })
      .join("");
    dom.estScale.value = state.plan.scaleId;

    var startWeeks = cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; });
    dom.estStartWeek.innerHTML = startWeeks
      .map(function (w) {
        var suffix = w.busy ? " · 已约满" : " · 空闲";
        return '<option value="' + escapeHtml(w.week) + '">' + escapeHtml(w.label + "（" + w.week + suffix + "）") + "</option>";
      })
      .join("");
    dom.estStartWeek.value = state.plan.startWeek;

    renderCalendarStrip();
  }

  function findSuggestedFreeStartWeek(totalWeeks) {
    var weeks = state.bootstrap && state.bootstrap.plannerCatalog ? state.bootstrap.plannerCatalog.calendarWeeks : [];
    if (!weeks.length || !totalWeeks) return null;

    var curIdx = weeks.findIndex(function (w) { return w.week === state.plan.startWeek; });
    function isFreeWindow(idx) {
      if (idx < 0 || idx >= weeks.length) return false;
      if (!weeks[idx].selectableAsStart) return false;
      if (idx + totalWeeks > weeks.length) return false;
      for (var k = idx; k < idx + totalWeeks; k++) {
        if (weeks[k].busy) return false;
      }
      return true;
    }

    // 优先向后顺延寻找最近连续空闲启动周
    for (var i = Math.max(0, curIdx + 1); i < weeks.length; i++) {
      if (isFreeWindow(i)) return weeks[i];
    }
    // 若靠后周次超出开放排期窗口，回退寻找全局最早可用连续空闲启动周
    for (var j = 0; j < Math.max(0, curIdx); j++) {
      if (isFreeWindow(j)) return weeks[j];
    }
    return null;
  }

  function renderCalendarStrip() {
    var weeks = state.bootstrap && state.bootstrap.plannerCatalog ? state.bootstrap.plannerCatalog.calendarWeeks : [];
    if (!weeks.length) return;

    var startIdx = weeks.findIndex(function (w) { return w.week === state.plan.startWeek; });
    var spanLen = state.planResult ? state.planResult.totalWeeks : 2;

    dom.estCalendarStrip.innerHTML = weeks
      .map(function (w, idx) {
        var inSpan = startIdx >= 0 && idx >= startIdx && idx < startIdx + spanLen;
        var isConflict = inSpan && w.busy;
        var classes = ["cal-cell"];
        if (w.selectableAsStart) classes.push("is-clickable");
        else classes.push("is-extension");
        if (isConflict) classes.push("is-conflict");
        else if (w.busy) classes.push("is-busy");
        else if (inSpan) classes.push("is-in-span");
        if (idx === startIdx) classes.push("is-start");

        var stateText = isConflict
          ? "冲突"
          : w.busy
            ? "已约满"
            : idx === startIdx
              ? "启动周"
              : inSpan
                ? "排期内"
                : w.selectableAsStart
                  ? "空闲"
                  : "顺延窗";

        var titleAttr = w.busy ? w.label + "：" + w.busyReason : w.label + "（" + w.week + "）";
        if (w.selectableAsStart) {
          return (
            '<button type="button" class="' + classes.join(" ") + '" data-cal-week="' + escapeHtml(w.week) + '" title="' + escapeHtml(titleAttr) + '">' +
            '<span class="cal-week-code">' + escapeHtml(w.week) + "</span>" +
            '<span class="cal-week-label">' + escapeHtml(w.label) + "</span>" +
            '<span class="cal-week-state">' + stateText + "</span>" +
            "</button>"
          );
        }
        return (
          '<div class="' + classes.join(" ") + '" title="' + escapeHtml(titleAttr) + '">' +
          '<span class="cal-week-code">' + escapeHtml(w.week) + "</span>" +
          '<span class="cal-week-label">' + escapeHtml(w.label) + "</span>" +
          '<span class="cal-week-state">' + stateText + "</span>" +
          "</div>"
        );
      })
      .join("");
  }

  function evaluateCurrentPlan() {
    state.planLoading = true;
    dom.estSyncBadge.textContent = "测算中…";
    dom.estSyncBadge.classList.add("is-loading");

    var snapshot = clonePlan(state.plan);
    return planChannel
      .run(function (signal) {
        return api.evaluatePlan(snapshot, { signal: signal });
      })
      .then(function (outcome) {
        if (outcome.stale) return;
        state.planLoading = false;
        state.planResult = outcome.data;
        dom.estSyncBadge.textContent = "已同步";
        dom.estSyncBadge.classList.remove("is-loading");
        renderPlanResult();
        renderCalendarStrip();
        renderAttachedContext();

        // 若之前因档期冲突被拦截且现在已消解，立即清除报错提示
        if (
          state.contactError &&
          state.contactError.field === "startWeek" &&
          state.planResult &&
          !state.planResult.conflict.hasConflict
        ) {
          clearContactError();
        }
      })
      .catch(function (err) {
        state.planLoading = false;
        dom.estSyncBadge.textContent = "测算异常";
        dom.estSyncBadge.classList.remove("is-loading");
        showToast("排期测算失败：" + (err && err.message ? err.message : "请重试"));
      });
  }

  function renderPlanResult() {
    var r = state.planResult;
    if (!r) return;

    dom.estBudgetText.textContent = "¥" + r.budgetMinK + "k – ¥" + r.budgetMaxK + "k";
    dom.estWeeksText.textContent = "共 " + r.totalWeeks + " 周";
    dom.estWindowRow.innerHTML =
      "<strong>排期跨度：</strong>" +
      escapeHtml(r.startWeekLabel) +
      "（" + escapeHtml(r.startWeek) + "）→ " +
      escapeHtml(r.endWeekLabel);

    var tags = [r.modeLabel, r.scaleLabel].concat(r.addonLabels || []);
    dom.estTagsRow.innerHTML = tags
      .map(function (t) {
        return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
      })
      .join("");

    if (r.conflict && r.conflict.hasConflict) {
      dom.estConflictBox.hidden = false;
      dom.estOkBox.hidden = true;
      dom.estConflictMsg.textContent = r.conflict.message;
      var suggested = findSuggestedFreeStartWeek(r.totalWeeks);
      if (suggested) {
        dom.estConflictActions.innerHTML =
          '<button type="button" class="btn btn-primary btn-sm" data-testid="est-resolve-conflict" data-shift-week="' +
          escapeHtml(suggested.week) + '">' +
          "一键顺延至最近连续空闲周（" + escapeHtml(suggested.label) + " · " + escapeHtml(suggested.week) + "）" +
          "</button>";
      } else {
        dom.estConflictActions.innerHTML =
          '<span class="meta-label">当前总周期超过连续空闲窗，建议先减少 1 项附加模块。</span>';
      }
    } else {
      dom.estConflictBox.hidden = true;
      dom.estOkBox.hidden = false;
      dom.estOkMsg.textContent =
        r.startWeekLabel + "起连续 " + r.totalWeeks + " 周档期空闲，可直接带入合作咨询单。";
    }

    dom.estMilestones.innerHTML = (r.milestones || [])
      .map(function (m) {
        return (
          '<li class="milestone-item">' +
          '<div class="milestone-top">' +
          '<span class="milestone-phase">' + escapeHtml(m.phase) + " · " + m.weeks + " 周</span>" +
          '<span class="milestone-range">' + escapeHtml(m.weekRangeLabel) + "</span>" +
          "</div>" +
          '<div class="milestone-title">' + escapeHtml(m.title) + "</div>" +
          '<div class="milestone-deliverable">交付物：' + escapeHtml(m.deliverable) + "</div>" +
          "</li>"
        );
      })
      .join("");
  }

  function updatePlan(patch, recordHistory) {
    state.plan = Object.assign(clonePlan(state.plan), patch);
    persistState();
    if (recordHistory !== false) {
      pushWorkbenchHistory();
    }
    renderPlannerControls();
    evaluateCurrentPlan();
  }

  function shiftToFreeStartWeek(targetWeek) {
    if (!targetWeek) return;
    updatePlan({ startWeek: targetWeek }, true);
    showToast("已为您顺延至无冲突的连续空闲启动周");
  }

  /* ========================================================================
   * 工作台方案 + 对比项目 非破坏性带入咨询表单
   * ======================================================================== */
  function buildWorkbenchMessageBlock() {
    var r = state.planResult;
    var compared = getComparedProjects();
    var segments = [];
    if (r) {
      var addonText = r.addonLabels && r.addonLabels.length ? "；附加：" + r.addonLabels.join("、") : "";
      segments.push(
        "模式：" + r.modeLabel + "（" + r.scaleLabel + "）" + addonText +
        "；排期：" + r.startWeekLabel + "起共" + r.totalWeeks + "周（预算约" + r.budgetMinK + "k-" + r.budgetMaxK + "k）"
      );
    }
    if (compared.length > 0) {
      segments.push(
        "参考对比方案：" + compared.map(function (p) { return p.title; }).join(" / ")
      );
    }
    return PLAN_BLOCK_START + segments.join("；") + PLAN_BLOCK_END;
  }

  function applyWorkbenchToContact(scrollToForm) {
    var block = buildWorkbenchMessageBlock();
    var existing = dom.contactMessage.value || "";

    var startIdx = existing.indexOf(PLAN_BLOCK_START);
    var endIdx = existing.indexOf(PLAN_BLOCK_END);
    var nextVal = "";

    if (startIdx !== -1 && endIdx !== -1 && endIdx > startIdx) {
      // 仅原地更新已带入的方案块，完整保留访客手写内容
      var before = existing.slice(0, startIdx).trimEnd();
      var after = existing.slice(endIdx + PLAN_BLOCK_END.length).trimStart();
      var pieces = [];
      if (before) pieces.push(before);
      pieces.push(block);
      if (after) pieces.push(after);
      nextVal = pieces.join("\n\n");
    } else if (existing.trim()) {
      // 非破坏性追加：绝不覆盖访客已经敲好的背景说明
      nextVal = existing.trimEnd() + "\n\n" + block;
    } else {
      nextVal = block;
    }

    // 控制在 500 字上限内，优先完整保留访客手写附注
    if (nextVal.length > 500) {
      var userTrimmed = existing.trim();
      var shortBlock = block.length > 180 ? block.slice(0, 177) + "…" + PLAN_BLOCK_END : block;
      if (userTrimmed && userTrimmed.length + shortBlock.length + 2 <= 500) {
        nextVal = userTrimmed + "\n\n" + shortBlock;
      } else {
        nextVal = nextVal.slice(0, 500);
      }
    }

    dom.contactMessage.value = nextVal;
    state.contactDraft.message = nextVal;
    persistState();
    updateMessageCounter();
    revalidateFieldOnInput("message");
    renderAttachedContext();

    if (scrollToForm !== false) {
      var section = qs("#section-contact");
      if (section) {
        section.scrollIntoView({ behavior: "smooth", block: "start" });
      }
      setTimeout(function () {
        dom.contactMessage.focus({ preventScroll: true });
      }, 220);
    }

    var hasConflict = state.planResult && state.planResult.conflict && state.planResult.conflict.hasConflict;
    showToast(
      hasConflict
        ? "已带入留言框（保留原附注），注意先顺延消除档期冲突后再提交"
        : "已将排期方案与对比项目安全追加至合作留言框"
    );
  }

  function renderAttachedContext() {
    var r = state.planResult;
    var compared = getComparedProjects();
    var html = [];

    if (r) {
      if (r.conflict && r.conflict.hasConflict) {
        var suggested = findSuggestedFreeStartWeek(r.totalWeeks);
        html.push(
          '<span class="attached-pill attached-pill-warn">排期冲突：' +
          escapeHtml(r.startWeekLabel) + "起 " + r.totalWeeks + " 周</span>"
        );
        if (suggested) {
          html.push(
            '<button type="button" class="link-btn" data-shift-week="' + escapeHtml(suggested.week) + '">' +
            "一键顺延至" + escapeHtml(suggested.label) +
            "</button>"
          );
        }
      } else {
        html.push(
          '<span class="attached-pill">' +
          escapeHtml(r.modeLabel) + " · " + escapeHtml(r.startWeekLabel) + "起 " + r.totalWeeks + " 周（¥" + r.budgetMinK + "k–" + r.budgetMaxK + "k）" +
          "</span>"
        );
      }
    }

    if (compared.length > 0) {
      html.push(
        '<span class="attached-pill">对比参考：' +
        escapeHtml(compared.map(function (p) { return p.title; }).join(" / ")) +
        "</span>"
      );
    } else {
      html.push('<span class="meta-label">未勾选对比项目（可选）</span>');
    }

    dom.contactAttachedBody.innerHTML = html.join("");
  }

  /* ========================================================================
   * 合作咨询表单：草稿留存、改对即时消错、防连点锁、503 恢复与 0ms 复制反馈
   * ======================================================================== */
  function hydrateContactDraft() {
    dom.contactName.value = state.contactDraft.name || "";
    dom.contactEmail.value = state.contactDraft.email || "";
    dom.contactMessage.value = state.contactDraft.message || "";
    updateMessageCounter();
  }

  function updateMessageCounter() {
    var len = (dom.contactMessage.value || "").trim().length;
    dom.contactCharCounter.textContent = len + " / 500 字（10～500 字）";
    dom.contactCharCounter.classList.remove("is-warn", "is-ok");
    if (len > 500 || (len > 0 && len < 10)) {
      dom.contactCharCounter.classList.add("is-warn");
    } else if (len >= 10) {
      dom.contactCharCounter.classList.add("is-ok");
    }
  }

  function isFieldValid(field) {
    if (field === "name") {
      var n = (dom.contactName.value || "").trim();
      return n.length >= 1 && n.length <= 60;
    }
    if (field === "email") {
      return EMAIL_RE.test((dom.contactEmail.value || "").trim());
    }
    if (field === "message") {
      var m = (dom.contactMessage.value || "").trim();
      return m.length >= 10 && m.length <= 500;
    }
    return true;
  }

  function setFieldError(field, msg) {
    state.fieldErrors[field] = msg || "";
    var inputMap = {
      name: dom.contactName,
      email: dom.contactEmail,
      message: dom.contactMessage
    };
    var hintMap = {
      name: dom.hintName,
      email: dom.hintEmail,
      message: dom.hintMessage
    };
    var input = inputMap[field];
    var hint = hintMap[field];
    if (input) {
      if (msg) input.setAttribute("aria-invalid", "true");
      else input.removeAttribute("aria-invalid");
    }
    if (hint) {
      hint.textContent = msg || "";
    }
  }

  function showContactError(message, field, retryable) {
    state.contactError = { message: message, field: field || null, retryable: Boolean(retryable) };
    dom.contactError.textContent = message;
    dom.contactError.classList.toggle("is-retryable", Boolean(retryable));
    dom.contactError.hidden = false;
    if (field && (field === "name" || field === "email" || field === "message")) {
      setFieldError(field, message);
    }
  }

  function clearContactError() {
    state.contactError = null;
    dom.contactError.textContent = "";
    dom.contactError.classList.remove("is-retryable");
    dom.contactError.hidden = true;
  }

  function revalidateFieldOnInput(field) {
    if (isFieldValid(field)) {
      setFieldError(field, "");
      if (state.contactError) {
        if (state.contactError.field === field) {
          clearContactError();
        } else if (
          !state.contactError.retryable &&
          state.contactError.field !== "startWeek" &&
          isFieldValid("name") &&
          isFieldValid("email") &&
          isFieldValid("message")
        ) {
          clearContactError();
        }
      }
    }
  }

  function handleContactSubmit(e) {
    e.preventDefault();
    if (state.isSubmitting) return;

    var name = (dom.contactName.value || "").trim();
    var email = (dom.contactEmail.value || "").trim();
    var message = (dom.contactMessage.value || "").trim();

    // 前端即时校验（与后端契约一致）
    setFieldError("name", "");
    setFieldError("email", "");
    setFieldError("message", "");

    if (!name || name.length > 60) {
      showContactError("请填写有效的姓名或团队称呼（1～60 字）。", "name", false);
      dom.contactName.focus();
      return;
    }
    if (!EMAIL_RE.test(email)) {
      showContactError("请填写格式正确的回复邮箱地址。", "email", false);
      dom.contactEmail.focus();
      return;
    }
    if (message.length < 10 || message.length > 500) {
      showContactError("合作留言需在 10～500 字之间（当前 " + message.length + " 字）。", "message", false);
      dom.contactMessage.focus();
      return;
    }
    if (state.planResult && state.planResult.conflict && state.planResult.conflict.hasConflict) {
      showContactError(
        "提交前请先消除排期冲突：" + state.planResult.conflict.message + "（可点击上方“一键顺延”按钮）。",
        "startWeek",
        false
      );
      return;
    }

    // 同步加锁，彻底阻断并发连点重发
    state.isSubmitting = true;
    clearContactError();
    dom.contactSubmit.disabled = true;
    dom.contactSubmit.setAttribute("aria-busy", "true");
    dom.contactSubmit.textContent = "正在提交咨询单…";

    var payload = {
      name: name,
      email: email,
      message: message,
      comparedProjectIds: state.compareIds.slice(),
      planSnapshot: clonePlan(state.plan)
    };

    api
      .submitInquiry(payload)
      .then(function (res) {
        // 成功后彻底清除旧错误并展示回执单
        clearContactError();
        setFieldError("name", "");
        setFieldError("email", "");
        setFieldError("message", "");

        state.lastReceipt = res;
        dom.receiptId.textContent = res.inquiryId;
        dom.receiptMeta.textContent =
          "已发送至 " + res.recipientEmail + "（演示占位） · 受理时间 " + res.receivedAt;
        dom.receiptSummary.textContent = res.formattedSummary;
        dom.contactReceipt.hidden = false;
        dom.contactCopyBtn.textContent = "复制回执摘要";
        dom.copyFeedback.textContent = "";

        // 服务端确认回执后再归档本地草稿
        state.contactDraft = { name: "", email: "", message: "" };
        persistState();
        dom.draftStatus.textContent = "回执已生成（单号 " + res.inquiryId + "）";
        dom.contactSubmit.textContent = "提交合作咨询单";
        showToast("咨询单提交成功，回执单号：" + res.inquiryId);
      })
      .catch(function (err) {
        // 遇到 503 或其他异常时，原封不动保留全部用户输入和草稿
        var msg = err && err.message ? err.message : "提交失败，请稍后重试。";
        var field = err && err.field ? err.field : null;
        var retryable = Boolean(err && err.retryable);
        showContactError(msg, field, retryable);
        dom.contactSubmit.textContent = retryable ? "重试提交咨询单" : "提交合作咨询单";
        if (field === "name") dom.contactName.focus();
        else if (field === "email") dom.contactEmail.focus();
        else if (field === "message") dom.contactMessage.focus();
      })
      .finally(function () {
        state.isSubmitting = false;
        dom.contactSubmit.disabled = false;
        dom.contactSubmit.removeAttribute("aria-busy");
      });
  }

  var copyFeedbackTimer = null;
  function handleCopyReceipt() {
    if (!state.lastReceipt || !state.lastReceipt.formattedSummary) return;
    // 同步 0ms 即时视觉反馈
    dom.contactCopyBtn.textContent = "已复制回执摘要";
    dom.contactCopyBtn.setAttribute("data-copied", "true");
    dom.copyFeedback.textContent = "✓ 已复制到剪贴板";
    copyTextSyncFallback(state.lastReceipt.formattedSummary);

    if (copyFeedbackTimer) clearTimeout(copyFeedbackTimer);
    copyFeedbackTimer = setTimeout(function () {
      dom.contactCopyBtn.textContent = "复制回执摘要";
      dom.contactCopyBtn.removeAttribute("data-copied");
      dom.copyFeedback.textContent = "";
    }, 2600);
  }

  /* ========================================================================
   * 路由系统、详情阅读器、阅读进度与目录高亮跟随
   * ======================================================================== */
  function parseHashRoute() {
    var raw = window.location.hash || "";
    var matchProj = raw.match(/^#project\/([^/?#]+)/);
    if (matchProj) {
      return { view: "detail", type: "project", id: decodeURIComponent(matchProj[1]) };
    }
    var matchArt = raw.match(/^#article\/([^/?#]+)/);
    if (matchArt) {
      return { view: "detail", type: "article", id: decodeURIComponent(matchArt[1]) };
    }
    return { view: "home", type: null, id: null };
  }

  function openDetail(type, id, recordListContext) {
    if (recordListContext && state.route.view === "home") {
      state.lastListContext = {
        scrollY: window.scrollY || window.pageYOffset || 0,
        type: type,
        id: id
      };
    }
    var targetHash = "#" + type + "/" + encodeURIComponent(id);
    if (window.location.hash === targetHash) {
      syncRouteFromHash();
    } else {
      window.location.hash = targetHash;
    }
  }

  function returnToListFromDetail() {
    if (window.location.hash && window.location.hash !== "#/") {
      window.location.hash = "#/";
    } else {
      showHomeView(true);
    }
  }

  function showHomeView(restoreContext) {
    detailChannel.abort();
    state.route = { view: "home", type: null, id: null };
    dom.detailView.hidden = true;
    dom.homeView.hidden = false;
    dom.readingProgress.hidden = true;
    dom.readingProgressFill.style.width = "0%";

    if (restoreContext && state.lastListContext) {
      var ctx = state.lastListContext;
      window.scrollTo(0, ctx.scrollY);
      requestAnimationFrame(function () {
        window.scrollTo(0, ctx.scrollY);
        var openSelector =
          '[data-testid="' + ctx.type + '-card"][data-id="' + ctx.id + '"] [data-testid="' + ctx.type + '-open"]';
        var triggerBtn = qs(openSelector);
        if (triggerBtn && typeof triggerBtn.focus === "function") {
          triggerBtn.focus({ preventScroll: true });
        }
      });
    }
  }

  function syncRouteFromHash() {
    hideToast();
    var parsed = parseHashRoute();
    if (parsed.view === "home") {
      showHomeView(state.route.view === "detail");
      return;
    }

    state.route = parsed;
    dom.homeView.hidden = true;
    dom.detailView.hidden = false;
    dom.detailLoadingPill.hidden = false;
    if (state.compareModalOpen) {
      closeCompareModal();
    }

    var isSameTypeSwitching = state.detail.type === parsed.type && state.detail.item;
    if (!isSameTypeSwitching) {
      dom.detailTitle.textContent = "正在加载内容…";
      dom.detailSummary.textContent = "";
      dom.detailBody.innerHTML = "";
    }

    detailChannel
      .run(function (signal) {
        return api.getDetail({ type: parsed.type, id: parsed.id }, { signal: signal });
      })
      .then(function (outcome) {
        if (outcome.stale) return;
        dom.detailLoadingPill.hidden = true;
        var res = outcome.data;
        state.detail.type = res.type;
        state.detail.item = res.item;
        state.detail.error = null;

        if (res.type === "article") {
          renderArticleDetail(res.item);
        } else {
          renderProjectDetail(res.item);
        }
        window.scrollTo(0, 0);
        updateArticleReadingProgress();
      })
      .catch(function (err) {
        dom.detailLoadingPill.hidden = true;
        state.detail.error = err;
        dom.detailMetaRow.innerHTML = "";
        dom.detailTitle.textContent = "未找到对应内容";
        dom.detailSummary.textContent = err && err.message ? err.message : "内容加载失败";
        dom.detailTags.innerHTML = "";
        dom.detailBody.innerHTML =
          "<p>请求的条目不存在或链接已失效，请点击左上角按钮返回工作台列表。</p>";
        dom.articlePager.hidden = true;
        dom.articleTocCard.hidden = true;
        dom.projectAsideCard.hidden = true;
        dom.readingProgress.hidden = true;
      });
  }

  function wrapProseTables(container) {
    qsa("table", container).forEach(function (tbl) {
      if (tbl.parentElement && tbl.parentElement.classList.contains("table-scroll-wrap")) return;
      var wrap = document.createElement("div");
      wrap.className = "table-scroll-wrap";
      tbl.parentNode.insertBefore(wrap, tbl);
      wrap.appendChild(tbl);
    });
  }

  function renderArticleDetail(art) {
    dom.readingProgress.hidden = false;
    dom.articleTocCard.hidden = false;
    dom.projectAsideCard.hidden = true;
    dom.articlePager.hidden = false;

    dom.detailMetaRow.innerHTML =
      '<span class="cat-badge">' + escapeHtml(art.category) + "</span>" +
      '<span class="mono-meta">发布于 ' + escapeHtml(art.date) + "</span>" +
      '<span class="mono-meta">· 预计阅读 ' + escapeHtml(art.readingMinutes) + " 分钟</span>";

    dom.detailTitle.textContent = art.title;
    dom.detailSummary.textContent = art.summary;
    dom.detailTags.innerHTML = (art.tags || [])
      .map(function (t) {
        return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
      })
      .join("");

    dom.detailBody.innerHTML = art.bodyHtml || "";
    wrapProseTables(dom.detailBody);

    // 渲染章节目录（用按钮而非 <a href="#sec">，防止破坏 #article/<id> 路由）
    dom.articleToc.innerHTML = (art.toc || [])
      .map(function (sec, idx) {
        return (
          '<button type="button" class="toc-link' + (idx === 0 ? " is-active" : "") + '"' +
          ' data-toc-target="' + escapeHtml(sec.id) + '">' +
          escapeHtml(sec.title) +
          "</button>"
        );
      })
      .join("");

    if (art.prevArticle) {
      dom.articlePrev.setAttribute("data-nav-article", art.prevArticle.id);
      dom.articlePrevTitle.textContent = art.prevArticle.title;
    }
    if (art.nextArticle) {
      dom.articleNext.setAttribute("data-nav-article", art.nextArticle.id);
      dom.articleNextTitle.textContent = art.nextArticle.title;
    }
  }

  function renderProjectDetail(proj) {
    dom.readingProgress.hidden = true;
    dom.articleTocCard.hidden = true;
    dom.projectAsideCard.hidden = false;
    dom.articlePager.hidden = true;

    dom.detailMetaRow.innerHTML =
      '<span class="cat-badge">' + escapeHtml(proj.categoryLabel) + "</span>" +
      '<span class="mono-meta">' + escapeHtml(proj.date) + "</span>" +
      '<span class="mono-meta">· ' + escapeHtml(proj.durationHint) + "</span>" +
      '<span class="mono-meta">· 复杂度 ' + escapeHtml(proj.depthScore) + "</span>";

    dom.detailTitle.textContent = proj.title;
    dom.detailSummary.textContent = proj.summary;
    dom.detailTags.innerHTML = (proj.tags || [])
      .map(function (t) {
        return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
      })
      .join("");

    var paras = (proj.detailParagraphs || [])
      .map(function (p) {
        return "<p>" + escapeHtml(p) + "</p>";
      })
      .join("");

    var delivHtml = (proj.deliverables || [])
      .map(function (d) {
        return "<li>" + escapeHtml(d) + "</li>";
      })
      .join("");

    var metricsHtml = (proj.metricList || [])
      .map(function (m) {
        return (
          '<div class="mini-metric">' +
          '<div class="mini-metric-top"><span>' + escapeHtml(m.axis) + '</span><span class="mini-metric-score">' + m.score + "</span></div>" +
          '<div class="mini-bar-track"><div class="mini-bar-fill" style="width:' + m.score + '%"></div></div>' +
          "</div>"
        );
      })
      .join("");

    dom.detailBody.innerHTML =
      "<h2>适用业务场景</h2>" +
      "<p>" + escapeHtml(proj.scenario) + "</p>" +
      "<h2>工程背景与落地方法</h2>" +
      paras +
      '<div class="proj-detail-box">' +
      "<h3>核心交付产物清单</h3>" +
      "<ul>" + delivHtml + "</ul>" +
      "</div>" +
      '<div class="proj-detail-box">' +
      "<h3>架构设计说明</h3>" +
      "<p style='margin:0'>" + escapeHtml(proj.architectureNotes) + "</p>" +
      "</div>" +
      "<h2>能力维度评估</h2>" +
      '<div class="mini-metrics" style="margin-top:12px;">' + metricsHtml + "</div>";

    renderProjectAside(proj);
  }

  function renderProjectAside(proj) {
    var isFav = state.favorites.indexOf(proj.id) !== -1;
    var isCmp = state.compareIds.indexOf(proj.id) !== -1;
    dom.projectAsideCard.innerHTML =
      '<div class="toc-head"><span class="toc-title">方案快捷操作</span><span class="mono-meta">' + escapeHtml(proj.durationHint) + "</span></div>" +
      '<div class="project-aside-actions">' +
      '<button type="button" class="btn btn-secondary btn-sm btn-block" data-detail-fav="' + escapeHtml(proj.id) + '">' +
      (isFav ? "★ 已收藏该方案" : "☆ 收藏该方案") +
      "</button>" +
      '<button type="button" class="btn btn-secondary btn-sm btn-block" data-detail-cmp="' + escapeHtml(proj.id) + '">' +
      (isCmp ? "✓ 已在对比篮中" : "+ 加入横向对比") +
      "</button>" +
      '<button type="button" class="btn btn-primary btn-sm btn-block" data-detail-go-est="true">去试算排期与预算</button>' +
      "</div>";
  }

  var scrollTicking = false;
  function updateArticleReadingProgress() {
    if (state.route.view !== "detail" || state.detail.type !== "article") return;
    var docEl = document.documentElement;
    var maxScroll = Math.max(1, docEl.scrollHeight - window.innerHeight);
    var current = Math.max(0, window.scrollY || window.pageYOffset || 0);
    var pct = Math.min(100, Math.max(0, Math.round((current / maxScroll) * 100)));
    dom.readingProgressFill.style.width = pct + "%";
    dom.tocProgressText.textContent = pct + "%";

    // 目录当前章节滚动高亮跟随
    var headings = qsa("h2[id]", dom.detailBody);
    if (!headings.length) return;
    var threshold = Math.max((dom.topbar ? dom.topbar.offsetHeight : 58) + 80, Math.round(window.innerHeight * 0.36));
    var activeId = headings[0].id;
    for (var i = 0; i < headings.length; i++) {
      if (headings[i].getBoundingClientRect().top <= threshold) {
        activeId = headings[i].id;
      }
    }
    qsa(".toc-link", dom.articleToc).forEach(function (btn) {
      var isAct = btn.getAttribute("data-toc-target") === activeId;
      btn.classList.toggle("is-active", isAct);
      btn.setAttribute("aria-current", isAct ? "true" : "false");
    });
  }

  function onWindowScroll() {
    if (state.route.view !== "detail" || state.detail.type !== "article") return;
    if (scrollTicking) return;
    scrollTicking = true;
    requestAnimationFrame(function () {
      scrollTicking = false;
      updateArticleReadingProgress();
    });
  }

  /* ========================================================================
   * 事件绑定
   * ======================================================================== */
  function bindEvents() {
    // 主题与历史撤销/重做
    dom.themeBtn.addEventListener("click", function () {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });
    dom.undoBtn.addEventListener("click", undoWorkbench);
    dom.redoBtn.addEventListener("click", redoWorkbench);

    // 全局键盘快捷键：严格不劫持输入控件的原生 Ctrl+Z/Y！
    document.addEventListener("keydown", function (e) {
      if (state.compareModalOpen) {
        if (e.key === "Escape") {
          e.preventDefault();
          closeCompareModal();
          return;
        }
        trapCompareFocus(e);
        return;
      }

      var target = e.target;
      var tag = target && target.tagName ? target.tagName.toUpperCase() : "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (target && target.isContentEditable)) {
        return;
      }

      if ((e.ctrlKey || e.metaKey) && !e.altKey) {
        var key = e.key.toLowerCase();
        if (key === "z" && !e.shiftKey) {
          if (state.history.index > 0) {
            e.preventDefault();
            undoWorkbench();
          }
        } else if ((key === "z" && e.shiftKey) || key === "y") {
          if (state.history.index < state.history.stack.length - 1) {
            e.preventDefault();
            redoWorkbench();
          }
        }
      }
    });

    // 顶部品牌与分区跳转
    dom.brandHomeLink.addEventListener("click", function (e) {
      e.preventDefault();
      if (state.route.view === "detail") {
        returnToListFromDetail();
      } else {
        window.scrollTo({ top: 0, behavior: "smooth" });
      }
    });

    qsa("[data-nav-section]").forEach(function (link) {
      link.addEventListener("click", function (e) {
        e.preventDefault();
        var secId = link.getAttribute("data-nav-section");
        if (state.route.view === "detail") {
          returnToListFromDetail();
          setTimeout(function () {
            var target = qs("#" + secId);
            if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
          }, 80);
        } else {
          var el = qs("#" + secId);
          if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      });
    });

    // 搜索、分类、收藏筛选、排序
    dom.searchInput.addEventListener("input", function () {
      state.catalog.query = dom.searchInput.value;
      dom.searchClearBtn.hidden = !dom.searchInput.value;
      queryCatalogNow();
    });

    dom.searchClearBtn.addEventListener("click", function () {
      state.catalog.query = "";
      dom.searchInput.value = "";
      dom.searchClearBtn.hidden = true;
      dom.searchInput.focus();
      queryCatalogNow();
    });

    dom.categoryFilter.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-testid='category-option']");
      if (!btn) return;
      var cat = btn.getAttribute("data-category");
      if (!cat || cat === state.catalog.category) return;
      state.catalog.category = cat;
      updateCategoryButtonsUi();
      queryCatalogNow();
    });

    dom.favoriteFilter.addEventListener("click", function () {
      state.catalog.favoritesOnly = !state.catalog.favoritesOnly;
      updateFavoriteFilterUi();
      queryCatalogNow();
    });

    dom.sortControl.addEventListener("change", function () {
      state.catalog.sortBy = dom.sortControl.value;
      queryCatalogNow();
    });

    dom.emptyResetBtn.addEventListener("click", resetCatalogFilters);
    dom.projectInlineReset.addEventListener("click", resetCatalogFilters);

    dom.emptySuggestChips.addEventListener("click", function (e) {
      var chip = e.target.closest("[data-suggest]");
      if (!chip) return;
      var kw = chip.getAttribute("data-suggest");
      state.catalog.category = "all";
      state.catalog.favoritesOnly = false;
      state.catalog.query = kw;
      dom.searchInput.value = kw;
      dom.searchClearBtn.hidden = false;
      updateCategoryButtonsUi();
      updateFavoriteFilterUi();
      queryCatalogNow();
    });

    // 项目列表卡片委托点击
    dom.projectList.addEventListener("click", function (e) {
      var favBtn = e.target.closest("[data-testid='favorite-btn']");
      if (favBtn) {
        toggleFavorite(favBtn.getAttribute("data-id"));
        return;
      }
      var cmpBtn = e.target.closest("[data-testid='compare-toggle']");
      if (cmpBtn) {
        toggleCompare(cmpBtn.getAttribute("data-id"));
        return;
      }
      var openBtn = e.target.closest("[data-testid='project-open'], [data-action='open-project-detail']");
      if (openBtn) {
        openDetail("project", openBtn.getAttribute("data-id"), true);
      }
    });

    // 长文列表卡片委托点击
    dom.articleList.addEventListener("click", function (e) {
      var openBtn = e.target.closest("[data-testid='article-open'], [data-action='open-article-detail']");
      if (openBtn) {
        openDetail("article", openBtn.getAttribute("data-id"), true);
      }
    });

    // 底部对比栏与模态面板
    dom.compareBar.addEventListener("click", function (e) {
      var rm = e.target.closest("[data-remove-compare]");
      if (rm) {
        toggleCompare(rm.getAttribute("data-remove-compare"));
      }
    });

    dom.compareOpenBtn.addEventListener("click", function () {
      openCompareModal(dom.compareOpenBtn);
    });
    dom.compareClearBtn.addEventListener("click", clearCompare);
    dom.compareCloseBtn.addEventListener("click", closeCompareModal);

    dom.comparePanel.addEventListener("click", function (e) {
      if (e.target === dom.comparePanel) {
        closeCompareModal();
        return;
      }
      var rm = e.target.closest("[data-remove-compare]");
      if (rm) {
        toggleCompare(rm.getAttribute("data-remove-compare"));
        return;
      }
      var detailBtn = e.target.closest("[data-compare-open-detail]");
      if (detailBtn) {
        var pid = detailBtn.getAttribute("data-compare-open-detail");
        closeCompareModal();
        openDetail("project", pid, true);
      }
    });

    dom.compareApplyBtn.addEventListener("click", function () {
      closeCompareModal();
      applyWorkbenchToContact(true);
    });

    // 排期与预算测算区
    dom.estModes.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-testid='est-type']");
      if (!btn) return;
      var modeId = btn.getAttribute("data-mode-id");
      if (!modeId || modeId === state.plan.modeId) return;
      updatePlan({ modeId: modeId }, true);
    });

    dom.estAddons.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-testid='est-addon']");
      if (!btn) return;
      var addonId = btn.getAttribute("data-addon-id");
      if (!addonId) return;
      var nextAddons = state.plan.addonIds.slice();
      var idx = nextAddons.indexOf(addonId);
      if (idx === -1) nextAddons.push(addonId);
      else nextAddons.splice(idx, 1);
      updatePlan({ addonIds: nextAddons }, true);
    });

    dom.estScale.addEventListener("change", function () {
      updatePlan({ scaleId: dom.estScale.value }, true);
    });

    dom.estStartWeek.addEventListener("change", function () {
      updatePlan({ startWeek: dom.estStartWeek.value }, true);
    });

    dom.estCalendarStrip.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-cal-week]");
      if (!btn) return;
      var week = btn.getAttribute("data-cal-week");
      if (!week || week === state.plan.startWeek) return;
      updatePlan({ startWeek: week }, true);
    });

    dom.estConflictActions.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-shift-week]");
      if (!btn) return;
      shiftToFreeStartWeek(btn.getAttribute("data-shift-week"));
    });

    dom.estResetBtn.addEventListener("click", function () {
      if (!state.bootstrap || !state.bootstrap.defaultPlan) return;
      updatePlan(clonePlan(state.bootstrap.defaultPlan), true);
      showToast("已重置回默认排期与预算配置");
    });

    dom.estApplyBtn.addEventListener("click", function () {
      applyWorkbenchToContact(true);
    });

    // 合作咨询区
    dom.contactAttachedBody.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-shift-week]");
      if (!btn) return;
      shiftToFreeStartWeek(btn.getAttribute("data-shift-week"));
    });

    dom.contactSyncPlanBtn.addEventListener("click", function () {
      applyWorkbenchToContact(false);
    });

    dom.contactName.addEventListener("input", function () {
      state.contactDraft.name = dom.contactName.value;
      persistState();
      dom.draftStatus.textContent = "草稿已自动保存";
      revalidateFieldOnInput("name");
    });

    dom.contactEmail.addEventListener("input", function () {
      state.contactDraft.email = dom.contactEmail.value;
      persistState();
      dom.draftStatus.textContent = "草稿已自动保存";
      revalidateFieldOnInput("email");
    });

    dom.contactMessage.addEventListener("input", function () {
      state.contactDraft.message = dom.contactMessage.value;
      persistState();
      dom.draftStatus.textContent = "草稿已自动保存";
      updateMessageCounter();
      revalidateFieldOnInput("message");
    });

    dom.contactForm.addEventListener("submit", handleContactSubmit);
    dom.contactCopyBtn.addEventListener("click", handleCopyReceipt);

    // 详情阅读器交互
    dom.detailBack.addEventListener("click", returnToListFromDetail);

    dom.detailCopyLink.addEventListener("click", function () {
      copyTextSyncFallback(window.location.href);
      showToast("已复制当前直达链接");
    });

    dom.articleToc.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-toc-target]");
      if (!btn) return;
      var targetId = btn.getAttribute("data-toc-target");
      var heading = targetId ? document.getElementById(targetId) : null;
      if (heading) {
        heading.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });

    dom.articlePrev.addEventListener("click", function () {
      var id = dom.articlePrev.getAttribute("data-nav-article");
      if (id) openDetail("article", id, false);
    });

    dom.articleNext.addEventListener("click", function () {
      var id = dom.articleNext.getAttribute("data-nav-article");
      if (id) openDetail("article", id, false);
    });

    dom.projectAsideCard.addEventListener("click", function (e) {
      var favBtn = e.target.closest("[data-detail-fav]");
      if (favBtn) {
        toggleFavorite(favBtn.getAttribute("data-detail-fav"));
        return;
      }
      var cmpBtn = e.target.closest("[data-detail-cmp]");
      if (cmpBtn) {
        toggleCompare(cmpBtn.getAttribute("data-detail-cmp"));
        return;
      }
      if (e.target.closest("[data-detail-go-est]")) {
        returnToListFromDetail();
        setTimeout(function () {
          var est = qs("#section-estimator");
          if (est) est.scrollIntoView({ behavior: "smooth", block: "start" });
        }, 80);
      }
    });

    window.addEventListener("hashchange", syncRouteFromHash);
    window.addEventListener("scroll", onWindowScroll, { passive: true });
    window.addEventListener("resize", onWindowScroll, { passive: true });
  }

  /* ========================================================================
   * 启动入口
   * ======================================================================== */
  function bootstrapApp() {
    applyTheme(state.theme);
    hydrateContactDraft();
    bindEvents();

    api
      .getBootstrap()
      .then(function (data) {
        state.bootstrap = data;
        renderBootstrapMeta();
        pushWorkbenchHistory();

        // 并行启动目录检索与排期测算
        queryCatalogNow();
        evaluateCurrentPlan();

        // 响应初始直达路由（如直接打开 #article/art-gauntlet）
        syncRouteFromHash();
      })
      .catch(function (err) {
        dom.heroTagline.textContent = "本地模拟后端初始化失败：" + (err && err.message ? err.message : "未知错误");
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrapApp);
  } else {
    bootstrapApp();
  }
})();

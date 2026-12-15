/* ==========================================================================
 * app.js · 应用编排层
 * --------------------------------------------------------------------------
 * 负责把 store（状态）、api（异步通道）、ui（视图模板）粘合为完整交互：
 *   - 首屏 bootstrap 与目录/测算并行加载；
 *   - 搜索、筛选、排序的防抖 + AbortController + 请求序号三重保护；
 *   - hash 路由驱动的长文/项目详情、滚动位置恢复与目录高亮；
 *   - 对比篮（最多 3 个）、原生 SVG 对比面板与焦点闭环；
 *   - 工作台撤销/重做（仅对比与排期配置，不干扰输入框原生撤销）；
 *   - 合作咨询表单的草稿持久化、防连点、503 重试与回执复制。
 * ========================================================================== */
(function (global) {
  "use strict";

  var Store = global.LincheStore;
  var Api = global.LincheApi;
  var UI = global.LincheUI;
  var state = Store.state;

  var dom = {};
  var catalogDebounced = null;
  var planDebounced = null;
  var draftDebounced = null;
  var searchComposing = false;
  var dialogState = { open: false, lastFocused: null };
  var detailScrollHandler = null;
  var detailTocLinks = [];
  var detailHeadings = [];
  var detailRouteToken = 0;
  var detailReturnFocus = null;

  var DRAFT_MARKER = "【工作台方案带入】";

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  function init() {
    if ("scrollRestoration" in history) history.scrollRestoration = "manual";
    cacheDom();
    catalogDebounced = Api.debounce(runCatalog, 40);
    planDebounced = Api.debounce(runPlanEvaluation, 60);
    draftDebounced = Api.debounce(saveDraftNow, 260);
    setupTheme();
    setupStaticEvents();
    renderInitialSkeletons();
    boot();
  }

  /* ------------------------------------------------------------------ *
   * DOM 缓存
   * ------------------------------------------------------------------ */
  function cacheDom() {
    dom.homeView = document.getElementById("home-view");
    dom.detailView = document.getElementById("detail-view");
    dom.themeToggle = document.getElementById("theme-toggle");
    dom.heroTitle = document.getElementById("hero-title");
    dom.heroBio = document.getElementById("hero-bio");
    dom.heroMetrics = document.getElementById("hero-metrics");
    dom.profileTitle = document.getElementById("profile-title");
    dom.profileFacts = document.getElementById("profile-facts");
    dom.profileNote = document.getElementById("profile-note");
    dom.demoNoticeText = document.getElementById("demo-notice-text");
    dom.contactEmailDisplay = document.getElementById("contact-email-display");
    dom.contactEmailNote = document.getElementById("contact-email-note");

    dom.searchInput = document.getElementById("search-input");
    dom.searchClear = document.getElementById("search-clear");
    dom.sortControl = document.getElementById("sort-control");
    dom.categoryFilter = document.getElementById("category-filter");
    dom.favoriteFilter = document.getElementById("favorite-filter");
    dom.favoriteCount = document.getElementById("favorite-count");
    dom.resultLine = document.getElementById("result-line");
    dom.projectList = document.getElementById("project-list");
    dom.articleList = document.getElementById("article-list");
    dom.projectCount = document.getElementById("project-count");
    dom.articleCount = document.getElementById("article-count");
    dom.emptyState = document.getElementById("empty-state");
    dom.catalogGrid = document.querySelector(".catalog-grid");

    dom.workbenchUndo = document.getElementById("workbench-undo");
    dom.workbenchRedo = document.getElementById("workbench-redo");

    dom.heroWeekStrip = document.getElementById("hero-week-strip");
    dom.plannerWeekStrip = document.getElementById("planner-week-strip");
    dom.estModes = document.getElementById("est-modes");
    dom.estAddons = document.getElementById("est-addons");
    dom.estScale = document.getElementById("est-scale");
    dom.estStartWeek = document.getElementById("est-start-week");
    dom.estReset = document.getElementById("est-reset");
    dom.estResult = document.getElementById("est-result");
    dom.estMilestones = document.getElementById("est-milestones");
    dom.estApply = document.getElementById("est-apply-to-contact");

    dom.compareBar = document.getElementById("compare-bar");
    dom.compareCountNum = document.getElementById("compare-count-num");
    dom.compareThumbs = document.getElementById("compare-thumbs");
    dom.compareOpen = document.getElementById("compare-open");
    dom.compareClear = document.getElementById("compare-clear");
    dom.compareModalRoot = document.getElementById("compare-modal-root");

    dom.contactForm = document.getElementById("contact-form");
    dom.contactName = document.getElementById("contact-name");
    dom.contactEmail = document.getElementById("contact-email");
    dom.contactMessage = document.getElementById("contact-message");
    dom.charCount = document.getElementById("char-count");
    dom.contactError = document.getElementById("contact-error");
    dom.contactSubmit = document.getElementById("contact-submit");
    dom.contactReceipt = document.getElementById("contact-receipt");
    dom.appliedPlan = document.getElementById("applied-plan");

    dom.toastRegion = document.getElementById("toast-region");
  }

  /* ------------------------------------------------------------------ *
   * 主题
   * ------------------------------------------------------------------ */
  function setupTheme() {
    updateThemeUI();
    dom.themeToggle.addEventListener("click", function () {
      var current = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
      var next = current === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem(Store.KEYS.theme, next); } catch (err) { /* noop */ }
      updateThemeUI();
    });
  }

  function updateThemeUI() {
    var theme = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
    dom.themeToggle.setAttribute("aria-pressed", theme === "dark" ? "true" : "false");
    dom.themeToggle.setAttribute("aria-label", theme === "dark" ? "切换到浅色主题" : "切换到深色主题");
  }

  /* ------------------------------------------------------------------ *
   * 启动流程
   * ------------------------------------------------------------------ */
  async function boot() {
    try {
      var bootData = await Api.api().getBootstrap();
      state.bootstrap = bootData;
      renderProfile(bootData.profile);
      renderFilterControls(bootData);
      ensurePlanner(bootData.defaultPlan);
      renderPlannerControls(bootData.plannerCatalog);
      renderPlannerSelection();
      restoreDraft();
      updateFavoriteCount();
      await Promise.all([runCatalog(), runPlanEvaluation()]);
      handleInitialRoute();
    } catch (error) {
      renderBootError(error);
    }
  }

  function renderProfile(profile) {
    if (!profile) return;
    var taglineParts = String(profile.tagline || "").split("，");
    if (taglineParts.length >= 2) {
      var secondLine = UI.escapeHtml(taglineParts.slice(1).join("，"))
        .replace(/线上/g, '<span class="nowrap">线上</span>');
      dom.heroTitle.innerHTML = UI.escapeHtml(taglineParts[0]) + "，<br /><em>" + secondLine + "</em>";
    } else if (profile.tagline) {
      dom.heroTitle.textContent = profile.tagline;
    }
    dom.heroBio.textContent = profile.bio || "";
    dom.heroMetrics.innerHTML = (profile.metrics || []).map(function (metric) {
      return '<div class="hero-metric"><div class="hero-metric-label">' + UI.escapeHtml(metric.label) +
        '</div><div class="hero-metric-value">' + UI.escapeHtml(metric.value) + "</div></div>";
    }).join("");
    dom.profileTitle.textContent = profile.title || "";
    dom.profileFacts.innerHTML = [
      ["工作室", profile.studio],
      ["常驻", profile.location],
      ["联系", profile.contactEmail]
    ].map(function (pair) {
      return "<div><dt>" + UI.escapeHtml(pair[0]) + "</dt><dd>" + UI.escapeHtml(pair[1]) + "</dd></div>";
    }).join("");
    dom.profileNote.textContent = profile.contactEmailNote || "";
    dom.demoNoticeText.textContent = profile.demoNotice || "";
    dom.contactEmailDisplay.textContent = profile.contactEmail || "";
    dom.contactEmailNote.textContent = profile.contactEmailNote || "";
  }

  function renderFilterControls(bootData) {
    var categories = bootData.categories || [];
    if (!categories.some(function (item) { return item.id === state.catalog.category; })) {
      state.catalog.category = "all";
    }
    var sortOptions = bootData.sortOptions || [];
    if (!sortOptions.some(function (item) { return item.id === state.catalog.sortBy; })) {
      state.catalog.sortBy = "featured";
    }
    dom.categoryFilter.innerHTML = UI.categoryButtons(categories, state.catalog.category);
    dom.sortControl.innerHTML = UI.sortOptions(sortOptions, state.catalog.sortBy);
    dom.sortControl.value = state.catalog.sortBy;
  }

  function ensurePlanner(defaultPlan) {
    var catalog = state.bootstrap.plannerCatalog;
    var planner = state.planner;
    var valid = planner && catalog.modes.some(function (mode) { return mode.id === planner.modeId; }) &&
      catalog.scales.some(function (scale) { return scale.id === planner.scaleId; }) &&
      catalog.calendarWeeks.some(function (week) { return week.week === planner.startWeek && week.selectableAsStart; }) &&
      Array.isArray(planner.addonIds);
    if (!valid) {
      state.planner = Store.clone(defaultPlan);
      Store.persistPlanner();
      return;
    }
    planner.addonIds = planner.addonIds.filter(function (id) {
      return catalog.addons.some(function (addon) { return addon.id === id; });
    });
    state.planner = {
      modeId: planner.modeId,
      addonIds: planner.addonIds.slice(),
      scaleId: planner.scaleId,
      startWeek: planner.startWeek
    };
  }

  function renderPlannerControls(catalog) {
    dom.estModes.innerHTML = UI.modeOptions(catalog.modes, state.planner.modeId);
    dom.estAddons.innerHTML = UI.addonOptions(catalog.addons, state.planner.addonIds);
    dom.estScale.innerHTML = UI.scaleOptions(catalog.scales, state.planner.scaleId);
    dom.estStartWeek.innerHTML = UI.weekOptions(catalog.calendarWeeks, state.planner.startWeek);
  }

  function renderPlannerSelection() {
    var catalog = state.bootstrap.plannerCatalog;
    var planner = state.planner;
    Array.prototype.forEach.call(dom.estModes.querySelectorAll("[data-testid='est-type']"), function (button) {
      var active = button.getAttribute("data-mode-id") === planner.modeId;
      button.setAttribute("aria-pressed", active ? "true" : "false");
      if (active) button.setAttribute("data-active", "true"); else button.removeAttribute("data-active");
    });
    Array.prototype.forEach.call(dom.estAddons.querySelectorAll("[data-testid='est-addon']"), function (button) {
      var active = planner.addonIds.indexOf(button.getAttribute("data-addon-id")) !== -1;
      button.setAttribute("aria-pressed", active ? "true" : "false");
      if (active) button.setAttribute("data-active", "true"); else button.removeAttribute("data-active");
    });
    dom.estScale.value = planner.scaleId;
    dom.estStartWeek.value = planner.startWeek;
    var weeks = catalog.calendarWeeks;
    dom.plannerWeekStrip.innerHTML = UI.weekStrip(weeks, planner.startWeek, false);
    dom.heroWeekStrip.innerHTML = UI.weekStrip(weeks, planner.startWeek, true);
    var heroStrip = document.querySelector(".availability-pill");
    if (heroStrip) {
      var currentWeek = weeks.filter(function (week) { return week.week === planner.startWeek; })[0];
      heroStrip.innerHTML = "<i aria-hidden=\"true\"></i>" + (currentWeek && currentWeek.busy ? "当前档期已满" : "近期可约");
    }
  }

  function renderInitialSkeletons() {
    var skeleton = '<div class="skeleton-card"><div class="skeleton-block"><span></span><span></span><span></span></div></div>';
    dom.projectList.innerHTML = skeleton + skeleton;
    dom.articleList.innerHTML = skeleton;
  }

  function renderBootError(error) {
    var message = error && error.message ? error.message : "本地模拟服务未能正常加载";
    dom.heroBio.textContent = "页面初始化失败：" + message + "。请刷新重试。";
    dom.projectList.innerHTML = UI.sectionEmpty("项目数据加载失败");
    dom.articleList.innerHTML = UI.sectionEmpty("手记数据加载失败");
    dom.resultLine.innerHTML = '初始化失败，<button type="button" class="text-btn" data-action="reload-page">刷新页面</button>';
    dom.resultLine.style.color = "var(--danger)";
  }

  /* ------------------------------------------------------------------ *
   * 目录检索：防抖 + Abort + Seq
   * ------------------------------------------------------------------ */
  async function runCatalog() {
    var catalog = state.catalog;
    var params = {
      query: catalog.query,
      category: catalog.category,
      sortBy: catalog.sortBy,
      favoritesOnly: catalog.favoritesOnly,
      favoriteIds: Array.from(state.favorites)
    };
    catalog.loading = true;
    setCatalogBusy(true);
    var result = await Api.channels.catalog.run(function (options) {
      return Api.api().queryCatalog(params, options);
    });
    if (result.status !== "ok") {
      if (result.status === "error") {
        catalog.loading = false;
        catalog.error = result.error;
        setCatalogBusy(false);
        renderCatalogError(result.error);
      }
      return;
    }
    if (params.query !== catalog.query || params.category !== catalog.category ||
        params.sortBy !== catalog.sortBy || params.favoritesOnly !== catalog.favoritesOnly) {
      return;
    }
    catalog.projects = result.data.projects || [];
    catalog.articles = result.data.articles || [];
    catalog.loading = false;
    catalog.loaded = true;
    catalog.error = null;
    Store.rememberProjects(catalog.projects);
    renderCatalog();
  }

  function setCatalogBusy(isBusy) {
    dom.projectList.setAttribute("aria-busy", isBusy ? "true" : "false");
    dom.articleList.setAttribute("aria-busy", isBusy ? "true" : "false");
    dom.projectList.classList.toggle("is-refreshing", isBusy && state.catalog.loaded);
    dom.articleList.classList.toggle("is-refreshing", isBusy && state.catalog.loaded);
  }

  function renderCatalog() {
    var catalog = state.catalog;
    var query = catalog.query;
    if (catalog.projects.length > 0) {
      dom.projectList.innerHTML = catalog.projects.map(function (project) {
        return UI.projectCard(project, {
          isFavorite: state.favorites.has(project.id),
          isCompared: state.compare.indexOf(project.id) !== -1,
          query: query
        });
      }).join("");
    } else {
      dom.projectList.innerHTML = UI.sectionEmpty(catalog.loaded ? "此条件下暂无项目，试试放宽筛选。" : "正在载入项目…");
    }
    if (catalog.articles.length > 0) {
      dom.articleList.innerHTML = catalog.articles.map(function (article) {
        return UI.articleCard(article, query);
      }).join("");
    } else {
      dom.articleList.innerHTML = UI.sectionEmpty(catalog.loaded ? "此条件下暂无手记，试试清空关键词。" : "正在载入手记…");
    }
    dom.projectCount.textContent = catalog.projects.length + " 份";
    dom.articleCount.textContent = catalog.articles.length + " 篇";

    var pieces = ["共 <strong>" + catalog.projects.length + "</strong> 份项目", "<strong>" + catalog.articles.length + "</strong> 篇手记"];
    if (query.trim()) pieces.push("关键词「" + UI.escapeHtml(query.trim()) + "」");
    if (catalog.category !== "all") {
      var activeCategory = (state.bootstrap.categories || []).filter(function (category) { return category.id === catalog.category; })[0];
      if (activeCategory) pieces.push("方向：" + UI.escapeHtml(activeCategory.label));
    }
    if (catalog.favoritesOnly) pieces.push("仅看已收藏");
    dom.resultLine.style.color = "";
    dom.resultLine.innerHTML = pieces.join(" · ");

    var isEmpty = catalog.loaded && catalog.projects.length === 0 && catalog.articles.length === 0;
    dom.emptyState.hidden = !isEmpty;
    dom.catalogGrid.hidden = isEmpty;
    if (isEmpty) {
      dom.emptyState.innerHTML = UI.emptyState({ query: query, favoritesOnly: catalog.favoritesOnly });
    }
    updateAllCompareButtons();
    updateFavoriteCount();
    renderCompareBar();
    updateUndoRedoButtons();
  }

  function renderCatalogError(error) {
    var message = error && error.message ? error.message : "检索服务暂时不可用";
    dom.resultLine.innerHTML = "检索失败：" + UI.escapeHtml(message) +
      ' <button type="button" class="text-btn" data-action="retry-catalog">重试</button>';
    dom.resultLine.style.color = "var(--danger)";
  }

  function scheduleCatalog() {
    catalogDebounced();
  }

  function onSearchInput() {
    state.catalog.query = dom.searchInput.value;
    dom.searchClear.hidden = dom.searchInput.value.length === 0;
    if (searchComposing) return;
    scheduleCatalog();
  }

  function clearSearch() {
    dom.searchInput.value = "";
    state.catalog.query = "";
    dom.searchClear.hidden = true;
    catalogDebounced.cancel();
    runCatalog();
    dom.searchInput.focus({ preventScroll: true });
  }

  function resetFilters() {
    dom.searchInput.value = "";
    state.catalog.query = "";
    state.catalog.category = "all";
    state.catalog.favoritesOnly = false;
    dom.searchClear.hidden = true;
    dom.favoriteFilter.setAttribute("aria-pressed", "false");
    dom.favoriteFilter.removeAttribute("data-active");
    dom.categoryFilter.innerHTML = UI.categoryButtons(state.bootstrap.categories, "all");
    catalogDebounced.cancel();
    runCatalog();
  }

  function updateFavoriteCount() {
    dom.favoriteCount.textContent = String(state.favorites.size);
  }

  /* ------------------------------------------------------------------ *
   * 收藏与对比
   * ------------------------------------------------------------------ */
  function toggleFavorite(id) {
    if (state.favorites.has(id)) {
      state.favorites.delete(id);
      toast("已取消收藏");
    } else {
      state.favorites.add(id);
      toast("已收藏，可在「只看已收藏」中查看");
    }
    Store.persistFavorites();
    updateFavoriteCount();
    updateFavoriteButtons(id);
    if (state.catalog.favoritesOnly) runCatalog();
  }

  function updateFavoriteButtons(id) {
    var buttons = document.querySelectorAll('[data-testid="favorite-btn"][data-id="' + cssEscape(id) + '"]');
    var isFavorite = state.favorites.has(id);
    Array.prototype.forEach.call(buttons, function (button) {
      button.setAttribute("aria-pressed", isFavorite ? "true" : "false");
      if (isFavorite) button.setAttribute("data-favorited", "true"); else button.removeAttribute("data-favorited");
      var label = button.querySelector("span");
      if (label) label.textContent = isFavorite ? "已收藏" : "收藏";
      var card = button.closest(".project-card");
      var titleEl = card ? card.querySelector(".title-link") : null;
      button.setAttribute("aria-label", (isFavorite ? "取消收藏" : "收藏") + " " + (titleEl ? titleEl.textContent : id));
    });
  }

  function toggleCompare(id) {
    var index = state.compare.indexOf(id);
    var previous = Store.snapshotWorkbench();
    var next = Store.snapshotWorkbench();
    if (index !== -1) {
      next.compare = next.compare.filter(function (item) { return item !== id; });
      if (Store.commitWorkbench("移出对比篮", next)) {
        refreshWorkbenchUI(previous);
        toast("已移出对比篮", "", "compare");
      }
    } else {
      if (state.compare.length >= 3) {
        toast("最多同时对比 3 份方案，请先移出一份", "warn");
        return;
      }
      next.compare.push(id);
      if (Store.commitWorkbench("加入对比篮", next)) {
        refreshWorkbenchUI(previous);
        toast("已加入对比（" + state.compare.length + " / 3）", "", "compare");
      }
    }
  }

  function updateAllCompareButtons() {
    var buttons = document.querySelectorAll('[data-testid="compare-toggle"]');
    Array.prototype.forEach.call(buttons, function (button) {
      var id = button.getAttribute("data-id");
      var active = state.compare.indexOf(id) !== -1;
      button.setAttribute("aria-pressed", active ? "true" : "false");
      if (active) button.setAttribute("data-compared", "true"); else button.removeAttribute("data-compared");
      var label = button.querySelector("span");
      if (label) label.textContent = active ? "已加入对比" : "加入对比";
      var card = button.closest(".project-card");
      var titleEl = card ? card.querySelector(".title-link") : null;
      button.setAttribute("aria-label", (active ? "移出对比" : "加入对比") + " " + (titleEl ? titleEl.textContent : id));
    });
  }

  function renderCompareBar() {
    var count = state.compare.length;
    dom.compareBar.hidden = count === 0;
    document.body.classList.toggle("has-compare", count > 0);
    dom.compareCountNum.textContent = String(count);
    dom.compareThumbs.innerHTML = state.compare.map(function (id) {
      var project = Store.getProject(id);
      var title = project ? project.title : id;
      return '<span class="compare-chip"><span>' + UI.escapeHtml(title) + "</span>" +
        '<button type="button" data-action="remove-compare" data-id="' + UI.escapeHtml(id) + '" aria-label="从对比篮移除 ' +
        UI.escapeHtml(title) + '">' + UI.icon("close") + "</button></span>";
    }).join("");
    dom.compareOpen.disabled = count < 2;
    dom.compareOpen.title = count < 2 ? "至少选择 2 个项目才能打开对比" : "打开横向对比面板";
    updateAllCompareButtons();
  }

  /* ------------------------------------------------------------------ *
   * 工作台撤销 / 重做
   * ------------------------------------------------------------------ */
  function refreshWorkbenchUI(previousSnapshot) {
    updateAllCompareButtons();
    renderCompareBar();
    var plannerChanged = JSON.stringify((previousSnapshot && previousSnapshot.planner) || null) !== JSON.stringify(state.planner);
    if (plannerChanged) {
      renderPlannerSelection();
      markPlanPending();
      planDebounced();
    }
    updateUndoRedoButtons();
    if (dialogState.open) refreshCompareModal();
  }

  function updateUndoRedoButtons() {
    dom.workbenchUndo.disabled = state.undoStack.length === 0;
    dom.workbenchRedo.disabled = state.redoStack.length === 0;
    dom.workbenchUndo.title = state.undoStack.length
      ? "撤销最近一次工作台操作（" + state.undoStack[state.undoStack.length - 1].label + "）"
      : "暂无可撤销的工作台操作";
    dom.workbenchRedo.title = state.redoStack.length
      ? "重做（" + state.redoStack[state.redoStack.length - 1].label + "）"
      : "暂无可重做的工作台操作";
  }

  function undoWorkbench() {
    var before = Store.snapshotWorkbench();
    var entry = Store.undo();
    if (!entry) {
      toast("没有可撤销的工作台操作", "warn");
      return;
    }
    refreshWorkbenchUI(before);
    toast("已撤销：" + entry.label);
  }

  function redoWorkbench() {
    var before = Store.snapshotWorkbench();
    var entry = Store.redo();
    if (!entry) {
      toast("没有可重做的工作台操作", "warn");
      return;
    }
    refreshWorkbenchUI(before);
    toast("已重做：" + entry.label);
  }

  /* ------------------------------------------------------------------ *
   * 排期测算
   * ------------------------------------------------------------------ */
  function changePlanner(patch, label, immediate) {
    if (!state.planner) return;
    var previous = Store.snapshotWorkbench();
    var next = Store.snapshotWorkbench();
    Object.keys(patch).forEach(function (key) {
      if (key === "addonIds") next.planner.addonIds = patch.addonIds.slice();
      else next.planner[key] = patch[key];
    });
    if (!Store.commitWorkbench(label, next)) return;
    renderPlannerSelection();
    markPlanPending();
    updateUndoRedoButtons();
    if (immediate) {
      planDebounced.cancel();
      runPlanEvaluation();
    } else {
      planDebounced();
    }
    // 对比篮可能因相同状态未变，这里刷新一次统一 UI
    renderCompareBar();
  }

  function markPlanPending() {
    state.planLoading = true;
    updateApplyButton();
    if (state.plan) renderPlan();
    else dom.estResult.innerHTML = UI.resultSkeleton();
  }

  async function runPlanEvaluation() {
    if (!state.planner) return;
    var snapshot = Store.clone(state.planner);
    state.planLoading = true;
    dom.estResult.setAttribute("aria-busy", "true");
    updateApplyButton();
    if (!state.plan) {
      dom.estResult.innerHTML = UI.resultSkeleton();
      dom.estMilestones.innerHTML = UI.planMilestones(null);
    } else {
      renderPlan();
    }
    var result = await Api.channels.plan.run(function (options) {
      return Api.api().evaluatePlan(snapshot, options);
    });
    if (result.status !== "ok") {
      if (result.status === "error") {
        state.planLoading = false;
        state.planError = result.error;
        dom.estResult.setAttribute("aria-busy", "false");
        dom.estResult.innerHTML =
          '<div class="result-head"><div><p class="eyebrow">测算结果</p></div></div>' +
          '<div class="form-error" style="margin-top:18px">测算服务暂时不可用：' +
          UI.escapeHtml(result.error && result.error.message ? result.error.message : "未知错误") +
          ' <button type="button" class="text-btn" data-action="retry-plan">重试</button></div>';
        updateApplyButton();
      }
      return;
    }
    if (JSON.stringify(snapshot) !== JSON.stringify(state.planner)) return;
    state.plan = result.data;
    state.planLoading = false;
    state.planError = null;
    dom.estResult.setAttribute("aria-busy", "false");
    renderPlan();
  }

  function findFeasibleStart(totalWeeks, currentStartWeek) {
    if (!state.bootstrap || !state.bootstrap.plannerCatalog) return null;
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks;
    var currentIndex = -1;
    weeks.forEach(function (week, index) { if (week.week === currentStartWeek) currentIndex = index; });
    if (currentIndex < 0) currentIndex = 0;
    var candidates = [];
    weeks.forEach(function (week, index) {
      if (!week.selectableAsStart) return;
      if (index + totalWeeks > weeks.length) return;
      var span = weeks.slice(index, index + totalWeeks);
      var hasBusy = span.some(function (item) { return item.busy; });
      if (hasBusy) return;
      candidates.push({ week: week.week, label: week.label, index: index, distance: Math.abs(index - currentIndex) });
    });
    candidates.sort(function (a, b) {
      return a.distance - b.distance || b.index - a.index;
    });
    return candidates[0] || null;
  }

  function currentConflictSuggestion() {
    if (!state.plan || !state.plan.conflict || !state.plan.conflict.hasConflict) return null;
    return findFeasibleStart(state.plan.totalWeeks, state.planner.startWeek);
  }

  function renderPlan() {
    var suggestion = currentConflictSuggestion();
    dom.estResult.innerHTML = UI.planResult(state.plan, { loading: state.planLoading, suggestion: suggestion });
    dom.estMilestones.innerHTML = state.plan ? UI.planMilestones(state.plan) : UI.planMilestones(null);
    updateApplyButton();
  }

  function updateApplyButton() {
    var blocked = state.planLoading || !state.plan || (state.plan.conflict && state.plan.conflict.hasConflict);
    dom.estApply.disabled = Boolean(blocked);
    if (!state.plan) dom.estApply.title = "排期测算完成后可带入";
    else if (state.planLoading) dom.estApply.title = "正在重新测算，请稍候";
    else if (state.plan.conflict && state.plan.conflict.hasConflict) dom.estApply.title = "请先消解档期冲突";
    else dom.estApply.title = "将当前方案与对比项目追加到咨询留言";
  }

  function resolveConflict() {
    if (!state.plan || !state.plan.conflict || !state.plan.conflict.hasConflict) return;
    var suggestion = findFeasibleStart(state.plan.totalWeeks, state.planner.startWeek);
    if (!suggestion) {
      toast("近期 14 周内没有连续空闲窗口，建议减少附加模块或联系顾问拆分交付", "warn");
      return;
    }
    changePlanner({ startWeek: suggestion.week }, "顺延档期至 " + suggestion.label, true);
    toast("已顺延至" + suggestion.label + "，档期冲突已消解", "success");
  }

  /* ------------------------------------------------------------------ *
   * 详情路由与阅读
   * ------------------------------------------------------------------ */
  function parseRoute() {
    var hash = location.hash || "";
    var match = hash.match(/^#\/(article|project)\/([A-Za-z0-9_-]+)$/);
    if (match) return { name: "detail", type: match[1], id: match[2] };
    return { name: "home" };
  }

  function handleInitialRoute() {
    var route = parseRoute();
    if (route.name === "detail") showDetail(route.type, route.id);
  }

  function handleHashChange() {
    var route = parseRoute();
    if (route.name === "detail") {
      showDetail(route.type, route.id);
      return;
    }
    if (state.route.name === "detail") {
      showHomeFromDetail();
    }
    if (location.hash && location.hash !== "#/" && location.hash !== "#top") {
      var anchor = null;
      try { anchor = document.querySelector(location.hash); } catch (err) { anchor = null; }
      if (anchor) {
        requestAnimationFrame(function () { anchor.scrollIntoView({ behavior: "smooth", block: "start" }); });
      }
    }
  }

  function openDetail(type, id, originEl) {
    if (state.route.name === "home") {
      Store.saveScroll(window.scrollY);
      state.detailFromList = true;
      detailReturnFocus = originEl || document.activeElement || null;
    }
    var target = "#/" + type + "/" + encodeURIComponent(id);
    if (location.hash === target) {
      showDetail(type, id);
    } else {
      location.hash = target;
    }
  }

  async function showDetail(type, id) {
    if (state.route.name === "detail" && state.route.type === type && state.route.id === id && !dom.detailView.hidden &&
        dom.detailView.getAttribute("data-loaded-id") === id) {
      return;
    }
    state.route = { name: "detail", type: type, id: id };
    dom.homeView.hidden = true;
    dom.detailView.hidden = false;
    dom.detailView.removeAttribute("data-loaded-id");
    document.body.classList.add("detail-mode");
    window.scrollTo(0, 0);
    dom.detailView.innerHTML = UI.detailSkeleton(type);
    var token = ++detailRouteToken;
    var result = await Api.channels.detail.run(function (options) {
      return Api.api().getDetail({ type: type, id: id }, options);
    });
    if (token !== detailRouteToken) return;
    if (state.route.name !== "detail" || state.route.type !== type || state.route.id !== id) return;
    if (result.status !== "ok") {
      if (result.status === "error") {
        dom.detailView.innerHTML = UI.detailError(result.error && result.error.message ? result.error.message : "内容不存在或已下线");
      }
      return;
    }
    renderDetail(type, result.data.item, id);
  }

  function renderDetail(type, item, id) {
    if (type === "article") {
      dom.detailView.innerHTML = UI.detailArticle(item);
    } else {
      dom.detailView.innerHTML = UI.detailProject(item);
    }
    dom.detailView.setAttribute("data-loaded-id", id);
    window.scrollTo(0, 0);
    setupDetailScrollSpy();
    var title = dom.detailView.querySelector('[data-testid="detail-title"]');
    if (title) {
      try { title.focus({ preventScroll: true }); } catch (err) { title.focus(); }
    }
  }

  function setupDetailScrollSpy() {
    teardownDetailScrollSpy();
    var progress = dom.detailView.querySelector("#reading-progress");
    var body = dom.detailView.querySelector('[data-testid="detail-body"]');
    if (!body) return;
    detailHeadings = Array.prototype.slice.call(body.querySelectorAll("h2[id]"));
    detailTocLinks = Array.prototype.slice.call(dom.detailView.querySelectorAll("[data-toc-target]"));
    if (detailHeadings.length === 0) return;

    detailScrollHandler = function () {
      var maxScroll = document.documentElement.scrollHeight - window.innerHeight;
      var ratio = maxScroll > 0 ? Math.min(1, Math.max(0, window.scrollY / maxScroll)) : 0;
      if (progress) progress.style.width = (ratio * 100).toFixed(2) + "%";
      var activeId = detailHeadings[0].id;
      detailHeadings.forEach(function (heading) {
        if (heading.getBoundingClientRect().top <= 140) activeId = heading.id;
      });
      detailTocLinks.forEach(function (link) {
        link.classList.toggle("active", link.getAttribute("data-toc-target") === activeId);
      });
    };
    window.addEventListener("scroll", detailScrollHandler, { passive: true });
    detailScrollHandler();
  }

  function teardownDetailScrollSpy() {
    if (detailScrollHandler) {
      window.removeEventListener("scroll", detailScrollHandler);
      detailScrollHandler = null;
    }
    detailHeadings = [];
    detailTocLinks = [];
  }

  function showHomeFromDetail() {
    teardownDetailScrollSpy();
    dom.detailView.hidden = true;
    dom.detailView.innerHTML = "";
    dom.homeView.hidden = false;
    document.body.classList.remove("detail-mode");
    state.route = { name: "home", type: null, id: null };
    var targetY = Store.state.listScrollY;
    requestAnimationFrame(function () {
      window.scrollTo(0, targetY);
      setTimeout(function () { window.scrollTo(0, targetY); }, 50);
    });
    var focusTarget = detailReturnFocus;
    detailReturnFocus = null;
    if (focusTarget && document.contains(focusTarget)) {
      setTimeout(function () {
        try { focusTarget.focus({ preventScroll: true }); } catch (err) { /* noop */ }
      }, 30);
    }
  }

  function detailBack() {
    if (state.route.name !== "detail") return;
    state.detailFromList = false;
    if (location.hash === "#/") {
      showHomeFromDetail();
    } else {
      location.hash = "#/";
    }
  }

  /* ------------------------------------------------------------------ *
   * 对比面板
   * ------------------------------------------------------------------ */
  function selectedProjects() {
    return state.compare.map(function (id) { return Store.getProject(id); }).filter(Boolean);
  }

  function openComparePanel() {
    var projects = selectedProjects();
    if (projects.length < 2) {
      toast("至少选择 2 个项目才能打开对比面板", "warn");
      return;
    }
    dialogState.lastFocused = document.activeElement;
    dom.compareModalRoot.innerHTML = UI.comparePanel(projects);
    dom.compareModalRoot.hidden = false;
    document.body.style.overflow = "hidden";
    dialogState.open = true;
    var modal = dom.compareModalRoot.querySelector('[data-testid="compare-panel"]');
    if (modal) {
      modal.addEventListener("keydown", onModalKeydown);
      var closeButton = modal.querySelector('[data-testid="compare-close"]');
      if (closeButton) closeButton.focus();
    }
  }

  function closeComparePanel() {
    if (!dialogState.open) return;
    dialogState.open = false;
    dom.compareModalRoot.hidden = true;
    dom.compareModalRoot.innerHTML = "";
    document.body.style.overflow = "";
    if (dialogState.lastFocused && document.contains(dialogState.lastFocused)) {
      try { dialogState.lastFocused.focus({ preventScroll: true }); } catch (err) { /* noop */ }
    }
    dialogState.lastFocused = null;
  }

  function refreshCompareModal() {
    if (!dialogState.open) return;
    var projects = selectedProjects();
    if (projects.length < 2) {
      closeComparePanel();
      return;
    }
    dom.compareModalRoot.innerHTML = UI.comparePanel(projects);
    var modal = dom.compareModalRoot.querySelector('[data-testid="compare-panel"]');
    if (modal) {
      modal.addEventListener("keydown", onModalKeydown);
      var closeButton = modal.querySelector('[data-testid="compare-close"]');
      if (closeButton) closeButton.focus();
    }
  }

  function onModalKeydown(event) {
    if (event.key !== "Tab") return;
    var modal = dom.compareModalRoot.querySelector('[data-testid="compare-panel"]');
    if (!modal) return;
    var focusables = Array.prototype.slice.call(modal.querySelectorAll(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    )).filter(function (el) { return el.offsetParent !== null; });
    if (focusables.length === 0) return;
    var first = focusables[0];
    var last = focusables[focusables.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  /* ------------------------------------------------------------------ *
   * 合作咨询表单
   * ------------------------------------------------------------------ */
  function getFieldElement(field) {
    if (field === "name") return dom.contactName;
    if (field === "email") return dom.contactEmail;
    if (field === "message") return dom.contactMessage;
    return null;
  }

  function getFieldErrorElement(field) {
    return dom.contactForm.querySelector('[data-error-for="' + field + '"]');
  }

  function validateFieldValue(field, value) {
    var text = String(value === null || value === undefined ? "" : value).trim();
    if (field === "name") {
      if (!text) return "请填写姓名或团队称呼（1～60 字）。";
      if (text.length > 60) return "姓名或团队称呼请控制在 60 字以内。";
      return "";
    }
    if (field === "email") {
      if (!text) return "请填写回复邮箱。";
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(text)) return "邮箱格式看起来不太对，请检查后再提交。";
      return "";
    }
    if (field === "message") {
      if (text.length < 10) return "合作留言至少需要 10 个字（当前 " + text.length + " 字）。";
      if (text.length > 500) return "合作留言不能超过 500 个字（当前 " + text.length + " 字）。";
      return "";
    }
    return "";
  }

  function setFieldError(field, message) {
    var errorEl = getFieldErrorElement(field);
    var fieldEl = getFieldElement(field);
    if (errorEl) errorEl.textContent = message || "";
    if (fieldEl) {
      if (message) fieldEl.setAttribute("aria-invalid", "true");
      else fieldEl.removeAttribute("aria-invalid");
    }
  }

  function clearFieldErrorIfValid(field) {
    var fieldEl = getFieldElement(field);
    if (!fieldEl || !fieldEl.getAttribute("aria-invalid")) return;
    if (!validateFieldValue(field, fieldEl.value)) {
      setFieldError(field, "");
      if (!dom.contactForm.querySelector(".field-error:not(:empty)")) {
        if (dom.contactError.textContent.indexOf("请先修正") === 0) hideGeneralError();
      }
    }
  }

  function showGeneralError(message, kind) {
    dom.contactError.hidden = false;
    dom.contactError.className = "form-error" + (kind === "info" ? " info" : "");
    dom.contactError.textContent = message;
  }

  function hideGeneralError() {
    dom.contactError.hidden = true;
    dom.contactError.textContent = "";
    dom.contactError.className = "form-error";
  }

  function validateForm() {
    var fields = ["name", "email", "message"];
    var firstInvalid = null;
    var errorCount = 0;
    fields.forEach(function (field) {
      var fieldEl = getFieldElement(field);
      var message = validateFieldValue(field, fieldEl.value);
      setFieldError(field, message);
      if (message) {
        errorCount += 1;
        if (!firstInvalid) firstInvalid = fieldEl;
      }
    });
    if (errorCount > 0) {
      showGeneralError("请先修正表单中的 " + errorCount + " 处问题，再提交咨询单。");
      if (firstInvalid) firstInvalid.focus({ preventScroll: false });
      return false;
    }
    hideGeneralError();
    return true;
  }

  function readFormDraft() {
    return {
      name: dom.contactName.value,
      email: dom.contactEmail.value,
      message: dom.contactMessage.value
    };
  }

  function saveDraftNow() {
    Store.saveDraft(readFormDraft());
  }

  function restoreDraft() {
    var draft = Store.readDraft();
    dom.contactName.value = draft.name;
    dom.contactEmail.value = draft.email;
    dom.contactMessage.value = draft.message;
    updateCharCount();
    refreshAppliedChip();
  }

  function updateCharCount() {
    var length = dom.contactMessage.value.length;
    dom.charCount.textContent = length + " / 500";
    dom.charCount.style.color = length > 500 ? "var(--danger)" : "";
  }

  function refreshAppliedChip() {
    var hasMarker = dom.contactMessage.value.indexOf(DRAFT_MARKER) !== -1;
    if (!hasMarker || !state.plan) {
      dom.appliedPlan.hidden = true;
      dom.appliedPlan.innerHTML = "";
      return;
    }
    dom.appliedPlan.hidden = false;
    dom.appliedPlan.innerHTML = "已带入：<strong>" + state.compare.length + " 个对比项目</strong> · " +
      UI.escapeHtml(state.plan.modeLabel) + " · " + UI.escapeHtml(state.plan.startWeekLabel) + "启动" +
      ' <button type="button" class="text-btn" data-action="clear-applied">移除摘要</button>';
  }

  function buildPlanBlock() {
    var plan = state.plan;
    var projects = selectedProjects();
    var lines = [DRAFT_MARKER];
    lines.push("对比项目：" + (projects.length ? projects.map(function (project) { return project.title; }).join(" / ") : "暂未选择"));
    lines.push("意向排期：" + plan.modeLabel + "｜" + plan.startWeekLabel + "启动（共 " + plan.totalWeeks + " 周，至 " + plan.endWeekLabel + "）");
    lines.push("参考预算：" + plan.budgetMinK + "k–" + plan.budgetMaxK + "k · 业务规模：" + plan.scaleLabel +
      (plan.addonLabels && plan.addonLabels.length ? " · 附加：" + plan.addonLabels.join("、") : ""));
    return lines.join("\n");
  }

  function applyPlanToContact() {
    if (!state.plan || state.planLoading) {
      toast("排期测算还没完成，请稍候", "warn");
      return;
    }
    if (state.plan.conflict && state.plan.conflict.hasConflict) {
      toast("当前方案仍有档期冲突，请先顺延到空闲档期", "warn");
      return;
    }
    var current = dom.contactMessage.value;
    var markerIndex = current.indexOf(DRAFT_MARKER);
    var baseText = markerIndex === -1 ? current : current.slice(0, markerIndex);
    baseText = baseText.replace(/\s+$/, "");
    var block = buildPlanBlock();
    dom.contactMessage.value = (baseText ? baseText + "\n\n" : "") + block;
    updateCharCount();
    refreshAppliedChip();
    saveDraftNow();
    clearFieldErrorIfValid("message");
    hideGeneralError();
    toast("已将方案与对比项目追加到留言框，原有内容已保留", "success");
    dom.contactMessage.focus({ preventScroll: true });
    dom.contactMessage.setSelectionRange(dom.contactMessage.value.length, dom.contactMessage.value.length);
  }

  function clearAppliedBlock() {
    var value = dom.contactMessage.value;
    var markerIndex = value.indexOf(DRAFT_MARKER);
    if (markerIndex !== -1) {
      dom.contactMessage.value = value.slice(0, markerIndex).replace(/\s+$/, "");
      updateCharCount();
      refreshAppliedChip();
      saveDraftNow();
    }
  }

  async function handleSubmit(event) {
    event.preventDefault();
    if (state.submitting) return;
    if (!validateForm()) return;
    if (state.plan && state.plan.conflict && state.plan.conflict.hasConflict) {
      showGeneralError("当前排期方案仍存在档期冲突，请先在「排期测算」中顺延到空闲档期，再提交咨询单。");
      return;
    }
    draftDebounced.cancel();
    saveDraftNow();
    state.submitting = true;
    dom.contactSubmit.disabled = true;
    dom.contactSubmit.setAttribute("aria-busy", "true");
    dom.contactSubmit.textContent = "提交中…";
    var payload = {
      name: dom.contactName.value.trim(),
      email: dom.contactEmail.value.trim(),
      message: dom.contactMessage.value.trim(),
      comparedProjectIds: state.compare.slice()
    };
    if (state.planner) payload.planSnapshot = Store.clone(state.planner);
    try {
      var receipt = await Api.api().submitInquiry(payload);
      state.receipt = receipt;
      Store.clearDraft();
      dom.contactForm.hidden = true;
      dom.contactReceipt.hidden = false;
      dom.contactReceipt.innerHTML = UI.receiptHtml(receipt);
      toast("咨询单已受理：" + receipt.inquiryId, "success");
      dom.contactReceipt.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (error) {
      handleSubmitError(error);
    } finally {
      state.submitting = false;
      dom.contactSubmit.disabled = false;
      dom.contactSubmit.removeAttribute("aria-busy");
      dom.contactSubmit.textContent = "提交合作咨询单";
    }
  }

  function handleSubmitError(error) {
    var code = error && error.code;
    if (code === "SERVICE_BUSY") {
      showGeneralError("咨询网关瞬时繁忙（503）。你填写的姓名、邮箱和长段留言都完好保留着，请直接再次点击「提交合作咨询单」重试。", "info");
      toast("网关繁忙，内容已保留，请再点一次提交", "warn");
      return;
    }
    if (code === "DUPLICATE_SUBMIT") {
      showGeneralError("上一笔咨询请求仍在处理中，请稍候，不要重复点击提交。", "info");
      return;
    }
    if (code === "VALIDATION_ERROR") {
      var field = error.field || "message";
      setFieldError(field, error.message || "字段校验未通过");
      showGeneralError(error.message || "请检查表单填写。");
      var fieldEl = getFieldElement(field);
      if (fieldEl) fieldEl.focus();
      return;
    }
    if (code === "SCHEDULE_CONFLICT") {
      showGeneralError((error.message || "所选排期存在冲突。") + " 请先在「排期测算」中顺延档期。");
      return;
    }
    showGeneralError("提交失败：" + (error && error.message ? error.message : "未知错误") + "。你填写的内容已保留，请稍后重试。");
  }

  function resetContactForm() {
    dom.contactReceipt.hidden = true;
    dom.contactReceipt.innerHTML = "";
    dom.contactForm.hidden = false;
    dom.contactName.value = "";
    dom.contactEmail.value = "";
    dom.contactMessage.value = "";
    updateCharCount();
    refreshAppliedChip();
    hideGeneralError();
    ["name", "email", "message"].forEach(function (field) { setFieldError(field, ""); });
    Store.clearDraft();
    dom.contactName.focus();
  }

  function copyText(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      return navigator.clipboard.writeText(text).catch(function () { return legacyCopy(text); });
    }
    return Promise.resolve(legacyCopy(text));
  }

  function legacyCopy(text) {
    var area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (err) { ok = false; }
    document.body.removeChild(area);
    return ok;
  }

  function handleCopyReceipt(button) {
    if (!state.receipt) return;
    var original = button.innerHTML;
    button.classList.add("copied");
    button.textContent = "已复制 ✓";
    setTimeout(function () {
      button.classList.remove("copied");
      button.innerHTML = original;
    }, 1600);
    copyText(state.receipt.formattedSummary).then(function () {
      toast("回执摘要已复制到剪贴板", "success");
    }).catch(function () {
      toast("自动复制失败，可在回执摘要区域手动选择复制", "warn");
    });
  }

  /* ------------------------------------------------------------------ *
   * 事件绑定
   * ------------------------------------------------------------------ */
  function setupStaticEvents() {
    dom.searchInput.addEventListener("input", onSearchInput);
    dom.searchInput.addEventListener("compositionstart", function () { searchComposing = true; });
    dom.searchInput.addEventListener("compositionend", function () {
      searchComposing = false;
      state.catalog.query = dom.searchInput.value;
      dom.searchClear.hidden = dom.searchInput.value.length === 0;
      scheduleCatalog();
    });
    dom.searchClear.addEventListener("click", clearSearch);
    dom.sortControl.addEventListener("change", function () {
      state.catalog.sortBy = dom.sortControl.value;
      scheduleCatalog();
    });
    dom.categoryFilter.addEventListener("click", function (event) {
      var button = event.target.closest("[data-testid='category-option']");
      if (!button) return;
      var category = button.getAttribute("data-category");
      if (category === state.catalog.category) return;
      state.catalog.category = category;
      Array.prototype.forEach.call(dom.categoryFilter.querySelectorAll("[data-testid='category-option']"), function (item) {
        var active = item === button;
        item.setAttribute("aria-pressed", active ? "true" : "false");
        if (active) item.setAttribute("data-active", "true"); else item.removeAttribute("data-active");
      });
      scheduleCatalog();
    });
    dom.favoriteFilter.addEventListener("click", function () {
      state.catalog.favoritesOnly = !state.catalog.favoritesOnly;
      dom.favoriteFilter.setAttribute("aria-pressed", state.catalog.favoritesOnly ? "true" : "false");
      if (state.catalog.favoritesOnly) dom.favoriteFilter.setAttribute("data-active", "true");
      else dom.favoriteFilter.removeAttribute("data-active");
      scheduleCatalog();
    });

    dom.projectList.addEventListener("click", function (event) {
      var actionEl = event.target.closest("[data-action]");
      if (!actionEl) return;
      var action = actionEl.getAttribute("data-action");
      var id = actionEl.getAttribute("data-id");
      if (action === "toggle-favorite") toggleFavorite(id);
      else if (action === "toggle-compare") toggleCompare(id);
      else if (action === "open-project") openDetail("project", id, actionEl);
    });
    dom.articleList.addEventListener("click", function (event) {
      var actionEl = event.target.closest("[data-action='open-article']");
      if (!actionEl) return;
      openDetail("article", actionEl.getAttribute("data-id"), actionEl);
    });
    dom.emptyState.addEventListener("click", handleEmptyAction);
    dom.resultLine.addEventListener("click", function (event) {
      var actionEl = event.target.closest("[data-action]");
      if (!actionEl) return;
      if (actionEl.getAttribute("data-action") === "retry-catalog") runCatalog();
      if (actionEl.getAttribute("data-action") === "reload-page") location.reload();
    });

    dom.workbenchUndo.addEventListener("click", undoWorkbench);
    dom.workbenchRedo.addEventListener("click", redoWorkbench);

    dom.compareBar.addEventListener("click", function (event) {
      var actionEl = event.target.closest("[data-action]");
      if (!actionEl) return;
      var action = actionEl.getAttribute("data-action");
      if (action === "remove-compare") toggleCompare(actionEl.getAttribute("data-id"));
    });
    dom.compareOpen.addEventListener("click", openComparePanel);
    dom.compareClear.addEventListener("click", function () {
      if (state.compare.length === 0) return;
      var previous = Store.snapshotWorkbench();
      var next = Store.snapshotWorkbench();
      next.compare = [];
      if (Store.commitWorkbench("清空对比篮", next)) {
        refreshWorkbenchUI(previous);
        toast("对比篮已清空", "", "compare");
      }
    });
    dom.compareModalRoot.addEventListener("click", function (event) {
      if (event.target === dom.compareModalRoot) closeComparePanel();
      var actionEl = event.target.closest("[data-action='close-compare']");
      if (actionEl) closeComparePanel();
    });

    dom.estModes.addEventListener("click", function (event) {
      var button = event.target.closest("[data-testid='est-type']");
      if (!button) return;
      var modeId = button.getAttribute("data-mode-id");
      if (modeId === state.planner.modeId) return;
      changePlanner({ modeId: modeId }, "切换合作模式");
    });
    dom.estAddons.addEventListener("click", function (event) {
      var button = event.target.closest("[data-testid='est-addon']");
      if (!button) return;
      var addonId = button.getAttribute("data-addon-id");
      var ids = state.planner.addonIds.slice();
      var index = ids.indexOf(addonId);
      if (index === -1) ids.push(addonId); else ids.splice(index, 1);
      changePlanner({ addonIds: ids }, index === -1 ? "勾选附加模块" : "取消附加模块");
    });
    dom.estScale.addEventListener("change", function () {
      if (dom.estScale.value === state.planner.scaleId) return;
      changePlanner({ scaleId: dom.estScale.value }, "调整业务规模");
    });
    dom.estStartWeek.addEventListener("change", function () {
      if (dom.estStartWeek.value === state.planner.startWeek) return;
      changePlanner({ startWeek: dom.estStartWeek.value }, "调整期望启动周");
    });
    dom.estReset.addEventListener("click", function () {
      var defaultPlan = state.bootstrap.defaultPlan;
      var previous = Store.snapshotWorkbench();
      var next = Store.snapshotWorkbench();
      next.planner = {
        modeId: defaultPlan.modeId,
        addonIds: defaultPlan.addonIds.slice(),
        scaleId: defaultPlan.scaleId,
        startWeek: defaultPlan.startWeek
      };
      if (Store.commitWorkbench("重置测算配置", next)) {
        renderPlannerSelection();
        markPlanPending();
        planDebounced.cancel();
        runPlanEvaluation();
        updateUndoRedoButtons();
        renderCompareBar();
        toast("已恢复默认测算配置");
      }
    });
    dom.estResult.addEventListener("click", function (event) {
      var actionEl = event.target.closest("[data-action]");
      if (!actionEl) return;
      if (actionEl.getAttribute("data-action") === "resolve-conflict") resolveConflict();
      if (actionEl.getAttribute("data-action") === "retry-plan") runPlanEvaluation();
    });
    dom.estApply.addEventListener("click", applyPlanToContact);

    dom.contactForm.addEventListener("input", function (event) {
      var field = event.target.getAttribute("name");
      if (field === "message") updateCharCount();
      if (field === "name" || field === "email" || field === "message") {
        clearFieldErrorIfValid(field);
        draftDebounced();
        if (field === "message") refreshAppliedChip();
      }
    });
    dom.contactForm.addEventListener("submit", handleSubmit);
    dom.contactReceipt.addEventListener("click", function (event) {
      var actionEl = event.target.closest("[data-action]");
      if (!actionEl) return;
      var action = actionEl.getAttribute("data-action");
      if (action === "copy-receipt") handleCopyReceipt(actionEl);
      else if (action === "new-inquiry") resetContactForm();
    });
    dom.appliedPlan.addEventListener("click", function (event) {
      var actionEl = event.target.closest("[data-action='clear-applied']");
      if (actionEl) clearAppliedBlock();
    });

    dom.detailView.addEventListener("click", function (event) {
      var tocLink = event.target.closest("[data-toc-target]");
      if (tocLink) {
        event.preventDefault();
        var heading = document.getElementById(tocLink.getAttribute("data-toc-target"));
        if (heading) heading.scrollIntoView({ behavior: "smooth", block: "start" });
        return;
      }
      var actionEl = event.target.closest("[data-action]");
      if (!actionEl) return;
      var action = actionEl.getAttribute("data-action");
      if (action === "detail-back") detailBack();
      else if (action === "detail-prev" || action === "detail-next") openDetail("article", actionEl.getAttribute("data-id"));
      else if (action === "retry-detail") {
        var route = parseRoute();
        if (route.name === "detail") {
          dom.detailView.removeAttribute("data-loaded-id");
          showDetail(route.type, route.id);
        }
      }
    });

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && dialogState.open) {
        event.preventDefault();
        closeComparePanel();
        return;
      }
      var target = event.target;
      if (isEditable(target) || dialogState.open) return;
      var modifier = event.ctrlKey || event.metaKey;
      if (!modifier || event.altKey) return;
      var key = String(event.key).toLowerCase();
      if (key === "z") {
        event.preventDefault();
        if (event.shiftKey) redoWorkbench(); else undoWorkbench();
      } else if (key === "y") {
        event.preventDefault();
        redoWorkbench();
      }
    });

    window.addEventListener("hashchange", handleHashChange);
  }

  function handleEmptyAction(event) {
    var suggestion = event.target.closest("[data-suggest]");
    if (suggestion) {
      dom.searchInput.value = suggestion.getAttribute("data-suggest");
      state.catalog.query = dom.searchInput.value;
      dom.searchClear.hidden = false;
      catalogDebounced.cancel();
      runCatalog();
      dom.searchInput.focus({ preventScroll: true });
      return;
    }
    var actionEl = event.target.closest("[data-action]");
    if (!actionEl) return;
    var action = actionEl.getAttribute("data-action");
    if (action === "clear-search") clearSearch();
    else if (action === "reset-filters") resetFilters();
  }

  function isEditable(element) {
    if (!element) return false;
    var tag = element.tagName ? element.tagName.toLowerCase() : "";
    return tag === "input" || tag === "textarea" || tag === "select" || element.isContentEditable;
  }

  function cssEscape(value) {
    if (global.CSS && typeof global.CSS.escape === "function") return global.CSS.escape(value);
    return String(value).replace(/["\\]/g, "\\$&");
  }

  function scheduleToastRemoval(item) {
    item._timer = setTimeout(function () {
      if (item.parentNode) {
        item.style.opacity = "0";
        item.style.transition = "opacity .2s ease";
        setTimeout(function () { if (item.parentNode) item.parentNode.removeChild(item); }, 200);
      }
    }, 2800);
  }

  function toast(message, kind, key) {
    if (!dom.toastRegion) return;
    var existing = key ? dom.toastRegion.querySelector('[data-toast-key="' + key + '"]') : null;
    if (existing) {
      existing.textContent = message;
      existing.className = "toast" + (kind ? " " + kind : "");
      if (existing._timer) clearTimeout(existing._timer);
      scheduleToastRemoval(existing);
      return;
    }
    while (dom.toastRegion.firstChild) dom.toastRegion.removeChild(dom.toastRegion.firstChild);
    var item = document.createElement("div");
    item.className = "toast" + (kind ? " " + kind : "");
    if (key) item.setAttribute("data-toast-key", key);
    item.textContent = message;
    dom.toastRegion.appendChild(item);
    scheduleToastRemoval(item);
  }

  /* 暴露少量内部函数便于靶向补测与调试（不参与业务页面逻辑） */
  global.LincheAppDebug = {
    state: state,
    runCatalog: runCatalog,
    runPlanEvaluation: runPlanEvaluation,
    selectedProjects: selectedProjects
  };
})(window);

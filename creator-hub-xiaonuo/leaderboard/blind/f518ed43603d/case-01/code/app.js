/* ==========================================================================
   林澈 · 顾问主页与项目选型排期工作台
   客户端应用逻辑（经典脚本，零外网依赖，对接 window.LincheMockAPI）
   ========================================================================== */
(function () { "use strict";
  var API = window.LincheMockAPI;
  var STORE_PREFIX = "linche.v1.";
  var BLOCK_START = "【已带入工作台方案】";
  var BLOCK_END = "【/已带入工作台方案】";
  var EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;
  var SEARCH_SUGGESTIONS = ["回归", "状态机", "离线", "异步", "评测", "表格"];
  var SVG_HEART =
    '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 20.5S3.8 15.4 3.8 9.6A4.4 4.4 0 0 1 12 7.2a4.4 4.4 0 0 1 8.2 2.4c0 5.8-8.2 10.9-8.2 10.9Z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/></svg>';
  var SVG_CMP_ADD =
    '<svg class="ico-add" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5v14M5 12h14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>';
  var SVG_CMP_ADDED =
    '<svg class="ico-added" viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12.5 4.2 4.2L19 7" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  var SVG_WARN =
    '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.8 21 19.5H3L12 3.8Z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/><path d="M12 9.5v4.2M12 16.6v.2" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></svg>';
  var SVG_CHECK =
    '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.6" fill="none" stroke="currentColor" stroke-width="1.8"/><path d="m8 12.4 2.7 2.7L16.2 9" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  var SVG_EMPTY_SEARCH =
    '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="6.2" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="m15.8 15.8 4.2 4.2M8.6 11h4.8" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>';

  /* ---------- DOM / 基础工具 ---------- */

  function $(selector, root) { return (root || document).querySelector(selector); }

  function $$(selector, root) { return Array.prototype.slice.call((root || document).querySelectorAll(selector)); }

  function esc(value) { return String(value == null ? "" : value).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;"); }

  function prefersReducedMotion() { try { return window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches; } catch (_err) {
      return false; } }

  function scrollToEl(el, block) { if (!el) return;
    try { el.scrollIntoView({ behavior: "instant", block: block || "start" }); } catch (_err) { try { el.scrollIntoView(); } catch (_err2) {} } }

  /* ---------- 本地存储（localStorage / sessionStorage，带内存兜底） ---------- */
  var memoryStore = Object.create(null);
  var memorySession = Object.create(null);

  function readStore(key, fallback) { try { var raw = window.localStorage.getItem(STORE_PREFIX + key);
      if (raw != null) return JSON.parse(raw); } catch (_err) {}
    return Object.prototype.hasOwnProperty.call(memoryStore, key) ? memoryStore[key] : fallback; }

  function writeStore(key, value) { memoryStore[key] = value;
    try { window.localStorage.setItem(STORE_PREFIX + key, JSON.stringify(value)); } catch (_err) {} }

  function removeStore(key) { delete memoryStore[key];
    try { window.localStorage.removeItem(STORE_PREFIX + key); } catch (_err) {} }

  function readSession(key, fallback) { try { var raw = window.sessionStorage.getItem(STORE_PREFIX + key);
      if (raw != null) return JSON.parse(raw); } catch (_err) {}
    return Object.prototype.hasOwnProperty.call(memorySession, key) ? memorySession[key] : fallback; }

  function writeSession(key, value) { memorySession[key] = value;
    try { window.sessionStorage.setItem(STORE_PREFIX + key, JSON.stringify(value)); } catch (_err) {} }

  /* ---------- 状态 ---------- */
  var state = { boot: null, profile: null, categories: [], sortOptions: [], plannerCatalog: { modes: [], addons: [], scales: [], calendarWeeks: [] },
    defaultPlan: null, savedPlanner: null, savedView: null, catalog: { query: "", category: "all", sortBy: "featured", favoritesOnly: false },
    favorites: new Set(), compareIds: [], projectCache: Object.create(null), projects: [], articles: [], catalogLoaded: false, catalogLoading: false,
    catalogError: null, planner: null, planResult: null, planEvalKey: "", planLoading: false, planError: null, planSeq: 0, planCtrl: null,
    planPromise: null, history: { stack: [], index: -1 },
    detail: { type: null, id: null, loading: false, error: null, data: null, seq: 0, ctrl: null }, contact: { name: "", email: "", message: "",
      attempted: false, errors: {}, submitting: false, receipt: null, attachment: null, copyTimer: null, retryableShown: false },
    route: { name: "home" }, returnContext: null, skipNextCapture: false, pendingSection: null, compareOpen: false, compareOrigin: null,
    compareSeq: 0, compareCtrl: null, compareLoading: false, compareError: null, toastTimer: null, progressRaf: 0 };
  var catalogSeq = 0;
  var catalogCtrl = null;
  var searchDebounceTimer = null;

  /* ---------- 轻提示 ---------- */

  function showToast(message) { var region = $("#toast-region");
    if (!region) return;
    region.innerHTML = "";
    var el = document.createElement("div");
    el.className = "toast";
    el.textContent = message;
    region.appendChild(el);
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(function () { if (el.parentNode === region) region.removeChild(el); }, 2100); }

  function clearToast() { var region = $("#toast-region");
    if (region) region.innerHTML = "";
    clearTimeout(state.toastTimer);
    state.toastTimer = null; }

  /* ---------- 主题 ---------- */

  function applyTheme(theme) { var next = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", next);
    try { window.localStorage.setItem(STORE_PREFIX + "theme", next); } catch (_err) {}
    updateThemeButton(next); }

  function updateThemeButton(theme) { var btn = $("#theme-toggle");
    if (!btn) return;
    var label = theme === "dark" ? "切换到浅色主题" : "切换到深色主题";
    btn.setAttribute("aria-label", label);
    btn.setAttribute("title", label); }

  /* ---------- 首屏与档案 ---------- */

  function rememberProject(project) { if (!project || !project.id) return;
    var prev = state.projectCache[project.id] || {};
    state.projectCache[project.id] = Object.assign({}, prev, project); }

  function renderProfile() { var p = state.profile;
    if (!p) return;
    var titleLine = $("#hero-title-line");
    var heroName = $("#hero-name");
    var heroTagline = $("#hero-tagline");
    var heroBio = $("#hero-bio");
    var heroStudio = $("#hero-studio");
    var heroEmail = $("#hero-email");
    var heroEmailNote = $("#hero-email-note");
    var brandName = $("#brand-name");
    var brandSeal = $("#brand-seal");
    var brandStudio = $("#brand-studio");
    var footerTitle = $("#footer-title");
    var footerNote = $("#footer-note");
    if (titleLine) titleLine.textContent = p.title || "";
    if (heroName) heroName.textContent = p.name || "";
    if (heroTagline) heroTagline.textContent = p.tagline || "";
    if (heroBio) heroBio.textContent = p.bio || "";
    if (heroStudio) heroStudio.textContent = p.studio || "";
    if (heroEmail) heroEmail.textContent = p.contactEmail || "";
    if (heroEmailNote) heroEmailNote.textContent = p.contactEmailNote ? " · " + p.contactEmailNote : "";
    if (brandName) brandName.textContent = p.name || "顾问工作台";
    if (brandSeal) brandSeal.textContent = p.name ? p.name.slice(0, 1) : "研";
    if (brandStudio) brandStudio.textContent = p.studio || "";
    if (footerTitle) footerTitle.textContent = p.studio || "";
    if (footerNote) footerNote.textContent = (p.location ? p.location + " · " : "") + "离线演示页面 · 数据来自本地模拟服务";
    var footerSeal = $(".footer-seal");
    if (footerSeal) footerSeal.textContent = p.name ? p.name.slice(0, 1) : "研";
    var metricsEl = $("#hero-metrics");
    if (metricsEl) { metricsEl.innerHTML = (p.metrics || []).map(function (m) {
          return '<div class="hero-metric"><dt>' + esc(m.label) + "</dt><dd>" + esc(m.value) + "</dd></div>"; }).join(""); }
    var demoText = $("#demo-notice-text");
    if (demoText) demoText.textContent = p.demoNotice || "";
    var demoEmail = $("#demo-email");
    if (demoEmail) { demoEmail.innerHTML = '演示联系邮箱：<span class="mono">' + esc(p.contactEmail) + "</span> · " + esc(p.contactEmailNote); }
    var weeks = (state.plannerCatalog.calendarWeeks || []).filter(function (w) { return w.selectableAsStart && !w.busy; });
    var availabilityEl = $("#hero-availability");
    if (availabilityEl) { availabilityEl.innerHTML = weeks.length ? weeks.slice(0, 3).map(function (w) { return ('<span class="avail-chip">' +
                esc(w.label) + '<span class="mono">' + esc(String(w.week).replace(/^\d{4}-/, "")) + "</span></span>"); }).join("")
        : '<span class="avail-chip">近期档期已满</span>'; }
    var statusEl = $("#hero-availability-status");
    if (statusEl) statusEl.textContent = weeks.length ? "近期 " + weeks.length + " 个空闲可约" : "近期档期已满";
    var sideEmail = $("#side-email");
    if (sideEmail) sideEmail.textContent = p.contactEmail || "";
    var sideEmailNote = $("#side-email-note");
    if (sideEmailNote) sideEmailNote.textContent = p.contactEmailNote ? p.contactEmailNote + "。" : "";
    var sideDemoNote = $("#side-demo-note");
    if (sideDemoNote) sideDemoNote.textContent = p.demoNotice || ""; }

  /* ---------- 目录检索 / 筛选 / 排序 ---------- */

  function persistCatalogView() { writeSession("catalogView", { query: state.catalog.query, category: state.catalog.category,
      sortBy: state.catalog.sortBy, favoritesOnly: state.catalog.favoritesOnly }); }

  function renderCategoryOptions() { var wrap = $("#category-filter");
    if (!wrap) return;
    wrap.innerHTML = state.categories.map(function (c) { var active = state.catalog.category === c.id;
        return ('<button type="button" class="cat-chip" data-testid="category-option" data-category="' + esc(c.id) +
          '" data-action="set-category" aria-pressed="' + (active ? "true" : "false") + '" data-active="' + (active ? "true" : "false") + '">' +
          esc(c.label) + "</button>"); }).join(""); }

  function renderSortOptions() { var select = $("#sort-control");
    if (!select) return;
    select.innerHTML = state.sortOptions.map(function (o) { return '<option value="' + esc(o.id) + '">' + esc(o.label) + "</option>"; }).join("");
    select.value = state.catalog.sortBy; }

  function syncToolbarControls() { $$('[data-testid="category-option"]').forEach(function (btn) {
      var active = btn.getAttribute("data-category") === state.catalog.category;
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      btn.setAttribute("data-active", active ? "true" : "false"); });
    var favFilter = $("#favorite-filter");
    if (favFilter) { favFilter.setAttribute("aria-pressed", state.catalog.favoritesOnly ? "true" : "false");
      favFilter.setAttribute("data-active", state.catalog.favoritesOnly ? "true" : "false"); }
    var sortSelect = $("#sort-control");
    if (sortSelect && sortSelect.value !== state.catalog.sortBy) sortSelect.value = state.catalog.sortBy;
    var searchInput = $("#search-input");
    if (searchInput && searchInput.value !== state.catalog.query) searchInput.value = state.catalog.query;
    var clearBtn = $("#search-clear");
    if (clearBtn) clearBtn.hidden = !state.catalog.query; }

  function updateSearchSummary() { var el = $("#search-summary");
    if (!el) return;
    if (state.catalogError) { el.innerHTML = "<span>目录加载失败：" + esc(state.catalogError) + "</span>";
      return; }
    if (!state.catalogLoaded) { el.innerHTML = '<span class="mini-spinner" aria-hidden="true"></span><span>正在加载项目与实测手记…</span>';
      return; }
    var q = state.catalog.query.trim();
    if (state.catalogLoading) { el.innerHTML = '<span class="mini-spinner" aria-hidden="true"></span><span>' +
        (q ? "正在检索「" + esc(q) + "」…" : "正在更新筛选结果…") + "</span>";
      return; }
    var parts = ["共找到 <strong>" + state.projects.length + "</strong> 份方案", "<strong>" + state.articles.length + "</strong> 篇手记"];
    if (q) parts.push("关键词「<strong>" + esc(q) + "</strong>」");
    if (state.catalog.category !== "all") { var cat = state.categories.find(function (c) { return c.id === state.catalog.category; });
      if (cat) parts.push("方向：" + esc(cat.label)); }
    if (state.catalog.favoritesOnly) parts.push("仅已收藏");
    el.innerHTML = parts.join(' <span aria-hidden="true">·</span> '); }

  function setCatalogBusy(loading) { var list = $("#project-list");
    var art = $("#article-list");
    if (list) { list.classList.toggle("is-loading", Boolean(loading && state.catalogLoaded));
      list.setAttribute("aria-busy", loading ? "true" : "false"); }
    if (art) { art.classList.toggle("is-loading", Boolean(loading && state.catalogLoaded));
      art.setAttribute("aria-busy", loading ? "true" : "false"); }
    updateSearchSummary(); }

  function scheduleCatalogRequest(delay) { if (searchDebounceTimer) { clearTimeout(searchDebounceTimer);
      searchDebounceTimer = null; }
    searchDebounceTimer = setTimeout(function () { searchDebounceTimer = null;
      requestCatalog(); }, typeof delay === "number" ? delay : 170); }

  function requestCatalog() { if (!state.boot || !API) return Promise.resolve();
    var seq = ++catalogSeq;
    if (catalogCtrl) catalogCtrl.abort();
    catalogCtrl = new AbortController();
    state.catalogLoading = true;
    state.catalogError = null;
    setCatalogBusy(true);
    var params = { query: state.catalog.query, category: state.catalog.category, sortBy: state.catalog.sortBy,
      favoritesOnly: state.catalog.favoritesOnly, favoriteIds: Array.from(state.favorites) };
    return API.queryCatalog(params, { signal: catalogCtrl.signal }).then(function (data) { if (seq !== catalogSeq) return;
        state.projects = Array.isArray(data.projects) ? data.projects : [];
        state.articles = Array.isArray(data.articles) ? data.articles : [];
        state.projects.forEach(rememberProject);
        state.catalogLoaded = true;
        state.catalogLoading = false;
        state.catalogError = null;
        setCatalogBusy(false);
        renderProjects();
        renderArticles();
        renderCompareBar();
        renderContactAttachment(); }).catch(function (err) { if (err && (err.name === "AbortError" || err.code === "ABORTED")) return;
        if (seq !== catalogSeq) return;
        state.catalogLoading = false;
        state.catalogLoaded = true;
        state.catalogError = (err && err.message) || "目录加载失败，请稍后重试。";
        setCatalogBusy(false);
        renderProjects();
        renderArticles(); }); }

  function skeletonCardsHtml(count) { var out = "";
    for (var i = 0; i < count; i++) { out +=
        '<div class="skeleton-card" aria-hidden="true"><div class="skel-line w-25"></div><div class="skel-line title"></div><div class="skel-line w-100"></div><div class="skel-line w-80"></div><div class="skel-line w-60"></div><div class="skel-line spacer w-40"></div></div>';
    }
    return out; }

  function skeletonArticlesHtml(count) { var out = "";
    for (var i = 0; i < count; i++) { out +=
        '<div class="skeleton-article" aria-hidden="true"><div class="skel-line w-25"></div><div class="skel-line title"></div><div class="skel-line w-80"></div><div class="skel-line w-60"></div></div>';
    }
    return out; }

  function errorCardHtml(title, message, action) { return ('<div class="empty-state" style="grid-column:1/-1">' + "<h3>" + esc(title) + "</h3><p>" +
      esc(message || "请稍后重试。") + '</p><div class="empty-actions"><button type="button" class="btn btn-outline btn-sm" data-action="' + esc(action) +
      '">重新加载</button></div></div>'); }

  function projectCardHtml(p) { return ('<article class="project-card" data-testid="project-card" data-id="' + esc(p.id) + '">' +
      '<div class="card-top"><span class="badge badge-cat">' + esc(p.categoryLabel) + '</span><span class="card-date">' + esc(p.date) +
      "</span></div>" + '<h3 class="card-title">' + esc(p.title) + "</h3>" + '<p class="card-summary">' + esc(p.summary) + "</p>" +
      '<p class="card-scenario"><span class="mini-label">适用场景</span>' + esc(p.scenario) + "</p>" + '<ul class="tag-list">' + (p.tags || [])
        .map(function (t) { return "<li>" + esc(t) + "</li>"; }).join("") + "</ul>" + '<div class="card-metrics"><span>工程复杂度 <span class="mono">' +
      esc(p.depthScore) + "</span> / 100</span><span>" + esc(p.durationHint) + "</span></div>" + '<div class="card-actions">' +
      '<button type="button" class="btn btn-outline btn-sm" data-testid="project-open" data-action="open-project" data-id="' + esc(p.id) +
      '">查看完整方案 <span aria-hidden="true">→</span></button>' + '<div class="card-toggles">' +
      '<button type="button" class="icon-toggle" data-testid="favorite-btn" data-action="toggle-favorite" data-id="' + esc(p.id) +
      '" aria-pressed="false" data-favorited="false" aria-label="收藏项目" title="收藏">' + SVG_HEART + "</button>" +
      '<button type="button" class="icon-toggle" data-testid="compare-toggle" data-action="toggle-compare" data-id="' + esc(p.id) +
      '" aria-pressed="false" data-compared="false" aria-label="加入横向对比" title="加入横向对比">' + SVG_CMP_ADD + SVG_CMP_ADDED + "</button>" +
      "</div></div></article>"); }

  function syncProjectCardStates() { $$('[data-testid="project-card"]').forEach(function (card) { var id = card.getAttribute("data-id");
      var titleEl = card.querySelector(".card-title");
      var title = titleEl ? titleEl.textContent : "项目";
      var favBtn = card.querySelector('[data-testid="favorite-btn"]');
      if (favBtn) { var fav = state.favorites.has(id);
        favBtn.setAttribute("aria-pressed", fav ? "true" : "false");
        favBtn.setAttribute("data-favorited", fav ? "true" : "false");
        favBtn.setAttribute("title", fav ? "取消收藏" : "收藏");
        favBtn.setAttribute("aria-label", (fav ? "取消收藏 " : "收藏 ") + title); }
      var cmpBtn = card.querySelector('[data-testid="compare-toggle"]');
      if (cmpBtn) { var cmp = state.compareIds.indexOf(id) >= 0;
        var atCap = !cmp && state.compareIds.length >= 3;
        cmpBtn.setAttribute("aria-pressed", cmp ? "true" : "false");
        cmpBtn.setAttribute("data-compared", cmp ? "true" : "false");
        cmpBtn.classList.toggle("is-capped", atCap);
        cmpBtn.setAttribute("title", cmp ? "移出对比篮" : atCap ? "最多同时对比 3 份方案" : "加入横向对比");
        cmpBtn.setAttribute("aria-label", (cmp ? "移出对比 " : atCap ? "对比篮已满，无法加入 " : "加入对比 ") + title); } }); }

  function renderProjects() { var list = $("#project-list");
    if (!list) return;
    if (!state.catalogLoaded) { if (!list.children.length) list.innerHTML = skeletonCardsHtml(4);
      renderEmptyState();
      return; }
    if (state.catalogError) { list.innerHTML = errorCardHtml("项目列表加载失败", state.catalogError, "retry-catalog");
      renderEmptyState();
      return; }
    if (!state.projects.length) { list.innerHTML = ""; } else { list.innerHTML = state.projects.map(projectCardHtml).join(""); }
    syncProjectCardStates();
    renderEmptyState(); }

  function articleCardHtml(article, index) { return ('<article class="article-card" data-testid="article-card" data-id="' + esc(article.id) + '">' +
      '<span class="article-index" aria-hidden="true">' + String(index + 1).padStart(2, "0") + "</span>" + '<div class="article-main">' +
      '<div class="article-meta"><span>' + esc(article.date) + "</span><span aria-hidden=\"true\">·</span><span>" + esc(article.readingMinutes) +
      " 分钟阅读</span><span aria-hidden=\"true\">·</span>" + '<span class="badge badge-cat">' + esc(article.category) + "</span></div>" +
      '<h3 class="article-title">' + esc(article.title) + "</h3>" + '<p class="article-summary">' + esc(article.summary) + "</p>" +
      '<ul class="article-tags">' + (article.tags || []).map(function (t) { return "<li>" + esc(t) + "</li>"; }).join("") + "</ul></div>" +
      '<div class="article-side">' +
      '<button type="button" class="btn btn-outline btn-sm article-open" data-testid="article-open" data-action="open-article" data-id="' +
      esc(article.id) + '">阅读全文 <span aria-hidden="true">→</span></button>' + "</div></article>"); }

  function renderArticles() { var list = $("#article-list");
    var hint = $("#article-empty-hint");
    if (!list) return;
    if (!state.catalogLoaded) { if (!list.children.length) list.innerHTML = skeletonArticlesHtml(4);
      if (hint) hint.hidden = true;
      return; }
    if (state.catalogError) { list.innerHTML = errorCardHtml("实测手记加载失败", state.catalogError, "retry-catalog");
      if (hint) hint.hidden = true;
      return; }
    if (!state.articles.length) { list.innerHTML = "";
      if (hint) { hint.hidden = state.projects.length === 0;
        hint.textContent = state.projects.length ? "没有匹配的实测手记；可以尝试更宽泛的关键词或清除搜索条件。" : ""; }
      return; }
    if (hint) hint.hidden = true;
    list.innerHTML = state.articles.map(articleCardHtml).join(""); }

  function renderEmptyState() { var el = $("#empty-state");
    if (!el) return;
    if (!state.catalogLoaded || state.catalogError || state.projects.length > 0) { el.hidden = true;
      el.innerHTML = "";
      return; }
    var q = state.catalog.query.trim();
    var hasArticles = state.articles.length > 0;
    var actions = [];
    if (q) actions.push('<button type="button" class="btn btn-primary btn-sm" data-action="clear-search">清除搜索词</button>');
    if (state.catalog.category !== "all") {
      actions.push('<button type="button" class="btn btn-outline btn-sm" data-action="reset-category">查看全部方向</button>'); }
    if (state.catalog.favoritesOnly) {
      actions.push('<button type="button" class="btn btn-outline btn-sm" data-action="disable-favorites-only">关闭只看已收藏</button>'); }
    if (!actions.length) actions.push('<button type="button" class="btn btn-outline btn-sm" data-action="reset-filters">重置筛选条件</button>');
    if (actions.length > 1) actions.push('<button type="button" class="btn btn-ghost btn-sm" data-action="reset-filters">重置全部筛选</button>');
    var title;
    var desc;
    if (state.catalog.favoritesOnly) { title = "收藏夹里还没有可选方案";
      desc = "先在项目卡片上点亮收藏按钮，或关闭「只看已收藏」查看全部代表方案。"; } else if (q) { title = "没有找到匹配的方案";
      desc = hasArticles ? "项目列表暂无匹配，但下方仍有匹配的实测手记可以继续阅读。": "换一个更宽泛的关键词，或从下面的建议词重新开始检索。"; } else { title = "当前筛选条件下没有方案";
      desc = "试试重置筛选条件，或从下面的建议词重新开始检索。"; }
    el.hidden = false;
    el.innerHTML = '<div class="empty-state-icon" aria-hidden="true">' + SVG_EMPTY_SEARCH + "</div>" + "<h3>" + esc(title) + "</h3><p>" + esc(desc) +
      '</p><div class="empty-actions">' + actions.join("") + '</div><div class="suggestion-row"><span>试试这些关键词：</span>' +
      SEARCH_SUGGESTIONS.map(function (s) { return ('<button type="button" class="suggestion-chip" data-action="apply-suggestion" data-query="' +
          esc(s) + '">' + esc(s) + "</button>"); }).join("") + "</div>"; }

  function clearSearch() { if (!state.catalog.query) return;
    state.catalog.query = "";
    if (searchDebounceTimer) { clearTimeout(searchDebounceTimer);
      searchDebounceTimer = null; }
    var input = $("#search-input");
    if (input) { input.value = "";
      try { input.focus({ preventScroll: true }); } catch (_err) { input.focus(); } }
    var clearBtn = $("#search-clear");
    if (clearBtn) clearBtn.hidden = true;
    persistCatalogView();
    requestCatalog(); }

  function setCategory(id) { if (!id || state.catalog.category === id) return;
    state.catalog.category = id;
    syncToolbarControls();
    persistCatalogView();
    requestCatalog(); }

  function toggleFavoritesOnly() { state.catalog.favoritesOnly = !state.catalog.favoritesOnly;
    syncToolbarControls();
    persistCatalogView();
    requestCatalog(); }

  function resetFilters() { state.catalog.category = "all";
    state.catalog.favoritesOnly = false;
    state.catalog.query = "";
    if (searchDebounceTimer) { clearTimeout(searchDebounceTimer);
      searchDebounceTimer = null; }
    var input = $("#search-input");
    if (input) input.value = "";
    syncToolbarControls();
    persistCatalogView();
    requestCatalog(); }

  function applySuggestion(query) { if (!query) return;
    state.catalog.query = query;
    state.catalog.category = "all";
    state.catalog.favoritesOnly = false;
    if (searchDebounceTimer) { clearTimeout(searchDebounceTimer);
      searchDebounceTimer = null; }
    var input = $("#search-input");
    if (input) input.value = query;
    syncToolbarControls();
    persistCatalogView();
    requestCatalog(); }

  /* ---------- 收藏 / 对比 ---------- */

  function toggleFavorite(id) { if (!id) return;
    var info = state.projectCache[id];
    var title = info ? info.title : id;
    if (state.favorites.has(id)) { state.favorites.delete(id);
      showToast("已取消收藏：" + title); } else { state.favorites.add(id);
      showToast("已收藏：" + title); }
    writeStore("favorites", Array.from(state.favorites));
    syncProjectCardStates();
    syncDetailActions();
    if (state.catalog.favoritesOnly) requestCatalog(); }

  function persistWorkbench() { writeStore("favorites", Array.from(state.favorites));
    writeStore("compare", state.compareIds.slice());
    if (state.planner) { writeStore("planner", { modeId: state.planner.modeId, addonIds: state.planner.addonIds.slice(),
        scaleId: state.planner.scaleId, startWeek: state.planner.startWeek }); } }

  function workbenchSnapshot() { return { compareIds: state.compareIds.slice(), planner: state.planner ? { modeId: state.planner.modeId,
            addonIds: state.planner.addonIds.slice(), scaleId: state.planner.scaleId, startWeek: state.planner.startWeek }: null }; }

  function initHistory() { state.history = { stack: [workbenchSnapshot()], index: 0 };
    updateHistoryButtons(); }

  function updateHistoryButtons() { var undo = $("#workbench-undo");
    var redo = $("#workbench-redo");
    if (undo) undo.disabled = state.history.index <= 0;
    if (redo) redo.disabled = state.history.index >= state.history.stack.length - 1; }

  function commitWorkbenchChange() { if (!state.history.stack.length) { initHistory();
      return; }
    var snap = workbenchSnapshot();
    var current = state.history.stack[state.history.index];
    if (current && JSON.stringify(current) === JSON.stringify(snap)) { updateHistoryButtons();
      return; }
    var stack = state.history.stack.slice(0, state.history.index + 1);
    stack.push(snap);
    if (stack.length > 80) stack.shift();
    state.history = { stack: stack, index: stack.length - 1 };
    updateHistoryButtons(); }

  function restoreWorkbenchSnapshot(snap) { if (!snap) return;
    state.compareIds = Array.isArray(snap.compareIds) ? snap.compareIds.slice(0, 3) : [];
    if (snap.planner) { state.planner = { modeId: snap.planner.modeId,
        addonIds: Array.isArray(snap.planner.addonIds) ? snap.planner.addonIds.slice() : [], scaleId: snap.planner.scaleId,
        startWeek: snap.planner.startWeek }; }
    persistWorkbench();
    syncPlannerControlStates();
    syncCalendarStates();
    syncProjectCardStates();
    syncDetailActions();
    renderCompareBar();
    if (state.compareOpen) { if (!state.compareIds.length) closeComparePanel();
      else loadComparePanel(); }
    requestPlanEvaluation(); }

  function undoWorkbench() { if (state.history.index <= 0) return;
    state.history.index -= 1;
    restoreWorkbenchSnapshot(state.history.stack[state.history.index]);
    updateHistoryButtons();
    showToast("已撤销上一步工作台操作"); }

  function redoWorkbench() { if (state.history.index >= state.history.stack.length - 1) return;
    state.history.index += 1;
    restoreWorkbenchSnapshot(state.history.stack[state.history.index]);
    updateHistoryButtons();
    showToast("已重做工作台操作"); }

  function toggleCompare(id) { if (!id) return;
    var idx = state.compareIds.indexOf(id);
    if (idx >= 0) { state.compareIds.splice(idx, 1);
      commitWorkbenchChange();
      persistWorkbench();
      syncProjectCardStates();
      syncDetailActions();
      renderCompareBar();
      if (state.compareOpen) { if (!state.compareIds.length) closeComparePanel();
        else loadComparePanel(); }
      showToast("已移出对比篮");
      return; }
    if (state.compareIds.length >= 3) { showToast("最多同时对比 3 份方案，请先移除一项再添加");
      flashCompareBar();
      return; }
    state.compareIds.push(id);
    commitWorkbenchChange();
    persistWorkbench();
    syncProjectCardStates();
    syncDetailActions();
    renderCompareBar();
    if (state.compareOpen) loadComparePanel();
    showToast("已加入对比篮（" + state.compareIds.length + "/3）"); }

  function removeCompare(id) { var idx = state.compareIds.indexOf(id);
    if (idx < 0) return;
    state.compareIds.splice(idx, 1);
    commitWorkbenchChange();
    persistWorkbench();
    syncProjectCardStates();
    syncDetailActions();
    renderCompareBar();
    if (state.compareOpen) { if (!state.compareIds.length) closeComparePanel();
      else loadComparePanel(); } }

  function clearCompare() { if (!state.compareIds.length) return;
    state.compareIds = [];
    commitWorkbenchChange();
    persistWorkbench();
    syncProjectCardStates();
    syncDetailActions();
    renderCompareBar();
    if (state.compareOpen) closeComparePanel();
    showToast("已清空对比篮"); }

  function flashCompareBar() { var bar = $("#compare-bar");
    if (!bar) return;
    bar.classList.remove("is-flashing");
    void bar.offsetWidth;
    bar.classList.add("is-flashing");
    setTimeout(function () { bar.classList.remove("is-flashing"); }, 450); }

  function renderCompareBar() { var bar = $("#compare-bar");
    if (!bar) return;
    var ids = state.compareIds;
    var has = ids.length > 0;
    bar.hidden = !has;
    document.body.classList.toggle("has-compare-bar", has);
    if (!has) { bar.innerHTML = "";
      return; }
    var chips = ids.map(function (id, index) { var project = state.projectCache[id];
        var title = project ? project.title : id;
        return ('<span class="compare-chip" data-compare-chip="' + esc(id) + '"><span class="compare-chip-idx">' + (index + 1) +
          '</span><span class="compare-chip-title">' + esc(title) +
          '</span><button type="button" class="chip-remove" data-action="remove-compare" data-id="' + esc(id) + '" aria-label="将 ' + esc(title) +
          ' 移出对比篮">×</button></span>'); }).join("");
    bar.innerHTML = '<div class="compare-bar-inner">' + '<span class="compare-bar-label">对比篮 <span class="mono">' + ids.length + '/3</span></span>' +
      '<div class="compare-chips">' + chips + "</div>" + '<div class="compare-bar-actions">' +
      '<button type="button" class="btn btn-primary btn-sm" data-testid="compare-open" data-action="compare-open">打开横向对比 <span aria-hidden="true">→</span></button>' +
      '<button type="button" class="btn btn-ghost btn-sm" data-testid="compare-clear" data-action="compare-clear">清空</button>' + "</div></div>"; }

  /* ---------- 横向对比面板（原生 SVG 雷达图 + 并排表格） ---------- */

  function buildRadarSvg(projects, axes) { var W = 420;
    var H = 320;
    var cx = W / 2;
    var cy = 156;
    var R = 88;
    var labelR = 116;
    var count = axes.length || 1;
    function angleAt(i) { return -Math.PI / 2 + (i * 2 * Math.PI) / count; }
    function pointAt(i, radius) { return [cx + Math.cos(angleAt(i)) * radius, cy + Math.sin(angleAt(i)) * radius]; }
    var parts = [];
    [0.25, 0.5, 0.75, 1].forEach(function (ratio) { var pts = axes.map(function (_axis, i) { return pointAt(i, R * ratio).map(function (n) {
              return n.toFixed(1); }).join(","); }).join(" ");
      parts.push('<polygon class="radar-grid-ring" points="' + pts + '"></polygon>'); });
    axes.forEach(function (axis, i) { var pt = pointAt(i, R);
      parts.push('<line class="radar-axis-line" x1="' + cx + '" y1="' + cy + '" x2="' + pt[0].toFixed(1) + '" y2="' + pt[1].toFixed(1) + '"></line>');
      var lp = pointAt(i, labelR);
      var cos = Math.cos(angleAt(i));
      var sin = Math.sin(angleAt(i));
      var anchor = "middle";
      if (cos > 0.35) anchor = "start";
      else if (cos < -0.35) anchor = "end";
      var dy = i === 0 ? -5 : sin > 0.35 ? 13 : 4;
      parts.push('<text class="radar-axis-label" x="' + lp[0].toFixed(1) + '" y="' + (lp[1] + dy).toFixed(1) + '" text-anchor="' + anchor + '">' +
          esc(axis) + "</text>"); });
    projects.forEach(function (project, index) { var metrics = project.metrics || {};
      var values = axes.map(function (axis) { return Math.max(0, Math.min(100, Number(metrics[axis]) || 0)); });
      var pts = values.map(function (value, i) { return pointAt(i, (value / 100) * R).map(function (n) { return n.toFixed(1); }).join(","); })
        .join(" ");
      parts.push('<polygon class="radar-area series-' + (index + 1) + '" points="' + pts + '"></polygon>');
      values.forEach(function (value, i) { var p = pointAt(i, (value / 100) * R);
        parts.push('<circle class="radar-dot series-' + (index + 1) + '" cx="' + p[0].toFixed(1) + '" cy="' + p[1].toFixed(1) + '" r="3.3"><title>' +
            esc(project.title) + " · " + esc(axes[i]) + "：" + value + "</title></circle>"); }); });
    var aria = "四维能力对比图：" + projects.map(function (p) { return p.title; }).join("、");
    return ('<svg data-testid="compare-chart" class="compare-chart" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="' + esc(aria) + '">' +
      parts.join("") + "</svg>"); }

  function buildCompareTable(projects, axes) { var rows = [];
    var headCells = projects.map(function (p, i) { return ('<th scope="col"><span class="series-tag series-' + (i + 1) + '"></span>' + esc(p.title) +
          "</th>"); }).join("");
    rows.push('<tr><th scope="row" class="row-label">业务方向</th>' + projects.map(function (p) {
            return "<td>" + esc(p.categoryLabel || p.category || "—") + "</td>"; }).join("") + "</tr>");
    rows.push('<tr><th scope="row" class="row-label">更新时间</th>' + projects.map(function (p) {
            return '<td class="mono">' + esc(p.date || "—") + "</td>"; }).join("") + "</tr>");
    rows.push('<tr><th scope="row" class="row-label">交付周期</th>' + projects.map(function (p) { return "<td>" + esc(p.durationHint || "—") + "</td>"; })
          .join("") + "</tr>");
    var numericRows = [{ label: "工程复杂度", get: function (p) { return p.depthScore; } }].concat(axes.map(function (axis) { return { label: axis,
          get: function (p) { return p.metrics ? p.metrics[axis] : null; } }; }));
    numericRows.forEach(function (row) { var values = projects.map(function (p) { var raw = row.get(p);
        if (raw === null || raw === undefined || isNaN(Number(raw))) return null;
        return Math.max(0, Math.min(100, Number(raw))); });
      var numericVals = values.filter(function (v) { return v !== null; });
      var best = numericVals.length ? Math.max.apply(null, numericVals) : null;
      rows.push('<tr><th scope="row" class="row-label">' + esc(row.label) + "</th>" + projects.map(function (_p, i) { var v = values[i];
              if (v === null) return "<td>—</td>";
              var isBest = projects.length > 1 && best !== null && v === best;
              return ('<td><div class="metric-cell"><div class="metric-cell-top"><span class="metric-value">' + esc(v) + "</span>" +
                (isBest ? '<span class="best-badge">领先</span>' : "") + '</div><div class="metric-bar"><span class="series-' + (i + 1) +
                '" style="width:' + v + '%"></span></div></div></td>'); }).join("") + "</tr>"); });
    rows.push('<tr><th scope="row" class="row-label">适用场景</th>' + projects.map(function (p) { return "<td>" + esc(p.scenario || "—") + "</td>"; })
          .join("") + "</tr>");
    rows.push('<tr><th scope="row" class="row-label">核心交付</th>' + projects.map(function (p) { return ('<td><ul class="compare-cell-list">' +
              (p.deliverables || []).map(function (d) { return "<li>" + esc(d) + "</li>"; }).join("") + "</ul></td>"); }).join("") + "</tr>");
    rows.push('<tr><th scope="row" class="row-label">技术标签</th>' + projects.map(function (p) { return ('<td><div class="compare-tags">' +
              (p.tags || []).map(function (t) { return "<span>" + esc(t) + "</span>"; }).join("") + "</div></td>"); }).join("") + "</tr>");
    return ('<table class="compare-table"><thead><tr><th scope="col" class="row-label">对比维度</th>' + headCells + "</tr></thead><tbody>" +
      rows.join("") + "</tbody></table>"); }

  function renderComparePanel() { var content = $("#compare-content");
    if (!content) return;
    var titleEl = $("#compare-title");
    var subEl = $("#compare-subtitle");
    var projects = state.compareIds.map(function (id) { return state.projectCache[id]; }).filter(Boolean);
    if (titleEl) titleEl.textContent = "方案横向对比 · " + state.compareIds.length + " 份";
    if (subEl) { subEl.textContent = state.compareLoading ? "正在读取方案详情…": state.compareError ? "部分方案详情加载失败": "量化维度原生矢量图 + 并排差异表；能力评分为 0–100 的工程评估分"; }
    if (state.compareError) { content.innerHTML = '<div class="compare-empty">' + esc(state.compareError) +
        '<div class="compare-empty-action"><button type="button" class="btn btn-outline btn-sm" data-action="retry-compare">重试加载</button></div></div>';
      return; }
    if (!projects.length) { content.innerHTML = '<div class="compare-loading">' + (state.compareLoading ? "正在加载对比方案…" : "暂无可对比方案") + "</div>";
      return; }
    var axes = projects[0].radarAxes && projects[0].radarAxes.length ? projects[0].radarAxes.slice(): Object.keys(projects[0].metrics || {});
    var legendHtml = projects.map(function (p, i) { return ('<span class="legend-item"><span class="legend-swatch series-' + (i + 1) +
          '"></span><span class="legend-name">' + esc(p.title) + "</span></span>"); }).join("");
    content.innerHTML = '<section class="chart-card" aria-label="量化能力维度对比图">' +
      '<div class="chart-head"><h3>量化能力维度（满分 100）</h3><div class="chart-legend">' + legendHtml + '</div></div><div class="chart-scroll">' +
      buildRadarSvg(projects, axes) + "</div></section>" + '<section aria-label="方案并排对比表"><div class="compare-table-wrap">' +
      buildCompareTable(projects, axes) + "</div></section>" + (state.compareLoading ? '<div class="compare-loading">正在补齐其余方案详情…</div>' : ""); }

  function focusCompareDialog() { var dialog = $("#compare-panel");
    if (!dialog) return;
    if (dialog.contains(document.activeElement)) return;
    var closeBtn = $("#compare-close");
    try { (closeBtn || dialog).focus({ preventScroll: true }); } catch (_err) { (closeBtn || dialog).focus(); } }

  function loadComparePanel() { if (!state.compareOpen) return;
    var ids = state.compareIds.slice();
    var missing = ids.filter(function (id) { return !state.projectCache[id]; });
    var seq = ++state.compareSeq;
    if (state.compareCtrl) state.compareCtrl.abort();
    state.compareCtrl = new AbortController();
    state.compareLoading = missing.length > 0;
    state.compareError = null;
    renderComparePanel();
    if (!missing.length) { focusCompareDialog();
      return; }
    Promise.all(missing.map(function (id) {
        return API.getDetail({ type: "project", id: id }, { signal: state.compareCtrl.signal }).then(function (resp) {
          if (resp && resp.item) rememberProject(resp.item); }); })).then(function () { if (seq !== state.compareSeq) return;
        state.compareLoading = false;
        renderComparePanel();
        renderCompareBar();
        renderContactAttachment();
        focusCompareDialog(); }).catch(function (err) { if (err && (err.name === "AbortError" || err.code === "ABORTED")) return;
        if (seq !== state.compareSeq) return;
        state.compareLoading = false;
        state.compareError = (err && err.message) || "对比方案详情加载失败";
        renderComparePanel(); }); }

  function openComparePanel() { if (!state.compareIds.length) { showToast("请先选择至少 1 份方案加入对比篮");
      return; }
    clearToast();
    state.compareOpen = true;
    state.compareOrigin = document.activeElement && document.activeElement !== document.body ? document.activeElement: $("#compare-open");
    var layer = $("#compare-layer");
    if (layer) layer.hidden = false;
    document.documentElement.classList.add("modal-open");
    loadComparePanel(); }

  function closeComparePanel() { if (!state.compareOpen) return;
    state.compareOpen = false;
    var layer = $("#compare-layer");
    if (layer) layer.hidden = true;
    document.documentElement.classList.remove("modal-open");
    if (state.compareCtrl) { state.compareCtrl.abort();
      state.compareCtrl = null; }
    var origin = state.compareOrigin;
    state.compareOrigin = null;
    if (origin && document.contains(origin) && typeof origin.focus === "function" && !origin.disabled) { try { origin.focus({ preventScroll: true });
      } catch (_err) {} } else { var fallback = $('[data-testid="compare-open"]');
      if (fallback && !fallback.closest("[hidden]")) { try { fallback.focus({ preventScroll: true }); } catch (_err) {} } } }

  /* ---------- 排期与预算测算 ---------- */

  function sanitizePlanner(candidate, catalog, defaultPlan) { var base = defaultPlan && typeof defaultPlan === "object" ? defaultPlan : {};
    var c = candidate && typeof candidate === "object" ? candidate : {};
    var modes = catalog.modes || [];
    var scales = catalog.scales || [];
    var addons = catalog.addons || [];
    var weeks = catalog.calendarWeeks || [];
    var fallbackMode = modes.find(function (m) { return m.id === base.modeId; }) || modes[0];
    var fallbackScale = scales.find(function (s) { return s.id === base.scaleId; }) || scales[0];
    var fallbackWeek = weeks.find(function (w) { return w.week === base.startWeek && w.selectableAsStart; }) || weeks.find(function (w) {
        return w.selectableAsStart; });
    var modeId = modes.some(function (m) { return m.id === c.modeId; }) ? c.modeId: fallbackMode ? fallbackMode.id: "";
    var scaleId = scales.some(function (s) { return s.id === c.scaleId; }) ? c.scaleId: fallbackScale ? fallbackScale.id: "";
    var rawAddons = Array.isArray(c.addonIds) ? c.addonIds : Array.isArray(base.addonIds) ? base.addonIds : [];
    var chosen = new Set(rawAddons);
    var addonIds = addons.filter(function (a) { return chosen.has(a.id); }).map(function (a) { return a.id; });
    var startWeek = weeks.some(function (w) { return w.week === c.startWeek && w.selectableAsStart; }) ? c.startWeek: fallbackWeek ? fallbackWeek.week
      : "";
    return { modeId: modeId, addonIds: addonIds, scaleId: scaleId, startWeek: startWeek }; }

  function plannerPayload() { var p = state.planner || {};
    return { modeId: p.modeId, addonIds: Array.isArray(p.addonIds) ? p.addonIds.slice() : [], scaleId: p.scaleId, startWeek: p.startWeek }; }

  function plannerKey(plan) { var p = plan || {};
    return JSON.stringify({ modeId: p.modeId, addonIds: Array.isArray(p.addonIds) ? p.addonIds.slice() : [], scaleId: p.scaleId,
      startWeek: p.startWeek }); }

  function renderPlannerControls() { var modes = state.plannerCatalog.modes;
    var addons = state.plannerCatalog.addons;
    var scales = state.plannerCatalog.scales;
    var calendarWeeks = state.plannerCatalog.calendarWeeks;
    var typeList = $("#est-type-list");
    if (typeList) { typeList.innerHTML = modes.map(function (m) { return (
            '<button type="button" class="mode-option" data-testid="est-type" data-action="set-mode" data-id="' + esc(m.id) +
            '" aria-pressed="false" data-active="false">' + '<span class="mode-head"><span class="mode-label">' + esc(m.label) +
            '</span><span class="mode-weeks">' + esc(m.baseWeeks) + " 周</span></span>" + '<span class="mode-desc">' + esc(m.description) + "</span>" +
            '<span class="mode-price">基准预算 ¥' + esc(m.baseMinK) + "k–" + esc(m.baseMaxK) + "k</span></button>"); }).join(""); }
    var addonList = $("#est-addon-list");
    if (addonList) { addonList.innerHTML = addons.map(function (a) { return (
            '<button type="button" class="addon-option" data-testid="est-addon" data-action="toggle-addon" data-id="' + esc(a.id) +
            '" aria-pressed="false" data-active="false">' + '<span class="addon-check" aria-hidden="true"></span>' +
            '<span class="addon-body"><span class="addon-label">' + esc(a.label) + '</span><span class="addon-meta">+' + esc(a.addWeeks) + " 周 · +¥" +
            esc(a.addMinK) + "k–" + esc(a.addMaxK) + "k</span></span></button>"); }).join(""); }
    var scaleSelect = $("#est-scale");
    if (scaleSelect) { scaleSelect.innerHTML = scales.map(function (s) { return ('<option value="' + esc(s.id) + '">' + esc(s.label) + "（周期 " +
            (s.weekDelta >= 0 ? "+" : "") + esc(s.weekDelta) + " 周 · 预算 ×" + esc(s.priceMultiplier) + "）</option>"); }).join(""); }
    var weekWrap = $("#est-start-week");
    if (weekWrap) { weekWrap.innerHTML = calendarWeeks.map(function (w, i) { var selectable = Boolean(w.selectableAsStart);
          var tag = selectable ? "button" : "div";
          var attrs = selectable ? 'type="button" data-week="' + esc(w.week) +
              '" data-action="set-start-week" aria-pressed="false" data-active="false" title="' + esc(w.busy ? w.busyReason : "点击设为期望启动周") + '"'
            : 'title="仅作后续排期跨度参考"';
          var aria = w.week + " " + w.label + (w.busy ? "（已占用：" + w.busyReason + "）": selectable ? "（可设为期望启动周）": "（仅作后续跨度参考，不可选启动）");
          return ("<" + tag + ' class="week-cell' + (w.busy ? " is-busy" : "") + (selectable ? "" : " is-future") + '" data-week-index="' + i +
            '" data-week-id="' + esc(w.week) + '" ' + attrs + ' aria-label="' + esc(aria) + '"><span class="week-code">' +
            esc(String(w.week).replace(/^\d{4}-/, "")) + '</span><span class="week-label">' + esc(w.label) + "</span>" +
            (w.busy ? '<span class="week-flag">占用</span>' : "") + "</" + tag + ">"); }).join(""); }
    var calendarFoot = $("#calendar-foot");
    if (calendarFoot) { var busy = calendarWeeks.filter(function (w) { return w.busy; });
      calendarFoot.innerHTML = '<div class="calendar-legend">' + '<span class="legend-item"><span class="legend-dot"></span>可选启动（前 8 周）</span>' +
        '<span class="legend-item"><span class="legend-dot is-busy"></span>已占用档期</span>' +
        '<span class="legend-item"><span class="legend-dot is-span"></span>当前方案跨度</span>' + "</div>" + (busy.length
          ? '<p class="calendar-busy-list"><strong>已占用：</strong>' + busy.map(function (w) {
                return esc(w.label) + "（" + esc(w.week) + "，" + esc(w.busyReason) + "）"; }).join("；") + "</p>": ""); }
    syncPlannerControlStates();
    syncCalendarStates(); }

  function syncPlannerControlStates() { var p = state.planner;
    if (!p) return;
    $$('[data-testid="est-type"]').forEach(function (btn) { var active = btn.getAttribute("data-id") === p.modeId;
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      btn.setAttribute("data-active", active ? "true" : "false"); });
    $$('[data-testid="est-addon"]').forEach(function (btn) { var active = p.addonIds.indexOf(btn.getAttribute("data-id")) >= 0;
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      btn.setAttribute("data-active", active ? "true" : "false"); });
    var scaleSelect = $("#est-scale");
    if (scaleSelect && scaleSelect.value !== p.scaleId) scaleSelect.value = p.scaleId; }

  function syncCalendarStates() { var p = state.planner;
    if (!p) return;
    var cal = state.plannerCatalog.calendarWeeks;
    var startIdx = cal.findIndex(function (w) { return w.week === p.startWeek; });
    var total = state.planResult && state.planResult.totalWeeks ? Number(state.planResult.totalWeeks) : 0;
    $$("#est-start-week [data-week-index]").forEach(function (cell) { var idx = Number(cell.getAttribute("data-week-index"));
      var w = cal[idx];
      if (!w) return;
      var selected = w.week === p.startWeek;
      var inSpan = startIdx >= 0 && idx >= startIdx && (total > 0 ? idx < startIdx + total : idx === startIdx);
      cell.classList.toggle("is-selected", selected);
      cell.classList.toggle("is-in-span", inSpan);
      cell.classList.toggle("is-conflict", inSpan && Boolean(w.busy));
      if (cell.tagName === "BUTTON") { cell.setAttribute("aria-pressed", selected ? "true" : "false");
        cell.setAttribute("data-active", selected ? "true" : "false"); } }); }

  function markPlanBusy(loading) { var panel = $("#estimator-result-panel");
    if (panel) panel.classList.toggle("is-calculating", Boolean(loading));
    var pill = $("#plan-loading-pill");
    if (pill) pill.setAttribute("aria-hidden", loading ? "false" : "true"); }

  function requestPlanEvaluation() { if (!state.boot || !state.planner || !API) return Promise.resolve();
    var cfg = plannerPayload();
    var key = plannerKey(cfg);
    var seq = ++state.planSeq;
    if (state.planCtrl) state.planCtrl.abort();
    state.planCtrl = new AbortController();
    state.planLoading = true;
    state.planError = null;
    markPlanBusy(true);
    var promise = API.evaluatePlan(cfg, { signal: state.planCtrl.signal }).then(function (data) { if (seq !== state.planSeq) return;
        state.planResult = data;
        state.planEvalKey = key;
        state.planLoading = false;
        state.planError = null;
        markPlanBusy(false);
        renderPlanResult();
        syncCalendarStates();
        renderContactAttachment(); }).catch(function (err) { if (err && (err.name === "AbortError" || err.code === "ABORTED")) return;
        if (seq !== state.planSeq) return;
        state.planLoading = false;
        state.planError = (err && err.message) || "测算失败，请稍后重试。";
        markPlanBusy(false);
        renderPlanResult();
        syncCalendarStates(); });
    state.planPromise = promise;
    return promise; }

  function findFeasibleStart(currentStartWeek, totalWeeks, calendarWeeks) { var weeks = Array.isArray(calendarWeeks) ? calendarWeeks : [];
    var total = Number(totalWeeks) || 0;
    if (!weeks.length || total <= 0) return null;
    var currentIdx = weeks.findIndex(function (w) { return w.week === currentStartWeek; });
    function isFeasible(idx) { if (idx < 0 || idx + total > weeks.length) return false;
      for (var i = idx; i < idx + total; i++) { if (weeks[i] && weeks[i].busy) return false; }
      return true; }
    var candidates = weeks.map(function (w, idx) { return { w: w, idx: idx }; }).filter(function (x) {
        return x.w && x.w.selectableAsStart && isFeasible(x.idx); });
    if (!candidates.length) return null;
    var after = candidates.filter(function (x) { return x.idx > currentIdx; });
    if (after.length) return after[0];
    return candidates[0]; }

  function renderPlanResult() { var resultEl = $("#est-result");
    var milestonesEl = $("#est-milestones");
    if (!resultEl || !milestonesEl) return;
    var result = state.planResult;
    if (!result) { if (state.planError) { resultEl.innerHTML = '<div class="plan-error-card"><p>' + esc(state.planError) +
          '</p><button type="button" class="btn btn-outline btn-sm" data-action="retry-plan">重新测算</button></div>'; } else { resultEl.innerHTML =
          '<div class="est-skeleton"><div class="skel-line w-40"></div><div class="skel-line title"></div><div class="skel-line w-80"></div><div class="skel-line w-60"></div></div>';
      }
      milestonesEl.innerHTML =
        '<div class="est-skeleton"><div class="skel-line w-40"></div><div class="skel-line w-100"></div><div class="skel-line w-80"></div></div>';
      return; }
    var hasConflict = Boolean(result.conflict && result.conflict.hasConflict);
    var busyWeeks = (result.conflict && result.conflict.busyWeeks) || [];
    var free = hasConflict
      ? findFeasibleStart(result.startWeek || (state.planner && state.planner.startWeek), result.totalWeeks, state.plannerCatalog.calendarWeeks)
      : null;
    var conflictHtml;
    if (hasConflict) { conflictHtml = '<div class="plan-conflict has-conflict">' + '<p class="conflict-title">' + SVG_WARN + "档期冲突：所选启动周撞上已占用周次</p>" +
        (busyWeeks.length ? '<ul class="conflict-list">' + busyWeeks.map(function (b) { return ("<li>" + esc(b.label || b.week) +
                  (b.week && b.week !== "HORIZON_END" ? "（" + esc(b.week) + "）" : "") + "：" + esc(b.reason) + "</li>"); }).join("") + "</ul>": "") +
        (result.conflict && result.conflict.message ? '<p class="conflict-msg">' + esc(result.conflict.message) + "</p>" : "") +
        '<div class="conflict-actions">' + (free
          ? '<button type="button" class="btn btn-warn btn-sm" data-action="shift-free" data-testid="est-shift-free">一键顺延至 ' + esc(free.w.label) +
            "（" + esc(free.w.week) + '）</button><span class="control-hint">保持方案内容不变，仅后移启动周</span>': '<span class="conflict-note">未来 8 个可选启动周内暂无连续 ' +
            esc(result.totalWeeks) + " 周空闲档期，建议减少附加模块或调整规模档位。</span>") + "</div></div>"; } else { conflictHtml =
        '<div class="plan-conflict is-free">' + '<p class="conflict-title">' + SVG_CHECK + "档期无冲突：可带入正式咨询单</p>" + '<p class="conflict-msg">' +
        esc(result.startWeekLabel) + " 起连续 " + esc(result.totalWeeks) + " 周均为空闲档期，" + esc(result.modeLabel) + " 可按时启动。</p></div>"; }
    resultEl.innerHTML = '<div class="plan-summary">' + '<p class="plan-budget-label">参考预算区间</p>' + '<p class="plan-budget-value">¥' +
      esc(result.budgetMinK) + "k – " + esc(result.budgetMaxK) + "k</p>" + '<p class="plan-budget-note">' + esc(result.modeLabel) + " · " +
      esc(result.scaleLabel) + (result.addonLabels && result.addonLabels.length ? " · 叠加 " + esc(result.addonLabels.join("、")) : "") + "</p>" +
      '<dl class="plan-facts">' + "<div><dt>项目总周期</dt><dd><strong>" + esc(result.totalWeeks) + "</strong> 周</dd></div>" +
      "<div><dt>启动 → 收尾</dt><dd>" + esc(result.startWeekLabel) + " → " + esc(result.endWeekLabel) + "</dd></div>" +
      '<div><dt>期望启动周</dt><dd class="mono">' + esc(result.startWeek) + "</dd></div>" + "<div><dt>档期核对范围</dt><dd>" + esc(result.totalWeeks) +
      " 周连续排期</dd></div>" + "</dl></div>" + conflictHtml;
    milestonesEl.innerHTML = '<div class="milestones-head"><h4>MILESTONES / 分阶段里程碑</h4><span>共 ' + esc(result.totalWeeks) + " 周 · " +
      (result.milestones ? result.milestones.length : 0) + " 个阶段</span></div>" + '<ol class="milestone-list">' + (result.milestones || [])
        .map(function (m) { return ('<li class="milestone"><span class="milestone-phase">' + esc(m.phase) + '</span><div><h5>' + esc(m.title) +
            '</h5><p class="milestone-range">' + esc(m.weekRangeLabel) + " · " + esc(m.weeks) + ' 周</p><p class="milestone-deliverable">' +
            esc(m.deliverable) + "</p></div></li>"); }).join("") + "</ol>"; }

  function setPlannerMode(id) { if (!state.planner || !id || state.planner.modeId === id) return;
    if (!state.plannerCatalog.modes.some(function (m) { return m.id === id; })) { return; }
    state.planner.modeId = id;
    commitWorkbenchChange();
    persistWorkbench();
    syncPlannerControlStates();
    syncCalendarStates();
    requestPlanEvaluation(); }

  function toggleAddon(id) { if (!state.planner || !id) return;
    if (!state.plannerCatalog.addons.some(function (a) { return a.id === id; })) { return; }
    var idx = state.planner.addonIds.indexOf(id);
    if (idx >= 0) state.planner.addonIds.splice(idx, 1);
    else state.planner.addonIds.push(id);
    var order = state.plannerCatalog.addons.map(function (a) { return a.id; });
    state.planner.addonIds.sort(function (a, b) { return order.indexOf(a) - order.indexOf(b); });
    commitWorkbenchChange();
    persistWorkbench();
    syncPlannerControlStates();
    requestPlanEvaluation(); }

  function setPlannerScale(id) { if (!state.planner || !id) return;
    if (!state.plannerCatalog.scales.some(function (s) { return s.id === id; })) { syncPlannerControlStates();
      return; }
    if (state.planner.scaleId === id) return;
    state.planner.scaleId = id;
    commitWorkbenchChange();
    persistWorkbench();
    syncPlannerControlStates();
    requestPlanEvaluation(); }

  function setStartWeek(week) { if (!state.planner || !week) return;
    var exists = state.plannerCatalog.calendarWeeks.some(function (w) { return w.week === week && w.selectableAsStart; });
    if (!exists || state.planner.startWeek === week) return;
    state.planner.startWeek = week;
    commitWorkbenchChange();
    persistWorkbench();
    syncPlannerControlStates();
    syncCalendarStates();
    requestPlanEvaluation(); }

  function shiftToFreeStart() { if (!state.planResult || !state.planner) return;
    var free = findFeasibleStart(state.planResult.startWeek || state.planner.startWeek, state.planResult.totalWeeks,
      state.plannerCatalog.calendarWeeks);
    if (!free) { showToast("未来 8 个可选启动周内暂无连续空闲档期");
      return; }
    state.planner.startWeek = free.w.week;
    commitWorkbenchChange();
    persistWorkbench();
    syncPlannerControlStates();
    syncCalendarStates();
    requestPlanEvaluation();
    showToast("已顺延至 " + free.w.label + "（" + free.w.week + "），原方案内容保持不变"); }

  function resetPlanner() { if (!state.defaultPlan) return;
    state.planner = sanitizePlanner(state.defaultPlan, state.plannerCatalog, state.defaultPlan);
    commitWorkbenchChange();
    persistWorkbench();
    syncPlannerControlStates();
    syncCalendarStates();
    requestPlanEvaluation();
    showToast("已重置为默认测算配置"); }

  /* ---------- 合作咨询与方案带入 ---------- */

  function mergeAttachmentIntoMessage(existing, block) { var text = String(existing || "");
    var wrapped = BLOCK_START + "\n" + block + "\n" + BLOCK_END;
    var startIdx = text.indexOf(BLOCK_START);
    var endIdx = startIdx >= 0 ? text.indexOf(BLOCK_END, startIdx + BLOCK_START.length) : -1;
    if (startIdx >= 0 && endIdx > startIdx) { var before = text.slice(0, startIdx);
      var after = text.slice(endIdx + BLOCK_END.length);
      return (before + wrapped + after).replace(/^\s+|\s+$/g, ""); }
    if (!text.trim()) return wrapped;
    return text.replace(/\s+$/, "") + "\n\n" + wrapped; }

  function stripAttachmentBlock(text) { var s = String(text || "");
    var startIdx = s.indexOf(BLOCK_START);
    var endIdx = startIdx >= 0 ? s.indexOf(BLOCK_END, startIdx + BLOCK_START.length) : -1;
    if (startIdx < 0 || endIdx < 0) return s;
    var before = s.slice(0, startIdx).replace(/\s+$/, "");
    var after = s.slice(endIdx + BLOCK_END.length).replace(/^\s+/, "");
    return (before + (before && after ? "\n\n" : "") + after).trim(); }

  function buildAttachmentMessageBlock(titles, result) { var lines = [];
    lines.push("对比项目：" + (titles.length ? titles.join(" / ") : "未选择对比项目"));
    lines.push("排期方案：" + result.modeLabel + "｜" + result.startWeekLabel + "启动（共 " + result.totalWeeks + " 周，参考预算 ¥" + result.budgetMinK + "k–" +
        result.budgetMaxK + "k）");
    lines.push("规模档位：" + result.scaleLabel + (result.addonLabels && result.addonLabels.length ? "；附加模块：" + result.addonLabels.join("、"): "；未叠加附加模块"));
    return lines.join("\n"); }

  function renderContactAttachment() { var box = $("#contact-attachment");
    if (!box) return;
    var att = state.contact.attachment;
    if (!att) { box.hidden = true;
      box.innerHTML = "";
      return; }
    var titles = (att.projectIds || []).map(function (id) { return state.projectCache[id] ? state.projectCache[id].title : null; }).filter(Boolean);
    var r = att.result || {};
    var parts = [];
    parts.push("对比项目：" + (titles.length ? titles.join(" / ") : "暂无可解析项目"));
    if (r.modeLabel) { parts.push("排期：" + r.modeLabel + " · " + (r.startWeekLabel || att.snapshot.startWeek) + "启动 · 共 " + r.totalWeeks + " 周 · ¥" +
          r.budgetMinK + "k–" + r.budgetMaxK + "k"); } else { parts.push("排期快照：" + att.snapshot.startWeek + " 启动"); }
    box.hidden = false;
    box.innerHTML = '<div><strong>已带入工作台方案</strong><div class="attached-meta">' + esc(parts.join("；")) +
      '</div></div><button type="button" class="attached-clear" data-action="clear-attachment">移除带入</button>'; }

  function clearAttachment() { state.contact.attachment = null;
    removeStore("attachment");
    state.contact.message = stripAttachmentBlock(state.contact.message);
    refreshMessageAfterProgrammaticChange();
    renderContactAttachment();
    showToast("已移除带入的方案快照，留言中您自己填写的内容保持不变"); }

  function applyPlanToContact() { if (!state.boot || !state.planner) { showToast("测算配置尚未加载完成");
      return Promise.resolve(); }
    var needEval = !state.planResult || state.planLoading || state.planEvalKey !== plannerKey(plannerPayload());
    var prep = needEval ? requestPlanEvaluation() : Promise.resolve();
    return prep.catch(function () {}).then(function () { var result = state.planResult;
        if (!result) { showToast("排期测算尚未完成，请稍后再试");
          return null; }
        var conflictResolved = false;
        if (result.conflict && result.conflict.hasConflict) { var free = findFeasibleStart(result.startWeek || state.planner.startWeek,
            result.totalWeeks, state.plannerCatalog.calendarWeeks);
          if (!free) { showToast("当前方案在可选档期内无法排开，请先减少模块或调整规模");
            return null; }
          state.planner.startWeek = free.w.week;
          commitWorkbenchChange();
          persistWorkbench();
          syncPlannerControlStates();
          syncCalendarStates();
          conflictResolved = true;
          return requestPlanEvaluation().catch(function () {}).then(function () { var next = state.planResult;
              if (!next || (next.conflict && next.conflict.hasConflict)) { showToast("自动顺延后仍无法消除冲突，请手动调整排期");
                return null; }
              attachPlanAndProjects(next, true);
              return next; }); }
        attachPlanAndProjects(result, conflictResolved);
        return result; }); }

  function attachPlanAndProjects(result, conflictResolved) { var projectIds = state.compareIds.slice();
    var titles = projectIds.map(function (id) { return state.projectCache[id] ? state.projectCache[id].title : id; }).filter(Boolean);
    var snapshot = plannerPayload();
    var attachment = { projectIds: projectIds, snapshot: snapshot, result: { modeLabel: result.modeLabel, scaleLabel: result.scaleLabel,
        addonLabels: (result.addonLabels || []).slice(), startWeek: result.startWeek, startWeekLabel: result.startWeekLabel,
        endWeekLabel: result.endWeekLabel, totalWeeks: result.totalWeeks, budgetMinK: result.budgetMinK, budgetMaxK: result.budgetMaxK } };
    state.contact.attachment = attachment;
    writeStore("attachment", attachment);
    var block = buildAttachmentMessageBlock(titles, result);
    state.contact.message = mergeAttachmentIntoMessage(state.contact.message, block);
    refreshMessageAfterProgrammaticChange();
    renderContactAttachment();
    var contactSection = $("#contact");
    if (contactSection) scrollToEl(contactSection, "start");
    var msgEl = $("#contact-message");
    if (msgEl) { setTimeout(function () { try { msgEl.focus({ preventScroll: true });
          msgEl.setSelectionRange(msgEl.value.length, msgEl.value.length); } catch (_err) {} }, 80); }
    var note = conflictResolved ? "已将档期顺延至 " + result.startWeekLabel + " 并带入当前对比项目与排期方案": "已带入当前对比项目与排期方案";
    if (state.contact.message.trim().length > 500) { showToast(note + "（带入后留言超过 500 字，请精简后再提交）"); } else { showToast(note); } }

  function refreshMessageAfterProgrammaticChange() { var msgEl = $("#contact-message");
    if (msgEl) msgEl.value = state.contact.message;
    persistDraft();
    updateMessageCounter();
    if (state.contact.attempted) { var fresh = validateContact();
      var prevGeneral = state.contact.errors && state.contact.errors._general ? state.contact.errors._general : null;
      var next = Object.assign({}, fresh);
      if (prevGeneral) next._general = prevGeneral;
      state.contact.errors = next;
      renderContactErrors(next); } }

  function persistDraft() { writeStore("draft", { name: state.contact.name, email: state.contact.email, message: state.contact.message }); }

  function updateMessageCounter() { var el = $("#message-count");
    if (!el) return;
    var len = String(state.contact.message || "").trim().length;
    el.textContent = len + " / 500";
    el.classList.toggle("is-over", len > 500);
    el.classList.toggle("is-under", len > 0 && len < 10); }

  function validateContact() { var errors = {};
    var name = String(state.contact.name || "").trim();
    var email = String(state.contact.email || "").trim();
    var message = String(state.contact.message || "").trim();
    if (!name || name.length > 60) errors.name = "请填写有效的姓名或团队称呼（1～60 字）。";
    if (!EMAIL_RE.test(email)) errors.email = "请填写格式正确的回复邮箱地址。";
    if (message.length < 10 || message.length > 500) { errors.message = "合作留言需在 10～500 字之间（当前 " + message.length + " 字）。"; }
    return errors; }

  function renderContactErrors(errors) { var box = $("#contact-error");
    var nameEl = $("#contact-name");
    var emailEl = $("#contact-email");
    var msgEl = $("#contact-message");
    var list = [];
    if (errors.name) list.push(errors.name);
    if (errors.email) list.push(errors.email);
    if (errors.message) list.push(errors.message);
    if (errors._general) list.push(errors._general);
    if (nameEl) nameEl.setAttribute("aria-invalid", errors.name ? "true" : "false");
    if (emailEl) emailEl.setAttribute("aria-invalid", errors.email ? "true" : "false");
    if (msgEl) msgEl.setAttribute("aria-invalid", errors.message ? "true" : "false");
    if (!box) return;
    if (!list.length) { box.hidden = true;
      box.innerHTML = "";
      return; }
    box.hidden = false;
    box.innerHTML = '<p class="form-error-title">请检查以下内容</p><ul>' + list.map(function (text) { return "<li>" + esc(text) + "</li>"; }).join("") +
      "</ul>"; }

  function updateSubmitState() { var btn = $("#contact-submit");
    if (!btn) return;
    if (state.contact.submitting) { btn.disabled = true;
      btn.setAttribute("aria-busy", "true");
      btn.innerHTML = '<span class="btn-spinner" aria-hidden="true"></span>提交中…'; } else { btn.disabled = false;
      btn.removeAttribute("aria-busy");
      btn.textContent = state.contact.receipt ? "再次提交新咨询": state.contact.retryableShown ? "重新提交（内容已保留）": "提交合作咨询单"; }
    var hint = $("#submit-hint");
    if (hint) { hint.textContent = state.contact.submitting ? "正在提交并生成回执，请稍候…": state.contact.receipt ? "本单已受理；如需补充新需求可修改内容后再次提交。"
        : "提交内容会先保存在本地草稿中，刷新不会丢失。"; } }

  function renderReceipt(result) { var el = $("#contact-receipt");
    if (!el) return;
    var received = result.receivedAt ? String(result.receivedAt).replace("T", " ").slice(0, 16) : "";
    el.hidden = false;
    el.innerHTML = '<div class="receipt-head"><div><p class="eyebrow">INQUIRY RECEIPT / 咨询回执</p><p class="receipt-id">' + esc(result.inquiryId) +
      '</p></div><span class="receipt-stamp">已受理</span></div>' + '<dl class="receipt-meta"><div><dt>收件邮箱</dt><dd>' + esc(result.recipientEmail) +
      "（演示占位）</dd></div>" + (received ? "<div><dt>生成时间</dt><dd>" + esc(received) + "</dd></div>" : "") +
      '</dl><pre class="receipt-summary" id="receipt-summary">' + esc(result.formattedSummary) +
      '</pre><div class="receipt-actions"><button type="button" class="btn btn-primary btn-sm" data-testid="contact-copy" id="contact-copy" data-action="copy-receipt">复制回执摘要</button><span class="copy-status" id="copy-status" role="status" aria-live="polite"></span></div>';
  }

  function handleCopyReceipt() { var summary = state.contact.receipt && state.contact.receipt.formattedSummary;
    if (!summary) return;
    var btn = $("#contact-copy");
    var status = $("#copy-status");
    if (btn) { btn.textContent = "已复制 ✓";
      btn.classList.add("is-copied"); }
    if (status) status.textContent = "回执摘要已复制到剪贴板";
    clearTimeout(state.contact.copyTimer);
    state.contact.copyTimer = setTimeout(function () { var b = $("#contact-copy");
      var s = $("#copy-status");
      if (b) { b.textContent = "复制回执摘要";
        b.classList.remove("is-copied"); }
      if (s) s.textContent = ""; }, 1800);
    var fallback = function () { var ok = false;
      try { var ta = document.createElement("textarea");
        ta.value = summary;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.top = "-1000px";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        ta.setSelectionRange(0, summary.length);
        ok = document.execCommand("copy");
        document.body.removeChild(ta); } catch (_err) { ok = false; }
      if (!ok && status) status.textContent = "复制失败，请手动选择摘要文本复制"; };
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") { navigator.clipboard.writeText(summary).catch(fallback); } else {
      fallback(); } }

  function submitContactForm(event) { if (event) event.preventDefault();
    if (state.contact.submitting) return;
    var nameEl = $("#contact-name");
    var emailEl = $("#contact-email");
    var msgEl = $("#contact-message");
    state.contact.name = nameEl ? nameEl.value : state.contact.name;
    state.contact.email = emailEl ? emailEl.value : state.contact.email;
    state.contact.message = msgEl ? msgEl.value : state.contact.message;
    state.contact.attempted = true;
    persistDraft();
    updateMessageCounter();
    var fieldErrors = validateContact();
    if (Object.keys(fieldErrors).length) { state.contact.errors = fieldErrors;
      state.contact.retryableShown = false;
      renderContactErrors(fieldErrors);
      updateSubmitState();
      var firstField = fieldErrors.name ? nameEl : fieldErrors.email ? emailEl : msgEl;
      if (firstField) { try { firstField.focus({ preventScroll: false }); } catch (_err) { firstField.focus(); } }
      return; }
    state.contact.submitting = true;
    state.contact.errors = {};
    renderContactErrors({});
    updateSubmitState();
    var snapshot;
    if (state.contact.attachment && state.contact.attachment.snapshot) { snapshot = { modeId: state.contact.attachment.snapshot.modeId,
        addonIds: (state.contact.attachment.snapshot.addonIds || []).slice(), scaleId: state.contact.attachment.snapshot.scaleId,
        startWeek: state.contact.attachment.snapshot.startWeek }; } else { snapshot = plannerPayload(); }
    var needCheck = !state.contact.attachment && (!state.planResult || state.planLoading || state.planEvalKey !== plannerKey(snapshot));
    var prepPromise = needCheck ? requestPlanEvaluation() : Promise.resolve();
    prepPromise.catch(function () {}).then(function () { if (!state.contact.submitting) return;
        if (!state.contact.attachment) { snapshot = plannerPayload();
          if (state.planResult && state.planResult.conflict && state.planResult.conflict.hasConflict) { state.contact.submitting = false;
            var msg = "提交被拦截：" + (state.planResult.conflict.message || "所选排期存在繁忙周冲突") + "。请先在排期测算台点击「一键顺延」调整至空闲档期后再提交。";
            state.contact.errors = { _general: msg };
            state.contact.retryableShown = false;
            renderContactErrors(state.contact.errors);
            updateSubmitState();
            showToast("排期仍有冲突，已阻止提交");
            var estimator = $("#estimator");
            if (estimator) scrollToEl(estimator, "start");
            var shiftBtn = $("#est-shift-free");
            if (shiftBtn) { try { shiftBtn.focus({ preventScroll: true }); } catch (_err) {} }
            return; } }
        var payload = { name: String(state.contact.name || "").trim(), email: String(state.contact.email || "").trim(),
          message: String(state.contact.message || "").trim(), planSnapshot: snapshot };
        if (state.compareIds.length) payload.comparedProjectIds = state.compareIds.slice();
        return API.submitInquiry(payload).then(function (result) { state.contact.submitting = false;
            state.contact.receipt = result;
            state.contact.attempted = false;
            state.contact.errors = {};
            state.contact.retryableShown = false;
            removeStore("draft");
            renderContactErrors({});
            renderReceipt(result);
            updateSubmitState();
            var receiptEl = $("#contact-receipt");
            if (receiptEl) { receiptEl.hidden = false;
              scrollToEl(receiptEl, "center");
              try { receiptEl.focus({ preventScroll: true }); } catch (_err) {} }
            showToast("咨询单已提交，回执号 " + result.inquiryId); }).catch(function (err) { state.contact.submitting = false;
            var errors = {};
            var retryable = false;
            if (err && err.code === "VALIDATION_ERROR" && err.field) { var message = err.message || "提交内容校验失败。";
              if (err.field === "name" || err.field === "email" || err.field === "message") { errors[err.field] = message; } else {
                errors._general = message; }
              state.contact.attempted = true; } else if (err && err.code === "SCHEDULE_CONFLICT") {
              errors._general = (err.message || "排期存在冲突") + " 请调整至空闲档期后重试。";
              state.contact.attempted = true; } else if (err && err.code === "DUPLICATE_SUBMIT") {
              errors._general = err.message || "上一笔请求仍在处理中，请稍候再试。"; } else if (err && err.retryable) { errors._general =
                (err.message || "服务瞬时繁忙，请稍候重试。") + " 已填写内容完整保留，请再次点击提交重试。";
              retryable = true;
              state.contact.attempted = true; } else { errors._general = (err && err.message) || "提交失败，请检查网络后重试。";
              state.contact.attempted = true; }
            state.contact.errors = errors;
            state.contact.retryableShown = retryable;
            renderContactErrors(errors);
            updateSubmitState();
            showToast(retryable ? "服务瞬时繁忙，内容已保留，可直接重试" : "提交未完成，请查看表单提示"); }); }); }

  function onContactFieldInput() { updateMessageCounter();
    if (state.contact.attempted) { var fresh = validateContact();
      var prevGeneral = state.contact.errors && state.contact.errors._general ? state.contact.errors._general : null;
      var next = Object.assign({}, fresh);
      if (prevGeneral) next._general = prevGeneral;
      state.contact.errors = next;
      renderContactErrors(next); } }

  function syncDetailActions() { var detail = $("#detail-view");
    if (!detail) return;
    var favBtn = detail.querySelector('[data-action="toggle-favorite-detail"]');
    if (favBtn) { var id = favBtn.getAttribute("data-id");
      var fav = state.favorites.has(id);
      favBtn.setAttribute("aria-pressed", fav ? "true" : "false");
      favBtn.setAttribute("data-favorited", fav ? "true" : "false");
      favBtn.textContent = fav ? "已收藏" : "收藏方案"; }
    var cmpBtn = detail.querySelector('[data-action="toggle-compare-detail"]');
    if (cmpBtn) { var cid = cmpBtn.getAttribute("data-id");
      var cmp = state.compareIds.indexOf(cid) >= 0;
      cmpBtn.setAttribute("aria-pressed", cmp ? "true" : "false");
      cmpBtn.setAttribute("data-compared", cmp ? "true" : "false");
      cmpBtn.textContent = cmp ? "已加入对比" : "加入对比"; } }

  /* ---------- 详情视图与路由 ---------- */

  function parseRoute(hash) { var rawHash = String(hash || "");
    if (rawHash.indexOf("#/") !== 0) return { name: "home" };
    var raw = rawHash.slice(2);
    if (!raw) return { name: "home" };
    var parts = raw.split("/");
    var kind = parts[0];
    var id = "";
    try { id = decodeURIComponent(parts.slice(1).join("/") || ""); } catch (_err) { id = parts.slice(1).join("/") || ""; }
    if ((kind === "article" || kind === "project") && id) { return { name: kind, type: kind, id: id }; }
    return { name: "home" }; }

  function showHomeView() { if (state.detail.ctrl) { state.detail.ctrl.abort();
      state.detail.ctrl = null; }
    state.detail.seq += 1;
    state.detail.loading = false;
    state.detail.data = null;
    state.detail.error = null;
    state.detail.type = null;
    state.detail.id = null;
    var home = $("#home-view");
    var detail = $("#detail-view");
    if (home) home.hidden = false;
    if (detail) { detail.hidden = true;
      detail.innerHTML = ""; }
    document.documentElement.classList.remove("is-detail"); }

  function showDetailView() { var home = $("#home-view");
    var detail = $("#detail-view");
    if (home) home.hidden = true;
    if (detail) detail.hidden = false;
    document.documentElement.classList.add("is-detail"); }

  function updateDocumentTitle(detailResp) { if (detailResp && detailResp.item && detailResp.item.title) {
      document.title = detailResp.item.title + " · " + (state.profile ? state.profile.name : "顾问工作台"); } else if (state.profile) {
      document.title = state.profile.name + " · 研究顾问工作台"; } else { document.title = "顾问主页与项目选型排期工作台"; } }

  function restoreHomeContext() { var ctx = state.returnContext;
    if (!ctx) return;
    var applyScroll = function () { window.scrollTo(0, ctx.scrollY || 0);
      requestAnimationFrame(function () { if (ctx.originEl && document.contains(ctx.originEl) && typeof ctx.originEl.focus === "function") { try {
            ctx.originEl.focus({ preventScroll: true }); } catch (_err) {} } }); };
    requestAnimationFrame(function () { requestAnimationFrame(applyScroll); }); }

  function handleRoute(route, opts) { opts = opts || {};
    var prev = state.route;
    var next = route || { name: "home" };
    if (!opts.initial) clearToast();
    state.route = next;
    if (next.name === "home") { var cameFromDetail = prev && prev.name !== "home";
      showHomeView();
      if (state.pendingSection) { var sectionId = state.pendingSection;
        state.pendingSection = null;
        if (cameFromDetail) state.returnContext = null;
        var sec = document.getElementById(sectionId);
        if (sec) scrollToEl(sec, "start"); } else if (cameFromDetail && !opts.initial) { if (state.returnContext) restoreHomeContext();
        else window.scrollTo(0, 0); }
      updateDocumentTitle(null);
      return; }
    if ((!prev || prev.name === "home") && !opts.initial) { if (!state.skipNextCapture) { var active = document.activeElement;
        var origin = state.returnContext && state.returnContext.originEl && document.contains(state.returnContext.originEl)
            ? state.returnContext.originEl: active && active !== document.body ? active: null;
        state.returnContext = { scrollY: window.scrollY, originEl: origin }; } }
    state.skipNextCapture = false;
    showDetailView();
    loadDetail(next.type, next.id); }

  function openDetail(type, id, originEl) { if (!type || !id) return;
    if (state.route.name === "home") { state.returnContext = { scrollY: window.scrollY, originEl: originEl ||
          (document.activeElement && document.activeElement !== document.body ? document.activeElement : null) };
      state.skipNextCapture = true; }
    var hash = "#/" + type + "/" + encodeURIComponent(id);
    if (location.hash === hash) { loadDetail(type, id); } else { location.hash = hash; } }

  function navigateToDetail(id, type) { if (!id) return;
    var kind = type === "project" ? "project" : "article";
    var hash = "#/" + kind + "/" + encodeURIComponent(id);
    if (location.hash === hash) { loadDetail(kind, id); } else { location.hash = hash; } }

  function navigateHome() { if (location.hash === "#/" || location.hash === "" || location.hash === "#") { handleRoute({ name: "home" }, {});
      return; }
    location.hash = "#/"; }

  function navigateToSection(sectionId) { if (!sectionId) return;
    if (state.route.name === "home") { var sec = document.getElementById(sectionId);
      if (sec) scrollToEl(sec, "start");
      return; }
    state.pendingSection = sectionId;
    state.returnContext = null;
    if (location.hash === "#/" || location.hash === "") { handleRoute({ name: "home" }, {}); } else { location.hash = "#/"; } }

  function renderDetailLoading(type) { var view = $("#detail-view");
    if (!view) return;
    var backLabel = type === "project" ? "← 返回代表项目" : "← 返回实测手记";
    view.innerHTML = '<div class="detail-shell wrap">' + '<div class="detail-topbar">' +
      '<button type="button" class="btn btn-ghost btn-sm" data-testid="detail-back" data-action="detail-back">' + backLabel +
      '</button><span class="detail-crumb mono">加载中…</span></div>' +
      '<div class="detail-progress" aria-hidden="true"><span id="detail-progress-fill"></span></div>' + '<div class="detail-skeleton">' +
      '<div class="skel-line w-40"></div>' + '<div class="skel-line title"></div>' + '<div class="skel-line w-60"></div>' +
      '<div class="skel-line spacer w-100"></div>' + '<div class="skel-line w-100"></div>' + '<div class="skel-line w-80"></div>' + "</div></div>"; }

  function renderDetailLoadingOverlay() { var view = $("#detail-view");
    if (!view) return;
    var shell = view.querySelector(".detail-shell");
    if (shell) shell.classList.add("detail-loading");
    var crumb = view.querySelector(".detail-crumb");
    if (crumb) crumb.textContent = "加载中…"; }

  function renderDetailError(type, message) { var view = $("#detail-view");
    if (!view) return;
    var backLabel = type === "project" ? "← 返回代表项目" : "← 返回实测手记";
    view.innerHTML = '<div class="detail-shell wrap">' + '<div class="detail-topbar">' +
      '<button type="button" class="btn btn-ghost btn-sm" data-testid="detail-back" data-action="detail-back">' + backLabel +
      '</button><span class="detail-crumb mono">LOAD ERROR / 加载失败</span></div>' + '<div class="detail-error-card"><h2>无法打开这份内容</h2><p>' +
      esc(message || "内容可能已下线，或链接中的编号有误。") + '</p><div class="detail-error-actions">' +
      '<button type="button" class="btn btn-primary btn-sm" data-action="detail-back">返回列表</button>' +
      '<button type="button" class="btn btn-outline btn-sm" data-action="retry-detail">重新加载</button>' + "</div></div></div>"; }

  function buildArticleDetailHtml(article) { var tocHtml = (article.toc || []).map(function (t, i) { return (
          '<li><button type="button" class="toc-link' + (i === 0 ? " is-active" : "") + '" data-action="toc-jump" data-target="' + esc(t.id) + '"' +
          (i === 0 ? ' aria-current="true"' : "") + ">" + esc(t.title) + "</button></li>"); }).join("");
    var prev = article.prevArticle;
    var next = article.nextArticle;
    var tagsHtml = (article.tags || []).map(function (t) { return "<li>" + esc(t) + "</li>"; }).join("");
    return ('<div class="detail-shell wrap">' + '<div class="detail-topbar">' +
      '<button type="button" class="btn btn-ghost btn-sm" data-testid="detail-back" data-action="detail-back">← 返回实测手记</button>' +
      '<span class="detail-crumb mono">FIELD NOTES / ' + esc(article.category || "实测手记") + "</span></div>" +
      '<div class="detail-progress" aria-hidden="true"><span id="detail-progress-fill"></span></div>' + '<article class="detail-article">' +
      '<p class="eyebrow">实测手记 · ' + esc(article.category || "") + "</p>" + '<h1 class="detail-title" data-testid="detail-title">' +
      esc(article.title) + "</h1>" + '<div class="detail-meta"><span class="mono">' + esc(article.date || "") +
      '</span><span aria-hidden="true">·</span><span>' + esc(article.readingMinutes || 0) + " 分钟阅读</span>" +
      (tagsHtml ? '<ul class="tag-list">' + tagsHtml + "</ul>" : "") + "</div>" + '<p class="detail-summary">' + esc(article.summary || "") +
      '</p><div class="article-columns">' + '<div class="detail-body" data-testid="detail-body">' + (article.bodyHtml || "") + "</div>" +
      '<aside class="detail-aside"><nav class="article-toc" data-testid="article-toc" id="article-toc" aria-label="文章目录">' +
      '<div class="toc-head"><span>本文目录</span><span class="toc-progress" id="reading-progress-label">阅读进度 0%</span></div>' + '<ol class="toc-list">' +
      tocHtml + "</ol></nav></aside></div>" + '<nav class="article-pager" aria-label="上下篇切换">' + (prev
        ? '<button type="button" class="pager-btn pager-prev" data-testid="article-prev" data-action="detail-nav" data-type="article" data-id="' +
          esc(prev.id) + '"><span class="pager-dir">← 上一篇</span><span class="pager-title">' + esc(prev.title) + "</span></button>": "<span></span>") +
      (next ? '<button type="button" class="pager-btn pager-next" data-testid="article-next" data-action="detail-nav" data-type="article" data-id="' +
          esc(next.id) + '"><span class="pager-dir">下一篇 →</span><span class="pager-title">' + esc(next.title) + "</span></button>": "<span></span>") +
      "</nav></article></div>"); }

  function buildProjectDetailHtml(project) { var metrics = (project.metricList || []).map(function (m) {
        var score = Math.max(0, Math.min(100, Number(m.score) || 0));
        return ('<div class="metric-row"><div class="metric-row-head"><span>' + esc(m.axis) + '</span><span class="mono">' + score +
          '</span></div><div class="metric-row-bar"><span style="width:' + score + '%"></span></div></div>'); }).join("");
    var fav = state.favorites.has(project.id);
    var cmp = state.compareIds.indexOf(project.id) >= 0;
    var tagsHtml = (project.tags || []).map(function (t) { return "<li>" + esc(t) + "</li>"; }).join("");
    var paragraphs = (project.detailParagraphs || []).map(function (p) { return "<p>" + esc(p) + "</p>"; }).join("");
    var deliverables = (project.deliverables || []).map(function (d) { return "<li>" + esc(d) + "</li>"; }).join("");
    return ('<div class="detail-shell wrap">' + '<div class="detail-topbar">' +
      '<button type="button" class="btn btn-ghost btn-sm" data-testid="detail-back" data-action="detail-back">← 返回代表项目</button>' +
      '<span class="detail-crumb mono">SELECTED WORK / ' + esc(project.categoryLabel || project.category || "") + "</span></div>" +
      '<div class="detail-progress" aria-hidden="true"><span id="detail-progress-fill"></span></div>' + '<article class="detail-article">' +
      '<p class="eyebrow">' + esc(project.categoryLabel || "代表项目") + " · " + esc(project.date || "") + "</p>" +
      '<h1 class="detail-title" data-testid="detail-title">' + esc(project.title) + "</h1>" +
      '<div class="detail-meta"><span>工程复杂度 <span class="mono">' + esc(project.depthScore) +
      "</span> / 100</span><span aria-hidden=\"true\">·</span><span>" + esc(project.durationHint || "") + "</span>" +
      (tagsHtml ? '<ul class="tag-list">' + tagsHtml + "</ul>" : "") + "</div>" + '<p class="detail-summary">' + esc(project.summary || "") +
      '</p><div class="project-detail-grid">' + '<div class="detail-body" data-testid="detail-body">' + "<h2>适用场景</h2><p>" +
      esc(project.scenario || "") + "</p><h2>方案要点</h2>" + paragraphs + "<h2>核心交付物</h2><ul>" + deliverables + "</ul><h2>架构说明</h2><p>" +
      esc(project.architectureNotes || "") + "</p></div>" + '<aside><div class="project-side-card"><h3>能力维度</h3>' + metrics +
      '<hr class="side-divider" /><h3>交付周期</h3><p class="project-duration-note">' + esc(project.durationHint || "") + "（复杂度 " +
      esc(project.depthScore) + ' / 100）</p><div class="project-side-actions">' +
      '<button type="button" class="btn btn-outline btn-sm" data-action="toggle-favorite-detail" data-id="' + esc(project.id) + '" aria-pressed="' +
      (fav ? "true" : "false") + '" data-favorited="' + (fav ? "true" : "false") + '">' + (fav ? "已收藏" : "收藏方案") + "</button>" +
      '<button type="button" class="btn btn-outline btn-sm" data-action="toggle-compare-detail" data-id="' + esc(project.id) + '" aria-pressed="' +
      (cmp ? "true" : "false") + '" data-compared="' + (cmp ? "true" : "false") + '">' + (cmp ? "已加入对比" : "加入对比") + "</button>" +
      "</div></div></aside></div></article></div>"); }

  function enhanceDetailBody() { var body = $("#detail-view [data-testid='detail-body']");
    if (!body) return;
    $$("table", body).forEach(function (table) { if (table.parentElement && table.parentElement.classList.contains("table-scroll")) return;
      var wrap = document.createElement("div");
      wrap.className = "table-scroll";
      wrap.setAttribute("tabindex", "0");
      wrap.setAttribute("role", "region");
      wrap.setAttribute("aria-label", "数据表格，可横向滚动查看");
      table.parentNode.insertBefore(wrap, table);
      wrap.appendChild(table); }); }

  function renderDetail() { var data = state.detail.data;
    var view = $("#detail-view");
    if (!view || !data || !data.item) return;
    if (data.type === "article") view.innerHTML = buildArticleDetailHtml(data.item);
    else view.innerHTML = buildProjectDetailHtml(data.item);
    enhanceDetailBody();
    if (data.type === "article") { updateReadingProgress();
      updateActiveToc(); }
    syncDetailActions(); }

  function loadDetail(type, id) { if (!type || !id) return;
    var prevData = state.detail.data;
    var keepPrevious = Boolean(prevData && prevData.type === type && prevData.item && prevData.item.id !== id);
    var seq = ++state.detail.seq;
    if (state.detail.ctrl) state.detail.ctrl.abort();
    state.detail.ctrl = new AbortController();
    state.detail.type = type;
    state.detail.id = id;
    state.detail.loading = true;
    state.detail.error = null;
    if (!keepPrevious) { state.detail.data = null;
      renderDetailLoading(type); } else { renderDetailLoadingOverlay(); }
    window.scrollTo(0, 0);
    API.getDetail({ type: type, id: id }, { signal: state.detail.ctrl.signal }).then(function (resp) { if (seq !== state.detail.seq) return;
        if (!resp || !resp.item) { throw { code: "NOT_FOUND", message: "找不到对应内容" }; }
        state.detail.data = resp;
        state.detail.loading = false;
        state.detail.error = null;
        if (resp.type === "project") rememberProject(resp.item);
        renderDetail();
        updateDocumentTitle(resp);
        if (resp.type === "article") { requestAnimationFrame(function () { updateReadingProgress(); }); } }).catch(function (err) {
        if (err && (err.name === "AbortError" || err.code === "ABORTED")) return;
        if (seq !== state.detail.seq) return;
        state.detail.loading = false;
        state.detail.error = (err && err.message) || "内容加载失败，请稍后重试。";
        renderDetailError(type, state.detail.error);
        updateDocumentTitle(null); }); }

  function reloadCurrentDetail() { var route = state.route;
    if (route && (route.name === "article" || route.name === "project")) { loadDetail(route.type, route.id); } }

  function updateReadingProgress() { if (state.route.name !== "article" || state.detail.type !== "article") return;
    var body = $("#detail-view [data-testid='detail-body']");
    if (!body) return;
    var fill = $("#detail-progress-fill");
    var label = $("#reading-progress-label");
    var scrollHeight = document.documentElement.scrollHeight || document.body.scrollHeight || 0;
    var viewport = window.innerHeight || document.documentElement.clientHeight || 800;
    var maxScroll = scrollHeight - viewport;
    var ratio = maxScroll > 0 ? window.scrollY / maxScroll : 1;
    var pct = Math.max(0, Math.min(100, Math.round(ratio * 100)));
    if (fill) fill.style.width = pct + "%";
    if (label) label.textContent = "阅读进度 " + pct + "%";
    updateActiveToc(); }

  function updateActiveToc() { if (state.route.name !== "article" || state.detail.type !== "article") return;
    var toc = $("#article-toc");
    var body = $("#detail-view [data-testid='detail-body']");
    if (!toc || !body) return;
    var tocData = state.detail.data && state.detail.data.item && Array.isArray(state.detail.data.item.toc) ? state.detail.data.item.toc: [];
    if (!tocData.length) return;
    var activeId = tocData[0].id;
    var offset = 160;
    tocData.forEach(function (t) { var heading = document.getElementById(t.id);
      if (!heading || !body.contains(heading)) return;
      var top = heading.getBoundingClientRect().top;
      if (top <= offset) activeId = t.id; });
    if (window.innerHeight + window.scrollY >= scrollHeightSafe() - 4) { activeId = tocData[tocData.length - 1].id; }
    $$("#article-toc .toc-link").forEach(function (link) { var isActive = link.getAttribute("data-target") === activeId;
      link.classList.toggle("is-active", isActive);
      if (isActive) link.setAttribute("aria-current", "true");
      else link.removeAttribute("aria-current"); }); }

  function scrollHeightSafe() { return document.documentElement.scrollHeight || document.body.scrollHeight || 0; }

  function scrollToHeading(id) { if (!id) return;
    var el = document.getElementById(id);
    if (!el) return;
    scrollToEl(el, "start");
    $$("#article-toc .toc-link").forEach(function (link) { var active = link.getAttribute("data-target") === id;
      link.classList.toggle("is-active", active);
      if (active) link.setAttribute("aria-current", "true");
      else link.removeAttribute("aria-current"); });
    setTimeout(function () { if (state.route.name === "article") updateReadingProgress(); }, 60); }

  /* ---------- 事件处理 ---------- */

  function handleActionClick(event) { if (event.defaultPrevented) return;
    var target = event.target instanceof Element ? event.target : null;
    if (!target) return;
    var navEl = target.closest("[data-nav-section]");
    if (navEl) { event.preventDefault();
      navigateToSection(navEl.getAttribute("data-nav-section"));
      return; }
    var actionEl = target.closest("[data-action]");
    if (!actionEl) return;
    var action = actionEl.getAttribute("data-action");
    var id = actionEl.getAttribute("data-id");
    switch (action) { case "open-project": openDetail("project", id, actionEl);
        break;
      case "open-article": openDetail("article", id, actionEl);
        break;
      case "toggle-favorite": case "toggle-favorite-detail": toggleFavorite(id);
        break;
      case "toggle-compare": case "toggle-compare-detail": toggleCompare(id);
        break;
      case "remove-compare": removeCompare(id);
        break;
      case "compare-clear": clearCompare();
        break;
      case "compare-open": openComparePanel();
        break;
      case "set-category": setCategory(actionEl.getAttribute("data-category"));
        break;
      case "clear-search": clearSearch();
        break;
      case "disable-favorites-only": if (state.catalog.favoritesOnly) { state.catalog.favoritesOnly = false;
          syncToolbarControls();
          persistCatalogView();
          requestCatalog(); }
        break;
      case "reset-category": if (state.catalog.category !== "all") { state.catalog.category = "all";
          syncToolbarControls();
          persistCatalogView();
          requestCatalog(); }
        break;
      case "reset-filters": resetFilters();
        break;
      case "apply-suggestion": applySuggestion(actionEl.getAttribute("data-query"));
        break;
      case "retry-catalog": requestCatalog();
        break;
      case "set-mode": setPlannerMode(id);
        break;
      case "toggle-addon": toggleAddon(id);
        break;
      case "set-start-week": setStartWeek(actionEl.getAttribute("data-week"));
        break;
      case "shift-free": shiftToFreeStart();
        break;
      case "retry-plan": requestPlanEvaluation();
        break;
      case "toc-jump": scrollToHeading(actionEl.getAttribute("data-target"));
        break;
      case "detail-back": navigateHome();
        break;
      case "detail-nav": navigateToDetail(id, actionEl.getAttribute("data-type"));
        break;
      case "retry-detail": reloadCurrentDetail();
        break;
      case "retry-compare": loadComparePanel();
        break;
      case "copy-receipt": handleCopyReceipt();
        break;
      case "clear-attachment": clearAttachment();
        break;
      case "reload-page": window.location.reload();
        break;
      default: break; } }

  function handleGlobalKeydown(event) { if (state.compareOpen) { if (event.key === "Escape") { event.preventDefault();
        closeComparePanel();
        return; }
      if (event.key === "Tab") { var dialog = $("#compare-panel");
        if (!dialog) return;
        var focusables = $$('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])', dialog).filter(function (el) {
          return !el.disabled && el.offsetParent !== null; });
        if (!focusables.length) { event.preventDefault();
          dialog.focus();
          return; }
        var first = focusables[0];
        var last = focusables[focusables.length - 1];
        var active = document.activeElement;
        if (event.shiftKey) { if (active === first || active === dialog || !dialog.contains(active)) { event.preventDefault();
            last.focus(); } } else if (active === last || !dialog.contains(active)) { event.preventDefault();
          first.focus(); } }
      return; }
    var target = event.target;
    var tag = target && target.tagName ? String(target.tagName).toUpperCase() : "";
    var editable = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || Boolean(target && target.isContentEditable);
    if (editable || event.isComposing) return;
    if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
    var key = String(event.key || "").toLowerCase();
    if (key === "z" && !event.shiftKey) { event.preventDefault();
      undoWorkbench(); } else if ((key === "z" && event.shiftKey) || key === "y") { event.preventDefault();
      redoWorkbench(); } }

  function applyBootstrap(boot) { state.boot = boot;
    state.profile = boot.profile || null;
    state.categories = boot.categories || [];
    state.sortOptions = boot.sortOptions || [];
    state.defaultPlan = boot.defaultPlan || null;
    var pc = boot.plannerCatalog || {};
    state.plannerCatalog = { modes: pc.modes || [], addons: pc.addons || [], scales: pc.scales || [], calendarWeeks: pc.calendarWeeks || [] };
    if (state.savedView && typeof state.savedView === "object") { var catIds = state.categories.map(function (c) { return c.id; });
      var sortIds = state.sortOptions.map(function (s) { return s.id; });
      state.catalog.query = typeof state.savedView.query === "string" ? state.savedView.query : "";
      state.catalog.category = catIds.indexOf(state.savedView.category) >= 0 ? state.savedView.category : "all";
      state.catalog.sortBy = sortIds.indexOf(state.savedView.sortBy) >= 0 ? state.savedView.sortBy: state.sortOptions[0] ? state.sortOptions[0].id
          : "featured";
      state.catalog.favoritesOnly = Boolean(state.savedView.favoritesOnly);
      if (catIds.indexOf("all") < 0 && state.catalog.category === "all" && catIds.length) { state.catalog.category = catIds[0]; } } else {
      state.catalog.category = state.categories.some(function (c) { return c.id === "all"; }) ? "all": state.categories[0] ? state.categories[0].id
        : "all";
      state.catalog.sortBy = state.sortOptions[0] ? state.sortOptions[0].id : "featured"; }
    state.planner = sanitizePlanner(state.savedPlanner, state.plannerCatalog, state.defaultPlan);
    if (state.contact.attachment) { var att = state.contact.attachment;
      var snap = att.snapshot && typeof att.snapshot === "object" ? att.snapshot : null;
      var validSnap = snap && state.plannerCatalog.modes.some(function (m) { return m.id === snap.modeId; }) &&
        state.plannerCatalog.scales.some(function (s) { return s.id === snap.scaleId; }) && Array.isArray(snap.addonIds) &&
        snap.addonIds.every(function (aid) { return state.plannerCatalog.addons.some(function (a) { return a.id === aid; }); }) &&
        state.plannerCatalog.calendarWeeks.some(function (w) { return w.week === snap.startWeek && w.selectableAsStart; });
      if (!validSnap) { state.contact.attachment = null;
        removeStore("attachment"); } else { att.snapshot = { modeId: snap.modeId, addonIds: snap.addonIds.slice(), scaleId: snap.scaleId,
          startWeek: snap.startWeek };
        att.projectIds = Array.isArray(att.projectIds) ? att.projectIds.filter(function (pid) { return typeof pid === "string"; }).slice(0, 3): []; }
    } }

  function loadPersistedBasics() { var favs = readStore("favorites", []);
    if (Array.isArray(favs)) { state.favorites = new Set(favs.filter(function (x) { return typeof x === "string"; })); }
    var cmp = readStore("compare", []);
    if (Array.isArray(cmp)) { var seen = {};
      state.compareIds = cmp.filter(function (x) { if (typeof x !== "string" || seen[x]) return false;
          seen[x] = true;
          return true; }).slice(0, 3); }
    state.savedPlanner = readStore("planner", null);
    state.savedView = readSession("catalogView", null);
    var draft = readStore("draft", null);
    if (draft && typeof draft === "object") { state.contact.name = typeof draft.name === "string" ? draft.name : "";
      state.contact.email = typeof draft.email === "string" ? draft.email : "";
      state.contact.message = typeof draft.message === "string" ? draft.message : ""; }
    var att = readStore("attachment", null);
    if (att && typeof att === "object" && att.snapshot && typeof att.snapshot === "object") { state.contact.attachment = att; } }

  function renderInitialSkeletons() { var pl = $("#project-list");
    if (pl) pl.innerHTML = skeletonCardsHtml(4);
    var al = $("#article-list");
    if (al) al.innerHTML = skeletonArticlesHtml(4);
    var er = $("#est-result");
    if (er) { er.innerHTML =
        '<div class="est-skeleton"><div class="skel-line w-40"></div><div class="skel-line title"></div><div class="skel-line w-80"></div><div class="skel-line w-60"></div></div>';
    }
    var em = $("#est-milestones");
    if (em) { em.innerHTML =
        '<div class="est-skeleton"><div class="skel-line w-40"></div><div class="skel-line w-100"></div><div class="skel-line w-80"></div></div>'; }
    updateSearchSummary(); }

  function renderDraftAndContact() { var nameEl = $("#contact-name");
    var emailEl = $("#contact-email");
    var msgEl = $("#contact-message");
    if (nameEl) nameEl.value = state.contact.name;
    if (emailEl) emailEl.value = state.contact.email;
    if (msgEl) msgEl.value = state.contact.message;
    updateMessageCounter();
    renderContactErrors({});
    updateSubmitState(); }

  function renderBootError(err) { var notice = $("#demo-notice-text");
    if (notice) notice.textContent = "本地模拟服务加载失败，请刷新页面重试。";
    var pl = $("#project-list");
    if (pl) { pl.innerHTML = '<div class="empty-state" style="grid-column:1/-1"><h3>工作台初始化失败</h3><p>' +
        esc((err && err.message) || "请检查本地文件是否完整后重新打开页面。") +
        '</p><div class="empty-actions"><button type="button" class="btn btn-primary btn-sm" data-action="reload-page">重新加载页面</button></div></div>'; }
  }

  function bindStaticEvents() { var themeBtn = $("#theme-toggle");
    if (themeBtn) { themeBtn.addEventListener("click", function () {
        var current = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
        applyTheme(current === "dark" ? "light" : "dark"); }); }
    var undoBtn = $("#workbench-undo");
    if (undoBtn) undoBtn.addEventListener("click", undoWorkbench);
    var redoBtn = $("#workbench-redo");
    if (redoBtn) redoBtn.addEventListener("click", redoWorkbench);
    var brandHome = $("#brand-home");
    if (brandHome) { brandHome.addEventListener("click", function (event) { event.preventDefault();
        if (state.route.name === "home") window.scrollTo(0, 0);
        else navigateHome(); }); }
    var searchInput = $("#search-input");
    if (searchInput) { searchInput.addEventListener("input", function () { state.catalog.query = searchInput.value;
        var clearBtn = $("#search-clear");
        if (clearBtn) clearBtn.hidden = !state.catalog.query;
        persistCatalogView();
        updateSearchSummary();
        scheduleCatalogRequest(170); });
      searchInput.addEventListener("keydown", function (event) { if (event.key === "Escape" && searchInput.value) { event.preventDefault();
          clearSearch(); } }); }
    var searchClear = $("#search-clear");
    if (searchClear) searchClear.addEventListener("click", clearSearch);
    var favFilter = $("#favorite-filter");
    if (favFilter) favFilter.addEventListener("click", toggleFavoritesOnly);
    var sortSelect = $("#sort-control");
    if (sortSelect) { sortSelect.addEventListener("change", function () { state.catalog.sortBy = sortSelect.value;
        persistCatalogView();
        requestCatalog(); }); }
    var scaleSelect = $("#est-scale");
    if (scaleSelect) { scaleSelect.addEventListener("change", function () { setPlannerScale(scaleSelect.value); }); }
    var resetBtn = $("#est-reset");
    if (resetBtn) resetBtn.addEventListener("click", resetPlanner);
    var applyBtn = $("#est-apply-to-contact");
    if (applyBtn) { applyBtn.addEventListener("click", function () { applyPlanToContact().catch(function () { showToast("带入失败，请稍后重试"); }); }); }
    var nameEl = $("#contact-name");
    var emailEl = $("#contact-email");
    var msgEl = $("#contact-message");
    if (nameEl) { nameEl.addEventListener("input", function () { state.contact.name = nameEl.value;
        persistDraft();
        onContactFieldInput(); }); }
    if (emailEl) { emailEl.addEventListener("input", function () { state.contact.email = emailEl.value;
        persistDraft();
        onContactFieldInput(); }); }
    if (msgEl) { msgEl.addEventListener("input", function () { state.contact.message = msgEl.value;
        persistDraft();
        onContactFieldInput(); }); }
    var form = $("#contact-form");
    if (form) form.addEventListener("submit", submitContactForm);
    var compareClose = $("#compare-close");
    if (compareClose) compareClose.addEventListener("click", closeComparePanel);
    var layer = $("#compare-layer");
    if (layer) { layer.addEventListener("click", function (event) { if (event.target === layer) closeComparePanel(); }); }
    window.addEventListener("hashchange", function () { handleRoute(parseRoute(location.hash)); });
    document.addEventListener("click", handleActionClick);
    document.addEventListener("keydown", handleGlobalKeydown);
    window.addEventListener("scroll", function () { if (state.progressRaf) return;
        state.progressRaf = requestAnimationFrame(function () { state.progressRaf = 0;
          if (state.route.name === "article") updateReadingProgress(); }); }, { passive: true });
    window.addEventListener("resize", function () { if (state.route.name === "article") updateReadingProgress(); });
    if ("scrollRestoration" in history) { try { history.scrollRestoration = "manual"; } catch (_err) {} }
    var initialTheme = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
    updateThemeButton(initialTheme); }

  function init() { loadPersistedBasics();
    bindStaticEvents();
    renderDraftAndContact();
    renderInitialSkeletons();
    var initialRoute = parseRoute(location.hash);
    if (!API) { renderBootError(new Error("未找到 window.LincheMockAPI，请确认 mock_backend.js 已正确加载。"));
      return; }
    API.getBootstrap().then(function (boot) { applyBootstrap(boot);
        renderProfile();
        renderCategoryOptions();
        renderSortOptions();
        syncToolbarControls();
        renderPlannerControls();
        initHistory();
        renderCompareBar();
        renderContactAttachment();
        renderContactErrors({});
        updateSubmitState();
        updateSearchSummary();
        requestPlanEvaluation();
        requestCatalog();
        if (initialRoute.name !== "home") { handleRoute(initialRoute, { initial: true }); } else { state.route = { name: "home" };
          showHomeView();
          updateDocumentTitle(null); } }).catch(function (err) { renderBootError(err); }); }
  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", init); } else { init(); } })();

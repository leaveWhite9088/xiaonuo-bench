/* ============================================================
 * 林澈 · 个人顾问主页与选型排期工作台
 * 前端主逻辑（原生 JavaScript，零外部依赖）
 *
 * 设计要点：
 *  - 所有异步通道均使用 AbortController + 单调递增序号，杜绝慢请求倒灌；
 *  - hash 路由驱动详情视图，刷新 / 复制链接 / 前进后退均保持一致；
 *  - 工作台操作（对比篮、排期配置）纳入撤销 / 重做历史，但不劫持输入框原生撤销；
 *  - 收藏、对比、排期、主题与表单草稿本地持久化，刷新不丢失。
 * ============================================================ */
(function () {
  "use strict";

  /* ==================== 1. 工具函数 ==================== */
  var API = window.LincheMockAPI;

  function $(sel, root) {
    return (root || document).querySelector(sel);
  }

  function $$(sel, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(sel));
  }

  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  }

  function debounce(fn, ms) {
    var timer = null;
    return function () {
      var args = arguments;
      var self = this;
      clearTimeout(timer);
      timer = setTimeout(function () {
        fn.apply(self, args);
      }, ms);
    };
  }

  function shorten(str, n) {
    var s = String(str || "");
    return s.length > n ? s.slice(0, n) + "…" : s;
  }

  function isAbort(err) {
    return !!err && (err.code === "ABORTED" || err.name === "AbortError");
  }

  function loadJSON(key, fallback) {
    try {
      var raw = localStorage.getItem(key);
      return raw ? JSON.parse(raw) : fallback;
    } catch (e) {
      return fallback;
    }
  }

  function saveJSON(key, value) {
    try {
      localStorage.setItem(key, JSON.stringify(value));
    } catch (e) {
      /* 存储不可用时静默降级 */
    }
  }

  function removeKey(key) {
    try {
      localStorage.removeItem(key);
    } catch (e) {}
  }

  var STORE = {
    theme: "linche.v1.theme",
    favorites: "linche.v1.favorites",
    compare: "linche.v1.compare",
    plan: "linche.v1.plan",
    draft: "linche.v1.draft",
    list: "linche.v1.list"
  };

  /* ==================== 2. 图标 ==================== */
  var ICONS = {
    star:
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3.6 2.6 5.3 5.8.8-4.2 4.1 1 5.8L12 16.9l-5.2 2.7 1-5.8L3.6 9.7l5.8-.8Z"/></svg>',
    compare:
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="5" width="8" height="14" rx="2"/><rect x="13" y="5" width="8" height="14" rx="2"/></svg>',
    alert:
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 4.5 2.8 19.5h18.4L12 4.5Z"/><path d="M12 10v4.2"/><circle cx="12" cy="17" r="0.6"/></svg>',
    check:
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7"/></svg>',
    calendar:
      '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3.5" y="5" width="17" height="15.5" rx="2.5"/><path d="M3.5 9.5h17M8 3.5v3M16 3.5v3"/></svg>',
    back:
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 5l-7 7 7 7"/></svg>'
  };

  var DEFAULT_AXES = ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
  var COMPARE_COLORS = ["var(--c0)", "var(--c1)", "var(--c2)"];

  /* ==================== 3. 全局状态 ==================== */
  var state = {
    profile: null,
    categories: [],
    sortOptions: [],
    catalog: null,
    list: Object.assign(
      { query: "", category: "all", sortBy: "featured", favoritesOnly: false },
      loadJSON(STORE.list, {})
    ),
    favorites: Array.isArray(loadJSON(STORE.favorites, [])) ? loadJSON(STORE.favorites, []) : [],
    compare: Array.isArray(loadJSON(STORE.compare, [])) ? loadJSON(STORE.compare, []) : [],
    plan: null,
    planResult: null,
    planApplied: false,
    draft: Object.assign(
      { name: "", email: "", message: "" },
      loadJSON(STORE.draft, {})
    ),
    theme:
      loadJSON(STORE.theme, null) ||
      (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
        ? "dark"
        : "light"),
    route: { name: "home" },
    lastCatalog: null,
    projectCache: {},
    articleCache: {},
    submitting: false,
    pendingHomeScroll: null,
    compareOpen: false,
    contactErrorMode: null
  };

  /* -------------------- 撤销 / 重做历史 -------------------- */
  var history = { past: [], future: [] };

  function snapshot() {
    return {
      compare: state.compare.slice(),
      plan: {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      }
    };
  }

  function commit() {
    history.past.push(snapshot());
    if (history.past.length > 80) history.past.shift();
    history.future = [];
    updateHistoryButtons();
  }

  function applySnapshot(snap) {
    state.compare = snap.compare.slice();
    state.plan = {
      modeId: snap.plan.modeId,
      addonIds: snap.plan.addonIds.slice(),
      scaleId: snap.plan.scaleId,
      startWeek: snap.plan.startWeek
    };
    saveJSON(STORE.compare, state.compare);
    saveJSON(STORE.plan, state.plan);
    if (state.lastCatalog) renderProjectList(state.lastCatalog.projects);
    renderCompareBar();
    if (state.compareOpen) renderComparePanel();
    syncPlannerControls();
    schedulePlanEval();
    renderAttachedSummary();
    updateHistoryButtons();
  }

  function undo() {
    if (!history.past.length) return;
    history.future.push(snapshot());
    applySnapshot(history.past.pop());
    toast("已撤销上一步工作台操作");
  }

  function redo() {
    if (!history.future.length) return;
    history.past.push(snapshot());
    applySnapshot(history.future.pop());
    toast("已重做工作台操作");
  }

  function updateHistoryButtons() {
    var u = $("[data-testid='workbench-undo']");
    var r = $("[data-testid='workbench-redo']");
    if (u) u.disabled = history.past.length === 0;
    if (r) r.disabled = history.future.length === 0;
  }

  /* ==================== 4. 轻提示 ==================== */
  function toast(message, type) {
    var root = $("#toastRoot");
    if (!root) return;
    var el = document.createElement("div");
    el.className = "toast" + (type ? " is-" + type : "");
    el.textContent = message;
    root.appendChild(el);
    setTimeout(function () {
      el.classList.add("is-leaving");
      setTimeout(function () {
        if (el.parentNode) el.parentNode.removeChild(el);
      }, 220);
    }, 2400);
  }

  /* ==================== 5. 主题 ==================== */
  function applyTheme(theme) {
    state.theme = theme;
    document.documentElement.setAttribute("data-theme", theme);
    saveJSON(STORE.theme, theme);
    var btn = $("[data-testid='theme-toggle']");
    if (btn) btn.setAttribute("aria-pressed", String(theme === "dark"));
  }

  /* ==================== 6. 异步通道（竞态防护） ==================== */
  var catalogChannel = { seq: 0, ctrl: null };
  var detailChannel = { seq: 0, ctrl: null };
  var planChannel = { seq: 0, ctrl: null };

  function runCatalogQuery() {
    var seq = ++catalogChannel.seq;
    if (catalogChannel.ctrl) catalogChannel.ctrl.abort();
    var ctrl = new AbortController();
    catalogChannel.ctrl = ctrl;

    var params = {
      query: state.list.query,
      category: state.list.category,
      sortBy: state.list.sortBy,
      favoritesOnly: state.list.favoritesOnly,
      favoriteIds: state.favorites.slice()
    };

    API.queryCatalog(params, { signal: ctrl.signal })
      .then(function (data) {
        if (seq !== catalogChannel.seq) return;
        renderCatalog(data);
      })
      .catch(function (err) {
        if (isAbort(err) || seq !== catalogChannel.seq) return;
        toast("内容加载失败：" + (err && err.message ? err.message : "未知错误"), "danger");
      });
  }

  var scheduleCatalogQuery = debounce(runCatalogQuery, 200);

  function runPlanEval() {
    var seq = ++planChannel.seq;
    if (planChannel.ctrl) planChannel.ctrl.abort();
    var ctrl = new AbortController();
    planChannel.ctrl = ctrl;

    $("#estResult").innerHTML = '<div class="est-loading">正在测算…</div>';
    $("#estMilestones").innerHTML = "";

    API.evaluatePlan(
      {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      },
      { signal: ctrl.signal }
    )
      .then(function (result) {
        if (seq !== planChannel.seq) return;
        renderPlanResult(result);
        renderMilestones(result);
        renderCalendarStrip();
      })
      .catch(function (err) {
        if (isAbort(err) || seq !== planChannel.seq) return;
        $("#estResult").innerHTML =
          '<div class="est-conflict" data-testid="est-conflict">' +
          '<div class="conflict-title">' +
          ICONS.alert +
          "测算失败</div>" +
          '<p class="conflict-msg">' +
          esc(err && err.message ? err.message : "请稍后重试") +
          "</p></div>";
      });
  }

  var schedulePlanEval = debounce(runPlanEval, 140);

  function runDetail(type, id) {
    var seq = ++detailChannel.seq;
    if (detailChannel.ctrl) detailChannel.ctrl.abort();
    var ctrl = new AbortController();
    detailChannel.ctrl = ctrl;

    API.getDetail({ type: type, id: id }, { signal: ctrl.signal })
      .then(function (data) {
        if (seq !== detailChannel.seq) return;
        if (data.type === "project") state.projectCache[data.item.id] = data.item;
        if (data.type === "article") state.articleCache[data.item.id] = data.item;
        renderDetail(data);
      })
      .catch(function (err) {
        if (isAbort(err) || seq !== detailChannel.seq) return;
        renderDetailError(type, id, err);
      });
  }

  /* ==================== 7. 路由 ==================== */
  function parseRoute(hash) {
    var h = String(hash || "").replace(/^#/, "");
    if (h.indexOf("/article/") === 0) {
      return { name: "article", id: decodeURIComponent(h.slice(9)) };
    }
    if (h.indexOf("/project/") === 0) {
      return { name: "project", id: decodeURIComponent(h.slice(9)) };
    }
    return { name: "home" };
  }

  function navigate(hash) {
    if (location.hash === hash) {
      applyRoute(parseRoute(hash));
    } else {
      location.hash = hash;
    }
  }

  function applyRoute(route) {
    var prev = state.route;
    state.route = route;
    if (route.name === "home") {
      showHome();
    } else {
      if (prev.name === "home") state.pendingHomeScroll = window.scrollY;
      showDetail(route);
    }
  }

  function showHome() {
    $("#homeView").hidden = false;
    $("#detailView").hidden = true;
    document.title = "林澈 · 个人顾问主页与选型排期工作台";
    if (state.pendingHomeScroll != null) {
      var y = state.pendingHomeScroll;
      state.pendingHomeScroll = null;
      requestAnimationFrame(function () {
        window.scrollTo(0, y);
      });
    }
    updateNavSpy();
  }

  function showDetail(route) {
    $("#homeView").hidden = true;
    $("#detailView").hidden = false;
    window.scrollTo(0, 0);
    document.title = "加载中… · 林澈工作台";
    renderDetailSkeleton(route.name);
    runDetail(route.name === "project" ? "project" : "article", route.id);
    updateNavSpy();
  }

  function updateNavSpy() {
    if (state.route.name !== "home") {
      $$(".site-nav a").forEach(function (a) {
        a.classList.remove("is-active");
      });
      return;
    }
    var ids = [
      "hero-section",
      "project-list",
      "article-list",
      "estimator-section",
      "contact-section"
    ];
    var current = null;
    for (var i = 0; i < ids.length; i++) {
      var el = document.getElementById(ids[i]);
      if (!el) continue;
      if (el.getBoundingClientRect().top <= 140) current = ids[i];
    }
    $$(".site-nav a").forEach(function (a) {
      a.classList.toggle("is-active", a.getAttribute("data-target") === current);
    });
  }

  function goSection(id) {
    if (state.route.name !== "home") {
      navigate("#/");
      setTimeout(function () {
        var el = document.getElementById(id);
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
      }, 80);
      return;
    }
    var el = document.getElementById(id);
    if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  /* ==================== 8. 首屏渲染 ==================== */
  function renderHero() {
    var p = state.profile;
    $("#heroTitle").textContent = p.title;
    $("#heroName").textContent = p.name;
    $("#heroTagline").textContent = p.tagline;
    $("#heroBio").textContent = p.bio;
    $("#heroMetrics").innerHTML = p.metrics
      .map(function (m) {
        return (
          "<li><span>" + esc(m.label) + "</span><strong>" + esc(m.value) + "</strong></li>"
        );
      })
      .join("");
    $("#demoNotice").textContent = p.demoNotice;
    $("#footerStudio").textContent = p.studio + " · " + p.location;
    $("#footerNote").textContent = p.demoNotice;
    $("#contactEmailNote").textContent = "演示邮箱：" + p.contactEmail;
    $("#contactEmailSub").textContent = p.contactEmailNote;
  }

  function renderCategories() {
    $("#categoryFilter").innerHTML = state.categories
      .map(function (c) {
        return (
          '<button type="button" class="chip" data-testid="category-option" data-action="category" ' +
          'data-category="' + esc(c.id) + '" aria-pressed="' + (state.list.category === c.id) + '">' +
          esc(c.label) + "</button>"
        );
      })
      .join("");
  }

  function renderSortOptions() {
    $("#sortControl").innerHTML = state.sortOptions
      .map(function (o) {
        return '<option value="' + esc(o.id) + '">' + esc(o.label) + "</option>";
      })
      .join("");
    $("#sortControl").value = state.list.sortBy;
  }

  function syncFilterControls() {
    $$("#categoryFilter [data-testid='category-option']").forEach(function (btn) {
      btn.setAttribute(
        "aria-pressed",
        String(btn.getAttribute("data-category") === state.list.category)
      );
    });
    $("#favoriteFilter").setAttribute("aria-pressed", String(!!state.list.favoritesOnly));
    $("#sortControl").value = state.list.sortBy;
    var input = $("#searchInput");
    if (input.value !== state.list.query) input.value = state.list.query;
    $("#searchClear").hidden = !state.list.query;
  }

  /* ==================== 9. 列表渲染 ==================== */
  function isFav(id) {
    return state.favorites.indexOf(id) >= 0;
  }

  function isCompared(id) {
    return state.compare.indexOf(id) >= 0;
  }

  function renderProjectList(projects) {
    var box = $("#projectList");
    if (!projects) {
      box.innerHTML = '<p class="inline-hint">正在加载项目档案…</p>';
      return;
    }
    if (!projects.length) {
      box.innerHTML = "";
      return;
    }
    box.innerHTML = projects
      .map(function (p) {
        var fav = isFav(p.id);
        var cmp = isCompared(p.id);
        return (
          '<article class="project-card" data-testid="project-card" data-id="' + esc(p.id) + '">' +
          '<div class="pc-top"><span class="pc-cat">' + esc(p.categoryLabel) + "</span>" +
          '<span class="pc-date">' + esc(p.date) + "</span></div>" +
          '<h3 class="pc-title">' + esc(p.title) + "</h3>" +
          '<p class="pc-summary">' + esc(p.summary) + "</p>" +
          '<div class="pc-meta"><span>工程复杂度 <b>' + p.depthScore + "</b></span>" +
          "<span>参考周期 <b>" + esc(p.durationHint) + "</b></span></div>" +
          '<div class="pc-tags">' +
          p.tags.map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join("") +
          "</div>" +
          '<div class="pc-foot">' +
          '<button type="button" class="btn btn-ghost" data-testid="project-open" data-action="open-project" data-id="' + esc(p.id) + '">查看详情</button>' +
          '<div class="pc-actions">' +
          '<button type="button" class="icon-btn" data-testid="favorite-btn" data-action="toggle-favorite" data-id="' + esc(p.id) + '" aria-pressed="' + fav + '" title="收藏 / 取消收藏" aria-label="收藏">' + ICONS.star + "</button>" +
          '<button type="button" class="icon-btn" data-testid="compare-toggle" data-action="toggle-compare" data-id="' + esc(p.id) + '" aria-pressed="' + cmp + '" title="加入对比篮" aria-label="加入对比">' + ICONS.compare + "</button>" +
          "</div></div></article>"
        );
      })
      .join("");
  }

  function renderArticleList(articles) {
    var box = $("#articleList");
    if (!articles) {
      box.innerHTML = '<p class="inline-hint">正在加载实测手记…</p>';
      return;
    }
    if (!articles.length) {
      box.innerHTML = "";
      return;
    }
    box.innerHTML = articles
      .map(function (a) {
        return (
          '<article class="article-card" data-testid="article-card" data-id="' + esc(a.id) + '">' +
          '<div class="ac-meta"><span class="ac-cat">' + esc(a.category) + "</span>" +
          "<span>" + esc(a.date) + "</span><span>约 " + a.readingMinutes + " 分钟</span>" +
          "<span>" + a.tocCount + " 个章节</span></div>" +
          '<h3 class="ac-title">' + esc(a.title) + "</h3>" +
          '<p class="ac-summary">' + esc(a.summary) + "</p>" +
          '<div class="ac-foot">' +
          '<div class="ac-tags">' +
          a.tags.map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join("") +
          "</div>" +
          '<button type="button" class="link-btn" data-testid="article-open" data-action="open-article" data-id="' + esc(a.id) + '">阅读全文' +
          '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h13M13 6l6 6-6 6"/></svg></button>' +
          "</div></article>"
        );
      })
      .join("");
  }

  function renderCatalog(data) {
    state.lastCatalog = data;
    data.projects.forEach(function (p) {
      state.projectCache[p.id] = p;
    });
    data.articles.forEach(function (a) {
      state.articleCache[a.id] = a;
    });
    renderProjectList(data.projects);
    renderArticleList(data.articles);
    renderCompareBar();

    var empty = data.projects.length === 0 && data.articles.length === 0;
    $("#emptyState").hidden = !empty;
    if (empty) renderEmptyState();
    $("#projectEmptyHint").hidden = data.projects.length > 0 || empty;
    $("#articleEmptyHint").hidden = data.articles.length > 0 || empty;
  }

  function renderEmptyState() {
    var q = state.list.query;
    var hasFilter =
      !!q || state.list.category !== "all" || !!state.list.favoritesOnly;
    var suggestions = ["回归", "状态机", "离线", "深色", "竞态", "分块"];
    var html = "<h3>没有找到匹配的内容</h3>";
    html += hasFilter
      ? "<p>换个关键词，或清除筛选条件后再试。" +
        (q ? " 当前搜索：<strong>" + esc(q) + "</strong>" : "") +
        (state.list.favoritesOnly ? " 当前仅显示已收藏项目。" : "") +
        "</p>"
      : "<p>暂时没有可展示的内容。</p>";
    html +=
      '<div class="empty-actions"><span class="sugg-label">试试搜索</span>' +
      suggestions
        .map(function (s) {
          return (
            '<button type="button" class="sugg-chip" data-action="suggestion" data-q="' +
            esc(s) + '">' + esc(s) + "</button>"
          );
        })
        .join("") +
      "</div>";
    html +=
      '<div class="empty-actions"><button type="button" class="btn btn-ghost" data-action="empty-reset">清除全部筛选条件</button></div>';
    $("#emptyState").innerHTML = html;
  }

  /* ==================== 10. 排期测算 ==================== */
  function normalizePlan(raw) {
    var dp = (state.bootstrap && state.bootstrap.defaultPlan) || {
      modeId: "diag",
      addonIds: [],
      scaleId: "standard",
      startWeek: "2026-W49"
    };
    var p = raw || {};
    var modeId = p.modeId || dp.modeId;
    var scaleId = p.scaleId || dp.scaleId;
    var startWeek = p.startWeek || dp.startWeek;
    var addonIds = Array.isArray(p.addonIds) ? p.addonIds.slice() : [];

    if (!state.catalog.modes.some(function (m) { return m.id === modeId; })) modeId = dp.modeId;
    if (!state.catalog.scales.some(function (s) { return s.id === scaleId; })) scaleId = dp.scaleId;
    addonIds = addonIds.filter(function (id) {
      return state.catalog.addons.some(function (a) { return a.id === id; });
    });
    var weekOk = state.catalog.calendarWeeks.some(function (w) {
      return w.week === startWeek && w.selectableAsStart;
    });
    if (!weekOk) startWeek = dp.startWeek;

    return { modeId: modeId, addonIds: addonIds, scaleId: scaleId, startWeek: startWeek };
  }

  function computeTotalWeeks(plan) {
    var cat = state.catalog;
    var mode =
      cat.modes.find(function (m) { return m.id === plan.modeId; }) || cat.modes[0];
    var addons = cat.addons.filter(function (a) {
      return plan.addonIds.indexOf(a.id) >= 0;
    });
    var scale =
      cat.scales.find(function (s) { return s.id === plan.scaleId; }) || cat.scales[0];
    return (
      mode.baseWeeks +
      addons.reduce(function (sum, a) { return sum + a.addWeeks; }, 0) +
      scale.weekDelta
    );
  }

  function buildPlannerControls() {
    var cat = state.catalog;

    $("#estModes").innerHTML = cat.modes
      .map(function (m) {
        return (
          '<button type="button" class="option-item" data-testid="est-type" data-action="est-mode" ' +
          'data-id="' + esc(m.id) + '" aria-pressed="false">' +
          '<span class="option-marker"></span>' +
          '<span class="option-text"><span class="option-title">' + esc(m.label) + "</span>" +
          '<span class="option-desc">' + esc(m.description) + "</span></span></button>"
        );
      })
      .join("");

    $("#estAddons").innerHTML = cat.addons
      .map(function (a) {
        return (
          '<button type="button" class="option-item" data-kind="checkbox" data-testid="est-addon" data-action="est-addon" ' +
          'data-id="' + esc(a.id) + '" aria-pressed="false">' +
          '<span class="option-marker"></span>' +
          '<span class="option-text"><span class="option-title">' + esc(a.label) + "</span>" +
          '<span class="option-desc">+' + a.addWeeks + " 周 · +" + a.addMinK + "k–" + a.addMaxK + "k</span></span></button>"
        );
      })
      .join("");

    $("#estScales").innerHTML = cat.scales
      .map(function (s) {
        var meta = [];
        if (s.weekDelta) meta.push("周期 +" + s.weekDelta + " 周");
        meta.push("预算 ×" + s.priceMultiplier);
        return (
          '<button type="button" class="option-item" data-action="est-scale" ' +
          'data-id="' + esc(s.id) + '" aria-pressed="false">' +
          '<span class="option-marker"></span>' +
          '<span class="option-text"><span class="option-title">' + esc(s.label) + "</span>" +
          '<span class="option-desc">' + meta.join(" · ") + "</span></span></button>"
        );
      })
      .join("");

    $("#estStartWeek").innerHTML = cat.calendarWeeks
      .filter(function (w) { return w.selectableAsStart; })
      .map(function (w) {
        return (
          '<option value="' + esc(w.week) + '">' + esc(w.week) + " · " + esc(w.label) +
          (w.busy ? "（忙碌）" : "") + "</option>"
        );
      })
      .join("");
  }

  function syncPlannerControls() {
    $$("#estModes [data-testid='est-type']").forEach(function (btn) {
      btn.setAttribute("aria-pressed", String(btn.getAttribute("data-id") === state.plan.modeId));
    });
    $$("#estAddons [data-testid='est-addon']").forEach(function (btn) {
      var on = state.plan.addonIds.indexOf(btn.getAttribute("data-id")) >= 0;
      btn.setAttribute("aria-pressed", String(on));
    });
    $$("#estScales [data-id]").forEach(function (btn) {
      btn.setAttribute("aria-pressed", String(btn.getAttribute("data-id") === state.plan.scaleId));
    });
    $("#estStartWeek").value = state.plan.startWeek;

    var mode = state.catalog.modes.find(function (m) { return m.id === state.plan.modeId; });
    $("#estModeHint").textContent = mode
      ? mode.baseWeeks + " 周起 · 基础预算 " + mode.baseMinK + "k–" + mode.baseMaxK + "k"
      : "";
    renderCalendarStrip();
  }

  function afterPlanChange() {
    saveJSON(STORE.plan, state.plan);
    syncPlannerControls();
    schedulePlanEval();
    renderAttachedSummary();
    updateHistoryButtons();
  }

  function renderPlanResult(result) {
    state.planResult = result;
    var conflict = result.conflict && result.conflict.hasConflict;
    var html = "";

    html +=
      '<div class="est-kpis">' +
      '<div class="kpi"><div class="kpi-label">总交付周期</div>' +
      '<div class="kpi-value">' + result.totalWeeks + "<small>周</small></div></div>" +
      '<div class="kpi"><div class="kpi-label">参考预算区间</div>' +
      '<div class="kpi-value">' + result.budgetMinK + "–" + result.budgetMaxK + "<small>k</small></div></div>" +
      '<div class="kpi"><div class="kpi-label">启动 / 收尾</div>' +
      '<div class="kpi-value" style="font-size:16px">' + esc(result.startWeekLabel) +
      " → " + esc(result.endWeekLabel) + "</div></div>" +
      "</div>";

    html +=
      '<div class="est-range"><span>合作模式：<b>' + esc(result.modeLabel) + "</b></span>" +
      "<span>业务规模：<b>" + esc(result.scaleLabel) + "</b></span>" +
      "<span>附加模块：<b>" +
      (result.addonLabels.length ? esc(result.addonLabels.join("、")) : "无") +
      "</b></span></div>";

    if (conflict) {
      html +=
        '<div class="est-conflict" data-testid="est-conflict">' +
        '<div class="conflict-title">' + ICONS.alert + "排期冲突提醒</div>" +
        '<p class="conflict-msg">' + esc(result.conflict.message) + "</p>" +
        '<div class="conflict-weeks">' +
        result.conflict.busyWeeks
          .map(function (b) {
            return (
              '<span class="conflict-chip">' + esc(b.label) + " · " + esc(b.reason) + "</span>"
            );
          })
          .join("") +
        "</div>" +
        '<div class="conflict-actions">' +
        '<button type="button" class="btn btn-warn" data-action="est-resolve-conflict">' +
        ICONS.calendar + "一键顺延至连续空闲周</button></div></div>";
    } else {
      html +=
        '<div class="est-ok">' + ICONS.check +
        "当前排期未撞上忙碌周次，可以放心带入咨询单。</div>";
    }

    $("#estResult").innerHTML = html;
  }

  function renderMilestones(result) {
    var html = '<p class="milestones-title">分阶段里程碑排期</p>';
    html += result.milestones
      .map(function (m) {
        return (
          '<div class="milestone">' +
          '<span class="ms-phase">' + esc(m.phase) + "</span>" +
          '<div class="ms-title">' + esc(m.title) + "</div>" +
          '<div class="ms-meta">' + m.weeks + " 周 · " + esc(m.weekRangeLabel) + "</div>" +
          '<div class="ms-deliver">交付：' + esc(m.deliverable) + "</div>" +
          "</div>"
        );
      })
      .join("");
    $("#estMilestones").innerHTML = html;
  }

  function renderCalendarStrip() {
    var weeks = state.catalog.calendarWeeks;
    var startIdx = -1;
    for (var i = 0; i < weeks.length; i++) {
      if (weeks[i].week === state.plan.startWeek) {
        startIdx = i;
        break;
      }
    }
    if (startIdx < 0) startIdx = 0;
    var total = computeTotalWeeks(state.plan);

    $("#calendarStrip").innerHTML = weeks
      .map(function (w, i) {
        var cls = "cal-cell";
        if (w.busy) cls += " is-busy";
        if (i >= startIdx && i < startIdx + total) cls += " is-span";
        if (w.week === state.plan.startWeek) cls += " is-selected";
        if (w.selectableAsStart) cls += " is-selectable";

        var stateText = w.busy
          ? "忙碌"
          : w.week === state.plan.startWeek
          ? "启动周"
          : w.selectableAsStart
          ? "可约"
          : "—";

        var action = w.selectableAsStart
          ? ' data-action="cal-week" data-week="' + esc(w.week) + '"'
          : "";
        var role = w.selectableAsStart ? ' role="button" tabindex="0"' : "";

        return (
          '<button type="button" class="' + cls + '"' + action + role + ' aria-label="' +
          esc(w.week + " " + w.label + (w.busy ? " 忙碌" : "")) + '">' +
          '<span class="cal-week">' + esc(w.week.replace(/^.*-W/, "W")) + "</span>" +
          '<span class="cal-label">' + esc(w.label) + "</span>" +
          '<span class="cal-state">' + stateText + "</span></button>"
        );
      })
      .join("");
  }

  function resolveConflict() {
    var weeks = state.catalog.calendarWeeks;
    var total = computeTotalWeeks(state.plan);
    var found = null;

    for (var i = 0; i < weeks.length; i++) {
      var w = weeks[i];
      if (!w.selectableAsStart) continue;
      if (i + total > weeks.length) continue;
      var span = weeks.slice(i, i + total);
      var hasBusy = span.some(function (x) { return x.busy; });
      if (hasBusy) continue;
      found = w;
      break;
    }

    if (!found) {
      toast("近期开放档期内没有可容纳完整周期的连续空闲周，请减少附加模块或调整规模", "warn");
      return;
    }

    commit();
    state.plan.startWeek = found.week;
    afterPlanChange();
    toast("已顺延至空闲档期：" + found.label + "（" + found.week + "）", "ok");
  }

  /* ==================== 11. 对比篮 / 对比面板 ==================== */
  function metricListOf(p) {
    if (Array.isArray(p.metricList) && p.metricList.length) return p.metricList;
    var axes = Array.isArray(p.radarAxes) && p.radarAxes.length ? p.radarAxes : DEFAULT_AXES;
    return axes.map(function (ax) {
      return { axis: ax, score: Number((p.metrics && p.metrics[ax]) || 0) };
    });
  }

  function radarSVG(items, axes, testid) {
    var size = 340;
    var cx = size / 2;
    var cy = size / 2;
    var radius = size / 2 - 46;
    var n = axes.length;

    function point(i, r) {
      var angle = (Math.PI * 2 * i) / n - Math.PI / 2;
      return [cx + Math.cos(angle) * r, cy + Math.sin(angle) * r];
    }

    var s =
      '<svg viewBox="0 0 ' + size + " " + size + '"' +
      (testid ? ' data-testid="' + testid + '"' : "") +
      ' role="img" aria-label="项目能力多维对比图">';

    [0.25, 0.5, 0.75, 1].forEach(function (f) {
      var pts = axes
        .map(function (_, i) { return point(i, radius * f).join(","); })
        .join(" ");
      s += '<polygon points="' + pts + '" style="fill:none;stroke:var(--border-strong);stroke-width:1"/>';
    });

    axes.forEach(function (ax, i) {
      var p = point(i, radius);
      s += '<line x1="' + cx + '" y1="' + cy + '" x2="' + p[0] + '" y2="' + p[1] +
        '" style="stroke:var(--border);stroke-width:1"/>';
    });

    axes.forEach(function (ax, i) {
      var p = point(i, radius + 24);
      var anchor = Math.abs(p[0] - cx) < 8 ? "middle" : p[0] > cx ? "start" : "end";
      s += '<text x="' + p[0] + '" y="' + (p[1] + 4) + '" text-anchor="' + anchor +
        '" font-size="11" style="fill:var(--text-3)">' + esc(ax) + "</text>";
    });

    items.forEach(function (item, idx) {
      var color = COMPARE_COLORS[idx % COMPARE_COLORS.length];
      var list = metricListOf(item);
      var pts = list
        .map(function (m, i) { return point(i, radius * (Math.max(0, Math.min(100, m.score)) / 100)).join(","); })
        .join(" ");
      s += '<polygon points="' + pts +
        '" style="fill:' + color + ";fill-opacity:.16;stroke:" + color +
        ';stroke-width:2;stroke-linejoin:round"/>';
      list.forEach(function (m, i) {
        var p = point(i, radius * (Math.max(0, Math.min(100, m.score)) / 100));
        s += '<circle cx="' + p[0] + '" cy="' + p[1] + '" r="3" style="fill:' + color + '"/>';
      });
    });

    s += "</svg>";
    return s;
  }

  function toggleCompare(id) {
    var idx = state.compare.indexOf(id);
    if (idx < 0 && state.compare.length >= 3) {
      toast("最多同时对比 3 份方案，请先移除一项", "warn");
      return "full";
    }
    commit();
    if (idx >= 0) {
      state.compare.splice(idx, 1);
    } else {
      state.compare.push(id);
    }
    saveJSON(STORE.compare, state.compare);
    if (state.lastCatalog) renderProjectList(state.lastCatalog.projects);
    renderCompareBar();
    if (state.compareOpen) renderComparePanel();
    updateHistoryButtons();
    return idx >= 0 ? "removed" : "added";
  }

  function clearCompare() {
    if (!state.compare.length) return;
    commit();
    state.compare = [];
    saveJSON(STORE.compare, state.compare);
    if (state.lastCatalog) renderProjectList(state.lastCatalog.projects);
    renderCompareBar();
    if (state.compareOpen) renderComparePanel();
    updateHistoryButtons();
  }

  function renderCompareBar() {
    var bar = $("#compareBar");
    if (!state.compare.length) {
      bar.hidden = true;
      document.body.classList.remove("has-compare-bar");
      return;
    }
    bar.hidden = false;
    document.body.classList.add("has-compare-bar");

    var chips = state.compare
      .map(function (id) {
        var p = state.projectCache[id];
        var title = p ? p.title : id;
        return (
          '<span class="cb-chip"><span title="' + esc(title) + '">' + esc(shorten(title, 18)) + "</span>" +
          '<button type="button" data-action="compare-remove" data-id="' + esc(id) +
          '" aria-label="从对比篮移除">×</button></span>'
        );
      })
      .join("");

    bar.innerHTML =
      '<span class="cb-label">对比篮 ' + state.compare.length + "/3</span>" +
      '<div class="cb-chips">' + chips + "</div>" +
      '<div class="cb-actions">' +
      '<button type="button" class="btn btn-primary" data-testid="compare-open" data-action="compare-open"' +
      (state.compare.length < 2 ? " disabled" : "") + ">打开对比</button>" +
      '<button type="button" class="btn btn-ghost" data-testid="compare-clear" data-action="compare-clear">清空</button>' +
      "</div>";
  }

  var savedFocus = null;

  function openComparePanel() {
    if (state.compare.length < 2) {
      toast("请至少选择 2 份项目再打开横向对比", "warn");
      return;
    }
    state.compareOpen = true;
    renderComparePanel();
    $("#comparePanel").hidden = false;
    savedFocus = document.activeElement;
    var closeBtn = $("[data-testid='compare-close']");
    if (closeBtn) closeBtn.focus();
  }

  function closeComparePanel() {
    if (!state.compareOpen) return;
    state.compareOpen = false;
    $("#comparePanel").hidden = true;
    if (savedFocus && typeof savedFocus.focus === "function") {
      try {
        savedFocus.focus({ preventScroll: true });
      } catch (e) {
        savedFocus.focus();
      }
    }
    savedFocus = null;
  }

  function renderComparePanel() {
    var body = $("#compareBody");
    var items = state.compare
      .map(function (id) { return state.projectCache[id]; })
      .filter(Boolean);

    if (items.length < 2) {
      body.innerHTML =
        '<div class="compare-empty">请至少选择 2 份项目再打开横向对比。</div>';
      return;
    }

    var axes =
      Array.isArray(items[0].radarAxes) && items[0].radarAxes.length
        ? items[0].radarAxes
        : DEFAULT_AXES;

    var legend = items
      .map(function (p, i) {
        return (
          '<div class="radar-legend-item">' +
          '<span class="radar-swatch" style="background:' + COMPARE_COLORS[i % COMPARE_COLORS.length] + '"></span>' +
          "<div><b>" + esc(p.title) + "</b><span>" + esc(p.categoryLabel) +
          " · 工程复杂度 " + p.depthScore + "</span></div></div>"
        );
      })
      .join("");

    var chart =
      '<div class="compare-chart-block"><div class="compare-chart-grid">' +
      '<div class="radar-wrap">' + radarSVG(items, axes, "compare-chart") + "</div>" +
      '<div class="radar-legend">' + legend + "</div></div></div>";

    var rows = [
      ["业务方向", function (p) { return p.categoryLabel; }],
      ["更新时间", function (p) { return p.date; }],
      ["工程复杂度", function (p) { return String(p.depthScore); }],
      ["参考周期", function (p) { return p.durationHint; }],
      ["方案摘要", function (p) { return p.summary; }],
      ["适用场景", function (p) { return p.scenario; }],
      ["交付物", function (p) { return p.deliverables.join("；"); }],
      ["标签", function (p) { return p.tags.join("、"); }]
    ];

    var head =
      "<tr><th></th>" +
      items.map(function (p) { return "<th>" + esc(p.title) + "</th>"; }).join("") +
      "</tr>";
    var tableBody = rows
      .map(function (row) {
        return (
          '<tr><th scope="row">' + row[0] + "</th>" +
          items
            .map(function (p) { return "<td>" + esc(row[1](p)) + "</td>"; })
            .join("") +
          "</tr>"
        );
      })
      .join("");

    var table =
      '<div class="compare-table-wrap"><table class="compare-table">' +
      "<thead>" + head + "</thead><tbody>" + tableBody + "</tbody></table></div>";

    body.innerHTML = chart + table;
  }

  /* ==================== 12. 详情视图 ==================== */
  var detailCleanup = null;

  function renderDetailSkeleton(type) {
    if (detailCleanup) {
      detailCleanup();
      detailCleanup = null;
    }
    var html =
      '<div class="detail-back-row"><button type="button" class="btn btn-ghost" data-testid="detail-back" data-action="detail-back">' +
      ICONS.back + "返回列表</button></div>" +
      '<div class="detail-meta"><span>正在读取内容…</span></div>' +
      '<h1 class="detail-title" data-testid="detail-title">加载中…</h1>' +
      '<p class="detail-lede">正在从本地模拟服务获取完整内容，请稍候。</p>';
    if (type === "article") {
      html +=
        '<div class="article-layout"><aside class="article-side">' +
        '<div class="read-progress"><span data-read-progress></span></div>' +
        '<nav class="toc" data-testid="article-toc"><p class="toc-title">目录</p></nav></aside>' +
        '<article class="article-body" data-testid="detail-body">正在加载正文…</article></div>';
    }
    $("#detailView").innerHTML = html;
  }

  function renderDetail(data) {
    if (data.type === "project") renderProjectDetail(data.item);
    else renderArticleDetail(data.item);
  }

  function renderProjectDetail(p) {
    if (detailCleanup) {
      detailCleanup();
      detailCleanup = null;
    }
    var html = "";
    html +=
      '<div class="detail-back-row"><button type="button" class="btn btn-ghost" data-testid="detail-back" data-action="detail-back">' +
      ICONS.back + "返回项目列表</button></div>";
    html +=
      '<div class="detail-meta"><span class="pc-cat">' + esc(p.categoryLabel) + "</span>" +
      "<span>" + esc(p.date) + "</span><span>" + esc(p.durationHint) + "</span>" +
      "<span>工程复杂度 " + p.depthScore + "</span></div>";
    html += '<h1 class="detail-title" data-testid="detail-title">' + esc(p.title) + "</h1>";
    html += '<p class="detail-lede">' + esc(p.summary) + "</p>";
    html +=
      '<div class="detail-tags">' +
      p.tags.map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join("") +
      "</div>";

    html += '<div class="detail-grid"><div class="detail-main">';
    html +=
      '<section class="detail-section"><h2>方案详述</h2>' +
      p.detailParagraphs
        .map(function (x) { return "<p>" + esc(x) + "</p>"; })
      .join("") + "</section>";
    html +=
      '<section class="detail-section"><h2>交付物</h2><ul class="deliver-list">' +
      p.deliverables
        .map(function (x) { return "<li>" + esc(x) + "</li>"; })
        .join("") + "</ul></section>";
    html +=
      '<section class="detail-section"><h2>架构说明</h2><p>' +
      esc(p.architectureNotes) + "</p></section>";
    html += '</div><aside class="detail-side">';

    html +=
      '<div class="side-card"><h3>能力维度</h3>' +
      radarSVG([p], Array.isArray(p.radarAxes) && p.radarAxes.length ? p.radarAxes : DEFAULT_AXES, null) +
      "</div>";
    html +=
      '<div class="side-card"><h3>量化指标</h3>' +
      metricListOf(p)
        .map(function (m) {
          return (
            '<div class="metric-row"><span>' + esc(m.axis) + "</span><b>" + m.score + "</b></div>"
          );
        })
        .join("") + "</div>";
    html +=
      '<div class="side-card scenario-box"><h3>适用场景</h3>' + esc(p.scenario) + "</div>";
    html +=
      '<div class="side-card"><button type="button" class="btn btn-primary" data-action="detail-add-compare" data-id="' +
      esc(p.id) + '">' + ICONS.compare + "加入对比篮</button></div>";
    html += "</aside></div>";

    $("#detailView").innerHTML = html;
    document.title = p.title + " · 林澈工作台";
  }

  function renderArticleDetail(a) {
    if (detailCleanup) {
      detailCleanup();
      detailCleanup = null;
    }
    var html = "";
    html +=
      '<div class="detail-back-row"><button type="button" class="btn btn-ghost" data-testid="detail-back" data-action="detail-back">' +
      ICONS.back + "返回长文列表</button></div>";
    html +=
      '<div class="detail-meta"><span class="ac-cat">' + esc(a.category) + "</span>" +
      "<span>" + esc(a.date) + "</span><span>约 " + a.readingMinutes + " 分钟</span>" +
      "<span>" + a.toc.length + " 个章节</span></div>";
    html += '<h1 class="detail-title" data-testid="detail-title">' + esc(a.title) + "</h1>";
    html += '<p class="detail-lede">' + esc(a.summary) + "</p>";
    html +=
      '<div class="detail-tags">' +
      a.tags.map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join("") +
      "</div>";

    html +=
      '<div class="article-layout"><aside class="article-side">' +
      '<div class="read-progress"><span data-read-progress></span></div>' +
      '<nav class="toc" data-testid="article-toc"><p class="toc-title">目录</p>' +
      a.toc
        .map(function (t) {
          return (
            '<a href="#' + esc(t.id) + '" data-action="toc-jump" data-id="' + esc(t.id) +
            '" class="' + (t.level >= 3 ? "toc-h3" : "") + '">' + esc(t.title) + "</a>"
          );
        })
        .join("") +
      '</nav></aside>' +
      '<article class="article-body" data-testid="detail-body">' + a.bodyHtml + "</article></div>";

    html +=
      '<div class="article-pager">' +
      '<button type="button" class="pager-btn" data-action="article-prev" data-id="' + esc(a.prevArticle.id) + '">' +
      '<span class="pager-dir">← 上一篇</span><span class="pager-title">' + esc(a.prevArticle.title) + "</span></button>" +
      '<button type="button" class="pager-btn next" data-action="article-next" data-id="' + esc(a.nextArticle.id) + '">' +
      '<span class="pager-dir">下一篇 →</span><span class="pager-title">' + esc(a.nextArticle.title) + "</span></button>" +
      "</div>";

    $("#detailView").innerHTML = html;
    document.title = a.title + " · 林澈工作台";
    bindArticleReading();
  }

  function bindArticleReading() {
    var body = $("[data-testid='detail-body']");
    if (!body) return;
    var headings = $$("h2[id], h3[id]", body);
    var tocLinks = $$("[data-action='toc-jump']");
    var bar = $("[data-read-progress]");
    var ticking = false;

    function update() {
      ticking = false;
      var doc = document.documentElement;
      var max = doc.scrollHeight - window.innerHeight;
      var ratio = max > 0 ? Math.min(1, Math.max(0, window.scrollY / max)) : 0;
      if (bar) bar.style.transform = "scaleX(" + ratio + ")";

      var activeId = null;
      for (var i = 0; i < headings.length; i++) {
        if (headings[i].getBoundingClientRect().top <= 120) activeId = headings[i].id;
        else break;
      }
      if (activeId) {
        tocLinks.forEach(function (link) {
          link.classList.toggle("is-active", link.getAttribute("data-id") === activeId);
        });
      }
    }

    function onScroll() {
      if (!ticking) {
        ticking = true;
        requestAnimationFrame(update);
      }
    }

    window.addEventListener("scroll", onScroll, { passive: true });
    detailCleanup = function () {
      window.removeEventListener("scroll", onScroll);
    };
    update();
  }

  function renderDetailError(type, id, err) {
    if (detailCleanup) {
      detailCleanup();
      detailCleanup = null;
    }
    $("#detailView").innerHTML =
      '<div class="detail-back-row"><button type="button" class="btn btn-ghost" data-testid="detail-back" data-action="detail-back">' +
      ICONS.back + "返回列表</button></div>" +
      '<h1 class="detail-title" data-testid="detail-title">无法打开内容</h1>' +
      '<p class="detail-lede">' +
      esc(err && err.message ? err.message : "内容不存在或已被移除。") + "</p>" +
      '<div class="empty-actions"><button type="button" class="btn btn-ghost" data-action="detail-back">返回列表</button></div>';
  }

  /* ==================== 13. 合作咨询 ==================== */
  function fieldElement(field) {
    if (field === "name") return $("#contactName");
    if (field === "email") return $("#contactEmail");
    return $("#contactMessage");
  }

  function validateField(field, value) {
    var v = String(value == null ? "" : value).trim();
    if (field === "name") {
      if (!v) return "请填写姓名或团队称呼";
      if (v.length > 60) return "姓名不能超过 60 字";
      return "";
    }
    if (field === "email") {
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(v)) return "请填写格式正确的回复邮箱";
      return "";
    }
    if (field === "message") {
      if (v.length < 10) return "合作留言至少 10 字（当前 " + v.length + " 字）";
      if (v.length > 500) return "合作留言不能超过 500 字（当前 " + v.length + " 字）";
      return "";
    }
    return "";
  }

  function validatePayload(payload) {
    var fields = ["name", "email", "message"];
    for (var i = 0; i < fields.length; i++) {
      var msg = validateField(fields[i], payload[fields[i]]);
      if (msg) return { field: fields[i], message: msg };
    }
    return null;
  }

  function collectPayload() {
    return {
      name: $("#contactName").value.trim(),
      email: $("#contactEmail").value.trim(),
      message: $("#contactMessage").value.trim(),
      comparedProjectIds: state.compare.slice(),
      planSnapshot: {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      }
    };
  }

  function showFieldError(field, message) {
    var err = $('[data-field-error="' + field + '"]');
    if (err) {
      err.textContent = message;
      err.hidden = false;
    }
    var input = fieldElement(field);
    if (input) input.setAttribute("aria-invalid", "true");
  }

  function clearFieldError(field) {
    var err = $('[data-field-error="' + field + '"]');
    if (err) {
      err.textContent = "";
      err.hidden = true;
    }
    var input = fieldElement(field);
    if (input) input.removeAttribute("aria-invalid");
  }

  function showContactError(message, mode) {
    var box = $("#contactError");
    box.textContent = message;
    box.hidden = false;
    box.classList.toggle("is-retryable", mode === "retryable");
    state.contactErrorMode = mode || "error";
  }

  function clearContactError() {
    var box = $("#contactError");
    box.hidden = true;
    box.textContent = "";
    box.classList.remove("is-retryable");
    state.contactErrorMode = null;
  }

  function updateCharCount() {
    var len = $("#contactMessage").value.length;
    var el = $("#charCount");
    el.textContent = len + " / 500";
    el.classList.toggle("is-near", len > 450 && len <= 500);
    el.classList.toggle("is-over", len > 500);
  }

  function setSubmitting(flag) {
    state.submitting = flag;
    var btn = $("#contactSubmit");
    btn.disabled = flag;
    btn.classList.toggle("is-busy", flag);
    var label = $(".btn-label", btn);
    if (label) label.textContent = flag ? "正在提交…" : "提交合作咨询单";
  }

  function showRetry() {
    $("#contactRetry").hidden = false;
  }

  function hideRetry() {
    $("#contactRetry").hidden = true;
  }

  function onFieldInput(field) {
    var input = fieldElement(field);
    var message = validateField(field, input.value);
    if (message) showFieldError(field, message);
    else clearFieldError(field);

    if (state.contactErrorMode === "validation") {
      var payload = collectPayload();
      if (!validatePayload(payload)) clearContactError();
    }
    updateCharCount();
    scheduleDraftSave();
  }

  var scheduleDraftSave = debounce(function () {
    state.draft = {
      name: $("#contactName").value,
      email: $("#contactEmail").value,
      message: $("#contactMessage").value
    };
    saveJSON(STORE.draft, state.draft);
  }, 260);

  function restoreDraft() {
    $("#contactName").value = state.draft.name || "";
    $("#contactEmail").value = state.draft.email || "";
    $("#contactMessage").value = state.draft.message || "";
    updateCharCount();
  }

  function submitInquiry() {
    if (state.submitting) return;

    var payload = collectPayload();
    var invalid = validatePayload(payload);
    if (invalid) {
      showFieldError(invalid.field, invalid.message);
      showContactError(invalid.message, "validation");
      var input = fieldElement(invalid.field);
      if (input) input.focus();
      return;
    }

    if (
      state.planResult &&
      state.planResult.conflict &&
      state.planResult.conflict.hasConflict
    ) {
      showContactError(
        "当前排期方案仍与忙碌周次冲突（" + state.planResult.conflict.message +
        "）。请先在排期测算区一键顺延到空闲档期后再提交。",
        "conflict"
      );
      toast("提交被拦截：请先消解排期冲突", "warn");
      return;
    }

    clearContactError();
    hideRetry();
    setSubmitting(true);

    API.submitInquiry(payload)
      .then(function (res) {
        onInquirySuccess(res);
      })
      .catch(function (err) {
        if (isAbort(err)) return;
        onInquiryError(err);
      })
      .finally(function () {
        setSubmitting(false);
      });
  }

  function onInquirySuccess(res) {
    clearContactError();
    hideRetry();
    removeKey(STORE.draft);
    state.draft = { name: "", email: "", message: "" };

    $("#contactName").value = "";
    $("#contactEmail").value = "";
    $("#contactMessage").value = "";
    updateCharCount();

    $("#receiptId").textContent = res.inquiryId;
    $("#receiptText").textContent = res.formattedSummary;
    $("#contactReceipt").setAttribute("data-summary", res.formattedSummary);
    $("#contactReceipt").hidden = false;
    $("#contactReceipt").scrollIntoView({ behavior: "smooth", block: "nearest" });
    toast("提交成功，回执单号 " + res.inquiryId, "ok");
  }

  function onInquiryError(err) {
    var code = err && err.code;
    if (code === "VALIDATION_ERROR") {
      var field = (err && err.field) || "message";
      showFieldError(field, err.message);
      showContactError(err.message, "validation");
    } else if (code === "SERVICE_BUSY") {
      showContactError(err.message + " 你的填写内容已保留，可直接重试。", "retryable");
      showRetry();
    } else if (code === "DUPLICATE_SUBMIT") {
      showContactError(err.message, "retryable");
    } else if (code === "SCHEDULE_CONFLICT") {
      showContactError(err.message, "conflict");
      toast("提交被拦截：排期冲突未消解", "warn");
    } else {
      showContactError(
        (err && err.message) || "提交失败，请稍后重试。",
        "error"
      );
    }
  }

  function copyReceipt() {
    var text =
      $("#contactReceipt").getAttribute("data-summary") ||
      $("#receiptText").textContent ||
      "";
    var btn = $("#contactCopy");
    var label = $(".copy-label", btn);

    function done(ok) {
      label.textContent = ok ? "已复制 ✓" : "复制失败，请手动复制";
      btn.classList.add("is-copied");
      setTimeout(function () {
        btn.classList.remove("is-copied");
        label.textContent = "复制回执摘要";
      }, 1400);
    }

    function fallback() {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      var ok = false;
      try {
        ok = document.execCommand("copy");
      } catch (e) {}
      document.body.removeChild(ta);
      done(ok);
    }

    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        done(true);
      }, fallback);
    } else {
      fallback();
    }
  }

  function buildPlanSummaryText() {
    var r = state.planResult;
    var lines = [];
    if (r) {
      lines.push(
        "【意向排期方案】" + r.modeLabel + "｜" + r.startWeekLabel +
        "启动，共 " + r.totalWeeks + " 周，参考预算 " + r.budgetMinK + "k–" + r.budgetMaxK + "k"
      );
      if (r.addonLabels.length) {
        lines.push("附加模块：" + r.addonLabels.join("、"));
      }
    } else {
      lines.push("【意向排期方案】（排期测算结果加载中，稍后可再带入）");
    }
    var titles = state.compare
      .map(function (id) { return state.projectCache[id] ? state.projectCache[id].title : ""; })
      .filter(Boolean);
    if (titles.length) {
      lines.push("【参考对比项目】" + titles.join(" / "));
    }
    lines.push("");
    lines.push("【团队现状与需求】");
    return lines.join("\n");
  }

  function renderAttachedSummary() {
    var box = $("#attachedSummary");
    if (!state.planApplied) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    box.hidden = false;
    var r = state.planResult;
    var planText = r
      ? r.modeLabel + "｜" + r.startWeekLabel + " 启动（" + r.totalWeeks + " 周 / " +
        r.budgetMinK + "k–" + r.budgetMaxK + "k）"
      : "排期测算进行中";
    var cmpTitles = state.compare
      .map(function (id) { return state.projectCache[id] ? state.projectCache[id].title : ""; })
      .filter(Boolean);

    var html = "<h3>" + ICONS.check + "已带入咨询的当前方案</h3>";
    html += "<p><b>排期：</b>" + esc(planText) + "</p>";
    if (cmpTitles.length) {
      html += "<p><b>对比项目：</b>" + esc(cmpTitles.join(" / ")) + "</p>";
    } else {
      html += '<p class="attached-empty">对比篮为空，可回到项目列表加入对比。</p>';
    }
    box.innerHTML = html;
  }

  function applyPlanToContact() {
    state.planApplied = true;
    var textarea = $("#contactMessage");
    if (!textarea.value.trim()) {
      textarea.value = buildPlanSummaryText();
      state.draft.message = textarea.value;
      saveJSON(STORE.draft, state.draft);
      updateCharCount();
      toast("已把排期方案带入留言", "ok");
    } else {
      toast("已保留你的留言原文，方案信息已附加到咨询摘要", "info");
    }
    renderAttachedSummary();
    $("#contactSection").scrollIntoView({ behavior: "smooth", block: "start" });
  }

  /* ==================== 14. 事件绑定 ==================== */
  function bindEvents() {
    document.addEventListener("click", function (ev) {
      var el = ev.target && ev.target.closest ? ev.target.closest("[data-action]") : null;
      if (!el) return;
      var action = el.getAttribute("data-action");
      var id = el.getAttribute("data-id");

      switch (action) {
        case "nav-scroll":
          ev.preventDefault();
          goSection(el.getAttribute("data-target"));
          break;

        case "toggle-theme":
          applyTheme(state.theme === "dark" ? "light" : "dark");
          break;

        case "undo":
          undo();
          break;

        case "redo":
          redo();
          break;

        case "category":
          state.list.category = el.getAttribute("data-category");
          saveJSON(STORE.list, state.list);
          syncFilterControls();
          runCatalogQuery();
          break;

        case "toggle-favorites-only":
          state.list.favoritesOnly = !state.list.favoritesOnly;
          saveJSON(STORE.list, state.list);
          syncFilterControls();
          runCatalogQuery();
          break;

        case "clear-search":
          state.list.query = "";
          saveJSON(STORE.list, state.list);
          syncFilterControls();
          runCatalogQuery();
          $("#searchInput").focus();
          break;

        case "suggestion":
          state.list.query = el.getAttribute("data-q");
          saveJSON(STORE.list, state.list);
          syncFilterControls();
          runCatalogQuery();
          $("#searchInput").focus();
          break;

        case "empty-reset":
          state.list = { query: "", category: "all", sortBy: "featured", favoritesOnly: false };
          saveJSON(STORE.list, state.list);
          syncFilterControls();
          runCatalogQuery();
          break;

        case "toggle-favorite": {
          var idx = state.favorites.indexOf(id);
          if (idx >= 0) state.favorites.splice(idx, 1);
          else state.favorites.push(id);
          saveJSON(STORE.favorites, state.favorites);
          if (state.list.favoritesOnly) runCatalogQuery();
          else if (state.lastCatalog) renderProjectList(state.lastCatalog.projects);
          break;
        }

        case "toggle-compare": {
          var result = toggleCompare(id);
          if (result === "added") toast("已加入对比篮（底部对比栏可查看）", "ok");
          break;
        }

        case "detail-add-compare": {
          var res = toggleCompare(id);
          if (res === "added") toast("已加入对比篮（底部对比栏可查看）", "ok");
          break;
        }

        case "compare-remove": {
          var i = state.compare.indexOf(id);
          if (i >= 0) {
            commit();
            state.compare.splice(i, 1);
            saveJSON(STORE.compare, state.compare);
            if (state.lastCatalog) renderProjectList(state.lastCatalog.projects);
            renderCompareBar();
            if (state.compareOpen) renderComparePanel();
            updateHistoryButtons();
          }
          break;
        }

        case "compare-open":
          openComparePanel();
          break;

        case "compare-close":
          closeComparePanel();
          break;

        case "compare-clear":
          clearCompare();
          break;

        case "open-project":
          navigate("#/project/" + encodeURIComponent(id));
          break;

        case "open-article":
          navigate("#/article/" + encodeURIComponent(id));
          break;

        case "detail-back":
          navigate("#/");
          break;

        case "article-prev":
        case "article-next":
          navigate("#/article/" + encodeURIComponent(id));
          break;

        case "toc-jump": {
          ev.preventDefault();
          var target = document.getElementById(id);
          if (target) {
            target.scrollIntoView({ behavior: "smooth", block: "start" });
            if (!target.hasAttribute("tabindex")) target.setAttribute("tabindex", "-1");
            target.focus({ preventScroll: true });
          }
          break;
        }

        case "est-mode":
          if (state.plan.modeId === id) return;
          commit();
          state.plan.modeId = id;
          afterPlanChange();
          break;

        case "est-addon": {
          var ai = state.plan.addonIds.indexOf(id);
          commit();
          if (ai >= 0) state.plan.addonIds.splice(ai, 1);
          else state.plan.addonIds.push(id);
          afterPlanChange();
          break;
        }

        case "est-scale":
          if (state.plan.scaleId === id) return;
          commit();
          state.plan.scaleId = id;
          afterPlanChange();
          break;

        case "est-reset":
          commit();
          state.plan = normalizePlan(state.bootstrap.defaultPlan);
          afterPlanChange();
          toast("已重置为默认测算配置");
          break;

        case "est-resolve-conflict":
          resolveConflict();
          break;

        case "est-apply-to-contact":
          applyPlanToContact();
          break;

        case "cal-week":
          if (state.plan.startWeek === el.getAttribute("data-week")) return;
          commit();
          state.plan.startWeek = el.getAttribute("data-week");
          afterPlanChange();
          break;

        case "contact-submit":
          submitInquiry();
          break;

        case "contact-retry":
          submitInquiry();
          break;

        case "contact-copy":
          copyReceipt();
          break;

        default:
          break;
      }
    });

    $("#searchInput").addEventListener("input", function () {
      state.list.query = this.value;
      saveJSON(STORE.list, state.list);
      $("#searchClear").hidden = !this.value;
      scheduleCatalogQuery();
    });

    $("#sortControl").addEventListener("change", function () {
      state.list.sortBy = this.value;
      saveJSON(STORE.list, state.list);
      runCatalogQuery();
    });

    $("#estStartWeek").addEventListener("change", function () {
      if (state.plan.startWeek === this.value) return;
      commit();
      state.plan.startWeek = this.value;
      afterPlanChange();
    });

    ["contactName", "contactEmail", "contactMessage"].forEach(function (domId) {
      var field =
        domId === "contactName" ? "name" : domId === "contactEmail" ? "email" : "message";
      $("#" + domId).addEventListener("input", function () {
        onFieldInput(field);
      });
    });

    window.addEventListener("hashchange", function () {
      applyRoute(parseRoute(location.hash));
    });

    /* 键盘快捷键：撤销 / 重做（不劫持输入框内原生撤销） */
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && state.compareOpen) {
        closeComparePanel();
        return;
      }
      var target = ev.target;
      var inField =
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable);
      var mod = ev.ctrlKey || ev.metaKey;
      if (!mod) return;
      var key = ev.key.toLowerCase();
      if (key === "z" && !ev.shiftKey) {
        if (inField) return;
        ev.preventDefault();
        undo();
      } else if ((key === "z" && ev.shiftKey) || key === "y") {
        if (inField) return;
        ev.preventDefault();
        redo();
      }
    });

    /* 对比面板焦点闭环 */
    document.addEventListener("keydown", function (ev) {
      if (!state.compareOpen || ev.key !== "Tab") return;
      var panel = $("#comparePanel");
      var focusables = $$(
        "button, [href], input, select, textarea, [tabindex]:not([tabindex='-1'])",
        panel
      ).filter(function (el) {
        return el.offsetParent !== null && !el.disabled;
      });
      if (!focusables.length) return;
      var first = focusables[0];
      var last = focusables[focusables.length - 1];
      if (ev.shiftKey && document.activeElement === first) {
        ev.preventDefault();
        last.focus();
      } else if (!ev.shiftKey && document.activeElement === last) {
        ev.preventDefault();
        first.focus();
      }
    });

    /* 顶栏阴影与导航高亮（单一 rAF 节流） */
    var headerTick = false;
    window.addEventListener(
      "scroll",
      function () {
        if (headerTick) return;
        headerTick = true;
        requestAnimationFrame(function () {
          headerTick = false;
          $("#siteHeader").classList.toggle("is-scrolled", window.scrollY > 4);
          updateNavSpy();
        });
      },
      { passive: true }
    );
  }

  /* ==================== 15. 初始化 ==================== */
  function init() {
    applyTheme(state.theme);
    bindEvents();
    restoreDraft();
    updateHistoryButtons();
    renderAttachedSummary();

    API.getBootstrap()
      .then(function (boot) {
        state.bootstrap = boot;
        state.profile = boot.profile;
        state.categories = boot.categories;
        state.sortOptions = boot.sortOptions;
        state.catalog = boot.plannerCatalog;

        renderHero();
        renderCategories();
        renderSortOptions();
        buildPlannerControls();

        state.plan = normalizePlan(loadJSON(STORE.plan, null));
        syncPlannerControls();
        renderAttachedSummary();

        runCatalogQuery();
        schedulePlanEval();
        applyRoute(parseRoute(location.hash));
      })
      .catch(function (err) {
        $("#demoNotice").textContent =
          "首屏配置加载失败：" + (err && err.message ? err.message : "未知错误");
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();

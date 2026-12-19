/* 林澈 · 独立 AI 应用研究与工程落地顾问工作台（经典离线脚本） */
(function initLincheWorkbench() {
  "use strict";

  var API = window.LincheMockAPI;
  var STORAGE_KEY = "linche_workbench_state_v1";
  var MAX_COMPARE = 3;
  var HISTORY_LIMIT = 50;
  var ATTACH_START = "【工作台意向方案】";
  var ATTACH_END = "【以上为工作台自动附加】";

  var SERIES_STYLE = [
    { stroke: "var(--series-0)", fill: "var(--series-0-fill)", dash: "" },
    { stroke: "var(--series-1)", fill: "var(--series-1-fill)", dash: "" },
    { stroke: "var(--series-2)", fill: "var(--series-2-fill)", dash: "6 3" }
  ];

  // ---------- Utility helpers ----------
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

  function clone(val) {
    return JSON.parse(JSON.stringify(val));
  }

  function normalizePlan(plan, fallback) {
    var base = fallback || { modeId: "diag", addonIds: [], scaleId: "standard", startWeek: "2026-W49" };
    if (!plan || typeof plan !== "object") return clone(base);
    var addons = Array.isArray(plan.addonIds) ? plan.addonIds.filter(Boolean) : [];
    var uniqAddons = [];
    addons.forEach(function (a) {
      if (uniqAddons.indexOf(a) === -1) uniqAddons.push(String(a));
    });
    uniqAddons.sort();
    return {
      modeId: typeof plan.modeId === "string" && plan.modeId ? plan.modeId : base.modeId,
      addonIds: uniqAddons,
      scaleId: typeof plan.scaleId === "string" && plan.scaleId ? plan.scaleId : base.scaleId,
      startWeek: typeof plan.startWeek === "string" && plan.startWeek ? plan.startWeek : base.startWeek
    };
  }

  function readStorage() {
    try {
      var raw = window.localStorage.getItem(STORAGE_KEY);
      return raw ? JSON.parse(raw) : null;
    } catch (_e) {
      return null;
    }
  }

  function writeStorage(payload) {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(payload));
    } catch (_e) {}
  }

  function isTextEditableTarget(el) {
    if (!el || el.nodeType !== 1) return false;
    var tag = el.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
    if (el.isContentEditable) return true;
    return Boolean(el.closest && el.closest("input, textarea, select, [contenteditable='true']"));
  }

  function isAbortError(err) {
    return Boolean(err && (err.name === "AbortError" || err.code === "ABORTED"));
  }

  function formatDateTime(iso) {
    if (!iso) return "";
    return String(iso).replace("T", " ").replace("+08:00", " (UTC+8)");
  }

  // ---------- Application state ----------
  var saved = readStorage() || {};

  var state = {
    theme: saved.theme === "dark" ? "dark" : "light",
    bootstrap: null,
    defaultPlan: { modeId: "diag", addonIds: [], scaleId: "standard", startWeek: "2026-W49" },

    // Filter state (not persisted across hard reload to keep directory predictable)
    query: "",
    category: "all",
    sortBy: "featured",
    favoritesOnly: false,

    // Persisted workspace data
    favorites: Array.isArray(saved.favorites) ? saved.favorites.slice() : [],
    comparedIds: Array.isArray(saved.comparedIds) ? saved.comparedIds.slice(0, MAX_COMPARE) : [],
    plan: normalizePlan(saved.plan, { modeId: "diag", addonIds: [], scaleId: "standard", startWeek: "2026-W49" }),
    contactDraft: {
      name: saved.contactDraft && typeof saved.contactDraft.name === "string" ? saved.contactDraft.name : "",
      email: saved.contactDraft && typeof saved.contactDraft.email === "string" ? saved.contactDraft.email : "",
      message: saved.contactDraft && typeof saved.contactDraft.message === "string" ? saved.contactDraft.message : "",
      attached: Boolean(saved.contactDraft && saved.contactDraft.attached)
    },

    // Undo / redo history strictly for workspace selection (comparedIds + plan)
    history: {
      past: [],
      future: []
    },

    // Live fetched catalog & plan caches
    allProjectsById: {},
    visibleProjects: [],
    visibleArticles: [],
    planEval: null,
    hasLoadedCatalog: false,

    // Detail & routing state
    view: "list",
    detailType: null,
    detailId: null,
    detailData: null,
    savedListScrollY: 0,
    lastOriginFocus: null, // { type, id, role }
    activeTocId: "",

    // Modal state
    compareOpen: false,
    modalTriggerEl: null,

    // Form submission state
    isSubmitting: false,
    receipt: null,
    lastErrorField: null,
    lastErrorCode: null,
    fieldTouchedErrors: {}
  };

  // Independent async channels (AbortController + monotonic sequence lock)
  var channels = {
    catalog: { ctrl: null, seq: 0 },
    detail: { ctrl: null, seq: 0 },
    plan: { ctrl: null, seq: 0 }
  };

  var toastTimer = null;
  var copyResetTimer = null;
  var searchDebounceTimer = null;

  // ---------- Toast ----------
  function showToast(msg) {
    var el = $("toast");
    if (!el) return;
    el.textContent = msg;
    el.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.hidden = true;
    }, 2400);
  }

  // ---------- Persistence ----------
  function persistState() {
    writeStorage({
      theme: state.theme,
      favorites: state.favorites,
      comparedIds: state.comparedIds,
      plan: state.plan,
      contactDraft: state.contactDraft
    });
  }

  // ---------- Theme ----------
  function applyTheme(theme, persist) {
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    var toggle = $("btn-theme-toggle");
    var label = $("theme-label");
    var isDark = state.theme === "dark";
    if (toggle) toggle.setAttribute("aria-pressed", String(isDark));
    if (label) label.textContent = isDark ? "浅色" : "深色";
    if (persist) persistState();
  }

  // ---------- Undo / Redo history ----------
  function snapshotWorkspace() {
    return {
      comparedIds: state.comparedIds.slice(),
      plan: normalizePlan(state.plan, state.defaultPlan)
    };
  }

  function snapKey(snap) {
    return JSON.stringify(snap);
  }

  function updateHistoryButtons() {
    var undoBtn = $("btn-undo");
    var redoBtn = $("btn-redo");
    if (undoBtn) undoBtn.disabled = state.history.past.length === 0;
    if (redoBtn) redoBtn.disabled = state.history.future.length === 0;
  }

  function commitWorkspaceChange(mutator) {
    var before = snapshotWorkspace();
    mutator();
    var after = snapshotWorkspace();
    if (snapKey(before) !== snapKey(after)) {
      state.history.past.push(before);
      if (state.history.past.length > HISTORY_LIMIT) state.history.past.shift();
      state.history.future = [];
    }
    updateHistoryButtons();
    persistState();
  }

  function applyWorkspaceSnapshot(snap, announce) {
    var prevPlanKey = JSON.stringify(state.plan);
    state.comparedIds = Array.isArray(snap.comparedIds) ? snap.comparedIds.slice(0, MAX_COMPARE) : [];
    state.plan = normalizePlan(snap.plan, state.defaultPlan);
    persistState();
    updateHistoryButtons();

    renderProjects();
    renderCompareBar();
    if (state.compareOpen) renderCompareModal();
    if (state.view === "detail" && state.detailType === "project") renderProjectDetailActions();
    renderEstimatorControls();
    renderAttachedStrip();

    if (prevPlanKey !== JSON.stringify(state.plan)) {
      fetchPlanEvaluation();
    } else {
      renderCalendarGrid();
    }
    if (announce) showToast(announce);
  }

  function performUndo() {
    if (state.history.past.length === 0) return;
    var current = snapshotWorkspace();
    var prev = state.history.past.pop();
    state.history.future.push(current);
    applyWorkspaceSnapshot(prev, "已撤销上一步工作台操作");
  }

  function performRedo() {
    if (state.history.future.length === 0) return;
    var current = snapshotWorkspace();
    var next = state.history.future.pop();
    state.history.past.push(current);
    applyWorkspaceSnapshot(next, "已重做工作台操作");
  }

  // ---------- Safe Async Requests ----------
  function fetchCatalog() {
    if (!API) return Promise.resolve();
    if (channels.catalog.ctrl) channels.catalog.ctrl.abort();
    var ctrl = new AbortController();
    channels.catalog.ctrl = ctrl;
    var seq = ++channels.catalog.seq;

    var projList = $("project-list");
    var artList = $("article-list");
    var pill = $("catalog-loading-pill");
    if (projList) projList.setAttribute("aria-busy", "true");
    if (artList) artList.setAttribute("aria-busy", "true");
    if (pill) pill.hidden = false;

    var params = {
      query: state.query,
      category: state.category,
      sortBy: state.sortBy,
      favoritesOnly: state.favoritesOnly,
      favoriteIds: state.favorites.slice()
    };

    return API.queryCatalog(params, { signal: ctrl.signal })
      .then(function (res) {
        if (seq !== channels.catalog.seq) return;
        res.projects.forEach(function (p) {
          state.allProjectsById[p.id] = p;
        });
        state.visibleProjects = res.projects;
        state.visibleArticles = res.articles;
        state.hasLoadedCatalog = true;

        renderCatalogResults();
        renderCompareBar();
        if (state.compareOpen) renderCompareModal();
        renderAttachedStrip();
      })
      .catch(function (err) {
        if (isAbortError(err) || seq !== channels.catalog.seq) return;
        showToast("目录加载失败：" + (err && err.message ? err.message : "未知错误"));
      })
      .finally(function () {
        if (seq !== channels.catalog.seq) return;
        if (projList) projList.setAttribute("aria-busy", "false");
        if (artList) artList.setAttribute("aria-busy", "false");
        if (pill) pill.hidden = true;
      });
  }

  function fetchPlanEvaluation() {
    if (!API) return Promise.resolve();
    if (channels.plan.ctrl) channels.plan.ctrl.abort();
    var ctrl = new AbortController();
    channels.plan.ctrl = ctrl;
    var seq = ++channels.plan.seq;

    var card = $("est-result");
    var pill = $("plan-loading-pill");
    if (card) card.setAttribute("aria-busy", "true");
    if (pill) pill.hidden = false;

    var reqPlan = clone(state.plan);
    return API.evaluatePlan(reqPlan, { signal: ctrl.signal })
      .then(function (res) {
        if (seq !== channels.plan.seq) return;
        state.planEval = res;
        renderPlanSummary();
        renderCalendarGrid();
        renderAttachedStrip();
        syncAttachedSummaryBlockInMessage();
        if (state.lastErrorCode === "SCHEDULE_CONFLICT" && (!res.conflict || !res.conflict.hasConflict)) {
          hideContactError();
        }
      })
      .catch(function (err) {
        if (isAbortError(err) || seq !== channels.plan.seq) return;
        showToast("排期测算失败：" + (err && err.message ? err.message : "未知错误"));
      })
      .finally(function () {
        if (seq !== channels.plan.seq) return;
        if (card) card.setAttribute("aria-busy", "false");
        if (pill) pill.hidden = true;
      });
  }

  function fetchDetail(type, id) {
    if (!API) return Promise.resolve();
    if (channels.detail.ctrl) channels.detail.ctrl.abort();
    var ctrl = new AbortController();
    channels.detail.ctrl = ctrl;
    var seq = ++channels.detail.seq;

    var pill = $("detail-loading-pill");
    var errBox = $("detail-error");
    var bodyEl = $("detail-body");
    if (pill) pill.hidden = false;
    if (errBox) errBox.hidden = true;
    if (bodyEl) bodyEl.style.opacity = "0.65";

    return API.getDetail({ type: type, id: id }, { signal: ctrl.signal })
      .then(function (res) {
        if (seq !== channels.detail.seq) return;
        state.detailType = res.type;
        state.detailId = res.item.id;
        state.detailData = res.item;
        if (res.type === "project") {
          state.allProjectsById[res.item.id] = res.item;
        }
        renderDetailContent(res.type, res.item);
        window.scrollTo({ top: 0, behavior: "instant" });
        updateReadingProgress();
        updateActiveToc();
      })
      .catch(function (err) {
        if (isAbortError(err) || seq !== channels.detail.seq) return;
        renderDetailError(err && err.message ? err.message : "无法获取详情内容");
      })
      .finally(function () {
        if (seq !== channels.detail.seq) return;
        if (pill) pill.hidden = true;
        if (bodyEl) bodyEl.style.opacity = "1";
      });
  }

  // ---------- Calendar Conflict Helper ----------
  function findEarliestFeasibleWeek(totalWeeks, currentStartWeek) {
    var weeks = state.bootstrap && state.bootstrap.plannerCatalog
      ? state.bootstrap.plannerCatalog.calendarWeeks
      : [];
    if (!weeks.length) return null;

    function isWindowFree(startIdx) {
      var target = weeks[startIdx];
      if (!target || !target.selectableAsStart) return false;
      if (startIdx + totalWeeks > weeks.length) return false;
      for (var i = 0; i < totalWeeks; i++) {
        if (weeks[startIdx + i].busy) return false;
      }
      return true;
    }

    var curIdx = weeks.findIndex(function (w) { return w.week === currentStartWeek; });
    for (var i = Math.max(0, curIdx + 1); i < weeks.length; i++) {
      if (isWindowFree(i)) return weeks[i];
    }
    for (var j = 0; j < Math.max(0, curIdx); j++) {
      if (isWindowFree(j)) return weeks[j];
    }
    return null;
  }

  function autoShiftToFreeWeek() {
    var ev = state.planEval;
    if (!ev || !ev.conflict || !ev.conflict.hasConflict) return;
    var best = findEarliestFeasibleWeek(ev.totalWeeks, state.plan.startWeek);
    if (!best) {
      showToast("当前总周期超出近期连续空闲窗口，请尝试减少附加模块或下调规模档位。");
      return;
    }
    commitWorkspaceChange(function () {
      state.plan.startWeek = best.week;
    });
    renderEstimatorControls();
    if (state.lastErrorCode === "SCHEDULE_CONFLICT") {
      hideContactError();
    }
    fetchPlanEvaluation();
    showToast("已顺延至最近空闲档期：" + best.label + "（" + best.week + "）");
  }

  // ---------- Rendering: Bootstrap / Profile / Filters ----------
  function renderProfile() {
    var p = state.bootstrap && state.bootstrap.profile;
    if (!p) return;
    $("brand-name").textContent = p.name;
    $("hero-studio").textContent = p.studio;
    $("hero-title").textContent = p.title;
    $("hero-tagline").textContent = p.tagline;
    $("hero-bio").textContent = p.bio;
    $("hero-location").textContent = p.location;
    $("demo-notice-text").textContent = p.demoNotice;
    $("contact-email-display").textContent = p.contactEmail;
    $("contact-email-note").textContent = p.contactEmailNote;
    $("footer-studio").textContent = p.studio + " · " + p.location;

    var metricsEl = $("hero-metrics");
    metricsEl.innerHTML = (p.metrics || []).map(function (m) {
      return (
        '<div class="ledger-row">' +
        "<dt>" + escapeHtml(m.label) + "</dt>" +
        "<dd>" + escapeHtml(m.value) + "</dd>" +
        "</div>"
      );
    }).join("");
  }

  function renderFilterControls() {
    var catWrap = $("category-filter");
    var cats = (state.bootstrap && state.bootstrap.categories) || [];
    catWrap.innerHTML = cats.map(function (c) {
      var active = c.id === state.category;
      return (
        '<button type="button" class="cat-btn" data-testid="category-option"' +
        ' data-category="' + escapeHtml(c.id) + '"' +
        ' aria-pressed="' + String(active) + '"' +
        ' data-active="' + String(active) + '">' +
        escapeHtml(c.label) +
        "</button>"
      );
    }).join("");

    var sortSel = $("sort-control");
    var opts = (state.bootstrap && state.bootstrap.sortOptions) || [];
    sortSel.innerHTML = opts.map(function (o) {
      var sel = o.id === state.sortBy ? " selected" : "";
      return '<option value="' + escapeHtml(o.id) + '"' + sel + ">" + escapeHtml(o.label) + "</option>";
    }).join("");

    updateFavoriteFilterUI();
  }

  function updateFavoriteFilterUI() {
    var favBtn = $("favorite-filter");
    var favCnt = $("favorite-count");
    if (favBtn) {
      favBtn.setAttribute("aria-pressed", String(state.favoritesOnly));
      favBtn.setAttribute("data-active", String(state.favoritesOnly));
    }
    if (favCnt) favCnt.textContent = String(state.favorites.length);
  }

  // ---------- Rendering: Catalog ----------
  function renderCatalogResults() {
    renderProjects();
    renderArticles();
    updateCatalogStatus();
  }

  function updateCatalogStatus() {
    var pLen = state.visibleProjects.length;
    var aLen = state.visibleArticles.length;
    var q = state.query.trim();

    $("projects-count-label").textContent = pLen + " 份项目";
    $("articles-count-label").textContent = aLen + " 篇手记";

    var statusParts = [];
    if (q) statusParts.push("检索“" + q + "”");
    if (state.category !== "all") {
      var catObj = ((state.bootstrap && state.bootstrap.categories) || []).find(function (c) { return c.id === state.category; });
      if (catObj) statusParts.push("方向：" + catObj.label);
    }
    if (state.favoritesOnly) statusParts.push("仅看已收藏");

    var prefix = statusParts.length ? statusParts.join(" · ") + " → " : "当前展示：";
    $("catalog-status-text").textContent = prefix + pLen + " 份代表项目，" + aLen + " 篇实测手记";

    var emptyEl = $("empty-state");
    var projInline = $("project-empty-inline");
    var artInline = $("article-empty-inline");
    var totalZero = state.hasLoadedCatalog && pLen === 0 && aLen === 0;
    var favZero = state.hasLoadedCatalog && pLen === 0 && (state.favoritesOnly || state.category !== "all");

    if (totalZero) {
      emptyEl.hidden = false;
      $("empty-title").textContent = q ? ("未找到与“" + q + "”匹配的内容") : "当前筛选条件下暂无匹配内容";
      $("empty-desc").textContent = state.favoritesOnly
        ? "你尚未收藏符合当前条件的项目。可以关闭“只看已收藏”，或清空所有筛选条件重新浏览。"
        : "可以缩短或更换检索词、切换业务方向，或直接点选下方常用技术词。";
      $("btn-empty-unfav").hidden = !state.favoritesOnly;
      projInline.hidden = true;
      artInline.hidden = true;
    } else {
      emptyEl.hidden = true;
      if (favZero) {
        projInline.hidden = false;
        $("project-empty-inline-text").textContent = state.favoritesOnly
          ? "当前已开启“只看已收藏”，没有符合该条件的代表项目（下方仍展示相关手记）。"
          : "当前方向与搜索词组合下暂无代表项目（下方仍展示相关手记）。";
      } else {
        projInline.hidden = true;
      }
      artInline.hidden = !(state.hasLoadedCatalog && aLen === 0 && q);
    }
  }

  function renderProjects() {
    var wrap = $("project-list");
    if (!wrap) return;
    if (state.visibleProjects.length === 0) {
      wrap.innerHTML = "";
      return;
    }

    wrap.innerHTML = state.visibleProjects.map(function (p) {
      var isFav = state.favorites.indexOf(p.id) !== -1;
      var isCmp = state.comparedIds.indexOf(p.id) !== -1;
      var metricItems = (p.metricList || []).map(function (m) {
        return '<div class="mini-metric"><span>' + escapeHtml(m.axis) + "</span><strong>" + escapeHtml(m.score) + "</strong></div>";
      }).join("");
      var tagsHtml = (p.tags || []).map(function (t) {
        return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
      }).join("");

      return (
        '<article class="project-card' + (isCmp ? " is-compared" : "") + '" data-testid="project-card" data-id="' + escapeHtml(p.id) + '">' +
          '<div class="card-meta-top">' +
            '<span class="cat-badge">' + escapeHtml(p.categoryLabel) + "</span>" +
            '<span class="mono">' + escapeHtml(p.date) + " · 复杂度 " + escapeHtml(p.depthScore) + "</span>" +
          "</div>" +
          '<h3 class="card-title">' +
            '<button type="button" class="card-title-btn" data-testid="project-open" data-id="' + escapeHtml(p.id) + '">' +
              escapeHtml(p.title) +
            "</button>" +
          "</h3>" +
          '<p class="card-summary">' + escapeHtml(p.summary) + "</p>" +
          '<div class="card-metrics-mini">' + metricItems + "</div>" +
          '<div class="tag-row">' + tagsHtml + "</div>" +
          '<div class="card-footer">' +
            '<span class="card-duration">' + escapeHtml(p.durationHint) + "</span>" +
            '<div class="card-actions">' +
              '<button type="button" class="mini-action-btn" data-testid="favorite-btn"' +
                ' data-id="' + escapeHtml(p.id) + '"' +
                ' aria-pressed="' + String(isFav) + '"' +
                ' data-favorited="' + String(isFav) + '">' +
                (isFav ? "已收藏" : "收藏") +
              "</button>" +
              '<button type="button" class="mini-action-btn" data-testid="compare-toggle"' +
                ' data-id="' + escapeHtml(p.id) + '"' +
                ' aria-pressed="' + String(isCmp) + '"' +
                ' data-compared="' + String(isCmp) + '">' +
                (isCmp ? "已选对比" : "加入对比") +
              "</button>" +
              '<button type="button" class="mini-action-btn primary-link" data-open-project="' + escapeHtml(p.id) + '">查看详情</button>' +
            "</div>" +
          "</div>" +
        "</article>"
      );
    }).join("");
  }

  function renderArticles() {
    var wrap = $("article-list");
    if (!wrap) return;
    if (state.visibleArticles.length === 0) {
      wrap.innerHTML = "";
      return;
    }

    var hasQuery = state.query.trim().length > 0;
    wrap.innerHTML = state.visibleArticles.map(function (a) {
      var tagsHtml = (a.tags || []).map(function (t) {
        return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
      }).join("");
      var matchBadge = hasQuery ? '<span class="match-hint">命中检索词</span>' : "";
      return (
        '<article class="article-row" data-testid="article-card" data-id="' + escapeHtml(a.id) + '">' +
          '<div class="article-meta-col">' +
            '<span class="mono">' + escapeHtml(a.date) + "</span>" +
            "<span>" + escapeHtml(a.category) + "</span>" +
            "<span>约 " + escapeHtml(a.readingMinutes) + " 分钟读完</span>" +
          "</div>" +
          '<div class="article-body-col">' +
            '<h3 class="article-title">' +
              '<button type="button" class="article-title-btn" data-testid="article-open" data-id="' + escapeHtml(a.id) + '">' +
                escapeHtml(a.title) +
              "</button>" +
            "</h3>" +
            '<p class="article-summary">' + escapeHtml(a.summary) + "</p>" +
            '<div class="article-row-tags">' + matchBadge + tagsHtml + "</div>" +
          "</div>" +
          '<div class="article-action-col">' +
            '<button type="button" class="btn btn-ghost btn-sm" data-open-article="' + escapeHtml(a.id) + '">阅读全文</button>' +
          "</div>" +
        "</article>"
      );
    }).join("");
  }

  // ---------- Rendering: Compare Bar & Modal with Native SVG ----------
  function getComparedProjects() {
    return state.comparedIds.map(function (id) {
      return state.allProjectsById[id] || null;
    }).filter(Boolean);
  }

  function renderCompareBar() {
    var bar = $("compare-bar");
    if (!bar) return;
    var count = state.comparedIds.length;
    if (count === 0) {
      bar.hidden = true;
      document.body.classList.remove("has-compare-bar");
      return;
    }
    bar.hidden = false;
    document.body.classList.add("has-compare-bar");
    $("compare-bar-count").textContent = "已选 " + count + " / " + MAX_COMPARE + " 份对比";

    var chipsWrap = $("compare-bar-chips");
    chipsWrap.innerHTML = getComparedProjects().map(function (p) {
      return (
        '<span class="bar-chip">' +
          '<span class="bar-chip-label">' + escapeHtml(p.title) + "</span>" +
          '<button type="button" class="bar-chip-x" data-remove-compare="' + escapeHtml(p.id) + '" aria-label="移除 ' + escapeHtml(p.title) + '">&times;</button>' +
        "</span>"
      );
    }).join("");
  }

  function buildRadarSvg(projects) {
    if (!projects.length) return "";
    var axes = projects[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var n = axes.length;
    var cx = 250;
    var cy = 170;
    var maxR = 92;
    var levels = [25, 50, 75, 100];

    function pt(angle, radius) {
      return {
        x: cx + Math.cos(angle) * radius,
        y: cy + Math.sin(angle) * radius
      };
    }

    var parts = [];
    // Concentric polygons
    levels.forEach(function (lv) {
      var r = (lv / 100) * maxR;
      var pts = axes.map(function (_ax, i) {
        var ang = -Math.PI / 2 + (i * Math.PI * 2) / n;
        var p = pt(ang, r);
        return p.x.toFixed(1) + "," + p.y.toFixed(1);
      }).join(" ");
      parts.push(
        '<polygon points="' + pts + '" fill="none" stroke="var(--chart-grid)" stroke-width="' + (lv === 100 ? 1.4 : 1) + '"' +
        (lv < 100 ? ' stroke-dasharray="3 3"' : "") + " />"
      );
      if (lv === 50 || lv === 100) {
        var tx = cx + r * 0.5 + 4;
        var ty = cy - r * 0.5 - 2;
        parts.push(
          '<text x="' + tx.toFixed(1) + '" y="' + ty.toFixed(1) +
          '" font-size="10" font-weight="600" fill="var(--chart-tick)"' +
          ' paint-order="stroke" stroke="var(--bg-surface)" stroke-width="3">' + lv + "</text>"
        );
      }
    });

    // Spokes
    axes.forEach(function (_ax, i) {
      var ang = -Math.PI / 2 + (i * Math.PI * 2) / n;
      var end = pt(ang, maxR);
      parts.push(
        '<line x1="' + cx + '" y1="' + cy + '" x2="' + end.x.toFixed(1) + '" y2="' + end.y.toFixed(1) +
        '" stroke="var(--chart-grid)" stroke-width="1" />'
      );
    });

    // Project polygons (draw first so vertex dots stay crisp on top)
    projects.forEach(function (proj, sIdx) {
      var st = SERIES_STYLE[sIdx % SERIES_STYLE.length];
      var polyPts = axes.map(function (ax, i) {
        var score = Number(proj.metrics && proj.metrics[ax]) || 0;
        var ang = -Math.PI / 2 + (i * Math.PI * 2) / n;
        var p = pt(ang, (Math.max(0, Math.min(100, score)) / 100) * maxR);
        return p.x.toFixed(1) + "," + p.y.toFixed(1);
      }).join(" ");

      parts.push(
        '<polygon points="' + polyPts + '" fill="' + st.fill + '" stroke="' + st.stroke +
        '" stroke-width="2.2" stroke-linejoin="round"' +
        (st.dash ? ' stroke-dasharray="' + st.dash + '"' : "") + " />"
      );
    });

    // Vertex dots
    projects.forEach(function (proj, sIdx) {
      var st = SERIES_STYLE[sIdx % SERIES_STYLE.length];
      axes.forEach(function (ax, i) {
        var score = Number(proj.metrics && proj.metrics[ax]) || 0;
        var ang = -Math.PI / 2 + (i * Math.PI * 2) / n;
        var p = pt(ang, (Math.max(0, Math.min(100, score)) / 100) * maxR);
        parts.push(
          '<circle cx="' + p.x.toFixed(1) + '" cy="' + p.y.toFixed(1) +
          '" r="4" fill="' + st.stroke + '" stroke="var(--bg-surface)" stroke-width="1.5">' +
          "<title>" + escapeHtml(proj.title + " · " + ax + ": " + score) + "</title></circle>"
        );
      });
    });

    // Axis titles + colored score readouts placed with generous clearance
    axes.forEach(function (ax, i) {
      var ang = -Math.PI / 2 + (i * Math.PI * 2) / n;
      var cos = Math.cos(ang);
      var sin = Math.sin(ang);
      var lx, ly, anchor, scoreY;

      if (Math.abs(cos) < 0.2 && sin < 0) {
        // Top axis
        lx = cx;
        ly = 34;
        scoreY = 53;
        anchor = "middle";
      } else if (Math.abs(cos) < 0.2 && sin > 0) {
        // Bottom axis
        lx = cx;
        ly = 292;
        scoreY = 311;
        anchor = "middle";
      } else if (cos > 0) {
        // Right axis
        lx = cx + maxR + 18;
        ly = cy - 4;
        scoreY = cy + 16;
        anchor = "start";
      } else {
        // Left axis
        lx = cx - maxR - 18;
        ly = cy - 4;
        scoreY = cy + 16;
        anchor = "end";
      }

      parts.push(
        '<text x="' + lx + '" y="' + ly + '" text-anchor="' + anchor +
        '" font-size="13" font-weight="700" fill="var(--chart-label)">' + escapeHtml(ax) + "</text>"
      );

      var scoreSpans = projects.map(function (proj, sIdx) {
        var st = SERIES_STYLE[sIdx % SERIES_STYLE.length];
        var val = Number(proj.metrics && proj.metrics[ax]) || 0;
        var sep = sIdx > 0 ? '<tspan fill="var(--chart-tick)"> / </tspan>' : "";
        return sep + '<tspan fill="' + st.stroke + '">' + val + "</tspan>";
      }).join("");

      parts.push(
        '<text x="' + lx + '" y="' + scoreY + '" text-anchor="' + anchor +
        '" font-size="12" font-weight="700">' + scoreSpans + "</text>"
      );
    });

    return parts.join("");
  }

  function renderCompareModal() {
    var projects = getComparedProjects();
    var legend = $("compare-legend");
    var svg = $("compare-chart");
    var tableWrap = $("compare-table-wrap");
    var sub = $("compare-modal-sub");

    if (projects.length === 0) {
      sub.textContent = "目前尚未选择对比项目，可返回列表勾选 1～3 份代表方案。";
      legend.innerHTML = "";
      svg.innerHTML =
        '<text x="250" y="170" text-anchor="middle" font-size="14" fill="var(--chart-tick)">暂无已选对比项目</text>';
      tableWrap.innerHTML = "";
      return;
    }

    sub.textContent = "当前对比 " + projects.length + " 份项目（最多支持 3 份），支持按 Esc 关闭并回到原处。";
    legend.innerHTML = projects.map(function (p, i) {
      var st = SERIES_STYLE[i % SERIES_STYLE.length];
      return (
        '<span class="legend-pill">' +
          '<i class="legend-swatch" style="background:' + st.stroke + '"></i>' +
          "<span>" + escapeHtml(p.title) + "</span>" +
          '<button type="button" class="bar-chip-x" data-remove-compare="' + escapeHtml(p.id) + '" aria-label="从对比移除 ' + escapeHtml(p.title) + '">&times;</button>' +
        "</span>"
      );
    }).join("");

    svg.innerHTML = buildRadarSvg(projects);

    var headerCols = projects.map(function (p, i) {
      var st = SERIES_STYLE[i % SERIES_STYLE.length];
      return (
        '<th class="col-head">' +
          '<span style="display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:6px;background:' + st.stroke + '"></span>' +
          escapeHtml(p.title) +
        "</th>"
      );
    }).join("");

    var rows = [
      ["所属方向", function (p) { return escapeHtml(p.categoryLabel); }],
      ["更新与复杂度", function (p) { return '<span class="mono">' + escapeHtml(p.date) + " · " + escapeHtml(p.depthScore) + "</span>"; }],
      ["推荐周期", function (p) { return escapeHtml(p.durationHint); }],
      ["适用场景", function (p) { return escapeHtml(p.scenario); }],
      ["核心交付物", function (p) {
        return "<ul>" + (p.deliverables || []).map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; }).join("") + "</ul>";
      }],
      ["能力量化评分", function (p) {
        return (p.metricList || []).map(function (m) {
          return '<div style="display:flex;justify-content:space-between;gap:8px;font-size:13px"><span>' + escapeHtml(m.axis) + '</span><strong class="mono">' + m.score + "</strong></div>";
        }).join("");
      }]
    ];

    var bodyRows = rows.map(function (r) {
      return (
        "<tr>" +
          '<td class="row-label">' + r[0] + "</td>" +
          projects.map(function (p) { return "<td>" + r[1](p) + "</td>"; }).join("") +
        "</tr>"
      );
    }).join("");

    tableWrap.innerHTML =
      "<table><thead><tr><th>对比维度</th>" + headerCols + "</tr></thead><tbody>" + bodyRows + "</tbody></table>";
  }

  function openCompareModal(triggerEl) {
    if (state.comparedIds.length === 0) {
      showToast("请先在项目卡片上勾选至少 1 份代表项目。");
      return;
    }
    state.compareOpen = true;
    state.modalTriggerEl = triggerEl || document.activeElement;
    renderCompareModal();
    $("compare-backdrop").hidden = false;
    document.body.classList.add("modal-open");
    setTimeout(function () {
      var closeBtn = $("compare-close");
      if (closeBtn) closeBtn.focus();
    }, 0);
  }

  function closeCompareModal() {
    if (!state.compareOpen) return;
    state.compareOpen = false;
    $("compare-backdrop").hidden = true;
    document.body.classList.remove("modal-open");
    var trigger = state.modalTriggerEl;
    state.modalTriggerEl = null;
    if (trigger && document.body.contains(trigger) && typeof trigger.focus === "function") {
      trigger.focus({ preventScroll: true });
    }
  }

  function toggleCompareProject(id) {
    var idx = state.comparedIds.indexOf(id);
    if (idx === -1 && state.comparedIds.length >= MAX_COMPARE) {
      showToast("最多同时对比 " + MAX_COMPARE + " 份项目，请先移除一项再添加。");
      return;
    }
    commitWorkspaceChange(function () {
      if (idx === -1) state.comparedIds.push(id);
      else state.comparedIds.splice(idx, 1);
    });
    renderProjects();
    renderCompareBar();
    if (state.compareOpen) renderCompareModal();
    if (state.view === "detail" && state.detailType === "project") renderProjectDetailActions();
    renderAttachedStrip();
  }

  function clearCompare() {
    if (state.comparedIds.length === 0) return;
    commitWorkspaceChange(function () {
      state.comparedIds = [];
    });
    renderProjects();
    renderCompareBar();
    if (state.compareOpen) closeCompareModal();
    if (state.view === "detail" && state.detailType === "project") renderProjectDetailActions();
    renderAttachedStrip();
    showToast("已清空对比篮");
  }

  function toggleFavoriteProject(id) {
    var idx = state.favorites.indexOf(id);
    if (idx === -1) state.favorites.push(id);
    else state.favorites.splice(idx, 1);
    persistState();
    updateFavoriteFilterUI();
    renderProjects();
    if (state.view === "detail" && state.detailType === "project") renderProjectDetailActions();
    if (state.favoritesOnly) fetchCatalog();
  }

  // ---------- Rendering: Estimator ----------
  function renderEstimatorControls() {
    var cat = state.bootstrap && state.bootstrap.plannerCatalog;
    if (!cat) return;

    $("est-modes").innerHTML = (cat.modes || []).map(function (m) {
      var active = state.plan.modeId === m.id;
      return (
        '<button type="button" class="mode-card" data-testid="est-type" role="radio"' +
        ' data-mode="' + escapeHtml(m.id) + '"' +
        ' aria-checked="' + String(active) + '"' +
        ' aria-pressed="' + String(active) + '"' +
        ' data-active="' + String(active) + '">' +
          '<span class="mode-title">' + escapeHtml(m.label) + "</span>" +
          '<span class="mode-meta">' + m.baseWeeks + " 周 · " + m.baseMinK + "k–" + m.baseMaxK + "k</span>" +
          '<span class="mode-desc">' + escapeHtml(m.description) + "</span>" +
        "</button>"
      );
    }).join("");

    $("est-addons").innerHTML = (cat.addons || []).map(function (a) {
      var active = state.plan.addonIds.indexOf(a.id) !== -1;
      var checkSvg = active
        ? '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>'
        : "";
      return (
        '<button type="button" class="addon-btn" data-testid="est-addon" role="checkbox"' +
        ' data-addon="' + escapeHtml(a.id) + '"' +
        ' aria-checked="' + String(active) + '"' +
        ' aria-pressed="' + String(active) + '"' +
        ' data-active="' + String(active) + '">' +
          '<span class="addon-check" aria-hidden="true">' + checkSvg + "</span>" +
          '<span class="addon-info">' +
            '<span class="addon-label">' + escapeHtml(a.label) + "</span>" +
            '<span class="addon-meta">+' + a.addWeeks + " 周 · +" + a.addMinK + "k–" + a.addMaxK + "k</span>" +
          "</span>" +
        "</button>"
      );
    }).join("");

    var scaleSel = $("est-scale");
    scaleSel.innerHTML = (cat.scales || []).map(function (s) {
      var sel = state.plan.scaleId === s.id ? " selected" : "";
      var extra = s.weekDelta > 0 ? ("（+" + s.weekDelta + "周 · ×" + s.priceMultiplier + "）") : "（标准周期与基准价）";
      return '<option value="' + escapeHtml(s.id) + '"' + sel + ">" + escapeHtml(s.label + extra) + "</option>";
    }).join("");

    var weekSel = $("est-start-week");
    var startWeeks = (cat.calendarWeeks || []).filter(function (w) { return w.selectableAsStart; });
    weekSel.innerHTML = startWeeks.map(function (w) {
      var sel = state.plan.startWeek === w.week ? " selected" : "";
      var badge = w.busy ? " · 已约满" : "";
      return '<option value="' + escapeHtml(w.week) + '"' + sel + ">" + escapeHtml(w.label + "（" + w.week + badge + "）") + "</option>";
    }).join("");

    renderCalendarGrid();
  }

  function renderCalendarGrid() {
    var cat = state.bootstrap && state.bootstrap.plannerCatalog;
    var grid = $("calendar-grid");
    if (!cat || !grid) return;

    var weeks = cat.calendarWeeks || [];
    var startIdx = weeks.findIndex(function (w) { return w.week === state.plan.startWeek; });
    var totalWeeks = state.planEval ? state.planEval.totalWeeks : 0;
    var endIdx = startIdx >= 0 ? startIdx + totalWeeks - 1 : -1;

    grid.innerHTML = weeks.map(function (w, idx) {
      var inSpan = startIdx >= 0 && idx >= startIdx && idx <= endIdx;
      var isStart = idx === startIdx;
      var isConflict = inSpan && w.busy;
      var cls = ["week-cell"];
      if (w.busy) cls.push("is-busy");
      if (inSpan) cls.push("is-in-span");
      if (isStart) cls.push("is-start");
      if (isConflict) cls.push("is-conflict");

      var stateText = isConflict
        ? "档期冲突"
        : w.busy
        ? "已约满"
        : inSpan
        ? (isStart ? "启动周" : "执行中")
        : w.selectableAsStart
        ? "可选启动"
        : "顺延观察";

      var titleAttr = w.busy ? w.busyReason : (w.selectableAsStart ? "点击设为期望启动周" : "仅作跨度核验");
      return (
        '<button type="button" class="' + cls.join(" ") + '"' +
        ' data-week-pick="' + escapeHtml(w.week) + '"' +
        ' title="' + escapeHtml(titleAttr) + '"' +
        (w.selectableAsStart ? "" : " disabled") +
        ' aria-pressed="' + String(isStart) + '">' +
          '<span class="week-code mono">' + escapeHtml(w.week.slice(5)) + "</span>" +
          '<span class="week-name">' + escapeHtml(w.label) + "</span>" +
          '<span class="week-state">' + escapeHtml(stateText) + "</span>" +
        "</button>"
      );
    }).join("");
  }

  function renderPlanSummary() {
    var ev = state.planEval;
    if (!ev) return;
    $("est-total-weeks").textContent = ev.totalWeeks + " 周";
    $("est-budget").textContent = "¥" + ev.budgetMinK + "k – " + ev.budgetMaxK + "k";
    $("est-window-range").textContent =
      ev.modeLabel + " · " + ev.scaleLabel + "｜" + ev.startWeekLabel + " 启动 → " + ev.endWeekLabel + " 收官";

    var conflictBox = $("est-conflict-box");
    var okBox = $("est-ok-box");
    if (ev.conflict && ev.conflict.hasConflict) {
      conflictBox.hidden = false;
      okBox.hidden = true;
      $("est-conflict-msg").textContent = ev.conflict.message;
      var best = findEarliestFeasibleWeek(ev.totalWeeks, state.plan.startWeek);
      var shiftBtn = $("btn-auto-shift");
      if (best) {
        shiftBtn.hidden = false;
        shiftBtn.textContent = "顺延至最近空闲档期（" + best.label + " 起）";
      } else {
        shiftBtn.hidden = true;
        $("est-conflict-msg").textContent += "（当前总周期超出近期连续空闲窗口，请减少附加模块或调整规模档位。）";
      }
    } else {
      conflictBox.hidden = true;
      okBox.hidden = false;
    }

    $("est-milestones").innerHTML = (ev.milestones || []).map(function (m) {
      return (
        '<li class="milestone-item">' +
          '<div class="ms-top">' +
            '<span class="ms-phase">' + escapeHtml(m.phase) + " · " + escapeHtml(m.weeks) + " 周</span>" +
            '<span class="ms-range">' + escapeHtml(m.weekRangeLabel) + "</span>" +
          "</div>" +
          '<div class="ms-title">' + escapeHtml(m.title) + "</div>" +
          '<div class="ms-deliv">交付物：' + escapeHtml(m.deliverable) + "</div>" +
        "</li>"
      );
    }).join("");
  }

  // ---------- Rendering: Detail View & TOC ----------
  function setViewMode(mode) {
    state.view = mode;
    $("catalog-view").hidden = mode !== "list";
    $("detail-view").hidden = mode !== "detail";
    $("reading-progress").hidden = !(mode === "detail" && state.detailType === "article");
  }

  function enhanceArticleBodyHtml(rawHtml) {
    var temp = document.createElement("div");
    temp.innerHTML = rawHtml || "";
    var tables = temp.querySelectorAll("table");
    tables.forEach(function (tbl) {
      var wrapper = document.createElement("div");
      wrapper.className = "table-scroll";
      wrapper.setAttribute("role", "region");
      wrapper.setAttribute("tabindex", "0");
      wrapper.setAttribute("aria-label", "可横向滚动的数据对比表");
      tbl.parentNode.insertBefore(wrapper, tbl);
      wrapper.appendChild(tbl);
    });
    var pres = temp.querySelectorAll("pre");
    pres.forEach(function (pre) {
      pre.setAttribute("tabindex", "0");
    });
    return temp.innerHTML;
  }

  function renderProjectDetailActions() {
    var item = state.detailData;
    var actEl = $("detail-project-actions");
    if (!item || state.detailType !== "project" || !actEl) return;
    var isFav = state.favorites.indexOf(item.id) !== -1;
    var isCmp = state.comparedIds.indexOf(item.id) !== -1;
    actEl.hidden = false;
    actEl.innerHTML =
      '<button type="button" class="btn btn-secondary btn-sm" id="detail-fav-btn" aria-pressed="' + String(isFav) + '">' +
        (isFav ? "已收藏项目" : "收藏此项目") +
      "</button>" +
      '<button type="button" class="btn btn-secondary btn-sm" id="detail-cmp-btn" aria-pressed="' + String(isCmp) + '">' +
        (isCmp ? "已加入对比" : "加入横向对比") +
      "</button>" +
      '<button type="button" class="btn btn-primary btn-sm" id="detail-to-contact">带去排期与咨询</button>';
  }

  function renderDetailContent(type, item) {
    $("detail-error").hidden = true;
    var metaLine = $("detail-meta-line");
    var tagsEl = $("detail-tags");
    var bodyEl = $("detail-body");
    var tocWrap = $("article-toc-wrap");
    var projMeta = $("project-meta-panel");
    var pager = $("article-pager");
    var actEl = $("detail-project-actions");

    $("detail-title").textContent = item.title;
    $("detail-summary").textContent = item.summary;
    tagsEl.innerHTML = (item.tags || []).map(function (t) {
      return '<span class="tag-pill">' + escapeHtml(t) + "</span>";
    }).join("");

    if (type === "article") {
      $("reading-progress").hidden = false;
      actEl.hidden = true;
      projMeta.hidden = true;
      tocWrap.hidden = false;
      pager.hidden = false;

      metaLine.innerHTML =
        '<span class="cat-badge">' + escapeHtml(item.category) + "</span>" +
        '<span class="mono">' + escapeHtml(item.date) + "</span>" +
        "<span>预计阅读 " + escapeHtml(item.readingMinutes) + " 分钟</span>";

      $("article-toc").innerHTML = (item.toc || []).map(function (h, i) {
        return (
          '<a href="#' + escapeHtml(h.id) + '" class="toc-link' + (i === 0 ? " is-active" : "") + '" data-toc-id="' + escapeHtml(h.id) + '">' +
            escapeHtml(h.title) +
          "</a>"
        );
      }).join("");
      state.activeTocId = item.toc && item.toc[0] ? item.toc[0].id : "";

      bodyEl.innerHTML = enhanceArticleBodyHtml(item.bodyHtml);

      var prevBtn = $("article-prev");
      var nextBtn = $("article-next");
      if (item.prevArticle) {
        prevBtn.dataset.targetId = item.prevArticle.id;
        $("article-prev-title").textContent = item.prevArticle.title;
      }
      if (item.nextArticle) {
        nextBtn.dataset.targetId = item.nextArticle.id;
        $("article-next-title").textContent = item.nextArticle.title;
      }
    } else {
      $("reading-progress").hidden = true;
      tocWrap.hidden = true;
      pager.hidden = true;
      projMeta.hidden = false;

      metaLine.innerHTML =
        '<span class="cat-badge">' + escapeHtml(item.categoryLabel) + "</span>" +
        '<span class="mono">' + escapeHtml(item.date) + " · 工程复杂度 " + escapeHtml(item.depthScore) + "</span>";

      projMeta.innerHTML =
        '<dl class="meta-kv">' +
          "<div><dt>推荐合作周期</dt><dd>" + escapeHtml(item.durationHint) + "</dd></div>" +
          "<div><dt>所属业务方向</dt><dd>" + escapeHtml(item.categoryLabel) + "</dd></div>" +
          "<div><dt>适用团队场景</dt><dd>" + escapeHtml(item.scenario) + "</dd></div>" +
        "</dl>";

      var scoreBars = (item.metricList || []).map(function (m) {
        return (
          '<div class="score-bar-row">' +
            "<span>" + escapeHtml(m.axis) + "</span>" +
            '<div class="score-bar-track"><div class="score-bar-fill" style="width:' + Math.max(0, Math.min(100, m.score)) + '%"></div></div>' +
            '<strong class="mono">' + m.score + "</strong>" +
          "</div>"
        );
      }).join("");

      var paras = (item.detailParagraphs || []).map(function (p) {
        return "<p>" + escapeHtml(p) + "</p>";
      }).join("");
      var delivs = (item.deliverables || []).map(function (d) {
        return "<li>" + escapeHtml(d) + "</li>";
      }).join("");

      bodyEl.innerHTML =
        "<h2>项目背景与解法</h2>" + paras +
        "<h2>量化能力维度</h2>" + '<div class="proj-score-bars">' + scoreBars + "</div>" +
        "<h2>核心交付物清单</h2><ul>" + delivs + "</ul>" +
        '<div class="proj-arch-box"><h3>架构设计注记</h3><p>' + escapeHtml(item.architectureNotes) + "</p></div>";

      renderProjectDetailActions();
    }
  }

  function renderDetailError(msg) {
    $("detail-title").textContent = "未能打开详情内容";
    $("detail-summary").textContent = "";
    $("detail-meta-line").innerHTML = "";
    $("detail-tags").innerHTML = "";
    $("detail-body").innerHTML = "";
    $("article-toc-wrap").hidden = true;
    $("project-meta-panel").hidden = true;
    $("article-pager").hidden = true;
    $("detail-project-actions").hidden = true;
    $("detail-error").hidden = false;
    $("detail-error-msg").textContent = msg;
  }

  // ---------- Routing & History ----------
  function parseHashRoute() {
    var h = (window.location.hash || "").replace(/^#/, "");
    var mArt = /^article\/([^/]+)$/.exec(h);
    if (mArt) return { view: "detail", type: "article", id: decodeURIComponent(mArt[1]) };
    var mProj = /^project\/([^/]+)$/.exec(h);
    if (mProj) return { view: "detail", type: "project", id: decodeURIComponent(mProj[1]) };
    return { view: "list", type: null, id: null };
  }

  function baseUrlWithoutHash() {
    return window.location.href.split("#")[0];
  }

  function openDetail(type, id, options) {
    var opts = options || {};
    if (state.view === "list") {
      state.savedListScrollY = window.scrollY || window.pageYOffset || 0;
      state.lastOriginFocus = { type: type, id: id };
    }
    setViewMode("detail");
    var newHash = "#" + type + "/" + encodeURIComponent(id);
    if (!opts.skipPush && window.location.hash !== newHash) {
      try {
        window.history.pushState({ view: "detail", type: type, id: id }, "", newHash);
      } catch (_e) {
        window.location.hash = newHash;
      }
    }
    fetchDetail(type, id);
  }

  function returnToList(options) {
    var opts = options || {};
    if (channels.detail.ctrl) {
      channels.detail.ctrl.abort();
      channels.detail.ctrl = null;
    }
    channels.detail.seq += 1;
    state.detailData = null;
    state.detailType = null;
    state.detailId = null;

    setViewMode("list");
    if (!opts.skipPush) {
      try {
        window.history.pushState({ view: "list" }, "", baseUrlWithoutHash());
      } catch (_e) {
        window.location.hash = "";
      }
    }

    var targetY = state.savedListScrollY || 0;
    requestAnimationFrame(function () {
      window.scrollTo({ top: targetY, behavior: "instant" });
      if (state.lastOriginFocus) {
        var sel = state.lastOriginFocus.type === "article"
          ? '[data-testid="article-open"][data-id="' + state.lastOriginFocus.id + '"]'
          : '[data-testid="project-open"][data-id="' + state.lastOriginFocus.id + '"]';
        var el = document.querySelector(sel);
        if (el && typeof el.focus === "function") {
          el.focus({ preventScroll: true });
        }
      }
    });
  }

  function handlePopState() {
    var route = parseHashRoute();
    if (route.view === "detail") {
      openDetail(route.type, route.id, { skipPush: true });
    } else {
      returnToList({ skipPush: true });
    }
  }

  // ---------- Reading Progress & TOC Scroll Spy ----------
  function updateReadingProgress() {
    if (state.view !== "detail" || state.detailType !== "article") return;
    var article = $("detail-article");
    if (!article) return;
    var rect = article.getBoundingClientRect();
    var total = Math.max(1, article.offsetHeight - window.innerHeight * 0.55);
    var scrolled = Math.max(0, Math.min(total, -rect.top + 80));
    var pct = Math.round((scrolled / total) * 100);
    $("reading-progress-fill").style.width = pct + "%";
  }

  function updateActiveToc() {
    if (state.view !== "detail" || state.detailType !== "article") return;
    var headings = $("detail-body").querySelectorAll("h2[id], h3[id]");
    if (!headings.length) return;
    var currentId = headings[0].id;
    for (var i = 0; i < headings.length; i++) {
      var top = headings[i].getBoundingClientRect().top;
      if (top <= 130) currentId = headings[i].id;
    }
    if (currentId !== state.activeTocId) {
      state.activeTocId = currentId;
      var links = $("article-toc").querySelectorAll(".toc-link");
      links.forEach(function (lnk) {
        lnk.classList.toggle("is-active", lnk.getAttribute("data-toc-id") === currentId);
      });
    }
  }

  // ---------- Contact Form: Context Attachment, Validation & Submission ----------
  function buildWorkspaceSummaryBlock() {
    var lines = [ATTACH_START];
    var cmpProjects = getComparedProjects();
    if (cmpProjects.length > 0) {
      var titles = cmpProjects.map(function (p) { return p.title; }).join("、");
      lines.push("参考项目：" + titles);
    }
    if (state.planEval) {
      var ev = state.planEval;
      lines.push(
        "意向排期：" + ev.modeLabel + "（" + ev.scaleLabel + "）｜" +
        ev.startWeekLabel + "起共" + ev.totalWeeks + "周｜参考预算" + ev.budgetMinK + "k–" + ev.budgetMaxK + "k"
      );
      if (ev.addonLabels && ev.addonLabels.length > 0) {
        lines.push("附加模块：" + ev.addonLabels.join("、"));
      }
    }
    lines.push(ATTACH_END);
    return lines.join("\n");
  }

  function stripExistingAutoBlock(text) {
    var sIdx = text.indexOf(ATTACH_START);
    var eIdx = text.indexOf(ATTACH_END);
    if (sIdx !== -1 && eIdx !== -1 && eIdx > sIdx) {
      var before = text.slice(0, sIdx).replace(/\s+$/, "");
      var after = text.slice(eIdx + ATTACH_END.length).replace(/^\s+/, "");
      return [before, after].filter(Boolean).join("\n\n");
    }
    return text;
  }

  function syncAttachedSummaryBlockInMessage() {
    if (!state.contactDraft.attached) return;
    var msgEl = $("contact-message");
    if (!msgEl) return;
    var cur = msgEl.value || "";
    if (cur.indexOf(ATTACH_START) === -1 || cur.indexOf(ATTACH_END) === -1) return;
    var userBaseText = stripExistingAutoBlock(cur);
    var autoBlock = buildWorkspaceSummaryBlock();
    var combined = userBaseText ? (userBaseText + "\n\n" + autoBlock) : autoBlock;
    if (combined.length <= 500 && combined !== cur) {
      msgEl.value = combined;
      state.contactDraft.message = combined;
      updateMessageCounter();
      persistState();
    }
  }

  function applyWorkspaceToContact() {
    state.contactDraft.attached = true;
    var msgEl = $("contact-message");
    var userBaseText = stripExistingAutoBlock(msgEl.value);
    var autoBlock = buildWorkspaceSummaryBlock();

    // Non-destructive merge: preserve every character the visitor typed
    var combined = userBaseText ? (userBaseText + "\n\n" + autoBlock) : autoBlock;
    if (combined.length > 500) {
      // Compact summary fallback so user notes are never truncated
      var shortNames = getComparedProjects().map(function (p) { return p.title.slice(0, 12); }).join("/");
      var ev = state.planEval;
      var compact = ATTACH_START + " " +
        (shortNames ? ("项目:" + shortNames + "；") : "") +
        (ev ? (ev.modeLabel + " " + ev.startWeekLabel + "起" + ev.totalWeeks + "周 " + ev.budgetMinK + "k-" + ev.budgetMaxK + "k") : "") +
        " " + ATTACH_END;
      combined = userBaseText ? (userBaseText + "\n" + compact) : compact;
      if (combined.length > 500) {
        // Still keep userBaseText completely intact; attached metadata is still sent via API payload!
        combined = userBaseText;
        showToast("你的手写留言较长，已完整保留原文并通过附带标签传递工作台方案。");
      }
    }

    msgEl.value = combined;
    state.contactDraft.message = combined;
    updateMessageCounter();
    validateSingleField("message", { onlyClear: true });
    renderAttachedStrip();
    persistState();

    // Ensure list view is active and scroll cleanly to contact form
    if (state.view === "detail") returnToList();
    setTimeout(function () {
      var section = $("contact-section");
      if (section) section.scrollIntoView({ behavior: "smooth", block: "start" });
      if (!state.contactDraft.name) $("contact-name").focus({ preventScroll: true });
      else msgEl.focus({ preventScroll: true });
    }, 30);
    showToast("已将当前方案与对比项目非破坏带入合作咨询单");
  }

  function renderAttachedStrip() {
    var strip = $("attached-strip");
    if (!strip) return;
    if (!state.contactDraft.attached) {
      strip.hidden = true;
      return;
    }

    var chips = [];
    getComparedProjects().forEach(function (p) {
      chips.push('<span class="attach-chip">对比：' + escapeHtml(p.title) + "</span>");
    });
    if (state.planEval) {
      var ev = state.planEval;
      chips.push(
        '<span class="attach-chip">排期：' + escapeHtml(ev.modeLabel) + " · " +
        escapeHtml(ev.startWeekLabel) + "起 " + ev.totalWeeks + "周（" + ev.budgetMinK + "k–" + ev.budgetMaxK + "k）</span>"
      );
    }

    if (chips.length === 0) {
      strip.hidden = true;
      return;
    }

    strip.hidden = false;
    $("attached-chips").innerHTML = chips.join("");

    var conflictWarn = $("attached-conflict-warn");
    var hasConflict = Boolean(state.planEval && state.planEval.conflict && state.planEval.conflict.hasConflict);
    conflictWarn.hidden = !hasConflict;
    if (hasConflict) {
      $("attached-conflict-text").textContent = "注意：" + state.planEval.conflict.message;
    }
  }

  function updateMessageCounter() {
    var len = ($("contact-message").value || "").length;
    var el = $("message-counter");
    el.textContent = len + " / 500";
    el.classList.toggle("is-over", len > 500);
    el.classList.toggle("is-short", len > 0 && len < 10);
  }

  function setFieldError(field, msg) {
    var inputMap = {
      name: "contact-name",
      email: "contact-email",
      message: "contact-message"
    };
    var errMap = {
      name: "err-name",
      email: "err-email",
      message: "err-message"
    };
    var inp = $(inputMap[field]);
    var errEl = $(errMap[field]);
    if (!inp || !errEl) return;

    if (msg) {
      state.fieldTouchedErrors[field] = msg;
      inp.setAttribute("aria-invalid", "true");
      errEl.textContent = msg;
      errEl.hidden = false;
    } else {
      delete state.fieldTouchedErrors[field];
      inp.removeAttribute("aria-invalid");
      errEl.textContent = "";
      errEl.hidden = true;
    }
  }

  function showContactError(msg, code) {
    state.lastErrorCode = code || "ERROR";
    var box = $("contact-error");
    $("contact-error-text").textContent = msg;
    $("btn-error-shift").hidden = code !== "SCHEDULE_CONFLICT";
    box.hidden = false;
  }

  function hideContactError() {
    state.lastErrorCode = null;
    state.lastErrorField = null;
    $("contact-error").hidden = true;
    $("contact-error-text").textContent = "";
    $("btn-error-shift").hidden = true;
  }

  function getFieldValidationMessage(field) {
    if (field === "name") {
      var n = ($("contact-name").value || "").trim();
      if (!n || n.length > 60) return "请填写有效的姓名或团队称呼（1～60 字）。";
      return "";
    }
    if (field === "email") {
      var e = ($("contact-email").value || "").trim();
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(e)) return "请填写格式正确的回复邮箱地址。";
      return "";
    }
    if (field === "message") {
      var m = ($("contact-message").value || "").trim();
      if (m.length < 10 || m.length > 500) {
        return "合作留言需在 10～500 字之间（当前 " + m.length + " 字）。";
      }
      return "";
    }
    return "";
  }

  function validateSingleField(field, options) {
    var opts = options || {};
    var msg = getFieldValidationMessage(field);
    if (!msg) {
      setFieldError(field, "");
      if (state.lastErrorCode === "VALIDATION_ERROR") {
        var remainingKeys = Object.keys(state.fieldTouchedErrors);
        if (remainingKeys.length > 0) {
          state.lastErrorField = remainingKeys[0];
          $("contact-error-text").textContent = state.fieldTouchedErrors[remainingKeys[0]];
        } else if (!getFieldValidationMessage("name") && !getFieldValidationMessage("email") && !getFieldValidationMessage("message")) {
          hideContactError();
        }
      }
      if (state.lastErrorField === field) {
        var nextKeys = Object.keys(state.fieldTouchedErrors);
        if (nextKeys.length === 0) {
          state.lastErrorField = null;
          hideContactError();
        } else {
          state.lastErrorField = nextKeys[0];
        }
      }
      return true;
    }
    if (!opts.onlyClear) {
      setFieldError(field, msg);
    }
    return false;
  }

  function hydrateContactDraft() {
    $("contact-name").value = state.contactDraft.name || "";
    $("contact-email").value = state.contactDraft.email || "";
    $("contact-message").value = state.contactDraft.message || "";
    updateMessageCounter();
  }

  function setSubmitBusy(busy, retryLabel) {
    state.isSubmitting = busy;
    var btn = $("contact-submit");
    btn.disabled = busy;
    btn.setAttribute("aria-busy", String(busy));
    btn.textContent = busy ? "提交中…" : (retryLabel || "提交合作咨询单");
  }

  function handleContactSubmit(evt) {
    evt.preventDefault();
    if (state.isSubmitting || !API) return;

    var invalidFields = [];
    ["name", "email", "message"].forEach(function (f) {
      if (!validateSingleField(f)) invalidFields.push(f);
    });
    if (invalidFields.length > 0) {
      var firstField = invalidFields[0];
      state.lastErrorField = firstField;
      showContactError(state.fieldTouchedErrors[firstField], "VALIDATION_ERROR");
      var focusId = { name: "contact-name", email: "contact-email", message: "contact-message" }[firstField];
      if ($(focusId)) $(focusId).focus();
      return;
    }

    hideContactError();
    setSubmitBusy(true);

    var payload = {
      name: $("contact-name").value.trim(),
      email: $("contact-email").value.trim(),
      message: $("contact-message").value.trim(),
      comparedProjectIds: state.contactDraft.attached ? state.comparedIds.slice() : [],
      planSnapshot: state.contactDraft.attached ? clone(state.plan) : undefined
    };

    var shouldOfferRetry = false;

    API.submitInquiry(payload)
      .then(function (res) {
        hideContactError();
        ["name", "email", "message"].forEach(function (f) { setFieldError(f, ""); });
        state.receipt = res;
        renderReceipt(res);

        // Archive draft only after backend confirms receipt
        state.contactDraft = { name: "", email: "", message: "", attached: false };
        hydrateContactDraft();
        renderAttachedStrip();
        persistState();
        $("draft-status").textContent = "上一份咨询已成功受理，当前表单可随时发起新咨询。";
        showToast("咨询已受理，回执单号：" + res.inquiryId);
      })
      .catch(function (err) {
        var code = err && err.code ? err.code : "UNKNOWN";
        var msg = err && err.message ? err.message : "提交失败，请稍后重试。";
        if (code === "VALIDATION_ERROR" && err.field) {
          setFieldError(err.field, msg);
          state.lastErrorField = err.field;
          var focusEl = { name: "contact-name", email: "contact-email", message: "contact-message" }[err.field];
          if (focusEl && $(focusEl)) $(focusEl).focus();
        }
        if (code === "SERVICE_BUSY" || (err && err.retryable)) {
          shouldOfferRetry = true;
        }
        showContactError(msg, code);
      })
      .finally(function () {
        setSubmitBusy(false, shouldOfferRetry ? "重试提交合作咨询" : "提交合作咨询单");
      });
  }

  function renderReceipt(res) {
    var panel = $("contact-receipt");
    panel.hidden = false;
    $("receipt-id").textContent = res.inquiryId;
    $("receipt-time").textContent = formatDateTime(res.receivedAt);
    $("receipt-summary").textContent = res.formattedSummary;
    resetCopyButtonUI();
  }

  function resetCopyButtonUI() {
    var btn = $("contact-copy");
    if (!btn) return;
    btn.setAttribute("data-copied", "false");
    $("copy-label").textContent = "复制回执摘要";
  }

  function copyTextWithInstantFeedback(text, onImmediate) {
    // Immediate synchronous visual feedback (< 100ms)
    if (typeof onImmediate === "function") onImmediate();

    function fallbackCopy() {
      try {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "readonly");
        ta.style.position = "fixed";
        ta.style.top = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      } catch (_e) {}
    }

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).catch(fallbackCopy);
    } else {
      fallbackCopy();
    }
  }

  // ---------- Event Binding ----------
  function resetAllFilters() {
    state.query = "";
    state.category = "all";
    state.favoritesOnly = false;
    $("search-input").value = "";
    $("search-clear").hidden = true;
    renderFilterControls();
    fetchCatalog();
  }

  function bindEvents() {
    // Theme toggle
    $("btn-theme-toggle").addEventListener("click", function () {
      applyTheme(state.theme === "dark" ? "light" : "dark", true);
    });

    // Undo / Redo buttons
    $("btn-undo").addEventListener("click", performUndo);
    $("btn-redo").addEventListener("click", performRedo);

    // Brand link & header anchor nav when inside detail view
    $("brand-link").addEventListener("click", function (e) {
      if (state.view === "detail") {
        e.preventDefault();
        returnToList();
        window.scrollTo({ top: 0, behavior: "auto" });
      }
    });

    document.querySelectorAll(".nav-link").forEach(function (lnk) {
      lnk.addEventListener("click", function (e) {
        if (state.view === "detail") {
          e.preventDefault();
          var targetId = lnk.getAttribute("href").slice(1);
          returnToList({ skipPush: false });
          setTimeout(function () {
            var target = $(targetId);
            if (target) target.scrollIntoView({ behavior: "smooth" });
          }, 40);
        }
      });
    });

    // Global keyboard shortcuts (never hijack text inputs!)
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && state.compareOpen) {
        e.preventDefault();
        closeCompareModal();
        return;
      }

      // Modal focus trap
      if (e.key === "Tab" && state.compareOpen) {
        var modal = $("compare-panel");
        var focusable = modal.querySelectorAll(
          'button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
        );
        if (focusable.length > 0) {
          var first = focusable[0];
          var last = focusable[focusable.length - 1];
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

      var hasMod = e.ctrlKey || e.metaKey;
      if (!hasMod || e.altKey) return;
      if (isTextEditableTarget(e.target)) return;

      var k = (e.key || "").toLowerCase();
      if (k === "z" && !e.shiftKey) {
        e.preventDefault();
        performUndo();
      } else if ((k === "z" && e.shiftKey) || k === "y") {
        e.preventDefault();
        performRedo();
      }
    });

    // Search input (instant clear & crisp short debounce)
    var searchInput = $("search-input");
    var searchClear = $("search-clear");
    searchInput.addEventListener("input", function () {
      state.query = searchInput.value;
      searchClear.hidden = state.query.length === 0;
      if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
      searchDebounceTimer = setTimeout(function () {
        fetchCatalog();
      }, 60);
    });
    searchClear.addEventListener("click", function () {
      state.query = "";
      searchInput.value = "";
      searchClear.hidden = true;
      fetchCatalog();
      searchInput.focus();
    });

    // Category filter delegation
    $("category-filter").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-category]");
      if (!btn) return;
      var cat = btn.getAttribute("data-category");
      if (cat === state.category) return;
      state.category = cat;
      renderFilterControls();
      fetchCatalog();
    });

    // Favorites-only toggle
    $("favorite-filter").addEventListener("click", function () {
      state.favoritesOnly = !state.favoritesOnly;
      updateFavoriteFilterUI();
      fetchCatalog();
    });

    // Sort select
    $("sort-control").addEventListener("change", function (e) {
      state.sortBy = e.target.value;
      fetchCatalog();
    });

    // Empty state recovery
    $("btn-empty-reset").addEventListener("click", resetAllFilters);
    $("btn-project-reset-inline").addEventListener("click", resetAllFilters);
    $("btn-empty-unfav").addEventListener("click", function () {
      state.favoritesOnly = false;
      updateFavoriteFilterUI();
      fetchCatalog();
    });
    $("btn-article-clear-query").addEventListener("click", function () {
      state.query = "";
      $("search-input").value = "";
      $("search-clear").hidden = true;
      fetchCatalog();
    });
    $("empty-state").addEventListener("click", function (e) {
      var pill = e.target.closest("[data-suggest]");
      if (!pill) return;
      var kw = pill.getAttribute("data-suggest");
      state.query = kw;
      state.category = "all";
      state.favoritesOnly = false;
      $("search-input").value = kw;
      $("search-clear").hidden = false;
      renderFilterControls();
      fetchCatalog();
    });

    // Project list delegation
    $("project-list").addEventListener("click", function (e) {
      var favBtn = e.target.closest('[data-testid="favorite-btn"]');
      if (favBtn) {
        toggleFavoriteProject(favBtn.getAttribute("data-id"));
        return;
      }
      var cmpBtn = e.target.closest('[data-testid="compare-toggle"]');
      if (cmpBtn) {
        toggleCompareProject(cmpBtn.getAttribute("data-id"));
        return;
      }
      var openBtn = e.target.closest('[data-testid="project-open"], [data-open-project]');
      if (openBtn) {
        var pid = openBtn.getAttribute("data-id") || openBtn.getAttribute("data-open-project");
        openDetail("project", pid);
      }
    });

    // Article list delegation
    $("article-list").addEventListener("click", function (e) {
      var openBtn = e.target.closest('[data-testid="article-open"], [data-open-article]');
      if (openBtn) {
        var aid = openBtn.getAttribute("data-id") || openBtn.getAttribute("data-open-article");
        openDetail("article", aid);
      }
    });

    // Compare bar & modal
    $("compare-open").addEventListener("click", function () {
      openCompareModal($("compare-open"));
    });
    $("compare-clear").addEventListener("click", clearCompare);
    $("compare-close").addEventListener("click", closeCompareModal);
    $("btn-modal-continue").addEventListener("click", closeCompareModal);
    $("btn-modal-clear-compare").addEventListener("click", clearCompare);
    $("btn-modal-to-estimator").addEventListener("click", function () {
      closeCompareModal();
      var sec = $("estimator-section");
      if (sec) sec.scrollIntoView({ behavior: "smooth" });
    });
    $("compare-backdrop").addEventListener("click", function (e) {
      if (e.target === $("compare-backdrop")) closeCompareModal();
    });
    document.body.addEventListener("click", function (e) {
      var rm = e.target.closest("[data-remove-compare]");
      if (rm) toggleCompareProject(rm.getAttribute("data-remove-compare"));
    });

    // Detail actions
    $("detail-back").addEventListener("click", function () { returnToList(); });
    $("btn-detail-error-back").addEventListener("click", function () { returnToList(); });
    $("btn-copy-detail-link").addEventListener("click", function () {
      var url = window.location.href;
      copyTextWithInstantFeedback(url, function () {
        showToast("已复制当前页面链接");
      });
    });

    $("detail-project-actions").addEventListener("click", function (e) {
      if (!state.detailData || state.detailType !== "project") return;
      var pid = state.detailData.id;
      if (e.target.closest("#detail-fav-btn")) {
        toggleFavoriteProject(pid);
      } else if (e.target.closest("#detail-cmp-btn")) {
        toggleCompareProject(pid);
      } else if (e.target.closest("#detail-to-contact")) {
        if (state.comparedIds.indexOf(pid) === -1 && state.comparedIds.length < MAX_COMPARE) {
          commitWorkspaceChange(function () {
            state.comparedIds.push(pid);
          });
          renderCompareBar();
        }
        returnToList();
        setTimeout(function () {
          $("estimator-section").scrollIntoView({ behavior: "smooth" });
        }, 40);
      }
    });

    $("article-prev").addEventListener("click", function () {
      var tid = $("article-prev").dataset.targetId;
      if (tid) openDetail("article", tid);
    });
    $("article-next").addEventListener("click", function () {
      var tid = $("article-next").dataset.targetId;
      if (tid) openDetail("article", tid);
    });

    $("article-toc").addEventListener("click", function (e) {
      var lnk = e.target.closest("[data-toc-id]");
      if (!lnk) return;
      e.preventDefault();
      var id = lnk.getAttribute("data-toc-id");
      var target = document.getElementById(id);
      if (target) {
        target.scrollIntoView({ behavior: "smooth", block: "start" });
        state.activeTocId = id;
        $("article-toc").querySelectorAll(".toc-link").forEach(function (item) {
          item.classList.toggle("is-active", item === lnk);
        });
      }
    });

    // Estimator controls
    $("est-modes").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-mode]");
      if (!btn) return;
      var modeId = btn.getAttribute("data-mode");
      if (modeId === state.plan.modeId) return;
      commitWorkspaceChange(function () {
        state.plan.modeId = modeId;
      });
      renderEstimatorControls();
      fetchPlanEvaluation();
    });

    $("est-addons").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-addon]");
      if (!btn) return;
      var addonId = btn.getAttribute("data-addon");
      commitWorkspaceChange(function () {
        var idx = state.plan.addonIds.indexOf(addonId);
        if (idx === -1) state.plan.addonIds.push(addonId);
        else state.plan.addonIds.splice(idx, 1);
        state.plan.addonIds.sort();
      });
      renderEstimatorControls();
      fetchPlanEvaluation();
    });

    $("est-scale").addEventListener("change", function (e) {
      commitWorkspaceChange(function () {
        state.plan.scaleId = e.target.value;
      });
      renderCalendarGrid();
      fetchPlanEvaluation();
    });

    $("est-start-week").addEventListener("change", function (e) {
      commitWorkspaceChange(function () {
        state.plan.startWeek = e.target.value;
      });
      renderCalendarGrid();
      fetchPlanEvaluation();
    });

    $("calendar-grid").addEventListener("click", function (e) {
      var cell = e.target.closest("[data-week-pick]");
      if (!cell || cell.disabled) return;
      var week = cell.getAttribute("data-week-pick");
      if (week === state.plan.startWeek) return;
      commitWorkspaceChange(function () {
        state.plan.startWeek = week;
      });
      renderEstimatorControls();
      fetchPlanEvaluation();
    });

    $("est-reset").addEventListener("click", function () {
      commitWorkspaceChange(function () {
        state.plan = clone(state.defaultPlan);
      });
      renderEstimatorControls();
      fetchPlanEvaluation();
      showToast("已重置回默认排期测算配置");
    });

    $("btn-auto-shift").addEventListener("click", autoShiftToFreeWeek);
    $("btn-contact-auto-shift").addEventListener("click", autoShiftToFreeWeek);
    $("btn-error-shift").addEventListener("click", autoShiftToFreeWeek);
    $("est-apply-to-contact").addEventListener("click", applyWorkspaceToContact);

    // Contact form
    $("btn-detach-context").addEventListener("click", function () {
      state.contactDraft.attached = false;
      renderAttachedStrip();
      persistState();
    });

    ["name", "email", "message"].forEach(function (field) {
      var el = $("contact-" + field);
      el.addEventListener("input", function () {
        state.contactDraft[field] = el.value;
        if (field === "message") updateMessageCounter();
        // Immediate error clearing once fixed
        if (state.fieldTouchedErrors[field] || state.lastErrorField === field) {
          validateSingleField(field, { onlyClear: true });
        }
        persistState();
      });
      el.addEventListener("blur", function () {
        if (el.value.trim().length > 0 && state.fieldTouchedErrors[field]) {
          validateSingleField(field);
        }
      });
    });

    $("contact-form").addEventListener("submit", handleContactSubmit);

    $("contact-copy").addEventListener("click", function () {
      if (!state.receipt) return;
      copyTextWithInstantFeedback(state.receipt.formattedSummary, function () {
        var btn = $("contact-copy");
        btn.setAttribute("data-copied", "true");
        $("copy-label").textContent = "已复制回执摘要";
        showToast("已复制回执摘要到剪贴板");
        if (copyResetTimer) clearTimeout(copyResetTimer);
        copyResetTimer = setTimeout(resetCopyButtonUI, 3000);
      });
    });

    $("btn-new-inquiry").addEventListener("click", function () {
      $("contact-receipt").hidden = true;
      state.receipt = null;
      hideContactError();
      $("contact-submit").textContent = "提交合作咨询单";
      $("contact-name").focus();
    });

    // Browser history & scroll listeners
    window.addEventListener("popstate", handlePopState);
    window.addEventListener("scroll", function () {
      updateReadingProgress();
      updateActiveToc();
    }, { passive: true });
  }

  // ---------- Initialization ----------
  function init() {
    applyTheme(state.theme, false);
    hydrateContactDraft();
    updateHistoryButtons();
    bindEvents();

    var initialRoute = parseHashRoute();
    if (initialRoute.view === "detail") {
      setViewMode("detail");
      fetchDetail(initialRoute.type, initialRoute.id);
    }

    if (!API) {
      $("demo-notice-text").textContent = "未检测到本地模拟服务 mock_backend.js，请确认脚本文件完整存在。";
      return;
    }

    // Fetch bootstrap and initial catalog concurrently for crisp first load
    var bootPromise = API.getBootstrap()
      .then(function (data) {
        state.bootstrap = data;
        state.defaultPlan = normalizePlan(data.defaultPlan);
        // Validate saved plan IDs against live catalog dictionaries
        var cat = data.plannerCatalog || {};
        var validMode = (cat.modes || []).some(function (m) { return m.id === state.plan.modeId; });
        var validScale = (cat.scales || []).some(function (s) { return s.id === state.plan.scaleId; });
        var validWeek = (cat.calendarWeeks || []).some(function (w) { return w.week === state.plan.startWeek && w.selectableAsStart; });
        var validAddonSet = {};
        (cat.addons || []).forEach(function (a) { validAddonSet[a.id] = true; });
        state.plan.addonIds = state.plan.addonIds.filter(function (id) { return Boolean(validAddonSet[id]); });
        if (!validMode) state.plan.modeId = state.defaultPlan.modeId;
        if (!validScale) state.plan.scaleId = state.defaultPlan.scaleId;
        if (!validWeek) state.plan.startWeek = state.defaultPlan.startWeek;

        renderProfile();
        renderFilterControls();
        renderEstimatorControls();
        return fetchPlanEvaluation();
      })
      .catch(function (err) {
        $("demo-notice-text").textContent = "初始化加载失败：" + (err && err.message ? err.message : "未知错误");
      });

    var catalogPromise = fetchCatalog();
    Promise.all([bootPromise, catalogPromise]).then(function () {
      renderAttachedStrip();
    });
  }

  init();
})();

/* eslint-disable no-var */
/**
 * 林澈顾问工作台 · 前端核心交互与异步状态架构 (app.js)
 *
 * 工程要点：
 * 1. 独立三通道异步竞态锁（catalog / detail / plan）：AbortController + 递增序号双保险，无闪白平滑过渡
 * 2. 跨模块工作台历史栈（Undo/Redo）：覆盖对比篮与排期配置，严格避让输入框原生 Ctrl+Z
 * 3. 14 周忙闲全景时间轴与冲突智能顺延，非破坏式方案摘要合并至咨询表单
 * 4. Hash 路由状态同步（#!...）：支持详情刷新、新窗口分享、浏览器前进后退及返回列表滚动/焦点归位
 * 5. 提交在途并发锁、字段即时消错、503 瞬时故障保底重试与回执毫秒级复制反馈
 */
(function initLincheWorkbench() {
  "use strict";

  var STORAGE_KEY = "linche_workbench_v1";
  var SUMMARY_START = "【工作台方案摘要】";
  var SUMMARY_END = "【/工作台方案摘要】";

  var api = window.LincheMockAPI;

  // ---------------- 异步通道工厂（AbortController + 单调递增序号） ----------------
  function createAsyncChannel() {
    var latestSeq = 0;
    var activeCtrl = null;

    return {
      run: function run(taskFn, hooks) {
        if (activeCtrl) {
          try {
            activeCtrl.abort();
          } catch (_e) {}
        }
        var ctrl = new AbortController();
        activeCtrl = ctrl;
        var seq = ++latestSeq;
        if (hooks && typeof hooks.onStart === "function") {
          hooks.onStart(seq);
        }

        return Promise.resolve()
          .then(function () {
            return taskFn(ctrl.signal, seq);
          })
          .then(
            function (result) {
              if (ctrl.signal.aborted || seq !== latestSeq) {
                return { stale: true };
              }
              if (activeCtrl === ctrl) activeCtrl = null;
              if (hooks && typeof hooks.onSuccess === "function") {
                hooks.onSuccess(result, seq);
              }
              return { stale: false, data: result };
            },
            function (err) {
              var isAbort =
                (ctrl.signal && ctrl.signal.aborted) ||
                (err && (err.code === "ABORTED" || err.name === "AbortError")) ||
                seq !== latestSeq;
              if (isAbort) {
                return { stale: true, aborted: true };
              }
              if (activeCtrl === ctrl) activeCtrl = null;
              if (hooks && typeof hooks.onError === "function") {
                hooks.onError(err, seq);
              }
              return { stale: false, error: err };
            }
          );
      },
      cancel: function cancel() {
        latestSeq += 1;
        if (activeCtrl) {
          try {
            activeCtrl.abort();
          } catch (_e) {}
          activeCtrl = null;
        }
      }
    };
  }

  var catalogChannel = createAsyncChannel();
  var detailChannel = createAsyncChannel();
  var planChannel = createAsyncChannel();

  // ---------------- 核心响应式状态树 ----------------
  var state = {
    bootstrapped: false,
    profile: null,
    categories: [],
    sortOptions: [],
    defaultPlan: { modeId: "diag", addonIds: [], scaleId: "standard", startWeek: "2026-W49" },
    plannerCatalog: { modes: [], addons: [], scales: [], calendarWeeks: [] },

    theme: document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light",

    // 检索与列表筛选
    query: "",
    category: "all",
    sortBy: "featured",
    favoritesOnly: false,
    favoriteIds: [],

    // 已缓存项目与当前列表结果
    projectsById: {},
    currentProjects: [],
    currentArticles: [],

    // 工作台可撤销域（对比篮 + 排期配置）
    comparedIds: [],
    plan: { modeId: "diag", addonIds: [], scaleId: "standard", startWeek: "2026-W49" },
    planResult: null,
    undoStack: [],
    redoStack: [],

    // 视图与路由焦点栈
    view: "list", // 'list' | 'detail'
    activeDetail: null, // { type: 'project' | 'article', id: string }
    detailData: null,
    savedListScrollY: 0,
    savedOriginSelector: null,
    compareModalOpen: false,
    compareTriggerEl: null,

    // 咨询表单与回执
    attachedPlanSnapshot: null,
    attachedComparedIds: [],
    draft: { name: "", email: "", message: "" },
    fieldErrors: { name: "", email: "", message: "" },
    bannerErrorSource: "", // 'name' | 'email' | 'message' | 'schedule' | 'server' | ''
    isSubmitting: false,
    lastReceipt: null
  };

  // ---------------- DOM 引用辅助 ----------------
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

  function cloneWorkbenchState() {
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

  function isSameWorkbenchState(a, b) {
    if (!a || !b) return false;
    if (a.comparedIds.join(",") !== b.comparedIds.join(",")) return false;
    if (a.plan.modeId !== b.plan.modeId) return false;
    if (a.plan.scaleId !== b.plan.scaleId) return false;
    if (a.plan.startWeek !== b.plan.startWeek) return false;
    var aAdd = a.plan.addonIds.slice().sort().join(",");
    var bAdd = b.plan.addonIds.slice().sort().join(",");
    return aAdd === bAdd;
  }

  // ---------------- 本地持久化 (localStorage) ----------------
  function loadPersistedState() {
    try {
      var raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return;
      var data = JSON.parse(raw);
      if (!data || typeof data !== "object") return;

      if (data.theme === "dark" || data.theme === "light") {
        state.theme = data.theme;
      }
      if (Array.isArray(data.favoriteIds)) {
        state.favoriteIds = data.favoriteIds.filter(function (x) { return typeof x === "string"; });
      }
      if (Array.isArray(data.comparedIds)) {
        state.comparedIds = data.comparedIds.filter(function (x) { return typeof x === "string"; }).slice(0, 3);
      }
      if (data.plan && typeof data.plan === "object") {
        state.plan = {
          modeId: String(data.plan.modeId || "diag"),
          addonIds: Array.isArray(data.plan.addonIds) ? data.plan.addonIds.map(String) : [],
          scaleId: String(data.plan.scaleId || "standard"),
          startWeek: String(data.plan.startWeek || "2026-W49")
        };
      }
      if (data.attachedPlanSnapshot && typeof data.attachedPlanSnapshot === "object") {
        state.attachedPlanSnapshot = {
          modeId: String(data.attachedPlanSnapshot.modeId || "diag"),
          addonIds: Array.isArray(data.attachedPlanSnapshot.addonIds)
            ? data.attachedPlanSnapshot.addonIds.map(String)
            : [],
          scaleId: String(data.attachedPlanSnapshot.scaleId || "standard"),
          startWeek: String(data.attachedPlanSnapshot.startWeek || "2026-W49")
        };
      }
      if (Array.isArray(data.attachedComparedIds)) {
        state.attachedComparedIds = data.attachedComparedIds.map(String).slice(0, 3);
      }
      if (data.draft && typeof data.draft === "object") {
        state.draft = {
          name: typeof data.draft.name === "string" ? data.draft.name : "",
          email: typeof data.draft.email === "string" ? data.draft.email : "",
          message: typeof data.draft.message === "string" ? data.draft.message : ""
        };
      }
    } catch (_e) {}
  }

  function savePersistedState() {
    try {
      var payload = {
        theme: state.theme,
        favoriteIds: state.favoriteIds,
        comparedIds: state.comparedIds,
        plan: state.plan,
        attachedPlanSnapshot: state.attachedPlanSnapshot,
        attachedComparedIds: state.attachedComparedIds,
        draft: state.draft
      };
      localStorage.setItem(STORAGE_KEY, JSON.stringify(payload));
    } catch (_e) {}
  }

  // ---------------- 轻量提示条 (Toast) ----------------
  var toastTimer = null;
  function hideToast() {
    var el = $("toast-region");
    if (el) el.hidden = true;
    if (toastTimer) {
      clearTimeout(toastTimer);
      toastTimer = null;
    }
  }
  function showToast(msg) {
    var el = $("toast-region");
    if (!el) return;
    el.textContent = msg;
    el.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.hidden = true;
    }, 1100);
  }

  // ---------------- 主题切换 ----------------
  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    var labelEl = $("theme-label");
    var iconEl = $("theme-icon");
    var btnEl = $("btn-theme");
    if (labelEl) {
      labelEl.textContent = state.theme === "dark" ? "浅色" : "深色";
    }
    if (iconEl) {
      iconEl.textContent = state.theme === "dark" ? "☀" : "☾";
    }
    if (btnEl) {
      btnEl.setAttribute(
        "aria-label",
        state.theme === "dark" ? "当前为深色主题，点击切换为浅色主题" : "当前为浅色主题，点击切换为深色主题"
      );
    }
  }

  // ---------------- URL Hash 路由状态同步 (#!...) ----------------
  function buildStateHash() {
    var params = new URLSearchParams();
    params.set("view", state.view);
    if (state.view === "detail" && state.activeDetail) {
      params.set("type", state.activeDetail.type);
      params.set("id", state.activeDetail.id);
    }
    if (state.query) params.set("q", state.query);
    if (state.category && state.category !== "all") params.set("cat", state.category);
    if (state.sortBy && state.sortBy !== "featured") params.set("sort", state.sortBy);
    if (state.favoritesOnly) params.set("fav", "1");
    return "#!" + params.toString();
  }

  function parseHashRoute(rawHash) {
    var h = String(rawHash || "");
    if (!h || h === "#") return null;
    if (h.indexOf("#!") === 0) {
      h = h.slice(2);
    } else if (h.indexOf("#") === 0) {
      var plain = h.slice(1);
      if (plain.indexOf("=") === -1) {
        return null; // 页内普通锚点，不覆写路由状态
      }
      h = plain;
    }
    var sp = new URLSearchParams(h);
    var view = sp.get("view");
    var type = sp.get("type");
    var id = sp.get("id");
    var hasDetail = (type === "article" || type === "project") && Boolean(id);
    return {
      view: hasDetail && view !== "list" ? "detail" : "list",
      activeDetail: hasDetail ? { type: type, id: id } : null,
      query: sp.get("q") || "",
      category: sp.get("cat") || "all",
      sortBy: sp.get("sort") || "featured",
      favoritesOnly: sp.get("fav") === "1"
    };
  }

  var suppressHashEvent = false;
  function syncUrlHash(mode) {
    var targetHash = buildStateHash();
    if (window.location.hash === targetHash) return;
    var histPayload = {
      view: state.view,
      activeDetail: state.activeDetail,
      savedListScrollY: state.savedListScrollY
    };
    suppressHashEvent = true;
    try {
      if (mode === "push") {
        window.history.pushState(histPayload, "", targetHash);
      } else {
        window.history.replaceState(histPayload, "", targetHash);
      }
    } catch (_e) {
      window.location.hash = targetHash;
    }
    setTimeout(function () {
      suppressHashEvent = false;
    }, 0);
  }

  // ---------------- 枚举校验（防初始值与后端字典脱节） ----------------
  function normalizeStateWithCatalog() {
    var validCats = state.categories.map(function (c) { return c.id; });
    if (validCats.length > 0 && validCats.indexOf(state.category) === -1) {
      state.category = "all";
    }
    var validSorts = state.sortOptions.map(function (s) { return s.id; });
    if (validSorts.length > 0 && validSorts.indexOf(state.sortBy) === -1) {
      state.sortBy = state.sortOptions[0].id;
    }

    var modes = state.plannerCatalog.modes.map(function (m) { return m.id; });
    var addons = state.plannerCatalog.addons.map(function (a) { return a.id; });
    var scales = state.plannerCatalog.scales.map(function (s) { return s.id; });
    var startWeeks = state.plannerCatalog.calendarWeeks
      .filter(function (w) { return w.selectableAsStart; })
      .map(function (w) { return w.week; });

    function sanitizePlan(p) {
      var def = state.defaultPlan;
      return {
        modeId: modes.indexOf(p.modeId) !== -1 ? p.modeId : def.modeId,
        addonIds: (Array.isArray(p.addonIds) ? p.addonIds : []).filter(function (id) {
          return addons.indexOf(id) !== -1;
        }),
        scaleId: scales.indexOf(p.scaleId) !== -1 ? p.scaleId : def.scaleId,
        startWeek: startWeeks.indexOf(p.startWeek) !== -1 ? p.startWeek : def.startWeek
      };
    }

    state.plan = sanitizePlan(state.plan);
    if (state.attachedPlanSnapshot) {
      state.attachedPlanSnapshot = sanitizePlan(state.attachedPlanSnapshot);
    }
  }

  // ---------------- 工作台撤销与重做 ----------------
  function renderUndoRedoButtons() {
    var undoBtn = $("btn-undo");
    var redoBtn = $("btn-redo");
    var undoLbl = $("undo-label");
    var redoLbl = $("redo-label");
    if (undoBtn) {
      undoBtn.disabled = state.undoStack.length === 0;
    }
    if (redoBtn) {
      redoBtn.disabled = state.redoStack.length === 0;
    }
    if (undoLbl) {
      undoLbl.textContent = state.undoStack.length > 0 ? "撤销 (" + state.undoStack.length + ")" : "撤销";
    }
    if (redoLbl) {
      redoLbl.textContent = state.redoStack.length > 0 ? "重做 (" + state.redoStack.length + ")" : "重做";
    }
  }

  function commitWorkbenchMutation(mutatorFn, announceText) {
    var before = cloneWorkbenchState();
    mutatorFn();
    var after = cloneWorkbenchState();
    if (isSameWorkbenchState(before, after)) return;

    state.undoStack.push(before);
    if (state.undoStack.length > 50) state.undoStack.shift();
    state.redoStack = [];

    savePersistedState();
    renderUndoRedoButtons();
    renderProjectCards();
    renderCompareBar();
    if (state.compareModalOpen) {
      if (state.comparedIds.length === 0) {
        closeCompareModal();
      } else {
        renderCompareModalContent();
      }
    }
    renderEstimatorControls();
    if (state.view === "detail" && state.detailData && state.detailData.type === "project") {
      renderProjectDetailActions(state.detailData.item);
    }
    if (!isSameWorkbenchState({ comparedIds: [], plan: before.plan }, { comparedIds: [], plan: after.plan })) {
      runEvaluatePlan();
    }
    if (announceText) {
      showToast(announceText);
    }
  }

  function undoWorkbench() {
    if (state.undoStack.length === 0) return;
    var current = cloneWorkbenchState();
    var prev = state.undoStack.pop();
    state.redoStack.push(current);

    state.comparedIds = prev.comparedIds.slice();
    state.plan = {
      modeId: prev.plan.modeId,
      addonIds: prev.plan.addonIds.slice(),
      scaleId: prev.plan.scaleId,
      startWeek: prev.plan.startWeek
    };

    savePersistedState();
    renderUndoRedoButtons();
    renderProjectCards();
    renderCompareBar();
    if (state.compareModalOpen) {
      if (state.comparedIds.length === 0) closeCompareModal();
      else renderCompareModalContent();
    }
    renderEstimatorControls();
    if (state.view === "detail" && state.detailData && state.detailData.type === "project") {
      renderProjectDetailActions(state.detailData.item);
    }
    runEvaluatePlan();
    showToast("已撤销上一步工作台操作");
  }

  function redoWorkbench() {
    if (state.redoStack.length === 0) return;
    var current = cloneWorkbenchState();
    var next = state.redoStack.pop();
    state.undoStack.push(current);

    state.comparedIds = next.comparedIds.slice();
    state.plan = {
      modeId: next.plan.modeId,
      addonIds: next.plan.addonIds.slice(),
      scaleId: next.plan.scaleId,
      startWeek: next.plan.startWeek
    };

    savePersistedState();
    renderUndoRedoButtons();
    renderProjectCards();
    renderCompareBar();
    if (state.compareModalOpen) {
      if (state.comparedIds.length === 0) closeCompareModal();
      else renderCompareModalContent();
    }
    renderEstimatorControls();
    if (state.view === "detail" && state.detailData && state.detailData.type === "project") {
      renderProjectDetailActions(state.detailData.item);
    }
    runEvaluatePlan();
    showToast("已重做工作台操作");
  }

  // ---------------- 首屏个人介绍与筛选条渲染 ----------------
  function renderProfile() {
    var p = state.profile;
    if (!p) return;

    $("header-name").textContent = p.name;
    $("hero-studio").textContent = p.studio + " · " + p.location;
    $("hero-title").textContent = p.name + " · " + p.title;
    $("hero-tagline").textContent = p.tagline;
    $("hero-bio").textContent = p.bio;
    $("hero-email").textContent = p.contactEmail;
    $("hero-email-note").textContent = "（" + p.contactEmailNote + "）";
    $("demo-notice-text").textContent =
      p.demoNotice + " 联络邮箱 " + p.contactEmail + "（" + p.contactEmailNote + "）。";
    $("contact-email-meta").innerHTML =
      "收件顾问邮箱：<code>" +
      escapeHtml(p.contactEmail) +
      "</code>（" +
      escapeHtml(p.contactEmailNote) +
      "）";
    $("footer-copy").textContent = p.studio + " · " + p.location;

    var metricsEl = $("hero-metrics");
    metricsEl.innerHTML = (p.metrics || [])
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

  function renderFilterControls() {
    var searchEl = $("search-input");
    if (searchEl && searchEl.value !== state.query) {
      searchEl.value = state.query;
    }
    var clearBtn = $("btn-search-clear");
    if (clearBtn) {
      clearBtn.hidden = !state.query;
    }

    var catBox = $("category-filter");
    if (catBox) {
      catBox.innerHTML = state.categories
        .map(function (c) {
          var active = state.category === c.id;
          return (
            '<button type="button" class="chip-btn" data-testid="category-option" data-category="' +
            escapeHtml(c.id) +
            '" aria-pressed="' +
            (active ? "true" : "false") +
            '" data-active="' +
            (active ? "true" : "false") +
            '">' +
            escapeHtml(c.label) +
            "</button>"
          );
        })
        .join("");
    }

    var favBtn = $("btn-fav-filter");
    var favLabel = $("fav-filter-label");
    if (favBtn) {
      favBtn.setAttribute("aria-pressed", state.favoritesOnly ? "true" : "false");
      favBtn.setAttribute("data-active", state.favoritesOnly ? "true" : "false");
    }
    if (favLabel) {
      var cnt = state.favoriteIds.length;
      favLabel.textContent = cnt > 0 ? "只看已收藏 (" + cnt + ")" : "只看已收藏";
    }

    var sortBox = $("sort-control");
    if (sortBox) {
      sortBox.innerHTML = state.sortOptions
        .map(function (s) {
          var active = state.sortBy === s.id;
          return (
            '<button type="button" class="chip-btn" data-sort="' +
            escapeHtml(s.id) +
            '" aria-pressed="' +
            (active ? "true" : "false") +
            '" data-active="' +
            (active ? "true" : "false") +
            '">' +
            escapeHtml(s.label) +
            "</button>"
          );
        })
        .join("");
    }
  }

  // ---------------- 项目列表与长文列表渲染 ----------------
  function renderProjectCards() {
    var listEl = $("project-list");
    if (!listEl) return;

    var projects = state.currentProjects;
    var articles = state.currentArticles;
    var emptyEl = $("empty-state");
    var emptyTitle = $("empty-title");
    var emptyDesc = $("empty-desc");

    var totalEmpty = projects.length === 0 && articles.length === 0;
    var favEmpty = state.favoritesOnly && projects.length === 0;

    if (emptyEl) {
      if (totalEmpty) {
        emptyEl.hidden = false;
        emptyTitle.textContent = "未找到匹配「" + (state.query || "当前条件") + "」的方案或手记";
        emptyDesc.textContent = "可尝试精简关键词、切换业务方向，或点击下方推荐词与恢复按钮重新浏览：";
      } else if (favEmpty) {
        emptyEl.hidden = false;
        emptyTitle.textContent = "当前条件下暂无已收藏的代表方案";
        emptyDesc.textContent = "您尚未收藏匹配当前筛选条件的方案，可先关闭「只看已收藏」或恢复全部列表：";
      } else {
        emptyEl.hidden = true;
      }
    }

    $("projects-count-meta").textContent =
      "当前匹配 " + projects.length + " 份方案 · 支持勾选最多 3 份横向对比";

    if (projects.length === 0) {
      listEl.innerHTML =
        '<div class="sub-empty-hint">' +
        (articles.length > 0 && !state.favoritesOnly
          ? "没有直接命中的代表方案（下方已为您匹配 " + articles.length + " 篇相关实测手记）。"
          : "当前筛选下暂无展示方案，可点击上方恢复按钮查看全部。") +
        "</div>";
      return;
    }

    listEl.innerHTML = projects
      .map(function (proj) {
        var isFav = state.favoriteIds.indexOf(proj.id) !== -1;
        var isCmp = state.comparedIds.indexOf(proj.id) !== -1;
        var metricsHtml = (proj.metricList || [])
          .map(function (m) {
            return (
              '<div class="mini-metric-item">' +
              "<span>" + escapeHtml(m.axis) + "</span>" +
              '<span class="mini-metric-score">' + escapeHtml(m.score) + "</span>" +
              "</div>"
            );
          })
          .join("");

        var tagsHtml = (proj.tags || [])
          .map(function (t) {
            return '<span class="tag-item">' + escapeHtml(t) + "</span>";
          })
          .join("");

        return (
          '<article class="card' +
          (isCmp ? " card-compared" : "") +
          '" data-testid="project-card" data-id="' +
          escapeHtml(proj.id) +
          '">' +
          "<div>" +
          '<div class="card-top-meta">' +
          '<div class="badge-group">' +
          '<span class="cat-badge">' + escapeHtml(proj.categoryLabel) + "</span>" +
          '<span class="meta-pill">' + escapeHtml(proj.durationHint) + "</span>" +
          "</div>" +
          '<span class="meta-pill">复杂度 ' + escapeHtml(proj.depthScore) + " · " + escapeHtml(proj.date) + "</span>" +
          "</div>" +
          '<h3 class="card-title">' + escapeHtml(proj.title) + "</h3>" +
          '<p class="card-summary">' + escapeHtml(proj.summary) + "</p>" +
          '<p class="scenario-note">' + escapeHtml(proj.scenario) + "</p>" +
          '<div class="mini-metrics">' + metricsHtml + "</div>" +
          '<div class="tag-row">' + tagsHtml + "</div>" +
          "</div>" +
          '<div class="card-actions">' +
          '<button type="button" class="btn btn-outline btn-sm" data-testid="project-open" data-project-id="' +
          escapeHtml(proj.id) +
          '">查看架构详情 →</button>' +
          '<div class="card-actions-right">' +
          '<button type="button" class="icon-btn" data-testid="favorite-btn" data-project-id="' +
          escapeHtml(proj.id) +
          '" aria-pressed="' +
          (isFav ? "true" : "false") +
          '" data-favorited="' +
          (isFav ? "true" : "false") +
          '" aria-label="' +
          (isFav ? "取消收藏：" : "收藏方案：") +
          escapeHtml(proj.title) +
          '">' +
          (isFav ? "★ 已收藏" : "☆ 收藏") +
          "</button>" +
          '<button type="button" class="icon-btn" data-testid="compare-toggle" data-project-id="' +
          escapeHtml(proj.id) +
          '" aria-pressed="' +
          (isCmp ? "true" : "false") +
          '" data-compared="' +
          (isCmp ? "true" : "false") +
          '">' +
          (isCmp ? "✓ 已加对比" : "+ 加入对比") +
          "</button>" +
          "</div>" +
          "</div>" +
          "</article>"
        );
      })
      .join("");
  }

  function renderArticleCards() {
    var listEl = $("article-list");
    if (!listEl) return;
    var articles = state.currentArticles;

    $("articles-count-meta").textContent =
      "当前匹配 " + articles.length + " 篇实测手记 · 支持目录跳转与链接直达";

    if (articles.length === 0) {
      listEl.innerHTML =
        '<div class="sub-empty-hint">没有匹配当前搜索词的实测手记，可清空搜索词浏览全部 4 篇长文。</div>';
      return;
    }

    listEl.innerHTML = articles
      .map(function (art) {
        var tagsHtml = (art.tags || [])
          .map(function (t) {
            return '<span class="tag-item">' + escapeHtml(t) + "</span>";
          })
          .join("");
        return (
          '<article class="card" data-testid="article-card" data-id="' +
          escapeHtml(art.id) +
          '">' +
          "<div>" +
          '<div class="card-top-meta">' +
          '<div class="badge-group">' +
          '<span class="cat-badge">' + escapeHtml(art.category) + "</span>" +
          '<span class="meta-pill">约 ' + escapeHtml(art.readingMinutes) + " 分钟阅读 · " + escapeHtml(art.tocCount) + " 节</span>" +
          "</div>" +
          '<span class="meta-pill">' + escapeHtml(art.date) + "</span>" +
          "</div>" +
          '<h3 class="card-title">' + escapeHtml(art.title) + "</h3>" +
          '<p class="card-summary">' + escapeHtml(art.summary) + "</p>" +
          '<div class="tag-row">' + tagsHtml + "</div>" +
          "</div>" +
          '<div class="card-actions">' +
          '<button type="button" class="btn btn-outline btn-sm" data-testid="article-open" data-article-id="' +
          escapeHtml(art.id) +
          '">阅读全文与实测数据 →</button>' +
          "</div>" +
          "</article>"
        );
      })
      .join("");
  }

  function runCatalogQuery() {
    var syncEl = $("catalog-sync-status");
    return catalogChannel.run(
      function (signal) {
        return api.queryCatalog(
          {
            query: state.query,
            category: state.category,
            sortBy: state.sortBy,
            favoritesOnly: state.favoritesOnly,
            favoriteIds: state.favoriteIds.slice()
          },
          { signal: signal }
        );
      },
      {
        onStart: function () {
          if (syncEl) syncEl.textContent = "检索同步中…";
        },
        onSuccess: function (data) {
          if (syncEl) syncEl.textContent = "";
          (data.projects || []).forEach(function (p) {
            state.projectsById[p.id] = p;
          });
          state.currentProjects = data.projects || [];
          state.currentArticles = data.articles || [];
          renderFilterControls();
          renderProjectCards();
          renderArticleCards();
          renderCompareBar();
          renderAttachedContext();
        },
        onError: function () {
          if (syncEl) syncEl.textContent = "检索异常，请稍后重试";
        }
      }
    );
  }

  // ---------------- 对比状态栏与原生 SVG 多维对比弹窗 ----------------
  function ensureComparedProjectsLoaded() {
    var missing = state.comparedIds.filter(function (id) {
      return !state.projectsById[id];
    });
    if (missing.length === 0) return Promise.resolve();
    return Promise.all(
      missing.map(function (pid) {
        return api
          .getDetail({ type: "project", id: pid })
          .then(function (res) {
            if (res && res.item) state.projectsById[res.item.id] = res.item;
          })
          .catch(function () {});
      })
    );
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
    $("compare-count-pill").textContent = "已选对比 " + count + "/3";

    var pillsEl = $("compare-selected-pills");
    pillsEl.innerHTML = state.comparedIds
      .map(function (id) {
        var proj = state.projectsById[id];
        var label = proj ? proj.title : id;
        return '<span class="cmp-mini-pill" title="' + escapeHtml(label) + '">' + escapeHtml(label) + "</span>";
      })
      .join("");
  }

  function buildCompareRadarSvg(comparedProjects) {
    var svg = $("compare-chart");
    if (!svg) return;

    if (!comparedProjects || comparedProjects.length === 0) {
      svg.innerHTML = "";
      return;
    }

    var axes = comparedProjects[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var cx = 205;
    var cy = 158;
    var maxR = 96;
    var rings = [25, 50, 75, 100];
    var colors = ["var(--chart-c1)", "var(--chart-c2)", "var(--chart-c3)"];
    var dashPatterns = ["none", "6 3", "2.5 2.5"];

    function polarPoint(axisIdx, value) {
      var angle = (-Math.PI / 2) + (axisIdx * 2 * Math.PI) / axes.length;
      var r = (Math.max(0, Math.min(100, Number(value) || 0)) / 100) * maxR;
      return {
        x: Math.round((cx + r * Math.cos(angle)) * 10) / 10,
        y: Math.round((cy + r * Math.sin(angle)) * 10) / 10
      };
    }

    var parts = [];

    // 同心刻度网格多边形
    rings.forEach(function (ringVal) {
      var pts = axes
        .map(function (_ax, idx) {
          var p = polarPoint(idx, ringVal);
          return p.x + "," + p.y;
        })
        .join(" ");
      parts.push(
        '<polygon points="' +
          pts +
          '" fill="none" stroke="var(--chart-grid)" stroke-width="1" />'
      );
      var topPt = polarPoint(0, ringVal);
      parts.push(
        '<text x="' +
          (topPt.x + 5) +
          '" y="' +
          (topPt.y + 11) +
          '" fill="var(--ink-muted)" font-size="10" font-weight="600">' +
          ringVal +
          "</text>"
      );
    });

    // 坐标轴射线与不重叠外置标签
    axes.forEach(function (axisName, idx) {
      var outer = polarPoint(idx, 100);
      parts.push(
        '<line x1="' +
          cx +
          '" y1="' +
          cy +
          '" x2="' +
          outer.x +
          '" y2="' +
          outer.y +
          '" stroke="var(--chart-axis)" stroke-width="1" stroke-dasharray="3 3" />'
      );

      var labelPos = polarPoint(idx, 126);
      var anchor = "middle";
      var dy = 4;
      if (idx === 0) {
        anchor = "middle";
        dy = -7;
      } else if (idx === 1) {
        anchor = "start";
        labelPos.x = outer.x + 14;
      } else if (idx === 2) {
        anchor = "middle";
        dy = 15;
      } else if (idx === 3) {
        anchor = "end";
        labelPos.x = outer.x - 14;
      }
      parts.push(
        '<text x="' +
          labelPos.x +
          '" y="' +
          (labelPos.y + dy) +
          '" text-anchor="' +
          anchor +
          '" fill="var(--ink-primary)" font-size="12.5" font-weight="700">' +
          escapeHtml(axisName) +
          "</text>"
      );
    });

    // 各方案能力覆盖层
    comparedProjects.forEach(function (proj, pIdx) {
      var color = colors[pIdx % colors.length];
      var dash = dashPatterns[pIdx % dashPatterns.length];
      var coords = axes.map(function (ax, aIdx) {
        var score = proj.metrics && proj.metrics[ax] != null ? proj.metrics[ax] : 0;
        return polarPoint(aIdx, score);
      });
      var polyPoints = coords.map(function (c) { return c.x + "," + c.y; }).join(" ");

      parts.push(
        '<polygon points="' +
          polyPoints +
          '" fill="' +
          color +
          '" fill-opacity="0.14" stroke="' +
          color +
          '" stroke-width="2.4" stroke-dasharray="' +
          dash +
          '" />'
      );

      coords.forEach(function (c) {
        parts.push(
          '<circle cx="' +
            c.x +
            '" cy="' +
            c.y +
            '" r="4" fill="var(--bg-surface)" stroke="' +
            color +
            '" stroke-width="2.4" />'
        );
      });
    });

    // 右侧独立图例卡片（固定安全坐标 x=408..652，绝不与雷达轴文字碰撞）
    parts.push(
      '<rect x="408" y="34" width="244" height="' +
        (36 + comparedProjects.length * 68) +
        '" rx="8" fill="var(--bg-surface)" stroke="var(--border-subtle)" stroke-width="1" />'
    );
    parts.push(
      '<text x="424" y="57" fill="var(--ink-muted)" font-size="11" font-weight="700">已选对比方案图例 (' +
        comparedProjects.length +
        "/3)</text>"
    );

    comparedProjects.forEach(function (proj, pIdx) {
      var color = colors[pIdx % colors.length];
      var dash = dashPatterns[pIdx % dashPatterns.length];
      var baseY = 84 + pIdx * 66;
      var shortTitle = proj.title.length > 12 ? proj.title.slice(0, 12) + "…" : proj.title;
      var avgScore = Math.round(
        axes.reduce(function (acc, ax) { return acc + (proj.metrics[ax] || 0); }, 0) / axes.length
      );

      parts.push(
        '<line x1="424" y1="' +
          (baseY - 4) +
          '" x2="450" y2="' +
          (baseY - 4) +
          '" stroke="' +
          color +
          '" stroke-width="3" stroke-dasharray="' +
          dash +
          '" />'
      );
      parts.push(
        '<circle cx="437" cy="' +
          (baseY - 4) +
          '" r="3.5" fill="var(--bg-surface)" stroke="' +
          color +
          '" stroke-width="2.2" />'
      );
      parts.push(
        '<text x="458" y="' +
          baseY +
          '" fill="var(--ink-primary)" font-size="12" font-weight="700">' +
          escapeHtml(shortTitle) +
          "</text>"
      );
      parts.push(
        '<text x="458" y="' +
          (baseY + 19) +
          '" fill="var(--ink-secondary)" font-size="11">' +
          escapeHtml(proj.categoryLabel) +
          " · 均分 " +
          avgScore +
          " · 深度 " +
          escapeHtml(proj.depthScore) +
          "</text>"
      );
    });

    svg.innerHTML = parts.join("");
  }

  function renderCompareModalContent() {
    var projs = state.comparedIds
      .map(function (id) { return state.projectsById[id]; })
      .filter(Boolean);

    buildCompareRadarSvg(projs);

    var wrap = $("compare-table-wrap");
    if (!wrap) return;
    if (projs.length === 0) {
      wrap.innerHTML = "";
      return;
    }

    var axes = projs[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];

    var headCols = projs
      .map(function (p) {
        return (
          "<th>" +
          "<div>" + escapeHtml(p.title) + "</div>" +
          '<div style="margin-top:0.35rem;font-weight:500;font-size:0.78rem;color:var(--ink-muted)">' +
          escapeHtml(p.categoryLabel) +
          ' · <button type="button" class="btn-link" data-remove-compare="' +
          escapeHtml(p.id) +
          '">移出对比</button>' +
          "</div>" +
          "</th>"
        );
      })
      .join("");

    var rows = [];

    rows.push(
      "<tr><th>交付周期与工程深度</th>" +
        projs
          .map(function (p) {
            return (
              "<td><strong>" +
              escapeHtml(p.durationHint) +
              "</strong> · 复杂度评分 " +
              escapeHtml(p.depthScore) +
              "</td>"
            );
          })
          .join("") +
        "</tr>"
    );

    axes.forEach(function (ax) {
      var maxVal = Math.max.apply(
        null,
        projs.map(function (p) { return (p.metrics && p.metrics[ax]) || 0; })
      );
      rows.push(
        "<tr><th>" +
          escapeHtml(ax) +
          "</th>" +
          projs
            .map(function (p) {
              var val = (p.metrics && p.metrics[ax]) || 0;
              var isBest = projs.length > 1 && val === maxVal;
              return (
                "<td><strong>" +
                escapeHtml(val) +
                " / 100</strong>" +
                (isBest ? '<span class="best-score-badge">领先</span>' : "") +
                "</td>"
              );
            })
            .join("") +
          "</tr>"
      );
    });

    rows.push(
      "<tr><th>典型适用团队场景</th>" +
        projs
          .map(function (p) {
            return "<td>" + escapeHtml(p.scenario) + "</td>";
          })
          .join("") +
        "</tr>"
    );

    rows.push(
      "<tr><th>核心交付物清单</th>" +
        projs
          .map(function (p) {
            var items = (p.deliverables || [])
              .map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; })
              .join("");
            return '<td style="min-width:210px"><ul style="margin:0;padding-left:1.1rem">' + items + "</ul></td>";
          })
          .join("") +
        "</tr>"
    );

    wrap.innerHTML =
      '<table class="compare-table">' +
      "<thead><tr><th>对比维度</th>" + headCols + "</tr></thead>" +
      "<tbody>" + rows.join("") + "</tbody>" +
      "</table>";
  }

  function openCompareModal(triggerEl) {
    if (state.comparedIds.length === 0) {
      showToast("请先勾选至少 1 份代表方案再打开对比视图");
      return;
    }
    hideToast();
    state.compareTriggerEl = triggerEl || document.activeElement;
    ensureComparedProjectsLoaded().then(function () {
      state.compareModalOpen = true;
      $("compare-backdrop").hidden = false;
      renderCompareModalContent();
      var closeBtn = $("compare-close");
      if (closeBtn) {
        closeBtn.focus({ preventScroll: true });
      }
    });
  }

  function closeCompareModal() {
    if (!state.compareModalOpen) return;
    state.compareModalOpen = false;
    $("compare-backdrop").hidden = true;
    var origin = state.compareTriggerEl;
    state.compareTriggerEl = null;
    if (origin && document.body.contains(origin) && origin.offsetParent !== null) {
      origin.focus({ preventScroll: true });
    } else {
      var fallback = $("compare-open");
      if (fallback && fallback.offsetParent !== null) {
        fallback.focus({ preventScroll: true });
      }
    }
  }

  // ---------------- 排期与预算测算及 14 周忙闲冲突顺延 ----------------
  function findFeasibleStartWeeks(totalWeeks, currentStartWeek) {
    var weeks = state.plannerCatalog.calendarWeeks || [];
    var currentIdx = weeks.findIndex(function (w) { return w.week === currentStartWeek; });
    if (currentIdx < 0) currentIdx = 0;

    var feasible = weeks.filter(function (w) {
      if (!w.selectableAsStart) return false;
      if (w.index + totalWeeks > weeks.length) return false;
      for (var i = w.index; i < w.index + totalWeeks; i++) {
        if (weeks[i].busy) return false;
      }
      return true;
    });

    var forward = feasible.filter(function (w) { return w.index > currentIdx; });
    var backward = feasible
      .filter(function (w) { return w.index < currentIdx; })
      .sort(function (a, b) { return b.index - a.index; });

    return forward.concat(backward);
  }

  function renderEstimatorControls() {
    var cat = state.plannerCatalog;
    if (!cat || !cat.modes.length) return;

    $("est-modes").innerHTML = cat.modes
      .map(function (m) {
        var active = state.plan.modeId === m.id;
        return (
          '<button type="button" class="option-card" role="radio" data-testid="est-type" data-mode-id="' +
          escapeHtml(m.id) +
          '" aria-checked="' +
          (active ? "true" : "false") +
          '" aria-pressed="' +
          (active ? "true" : "false") +
          '" data-active="' +
          (active ? "true" : "false") +
          '">' +
          '<span class="opt-title">' + escapeHtml(m.label) + "</span>" +
          '<span class="opt-meta">' + escapeHtml(m.baseWeeks) + " 周基线 · " + escapeHtml(m.baseMinK) + "k–" + escapeHtml(m.baseMaxK) + "k</span>" +
          '<span class="opt-desc">' + escapeHtml(m.description) + "</span>" +
          "</button>"
        );
      })
      .join("");

    $("est-addons").innerHTML = cat.addons
      .map(function (a) {
        var active = state.plan.addonIds.indexOf(a.id) !== -1;
        return (
          '<button type="button" class="option-card" data-testid="est-addon" data-addon-id="' +
          escapeHtml(a.id) +
          '" aria-pressed="' +
          (active ? "true" : "false") +
          '" data-active="' +
          (active ? "true" : "false") +
          '">' +
          '<span class="opt-title">' + (active ? "☑ " : "☐ ") + escapeHtml(a.label) + "</span>" +
          '<span class="opt-meta">+' + escapeHtml(a.addWeeks) + " 周 · +" + escapeHtml(a.addMinK) + "k–" + escapeHtml(a.addMaxK) + "k</span>" +
          "</button>"
        );
      })
      .join("");

    $("est-scale").innerHTML = cat.scales
      .map(function (s) {
        var active = state.plan.scaleId === s.id;
        var deltaText = s.weekDelta > 0 ? "+" + s.weekDelta + " 周" : "标准工期";
        return (
          '<button type="button" class="option-card" role="radio" data-scale-id="' +
          escapeHtml(s.id) +
          '" aria-checked="' +
          (active ? "true" : "false") +
          '" aria-pressed="' +
          (active ? "true" : "false") +
          '" data-active="' +
          (active ? "true" : "false") +
          '">' +
          '<span class="opt-title">' + escapeHtml(s.label) + "</span>" +
          '<span class="opt-meta">' + deltaText + " · 系数 " + escapeHtml(s.priceMultiplier) + "x</span>" +
          "</button>"
        );
      })
      .join("");

    var selectableWeeks = cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; });
    $("est-start-week").innerHTML = selectableWeeks
      .map(function (w) {
        var active = state.plan.startWeek === w.week;
        return (
          '<button type="button" class="week-btn' +
          (w.busy ? " is-busy-week" : "") +
          '" role="radio" data-week="' +
          escapeHtml(w.week) +
          '" aria-checked="' +
          (active ? "true" : "false") +
          '" aria-pressed="' +
          (active ? "true" : "false") +
          '" data-active="' +
          (active ? "true" : "false") +
          '" title="' +
          escapeHtml(w.busy ? w.busyReason : "该周档期空闲，可作为启动周") +
          '">' +
          '<span class="week-btn-top">' +
          "<span>" + escapeHtml(w.label) + "</span>" +
          '<span class="week-status-tag ' +
          (w.busy ? "week-status-busy" : "week-status-free") +
          '">' +
          (w.busy ? "约满" : "空闲") +
          "</span>" +
          "</span>" +
          '<span class="week-code">' + escapeHtml(w.week) + "</span>" +
          "</button>"
        );
      })
      .join("");
  }

  function renderTimelineStrip(planRes) {
    var strip = $("calendar-strip");
    var hintEl = $("timeline-span-hint");
    var weeks = state.plannerCatalog.calendarWeeks || [];
    if (!strip || !weeks.length) return;

    var startIdx = weeks.findIndex(function (w) {
      return w.week === (planRes ? planRes.startWeek : state.plan.startWeek);
    });
    if (startIdx < 0) startIdx = 0;
    var totalWeeks = planRes ? planRes.totalWeeks : 2;
    var endIdx = startIdx + totalWeeks - 1;

    if (hintEl && planRes) {
      hintEl.textContent =
        "当前测算跨度：" + planRes.startWeekLabel + " 至 " + planRes.endWeekLabel + "（共 " + totalWeeks + " 周）";
    }

    strip.innerHTML = weeks
      .map(function (w) {
        var inSpan = w.index >= startIdx && w.index <= endIdx;
        var cls = "cal-cell";
        var statusLabel = w.busy ? "已约满" : "空闲";
        if (inSpan && w.busy) {
          cls += " in-span-conflict";
          statusLabel = "冲突周";
        } else if (inSpan) {
          cls += " in-span-ok";
          statusLabel = "计划期内";
        } else if (w.busy) {
          cls += " is-busy";
        }
        return (
          '<div class="' +
          cls +
          '" role="listitem" title="' +
          escapeHtml(w.label + " (" + w.week + ") " + (w.busy ? w.busyReason : "空闲")) +
          '">' +
          '<span class="cal-cell-label">' + escapeHtml(w.label) + "</span>" +
          '<span class="cal-cell-state">' + escapeHtml(statusLabel) + "</span>" +
          "</div>"
        );
      })
      .join("");
  }

  function renderPlanResult() {
    var res = state.planResult;
    var resEl = $("est-result");
    var msEl = $("est-milestones");
    if (!res || !resEl || !msEl) return;

    renderTimelineStrip(res);

    var conflictHtml = "";
    if (res.conflict && res.conflict.hasConflict) {
      var candidates = findFeasibleStartWeeks(res.totalWeeks, res.startWeek);
      var primary = candidates[0] || null;
      var currentIdx = state.plannerCatalog.calendarWeeks.findIndex(function (w) {
        return w.week === res.startWeek;
      });
      var actionBtns = "";
      if (primary) {
        var verb = primary.index > currentIdx ? "一键顺延至 " : "一键调整至 ";
        actionBtns +=
          '<button type="button" class="btn btn-primary btn-sm" data-testid="est-resolve-conflict" data-resolve-week="' +
          escapeHtml(primary.week) +
          '">' +
          verb +
          escapeHtml(primary.label) +
          "（连续 " +
          escapeHtml(res.totalWeeks) +
          " 周空闲）</button>";
      }
      candidates.slice(1, 3).forEach(function (alt) {
        actionBtns +=
          '<button type="button" class="btn btn-outline btn-sm" data-resolve-week="' +
          escapeHtml(alt.week) +
          '">改约 ' +
          escapeHtml(alt.label) +
          "</button>";
      });

      conflictHtml =
        '<div class="conflict-box" role="alert">' +
        "<strong>⚠ 档期占用冲突提醒</strong>" +
        "<div>" + escapeHtml(res.conflict.message) + "</div>" +
        (actionBtns ? '<div class="conflict-actions">' + actionBtns + "</div>" : "") +
        "</div>";
    } else {
      conflictHtml =
        '<div class="schedule-ok-box">' +
        "✓ 档期核验通过：" +
        escapeHtml(res.startWeekLabel) +
        " – " +
        escapeHtml(res.endWeekLabel) +
        " 连续 " +
        escapeHtml(res.totalWeeks) +
        " 周均为空闲可排档期" +
        "</div>";
    }

    var addonsNote =
      res.addonLabels && res.addonLabels.length > 0
        ? "叠加模块：" + res.addonLabels.join("、")
        : "未叠加额外模块（纯核心基线交付）";

    resEl.innerHTML =
      '<div class="result-grid">' +
      '<div class="stat-box">' +
      '<span class="stat-label">预计总交付周期</span>' +
      '<span class="stat-value">' + escapeHtml(res.totalWeeks) + " 周</span>" +
      '<span class="stat-sub">' + escapeHtml(res.startWeekLabel) + " → " + escapeHtml(res.endWeekLabel) + "</span>" +
      "</div>" +
      '<div class="stat-box">' +
      '<span class="stat-label">参考预算区间（人民币）</span>' +
      '<span class="stat-value">¥' + escapeHtml(res.budgetMinK) + "k – " + escapeHtml(res.budgetMaxK) + "k</span>" +
      '<span class="stat-sub">' + escapeHtml(res.scaleLabel) + "</span>" +
      "</div>" +
      "</div>" +
      '<div class="muted-note">当前组合：' +
      escapeHtml(res.modeLabel) +
      " · " +
      escapeHtml(addonsNote) +
      "</div>" +
      conflictHtml;

    msEl.innerHTML = (res.milestones || [])
      .map(function (ms) {
        return (
          '<li class="milestone-item">' +
          '<div class="ms-top">' +
          "<span>" + escapeHtml(ms.phase) + "（" + escapeHtml(ms.weeks) + " 周）</span>" +
          "<span>" + escapeHtml(ms.weekRangeLabel) + "</span>" +
          "</div>" +
          '<div class="ms-title">' + escapeHtml(ms.title) + "</div>" +
          '<div class="ms-deliv">交付物：' + escapeHtml(ms.deliverable) + "</div>" +
          "</li>"
        );
      })
      .join("");
  }

  function runEvaluatePlan() {
    var syncEl = $("plan-sync-status");
    var snapshot = {
      modeId: state.plan.modeId,
      addonIds: state.plan.addonIds.slice(),
      scaleId: state.plan.scaleId,
      startWeek: state.plan.startWeek
    };

    return planChannel.run(
      function (signal) {
        return api.evaluatePlan(snapshot, { signal: signal });
      },
      {
        onStart: function () {
          if (syncEl) syncEl.textContent = "重新测算中…";
        },
        onSuccess: function (res) {
          if (syncEl) syncEl.textContent = "";
          state.planResult = res;
          renderPlanResult();
          renderAttachedContext();
        },
        onError: function () {
          if (syncEl) syncEl.textContent = "测算失败，请重试";
        }
      }
    );
  }

  // ---------------- 详情沉浸阅读视图（长文 + 项目档案） ----------------
  function wrapTablesForMobileScroll(container) {
    if (!container) return;
    var tables = container.querySelectorAll("table");
    Array.prototype.forEach.call(tables, function (tbl) {
      if (tbl.parentElement && tbl.parentElement.classList.contains("table-scroll-wrap")) return;
      var wrapper = document.createElement("div");
      wrapper.className = "table-scroll-wrap";
      tbl.parentNode.insertBefore(wrapper, tbl);
      wrapper.appendChild(tbl);
    });
  }

  function renderProjectDetailActions(proj) {
    var box = $("detail-project-actions");
    if (!box || !proj) return;
    var isFav = state.favoriteIds.indexOf(proj.id) !== -1;
    var isCmp = state.comparedIds.indexOf(proj.id) !== -1;
    box.hidden = false;
    box.innerHTML =
      '<button type="button" class="icon-btn" data-detail-fav="' +
      escapeHtml(proj.id) +
      '" aria-pressed="' +
      (isFav ? "true" : "false") +
      '" data-favorited="' +
      (isFav ? "true" : "false") +
      '">' +
      (isFav ? "★ 已收藏该方案" : "☆ 收藏该方案") +
      "</button>" +
      '<button type="button" class="icon-btn" data-detail-cmp="' +
      escapeHtml(proj.id) +
      '" aria-pressed="' +
      (isCmp ? "true" : "false") +
      '" data-compared="' +
      (isCmp ? "true" : "false") +
      '">' +
      (isCmp ? "✓ 已在对比篮" : "+ 加入横向对比") +
      "</button>" +
      '<button type="button" class="btn btn-primary btn-sm" id="btn-detail-jump-est">前往排期台测算此类合作 →</button>';
  }

  function renderDetailPayload(payload) {
    state.detailData = payload;
    var layout = $("detail-layout");
    var sidebar = $("detail-sidebar");
    var tocNav = $("article-toc");
    var tocList = $("toc-list");
    var metaRow = $("detail-meta-row");
    var titleEl = $("detail-title");
    var summaryEl = $("detail-summary");
    var projActions = $("detail-project-actions");
    var bodyEl = $("detail-body");
    var footerNav = $("article-nav-footer");

    if (payload.type === "article") {
      var art = payload.item;
      layout.classList.remove("no-sidebar");
      sidebar.hidden = false;
      tocNav.hidden = false;
      projActions.hidden = true;
      footerNav.hidden = false;

      metaRow.innerHTML =
        '<span class="cat-badge">' + escapeHtml(art.category) + "</span>" +
        '<span class="meta-pill">发布于 ' + escapeHtml(art.date) + "</span>" +
        '<span class="meta-pill">预计阅读 ' + escapeHtml(art.readingMinutes) + " 分钟</span>" +
        (art.tags || [])
          .map(function (t) { return '<span class="tag-item">' + escapeHtml(t) + "</span>"; })
          .join("");

      titleEl.textContent = art.title;
      summaryEl.textContent = art.summary;
      bodyEl.innerHTML = art.bodyHtml;
      wrapTablesForMobileScroll(bodyEl);

      tocList.innerHTML = (art.toc || [])
        .map(function (sec, idx) {
          return (
            "<li>" +
            '<button type="button" class="toc-btn' +
            (idx === 0 ? " is-active" : "") +
            '" data-toc-target="' +
            escapeHtml(sec.id) +
            '">' +
            escapeHtml(sec.title) +
            "</button>" +
            "</li>"
          );
        })
        .join("");

      $("article-prev").setAttribute("data-target-id", art.prevArticle.id);
      $("article-prev-title").textContent = art.prevArticle.title;
      $("article-next").setAttribute("data-target-id", art.nextArticle.id);
      $("article-next-title").textContent = art.nextArticle.title;
    } else if (payload.type === "project") {
      var proj = payload.item;
      state.projectsById[proj.id] = proj;
      layout.classList.add("no-sidebar");
      sidebar.hidden = true;
      tocNav.hidden = true;
      footerNav.hidden = true;

      metaRow.innerHTML =
        '<span class="cat-badge">' + escapeHtml(proj.categoryLabel) + "</span>" +
        '<span class="meta-pill">' + escapeHtml(proj.durationHint) + "</span>" +
        '<span class="meta-pill">工程深度 ' + escapeHtml(proj.depthScore) + " · " + escapeHtml(proj.date) + "</span>";

      titleEl.textContent = proj.title;
      summaryEl.textContent = proj.summary;
      renderProjectDetailActions(proj);

      var paras = (proj.detailParagraphs || [])
        .map(function (p) { return "<p>" + escapeHtml(p) + "</p>"; })
        .join("");
      var delivs = (proj.deliverables || [])
        .map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; })
        .join("");
      var metricRows = (proj.metricList || [])
        .map(function (m) {
          return "<tr><td>" + escapeHtml(m.axis) + "</td><td><strong>" + escapeHtml(m.score) + " / 100</strong></td></tr>";
        })
        .join("");

      bodyEl.innerHTML =
        "<h2>一、适用团队与痛点场景</h2>" +
        "<blockquote>" + escapeHtml(proj.scenario) + "</blockquote>" +
        "<h2>二、方案设计与落地脉络</h2>" +
        paras +
        "<h2>三、核心交付物与量化维度</h2>" +
        "<ul>" + delivs + "</ul>" +
        '<div class="table-scroll-wrap"><table><thead><tr><th>评估维度</th><th>指标表现</th></tr></thead><tbody>' +
        metricRows +
        "</tbody></table></div>" +
        "<h2>四、架构解耦说明</h2>" +
        "<p>" + escapeHtml(proj.architectureNotes) + "</p>";
    }

    updateReadingProgressAndSpy();
  }

  function openDetailView(type, id, options) {
    var opts = options || {};
    if (state.view === "list" && !opts.fromPopState) {
      state.savedListScrollY = window.scrollY || window.pageYOffset || 0;
      if (opts.originSelector) {
        state.savedOriginSelector = opts.originSelector;
      }
    }

    state.view = "detail";
    state.activeDetail = { type: type, id: id };

    $("home-view").hidden = true;
    $("detail-view").hidden = false;

    if (!opts.skipUrlSync) {
      syncUrlHash(opts.historyMode || "push");
    }
    if (!opts.preserveScroll) {
      window.scrollTo(0, 0);
    }

    var syncEl = $("detail-sync-status");
    return detailChannel.run(
      function (signal) {
        return api.getDetail({ type: type, id: id }, { signal: signal });
      },
      {
        onStart: function () {
          if (syncEl) syncEl.textContent = "加载正文中…";
        },
        onSuccess: function (res) {
          if (syncEl) syncEl.textContent = "";
          renderDetailPayload(res);
          if (opts.focusBack) {
            var backBtn = $("detail-back");
            if (backBtn) backBtn.focus({ preventScroll: true });
          }
        },
        onError: function (err) {
          if (syncEl) syncEl.textContent = "";
          $("detail-title").textContent = "未能找到对应条目";
          $("detail-summary").textContent = (err && err.message) || "目标文档不存在或已被移除。";
          $("detail-body").innerHTML =
            '<p>您可以点击左上角「返回方案与手记列表」继续浏览其他内容。</p>';
          $("article-nav-footer").hidden = true;
          $("detail-sidebar").hidden = true;
          $("detail-layout").classList.add("no-sidebar");
        }
      }
    );
  }

  function returnToListFromDetail(options) {
    var opts = options || {};
    detailChannel.cancel();
    state.view = "list";
    state.activeDetail = null;

    $("detail-view").hidden = true;
    $("home-view").hidden = false;

    if (!opts.skipUrlSync) {
      syncUrlHash(opts.historyMode || "push");
    }

    var targetY = typeof opts.scrollY === "number" ? opts.scrollY : state.savedListScrollY;
    window.scrollTo(0, Math.max(0, targetY || 0));

    if (state.savedOriginSelector) {
      var originEl = document.querySelector(state.savedOriginSelector);
      if (originEl && typeof originEl.focus === "function") {
        originEl.focus({ preventScroll: true });
      }
    }
  }

  // ---------------- 阅读进度条与章节目录高亮跟随 ----------------
  var scrollTicking = false;
  function updateReadingProgressAndSpy() {
    scrollTicking = false;
    if (state.view !== "detail") return;

    var articleCard = document.querySelector(".detail-article-card");
    var bar = $("reading-progress-bar");
    var tocHeading = document.querySelector(".toc-heading");
    if (articleCard && bar) {
      var rect = articleCard.getBoundingClientRect();
      var totalScrollable = Math.max(1, articleCard.offsetHeight - window.innerHeight * 0.55);
      var scrolled = Math.min(totalScrollable, Math.max(0, -rect.top + 80));
      var pct = Math.round((scrolled / totalScrollable) * 100);
      var clampedPct = Math.max(0, Math.min(100, pct));
      bar.style.width = clampedPct + "%";
      if (tocHeading && state.detailData && state.detailData.type === "article") {
        tocHeading.textContent = "章节目录 · 阅读进度 " + clampedPct + "%";
      }
    }

    if (state.detailData && state.detailData.type === "article") {
      var headings = document.querySelectorAll("#detail-body h2[id]");
      if (!headings.length) return;
      var activeId = headings[0].id;
      for (var i = 0; i < headings.length; i++) {
        var hRect = headings[i].getBoundingClientRect();
        if (hRect.top <= 145) {
          activeId = headings[i].id;
        }
      }
      var tocBtns = document.querySelectorAll("#toc-list .toc-btn");
      Array.prototype.forEach.call(tocBtns, function (btn) {
        var isMatch = btn.getAttribute("data-toc-target") === activeId;
        btn.classList.toggle("is-active", isMatch);
        if (isMatch) btn.setAttribute("aria-current", "location");
        else btn.removeAttribute("aria-current");
      });
    }
  }

  // ---------------- 方案摘要非破坏式合并至咨询表单 ----------------
  function buildSummaryBlockText(planSnap, comparedIds, compact) {
    var lines = [];
    if (comparedIds && comparedIds.length > 0) {
      var titles = comparedIds.map(function (id) {
        var p = state.projectsById[id];
        if (!p) return id;
        return compact && p.title.length > 10 ? p.title.slice(0, 10) + "…" : p.title;
      });
      lines.push("参考对比方案：" + titles.join(" / "));
    }

    if (planSnap) {
      var res = state.planResult;
      var modeObj = state.plannerCatalog.modes.find(function (m) { return m.id === planSnap.modeId; });
      var scaleObj = state.plannerCatalog.scales.find(function (s) { return s.id === planSnap.scaleId; });
      var weekObj = state.plannerCatalog.calendarWeeks.find(function (w) { return w.week === planSnap.startWeek; });
      var modeLabel = (res && res.modeId === planSnap.modeId && res.modeLabel) || (modeObj ? modeObj.label : planSnap.modeId);
      var scaleLabel = (res && res.scaleId === planSnap.scaleId && res.scaleLabel) || (scaleObj ? scaleObj.label : planSnap.scaleId);
      var weekLabel = (weekObj && weekObj.label) || planSnap.startWeek;

      var addonText = "";
      if (!compact && planSnap.addonIds && planSnap.addonIds.length > 0) {
        var addonNames = planSnap.addonIds
          .map(function (aid) {
            var found = state.plannerCatalog.addons.find(function (a) { return a.id === aid; });
            return found ? found.label : aid;
          })
          .join("、");
        addonText = "（含" + addonNames + "）";
      }

      if (
        res &&
        res.modeId === planSnap.modeId &&
        res.scaleId === planSnap.scaleId &&
        res.startWeek === planSnap.startWeek &&
        res.addonIds.slice().sort().join(",") === (planSnap.addonIds || []).slice().sort().join(",")
      ) {
        lines.push(
          "意向排期方案：" +
            modeLabel +
            addonText +
            "｜" +
            scaleLabel +
            "｜" +
            res.startWeekLabel +
            "启动共 " +
            res.totalWeeks +
            " 周（参考预算 " +
            res.budgetMinK +
            "k–" +
            res.budgetMaxK +
            "k）"
        );
      } else {
        lines.push("意向排期方案：" + modeLabel + addonText + "｜" + scaleLabel + "｜" + weekLabel + "启动");
      }
    }

    return SUMMARY_START + "\n" + lines.join("\n") + "\n" + SUMMARY_END;
  }

  function mergeSummaryIntoMessageNonDestructive(planSnap, comparedIds) {
    var msgEl = $("contact-message");
    if (!msgEl) return;

    var raw = msgEl.value || "";
    var blockRegex = /【工作台方案摘要】[\s\S]*?【\/工作台方案摘要】/;
    var fullBlock = buildSummaryBlockText(planSnap, comparedIds, false);

    var strippedUserText = raw.replace(blockRegex, "").trim();
    if (strippedUserText.length + fullBlock.length + 4 > 490) {
      fullBlock = buildSummaryBlockText(planSnap, comparedIds, true);
    }

    var nextValue = "";
    if (blockRegex.test(raw)) {
      nextValue = raw.replace(blockRegex, fullBlock);
    } else if (raw.trim().length > 0) {
      nextValue = raw.replace(/\s+$/, "") + "\n\n" + fullBlock;
    } else {
      nextValue = fullBlock + "\n\n团队背景与诉求补充：";
    }

    if (nextValue.length > 500) {
      // 严守 500 字上限，优先完整保留访客手写正文，精简摘要尾部
      var userKeep = strippedUserText.slice(0, 360);
      var miniBlock = buildSummaryBlockText(planSnap, comparedIds, true);
      nextValue = (userKeep ? userKeep + "\n" : "") + miniBlock;
      nextValue = nextValue.slice(0, 498);
    }

    msgEl.value = nextValue;
    state.draft.message = nextValue;
    updateMessageCounter();
    handleLiveFieldValidation("message");
    savePersistedState();
  }

  function renderAttachedContext() {
    var box = $("attached-context");
    var body = $("attached-body");
    if (!box || !body) return;

    var hasCmp = state.attachedComparedIds && state.attachedComparedIds.length > 0;
    var hasPlan = Boolean(state.attachedPlanSnapshot);
    if (!hasCmp && !hasPlan) {
      box.hidden = true;
      return;
    }

    box.hidden = false;
    var parts = [];
    if (hasCmp) {
      var names = state.attachedComparedIds.map(function (id) {
        return state.projectsById[id] ? state.projectsById[id].title : id;
      });
      parts.push("<div>• 已选对比参考（" + names.length + " 份）：" + escapeHtml(names.join(" / ")) + "</div>");
    }
    if (hasPlan) {
      var snap = state.attachedPlanSnapshot;
      var weekObj = state.plannerCatalog.calendarWeeks.find(function (w) { return w.week === snap.startWeek; });
      var modeObj = state.plannerCatalog.modes.find(function (m) { return m.id === snap.modeId; });
      parts.push(
        "<div>• 已附排期配置：" +
          escapeHtml(modeObj ? modeObj.label : snap.modeId) +
          "（期望启动周：" +
          escapeHtml(weekObj ? weekObj.label : snap.startWeek) +
          "）</div>"
      );

      // 若关联快照本身与当前已知冲突吻合，提供就地一键顺延
      if (
        state.planResult &&
        state.planResult.conflict &&
        state.planResult.conflict.hasConflict &&
        snap.startWeek === state.planResult.startWeek
      ) {
        var cands = findFeasibleStartWeeks(state.planResult.totalWeeks, snap.startWeek);
        if (cands[0]) {
          parts.push(
            '<div style="margin-top:0.4rem;color:var(--warn-ink);font-weight:700">' +
              "⚠ 当前关联的启动周存在忙碌档期冲突：" +
              '<button type="button" class="btn btn-primary btn-sm" style="margin-left:0.4rem" data-resolve-week="' +
              escapeHtml(cands[0].week) +
              '" data-sync-attached="true">一键顺延至 ' +
              escapeHtml(cands[0].label) +
              " 并同步表单</button></div>"
          );
        }
      }
    }
    body.innerHTML = parts.join("");
  }

  function applyWorkbenchToContact() {
    ensureComparedProjectsLoaded().then(function () {
      state.attachedPlanSnapshot = {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      };
      state.attachedComparedIds = state.comparedIds.slice();

      mergeSummaryIntoMessageNonDestructive(state.attachedPlanSnapshot, state.attachedComparedIds);
      renderAttachedContext();
      savePersistedState();

      if (state.compareModalOpen) {
        closeCompareModal();
      }
      if (state.view === "detail") {
        returnToListFromDetail({ skipUrlSync: false });
      }

      var contactEl = $("contact-anchor");
      if (contactEl) {
        contactEl.scrollIntoView({ behavior: "smooth", block: "start" });
      }
      showToast("已将对比方案与排期摘要合并带入咨询单（原有留言已保留）");
    });
  }

  // ---------------- 咨询表单即时校验、防连点锁、503 恢复与复制 ----------------
  function validateSingleField(field) {
    var nameVal = ($("contact-name").value || "").trim();
    var emailVal = ($("contact-email").value || "").trim();
    var msgVal = ($("contact-message").value || "").trim();

    if (field === "name") {
      if (!nameVal || nameVal.length > 60) {
        return "请填写有效的姓名或团队称呼（1～60 字）。";
      }
      return "";
    }
    if (field === "email") {
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(emailVal)) {
        return "请填写格式正确的回复邮箱（如 name@company.com）。";
      }
      return "";
    }
    if (field === "message") {
      if (msgVal.length < 10 || msgVal.length > 500) {
        return "合作留言需在 10～500 字之间（当前有效字数 " + msgVal.length + " 字）。";
      }
      return "";
    }
    return "";
  }

  function setFieldErrorUI(field, errMsg) {
    state.fieldErrors[field] = errMsg || "";
    var inputMap = {
      name: $("contact-name"),
      email: $("contact-email"),
      message: $("contact-message")
    };
    var hintMap = {
      name: $("hint-name"),
      email: $("hint-email"),
      message: $("hint-message")
    };
    var el = inputMap[field];
    var hint = hintMap[field];
    if (el) {
      if (errMsg) el.setAttribute("aria-invalid", "true");
      else el.removeAttribute("aria-invalid");
    }
    if (hint) {
      hint.textContent = errMsg || "";
    }
  }

  function showBannerError(msgHtml, source) {
    var banner = $("contact-error");
    if (!banner) return;
    state.bannerErrorSource = source || "server";
    banner.innerHTML = msgHtml;
    banner.hidden = false;
  }

  function clearBannerError() {
    var banner = $("contact-error");
    state.bannerErrorSource = "";
    if (banner) {
      banner.innerHTML = "";
      banner.hidden = true;
    }
  }

  function handleLiveFieldValidation(field) {
    var hadFieldErr = Boolean(state.fieldErrors[field]);
    var currentErr = validateSingleField(field);
    if (!currentErr) {
      if (hadFieldErr) {
        setFieldErrorUI(field, "");
      }
      if (state.bannerErrorSource === field) {
        // 检查是否还有其他字段处于报错态
        var remainingField = ["name", "email", "message"].find(function (f) {
          return Boolean(state.fieldErrors[f]);
        });
        if (remainingField) {
          showBannerError(escapeHtml(state.fieldErrors[remainingField]), remainingField);
        } else {
          clearBannerError();
        }
      }
    } else if (hadFieldErr) {
      setFieldErrorUI(field, currentErr);
      if (state.bannerErrorSource === field) {
        showBannerError(escapeHtml(currentErr), field);
      }
    }
  }

  function updateMessageCounter() {
    var msgEl = $("contact-message");
    var counterEl = $("message-counter");
    if (!msgEl || !counterEl) return;
    var len = (msgEl.value || "").trim().length;
    counterEl.textContent = len + " / 500 字";
  }

  function handleInquirySubmit(e) {
    if (e) e.preventDefault();
    if (state.isSubmitting) return;

    var fields = ["name", "email", "message"];
    var firstInvalid = null;
    fields.forEach(function (f) {
      var err = validateSingleField(f);
      setFieldErrorUI(f, err);
      if (err && !firstInvalid) firstInvalid = { field: f, message: err };
    });

    if (firstInvalid) {
      showBannerError(escapeHtml(firstInvalid.message), firstInvalid.field);
      var focusMap = {
        name: $("contact-name"),
        email: $("contact-email"),
        message: $("contact-message")
      };
      if (focusMap[firstInvalid.field]) {
        focusMap[firstInvalid.field].focus();
      }
      return;
    }

    state.isSubmitting = true;
    var submitBtn = $("contact-submit");
    submitBtn.disabled = true;
    submitBtn.setAttribute("aria-busy", "true");
    submitBtn.textContent = "正在提交咨询单…";

    var payload = {
      name: $("contact-name").value.trim(),
      email: $("contact-email").value.trim(),
      message: $("contact-message").value.trim(),
      comparedProjectIds:
        state.attachedComparedIds.length > 0 ? state.attachedComparedIds.slice() : state.comparedIds.slice()
    };
    if (state.attachedPlanSnapshot) {
      payload.planSnapshot = {
        modeId: state.attachedPlanSnapshot.modeId,
        addonIds: state.attachedPlanSnapshot.addonIds.slice(),
        scaleId: state.attachedPlanSnapshot.scaleId,
        startWeek: state.attachedPlanSnapshot.startWeek
      };
    }

    api
      .submitInquiry(payload)
      .then(function (res) {
        // 成功后立即彻底清除旧错误横幅与各字段报错态
        clearBannerError();
        fields.forEach(function (f) { setFieldErrorUI(f, ""); });

        state.lastReceipt = res;
        var receiptCard = $("contact-receipt");
        $("receipt-id-heading").textContent = res.inquiryId;
        $("receipt-meta").textContent =
          "已登记至顾问演示收件箱 " + res.recipientEmail + " · 请复制下方回执摘要留存备查";
        $("receipt-summary").textContent = res.formattedSummary;
        $("copy-feedback").textContent = "";
        $("contact-copy").textContent = "复制回执摘要";
        receiptCard.hidden = false;

        submitBtn.textContent = "再次提交更新咨询";
        $("draft-saved-note").textContent = "咨询单已生成正式回执：" + res.inquiryId;
        showToast("提交成功！回执单号：" + res.inquiryId);
      })
      .catch(function (err) {
        var code = (err && err.code) || "UNKNOWN";
        var msg = (err && err.message) || "提交未成功，请检查后重试。";

        if (code === "VALIDATION_ERROR" && err.field) {
          setFieldErrorUI(err.field, msg);
          showBannerError(escapeHtml(msg), err.field);
        } else if (code === "SCHEDULE_CONFLICT") {
          var totalW = state.planResult ? state.planResult.totalWeeks : 3;
          var curW = state.attachedPlanSnapshot ? state.attachedPlanSnapshot.startWeek : state.plan.startWeek;
          var cands = findFeasibleStartWeeks(totalW, curW);
          var fixBtn = cands[0]
            ? ' <button type="button" class="btn btn-primary btn-sm" style="margin-left:0.5rem" data-resolve-week="' +
              escapeHtml(cands[0].week) +
              '" data-sync-attached="true">一键顺延至 ' +
              escapeHtml(cands[0].label) +
              " 并消解冲突</button>"
            : "";
          showBannerError(escapeHtml(msg) + fixBtn, "schedule");
        } else if (code === "SERVICE_BUSY" || (err && err.retryable)) {
          showBannerError(
            "<span>" +
              escapeHtml(msg) +
              '</span> <button type="button" class="btn btn-primary btn-sm" style="margin-left:0.5rem" id="btn-inline-retry">立即重试提交</button>',
            "server"
          );
          submitBtn.textContent = "重试提交咨询单";
        } else {
          showBannerError(escapeHtml(msg), "server");
          submitBtn.textContent = "提交合作咨询单";
        }
      })
      .finally(function () {
        state.isSubmitting = false;
        submitBtn.disabled = false;
        submitBtn.removeAttribute("aria-busy");
        if (!state.bannerErrorSource && !state.lastReceipt) {
          submitBtn.textContent = "提交合作咨询单";
        }
      });
  }

  function copyReceiptSummary() {
    if (!state.lastReceipt || !state.lastReceipt.formattedSummary) return;
    var text = state.lastReceipt.formattedSummary;
    var copyBtn = $("contact-copy");
    var fbEl = $("copy-feedback");

    // 先提供 100ms 内的瞬时视觉确认，再执行剪贴板写入与离线 file:// 兜底
    copyBtn.textContent = "✓ 已复制回执摘要";
    copyBtn.setAttribute("data-copied", "true");
    if (fbEl) {
      fbEl.textContent = "已将回执单 " + state.lastReceipt.inquiryId + " 完整摘要复制到剪贴板。";
    }

    function fallbackExecCopy(val) {
      try {
        var ta = document.createElement("textarea");
        ta.value = val;
        ta.setAttribute("readonly", "readonly");
        ta.style.position = "fixed";
        ta.style.left = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      } catch (_e) {}
    }

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).catch(function () {
        fallbackExecCopy(text);
      });
    } else {
      fallbackExecCopy(text);
    }
  }

  // ---------------- 事件委托与键盘无障碍焦点闭环 ----------------
  function isEditableElement(el) {
    if (!el || !el.tagName) return false;
    var tag = el.tagName.toUpperCase();
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || Boolean(el.isContentEditable);
  }

  function trapModalTabKey(e) {
    var modal = $("compare-panel");
    if (!modal || !state.compareModalOpen) return;
    var focusables = Array.prototype.slice
      .call(
        modal.querySelectorAll(
          'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
        )
      )
      .filter(function (el) {
        return el.offsetParent !== null;
      });
    if (focusables.length === 0) return;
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

  function toggleFavorite(projectId) {
    var idx = state.favoriteIds.indexOf(projectId);
    if (idx === -1) {
      state.favoriteIds.push(projectId);
      showToast("已加入收藏夹");
    } else {
      state.favoriteIds.splice(idx, 1);
      showToast("已从收藏夹移除");
    }
    savePersistedState();
    renderFilterControls();
    if (state.favoritesOnly) {
      runCatalogQuery();
    } else {
      renderProjectCards();
    }
    if (state.view === "detail" && state.detailData && state.detailData.type === "project") {
      renderProjectDetailActions(state.detailData.item);
    }
  }

  function toggleCompare(projectId) {
    var exists = state.comparedIds.indexOf(projectId) !== -1;
    if (!exists && state.comparedIds.length >= 3) {
      showToast("对比篮最多同时容纳 3 份方案，请先移除一项再添加");
      return;
    }
    commitWorkbenchMutation(function () {
      var idx = state.comparedIds.indexOf(projectId);
      if (idx === -1) state.comparedIds.push(projectId);
      else state.comparedIds.splice(idx, 1);
    });
  }

  function resolveScheduleConflictTo(targetWeek, syncAttached) {
    commitWorkbenchMutation(
      function () {
        state.plan.startWeek = targetWeek;
      },
      "已顺延至空闲启动周：" + targetWeek
    );
    if (syncAttached && state.attachedPlanSnapshot) {
      state.attachedPlanSnapshot.startWeek = targetWeek;
      // 等新排期结果返回后同步更新表单内的摘要文本
      setTimeout(function () {
        mergeSummaryIntoMessageNonDestructive(state.attachedPlanSnapshot, state.attachedComparedIds);
        renderAttachedContext();
        if (state.bannerErrorSource === "schedule") {
          clearBannerError();
        }
      }, 60);
    }
  }

  function resetAllFilters() {
    state.query = "";
    state.category = "all";
    state.favoritesOnly = false;
    renderFilterControls();
    syncUrlHash("replace");
    runCatalogQuery();
  }

  function bindEvents() {
    // 主题切换与撤销重做
    $("btn-theme").addEventListener("click", function () {
      applyTheme(state.theme === "dark" ? "light" : "dark");
      savePersistedState();
    });
    $("btn-undo").addEventListener("click", undoWorkbench);
    $("btn-redo").addEventListener("click", redoWorkbench);

    // 页内分区锚点平滑跳转（不破坏 #!... 路由参数）
    document.addEventListener("click", function (e) {
      var anchor = e.target.closest('a[href^="#"]');
      if (!anchor) return;
      var href = anchor.getAttribute("href");
      if (!href || href.indexOf("#!") === 0) return;
      var targetId = href.slice(1);
      if (!targetId) return;
      e.preventDefault();
      if (state.view === "detail") {
        returnToListFromDetail({ skipUrlSync: false });
      }
      var targetEl = $(targetId);
      if (targetEl) {
        targetEl.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });

    // 搜索框实时输入（立即触发 AbortController 中止在途旧请求）
    $("search-input").addEventListener("input", function (e) {
      state.query = e.target.value || "";
      $("btn-search-clear").hidden = !state.query;
      syncUrlHash("replace");
      runCatalogQuery();
    });

    $("btn-search-clear").addEventListener("click", function () {
      state.query = "";
      $("search-input").value = "";
      $("btn-search-clear").hidden = true;
      $("search-input").focus();
      syncUrlHash("replace");
      runCatalogQuery();
    });

    // 分类、只看收藏、排序、空状态热词与恢复按钮
    $("category-filter").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-category]");
      if (!btn) return;
      var nextCat = btn.getAttribute("data-category");
      if (!nextCat || nextCat === state.category) return;
      state.category = nextCat;
      renderFilterControls();
      syncUrlHash("replace");
      runCatalogQuery();
    });

    $("btn-fav-filter").addEventListener("click", function () {
      state.favoritesOnly = !state.favoritesOnly;
      renderFilterControls();
      syncUrlHash("replace");
      runCatalogQuery();
    });

    $("sort-control").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-sort]");
      if (!btn) return;
      var nextSort = btn.getAttribute("data-sort");
      if (!nextSort || nextSort === state.sortBy) return;
      state.sortBy = nextSort;
      renderFilterControls();
      syncUrlHash("replace");
      runCatalogQuery();
    });

    $("empty-state").addEventListener("click", function (e) {
      var sug = e.target.closest("[data-suggest]");
      if (sug) {
        state.query = sug.getAttribute("data-suggest") || "";
        state.category = "all";
        state.favoritesOnly = false;
        renderFilterControls();
        syncUrlHash("replace");
        runCatalogQuery();
        return;
      }
      if (e.target.closest("#btn-reset-filters")) {
        resetAllFilters();
      }
    });

    // 项目卡片与长文卡片委托点击
    $("project-list").addEventListener("click", function (e) {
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
          originSelector: "[data-testid='project-card'][data-id='" + pid + "'] [data-testid='project-open']",
          focusBack: true
        });
      }
    });

    $("article-list").addEventListener("click", function (e) {
      var openBtn = e.target.closest("[data-testid='article-open']");
      var card = e.target.closest("[data-testid='article-card']");
      if (!openBtn && !card) return;
      var aid = openBtn ? openBtn.getAttribute("data-article-id") : card.getAttribute("data-id");
      if (!aid) return;
      openDetailView("article", aid, {
        originSelector: "[data-testid='article-card'][data-id='" + aid + "'] [data-testid='article-open']",
        focusBack: true
      });
    });

    // 详情视图交互：返回列表、章节目录定位、上下篇切换、项目详情操作
    $("detail-back").addEventListener("click", function () {
      returnToListFromDetail();
    });

    $("toc-list").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-toc-target]");
      if (!btn) return;
      var secId = btn.getAttribute("data-toc-target");
      var heading = $(secId);
      if (heading) {
        heading.scrollIntoView({ behavior: "smooth", block: "start" });
        Array.prototype.forEach.call(document.querySelectorAll("#toc-list .toc-btn"), function (b) {
          b.classList.toggle("is-active", b === btn);
        });
      }
    });

    $("article-prev").addEventListener("click", function (e) {
      var tid = e.currentTarget.getAttribute("data-target-id");
      if (tid) openDetailView("article", tid, { historyMode: "push" });
    });

    $("article-next").addEventListener("click", function (e) {
      var tid = e.currentTarget.getAttribute("data-target-id");
      if (tid) openDetailView("article", tid, { historyMode: "push" });
    });

    $("detail-project-actions").addEventListener("click", function (e) {
      var fav = e.target.closest("[data-detail-fav]");
      if (fav) {
        toggleFavorite(fav.getAttribute("data-detail-fav"));
        return;
      }
      var cmp = e.target.closest("[data-detail-cmp]");
      if (cmp) {
        toggleCompare(cmp.getAttribute("data-detail-cmp"));
        return;
      }
      if (e.target.closest("#btn-detail-jump-est")) {
        returnToListFromDetail();
        var est = $("estimator-anchor");
        if (est) est.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });

    // 对比栏与对比弹窗交互
    $("compare-open").addEventListener("click", function (e) {
      openCompareModal(e.currentTarget);
    });
    $("compare-clear").addEventListener("click", function () {
      commitWorkbenchMutation(function () {
        state.comparedIds = [];
      }, "已清空对比篮");
    });
    $("compare-close").addEventListener("click", closeCompareModal);
    $("btn-compare-to-contact").addEventListener("click", applyWorkbenchToContact);
    $("compare-backdrop").addEventListener("click", function (e) {
      if (e.target === $("compare-backdrop")) {
        closeCompareModal();
        return;
      }
      var rmBtn = e.target.closest("[data-remove-compare]");
      if (rmBtn) {
        toggleCompare(rmBtn.getAttribute("data-remove-compare"));
      }
    });

    // 排期规划台交互
    $("est-modes").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-mode-id]");
      if (!btn) return;
      var id = btn.getAttribute("data-mode-id");
      commitWorkbenchMutation(function () {
        state.plan.modeId = id;
      });
    });

    $("est-addons").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-addon-id]");
      if (!btn) return;
      var id = btn.getAttribute("data-addon-id");
      commitWorkbenchMutation(function () {
        var idx = state.plan.addonIds.indexOf(id);
        if (idx === -1) state.plan.addonIds.push(id);
        else state.plan.addonIds.splice(idx, 1);
      });
    });

    $("est-scale").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-scale-id]");
      if (!btn) return;
      var id = btn.getAttribute("data-scale-id");
      commitWorkbenchMutation(function () {
        state.plan.scaleId = id;
      });
    });

    $("est-start-week").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-week]");
      if (!btn) return;
      var wk = btn.getAttribute("data-week");
      commitWorkbenchMutation(function () {
        state.plan.startWeek = wk;
      });
    });

    $("btn-est-reset").addEventListener("click", function () {
      commitWorkbenchMutation(function () {
        state.plan = {
          modeId: state.defaultPlan.modeId,
          addonIds: state.defaultPlan.addonIds.slice(),
          scaleId: state.defaultPlan.scaleId,
          startWeek: state.defaultPlan.startWeek
        };
      }, "已重置为默认测算配置");
    });

    $("btn-apply-contact").addEventListener("click", applyWorkbenchToContact);

    // 全局一键冲突消解委托（覆盖规划台结果区、已关联快照条与表单冲突报错条）
    document.addEventListener("click", function (e) {
      var resolveBtn = e.target.closest("[data-resolve-week]");
      if (resolveBtn) {
        var targetWeek = resolveBtn.getAttribute("data-resolve-week");
        var syncAtt = resolveBtn.getAttribute("data-sync-attached") === "true" || Boolean(state.attachedPlanSnapshot);
        resolveScheduleConflictTo(targetWeek, syncAtt);
        return;
      }
      if (e.target.closest("#btn-inline-retry")) {
        handleInquirySubmit();
      }
    });

    // 咨询表单草稿同步、单字段改对即时消错与提交回执复制
    $("btn-clear-attached").addEventListener("click", function () {
      state.attachedPlanSnapshot = null;
      state.attachedComparedIds = [];
      renderAttachedContext();
      savePersistedState();
      if (state.bannerErrorSource === "schedule") {
        clearBannerError();
      }
    });

    $("contact-name").addEventListener("input", function (e) {
      state.draft.name = e.target.value;
      savePersistedState();
      handleLiveFieldValidation("name");
    });

    $("contact-email").addEventListener("input", function (e) {
      state.draft.email = e.target.value;
      savePersistedState();
      handleLiveFieldValidation("email");
    });

    $("contact-message").addEventListener("input", function (e) {
      state.draft.message = e.target.value;
      updateMessageCounter();
      savePersistedState();
      handleLiveFieldValidation("message");
    });

    $("contact-form").addEventListener("submit", handleInquirySubmit);
    $("contact-copy").addEventListener("click", copyReceiptSummary);

    // 全局键盘快捷键（弹窗焦点闭环、Esc 关闭、非输入态工作台 Undo/Redo）
    document.addEventListener("keydown", function (e) {
      if (state.compareModalOpen) {
        if (e.key === "Escape") {
          e.preventDefault();
          closeCompareModal();
          return;
        }
        if (e.key === "Tab") {
          trapModalTabKey(e);
          return;
        }
      }

      if (e.key === "Escape" && state.view === "detail" && !isEditableElement(e.target)) {
        e.preventDefault();
        returnToListFromDetail();
        return;
      }

      if ((e.ctrlKey || e.metaKey) && !e.altKey && !isEditableElement(e.target)) {
        var lower = (e.key || "").toLowerCase();
        if (lower === "z") {
          e.preventDefault();
          if (e.shiftKey) redoWorkbench();
          else undoWorkbench();
        } else if (lower === "y") {
          e.preventDefault();
          redoWorkbench();
        }
      }
    });

    // 浏览器后退/前进与地址栏 Hash 同步
    function handleRouteChangeFromBrowser(histState) {
      if (suppressHashEvent) return;
      var parsed = parseHashRoute(window.location.hash);
      if (!parsed) {
        if (state.view === "detail") {
          returnToListFromDetail({
            skipUrlSync: true,
            scrollY: histState && typeof histState.savedListScrollY === "number"
              ? histState.savedListScrollY
              : state.savedListScrollY
          });
        }
        return;
      }

      var filtersChanged =
        parsed.query !== state.query ||
        parsed.category !== state.category ||
        parsed.sortBy !== state.sortBy ||
        parsed.favoritesOnly !== state.favoritesOnly;

      state.query = parsed.query;
      state.category = parsed.category;
      state.sortBy = parsed.sortBy;
      state.favoritesOnly = parsed.favoritesOnly;
      if (state.bootstrapped) {
        normalizeStateWithCatalog();
      }
      renderFilterControls();
      if (filtersChanged) {
        runCatalogQuery();
      }

      if (parsed.view === "detail" && parsed.activeDetail) {
        openDetailView(parsed.activeDetail.type, parsed.activeDetail.id, {
          fromPopState: true,
          skipUrlSync: true
        });
      } else if (state.view === "detail") {
        returnToListFromDetail({
          skipUrlSync: true,
          scrollY: histState && typeof histState.savedListScrollY === "number"
            ? histState.savedListScrollY
            : state.savedListScrollY
        });
      }
    }

    window.addEventListener("popstate", function (e) {
      handleRouteChangeFromBrowser(e.state);
    });
    window.addEventListener("hashchange", function () {
      handleRouteChangeFromBrowser(window.history.state);
    });

    window.addEventListener(
      "scroll",
      function () {
        if (state.view !== "detail" || scrollTicking) return;
        scrollTicking = true;
        window.requestAnimationFrame(updateReadingProgressAndSpy);
      },
      { passive: true }
    );
  }

  // ---------------- 应用启动流水线 ----------------
  function restoreDraftInputs() {
    $("contact-name").value = state.draft.name || "";
    $("contact-email").value = state.draft.email || "";
    $("contact-message").value = state.draft.message || "";
    updateMessageCounter();
  }

  function bootstrapApp() {
    if (!api || typeof api.getBootstrap !== "function") {
      $("demo-notice-text").textContent = "错误：未能加载本地模拟服务 mock_backend.js。";
      return;
    }

    loadPersistedState();
    applyTheme(state.theme);

    var initialRoute = parseHashRoute(window.location.hash);
    if (initialRoute) {
      state.query = initialRoute.query;
      state.category = initialRoute.category;
      state.sortBy = initialRoute.sortBy;
      state.favoritesOnly = initialRoute.favoritesOnly;
      state.view = initialRoute.view;
      state.activeDetail = initialRoute.activeDetail;
    }

    restoreDraftInputs();
    bindEvents();

    api
      .getBootstrap()
      .then(function (boot) {
        state.bootstrapped = true;
        state.profile = boot.profile;
        state.categories = boot.categories || [];
        state.sortOptions = boot.sortOptions || [];
        state.defaultPlan = boot.defaultPlan || state.defaultPlan;
        state.plannerCatalog = boot.plannerCatalog || state.plannerCatalog;

        normalizeStateWithCatalog();
        renderProfile();
        renderFilterControls();
        renderUndoRedoButtons();
        renderEstimatorControls();

        // 并行触发首屏目录检索与默认排期测算
        var tasks = [runCatalogQuery(), runEvaluatePlan(), ensureComparedProjectsLoaded()];
        return Promise.all(tasks);
      })
      .then(function () {
        renderCompareBar();
        renderAttachedContext();

        if (state.view === "detail" && state.activeDetail) {
          openDetailView(state.activeDetail.type, state.activeDetail.id, {
            fromPopState: true,
            skipUrlSync: false,
            historyMode: "replace"
          });
        } else {
          syncUrlHash("replace");
        }
      })
      .catch(function (err) {
        $("demo-notice-text").textContent =
          "初始化本地数据失败：" + ((err && err.message) || "未知异常");
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrapApp);
  } else {
    bootstrapApp();
  }
})();

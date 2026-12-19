/* eslint-disable no-var */
/**
 * 林澈顾问主页与选型排期工作台前端应用（app.js）
 * 零外网依赖，纯本地经典脚本运行，完整对接只读 window.LincheMockAPI。
 */
(function initLincheWorkbenchApp() {
  "use strict";

  var STORAGE_KEY = "linche_workbench_state_v1";
  var api = window.LincheMockAPI;

  // --- 全局运行状态 ---
  var state = {
    theme: "light",
    bootstrap: null, // { profile, categories, sortOptions, defaultPlan, plannerCatalog }
    allProjectsById: {}, // 缓存查询到过的项目摘要用于对比栏/卡片渲染

    // 目录检索筛选条件
    query: "",
    category: "all",
    sortBy: "featured",
    favoritesOnly: false,
    favoriteIds: [],

    // 当前列表结果
    projects: [],
    articles: [],

    // 工作台核心状态（纳入撤销/重做历史栈）
    comparedIds: [], // 最多 3 项
    planConfig: {
      modeId: "diag",
      addonIds: [],
      scaleId: "standard",
      startWeek: "2026-W49"
    },

    // 最新排期测算响应
    evaluatedPlan: null,

    // 撤销与重做栈（仅记录工作台操作：对比篮 + 排期配置）
    undoStack: [],
    redoStack: [],

    // 视图与焦点记忆
    activeDetail: null, // null 或 { type: 'article' | 'project', id: string }
    savedBrowseScrollY: 0,
    detailOriginSelector: null,
    compareModalOpen: false,
    compareModalOriginEl: null,

    // 咨询表单草稿与已带入的方案快照
    contactDraft: {
      name: "",
      email: "",
      message: ""
    },
    attachedPlanApplied: false,
    submitInFlight: false,
    lastReceipt: null
  };

  // --- 独立异步通道防竞态控制器与递增序号 ---
  var queryChannel = { seq: 0, ctrl: null };
  var detailChannel = { seq: 0, ctrl: null };
  var planChannel = { seq: 0, ctrl: null };

  var searchDebounceTimer = null;
  var toastTimer = null;

  // --- DOM 辅助函数 ---
  function byId(id) {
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

  function cloneWorkbenchSnapshot() {
    return {
      comparedIds: state.comparedIds.slice(),
      planConfig: {
        modeId: state.planConfig.modeId,
        addonIds: state.planConfig.addonIds.slice(),
        scaleId: state.planConfig.scaleId,
        startWeek: state.planConfig.startWeek
      }
    };
  }

  function isSameSnapshot(a, b) {
    if (!a || !b) return false;
    if (a.comparedIds.join(",") !== b.comparedIds.join(",")) return false;
    var pa = a.planConfig;
    var pb = b.planConfig;
    if (pa.modeId !== pb.modeId || pa.scaleId !== pb.scaleId || pa.startWeek !== pb.startWeek) {
      return false;
    }
    var aa = pa.addonIds.slice().sort().join(",");
    var ab = pb.addonIds.slice().sort().join(",");
    return aa === ab;
  }

  // --- 本地持久化（localStorage 容错封装） ---
  function loadPersistedState() {
    try {
      var raw = window.localStorage.getItem(STORAGE_KEY);
      if (!raw) return;
      var parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object") return;

      if (parsed.theme === "dark" || parsed.theme === "light") {
        state.theme = parsed.theme;
      }
      if (Array.isArray(parsed.favoriteIds)) {
        state.favoriteIds = parsed.favoriteIds.filter(function (x) { return typeof x === "string"; });
      }
      if (Array.isArray(parsed.comparedIds)) {
        state.comparedIds = parsed.comparedIds.filter(function (x) { return typeof x === "string"; }).slice(0, 3);
      }
      if (parsed.planConfig && typeof parsed.planConfig === "object") {
        state.planConfig = {
          modeId: typeof parsed.planConfig.modeId === "string" ? parsed.planConfig.modeId : "diag",
          addonIds: Array.isArray(parsed.planConfig.addonIds) ? parsed.planConfig.addonIds.slice() : [],
          scaleId: typeof parsed.planConfig.scaleId === "string" ? parsed.planConfig.scaleId : "standard",
          startWeek: typeof parsed.planConfig.startWeek === "string" ? parsed.planConfig.startWeek : "2026-W49"
        };
      }
      if (parsed.contactDraft && typeof parsed.contactDraft === "object") {
        state.contactDraft = {
          name: typeof parsed.contactDraft.name === "string" ? parsed.contactDraft.name : "",
          email: typeof parsed.contactDraft.email === "string" ? parsed.contactDraft.email : "",
          message: typeof parsed.contactDraft.message === "string" ? parsed.contactDraft.message : ""
        };
      }
    } catch (_err) {
      // file:// 严格隐私模式下忽略存储异常
    }
  }

  function savePersistedState() {
    try {
      var payload = {
        theme: state.theme,
        favoriteIds: state.favoriteIds,
        comparedIds: state.comparedIds,
        planConfig: state.planConfig,
        contactDraft: state.contactDraft
      };
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(payload));
    } catch (_err) {}
  }

  // --- 主题管理 ---
  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    var btn = byId("btn-theme-toggle");
    if (btn) {
      btn.textContent = state.theme === "dark" ? "浅色模式" : "深色模式";
      btn.setAttribute("aria-pressed", state.theme === "dark" ? "true" : "false");
    }
    savePersistedState();
    if (state.compareModalOpen) {
      renderCompareModalContent();
    }
  }

  // --- Toast 轻提示 ---
  function showToast(msg) {
    var box = byId("toast-box");
    if (!box) return;
    box.textContent = msg;
    box.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      box.hidden = true;
    }, 2400);
  }

  // --- 撤销 / 重做管理 ---
  function pushUndoBeforeMutate() {
    var snap = cloneWorkbenchSnapshot();
    var top = state.undoStack.length > 0 ? state.undoStack[state.undoStack.length - 1] : null;
    if (!top || !isSameSnapshot(top, snap)) {
      state.undoStack.push(snap);
      if (state.undoStack.length > 40) {
        state.undoStack.shift();
      }
    }
    state.redoStack = [];
    syncUndoRedoButtons();
  }

  function syncUndoRedoButtons() {
    var uBtn = byId("btn-undo");
    var rBtn = byId("btn-redo");
    if (uBtn) uBtn.disabled = state.undoStack.length === 0;
    if (rBtn) rBtn.disabled = state.redoStack.length === 0;
  }

  function applyWorkbenchSnapshot(snap) {
    state.comparedIds = snap.comparedIds.slice();
    state.planConfig = {
      modeId: snap.planConfig.modeId,
      addonIds: snap.planConfig.addonIds.slice(),
      scaleId: snap.planConfig.scaleId,
      startWeek: snap.planConfig.startWeek
    };
    savePersistedState();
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
    runSafeEvaluatePlan();
    renderAttachedSnapshotBar();
    syncUndoRedoButtons();
  }

  function performUndo() {
    if (state.undoStack.length === 0) return;
    var current = cloneWorkbenchSnapshot();
    var prev = state.undoStack.pop();
    state.redoStack.push(current);
    applyWorkbenchSnapshot(prev);
    showToast("已撤销上一步工作台操作");
  }

  function performRedo() {
    if (state.redoStack.length === 0) return;
    var current = cloneWorkbenchSnapshot();
    var next = state.redoStack.pop();
    state.undoStack.push(current);
    applyWorkbenchSnapshot(next);
    showToast("已重做工作台操作");
  }

  // --- URL Hash 路由解析与同步（刷新 / 分享 / 后退前进保持一致） ---
  function parseRouteFromUrl() {
    var hash = window.location.hash || "";
    var raw = hash.replace(/^#\/?/, "");
    if (!raw) return null;

    // 兼容 #article/art-gauntlet 或 #type=article&id=art-gauntlet
    if (raw.indexOf("article/") === 0) {
      var aid = decodeURIComponent(raw.slice("article/".length).split("?")[0]);
      if (aid) return { type: "article", id: aid };
    }
    if (raw.indexOf("project/") === 0) {
      var pid = decodeURIComponent(raw.slice("project/".length).split("?")[0]);
      if (pid) return { type: "project", id: pid };
    }
    if (raw.indexOf("type=") !== -1) {
      var sp = new URLSearchParams(raw);
      var t = sp.get("type");
      var id = sp.get("id");
      if ((t === "article" || t === "project") && id) {
        return { type: t, id: id };
      }
    }
    return null;
  }

  function buildRouteHash(type, id) {
    return "#" + type + "/" + encodeURIComponent(id);
  }

  // --- 首屏 Bootstrap 渲染 ---
  function validatePlanConfigWithCatalog() {
    if (!state.bootstrap) return;
    var cat = state.bootstrap.plannerCatalog;
    var def = state.bootstrap.defaultPlan;

    var validMode = cat.modes.some(function (m) { return m.id === state.planConfig.modeId; });
    if (!validMode) state.planConfig.modeId = def.modeId;

    var validAddonSet = {};
    cat.addons.forEach(function (a) { validAddonSet[a.id] = true; });
    state.planConfig.addonIds = state.planConfig.addonIds.filter(function (id) { return Boolean(validAddonSet[id]); });

    var validScale = cat.scales.some(function (s) { return s.id === state.planConfig.scaleId; });
    if (!validScale) state.planConfig.scaleId = def.scaleId;

    var validWeek = cat.calendarWeeks.some(function (w) {
      return w.selectableAsStart && w.week === state.planConfig.startWeek;
    });
    if (!validWeek) state.planConfig.startWeek = def.startWeek;
  }

  function renderHeroAndNotice() {
    if (!state.bootstrap) return;
    var p = state.bootstrap.profile;

    byId("header-studio-name").textContent = p.studio;
    byId("demo-notice-text").textContent = p.demoNotice;
    byId("demo-email-badge").textContent = p.contactEmail + "（" + p.contactEmailNote + "）";

    byId("hero-studio-location").textContent = p.studio + " · " + p.location;
    byId("hero-name-title").textContent = p.name + " · " + p.title;
    byId("hero-tagline").textContent = p.tagline;
    byId("hero-bio").textContent = p.bio;

    byId("side-contact-email").textContent = p.contactEmail;
    byId("side-contact-email-note").textContent = p.contactEmailNote;

    var metricsHtml = (p.metrics || []).map(function (m) {
      return (
        '<div class="metric-tile">' +
          '<div class="metric-label">' + escapeHtml(m.label) + "</div>" +
          '<div class="metric-value">' + escapeHtml(m.value) + "</div>" +
        "</div>"
      );
    }).join("");
    byId("hero-metrics-grid").innerHTML = metricsHtml;
  }

  function renderFilterControls() {
    if (!state.bootstrap) return;
    var catBox = byId("category-filter-box");
    catBox.innerHTML = state.bootstrap.categories.map(function (c) {
      var active = state.category === c.id;
      return (
        '<button type="button" class="pill-btn" data-testid="category-option" ' +
          'data-category="' + escapeHtml(c.id) + '" ' +
          'aria-pressed="' + (active ? "true" : "false") + '" ' +
          'data-active="' + (active ? "true" : "false") + '">' +
          escapeHtml(c.label) +
        "</button>"
      );
    }).join("");

    var sortSel = byId("sort-select");
    sortSel.innerHTML = state.bootstrap.sortOptions.map(function (s) {
      var sel = state.sortBy === s.id ? " selected" : "";
      return '<option value="' + escapeHtml(s.id) + '"' + sel + ">" + escapeHtml(s.label) + "</option>";
    }).join("");

    syncFilterUiState();
  }

  function syncFilterUiState() {
    var catBtns = document.querySelectorAll("[data-testid='category-option']");
    for (var i = 0; i < catBtns.length; i++) {
      var btn = catBtns[i];
      var isAct = btn.getAttribute("data-category") === state.category;
      btn.setAttribute("aria-pressed", isAct ? "true" : "false");
      btn.setAttribute("data-active", isAct ? "true" : "false");
    }

    var favBtn = byId("btn-fav-only");
    if (favBtn) {
      favBtn.setAttribute("aria-pressed", state.favoritesOnly ? "true" : "false");
      favBtn.setAttribute("data-active", state.favoritesOnly ? "true" : "false");
    }
    var favCnt = byId("fav-count-num");
    if (favCnt) favCnt.textContent = String(state.favoriteIds.length);

    var sortSel = byId("sort-select");
    if (sortSel && sortSel.value !== state.sortBy) {
      sortSel.value = state.sortBy;
    }

    var sInput = byId("search-input");
    if (sInput && sInput.value !== state.query) {
      sInput.value = state.query;
    }
    var clrBtn = byId("btn-clear-search");
    if (clrBtn) {
      clrBtn.hidden = !state.query;
    }
  }

  // --- 异步通道 1：目录查询（带 AbortController + 单调递增序号防倒灌 + 保留旧画面不闪烁） ---
  function runSafeCatalogQuery() {
    if (!api) return Promise.resolve();
    if (queryChannel.ctrl) {
      queryChannel.ctrl.abort();
    }
    var ctrl = new AbortController();
    queryChannel.ctrl = ctrl;
    var seq = ++queryChannel.seq;

    var statusEl = byId("catalog-status-text");
    if (statusEl) statusEl.textContent = "检索同步中…";
    byId("project-list-grid").classList.add("is-loading-soft");
    byId("article-list-grid").classList.add("is-loading-soft");

    return api.queryCatalog(
      {
        query: state.query,
        category: state.category,
        sortBy: state.sortBy,
        favoritesOnly: state.favoritesOnly,
        favoriteIds: state.favoriteIds.slice()
      },
      { signal: ctrl.signal }
    ).then(function (res) {
      if (seq !== queryChannel.seq) return;
      state.projects = res.projects || [];
      state.articles = res.articles || [];

      state.projects.forEach(function (p) {
        state.allProjectsById[p.id] = p;
      });

      renderCatalogResults();
      if (statusEl) {
        statusEl.textContent =
          "匹配 " + state.projects.length + " 份项目 · " + state.articles.length + " 篇手记";
      }
    }).catch(function (err) {
      if (err && (err.code === "ABORTED" || err.name === "AbortError")) return;
      if (seq !== queryChannel.seq) return;
      if (statusEl) statusEl.textContent = "检索暂不可用，请稍后重试";
    }).finally(function () {
      if (seq === queryChannel.seq) {
        byId("project-list-grid").classList.remove("is-loading-soft");
        byId("article-list-grid").classList.remove("is-loading-soft");
      }
    });
  }

  function renderCatalogResults() {
    var totalHits = state.projects.length + state.articles.length;
    var emptyBox = byId("empty-state-box");

    // 当只看收藏或特定分类导致项目为 0 且整体无匹配，或者搜索词无任何命中时展现空状态引导
    var showEmpty = totalHits === 0 || (state.favoritesOnly && state.projects.length === 0 && !state.query);
    emptyBox.hidden = !showEmpty;
    if (showEmpty) {
      var emptyTitle = byId("empty-state-title");
      var emptyDesc = byId("empty-state-desc");
      if (state.favoritesOnly && state.favoriteIds.length === 0) {
        emptyTitle.textContent = "尚未收藏任何代表项目";
        emptyDesc.textContent = "您可以在卡片底部点击「收藏」按钮沉淀感兴趣的项目，或点击下方按钮返回全部项目列表。";
      } else if (state.query) {
        emptyTitle.textContent = "未找到包含「" + state.query + "」的项目或长文";
        emptyDesc.textContent = "请检查关键词拼写，尝试点选下方高频技术主题词，或一键清空所有筛选条件：";
      } else {
        emptyTitle.textContent = "当前筛选组合下暂无匹配内容";
        emptyDesc.textContent = "可尝试放宽方向筛选、关闭只看收藏，或一键恢复全部列表。";
      }
    }

    renderProjectCards();
    renderArticleCards();
    renderCompareBar();
  }

  function renderProjectCards() {
    var grid = byId("project-list-grid");
    var badge = byId("project-count-badge");
    if (badge) badge.textContent = "当前展示 " + state.projects.length + " 份方案";

    if (state.projects.length === 0) {
      grid.innerHTML = "";
      return;
    }

    grid.innerHTML = state.projects.map(function (p) {
      var isFav = state.favoriteIds.indexOf(p.id) !== -1;
      var isCmp = state.comparedIds.indexOf(p.id) !== -1;

      var tagsHtml = (p.tags || []).map(function (t) {
        return '<span class="tag-chip">' + escapeHtml(t) + "</span>";
      }).join("");

      var metricsHtml = (p.metricList || []).map(function (m) {
        return (
          '<div class="mini-metric-item">' +
            "<span>" + escapeHtml(m.axis) + "</span>" +
            '<span class="mini-metric-val">' + escapeHtml(m.score) + "</span>" +
          "</div>"
        );
      }).join("");

      return (
        '<article class="project-card" data-testid="project-card" data-id="' + escapeHtml(p.id) + '">' +
          "<div>" +
            '<div class="card-meta-top">' +
              '<span class="cat-tag">' + escapeHtml(p.categoryLabel) + "</span>" +
              '<span class="meta-inline">' + escapeHtml(p.date) + " · 复杂度 " + escapeHtml(p.depthScore) + " · " + escapeHtml(p.durationHint) + "</span>" +
            "</div>" +
            '<h3 class="card-title">' + escapeHtml(p.title) + "</h3>" +
            '<p class="card-summary">' + escapeHtml(p.summary) + "</p>" +
            '<div class="card-scenario"><strong>适用团队：</strong>' + escapeHtml(p.scenario) + "</div>" +
            '<div class="tag-row">' + tagsHtml + "</div>" +
            '<div class="mini-metrics">' + metricsHtml + "</div>" +
          "</div>" +
          '<div class="card-actions">' +
            '<button type="button" class="btn btn-sm btn-soft" data-testid="project-open" data-action="open-project" data-id="' + escapeHtml(p.id) + '">' +
              "查看方案架构详情 →" +
            "</button>" +
            '<div class="card-actions-right">' +
              '<button type="button" class="btn btn-sm toggle-action-btn" data-testid="favorite-btn" ' +
                'data-action="toggle-fav" data-id="' + escapeHtml(p.id) + '" ' +
                'aria-pressed="' + (isFav ? "true" : "false") + '" ' +
                'data-favorited="' + (isFav ? "true" : "false") + '">' +
                (isFav ? "★ 已收藏" : "☆ 收藏") +
              "</button>" +
              '<button type="button" class="btn btn-sm toggle-action-btn" data-testid="compare-toggle" ' +
                'data-action="toggle-compare" data-id="' + escapeHtml(p.id) + '" ' +
                'aria-pressed="' + (isCmp ? "true" : "false") + '" ' +
                'data-compared="' + (isCmp ? "true" : "false") + '">' +
                (isCmp ? "✓ 已在对比篮" : "+ 加入对比") +
              "</button>" +
            "</div>" +
          "</div>" +
        "</article>"
      );
    }).join("");
  }

  function renderArticleCards() {
    var grid = byId("article-list-grid");
    var badge = byId("article-count-badge");
    if (badge) badge.textContent = "共 " + state.articles.length + " 篇技术长文";

    if (state.articles.length === 0) {
      grid.innerHTML = "";
      return;
    }

    grid.innerHTML = state.articles.map(function (a) {
      var tagsHtml = (a.tags || []).map(function (t) {
        return '<span class="tag-chip">' + escapeHtml(t) + "</span>";
      }).join("");

      return (
        '<article class="article-card" data-testid="article-card" data-id="' + escapeHtml(a.id) + '">' +
          "<div>" +
            '<div class="card-meta-top">' +
              '<span class="cat-tag">' + escapeHtml(a.category) + "</span>" +
              '<span class="meta-inline">' + escapeHtml(a.date) + " · 约 " + escapeHtml(a.readingMinutes) + " 分钟阅读 · " + escapeHtml(a.tocCount) + " 节</span>" +
            "</div>" +
            '<h3 class="card-title">' + escapeHtml(a.title) + "</h3>" +
            '<p class="card-summary">' + escapeHtml(a.summary) + "</p>" +
            '<div class="tag-row">' + tagsHtml + "</div>" +
          "</div>" +
          '<div class="card-actions">' +
            '<button type="button" class="btn btn-sm btn-soft" data-testid="article-open" data-action="open-article" data-id="' + escapeHtml(a.id) + '">' +
              "阅读完整复盘手记 →" +
            "</button>" +
          "</div>" +
        "</article>"
      );
    }).join("");
  }

  // --- 收藏与对比篮操作 ---
  function toggleFavorite(projId) {
    var idx = state.favoriteIds.indexOf(projId);
    if (idx === -1) {
      state.favoriteIds.push(projId);
    } else {
      state.favoriteIds.splice(idx, 1);
    }
    savePersistedState();
    syncFilterUiState();
    if (state.favoritesOnly) {
      runSafeCatalogQuery();
    } else {
      renderProjectCards();
    }
  }

  function toggleCompareProject(projId) {
    var idx = state.comparedIds.indexOf(projId);
    if (idx === -1 && state.comparedIds.length >= 3) {
      showToast("对比篮最多同时容纳 3 份方案，请先移除一项再添加");
      return;
    }
    pushUndoBeforeMutate();
    if (idx === -1) {
      state.comparedIds.push(projId);
    } else {
      state.comparedIds.splice(idx, 1);
    }
    savePersistedState();
    renderProjectCards();
    renderCompareBar();
    renderAttachedSnapshotBar();
    if (state.compareModalOpen) {
      if (state.comparedIds.length === 0) {
        closeCompareModal();
      } else {
        renderCompareModalContent();
      }
    }
  }

  function clearAllCompare() {
    if (state.comparedIds.length === 0) return;
    pushUndoBeforeMutate();
    state.comparedIds = [];
    savePersistedState();
    renderProjectCards();
    renderCompareBar();
    renderAttachedSnapshotBar();
    if (state.compareModalOpen) {
      closeCompareModal();
    }
  }

  function renderCompareBar() {
    var bar = byId("compare-bar");
    if (!bar) return;
    if (state.comparedIds.length === 0) {
      bar.hidden = true;
      return;
    }
    bar.hidden = false;
    byId("compare-count-text").textContent = "对比篮 (" + state.comparedIds.length + "/3)";

    var pillsBox = byId("compare-bar-pills");
    pillsBox.innerHTML = state.comparedIds.map(function (pid) {
      var p = state.allProjectsById[pid];
      var title = p ? p.title : pid;
      return (
        '<span class="cmp-mini-pill">' +
          '<span class="cmp-mini-title">' + escapeHtml(title) + "</span>" +
          '<button type="button" class="cmp-mini-remove" data-action="remove-cmp-pill" data-id="' + escapeHtml(pid) + '" aria-label="移除对比项 ' + escapeHtml(title) + '">×</button>' +
        "</span>"
      );
    }).join("");
  }

  // --- 横向对比模态面板与原生 <svg> 雷达图 ---
  function openCompareModal(originEl) {
    if (state.comparedIds.length === 0) return;
    state.compareModalOpen = true;
    state.compareModalOriginEl = originEl || document.activeElement;

    var backdrop = byId("compare-modal-backdrop");
    backdrop.hidden = false;
    renderCompareModalContent();

    var closeBtn = byId("btn-compare-close");
    if (closeBtn) {
      closeBtn.focus({ preventScroll: true });
    }
  }

  function closeCompareModal() {
    if (!state.compareModalOpen) return;
    state.compareModalOpen = false;
    byId("compare-modal-backdrop").hidden = true;

    var origin = state.compareModalOriginEl;
    state.compareModalOriginEl = null;
    if (origin && document.body.contains(origin) && typeof origin.focus === "function") {
      origin.focus({ preventScroll: true });
    }
  }

  function getSeriesColors() {
    var cs = window.getComputedStyle(document.documentElement);
    return [
      cs.getPropertyValue("--chart-c1").trim() || "#1d4ed8",
      cs.getPropertyValue("--chart-c2").trim() || "#047857",
      cs.getPropertyValue("--chart-c3").trim() || "#b45309"
    ];
  }

  function renderCompareModalContent() {
    var items = state.comparedIds
      .map(function (id) { return state.allProjectsById[id]; })
      .filter(Boolean);
    if (items.length === 0) return;

    var colors = getSeriesColors();
    var cs = window.getComputedStyle(document.documentElement);
    var gridColor = cs.getPropertyValue("--chart-grid").trim() || "#cbd5e1";
    var labelColor = cs.getPropertyValue("--text-primary").trim() || "#1e293b";
    var mutedColor = cs.getPropertyValue("--text-muted").trim() || "#64748b";

    var axes = items[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var cx = 170;
    var cy = 150;
    var maxR = 88;
    var levels = [25, 50, 75, 100];

    function polarPoint(axisIdx, valPercent) {
      var angle = -Math.PI / 2 + (axisIdx * 2 * Math.PI) / axes.length;
      var r = (Math.max(0, Math.min(100, valPercent)) / 100) * maxR;
      return {
        x: Number((cx + r * Math.cos(angle)).toFixed(1)),
        y: Number((cy + r * Math.sin(angle)).toFixed(1))
      };
    }

    var svgParts = [];

    // 同心网格多边形
    levels.forEach(function (lv) {
      var pts = axes.map(function (_, idx) {
        var pt = polarPoint(idx, lv);
        return pt.x + "," + pt.y;
      }).join(" ");
      svgParts.push(
        '<polygon points="' + pts + '" fill="none" stroke="' + gridColor + '" stroke-width="1" stroke-dasharray="' + (lv === 100 ? "none" : "3,3") + '" />'
      );
      if (lv === 50 || lv === 100) {
        svgParts.push(
          '<text x="' + (cx + 4) + '" y="' + (cy - (lv / 100) * maxR + 11) + '" fill="' + mutedColor + '" font-size="10">' + lv + "</text>"
        );
      }
    });

    // 轴线与四向不重叠文字标签
    axes.forEach(function (axName, idx) {
      var endPt = polarPoint(idx, 100);
      svgParts.push(
        '<line x1="' + cx + '" y1="' + cy + '" x2="' + endPt.x + '" y2="' + endPt.y + '" stroke="' + gridColor + '" stroke-width="1" />'
      );
      var lblPt = polarPoint(idx, 122);
      var anchor = "middle";
      var dy = "4";
      if (idx === 0) {
        dy = "-4";
      } else if (idx === 1) {
        anchor = "start";
      } else if (idx === 2) {
        dy = "10";
      } else if (idx === 3) {
        anchor = "end";
      }
      svgParts.push(
        '<text x="' + lblPt.x + '" y="' + lblPt.y + '" dy="' + dy + '" text-anchor="' + anchor + '" fill="' + labelColor + '" font-size="11.5" font-weight="600">' +
          escapeHtml(axName) +
        "</text>"
      );
    });

    // 各对比项目的多边形覆盖层与顶点圆点
    items.forEach(function (item, sIdx) {
      var color = colors[sIdx % colors.length];
      var ptsArr = axes.map(function (ax, aIdx) {
        var score = (item.metrics && item.metrics[ax]) || 0;
        return polarPoint(aIdx, score);
      });
      var polyStr = ptsArr.map(function (p) { return p.x + "," + p.y; }).join(" ");
      svgParts.push(
        '<polygon points="' + polyStr + '" fill="' + color + '" fill-opacity="0.16" stroke="' + color + '" stroke-width="2.2" />'
      );
      ptsArr.forEach(function (pt) {
        svgParts.push(
          '<circle cx="' + pt.x + '" cy="' + pt.y + '" r="3.8" fill="' + color + '" />'
        );
      });
    });

    byId("compare-svg-chart").innerHTML = svgParts.join("");

    // 右侧图例与分轴量化条形对比
    var legendHtml =
      '<div class="cmp-legend-row">' +
      items.map(function (it, idx) {
        return (
          '<span class="cmp-series-tag">' +
            '<i class="cmp-dot" style="background:' + colors[idx % colors.length] + ';"></i>' +
            escapeHtml(it.title) +
          "</span>"
        );
      }).join("") +
      "</div>";

    var barsHtml = axes.map(function (ax) {
      var tracks = items.map(function (it, idx) {
        var val = (it.metrics && it.metrics[ax]) || 0;
        var col = colors[idx % colors.length];
        return (
          '<div class="axis-track-line">' +
            '<div class="axis-bar-bg">' +
              '<div class="axis-bar-fill" style="width:' + val + "%; background:" + col + ';"></div>' +
            "</div>" +
            '<span class="axis-score-num">' + val + "</span>" +
          "</div>"
        );
      }).join("");
      return (
        '<div class="axis-bar-group">' +
          '<div class="axis-bar-title">' + escapeHtml(ax) + "</div>" +
          '<div class="axis-tracks">' + tracks + "</div>" +
        "</div>"
      );
    }).join("");

    byId("compare-bars-container").innerHTML = legendHtml + barsHtml;

    // 下方并排对比规格表
    var colHeaders =
      "<tr><th>对比维度</th>" +
      items.map(function (it, idx) {
        return (
          "<th>" +
            '<div style="display:flex; justify-content:space-between; align-items:start; gap:8px;">' +
              '<span><i class="cmp-dot" style="background:' + colors[idx % colors.length] + '; margin-right:6px;"></i>' + escapeHtml(it.title) + "</span>" +
              '<button type="button" class="btn btn-sm btn-ghost" data-action="remove-cmp-pill" data-id="' + escapeHtml(it.id) + '">移除</button>' +
            "</div>" +
          "</th>"
        );
      }).join("") +
      "</tr>";

    function makeRow(label, renderCell) {
      return (
        "<tr>" +
          '<td class="row-label">' + escapeHtml(label) + "</td>" +
          items.map(function (it) { return "<td>" + renderCell(it) + "</td>"; }).join("") +
        "</tr>"
      );
    }

    var rowsHtml = [
      makeRow("业务方向与更新", function (it) {
        return escapeHtml(it.categoryLabel + " · " + it.date);
      }),
      makeRow("参考交付周期", function (it) {
        return "<strong>" + escapeHtml(it.durationHint) + "</strong>（工程复杂度 " + escapeHtml(it.depthScore) + "）";
      }),
      makeRow("适用团队场景", function (it) {
        return escapeHtml(it.scenario);
      }),
      makeRow("核心交付清单", function (it) {
        return (
          '<ul style="margin:0; padding-left:18px;">' +
          (it.deliverables || []).map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; }).join("") +
          "</ul>"
        );
      }),
      makeRow("关键能力指标", function (it) {
        return (it.metricList || []).map(function (m) {
          return escapeHtml(m.axis + " " + m.score);
        }).join(" / ");
      })
    ].join("");

    byId("compare-detail-table").innerHTML = "<thead>" + colHeaders + "</thead><tbody>" + rowsHtml + "</tbody>";
  }

  // --- 异步通道 2：详情阅读视图（长文 / 项目详情 + 浏览器前进后退同步 + 滚动位置与焦点恢复） ---
  function navigateToDetail(type, id, originSelector, pushHistory) {
    if (!state.activeDetail) {
      state.savedBrowseScrollY = window.scrollY || window.pageYOffset || 0;
      if (originSelector) {
        state.detailOriginSelector = originSelector;
      }
    }

    state.activeDetail = { type: type, id: id };
    if (pushHistory !== false) {
      var targetHash = buildRouteHash(type, id);
      if (window.location.hash !== targetHash) {
        window.history.pushState({ detail: state.activeDetail }, "", targetHash);
      }
    }

    loadAndRenderDetail(type, id, true);
  }

  function returnToBrowseList(fromPopState) {
    if (detailChannel.ctrl) {
      detailChannel.ctrl.abort();
    }
    detailChannel.seq += 1;
    state.activeDetail = null;

    byId("detail-view-section").hidden = true;
    byId("browse-main-container").hidden = false;
    byId("reading-progress-track").hidden = true;

    if (!fromPopState && window.location.hash && parseRouteFromUrl() !== null) {
      // 不盲目调用 history.back() 防止新窗口直开详情页时退出站点
      window.history.pushState({ detail: null }, "", window.location.pathname + window.location.search);
    }

    var targetY = state.savedBrowseScrollY || 0;
    var sel = state.detailOriginSelector;
    state.detailOriginSelector = null;

    window.scrollTo(0, targetY);
    if (sel) {
      var originBtn = document.querySelector(sel);
      if (originBtn && typeof originBtn.focus === "function") {
        originBtn.focus({ preventScroll: true });
      }
    }
  }

  function wrapTablesInContainer(htmlStr) {
    return String(htmlStr || "")
      .replace(/<table>/g, '<div class="prose-table-wrap"><table>')
      .replace(/<\/table>/g, "</table></div>");
  }

  function loadAndRenderDetail(type, id, scrollToTop) {
    if (!api) return;
    if (detailChannel.ctrl) {
      detailChannel.ctrl.abort();
    }
    var ctrl = new AbortController();
    detailChannel.ctrl = ctrl;
    var seq = ++detailChannel.seq;

    var detailSec = byId("detail-view-section");
    var browseBox = byId("browse-main-container");
    browseBox.hidden = true;
    detailSec.hidden = false;
    detailSec.classList.add("is-loading-soft");

    if (scrollToTop) {
      window.scrollTo(0, 0);
    }

    api.getDetail({ type: type, id: id }, { signal: ctrl.signal })
      .then(function (res) {
        if (seq !== detailChannel.seq) return;
        detailSec.classList.remove("is-loading-soft");
        if (res.type === "article") {
          renderArticleDetailDom(res.item);
        } else {
          renderProjectDetailDom(res.item);
        }
        updateReadingProgressAndToc();
      })
      .catch(function (err) {
        if (err && (err.code === "ABORTED" || err.name === "AbortError")) return;
        if (seq !== detailChannel.seq) return;
        detailSec.classList.remove("is-loading-soft");
        byId("detail-title-el").textContent = "未能找到对应的内容档案";
        byId("detail-lead-summary").textContent = (err && err.message) || "该链接对应的条目不存在或已归档。";
        byId("detail-body-el").innerHTML =
          '<p>您可以点击左上方「返回列表」继续浏览全部代表项目与技术手记。</p>';
        byId("article-toc-aside").hidden = true;
        byId("article-adj-nav").hidden = true;
      });
  }

  function renderArticleDetailDom(art) {
    byId("reading-progress-track").hidden = false;
    byId("detail-top-meta").textContent =
      art.category + " · 发布于 " + art.date + " · 预计阅读 " + art.readingMinutes + " 分钟";

    byId("detail-tags-row").innerHTML = (art.tags || []).map(function (t) {
      return '<span class="tag-chip">' + escapeHtml(t) + "</span>";
    }).join("");

    byId("detail-title-el").textContent = art.title;
    byId("detail-lead-summary").textContent = art.summary;
    byId("detail-body-el").innerHTML = wrapTablesInContainer(art.bodyHtml);

    // 章节目录
    var tocAside = byId("article-toc-aside");
    var layoutGrid = byId("detail-layout-grid");
    var tocList = byId("article-toc-list");
    var tocItems = art.toc || [];
    if (tocItems.length > 0) {
      tocAside.hidden = false;
      layoutGrid.classList.remove("single-col");
      tocList.innerHTML = tocItems.map(function (sec, idx) {
        return (
          "<li>" +
            '<button type="button" class="toc-link' + (idx === 0 ? " is-active" : "") + '" data-toc-target="' + escapeHtml(sec.id) + '">' +
              escapeHtml(sec.title) +
            "</button>" +
          "</li>"
        );
      }).join("");
    } else {
      tocAside.hidden = true;
      layoutGrid.classList.add("single-col");
      tocList.innerHTML = "";
    }

    // 上下篇切换
    var adjNav = byId("article-adj-nav");
    adjNav.hidden = false;
    var prevBtn = byId("btn-article-prev");
    var nextBtn = byId("btn-article-next");

    if (art.prevArticle) {
      prevBtn.hidden = false;
      prevBtn.setAttribute("data-target-id", art.prevArticle.id);
      byId("prev-article-title").textContent = art.prevArticle.title;
    } else {
      prevBtn.hidden = true;
    }

    if (art.nextArticle) {
      nextBtn.hidden = false;
      nextBtn.setAttribute("data-target-id", art.nextArticle.id);
      byId("next-article-title").textContent = art.nextArticle.title;
    } else {
      nextBtn.hidden = true;
    }
  }

  function renderProjectDetailDom(proj) {
    byId("reading-progress-track").hidden = false;
    byId("detail-top-meta").textContent =
      proj.categoryLabel + " · " + proj.date + " · " + proj.durationHint + " · 工程复杂度 " + proj.depthScore;

    byId("detail-tags-row").innerHTML = (proj.tags || []).map(function (t) {
      return '<span class="tag-chip">' + escapeHtml(t) + "</span>";
    }).join("");

    byId("detail-title-el").textContent = proj.title;
    byId("detail-lead-summary").textContent = proj.summary;

    // 为项目详情也提供章节目录，保持结构清晰统一
    var tocAside = byId("article-toc-aside");
    var layoutGrid = byId("detail-layout-grid");
    tocAside.hidden = false;
    layoutGrid.classList.remove("single-col");
    byId("article-toc-list").innerHTML = [
      { id: "proj-sec-bg", title: "一、适用场景与工程痛点" },
      { id: "proj-sec-deliv", title: "二、核心交付物清单" },
      { id: "proj-sec-arch", title: "三、架构解耦与量化指标" }
    ].map(function (s, i) {
      return (
        "<li>" +
          '<button type="button" class="toc-link' + (i === 0 ? " is-active" : "") + '" data-toc-target="' + s.id + '">' +
            escapeHtml(s.title) +
          "</button>" +
        "</li>"
      );
    }).join("");

    var isCmp = state.comparedIds.indexOf(proj.id) !== -1;
    var bodyParts = [
      '<h2 id="proj-sec-bg">一、适用场景与工程痛点</h2>',
      "<blockquote><strong>典型适用团队：</strong>" + escapeHtml(proj.scenario) + "</blockquote>",
      (proj.detailParagraphs || []).map(function (para) { return "<p>" + escapeHtml(para) + "</p>"; }).join(""),
      '<h2 id="proj-sec-deliv">二、核心交付物清单</h2>',
      "<ul>" + (proj.deliverables || []).map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; }).join("") + "</ul>",
      '<h2 id="proj-sec-arch">三、架构解耦与量化指标</h2>',
      "<p><strong>架构特征说明：</strong>" + escapeHtml(proj.architectureNotes) + "</p>",
      '<div class="prose-table-wrap"><table><thead><tr><th>量化评估维度</th><th>基准得分 (0-100)</th></tr></thead><tbody>' +
        (proj.metricList || []).map(function (m) {
          return "<tr><td>" + escapeHtml(m.axis) + "</td><td><strong>" + escapeHtml(m.score) + "</strong></td></tr>";
        }).join("") +
      "</tbody></table></div>",
      '<div style="margin-top:20px; display:flex; gap:10px; flex-wrap:wrap;">' +
        '<button type="button" class="btn btn-primary" data-action="toggle-compare-from-detail" data-id="' + escapeHtml(proj.id) + '">' +
          (isCmp ? "✓ 已在对比篮（点击移除）" : "+ 将本方案加入横向对比篮") +
        "</button>" +
      "</div>"
    ];

    byId("detail-body-el").innerHTML = bodyParts.join("");
    byId("article-adj-nav").hidden = true;
  }

  function updateReadingProgressAndToc() {
    if (!state.activeDetail) return;
    var detailSec = byId("detail-view-section");
    if (!detailSec || detailSec.hidden) return;

    var rect = detailSec.getBoundingClientRect();
    var winH = window.innerHeight || document.documentElement.clientHeight;
    var totalScrollable = Math.max(1, detailSec.offsetHeight - winH * 0.55);
    var scrolled = Math.max(0, -rect.top);
    var pct = Math.max(0, Math.min(100, (scrolled / totalScrollable) * 100));
    var bar = byId("reading-progress-bar");
    if (bar) bar.style.width = pct.toFixed(1) + "%";

    // 目录高亮跟随当前阅读章节
    var tocBtns = document.querySelectorAll("#article-toc-list .toc-link");
    if (tocBtns.length === 0) return;

    var activeId = tocBtns[0].getAttribute("data-toc-target");
    var threshold = 130;
    for (var i = 0; i < tocBtns.length; i++) {
      var secId = tocBtns[i].getAttribute("data-toc-target");
      var headingEl = byId(secId);
      if (headingEl) {
        var hTop = headingEl.getBoundingClientRect().top;
        if (hTop <= threshold) {
          activeId = secId;
        }
      }
    }

    for (var j = 0; j < tocBtns.length; j++) {
      var b = tocBtns[j];
      if (b.getAttribute("data-toc-target") === activeId) {
        b.classList.add("is-active");
      } else {
        b.classList.remove("is-active");
      }
    }
  }

  // --- 异步通道 3：排期与预算测算台（含 14 周可视化与智能冲突顺延） ---
  function renderEstimatorControls() {
    if (!state.bootstrap) return;
    var cat = state.bootstrap.plannerCatalog;
    var cfg = state.planConfig;

    // 1. 合作模式
    byId("est-modes-box").innerHTML = cat.modes.map(function (m) {
      var active = cfg.modeId === m.id;
      return (
        '<button type="button" class="mode-option-btn" data-testid="est-type" ' +
          'data-mode-id="' + escapeHtml(m.id) + '" ' +
          'role="radio" aria-checked="' + (active ? "true" : "false") + '" ' +
          'aria-pressed="' + (active ? "true" : "false") + '" ' +
          'data-active="' + (active ? "true" : "false") + '">' +
          '<span class="mode-opt-title">' + escapeHtml(m.label) + "</span>" +
          '<span class="mode-opt-meta">基线 ' + m.baseWeeks + " 周 · " + m.baseMinK + "k–" + m.baseMaxK + "k</span>" +
          '<span class="mode-opt-desc">' + escapeHtml(m.description) + "</span>" +
        "</button>"
      );
    }).join("");

    // 2. 附加模块
    byId("est-addons-box").innerHTML = cat.addons.map(function (a) {
      var active = cfg.addonIds.indexOf(a.id) !== -1;
      return (
        '<button type="button" class="addon-btn" data-testid="est-addon" ' +
          'data-addon-id="' + escapeHtml(a.id) + '" ' +
          'aria-pressed="' + (active ? "true" : "false") + '" ' +
          'data-active="' + (active ? "true" : "false") + '">' +
          "<span>" + (active ? "✓ " : "+ ") + escapeHtml(a.label) + "</span>" +
          '<span class="addon-meta">+' + a.addWeeks + "周 / +" + a.addMinK + "–" + a.addMaxK + "k</span>" +
        "</button>"
      );
    }).join("");

    // 3. 规模档位
    byId("est-scales-box").innerHTML = cat.scales.map(function (s) {
      var active = cfg.scaleId === s.id;
      var deltaTxt = s.weekDelta > 0 ? ("+" + s.weekDelta + "周 · ") : "";
      return (
        '<button type="button" class="scale-btn" data-scale-id="' + escapeHtml(s.id) + '" ' +
          'role="radio" aria-checked="' + (active ? "true" : "false") + '" ' +
          'aria-pressed="' + (active ? "true" : "false") + '" ' +
          'data-active="' + (active ? "true" : "false") + '">' +
          escapeHtml(s.label) + " (" + deltaTxt + "×" + s.priceMultiplier + ")" +
        "</button>"
      );
    }).join("");

    // 4. 期望启动周（前 8 周 selectableAsStart === true）
    var selectableWeeks = cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; });
    byId("est-weeks-box").innerHTML = selectableWeeks.map(function (w) {
      var active = cfg.startWeek === w.week;
      return (
        '<button type="button" class="week-opt-btn' + (w.busy ? " is-busy-start" : "") + '" ' +
          'data-week="' + escapeHtml(w.week) + '" ' +
          'role="radio" aria-checked="' + (active ? "true" : "false") + '" ' +
          'aria-pressed="' + (active ? "true" : "false") + '" ' +
          'data-active="' + (active ? "true" : "false") + '" ' +
          'title="' + escapeHtml(w.busy ? w.busyReason : "该周可正常启动") + '">' +
          "<span>" + escapeHtml(w.label) + "</span>" +
          '<span class="week-status-dot">' + (w.busy ? "⚠ 已约满" : "● 可启动") + "</span>" +
        "</button>"
      );
    }).join("");
  }

  function runSafeEvaluatePlan() {
    if (!api) return Promise.resolve();
    if (planChannel.ctrl) {
      planChannel.ctrl.abort();
    }
    var ctrl = new AbortController();
    planChannel.ctrl = ctrl;
    var seq = ++planChannel.seq;

    var statusEl = byId("est-calc-status");
    if (statusEl) statusEl.textContent = "重算排期与预算中…";

    return api.evaluatePlan(
      {
        modeId: state.planConfig.modeId,
        addonIds: state.planConfig.addonIds.slice(),
        scaleId: state.planConfig.scaleId,
        startWeek: state.planConfig.startWeek
      },
      { signal: ctrl.signal }
    ).then(function (planRes) {
      if (seq !== planChannel.seq) return;
      state.evaluatedPlan = planRes;
      renderEvaluatedPlanResult(planRes);
      renderAttachedSnapshotBar();
      if (statusEl) statusEl.textContent = "已同步最新测算";
    }).catch(function (err) {
      if (err && (err.code === "ABORTED" || err.name === "AbortError")) return;
      if (seq !== planChannel.seq) return;
      if (statusEl) statusEl.textContent = "测算异常";
    });
  }

  /**
   * 在 14 周完整日历中寻找能够容纳 totalWeeks 且全程无 busy 周冲突的可选启动周
   */
  function findFeasibleStartWeeks(totalWeeks, currentStartWeek) {
    if (!state.bootstrap) return [];
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks;
    var currentIdx = weeks.findIndex(function (w) { return w.week === currentStartWeek; });
    var candidates = [];

    for (var i = 0; i < weeks.length; i++) {
      var w = weeks[i];
      if (!w.selectableAsStart) continue;
      if (i + totalWeeks > weeks.length) continue;
      var span = weeks.slice(i, i + totalWeeks);
      var anyBusy = span.some(function (sw) { return sw.busy; });
      if (!anyBusy) {
        candidates.push({
          week: w.week,
          label: w.label,
          index: i,
          isForward: i >= currentIdx
        });
      }
    }

    // 优先推荐向后顺延的最近空闲周，其次往前最近空闲周
    candidates.sort(function (a, b) {
      if (a.isForward !== b.isForward) return a.isForward ? -1 : 1;
      return Math.abs(a.index - currentIdx) - Math.abs(b.index - currentIdx);
    });
    return candidates;
  }

  function renderEvaluatedPlanResult(plan) {
    byId("est-total-weeks").textContent = plan.totalWeeks + " 周";
    byId("est-budget-range").textContent = "¥ " + plan.budgetMinK + "k – " + plan.budgetMaxK + "k";
    byId("est-span-summary").textContent =
      "方案组合：" + plan.modeLabel +
      (plan.addonLabels.length > 0 ? " + " + plan.addonLabels.length + " 项叠加模块" : "") +
      "（" + plan.scaleLabel + "）｜周期：" + plan.startWeekLabel + " 至 " + plan.endWeekLabel;

    // 渲染 14 周时间轴格子
    if (state.bootstrap) {
      var calWeeks = state.bootstrap.plannerCatalog.calendarWeeks;
      var startIdx = calWeeks.findIndex(function (w) { return w.week === plan.startWeek; });
      var endIdxExcl = startIdx + plan.totalWeeks;

      byId("calendar-14-strip").innerHTML = calWeeks.map(function (cw, idx) {
        var inSpan = startIdx >= 0 && idx >= startIdx && idx < endIdxExcl;
        var cls = "cal-cell";
        var statusTag = "空闲";
        if (inSpan && cw.busy) {
          cls += " is-conflict";
          statusTag = "撞期冲突";
        } else if (inSpan) {
          cls += " is-in-span";
          statusTag = "排期占用";
        } else if (cw.busy) {
          cls += " is-busy";
          statusTag = "已约满";
        }
        return (
          '<div class="' + cls + '" title="' + escapeHtml(cw.label + "：" + (cw.busy ? cw.busyReason : statusTag)) + '">' +
            "<div>" + escapeHtml(cw.label) + "</div>" +
            '<div style="opacity:0.85;">' + statusTag + "</div>" +
          "</div>"
        );
      }).join("");
    }

    // 冲突提示与一键顺延
    var conflictBox = byId("est-conflict-box");
    var okBox = byId("est-ok-box");
    if (plan.conflict && plan.conflict.hasConflict) {
      okBox.hidden = true;
      conflictBox.hidden = false;
      byId("est-conflict-msg").textContent = "⚠ " + plan.conflict.message;

      var feasible = findFeasibleStartWeeks(plan.totalWeeks, plan.startWeek);
      var actionsBox = byId("est-conflict-actions");
      if (feasible.length > 0) {
        var best = feasible[0];
        var second = feasible.length > 1 ? feasible[1] : null;
        var btnsHtml =
          '<button type="button" class="btn btn-sm btn-primary" data-action="shift-feasible-week" data-week="' + escapeHtml(best.week) + '">' +
            "一键调整至最近连续空闲档期：" + escapeHtml(best.label) + " 启动" +
          "</button>";
        if (second) {
          btnsHtml +=
            '<button type="button" class="btn btn-sm" data-action="shift-feasible-week" data-week="' + escapeHtml(second.week) + '">' +
              "备选空闲周：" + escapeHtml(second.label) +
            "</button>";
        }
        actionsBox.innerHTML = btnsHtml;
      } else {
        actionsBox.innerHTML =
          '<span>当前周期较长（' + plan.totalWeeks + ' 周），近期连续空闲窗口不足，建议精简叠加模块或点击右上角重置配置。</span>';
      }
    } else {
      conflictBox.hidden = true;
      okBox.hidden = false;
      // 若之前表单上残留了档期冲突报错，排期消解后即时清除该报错提示
      clearScheduleConflictErrorIfResolved();
    }

    // 里程碑渲染
    byId("est-milestones-list").innerHTML = (plan.milestones || []).map(function (ms) {
      return (
        '<li class="milestone-item">' +
          '<div class="milestone-top">' +
            "<span>" + escapeHtml(ms.phase) + "（" + ms.weeks + " 周）</span>" +
            "<span>" + escapeHtml(ms.weekRangeLabel) + "</span>" +
          "</div>" +
          '<div class="milestone-title">' + escapeHtml(ms.title) + "</div>" +
          '<div class="milestone-deliv">交付物：' + escapeHtml(ms.deliverable) + "</div>" +
        "</li>"
      );
    }).join("");
  }

  function mutatePlanConfig(mutatorFn) {
    pushUndoBeforeMutate();
    mutatorFn(state.planConfig);
    savePersistedState();
    renderEstimatorControls();
    runSafeEvaluatePlan();
  }

  function resetPlanToDefault() {
    if (!state.bootstrap) return;
    var def = state.bootstrap.defaultPlan;
    mutatePlanConfig(function (cfg) {
      cfg.modeId = def.modeId;
      cfg.addonIds = def.addonIds.slice();
      cfg.scaleId = def.scaleId;
      cfg.startWeek = def.startWeek;
    });
    showToast("已重置回默认排期测算配置");
  }

  // --- 工作台方案一键非破坏带入合作咨询单 ---
  var SNAPSHOT_BLOCK_START = "【已选工作台方案摘要】";
  var SNAPSHOT_BLOCK_END = "【/方案摘要】";

  function applyWorkbenchToContactForm() {
    var plan = state.evaluatedPlan;
    if (plan && plan.conflict && plan.conflict.hasConflict) {
      var feasible = findFeasibleStartWeeks(plan.totalWeeks, plan.startWeek);
      if (feasible.length > 0) {
        // 自动顺延或显著引导，避免把冲突排期直接塞入提交单导致拦截
        mutatePlanConfig(function (cfg) {
          cfg.startWeek = feasible[0].week;
        });
        showToast("检测到原启动周撞期，已自动帮您顺延至空闲窗口：" + feasible[0].label);
        // 等待同步更新后再写入文案，使用顺延后的周次描述
        setTimeout(function () {
          injectSnapshotIntoMessageNonDestructive();
        }, 210);
        return;
      }
    }
    injectSnapshotIntoMessageNonDestructive();
  }

  function injectSnapshotIntoMessageNonDestructive() {
    state.attachedPlanApplied = true;
    var plan = state.evaluatedPlan;
    var cmpTitles = state.comparedIds.map(function (id) {
      var p = state.allProjectsById[id];
      return p ? p.title : id;
    });

    var summaryParts = [];
    if (cmpTitles.length > 0) {
      summaryParts.push("意向参考方案：" + cmpTitles.join("、"));
    }
    if (plan) {
      var addonPart = plan.addonLabels.length > 0 ? ("（含" + plan.addonLabels.join("、") + "）") : "";
      summaryParts.push(
        "测算排期：" + plan.modeLabel + addonPart + "｜" + plan.scaleLabel +
        "｜期望 " + plan.startWeekLabel + "启动（共" + plan.totalWeeks + "周，预算 " + plan.budgetMinK + "k–" + plan.budgetMaxK + "k）"
      );
    }

    var newBlock = SNAPSHOT_BLOCK_START + "\n" + summaryParts.join("\n") + "\n" + SNAPSHOT_BLOCK_END;

    var msgEl = byId("input-contact-message");
    var existing = msgEl.value || "";

    // 非破坏合并：如果之前已带入过方案摘要块则仅更新该摘要块，完整保留访客手写的前后团队背景文字！
    var sIdx = existing.indexOf(SNAPSHOT_BLOCK_START);
    var eIdx = existing.indexOf(SNAPSHOT_BLOCK_END);
    var merged = "";
    if (sIdx !== -1 && eIdx !== -1 && eIdx > sIdx) {
      var before = existing.slice(0, sIdx).trim();
      var after = existing.slice(eIdx + SNAPSHOT_BLOCK_END.length).trim();
      var userNotes = [before, after].filter(Boolean).join("\n");
      merged = userNotes ? (userNotes + "\n\n" + newBlock) : newBlock;
    } else if (existing.trim().length > 0) {
      merged = existing.trim() + "\n\n" + newBlock;
    } else {
      merged = newBlock + "\n补充团队业务背景：";
    }

    if (merged.length > 500) {
      merged = merged.slice(0, 500);
    }

    msgEl.value = merged;
    state.contactDraft.message = merged;
    savePersistedState();
    updateMessageCharCounter();
    validateSingleContactField("message", true);
    renderAttachedSnapshotBar();

    var contactSec = byId("contact-anchor");
    if (contactSec) {
      contactSec.scrollIntoView({ behavior: "smooth", block: "start" });
    }
    msgEl.focus({ preventScroll: true });
    showToast("已将对比方案与排期测算合并带入咨询留言（保留原有附注）");
  }

  function renderAttachedSnapshotBar() {
    var box = byId("attached-snapshot-bar");
    if (!box) return;
    var hasCmp = state.comparedIds.length > 0;
    var plan = state.evaluatedPlan;
    if (!hasCmp && !state.attachedPlanApplied && !plan) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    var cmpTxt = hasCmp
      ? ("对比篮已选 " + state.comparedIds.length + " 项方案")
      : "未勾选对比项目";
    var planTxt = plan
      ? (plan.modeLabel + " · " + plan.startWeekLabel + "起共 " + plan.totalWeeks + " 周 (" + plan.budgetMinK + "k–" + plan.budgetMaxK + "k)" +
          (plan.conflict && plan.conflict.hasConflict ? " [⚠存在档期冲突]" : " [✓档期空闲]"))
      : "测算加载中";
    box.textContent = "随单附带工作台上下文：" + cmpTxt + " ｜ " + planTxt;
  }

  // --- 合作咨询表单即时校验、防连点锁、503 容错恢复与回执复制 ---
  var activeFieldErrors = {
    name: "",
    email: "",
    message: "",
    banner: "",
    bannerCode: ""
  };

  function updateMessageCharCounter() {
    var msgEl = byId("input-contact-message");
    var counter = byId("msg-char-counter");
    if (!msgEl || !counter) return;
    var len = (msgEl.value || "").trim().length;
    counter.textContent = len + " / 500 字";
  }

  function checkFieldRule(field) {
    if (field === "name") {
      var n = (byId("input-contact-name").value || "").trim();
      if (!n || n.length > 60) return "请填写有效的姓名或团队称呼（1～60 字）。";
      return "";
    }
    if (field === "email") {
      var e = (byId("input-contact-email").value || "").trim();
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(e)) return "请填写格式正确的回复邮箱地址。";
      return "";
    }
    if (field === "message") {
      var m = (byId("input-contact-message").value || "").trim();
      if (m.length < 10 || m.length > 500) {
        return "合作留言需在 10～500 字之间（当前有效字数 " + m.length + " 字）。";
      }
      return "";
    }
    return "";
  }

  function renderContactErrorsDom() {
    var mapping = [
      { key: "name", inputId: "input-contact-name", errId: "err-field-name" },
      { key: "email", inputId: "input-contact-email", errId: "err-field-email" },
      { key: "message", inputId: "input-contact-message", errId: "err-field-message" }
    ];

    mapping.forEach(function (item) {
      var inp = byId(item.inputId);
      var hint = byId(item.errId);
      var msg = activeFieldErrors[item.key];
      if (msg) {
        inp.classList.add("has-error");
        inp.setAttribute("aria-invalid", "true");
        hint.textContent = msg;
        hint.hidden = false;
      } else {
        inp.classList.remove("has-error");
        inp.removeAttribute("aria-invalid");
        hint.textContent = "";
        hint.hidden = true;
      }
    });

    var banner = byId("contact-error-box");
    var combinedMsg =
      activeFieldErrors.banner ||
      activeFieldErrors.name ||
      activeFieldErrors.email ||
      activeFieldErrors.message;

    if (combinedMsg) {
      banner.textContent = combinedMsg;
      banner.hidden = false;
    } else {
      banner.textContent = "";
      banner.hidden = true;
    }
  }

  function validateSingleContactField(field, onlyClearIfValid) {
    var ruleMsg = checkFieldRule(field);
    if (!ruleMsg) {
      if (activeFieldErrors[field]) {
        activeFieldErrors[field] = "";
      }
      // 如果当前处于表单字段校验报错态，重新汇总剩余未修复字段错误；全部修复则立即隐藏顶部错误框
      if (activeFieldErrors.bannerCode && activeFieldErrors.bannerCode.indexOf("VALIDATION_") === 0) {
        var remainingMsg = activeFieldErrors.name || activeFieldErrors.email || activeFieldErrors.message;
        if (!remainingMsg) {
          activeFieldErrors.banner = "";
          activeFieldErrors.bannerCode = "";
        } else {
          activeFieldErrors.banner = remainingMsg;
        }
      }
      renderContactErrorsDom();
      return true;
    } else if (!onlyClearIfValid) {
      activeFieldErrors[field] = ruleMsg;
      renderContactErrorsDom();
      return false;
    }
    return false;
  }

  function clearScheduleConflictErrorIfResolved() {
    if (activeFieldErrors.bannerCode === "SCHEDULE_CONFLICT") {
      activeFieldErrors.banner = "";
      activeFieldErrors.bannerCode = "";
      renderContactErrorsDom();
    }
  }

  function handleContactSubmit(ev) {
    if (ev) ev.preventDefault();
    if (!api || state.submitInFlight) return;

    // 前端预检三个必填字段
    var errName = checkFieldRule("name");
    var errEmail = checkFieldRule("email");
    var errMsg = checkFieldRule("message");

    activeFieldErrors.name = errName;
    activeFieldErrors.email = errEmail;
    activeFieldErrors.message = errMsg;

    if (errName || errEmail || errMsg) {
      var firstField = errName ? "name" : (errEmail ? "email" : "message");
      activeFieldErrors.banner = errName || errEmail || errMsg;
      activeFieldErrors.bannerCode = "VALIDATION_" + firstField;
      renderContactErrorsDom();
      return;
    }

    // 清空旧校验报错，加在途锁防止并发连点
    activeFieldErrors.banner = "";
    activeFieldErrors.bannerCode = "";
    renderContactErrorsDom();

    state.submitInFlight = true;
    var submitBtn = byId("btn-contact-submit");
    var hintEl = byId("submit-status-hint");
    submitBtn.disabled = true;
    submitBtn.textContent = "正在提交咨询单…";
    if (hintEl) hintEl.textContent = "请稍候，正在同步至顾问收件网关…";

    var payload = {
      name: (byId("input-contact-name").value || "").trim(),
      email: (byId("input-contact-email").value || "").trim(),
      message: (byId("input-contact-message").value || "").trim(),
      comparedProjectIds: state.comparedIds.slice(),
      planSnapshot: {
        modeId: state.planConfig.modeId,
        addonIds: state.planConfig.addonIds.slice(),
        scaleId: state.planConfig.scaleId,
        startWeek: state.planConfig.startWeek
      }
    };

    api.submitInquiry(payload)
      .then(function (res) {
        // 提交成功：彻底清除任何残留报错条（如上一次 503 的红色繁忙提示），展示回执单号
        activeFieldErrors.name = "";
        activeFieldErrors.email = "";
        activeFieldErrors.message = "";
        activeFieldErrors.banner = "";
        activeFieldErrors.bannerCode = "";
        renderContactErrorsDom();

        state.lastReceipt = res;
        var receiptBox = byId("contact-receipt-box");
        receiptBox.hidden = false;
        byId("receipt-id-text").textContent = res.inquiryId;
        byId("receipt-summary-pre").textContent = res.formattedSummary;
        byId("copy-feedback-text").textContent = "";

        if (hintEl) hintEl.textContent = "提交成功，已生成回执单 " + res.inquiryId;
        showToast("合作咨询单已提交成功（" + res.inquiryId + "）");
      })
      .catch(function (err) {
        var code = (err && err.code) || "UNKNOWN";
        var msg = (err && err.message) || "提交遇到异常，请稍后重试。";

        if (code === "VALIDATION_ERROR" && err.field) {
          activeFieldErrors[err.field] = msg;
          activeFieldErrors.banner = msg;
          activeFieldErrors.bannerCode = "VALIDATION_" + err.field;
        } else if (code === "SCHEDULE_CONFLICT") {
          activeFieldErrors.banner = msg;
          activeFieldErrors.bannerCode = "SCHEDULE_CONFLICT";
        } else if (code === "SERVICE_BUSY") {
          activeFieldErrors.banner = msg + "（可直接再次点击下方按钮重试提交）";
          activeFieldErrors.bannerCode = "SERVICE_BUSY";
        } else {
          activeFieldErrors.banner = msg;
          activeFieldErrors.bannerCode = code;
        }
        renderContactErrorsDom();
        if (hintEl) {
          hintEl.textContent = err && err.retryable ? "网关瞬时繁忙，表单内容已完整保留，请点击重试" : "";
        }
      })
      .finally(function () {
        // 可靠释放提交按钮锁，绝不清空访客在 503 报错时填好的表单内容
        state.submitInFlight = false;
        submitBtn.disabled = false;
        submitBtn.textContent = state.lastReceipt ? "重新提交咨询单" : "提交合作咨询单";
      });
  }

  function copyReceiptToClipboard() {
    if (!state.lastReceipt) return;
    var text = state.lastReceipt.formattedSummary;
    var copyBtn = byId("btn-copy-receipt");
    var fb = byId("copy-feedback-text");

    function markCopiedSuccess() {
      copyBtn.textContent = "✓ 已复制回执摘要";
      if (fb) fb.textContent = "已复制到剪贴板";
      setTimeout(function () {
        copyBtn.textContent = "一键复制回执摘要留底";
      }, 2200);
    }

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).then(markCopiedSuccess).catch(function () {
        fallbackCopyText(text, markCopiedSuccess);
      });
    } else {
      fallbackCopyText(text, markCopiedSuccess);
    }
  }

  function fallbackCopyText(text, onDone) {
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
    onDone();
  }

  // --- 键盘无障碍：模态框 Tab 焦点闭环、Esc 关闭、工作台 Ctrl+Z/Y（绝不劫持输入框原生撤销） ---
  function isEditableElement(el) {
    if (!el || !el.tagName) return false;
    var tag = el.tagName.toUpperCase();
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
    return Boolean(el.isContentEditable);
  }

  function trapFocusInCompareModal(ev) {
    if (!state.compareModalOpen || ev.key !== "Tab") return;
    var modal = byId("compare-panel");
    if (!modal) return;
    var focusables = modal.querySelectorAll(
      'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    );
    var list = [];
    for (var i = 0; i < focusables.length; i++) {
      if (focusables[i].offsetParent !== null) list.push(focusables[i]);
    }
    if (list.length === 0) return;

    var first = list[0];
    var last = list[list.length - 1];
    if (ev.shiftKey) {
      if (document.activeElement === first || !modal.contains(document.activeElement)) {
        ev.preventDefault();
        last.focus();
      }
    } else {
      if (document.activeElement === last || !modal.contains(document.activeElement)) {
        ev.preventDefault();
        first.focus();
      }
    }
  }

  // --- 事件绑定 ---
  function bindEvents() {
    // 主题切换
    byId("btn-theme-toggle").addEventListener("click", function () {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });

    // 撤销与重做按钮
    byId("btn-undo").addEventListener("click", performUndo);
    byId("btn-redo").addEventListener("click", performRedo);

    // 顶部锚点导航（若当前处于详情阅读态，先切回主浏览页再滚动到目标锚点）
    document.addEventListener("click", function (ev) {
      var navLink = ev.target.closest("[data-nav-scroll]");
      if (navLink) {
        ev.preventDefault();
        var targetId = navLink.getAttribute("data-nav-scroll");
        if (state.activeDetail) {
          returnToBrowseList(false);
        }
        var targetEl = byId(targetId);
        if (targetEl) {
          targetEl.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      }
    });

    // 搜索框输入防抖与清空
    var sInput = byId("search-input");
    sInput.addEventListener("input", function () {
      state.query = sInput.value;
      byId("btn-clear-search").hidden = !state.query;
      if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
      searchDebounceTimer = setTimeout(function () {
        runSafeCatalogQuery();
      }, 90);
    });

    byId("btn-clear-search").addEventListener("click", function () {
      state.query = "";
      sInput.value = "";
      byId("btn-clear-search").hidden = true;
      runSafeCatalogQuery();
      sInput.focus();
    });

    // 分类筛选
    byId("category-filter-box").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-testid='category-option']");
      if (!btn) return;
      var cat = btn.getAttribute("data-category") || "all";
      if (state.category === cat) return;
      state.category = cat;
      syncFilterUiState();
      runSafeCatalogQuery();
    });

    // 只看已收藏开关
    byId("btn-fav-only").addEventListener("click", function () {
      state.favoritesOnly = !state.favoritesOnly;
      syncFilterUiState();
      runSafeCatalogQuery();
    });

    // 排序选择
    byId("sort-select").addEventListener("change", function (ev) {
      state.sortBy = ev.target.value || "featured";
      runSafeCatalogQuery();
    });

    // 空状态建议词与一键恢复
    byId("empty-suggestion-chips").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-suggest-query]");
      if (!btn) return;
      state.query = btn.getAttribute("data-suggest-query") || "";
      state.category = "all";
      state.favoritesOnly = false;
      syncFilterUiState();
      runSafeCatalogQuery();
    });

    byId("btn-empty-reset").addEventListener("click", function () {
      state.query = "";
      state.category = "all";
      state.sortBy = "featured";
      state.favoritesOnly = false;
      syncFilterUiState();
      runSafeCatalogQuery();
    });

    // 项目卡片委托交互
    byId("project-list-grid").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-action]");
      if (!btn) return;
      var act = btn.getAttribute("data-action");
      var pid = btn.getAttribute("data-id");
      if (!pid) return;

      if (act === "toggle-fav") {
        toggleFavorite(pid);
      } else if (act === "toggle-compare") {
        toggleCompareProject(pid);
      } else if (act === "open-project") {
        navigateToDetail(
          "project",
          pid,
          "[data-testid='project-card'][data-id='" + pid + "'] [data-testid='project-open']",
          true
        );
      }
    });

    // 文章卡片委托交互
    byId("article-list-grid").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-action='open-article']");
      if (!btn) return;
      var aid = btn.getAttribute("data-id");
      if (!aid) return;
      navigateToDetail(
        "article",
        aid,
        "[data-testid='article-card'][data-id='" + aid + "'] [data-testid='article-open']",
        true
      );
    });

    // 详情视图交互：返回列表、目录跳转、上下篇连切、项目详情内加入对比
    byId("btn-detail-back").addEventListener("click", function () {
      returnToBrowseList(false);
    });

    byId("article-toc-list").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-toc-target]");
      if (!btn) return;
      var secId = btn.getAttribute("data-toc-target");
      var heading = byId(secId);
      if (heading) {
        heading.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });

    byId("btn-article-prev").addEventListener("click", function (ev) {
      var tid = ev.currentTarget.getAttribute("data-target-id");
      if (tid) navigateToDetail("article", tid, null, true);
    });

    byId("btn-article-next").addEventListener("click", function (ev) {
      var tid = ev.currentTarget.getAttribute("data-target-id");
      if (tid) navigateToDetail("article", tid, null, true);
    });

    byId("detail-body-el").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-action='toggle-compare-from-detail']");
      if (!btn) return;
      var pid = btn.getAttribute("data-id");
      if (!pid) return;
      toggleCompareProject(pid);
      var isCmp = state.comparedIds.indexOf(pid) !== -1;
      btn.textContent = isCmp ? "✓ 已在对比篮（点击移除）" : "+ 将本方案加入横向对比篮";
    });

    // 悬浮对比栏与对比弹窗交互
    byId("btn-compare-open").addEventListener("click", function (ev) {
      openCompareModal(ev.currentTarget);
    });

    byId("btn-compare-clear").addEventListener("click", clearAllCompare);

    byId("compare-bar-pills").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-action='remove-cmp-pill']");
      if (!btn) return;
      var pid = btn.getAttribute("data-id");
      if (pid) toggleCompareProject(pid);
    });

    byId("btn-compare-close").addEventListener("click", closeCompareModal);

    byId("compare-modal-backdrop").addEventListener("click", function (ev) {
      if (ev.target === byId("compare-modal-backdrop")) {
        closeCompareModal();
      }
    });

    byId("compare-detail-table").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-action='remove-cmp-pill']");
      if (!btn) return;
      var pid = btn.getAttribute("data-id");
      if (pid) toggleCompareProject(pid);
    });

    byId("btn-compare-to-contact").addEventListener("click", function () {
      closeCompareModal();
      applyWorkbenchToContactForm();
    });

    // 排期规划台交互
    byId("est-modes-box").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-testid='est-type']");
      if (!btn) return;
      var modeId = btn.getAttribute("data-mode-id");
      if (!modeId || state.planConfig.modeId === modeId) return;
      mutatePlanConfig(function (cfg) { cfg.modeId = modeId; });
    });

    byId("est-addons-box").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-testid='est-addon']");
      if (!btn) return;
      var addonId = btn.getAttribute("data-addon-id");
      if (!addonId) return;
      mutatePlanConfig(function (cfg) {
        var idx = cfg.addonIds.indexOf(addonId);
        if (idx === -1) cfg.addonIds.push(addonId);
        else cfg.addonIds.splice(idx, 1);
      });
    });

    byId("est-scales-box").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-scale-id]");
      if (!btn) return;
      var scaleId = btn.getAttribute("data-scale-id");
      if (!scaleId || state.planConfig.scaleId === scaleId) return;
      mutatePlanConfig(function (cfg) { cfg.scaleId = scaleId; });
    });

    byId("est-weeks-box").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-week]");
      if (!btn) return;
      var week = btn.getAttribute("data-week");
      if (!week || state.planConfig.startWeek === week) return;
      mutatePlanConfig(function (cfg) { cfg.startWeek = week; });
    });

    byId("est-conflict-actions").addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-action='shift-feasible-week']");
      if (!btn) return;
      var week = btn.getAttribute("data-week");
      if (!week) return;
      mutatePlanConfig(function (cfg) { cfg.startWeek = week; });
      showToast("已调整至无冲突空闲启动周");
    });

    byId("btn-est-reset").addEventListener("click", resetPlanToDefault);
    byId("btn-apply-to-contact").addEventListener("click", applyWorkbenchToContactForm);

    // 合作咨询表单输入草稿保存与即时消错
    var nameInp = byId("input-contact-name");
    var emailInp = byId("input-contact-email");
    var msgInp = byId("input-contact-message");

    nameInp.addEventListener("input", function () {
      state.contactDraft.name = nameInp.value;
      savePersistedState();
      validateSingleContactField("name", true);
    });

    emailInp.addEventListener("input", function () {
      state.contactDraft.email = emailInp.value;
      savePersistedState();
      validateSingleContactField("email", true);
    });

    msgInp.addEventListener("input", function () {
      state.contactDraft.message = msgInp.value;
      savePersistedState();
      updateMessageCharCounter();
      validateSingleContactField("message", true);
    });

    byId("contact-form").addEventListener("submit", handleContactSubmit);
    byId("btn-copy-receipt").addEventListener("click", copyReceiptToClipboard);

    // 全局键盘快捷键与模态焦点闭环
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && state.compareModalOpen) {
        ev.preventDefault();
        closeCompareModal();
        return;
      }

      if (state.compareModalOpen && ev.key === "Tab") {
        trapFocusInCompareModal(ev);
        return;
      }

      // 工作台撤销/重做快捷键：当光标位于输入框/文本域内时，绝不劫持浏览器原生文字撤销！
      var isMod = ev.ctrlKey || ev.metaKey;
      if (isMod && !ev.altKey && !isEditableElement(ev.target)) {
        var k = (ev.key || "").toLowerCase();
        if (k === "z" && !ev.shiftKey) {
          if (state.undoStack.length > 0) {
            ev.preventDefault();
            performUndo();
          }
        } else if (k === "y" || (k === "z" && ev.shiftKey)) {
          if (state.redoStack.length > 0) {
            ev.preventDefault();
            performRedo();
          }
        }
      }
    });

    // 浏览器后退 / 前进与 Hash 变化监听
    function syncViewWithCurrentUrl() {
      var route = parseRouteFromUrl();
      if (route) {
        if (!state.activeDetail || state.activeDetail.type !== route.type || state.activeDetail.id !== route.id) {
          state.activeDetail = route;
          loadAndRenderDetail(route.type, route.id, true);
        }
      } else if (state.activeDetail) {
        returnToBrowseList(true);
      }
    }

    window.addEventListener("popstate", syncViewWithCurrentUrl);
    window.addEventListener("hashchange", syncViewWithCurrentUrl);

    // 详情阅读进度与目录滚动同步（被动事件监听，无空转 rAF）
    window.addEventListener("scroll", updateReadingProgressAndToc, { passive: true });
  }

  // --- 启动入口 ---
  function bootstrapApp() {
    loadPersistedState();
    applyTheme(state.theme);

    // 恢复本地未提交的咨询表单草稿
    byId("input-contact-name").value = state.contactDraft.name;
    byId("input-contact-email").value = state.contactDraft.email;
    byId("input-contact-message").value = state.contactDraft.message;
    updateMessageCharCounter();
    syncUndoRedoButtons();

    bindEvents();

    if (!api) {
      byId("demo-notice-text").textContent = "未能加载本地模拟服务 mock_backend.js。";
      return;
    }

    // 检查初始 URL 是否直接分享指向详情页
    var initialRoute = parseRouteFromUrl();

    api.getBootstrap().then(function (bootData) {
      state.bootstrap = bootData;
      validatePlanConfigWithCatalog();
      renderHeroAndNotice();
      renderFilterControls();
      renderEstimatorControls();

      // 并行触发目录加载与默认排期测算
      runSafeCatalogQuery();
      runSafeEvaluatePlan();

      if (initialRoute) {
        state.activeDetail = initialRoute;
        loadAndRenderDetail(initialRoute.type, initialRoute.id, true);
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrapApp);
  } else {
    bootstrapApp();
  }
})();

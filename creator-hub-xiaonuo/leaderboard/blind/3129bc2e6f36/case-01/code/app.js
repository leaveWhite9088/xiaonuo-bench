/* eslint-disable no-var */
/**
 * 林澈 · 个人顾问主页与选型排期工作台 (app.js)
 * 核心架构：
 *  1. 独立通道 AbortController + 单调递增序号锁（query / detail / plan 三通道彻底防乱序倒灌）
 *  2. 显式工作台状态历史栈（对比篮 + 排期配置支持按钮与 Ctrl+Z/Y 撤销重做，绝不劫持输入框原生撤销）
 *  3. 14 周忙闲档期冲突精确计算与一键顺延至最近连续空闲周
 *  4. 非破坏性合并对比方案与排期配置至咨询表单 + 单字段改对即时消错 + 503 瞬时繁忙重试保底
 *  5. 完整 URL hash 路由与滚动位置/焦点锚点回退栈 + 模态弹窗 Tab 焦点闭环
 */
(function initLincheWorkbenchApp() {
  "use strict";

  var STORAGE_KEY = "linche_workbench_state_v1";

  // 全局状态中心
  var state = {
    theme: "light",
    bootstrap: null,
    defaultPlan: {
      modeId: "diag",
      addonIds: [],
      scaleId: "standard",
      startWeek: "2026-W49"
    },
    // 检索与筛选状态
    query: "",
    category: "all",
    sortBy: "featured",
    favoritesOnly: false,
    favoriteIds: [],
    // 工作台受历史栈管理的核心状态（对比篮 + 排期配置）
    comparedIds: [],
    planConfig: {
      modeId: "diag",
      addonIds: [],
      scaleId: "standard",
      startWeek: "2026-W49"
    },
    // 缓存的全量项目字典（用于对比面板与回执标题映射）
    projectById: {},
    currentProjects: [],
    currentArticles: [],
    latestEvaluatedPlan: null,
    // 详情视图状态
    activeDetail: null, // { type: 'project'|'article', id: string, data: object }
    savedListScrollY: 0,
    detailOriginSelector: null,
    // 对比弹窗焦点记忆
    compareOriginEl: null,
    // 工作台历史栈
    undoStack: [],
    redoStack: [],
    // 表单草稿与错误跟踪
    draft: {
      name: "",
      email: "",
      message: ""
    },
    activeErrorField: null, // 'name' | 'email' | 'message' | 'startWeek' | 'general' | null
    isSubmitting: false
  };

  // 三条独立异步通道的 AbortController 与递增序号
  var asyncChannels = {
    query: { seq: 0, ctrl: null },
    detail: { seq: 0, ctrl: null },
    plan: { seq: 0, ctrl: null }
  };

  function cloneVal(val) {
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

  // ============================================================================
  // 1. 本地持久化 (localStorage)
  // ============================================================================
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
        state.comparedIds = parsed.comparedIds
          .filter(function (x) { return typeof x === "string"; })
          .slice(0, 3);
      }
      if (parsed.planConfig && typeof parsed.planConfig === "object") {
        var pc = parsed.planConfig;
        if (typeof pc.modeId === "string") state.planConfig.modeId = pc.modeId;
        if (Array.isArray(pc.addonIds)) state.planConfig.addonIds = pc.addonIds.slice();
        if (typeof pc.scaleId === "string") state.planConfig.scaleId = pc.scaleId;
        if (typeof pc.startWeek === "string") state.planConfig.startWeek = pc.startWeek;
      }
      if (parsed.draft && typeof parsed.draft === "object") {
        if (typeof parsed.draft.name === "string") state.draft.name = parsed.draft.name;
        if (typeof parsed.draft.email === "string") state.draft.email = parsed.draft.email;
        if (typeof parsed.draft.message === "string") state.draft.message = parsed.draft.message;
      }
    } catch (_e) {
      // 忽略隐私模式或解析异常
    }
  }

  function savePersistedState() {
    try {
      var payload = {
        theme: state.theme,
        favoriteIds: state.favoriteIds,
        comparedIds: state.comparedIds,
        planConfig: state.planConfig,
        draft: state.draft
      };
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(payload));
    } catch (_e) {}
  }

  // ============================================================================
  // 2. 主题切换与同步
  // ============================================================================
  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    var labelEl = document.getElementById("theme-toggle-label");
    if (labelEl) {
      labelEl.textContent = state.theme === "dark" ? "浅色模式" : "深色模式";
    }
    var btn = document.getElementById("btn-theme-toggle");
    if (btn) {
      btn.setAttribute("aria-pressed", state.theme === "dark" ? "true" : "false");
    }
    savePersistedState();
    // 若对比面板处于打开状态，重新渲染 SVG 以适配主题色彩
    var backdrop = document.getElementById("compare-modal-backdrop");
    if (backdrop && !backdrop.hidden) {
      renderComparePanelContent();
    }
  }

  // ============================================================================
  // 3. 工作台撤销/重做历史栈 (Undo / Redo)
  // ============================================================================
  function getWorkbenchSnapshot() {
    return {
      comparedIds: state.comparedIds.slice(),
      planConfig: {
        modeId: state.planConfig.modeId,
        addonIds: state.planConfig.addonIds.slice().sort(),
        scaleId: state.planConfig.scaleId,
        startWeek: state.planConfig.startWeek
      }
    };
  }

  function snapshotsEqual(a, b) {
    if (!a || !b) return false;
    return JSON.stringify(a) === JSON.stringify(b);
  }

  function pushWorkbenchHistory(actionLabel) {
    var currentSnap = getWorkbenchSnapshot();
    var top = state.undoStack.length > 0 ? state.undoStack[state.undoStack.length - 1] : null;
    if (top && snapshotsEqual(top.snap, currentSnap)) {
      return;
    }
    state.undoStack.push({
      snap: currentSnap,
      label: actionLabel || "工作台变更"
    });
    if (state.undoStack.length > 40) {
      state.undoStack.shift();
    }
    state.redoStack = [];
    updateHistoryButtonsUI();
  }

  function applyWorkbenchSnapshot(snap, statusNote) {
    state.comparedIds = snap.comparedIds.slice();
    state.planConfig = {
      modeId: snap.planConfig.modeId,
      addonIds: snap.planConfig.addonIds.slice(),
      scaleId: snap.planConfig.scaleId,
      startWeek: snap.planConfig.startWeek
    };
    savePersistedState();
    syncCompareUI();
    syncEstimatorControlsUI();
    runSafeEvaluatePlan();
    updateHistoryButtonsUI(statusNote);
  }

  function performUndo() {
    if (state.undoStack.length === 0) return;
    var currentSnap = getWorkbenchSnapshot();
    var prevEntry = state.undoStack.pop();
    state.redoStack.push({
      snap: currentSnap,
      label: prevEntry.label
    });
    applyWorkbenchSnapshot(prevEntry.snap, "已撤销：" + prevEntry.label);
  }

  function performRedo() {
    if (state.redoStack.length === 0) return;
    var currentSnap = getWorkbenchSnapshot();
    var nextEntry = state.redoStack.pop();
    state.undoStack.push({
      snap: currentSnap,
      label: nextEntry.label
    });
    applyWorkbenchSnapshot(nextEntry.snap, "已重做：" + nextEntry.label);
  }

  function updateHistoryButtonsUI(customText) {
    var undoBtn = document.getElementById("btn-undo");
    var redoBtn = document.getElementById("btn-redo");
    var hintEl = document.getElementById("history-status-label");
    if (undoBtn) undoBtn.disabled = state.undoStack.length === 0;
    if (redoBtn) redoBtn.disabled = state.redoStack.length === 0;
    if (hintEl) {
      if (customText) {
        hintEl.textContent = customText;
      } else if (state.undoStack.length > 0) {
        hintEl.textContent = "可撤销 (" + state.undoStack.length + " 步)";
      } else {
        hintEl.textContent = "工作台就绪";
      }
    }
  }

  // ============================================================================
  // 4. 首屏元数据渲染 (Bootstrap)
  // ============================================================================
  function renderProfileAndBootstrap(data) {
    state.bootstrap = data;
    if (data.defaultPlan) {
      state.defaultPlan = cloneVal(data.defaultPlan);
    }
    var p = data.profile || {};
    var setTxt = function (id, val) {
      var el = document.getElementById(id);
      if (el && val) el.textContent = val;
    };
    setTxt("demo-notice-text", p.demoNotice);
    setTxt("demo-email-val", p.contactEmail);
    setTxt("demo-email-note", p.contactEmailNote);
    setTxt("header-studio-name", p.studio);
    setTxt("header-location", p.location);
    setTxt("hero-role-badge", p.title);
    setTxt("hero-name", p.name);
    setTxt("hero-tagline", p.tagline);
    setTxt("hero-bio", p.bio);

    if (Array.isArray(p.metrics) && p.metrics.length > 0) {
      var metricsContainer = document.getElementById("hero-metrics-list");
      if (metricsContainer) {
        metricsContainer.innerHTML = p.metrics
          .map(function (m) {
            return (
              '<div class="metric-row">' +
              '<span class="metric-label">' + escapeHtml(m.label) + "</span>" +
              '<span class="metric-value">' + escapeHtml(m.value) + "</span>" +
              "</div>"
            );
          })
          .join("");
      }
    }

    // 渲染分类筛选器
    if (Array.isArray(data.categories)) {
      var catEl = document.getElementById("category-filter-el");
      if (catEl) {
        catEl.innerHTML = data.categories
          .map(function (c) {
            var isActive = state.category === c.id;
            return (
              '<button type="button" class="category-pill" data-testid="category-option" ' +
              'data-category="' + escapeHtml(c.id) + '" ' +
              'aria-pressed="' + (isActive ? "true" : "false") + '" ' +
              'data-active="' + (isActive ? "true" : "false") + '">' +
              escapeHtml(c.label) +
              "</button>"
            );
          })
          .join("");
      }
    }

    // 渲染排序下拉项
    if (Array.isArray(data.sortOptions)) {
      var sortEl = document.getElementById("sort-select-el");
      if (sortEl) {
        sortEl.innerHTML = data.sortOptions
          .map(function (s) {
            var sel = state.sortBy === s.id ? " selected" : "";
            return (
              '<option value="' + escapeHtml(s.id) + '" data-sort="' + escapeHtml(s.id) + '"' + sel + ">" +
              escapeHtml(s.label) +
              "</option>"
            );
          })
          .join("");
      }
    }

    // 校验并初始化排期配置合法性
    validatePlanConfigAgainstCatalog(data.plannerCatalog, data.defaultPlan);
    renderEstimatorControls(data.plannerCatalog);
  }

  function validatePlanConfigAgainstCatalog(catalog, defPlan) {
    if (!catalog) return;
    var modes = catalog.modes || [];
    var addons = catalog.addons || [];
    var scales = catalog.scales || [];
    var weeks = catalog.calendarWeeks || [];

    if (!modes.some(function (m) { return m.id === state.planConfig.modeId; })) {
      state.planConfig.modeId = (defPlan && defPlan.modeId) || (modes[0] && modes[0].id) || "diag";
    }
    var validAddonSet = new Set(addons.map(function (a) { return a.id; }));
    state.planConfig.addonIds = (state.planConfig.addonIds || []).filter(function (id) {
      return validAddonSet.has(id);
    });
    if (!scales.some(function (s) { return s.id === state.planConfig.scaleId; })) {
      state.planConfig.scaleId = (defPlan && defPlan.scaleId) || (scales[0] && scales[0].id) || "standard";
    }
    var startableWeeks = weeks.filter(function (w) { return w.selectableAsStart; });
    if (!startableWeeks.some(function (w) { return w.week === state.planConfig.startWeek; })) {
      state.planConfig.startWeek = (defPlan && defPlan.startWeek) || (startableWeeks[0] && startableWeeks[0].week) || "2026-W49";
    }
  }

  // ============================================================================
  // 5. 跨项目与长文检索、分类筛选与排序 (queryCatalog 异步通道)
  // ============================================================================
  function runSafeQueryCatalog() {
    var ch = asyncChannels.query;
    if (ch.ctrl) {
      try {
        ch.ctrl.abort();
      } catch (_e) {}
    }
    var ctrl = new AbortController();
    ch.ctrl = ctrl;
    var mySeq = ++ch.seq;

    var dotEl = document.getElementById("query-status-dot");
    var txtEl = document.getElementById("query-status-text");
    var projListEl = document.getElementById("project-list-el");
    var artListEl = document.getElementById("article-list-el");

    if (dotEl) dotEl.classList.add("is-loading");
    if (txtEl) txtEl.textContent = "正在检索匹配项目与手记...";
    if (projListEl) projListEl.classList.add("is-updating");
    if (artListEl) artListEl.classList.add("is-updating");

    var params = {
      query: state.query,
      category: state.category,
      sortBy: state.sortBy,
      favoritesOnly: state.favoritesOnly,
      favoriteIds: state.favoriteIds.slice()
    };

    return window.LincheMockAPI.queryCatalog(params, { signal: ctrl.signal })
      .then(function (res) {
        if (mySeq !== ch.seq) return;
        if (dotEl) dotEl.classList.remove("is-loading");
        if (projListEl) projListEl.classList.remove("is-updating");
        if (artListEl) artListEl.classList.remove("is-updating");

        var projects = Array.isArray(res.projects) ? res.projects : [];
        var articles = Array.isArray(res.articles) ? res.articles : [];

        projects.forEach(function (p) {
          state.projectById[p.id] = p;
        });

        state.currentProjects = projects;
        state.currentArticles = articles;

        renderCatalogResults(projects, articles);
        syncCompareUI();
      })
      .catch(function (err) {
        if (err && (err.code === "ABORTED" || err.name === "AbortError")) {
          return;
        }
        if (mySeq !== ch.seq) return;
        if (dotEl) dotEl.classList.remove("is-loading");
        if (projListEl) projListEl.classList.remove("is-updating");
        if (artListEl) artListEl.classList.remove("is-updating");
        if (txtEl) txtEl.textContent = "检索服务暂时异常，请重试";
      });
  }

  function renderCatalogResults(projects, articles) {
    var projListEl = document.getElementById("project-list-el");
    var artListEl = document.getElementById("article-list-el");
    var projCountEl = document.getElementById("project-count-badge");
    var artCountEl = document.getElementById("article-count-badge");
    var emptyEl = document.getElementById("empty-state-el");
    var projSection = document.getElementById("projects-section-block");
    var artSection = document.getElementById("articles-section-block");
    var statusTxtEl = document.getElementById("query-status-text");

    if (projCountEl) projCountEl.textContent = projects.length + " 份方案";
    if (artCountEl) artCountEl.textContent = articles.length + " 篇长文";

    var totalHits = projects.length + articles.length;
    if (statusTxtEl) {
      if (state.query || state.category !== "all" || state.favoritesOnly) {
        statusTxtEl.textContent =
          "筛选命中：" + projects.length + " 份项目方案 / " + articles.length + " 篇实测手记";
      } else {
        statusTxtEl.textContent = "已同步全部 " + projects.length + " 份代表方案与 " + articles.length + " 篇手记";
      }
    }

    // 空状态展示与恢复引导：当项目结果为空，或总命中为空时展示空状态
    var showEmpty = projects.length === 0 || totalHits === 0;
    if (emptyEl) {
      emptyEl.hidden = !showEmpty;
      if (showEmpty) {
        var headingEl = document.getElementById("empty-state-heading");
        var reasonEl = document.getElementById("empty-state-reason");
        if (headingEl) {
          headingEl.textContent =
            totalHits === 0
              ? "未找到匹配「" + (state.query || "当前筛选") + "」的项目或技术长文"
              : "当前筛选条件下暂无匹配的代表项目方案";
        }
        if (reasonEl) {
          reasonEl.textContent = state.favoritesOnly
            ? "您开启了「只看已收藏」过滤，但尚未收藏匹配此条件的项目。可点击下方按钮一键恢复全量列表："
            : "请尝试精简搜索关键词、切换业务方向，或直接点选下方推荐技术词快速探索：";
        }
      }
    }

    if (projSection) projSection.hidden = projects.length === 0 && totalHits === 0;
    if (artSection) artSection.hidden = articles.length === 0 && totalHits === 0;

    if (projListEl) {
      projListEl.innerHTML = projects
        .map(function (p) {
          var isFav = state.favoriteIds.indexOf(p.id) !== -1;
          var isCmp = state.comparedIds.indexOf(p.id) !== -1;
          var metricsHtml = (p.metricList || [])
            .map(function (m) {
              return (
                '<div class="mini-metric-item">' +
                '<span class="mini-metric-name">' + escapeHtml(m.axis) + "</span>" +
                '<span class="mini-metric-val mono">' + escapeHtml(m.score) + "</span>" +
                "</div>"
              );
            })
            .join("");

          var tagsHtml = (p.tags || [])
            .map(function (t) {
              return '<span class="tag-chip">' + escapeHtml(t) + "</span>";
            })
            .join("");

          return (
            '<article class="project-card' + (isCmp ? " is-compared" : "") + '" data-testid="project-card" data-id="' + escapeHtml(p.id) + '">' +
            "<div>" +
            '<div class="card-meta-top">' +
            '<span class="cat-badge">' + escapeHtml(p.categoryLabel) + "</span>" +
            '<div class="card-meta-right">' +
            '<span class="depth-pill">复杂度 ' + escapeHtml(p.depthScore) + "</span>" +
            "<span>" + escapeHtml(p.durationHint) + "</span>" +
            '<span class="mono">' + escapeHtml(p.date) + "</span>" +
            "</div>" +
            "</div>" +
            '<h3 class="card-title">' + escapeHtml(p.title) + "</h3>" +
            '<p class="card-summary">' + escapeHtml(p.summary) + "</p>" +
            '<div class="card-scenario-box"><strong>适用团队：</strong>' + escapeHtml(p.scenario) + "</div>" +
            '<div class="card-metrics-mini" aria-label="四维工程评分">' + metricsHtml + "</div>" +
            '<div class="tag-row">' + tagsHtml + "</div>" +
            "</div>" +
            '<div class="card-actions-bar">' +
            '<div class="card-actions-left">' +
            '<button type="button" class="action-chip-btn fav-btn" data-testid="favorite-btn" ' +
            'data-action="toggle-fav" data-id="' + escapeHtml(p.id) + '" ' +
            'aria-pressed="' + (isFav ? "true" : "false") + '" ' +
            'data-favorited="' + (isFav ? "true" : "false") + '">' +
            (isFav ? "★ 已收藏" : "☆ 收藏") +
            "</button>" +
            '<button type="button" class="action-chip-btn" data-testid="compare-toggle" ' +
            'data-action="toggle-compare" data-id="' + escapeHtml(p.id) + '" ' +
            'aria-pressed="' + (isCmp ? "true" : "false") + '" ' +
            'data-compared="' + (isCmp ? "true" : "false") + '">' +
            (isCmp ? "✓ 已在对比篮" : "+ 加入对比") +
            "</button>" +
            "</div>" +
            '<button type="button" class="open-detail-btn" data-testid="project-open" ' +
            'data-action="open-project" data-id="' + escapeHtml(p.id) + '">' +
            "查看方案详情 →" +
            "</button>" +
            "</div>" +
            "</article>"
          );
        })
        .join("");
    }

    if (artListEl) {
      artListEl.innerHTML = articles
        .map(function (a) {
          var tagsHtml = (a.tags || [])
            .map(function (t) {
              return '<span class="tag-chip">' + escapeHtml(t) + "</span>";
            })
            .join("");

          return (
            '<article class="article-card" data-testid="article-card" data-id="' + escapeHtml(a.id) + '">' +
            "<div>" +
            '<div class="card-meta-top">' +
            '<span class="cat-badge">' + escapeHtml(a.category) + "</span>" +
            '<div class="card-meta-right">' +
            '<span class="mono">' + escapeHtml(a.date) + "</span>" +
            "<span>约 " + escapeHtml(a.readingMinutes) + " 分钟阅读</span>" +
            "<span>" + escapeHtml(a.tocCount) + " 节章节</span>" +
            "</div>" +
            "</div>" +
            '<h3 class="card-title">' + escapeHtml(a.title) + "</h3>" +
            '<p class="card-summary">' + escapeHtml(a.summary) + "</p>" +
            '<div class="tag-row">' + tagsHtml + "</div>" +
            "</div>" +
            '<div class="article-footer">' +
            '<span style="font-size:0.78rem;color:var(--text-muted);">含实测对照数据表与架构手记</span>' +
            '<button type="button" class="open-detail-btn" data-testid="article-open" ' +
            'data-action="open-article" data-id="' + escapeHtml(a.id) + '">' +
            "阅读全文 →" +
            "</button>" +
            "</div>" +
            "</article>"
          );
        })
        .join("");
    }

    syncFilterControlsUI();
  }

  function syncFilterControlsUI() {
    var searchEl = document.getElementById("search-input-el");
    if (searchEl && searchEl.value !== state.query) {
      searchEl.value = state.query;
    }
    var clearBtn = document.getElementById("btn-search-clear");
    if (clearBtn) {
      clearBtn.hidden = !state.query;
    }

    var catBtns = document.querySelectorAll("[data-testid='category-option']");
    catBtns.forEach(function (btn) {
      var isAct = btn.getAttribute("data-category") === state.category;
      btn.setAttribute("aria-pressed", isAct ? "true" : "false");
      btn.setAttribute("data-active", isAct ? "true" : "false");
    });

    var favBtn = document.getElementById("btn-fav-filter");
    if (favBtn) {
      favBtn.setAttribute("aria-pressed", state.favoritesOnly ? "true" : "false");
      favBtn.setAttribute("data-active", state.favoritesOnly ? "true" : "false");
    }
    var favCountEl = document.getElementById("fav-count-pill");
    if (favCountEl) {
      favCountEl.textContent = "(" + state.favoriteIds.length + ")";
    }

    var sortEl = document.getElementById("sort-select-el");
    if (sortEl && sortEl.value !== state.sortBy) {
      sortEl.value = state.sortBy;
    }
  }

  // ============================================================================
  // 6. 收藏管理与横向对比篮 + 原生 <svg> 四维雷达图
  // ============================================================================
  function toggleFavorite(projectId) {
    var idx = state.favoriteIds.indexOf(projectId);
    if (idx === -1) {
      state.favoriteIds.push(projectId);
    } else {
      state.favoriteIds.splice(idx, 1);
    }
    savePersistedState();
    syncFilterControlsUI();

    if (state.favoritesOnly) {
      runSafeQueryCatalog();
    } else {
      var btns = document.querySelectorAll("[data-testid='favorite-btn'][data-id='" + projectId + "']");
      var isFav = state.favoriteIds.indexOf(projectId) !== -1;
      btns.forEach(function (btn) {
        btn.setAttribute("aria-pressed", isFav ? "true" : "false");
        btn.setAttribute("data-favorited", isFav ? "true" : "false");
        btn.textContent = isFav ? "★ 已收藏" : "☆ 收藏";
      });
    }
  }

  function toggleCompareProject(projectId) {
    var idx = state.comparedIds.indexOf(projectId);
    if (idx !== -1) {
      pushWorkbenchHistory("移除对比方案");
      state.comparedIds.splice(idx, 1);
    } else {
      if (state.comparedIds.length >= 3) {
        pushWorkbenchHistory("替换对比方案");
        state.comparedIds.shift();
      } else {
        pushWorkbenchHistory("加入对比方案");
      }
      state.comparedIds.push(projectId);
    }
    savePersistedState();
    syncCompareUI();
  }

  function clearCompareProjects() {
    if (state.comparedIds.length === 0) return;
    pushWorkbenchHistory("清空对比篮");
    state.comparedIds = [];
    savePersistedState();
    syncCompareUI();
    closeCompareModal();
  }

  function syncCompareUI() {
    // 同步项目卡片上的对比按钮与边框
    var cards = document.querySelectorAll("[data-testid='project-card']");
    cards.forEach(function (card) {
      var pid = card.getAttribute("data-id");
      var isCmp = state.comparedIds.indexOf(pid) !== -1;
      card.classList.toggle("is-compared", isCmp);
      var btn = card.querySelector("[data-testid='compare-toggle']");
      if (btn) {
        btn.setAttribute("aria-pressed", isCmp ? "true" : "false");
        btn.setAttribute("data-compared", isCmp ? "true" : "false");
        btn.textContent = isCmp ? "✓ 已在对比篮" : "+ 加入对比";
      }
    });

    // 同步底部对比状态栏
    var barEl = document.getElementById("compare-bar-el");
    var countEl = document.getElementById("compare-bar-count");
    var chipsEl = document.getElementById("compare-bar-chips");

    if (barEl) {
      barEl.hidden = state.comparedIds.length === 0;
    }
    if (countEl) {
      countEl.textContent = "已选对比方案 (" + state.comparedIds.length + "/3)";
    }
    if (chipsEl) {
      chipsEl.innerHTML = state.comparedIds
        .map(function (pid) {
          var proj = state.projectById[pid];
          var title = proj ? proj.title : pid;
          return (
            '<span class="compare-item-chip">' +
            "<span>" + escapeHtml(title) + "</span>" +
            '<button type="button" class="compare-item-remove" data-action="remove-compare" data-id="' +
            escapeHtml(pid) + '" aria-label="移除 ' + escapeHtml(title) + '">×</button>' +
            "</span>"
          );
        })
        .join("");
    }

    // 若对比面板已打开则实时刷新
    var backdrop = document.getElementById("compare-modal-backdrop");
    if (backdrop && !backdrop.hidden) {
      if (state.comparedIds.length === 0) {
        closeCompareModal();
      } else {
        renderComparePanelContent();
      }
    }

    renderContactSnapshotPreview();
  }

  function openCompareModal(triggerEl) {
    if (state.comparedIds.length === 0) return;
    state.compareOriginEl = triggerEl || document.activeElement;
    var backdrop = document.getElementById("compare-modal-backdrop");
    if (backdrop) {
      backdrop.hidden = false;
    }
    renderComparePanelContent();
    var closeBtn = document.getElementById("btn-compare-close");
    if (closeBtn) {
      closeBtn.focus({ preventScroll: true });
    }
  }

  function closeCompareModal() {
    var backdrop = document.getElementById("compare-modal-backdrop");
    if (!backdrop || backdrop.hidden) return;
    backdrop.hidden = true;
    if (state.compareOriginEl && typeof state.compareOriginEl.focus === "function") {
      try {
        state.compareOriginEl.focus({ preventScroll: true });
      } catch (_e) {}
    }
  }

  function renderComparePanelContent() {
    var items = state.comparedIds
      .map(function (id) { return state.projectById[id]; })
      .filter(Boolean);

    var svgEl = document.getElementById("compare-chart-svg");
    var legendEl = document.getElementById("compare-chart-legend");
    var tableEl = document.getElementById("compare-table-el");

    if (!svgEl || !tableEl) return;

    var axes = (items[0] && items[0].radarAxes) || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var isDark = state.theme === "dark";
    var palette = isDark
      ? ["#60a5fa", "#2dd4bf", "#fbbf24"]
      : ["#1d4ed8", "#0f766e", "#b45309"];
    var gridColor = isDark ? "#334155" : "#cbd5e1";
    var labelColor = isDark ? "#e2e8f0" : "#1e293b";

    // 绘制四维雷达图 (ViewBox 360x300, 中心点 180,150, 半径 92)
    var cx = 180;
    var cy = 150;
    var maxR = 90;
    var levels = [0.25, 0.5, 0.75, 1.0];

    var angleFor = function (idx, total) {
      return (Math.PI * 2 * idx) / total - Math.PI / 2;
    };

    var pointFor = function (idx, total, ratio) {
      var ang = angleFor(idx, total);
      var r = maxR * ratio;
      return {
        x: Number((cx + r * Math.cos(ang)).toFixed(1)),
        y: Number((cy + r * Math.sin(ang)).toFixed(1))
      };
    };

    var svgParts = [];

    // 1) 同心刻度多边形网格
    levels.forEach(function (lv) {
      var pts = axes
        .map(function (_ax, idx) {
          var pt = pointFor(idx, axes.length, lv);
          return pt.x + "," + pt.y;
        })
        .join(" ");
      svgParts.push(
        '<polygon points="' + pts + '" fill="none" stroke="' + gridColor + '" stroke-width="1" stroke-dasharray="' +
        (lv < 1 ? "3,3" : "none") + '" />'
      );
    });

    // 2) 轴线与四角无重叠标签
    axes.forEach(function (ax, idx) {
      var endPt = pointFor(idx, axes.length, 1.0);
      svgParts.push(
        '<line x1="' + cx + '" y1="' + cy + '" x2="' + endPt.x + '" y2="' + endPt.y +
        '" stroke="' + gridColor + '" stroke-width="1" />'
      );
      var labelPt = pointFor(idx, axes.length, 1.24);
      var anchor = "middle";
      if (labelPt.x < cx - 20) anchor = "end";
      if (labelPt.x > cx + 20) anchor = "start";
      var dy = "0.35em";
      if (labelPt.y < cy - 50) dy = "0em";
      if (labelPt.y > cy + 50) dy = "0.8em";

      svgParts.push(
        '<text x="' + labelPt.x + '" y="' + labelPt.y + '" text-anchor="' + anchor + '" dy="' + dy +
        '" fill="' + labelColor + '" font-size="11.5" font-weight="700">' +
        escapeHtml(ax) +
        "</text>"
      );
    });

    // 3) 各项目的多边形覆盖区与顶点
    items.forEach(function (proj, pIdx) {
      var color = palette[pIdx % palette.length];
      var polyPoints = axes
        .map(function (ax, idx) {
          var score = (proj.metrics && proj.metrics[ax]) || 50;
          var pt = pointFor(idx, axes.length, Math.max(0.1, Math.min(1, score / 100)));
          return pt.x + "," + pt.y;
        })
        .join(" ");

      svgParts.push(
        '<polygon points="' + polyPoints + '" fill="' + color + '" fill-opacity="0.18" stroke="' +
        color + '" stroke-width="2.4" />'
      );

      axes.forEach(function (ax, idx) {
        var score = (proj.metrics && proj.metrics[ax]) || 50;
        var pt = pointFor(idx, axes.length, Math.max(0.1, Math.min(1, score / 100)));
        svgParts.push(
          '<circle cx="' + pt.x + '" cy="' + pt.y + '" r="4" fill="' + color + '" stroke="#ffffff" stroke-width="1.2" />'
        );
      });
    });

    svgEl.innerHTML = svgParts.join("");

    // 渲染图例
    if (legendEl) {
      legendEl.innerHTML = items
        .map(function (proj, pIdx) {
          var color = palette[pIdx % palette.length];
          return (
            '<div class="chart-legend-row">' +
            '<span class="legend-dot" style="background:' + color + ';"></span>' +
            "<span>" + escapeHtml(proj.title) + "（复杂度 " + escapeHtml(proj.depthScore) + "）</span>" +
            "</div>"
          );
        })
        .join("");
    }

    // 渲染并排差异对比表
    var headerCols = items
      .map(function (proj, pIdx) {
        var color = palette[pIdx % palette.length];
        return (
          '<th style="min-width:190px;border-top:3px solid ' + color + ';">' +
          '<div style="font-size:0.9rem;color:var(--text-primary);margin-bottom:0.25rem;">' + escapeHtml(proj.title) + "</div>" +
          '<span class="cat-badge">' + escapeHtml(proj.categoryLabel) + "</span>" +
          "</th>"
        );
      })
      .join("");

    var buildRow = function (label, cellFn) {
      return (
        "<tr><th>" + escapeHtml(label) + "</th>" +
        items.map(function (p) { return "<td>" + cellFn(p) + "</td>"; }).join("") +
        "</tr>"
      );
    };

    var rowsHtml = [
      buildRow("接入周期与复杂度", function (p) {
        return "<strong>" + escapeHtml(p.durationHint) + "</strong> · 复杂度 " + escapeHtml(p.depthScore) + "/100";
      }),
      buildRow("目标适用场景", function (p) {
        return escapeHtml(p.scenario);
      })
    ];

    axes.forEach(function (ax) {
      rowsHtml.push(
        buildRow(ax, function (p) {
          var sc = (p.metrics && p.metrics[ax]) || 0;
          return '<strong class="mono">' + escapeHtml(sc) + " / 100</strong>";
        })
      );
    });

    rowsHtml.push(
      buildRow("核心工程交付物", function (p) {
        return (
          '<ul style="margin:0;padding-left:1.1rem;">' +
          (p.deliverables || []).map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; }).join("") +
          "</ul>"
        );
      })
    );

    tableEl.innerHTML =
      "<thead><tr><th>对比维度</th>" + headerCols + "</tr></thead>" +
      "<tbody>" + rowsHtml.join("") + "</tbody>";
  }

  // ============================================================================
  // 7. 长文与项目详情沉浸阅读 + Hash 路由 + 滚动与焦点恢复 (getDetail 通道)
  // ============================================================================
  function openDetailView(type, id, options) {
    var opts = options || {};
    var detailSection = document.getElementById("detail-view-section");
    var browseWrapper = document.getElementById("catalog-browse-wrapper");

    // 若当前在列表页，记录触发前滚动高度与触发按钮选择器
    if (!state.activeDetail && !opts.fromPopState) {
      state.savedListScrollY = window.scrollY || window.pageYOffset || 0;
      state.detailOriginSelector =
        type === "article"
          ? "[data-testid='article-card'][data-id='" + id + "'] [data-testid='article-open']"
          : "[data-testid='project-card'][data-id='" + id + "'] [data-testid='project-open']";
    }

    var targetHash = "#" + type + "/" + encodeURIComponent(id);
    if (!opts.skipHashUpdate && window.location.hash !== targetHash) {
      try {
        window.history.pushState({ type: type, id: id }, "", targetHash);
      } catch (_e) {
        window.location.hash = targetHash;
      }
    }

    var ch = asyncChannels.detail;
    if (ch.ctrl) {
      try {
        ch.ctrl.abort();
      } catch (_e) {}
    }
    var ctrl = new AbortController();
    ch.ctrl = ctrl;
    var mySeq = ++ch.seq;

    // 立即切换到详情容器，避免点击后迟钝
    if (detailSection) detailSection.hidden = false;
    if (browseWrapper) browseWrapper.hidden = true;

    var titleEl = document.getElementById("detail-title-el");
    var bodyEl = document.getElementById("detail-body-el");
    if (titleEl && !state.activeDetail) {
      titleEl.textContent = "正在加载详情...";
    }

    return window.LincheMockAPI.getDetail({ type: type, id: id }, { signal: ctrl.signal })
      .then(function (res) {
        if (mySeq !== ch.seq) return;
        state.activeDetail = {
          type: res.type,
          id: res.item.id,
          data: res.item
        };
        renderDetailContent(res.type, res.item);
        if (!opts.preserveScroll) {
          var topAnchor = document.getElementById("detail-view-section");
          if (topAnchor) {
            topAnchor.scrollIntoView({ behavior: "auto", block: "start" });
          }
        }
      })
      .catch(function (err) {
        if (err && (err.code === "ABORTED" || err.name === "AbortError")) {
          return;
        }
        if (mySeq !== ch.seq) return;
        if (titleEl) titleEl.textContent = "无法加载请求的档案内容";
        if (bodyEl) {
          bodyEl.innerHTML =
            "<p>" + escapeHtml((err && err.message) || "找不到指定条目，请返回列表重新选择。") + "</p>";
        }
      });
  }

  function renderDetailContent(type, item) {
    var catBadge = document.getElementById("detail-category-badge");
    var metaInfo = document.getElementById("detail-meta-info");
    var titleEl = document.getElementById("detail-title-el");
    var tagsRow = document.getElementById("detail-tags-row");
    var tocBox = document.getElementById("article-toc-container");
    var tocList = document.getElementById("article-toc-list");
    var layoutGrid = document.getElementById("detail-layout-grid");
    var bodyEl = document.getElementById("detail-body-el");
    var adjNav = document.getElementById("article-adjacent-nav");
    var topActions = document.getElementById("detail-top-actions");

    if (titleEl) titleEl.textContent = item.title;
    if (tagsRow) {
      tagsRow.innerHTML = (item.tags || [])
        .map(function (t) { return '<span class="tag-chip">' + escapeHtml(t) + "</span>"; })
        .join("");
    }

    if (type === "article") {
      if (catBadge) catBadge.textContent = item.category;
      if (metaInfo) {
        metaInfo.textContent = item.date + " · 约 " + item.readingMinutes + " 分钟深度阅读";
      }
      if (topActions) {
        topActions.innerHTML = '<span class="mono">实测复盘手记 · ' + escapeHtml(item.id) + "</span>";
      }

      var tocItems = Array.isArray(item.toc) ? item.toc : [];
      if (tocBox && tocList && layoutGrid) {
        tocBox.hidden = false;
        layoutGrid.classList.add("has-toc");
        tocList.innerHTML = tocItems
          .map(function (sec, idx) {
            return (
              '<li><button type="button" class="toc-item-btn' + (idx === 0 ? " is-active" : "") + '" ' +
              'data-toc-target="' + escapeHtml(sec.id) + '" ' +
              'data-active="' + (idx === 0 ? "true" : "false") + '">' +
              escapeHtml(sec.title) +
              "</button></li>"
            );
          })
          .join("");
      }

      if (bodyEl) {
        // 将正文内的 <table> 包裹在 .table-scroll-wrap 中，彻底防止手机 375px 视口被宽表撑裂
        var safeBody = String(item.bodyHtml || "")
          .replace(/<table>/g, '<div class="table-scroll-wrap"><table>')
          .replace(/<\/table>/g, "</table></div>");
        bodyEl.innerHTML =
          '<p style="font-size:1.04rem;font-weight:600;color:var(--text-primary);">' +
          escapeHtml(item.summary) +
          "</p>" +
          safeBody;
      }

      if (adjNav) {
        adjNav.hidden = false;
        var prevBtn = document.getElementById("btn-article-prev");
        var nextBtn = document.getElementById("btn-article-next");
        var prevTitle = document.getElementById("prev-article-title");
        var nextTitle = document.getElementById("next-article-title");

        if (prevBtn && item.prevArticle) {
          prevBtn.setAttribute("data-target-id", item.prevArticle.id);
          if (prevTitle) prevTitle.textContent = item.prevArticle.title;
        }
        if (nextBtn && item.nextArticle) {
          nextBtn.setAttribute("data-target-id", item.nextArticle.id);
          if (nextTitle) nextTitle.textContent = item.nextArticle.title;
        }
      }
    } else {
      // 项目详情视图
      if (catBadge) catBadge.textContent = item.categoryLabel;
      if (metaInfo) {
        metaInfo.textContent =
          item.date + " · 工程复杂度 " + item.depthScore + " · " + item.durationHint;
      }
      var isCmp = state.comparedIds.indexOf(item.id) !== -1;
      if (topActions) {
        topActions.innerHTML =
          '<button type="button" class="action-chip-btn" data-action="toggle-compare" data-id="' +
          escapeHtml(item.id) + '" aria-pressed="' + (isCmp ? "true" : "false") + '">' +
          (isCmp ? "✓ 已在对比篮" : "+ 加入方案对比") +
          "</button>";
      }

      if (tocBox && layoutGrid && tocList) {
        tocBox.hidden = false;
        layoutGrid.classList.add("has-toc");
        tocList.innerHTML =
          '<li><button type="button" class="toc-item-btn is-active" data-toc-target="proj-sec-bg">一、方案背景与设计剖析</button></li>' +
          '<li><button type="button" class="toc-item-btn" data-toc-target="proj-sec-deliv">二、核心交付物清单</button></li>' +
          '<li><button type="button" class="toc-item-btn" data-toc-target="proj-sec-arch">三、架构解耦与量化指标</button></li>';
      }

      if (bodyEl) {
        var paras = (item.detailParagraphs || [])
          .map(function (p) { return "<p>" + escapeHtml(p) + "</p>"; })
          .join("");
        var delivs = (item.deliverables || [])
          .map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; })
          .join("");
        var metricsRows = (item.metricList || [])
          .map(function (m) {
            return "<tr><td>" + escapeHtml(m.axis) + '</td><td class="mono"><strong>' + escapeHtml(m.score) + " / 100</strong></td></tr>";
          })
          .join("");

        bodyEl.innerHTML =
          '<div class="card-scenario-box" style="font-size:0.95rem;margin-bottom:1.25rem;">' +
          "<strong>目标适用场景：</strong>" + escapeHtml(item.scenario) +
          "</div>" +
          '<h2 id="proj-sec-bg">一、方案背景与设计剖析</h2>' +
          paras +
          '<h2 id="proj-sec-deliv">二、核心交付物清单</h2>' +
          "<ul>" + delivs + "</ul>" +
          '<h2 id="proj-sec-arch">三、架构解耦与量化指标</h2>' +
          "<blockquote>" + escapeHtml(item.architectureNotes) + "</blockquote>" +
          '<div class="table-scroll-wrap"><table><thead><tr><th>量化评估维度</th><th>基准实测得分</th></tr></thead>' +
          "<tbody>" + metricsRows + "</tbody></table></div>";
      }

      if (adjNav) {
        adjNav.hidden = true;
      }
    }

    updateReadingProgressAndToc();
  }

  function closeDetailView(options) {
    var opts = options || {};
    if (asyncChannels.detail.ctrl) {
      try {
        asyncChannels.detail.ctrl.abort();
      } catch (_e) {}
    }
    asyncChannels.detail.seq += 1;
    state.activeDetail = null;

    var detailSection = document.getElementById("detail-view-section");
    var browseWrapper = document.getElementById("catalog-browse-wrapper");
    if (detailSection) detailSection.hidden = true;
    if (browseWrapper) browseWrapper.hidden = false;

    // 显式更新 URL，绝不盲目调用 history.back() 防止新窗口直开卡死
    if (!opts.skipHashUpdate && window.location.hash) {
      try {
        window.history.pushState(null, "", window.location.pathname + window.location.search);
      } catch (_e) {
        window.location.hash = "";
      }
    }

    // 恢复之前的滚动高度与触发按钮焦点
    var targetY = state.savedListScrollY || 0;
    window.scrollTo(0, targetY);
    if (state.detailOriginSelector) {
      var originEl = document.querySelector(state.detailOriginSelector);
      if (originEl && typeof originEl.focus === "function") {
        try {
          originEl.focus({ preventScroll: true });
        } catch (_e) {}
      }
    }
  }

  function updateReadingProgressAndToc() {
    if (!state.activeDetail) return;
    var detailSection = document.getElementById("detail-view-section");
    var bar = document.getElementById("detail-progress-bar");
    if (!detailSection || detailSection.hidden) return;

    var rect = detailSection.getBoundingClientRect();
    var viewH = window.innerHeight || document.documentElement.clientHeight || 800;
    var totalScrollable = Math.max(1, rect.height - viewH * 0.5);
    var scrolled = Math.max(0, -rect.top + 120);
    var pct = Math.max(0, Math.min(100, Math.round((scrolled / totalScrollable) * 100)));
    if (bar) {
      bar.style.width = pct + "%";
    }

    // 目录高亮跟随
    var headings = detailSection.querySelectorAll(".detail-body h2[id]");
    if (headings.length === 0) return;
    var activeId = headings[0].id;
    headings.forEach(function (h) {
      var hRect = h.getBoundingClientRect();
      if (hRect.top <= 160) {
        activeId = h.id;
      }
    });

    var tocBtns = detailSection.querySelectorAll(".toc-item-btn[data-toc-target]");
    tocBtns.forEach(function (btn) {
      var isAct = btn.getAttribute("data-toc-target") === activeId;
      btn.classList.toggle("is-active", isAct);
      btn.setAttribute("data-active", isAct ? "true" : "false");
    });
  }

  // ============================================================================
  // 8. 合作范围、排期与预算测算规划台 + 14 周忙闲冲突一键顺延 (evaluatePlan 通道)
  // ============================================================================
  function renderEstimatorControls(catalog) {
    if (!catalog) return;
    var modesEl = document.getElementById("est-modes-container");
    var addonsEl = document.getElementById("est-addons-container");
    var scaleEl = document.getElementById("est-scale-container");
    var weekSelectEl = document.getElementById("est-start-week-el");

    if (modesEl && Array.isArray(catalog.modes)) {
      modesEl.innerHTML = catalog.modes
        .map(function (m) {
          var isAct = state.planConfig.modeId === m.id;
          return (
            '<button type="button" class="est-mode-card" data-testid="est-type" ' +
            'data-mode-id="' + escapeHtml(m.id) + '" ' +
            'role="radio" aria-checked="' + (isAct ? "true" : "false") + '" ' +
            'aria-pressed="' + (isAct ? "true" : "false") + '" ' +
            'data-active="' + (isAct ? "true" : "false") + '">' +
            '<div class="est-mode-top">' +
            '<span class="est-mode-name">' + escapeHtml(m.label) + "</span>" +
            '<span class="est-mode-meta mono">' + escapeHtml(m.baseWeeks) + " 周 · ¥" +
            escapeHtml(m.baseMinK) + "k–" + escapeHtml(m.baseMaxK) + "k</span>" +
            "</div>" +
            '<p class="est-mode-desc">' + escapeHtml(m.description) + "</p>" +
            "</button>"
          );
        })
        .join("");
    }

    if (addonsEl && Array.isArray(catalog.addons)) {
      addonsEl.innerHTML = catalog.addons
        .map(function (a) {
          var isAct = state.planConfig.addonIds.indexOf(a.id) !== -1;
          return (
            '<button type="button" class="est-addon-btn" data-testid="est-addon" ' +
            'data-addon-id="' + escapeHtml(a.id) + '" ' +
            'aria-pressed="' + (isAct ? "true" : "false") + '" ' +
            'data-active="' + (isAct ? "true" : "false") + '">' +
            '<span class="addon-title">' + (isAct ? "☑ " : "☐ ") + escapeHtml(a.label) + "</span>" +
            '<span class="addon-meta mono">+' + escapeHtml(a.addWeeks) + " 周 / +¥" +
            escapeHtml(a.addMinK) + "k–" + escapeHtml(a.addMaxK) + "k</span>" +
            "</button>"
          );
        })
        .join("");
    }

    if (scaleEl && Array.isArray(catalog.scales)) {
      scaleEl.innerHTML = catalog.scales
        .map(function (s) {
          var isAct = state.planConfig.scaleId === s.id;
          var deltaTxt = s.weekDelta > 0 ? "+" + s.weekDelta + "周" : "标准周期";
          return (
            '<button type="button" class="est-scale-btn" ' +
            'data-scale-id="' + escapeHtml(s.id) + '" ' +
            'aria-pressed="' + (isAct ? "true" : "false") + '" ' +
            'data-active="' + (isAct ? "true" : "false") + '">' +
            "<div>" + escapeHtml(s.label) + "</div>" +
            '<div class="mono" style="font-size:0.74rem;opacity:0.85;">' +
            deltaTxt + " · ×" + escapeHtml(s.priceMultiplier) +
            "</div>" +
            "</button>"
          );
        })
        .join("");
    }

    if (weekSelectEl && Array.isArray(catalog.calendarWeeks)) {
      var selectableWeeks = catalog.calendarWeeks.filter(function (w) { return w.selectableAsStart; });
      weekSelectEl.innerHTML = selectableWeeks
        .map(function (w) {
          var sel = state.planConfig.startWeek === w.week ? " selected" : "";
          var statusTag = w.busy ? " [当周已约满-冲突]" : " [可启动]";
          return (
            '<option value="' + escapeHtml(w.week) + '" data-week="' + escapeHtml(w.week) + '"' + sel + ">" +
            escapeHtml(w.label) + " (" + escapeHtml(w.week) + ")" + statusTag +
            "</option>"
          );
        })
        .join("");
    }
  }

  function syncEstimatorControlsUI() {
    var modeBtns = document.querySelectorAll("[data-testid='est-type']");
    modeBtns.forEach(function (btn) {
      var isAct = btn.getAttribute("data-mode-id") === state.planConfig.modeId;
      btn.setAttribute("aria-checked", isAct ? "true" : "false");
      btn.setAttribute("aria-pressed", isAct ? "true" : "false");
      btn.setAttribute("data-active", isAct ? "true" : "false");
    });

    var addonBtns = document.querySelectorAll("[data-testid='est-addon']");
    addonBtns.forEach(function (btn) {
      var aid = btn.getAttribute("data-addon-id");
      var isAct = state.planConfig.addonIds.indexOf(aid) !== -1;
      btn.setAttribute("aria-pressed", isAct ? "true" : "false");
      btn.setAttribute("data-active", isAct ? "true" : "false");
      var titleSpan = btn.querySelector(".addon-title");
      if (titleSpan) {
        var rawTitle = titleSpan.textContent.replace(/^[☑☐]\s*/, "");
        titleSpan.textContent = (isAct ? "☑ " : "☐ ") + rawTitle;
      }
    });

    var scaleBtns = document.querySelectorAll("#est-scale-container [data-scale-id]");
    scaleBtns.forEach(function (btn) {
      var isAct = btn.getAttribute("data-scale-id") === state.planConfig.scaleId;
      btn.setAttribute("aria-pressed", isAct ? "true" : "false");
      btn.setAttribute("data-active", isAct ? "true" : "false");
    });

    var weekSelectEl = document.getElementById("est-start-week-el");
    if (weekSelectEl && weekSelectEl.value !== state.planConfig.startWeek) {
      weekSelectEl.value = state.planConfig.startWeek;
    }
  }

  function runSafeEvaluatePlan() {
    var ch = asyncChannels.plan;
    if (ch.ctrl) {
      try {
        ch.ctrl.abort();
      } catch (_e) {}
    }
    var ctrl = new AbortController();
    ch.ctrl = ctrl;
    var mySeq = ++ch.seq;

    var params = cloneVal(state.planConfig);

    return window.LincheMockAPI.evaluatePlan(params, { signal: ctrl.signal })
      .then(function (planRes) {
        if (mySeq !== ch.seq) return;
        state.latestEvaluatedPlan = planRes;
        renderEvaluatedPlanResult(planRes);
        renderCalendarRibbon(planRes);
        renderContactSnapshotPreview();

        // 若之前因为排期冲突报错，现在排期已无冲突，则自动清除表单冲突报错
        if (!planRes.conflict.hasConflict && state.activeErrorField === "startWeek") {
          clearContactError();
        }
      })
      .catch(function (err) {
        if (err && (err.code === "ABORTED" || err.name === "AbortError")) {
          return;
        }
      });
  }

  function findRecommendedConflictFreeStartWeek(totalWeeks) {
    if (!state.bootstrap || !state.bootstrap.plannerCatalog) return null;
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks || [];
    var currentIdx = weeks.findIndex(function (w) { return w.week === state.planConfig.startWeek; });
    if (currentIdx < 0) currentIdx = 0;

    // 优先从当前启动周向后顺延寻找连续 totalWeeks 空闲且不超 14 周边界的可选启动周
    var candidates = [];
    for (var i = 0; i < weeks.length; i++) {
      if (!weeks[i].selectableAsStart) continue;
      if (i + totalWeeks > weeks.length) continue;
      var span = weeks.slice(i, i + totalWeeks);
      var anyBusy = span.some(function (w) { return w.busy; });
      if (!anyBusy) {
        candidates.push(weeks[i]);
      }
    }
    if (candidates.length === 0) return null;
    var forward = candidates.find(function (w) { return w.index >= currentIdx; });
    return forward || candidates[0];
  }

  function renderEvaluatedPlanResult(plan) {
    var weeksEl = document.getElementById("est-total-weeks");
    var spanEl = document.getElementById("est-week-span-label");
    var budgetEl = document.getElementById("est-budget-range");
    var summaryEl = document.getElementById("est-mode-scale-summary");
    var conflictBox = document.getElementById("est-conflict-box");
    var conflictMsg = document.getElementById("est-conflict-msg");
    var resolveBtn = document.getElementById("btn-resolve-conflict");
    var okBox = document.getElementById("est-ok-box");
    var milestonesEl = document.getElementById("est-milestones-el");

    if (weeksEl) weeksEl.textContent = plan.totalWeeks + " 周";
    if (spanEl) spanEl.textContent = plan.startWeekLabel + " – " + plan.endWeekLabel;
    if (budgetEl) budgetEl.textContent = "¥" + plan.budgetMinK + "k – " + plan.budgetMaxK + "k";
    if (summaryEl) {
      var addonCount = (plan.addonIds || []).length;
      summaryEl.textContent =
        plan.modeLabel + " · " + plan.scaleLabel + (addonCount > 0 ? "（+" + addonCount + " 项附加模块）" : "");
    }

    if (plan.conflict && plan.conflict.hasConflict) {
      if (conflictBox) conflictBox.hidden = false;
      if (okBox) okBox.hidden = true;
      var recommended = findRecommendedConflictFreeStartWeek(plan.totalWeeks);
      if (conflictMsg) {
        conflictMsg.textContent =
          plan.conflict.message +
          (recommended
            ? "。建议顺延至「" + recommended.label + " (" + recommended.week + ")」启动，即可获得连续 " + plan.totalWeeks + " 周无冲突窗口。"
            : "。当前附加模块过多导致周期超过剩余连续空闲窗口，建议精简附加模块或调整启动周。");
      }
      if (resolveBtn) {
        if (recommended) {
          resolveBtn.hidden = false;
          resolveBtn.setAttribute("data-recommend-week", recommended.week);
          resolveBtn.textContent =
            "一键顺延至最近可行空闲周（" + recommended.label + " · " + recommended.week + "）";
        } else {
          resolveBtn.hidden = false;
          resolveBtn.setAttribute("data-recommend-week", "2026-W52");
          resolveBtn.textContent = "一键调至 12月第4周 并收敛规模以消除冲突";
        }
      }
    } else {
      if (conflictBox) conflictBox.hidden = true;
      if (okBox) {
        okBox.hidden = false;
        okBox.textContent =
          "✓ 档期校验通过：" + plan.startWeekLabel + " – " + plan.endWeekLabel +
          "（连续 " + plan.totalWeeks + " 周均为空闲可排期状态）";
      }
    }

    if (milestonesEl && Array.isArray(plan.milestones)) {
      milestonesEl.innerHTML = plan.milestones
        .map(function (m) {
          return (
            '<div class="milestone-item">' +
            '<div class="milestone-top">' +
            '<span class="milestone-phase">' + escapeHtml(m.phase) + "</span>" +
            '<span class="milestone-weeks mono">' + escapeHtml(m.weekRangeLabel) + "（" + escapeHtml(m.weeks) + " 周）</span>" +
            "</div>" +
            '<div class="milestone-title">' + escapeHtml(m.title) + "</div>" +
            '<div class="milestone-deliv">交付物：' + escapeHtml(m.deliverable) + "</div>" +
            "</div>"
          );
        })
        .join("");
    }
  }

  function renderCalendarRibbon(plan) {
    if (!state.bootstrap || !state.bootstrap.plannerCatalog) return;
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks || [];
    var container = document.getElementById("calendar-ribbon-cells");
    if (!container) return;

    var startIdx = weeks.findIndex(function (w) { return w.week === plan.startWeek; });
    var endIdx = startIdx >= 0 ? startIdx + plan.totalWeeks - 1 : -1;

    container.innerHTML = weeks
      .map(function (w, idx) {
        var inSpan = startIdx >= 0 && idx >= startIdx && idx <= endIdx;
        var classes = ["ribbon-cell"];
        if (w.selectableAsStart) classes.push("is-clickable");
        if (w.busy) classes.push("is-busy");
        if (inSpan) {
          classes.push(w.busy ? "is-conflict-span" : "is-active-span");
        }
        var statusTxt = w.busy ? "约满" : (inSpan ? "排期中" : (w.selectableAsStart ? "空闲" : "顺延窗"));
        var titleAttr = w.label + " (" + w.week + ") - " + (w.busy ? w.busyReason : statusTxt);

        return (
          '<div class="' + classes.join(" ") + '" ' +
          (w.selectableAsStart ? 'data-ribbon-week="' + escapeHtml(w.week) + '" role="button" tabindex="0" ' : "") +
          'title="' + escapeHtml(titleAttr) + '">' +
          '<span style="font-weight:700;">' + escapeHtml(w.label.replace("第", "·")) + "</span>" +
          "<span>" + escapeHtml(statusTxt) + "</span>" +
          "</div>"
        );
      })
      .join("");
  }

  function resolveScheduleConflictAutomatically() {
    var plan = state.latestEvaluatedPlan;
    if (!plan) return;
    pushWorkbenchHistory("顺延消除档期冲突");
    var rec = findRecommendedConflictFreeStartWeek(plan.totalWeeks);
    if (rec) {
      state.planConfig.startWeek = rec.week;
    } else {
      // 若所选附加项+高合规导致总周数超过任何连续空闲窗口（> 9 周），则调至 2026-W52 并收敛规模
      state.planConfig.startWeek = "2026-W52";
      state.planConfig.scaleId = "standard";
    }
    savePersistedState();
    syncEstimatorControlsUI();
    runSafeEvaluatePlan();
  }

  // ============================================================================
  // 9. 将工作台方案与已选对比项目非破坏性带入咨询表单 + 提交容错
  // ============================================================================
  function renderContactSnapshotPreview() {
    var previewEl = document.getElementById("contact-snapshot-preview");
    if (!previewEl) return;

    var cmpTitles = state.comparedIds.map(function (id) {
      return (state.projectById[id] && state.projectById[id].title) || id;
    });
    var plan = state.latestEvaluatedPlan;

    var cmpHtml =
      cmpTitles.length > 0
        ? "<div><strong>已选对比方案 (" + cmpTitles.length + ")：</strong>" + escapeHtml(cmpTitles.join(" / ")) + "</div>"
        : '<div><strong>已选对比方案：</strong><span style="color:var(--text-muted);">暂未勾选对比方案（可选）</span></div>';

    var planHtml = "";
    if (plan) {
      var conflictBadge = plan.conflict.hasConflict
        ? '<span style="color:var(--danger-text);font-weight:700;">（存在忙碌周冲突，请先在上方顺延）</span>'
        : '<span style="color:var(--success-text);font-weight:700;">（档期空闲可用）</span>';
      planHtml =
        "<div><strong>当前排期测算：</strong>" +
        escapeHtml(plan.modeLabel) + " · " + escapeHtml(plan.scaleLabel) +
        "｜" + escapeHtml(plan.startWeekLabel) + "启动（共 " + escapeHtml(plan.totalWeeks) +
        " 周，预算 ¥" + escapeHtml(plan.budgetMinK) + "k–" + escapeHtml(plan.budgetMaxK) + "k）" +
        conflictBadge +
        "</div>";
    }

    previewEl.innerHTML = cmpHtml + planHtml;
  }

  function applyWorkbenchToContactForm() {
    var plan = state.latestEvaluatedPlan;
    // 若当前排期仍有冲突，自动顺延到最近的连续空闲周，避免把带冲突方案带入正式咨询单
    if (plan && plan.conflict && plan.conflict.hasConflict) {
      var rec = findRecommendedConflictFreeStartWeek(plan.totalWeeks);
      if (rec) {
        pushWorkbenchHistory("带入咨询单前自动顺延冲突档期");
        state.planConfig.startWeek = rec.week;
        savePersistedState();
        syncEstimatorControlsUI();
        runSafeEvaluatePlan();
      }
    }

    var cmpTitles = state.comparedIds.map(function (id) {
      return (state.projectById[id] && state.projectById[id].title) || id;
    });

    var modeObj =
      state.bootstrap &&
      state.bootstrap.plannerCatalog &&
      state.bootstrap.plannerCatalog.modes.find(function (m) { return m.id === state.planConfig.modeId; });
    var modeLabel = (modeObj && modeObj.label) || (plan && plan.modeLabel) || state.planConfig.modeId;

    var addonLabels = [];
    if (state.bootstrap && state.bootstrap.plannerCatalog) {
      state.bootstrap.plannerCatalog.addons.forEach(function (a) {
        if (state.planConfig.addonIds.indexOf(a.id) !== -1) {
          addonLabels.push(a.label);
        }
      });
    }

    var totalW = plan ? plan.totalWeeks : 2;
    var minK = plan ? plan.budgetMinK : 18;
    var maxK = plan ? plan.budgetMaxK : 24;

    var summaryLines = ["【工作台选型与排期意向】"];
    if (cmpTitles.length > 0) {
      summaryLines.push("- 意向对比方案：" + cmpTitles.join(" / "));
    }
    summaryLines.push(
      "- 排期与预算配置：" + modeLabel +
      (addonLabels.length > 0 ? "（含" + addonLabels.join("、") + "）" : "") +
      "｜启动周 " + state.planConfig.startWeek +
      "（预计 " + totalW + " 周，参考预算 ¥" + minK + "k–" + maxK + "k）"
    );
    var blockText = summaryLines.join("\n");

    var textarea = document.getElementById("contact-message-el");
    if (!textarea) return;

    var existing = textarea.value || "";
    // 非破坏性合并：若已有【工作台选型与排期意向】区块则仅替换该区块，完全保留访客手写附注
    var blockRegex = /【工作台选型与排期意向】[\s\S]*?(?=\n\n|$)/;
    var nextVal = "";
    if (blockRegex.test(existing)) {
      nextVal = existing.replace(blockRegex, blockText);
    } else if (existing.trim().length > 0) {
      nextVal = existing.trim() + "\n\n" + blockText;
    } else {
      nextVal = blockText + "\n\n补充团队背景与核心诉求：希望结合上述方案进一步沟通评测与落地排期细节。";
    }

    // 保证总字数不超过 500 字上限
    if (nextVal.length > 495) {
      nextVal = nextVal.slice(0, 495);
    }

    textarea.value = nextVal;
    state.draft.message = nextVal;
    savePersistedState();
    updateMessageCharCounter();

    if (state.activeErrorField === "message" && nextVal.trim().length >= 10 && nextVal.trim().length <= 500) {
      clearContactError();
    }

    var contactSection = document.getElementById("contact-section-el");
    if (contactSection) {
      contactSection.scrollIntoView({ behavior: "auto", block: "start" });
    }
    textarea.focus({ preventScroll: true });
  }

  function updateMessageCharCounter() {
    var textarea = document.getElementById("contact-message-el");
    var counter = document.getElementById("message-char-counter");
    if (!textarea || !counter) return;
    var len = textarea.value.trim().length;
    counter.textContent = len + " / 500 字（需 10～500 字）";
  }

  function showContactError(msg, field) {
    state.activeErrorField = field || "general";
    var errEl = document.getElementById("contact-error-el");
    if (errEl) {
      errEl.textContent = msg;
      errEl.hidden = false;
    }
    var fieldMap = {
      name: "contact-name-el",
      email: "contact-email-el",
      message: "contact-message-el"
    };
    Object.keys(fieldMap).forEach(function (k) {
      var inputEl = document.getElementById(fieldMap[k]);
      if (inputEl) {
        inputEl.classList.toggle("has-error", k === field);
      }
    });
  }

  function clearContactError() {
    state.activeErrorField = null;
    var errEl = document.getElementById("contact-error-el");
    if (errEl) {
      errEl.textContent = "";
      errEl.hidden = true;
    }
    ["contact-name-el", "contact-email-el", "contact-message-el"].forEach(function (id) {
      var el = document.getElementById(id);
      if (el) el.classList.remove("has-error");
    });
  }

  function checkFieldValidAndClearError(field) {
    var nameEl = document.getElementById("contact-name-el");
    var emailEl = document.getElementById("contact-email-el");
    var msgEl = document.getElementById("contact-message-el");

    var nameVal = nameEl ? nameEl.value.trim() : "";
    var emailVal = emailEl ? emailEl.value.trim() : "";
    var msgVal = msgEl ? msgEl.value.trim() : "";

    var isNameOk = nameVal.length >= 1 && nameVal.length <= 60;
    var isEmailOk = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(emailVal);
    var isMsgOk = msgVal.length >= 10 && msgVal.length <= 500;

    if (field === "name" && isNameOk) {
      if (nameEl) nameEl.classList.remove("has-error");
      if (state.activeErrorField === "name") clearContactError();
    }
    if (field === "email" && isEmailOk) {
      if (emailEl) emailEl.classList.remove("has-error");
      if (state.activeErrorField === "email") clearContactError();
    }
    if (field === "message" && isMsgOk) {
      if (msgEl) msgEl.classList.remove("has-error");
      if (state.activeErrorField === "message") clearContactError();
    }
  }

  function handleContactSubmit(evt) {
    if (evt) evt.preventDefault();
    if (state.isSubmitting) return;

    var nameEl = document.getElementById("contact-name-el");
    var emailEl = document.getElementById("contact-email-el");
    var msgEl = document.getElementById("contact-message-el");
    var submitBtn = document.getElementById("btn-contact-submit");

    var nameVal = nameEl ? nameEl.value.trim() : "";
    var emailVal = emailEl ? emailEl.value.trim() : "";
    var msgVal = msgEl ? msgEl.value.trim() : "";

    state.isSubmitting = true;
    if (submitBtn) {
      submitBtn.disabled = true;
      submitBtn.textContent = "正在提交咨询单...";
    }

    var payload = {
      name: nameVal,
      email: emailVal,
      message: msgVal,
      comparedProjectIds: state.comparedIds.slice(),
      planSnapshot: cloneVal(state.planConfig)
    };

    window.LincheMockAPI.submitInquiry(payload)
      .then(function (res) {
        // 提交成功：彻底清除并隐藏任何历史报错条
        clearContactError();

        var receiptCard = document.getElementById("contact-receipt-el");
        var receiptIdEl = document.getElementById("receipt-id-text");
        var receiptPre = document.getElementById("receipt-summary-pre");
        var copyFeedback = document.getElementById("copy-feedback-msg");

        if (receiptIdEl) receiptIdEl.textContent = "回执单号：" + res.inquiryId;
        if (receiptPre) receiptPre.textContent = res.formattedSummary;
        if (copyFeedback) copyFeedback.hidden = true;
        if (receiptCard) receiptCard.hidden = false;
      })
      .catch(function (err) {
        var msg = (err && err.message) || "提交失败，请检查填写内容后重试。";
        var field = (err && err.field) || "general";
        showContactError(msg, field);
      })
      .finally(function () {
        state.isSubmitting = false;
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.textContent = "提交合作咨询单";
        }
      });
  }

  function copyReceiptSummary() {
    var receiptPre = document.getElementById("receipt-summary-pre");
    var copyBtn = document.getElementById("btn-contact-copy");
    var copyFeedback = document.getElementById("copy-feedback-msg");
    if (!receiptPre) return;

    var text = receiptPre.textContent || "";

    // 100ms 内瞬时同步反馈
    if (copyBtn) copyBtn.textContent = "✓ 已复制回执";
    if (copyFeedback) copyFeedback.hidden = false;

    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        navigator.clipboard.writeText(text).catch(function () {});
      } else {
        var tempTa = document.createElement("textarea");
        tempTa.value = text;
        tempTa.style.position = "fixed";
        tempTa.style.left = "-9999px";
        document.body.appendChild(tempTa);
        tempTa.select();
        document.execCommand("copy");
        document.body.removeChild(tempTa);
      }
    } catch (_e) {}
  }

  // ============================================================================
  // 10. URL Hash 路由解析与历史前进后退联动
  // ============================================================================
  function syncRouteFromHash(isPopState) {
    var rawHash = String(window.location.hash || "").replace(/^#/, "");
    if (!rawHash) {
      if (state.activeDetail) {
        closeDetailView({ skipHashUpdate: true });
      }
      return;
    }

    var match = rawHash.match(/^(article|project)\/([A-Za-z0-9_-]+)$/);
    if (match) {
      var type = match[1];
      var id = decodeURIComponent(match[2]);
      openDetailView(type, id, {
        skipHashUpdate: true,
        fromPopState: Boolean(isPopState)
      });
    }
  }

  // ============================================================================
  // 11. 事件绑定与键盘无障碍闭环
  // ============================================================================
  function bindEvents() {
    // 主题切换
    var themeBtn = document.getElementById("btn-theme-toggle");
    if (themeBtn) {
      themeBtn.addEventListener("click", function () {
        applyTheme(state.theme === "dark" ? "light" : "dark");
      });
    }

    // 工作台撤销与重做按钮
    var undoBtn = document.getElementById("btn-undo");
    var redoBtn = document.getElementById("btn-redo");
    if (undoBtn) undoBtn.addEventListener("click", performUndo);
    if (redoBtn) redoBtn.addEventListener("click", performRedo);

    // 顶部导航在详情激活时点击自动返回对应区块
    document.querySelectorAll("[data-nav-link]").forEach(function (link) {
      link.addEventListener("click", function () {
        if (state.activeDetail) {
          closeDetailView({ skipHashUpdate: true });
        }
      });
    });

    // 搜索输入框
    var searchInput = document.getElementById("search-input-el");
    if (searchInput) {
      searchInput.addEventListener("input", function () {
        state.query = searchInput.value;
        var clearBtn = document.getElementById("btn-search-clear");
        if (clearBtn) clearBtn.hidden = !state.query;
        runSafeQueryCatalog();
      });
    }

    var searchClearBtn = document.getElementById("btn-search-clear");
    if (searchClearBtn) {
      searchClearBtn.addEventListener("click", function () {
        state.query = "";
        syncFilterControlsUI();
        runSafeQueryCatalog();
      });
    }

    // 分类筛选（事件委托）
    var catContainer = document.getElementById("category-filter-el");
    if (catContainer) {
      catContainer.addEventListener("click", function (e) {
        var btn = e.target.closest("[data-testid='category-option']");
        if (!btn) return;
        var nextCat = btn.getAttribute("data-category") || "all";
        if (state.category === nextCat) return;
        state.category = nextCat;
        syncFilterControlsUI();
        runSafeQueryCatalog();
      });
    }

    // 只看已收藏
    var favFilterBtn = document.getElementById("btn-fav-filter");
    if (favFilterBtn) {
      favFilterBtn.addEventListener("click", function () {
        state.favoritesOnly = !state.favoritesOnly;
        syncFilterControlsUI();
        runSafeQueryCatalog();
      });
    }

    // 排序切换
    var sortSelect = document.getElementById("sort-select-el");
    if (sortSelect) {
      sortSelect.addEventListener("change", function () {
        state.sortBy = sortSelect.value || "featured";
        runSafeQueryCatalog();
      });
    }

    // 空状态恢复与推荐词点击
    var emptyResetBtn = document.getElementById("btn-empty-reset");
    if (emptyResetBtn) {
      emptyResetBtn.addEventListener("click", function () {
        state.query = "";
        state.category = "all";
        state.favoritesOnly = false;
        syncFilterControlsUI();
        runSafeQueryCatalog();
      });
    }

    var emptyEl = document.getElementById("empty-state-el");
    if (emptyEl) {
      emptyEl.addEventListener("click", function (e) {
        var chip = e.target.closest("[data-suggest-query]");
        if (!chip) return;
        state.query = chip.getAttribute("data-suggest-query") || "";
        state.category = "all";
        state.favoritesOnly = false;
        syncFilterControlsUI();
        runSafeQueryCatalog();
      });
    }

    // 项目列表与文章列表卡片事件委托
    var mainEl = document.querySelector("main");
    if (mainEl) {
      mainEl.addEventListener("click", function (e) {
        var actionBtn = e.target.closest("[data-action]");
        if (actionBtn) {
          var act = actionBtn.getAttribute("data-action");
          var id = actionBtn.getAttribute("data-id");
          if (act === "toggle-fav" && id) {
            toggleFavorite(id);
            return;
          }
          if (act === "toggle-compare" && id) {
            toggleCompareProject(id);
            return;
          }
          if (act === "open-project" && id) {
            openDetailView("project", id);
            return;
          }
          if (act === "open-article" && id) {
            openDetailView("article", id);
            return;
          }
          if (act === "resolve-conflict") {
            resolveScheduleConflictAutomatically();
            return;
          }
        }

        // 目录跳转点击
        var tocBtn = e.target.closest(".toc-item-btn[data-toc-target]");
        if (tocBtn) {
          var targetSecId = tocBtn.getAttribute("data-toc-target");
          var secEl = document.getElementById(targetSecId);
          if (secEl) {
            secEl.scrollIntoView({ behavior: "auto", block: "start" });
            document.querySelectorAll(".toc-item-btn[data-toc-target]").forEach(function (b) {
              var isMatch = b === tocBtn;
              b.classList.toggle("is-active", isMatch);
              b.setAttribute("data-active", isMatch ? "true" : "false");
            });
          }
          return;
        }
      });
    }

    // 详情返回按钮与上下篇切换
    var backBtn = document.getElementById("btn-detail-back");
    if (backBtn) {
      backBtn.addEventListener("click", function () {
        closeDetailView();
      });
    }

    var prevArtBtn = document.getElementById("btn-article-prev");
    if (prevArtBtn) {
      prevArtBtn.addEventListener("click", function () {
        var targetId = prevArtBtn.getAttribute("data-target-id");
        if (targetId) openDetailView("article", targetId);
      });
    }

    var nextArtBtn = document.getElementById("btn-article-next");
    if (nextArtBtn) {
      nextArtBtn.addEventListener("click", function () {
        var targetId = nextArtBtn.getAttribute("data-target-id");
        if (targetId) openDetailView("article", targetId);
      });
    }

    // 底部对比栏与模态面板
    var compareBar = document.getElementById("compare-bar-el");
    if (compareBar) {
      compareBar.addEventListener("click", function (e) {
        var rmBtn = e.target.closest("[data-action='remove-compare']");
        if (rmBtn) {
          var pid = rmBtn.getAttribute("data-id");
          if (pid) toggleCompareProject(pid);
        }
      });
    }

    var cmpOpenBtn = document.getElementById("btn-compare-open");
    if (cmpOpenBtn) {
      cmpOpenBtn.addEventListener("click", function () {
        openCompareModal(cmpOpenBtn);
      });
    }

    var cmpClearBtn = document.getElementById("btn-compare-clear");
    if (cmpClearBtn) {
      cmpClearBtn.addEventListener("click", clearCompareProjects);
    }

    var cmpCloseBtn = document.getElementById("btn-compare-close");
    if (cmpCloseBtn) {
      cmpCloseBtn.addEventListener("click", closeCompareModal);
    }

    var cmpBackdrop = document.getElementById("compare-modal-backdrop");
    if (cmpBackdrop) {
      cmpBackdrop.addEventListener("click", function (e) {
        if (e.target === cmpBackdrop) {
          closeCompareModal();
        }
      });
    }

    // 排期与预算测算规划台事件
    var modesContainer = document.getElementById("est-modes-container");
    if (modesContainer) {
      modesContainer.addEventListener("click", function (e) {
        var btn = e.target.closest("[data-testid='est-type']");
        if (!btn) return;
        var nextMode = btn.getAttribute("data-mode-id");
        if (!nextMode || state.planConfig.modeId === nextMode) return;
        pushWorkbenchHistory("切换合作模式");
        state.planConfig.modeId = nextMode;
        savePersistedState();
        syncEstimatorControlsUI();
        runSafeEvaluatePlan();
      });
    }

    var addonsContainer = document.getElementById("est-addons-container");
    if (addonsContainer) {
      addonsContainer.addEventListener("click", function (e) {
        var btn = e.target.closest("[data-testid='est-addon']");
        if (!btn) return;
        var addonId = btn.getAttribute("data-addon-id");
        if (!addonId) return;
        pushWorkbenchHistory("调整可选交付模块");
        var idx = state.planConfig.addonIds.indexOf(addonId);
        if (idx === -1) {
          state.planConfig.addonIds.push(addonId);
        } else {
          state.planConfig.addonIds.splice(idx, 1);
        }
        savePersistedState();
        syncEstimatorControlsUI();
        runSafeEvaluatePlan();
      });
    }

    var scaleContainer = document.getElementById("est-scale-container");
    if (scaleContainer) {
      scaleContainer.addEventListener("click", function (e) {
        var btn = e.target.closest("[data-scale-id]");
        if (!btn) return;
        var nextScale = btn.getAttribute("data-scale-id");
        if (!nextScale || state.planConfig.scaleId === nextScale) return;
        pushWorkbenchHistory("切换业务规模档位");
        state.planConfig.scaleId = nextScale;
        savePersistedState();
        syncEstimatorControlsUI();
        runSafeEvaluatePlan();
      });
    }

    var weekSelect = document.getElementById("est-start-week-el");
    if (weekSelect) {
      weekSelect.addEventListener("change", function () {
        var nextWeek = weekSelect.value;
        if (!nextWeek || state.planConfig.startWeek === nextWeek) return;
        pushWorkbenchHistory("切换期望启动周");
        state.planConfig.startWeek = nextWeek;
        savePersistedState();
        syncEstimatorControlsUI();
        runSafeEvaluatePlan();
      });
    }

    var ribbonContainer = document.getElementById("calendar-ribbon-cells");
    if (ribbonContainer) {
      ribbonContainer.addEventListener("click", function (e) {
        var cell = e.target.closest("[data-ribbon-week]");
        if (!cell) return;
        var nextWeek = cell.getAttribute("data-ribbon-week");
        if (!nextWeek || state.planConfig.startWeek === nextWeek) return;
        pushWorkbenchHistory("点选日历切换启动周");
        state.planConfig.startWeek = nextWeek;
        savePersistedState();
        syncEstimatorControlsUI();
        runSafeEvaluatePlan();
      });
    }

    var estResetBtn = document.getElementById("btn-est-reset");
    if (estResetBtn) {
      estResetBtn.addEventListener("click", function () {
        var defSnap = {
          comparedIds: state.comparedIds.slice(),
          planConfig: cloneVal(state.defaultPlan)
        };
        if (snapshotsEqual(getWorkbenchSnapshot(), defSnap)) return;
        pushWorkbenchHistory("重置测算配置");
        state.planConfig = cloneVal(state.defaultPlan);
        savePersistedState();
        syncEstimatorControlsUI();
        runSafeEvaluatePlan();
      });
    }

    var estApplyBtn = document.getElementById("btn-est-apply");
    if (estApplyBtn) {
      estApplyBtn.addEventListener("click", applyWorkbenchToContactForm);
    }

    // 合作咨询表单输入保存与单字段即时消错
    var nameInput = document.getElementById("contact-name-el");
    var emailInput = document.getElementById("contact-email-el");
    var msgInput = document.getElementById("contact-message-el");

    if (nameInput) {
      nameInput.value = state.draft.name;
      nameInput.addEventListener("input", function () {
        state.draft.name = nameInput.value;
        savePersistedState();
        checkFieldValidAndClearError("name");
      });
    }
    if (emailInput) {
      emailInput.value = state.draft.email;
      emailInput.addEventListener("input", function () {
        state.draft.email = emailInput.value;
        savePersistedState();
        checkFieldValidAndClearError("email");
      });
    }
    if (msgInput) {
      msgInput.value = state.draft.message;
      updateMessageCharCounter();
      msgInput.addEventListener("input", function () {
        state.draft.message = msgInput.value;
        savePersistedState();
        updateMessageCharCounter();
        checkFieldValidAndClearError("message");
      });
    }

    var contactForm = document.getElementById("contact-form");
    if (contactForm) {
      contactForm.addEventListener("submit", handleContactSubmit);
    }

    var copyBtn = document.getElementById("btn-contact-copy");
    if (copyBtn) {
      copyBtn.addEventListener("click", copyReceiptSummary);
    }

    // 全局键盘快捷键：
    //  1) Esc 关闭对比模态面板
    //  2) 模态面板内 Tab 焦点闭环
    //  3) 非输入框焦点下 Ctrl+Z / Ctrl+Y / Ctrl+Shift+Z 触发工作台撤销与重做（绝不劫持输入框原生文本撤销）
    document.addEventListener("keydown", function (e) {
      var backdrop = document.getElementById("compare-modal-backdrop");
      var isModalOpen = backdrop && !backdrop.hidden;

      if (e.key === "Escape" && isModalOpen) {
        e.preventDefault();
        closeCompareModal();
        return;
      }

      if (e.key === "Tab" && isModalOpen) {
        var panel = document.getElementById("compare-panel-el");
        if (panel) {
          var focusables = Array.prototype.slice.call(
            panel.querySelectorAll(
              'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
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

      // 保护输入框、文本域、下拉框及可编辑元素的原生 Ctrl+Z
      var activeEl = document.activeElement;
      if (activeEl) {
        var tag = (activeEl.tagName || "").toUpperCase();
        if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || activeEl.isContentEditable) {
          return;
        }
      }

      if ((e.ctrlKey || e.metaKey) && !e.altKey) {
        var keyLower = (e.key || "").toLowerCase();
        if (keyLower === "z" && !e.shiftKey) {
          e.preventDefault();
          performUndo();
        } else if (keyLower === "y" || (keyLower === "z" && e.shiftKey)) {
          e.preventDefault();
          performRedo();
        }
      }
    });

    // 滚动监听（仅按需轻量更新长文阅读进度条与目录高亮，无无限 rAF 空转）
    window.addEventListener(
      "scroll",
      function () {
        if (state.activeDetail) {
          updateReadingProgressAndToc();
        }
      },
      { passive: true }
    );

    // 浏览器后退/前进路由同步
    window.addEventListener("popstate", function () {
      syncRouteFromHash(true);
    });
    window.addEventListener("hashchange", function () {
      syncRouteFromHash(true);
    });
  }

  // ============================================================================
  // 12. 应用启动入口
  // ============================================================================
  function bootstrapApp() {
    loadPersistedState();
    applyTheme(state.theme);
    bindEvents();
    updateHistoryButtonsUI();

    if (!window.LincheMockAPI) return;

    window.LincheMockAPI.getBootstrap()
      .then(function (bootData) {
        renderProfileAndBootstrap(bootData);
        syncEstimatorControlsUI();
        // 并行触发首屏目录检索与排期测算
        runSafeQueryCatalog();
        runSafeEvaluatePlan();
        // 若打开页面时 URL 已携带 #article/... 或 #project/... 则直接打开对应详情
        syncRouteFromHash(false);
      })
      .catch(function (_err) {});
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrapApp);
  } else {
    bootstrapApp();
  }
})();

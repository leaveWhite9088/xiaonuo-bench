(function initLincheWorkbench(global) {
  "use strict";

  var STORAGE_KEY = "linche_workbench_v1";
  var COMPARE_LIMIT = 3;
  var MAX_HISTORY = 40;
  var CHART_COLORS = ["#2563eb", "#0d9488", "#d97706"];

  var API = global.LincheMockAPI;
  if (!API) {
    return;
  }

  /* ========================================================================
     1. 持久化存储层
     ======================================================================== */
  function loadPersistedState() {
    try {
      var raw = global.localStorage.getItem(STORAGE_KEY);
      if (!raw) return {};
      var parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch (_e) {
      return {};
    }
  }

  function savePersistedState(partial) {
    try {
      var prev = loadPersistedState();
      var next = Object.assign({}, prev, partial);
      global.localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    } catch (_e) {}
  }

  /* ========================================================================
     2. 三通道异步竞态守护（AbortController + 单调递增序号）
     ======================================================================== */
  function createAsyncChannel() {
    return { seq: 0, ctrl: null };
  }

  function nextChannelToken(channel) {
    if (channel.ctrl) {
      try {
        channel.ctrl.abort();
      } catch (_e) {}
    }
    var ctrl = new AbortController();
    channel.ctrl = ctrl;
    var seq = ++channel.seq;
    return { seq: seq, signal: ctrl.signal };
  }

  function isAbortError(err) {
    return Boolean(err && (err.name === "AbortError" || err.code === "ABORTED"));
  }

  var channels = {
    catalog: createAsyncChannel(),
    detail: createAsyncChannel(),
    plan: createAsyncChannel()
  };

  /* ========================================================================
     3. 全局应用状态
     ======================================================================== */
  var persisted = loadPersistedState();

  var state = {
    theme: persisted.theme === "dark" ? "dark" : "light",
    bootstrap: null,
    projectsById: {},
    catalog: {
      projects: [],
      articles: []
    },
    filters: {
      query: persisted.filters && typeof persisted.filters.query === "string" ? persisted.filters.query : "",
      category: persisted.filters && persisted.filters.category ? persisted.filters.category : "all",
      sortBy: persisted.filters && persisted.filters.sortBy ? persisted.filters.sortBy : "featured",
      favoritesOnly: Boolean(persisted.filters && persisted.filters.favoritesOnly)
    },
    favorites: Array.isArray(persisted.favorites) ? persisted.favorites.slice() : [],
    comparedIds: Array.isArray(persisted.comparedIds) ? persisted.comparedIds.slice(0, COMPARE_LIMIT) : [],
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
    history: {
      past: [],
      future: []
    },
    view: "list",
    detailTarget: null, // { type, id }
    detailData: null,
    savedListScrollY: 0,
    lastTriggerSelector: null,
    modalOpen: false,
    modalOriginEl: null,
    contact: {
      name: persisted.contactDraft && typeof persisted.contactDraft.name === "string" ? persisted.contactDraft.name : "",
      email: persisted.contactDraft && typeof persisted.contactDraft.email === "string" ? persisted.contactDraft.email : "",
      message: persisted.contactDraft && typeof persisted.contactDraft.message === "string" ? persisted.contactDraft.message : "",
      attachedPlan: persisted.contactDraft && persisted.contactDraft.attachedPlan ? persisted.contactDraft.attachedPlan : null,
      attachedComparedIds: persisted.contactDraft && Array.isArray(persisted.contactDraft.attachedComparedIds)
        ? persisted.contactDraft.attachedComparedIds.slice()
        : [],
      isSubmitting: false,
      errorField: null,
      errorMessage: "",
      receipt: null
    }
  };

  /* ========================================================================
     4. DOM 引用缓存与基础工具
     ======================================================================== */
  var els = {
    html: document.documentElement,
    body: document.body,
    themeToggle: document.querySelector('[data-testid="theme-toggle"]'),
    themeLabel: document.getElementById("theme-label"),
    undoBtn: document.querySelector('[data-testid="workbench-undo"]'),
    redoBtn: document.querySelector('[data-testid="workbench-redo"]'),
    demoNoticeText: document.getElementById("demo-notice-text"),
    heroLocation: document.getElementById("hero-location"),
    heroStudio: document.getElementById("hero-studio"),
    heroTitle: document.getElementById("hero-title"),
    heroRole: document.getElementById("hero-role"),
    heroBio: document.getElementById("hero-bio"),
    heroEmailHint: document.getElementById("hero-email-hint"),
    heroMetrics: document.getElementById("hero-metrics"),

    workbenchView: document.getElementById("workbench-view"),
    detailView: document.querySelector('[data-testid="detail-view"]'),

    searchInput: document.querySelector('[data-testid="search-input"]'),
    searchClearBtn: document.getElementById("search-clear-btn"),
    catalogStatus: document.getElementById("catalog-status"),
    categoryFilter: document.querySelector('[data-testid="category-filter"]'),
    favoriteFilter: document.querySelector('[data-testid="favorite-filter"]'),
    favCountBadge: document.getElementById("fav-count-badge"),
    sortControl: document.querySelector('[data-testid="sort-control"]'),

    emptyState: document.querySelector('[data-testid="empty-state"]'),
    emptyReason: document.getElementById("empty-reason"),
    emptyResetBtn: document.getElementById("empty-reset-btn"),
    projectList: document.querySelector('[data-testid="project-list"]'),
    projectCountTag: document.getElementById("project-count-tag"),
    projectEmptyInline: document.getElementById("project-empty-inline"),
    projResetInline: document.getElementById("proj-reset-inline"),
    articleList: document.querySelector('[data-testid="article-list"]'),
    articleCountTag: document.getElementById("article-count-tag"),
    articleEmptyInline: document.getElementById("article-empty-inline"),
    artResetInline: document.getElementById("art-reset-inline"),

    estModeList: document.getElementById("est-mode-list"),
    estAddonList: document.getElementById("est-addon-list"),
    estScale: document.querySelector('[data-testid="est-scale"]'),
    estStartWeek: document.querySelector('[data-testid="est-start-week"]'),
    estReset: document.querySelector('[data-testid="est-reset"]'),
    estAsyncStatus: document.getElementById("est-async-status"),
    estResult: document.querySelector('[data-testid="est-result"]'),
    estConflictBanner: document.getElementById("est-conflict-banner"),
    estConflictMsg: document.getElementById("est-conflict-msg"),
    estAutoShiftBtn: document.getElementById("est-auto-shift-btn"),
    estNoSlotMsg: document.getElementById("est-no-slot-msg"),
    estMilestones: document.querySelector('[data-testid="est-milestones"]'),
    estApplyBtn: document.querySelector('[data-testid="est-apply-to-contact"]'),
    estApplyFeedback: document.getElementById("est-apply-feedback"),

    contactRecipientDisplay: document.getElementById("contact-recipient-display"),
    contactEmailNote: document.getElementById("contact-email-note"),
    contactAttachedBox: document.getElementById("contact-attached-box"),
    contactAttachedChips: document.getElementById("contact-attached-chips"),
    contactAttachedConflict: document.getElementById("contact-attached-conflict"),
    contactSyncLatest: document.getElementById("contact-sync-latest"),
    contactForm: document.getElementById("contact-form"),
    contactName: document.querySelector('[data-testid="contact-name"]'),
    contactEmail: document.querySelector('[data-testid="contact-email"]'),
    contactMessage: document.querySelector('[data-testid="contact-message"]'),
    contactCharCount: document.getElementById("contact-char-count"),
    contactError: document.querySelector('[data-testid="contact-error"]'),
    contactSubmit: document.querySelector('[data-testid="contact-submit"]'),
    draftStatus: document.getElementById("draft-status"),
    contactReceipt: document.querySelector('[data-testid="contact-receipt"]'),
    receiptIdText: document.getElementById("receipt-id-text"),
    receiptMetaText: document.getElementById("receipt-meta-text"),
    receiptSummaryText: document.getElementById("receipt-summary-text"),
    contactCopy: document.querySelector('[data-testid="contact-copy"]'),
    contactNewBtn: document.getElementById("contact-new-btn"),

    readProgressTrack: document.getElementById("read-progress-track"),
    readProgressBar: document.getElementById("read-progress-bar"),
    detailBack: document.querySelector('[data-testid="detail-back"]'),
    detailAsyncStatus: document.getElementById("detail-async-status"),
    detailMeta: document.getElementById("detail-meta"),
    detailTitle: document.querySelector('[data-testid="detail-title"]'),
    detailSummary: document.getElementById("detail-summary"),
    detailTags: document.getElementById("detail-tags"),
    detailGrid: document.getElementById("detail-grid"),
    detailBody: document.querySelector('[data-testid="detail-body"]'),
    detailAside: document.getElementById("detail-aside"),
    articleToc: document.querySelector('[data-testid="article-toc"]'),
    detailPager: document.getElementById("detail-pager"),
    articlePrev: document.querySelector('[data-testid="article-prev"]'),
    articleNext: document.querySelector('[data-testid="article-next"]'),
    prevArticleTitle: document.getElementById("prev-article-title"),
    nextArticleTitle: document.getElementById("next-article-title"),

    compareBar: document.querySelector('[data-testid="compare-bar"]'),
    compareCount: document.getElementById("compare-count"),
    compareChips: document.getElementById("compare-chips"),
    compareClear: document.querySelector('[data-testid="compare-clear"]'),
    compareOpen: document.querySelector('[data-testid="compare-open"]'),
    compareBackdrop: document.getElementById("compare-backdrop"),
    compareModal: document.querySelector('[data-testid="compare-panel"]'),
    compareClose: document.querySelector('[data-testid="compare-close"]'),
    compareChart: document.querySelector('[data-testid="compare-chart"]'),
    compareChartLegend: document.getElementById("compare-chart-legend"),
    compareTable: document.getElementById("compare-table"),

    toast: document.getElementById("app-toast")
  };

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function cloneJson(v) {
    return JSON.parse(JSON.stringify(v));
  }

  var toastTimer = null;
  function showToast(msg) {
    if (!els.toast) return;
    els.toast.textContent = msg;
    els.toast.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      els.toast.hidden = true;
    }, 2400);
  }

  /* ========================================================================
     5. 主题切换与工作台撤销 / 重做历史栈
     ======================================================================== */
  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    els.html.setAttribute("data-theme", state.theme);
    if (els.themeLabel) {
      els.themeLabel.textContent = state.theme === "dark" ? "浅色" : "深色";
    }
    savePersistedState({ theme: state.theme });
  }

  function captureWorkbenchSnapshot() {
    return {
      comparedIds: state.comparedIds.slice(),
      plan: {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice().sort(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      }
    };
  }

  function snapshotsEqual(a, b) {
    return JSON.stringify(a) === JSON.stringify(b);
  }

  function updateHistoryButtons() {
    if (els.undoBtn) els.undoBtn.disabled = state.history.past.length === 0;
    if (els.redoBtn) els.redoBtn.disabled = state.history.future.length === 0;
  }

  function commitWorkbenchChange(mutator) {
    var before = captureWorkbenchSnapshot();
    mutator();
    var after = captureWorkbenchSnapshot();
    if (!snapshotsEqual(before, after)) {
      state.history.past.push(before);
      if (state.history.past.length > MAX_HISTORY) {
        state.history.past.shift();
      }
      state.history.future = [];
      updateHistoryButtons();
      savePersistedState({
        comparedIds: state.comparedIds,
        plan: state.plan
      });
    }
  }

  function applySnapshotAndRefresh(snap) {
    state.comparedIds = snap.comparedIds.slice(0, COMPARE_LIMIT);
    state.plan = cloneJson(snap.plan);
    savePersistedState({
      comparedIds: state.comparedIds,
      plan: state.plan
    });
    renderCatalogLists();
    renderCompareBar();
    if (state.modalOpen) renderCompareModal();
    renderEstimatorControls();
    runPlanEvaluation();
    updateHistoryButtons();
  }

  function undoWorkbench() {
    if (state.history.past.length === 0) return;
    var current = captureWorkbenchSnapshot();
    var prev = state.history.past.pop();
    state.history.future.push(current);
    applySnapshotAndRefresh(prev);
    showToast("已撤销上一步工作台配置");
  }

  function redoWorkbench() {
    if (state.history.future.length === 0) return;
    var current = captureWorkbenchSnapshot();
    var next = state.history.future.pop();
    state.history.past.push(current);
    applySnapshotAndRefresh(next);
    showToast("已重做工作台配置");
  }

  function isEditableElement(el) {
    if (!el) return false;
    var tag = el.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
    return Boolean(el.isContentEditable);
  }

  /* ========================================================================
     6. 首屏初始化数据渲染
     ======================================================================== */
  function renderBootstrap(data) {
    state.bootstrap = data;
    var prof = data.profile || {};
    if (els.demoNoticeText) els.demoNoticeText.textContent = prof.demoNotice || "";
    if (els.heroLocation) els.heroLocation.textContent = prof.location || "";
    if (els.heroStudio) els.heroStudio.textContent = prof.studio || "";
    if (els.heroTitle) els.heroTitle.textContent = prof.tagline || "";
    if (els.heroRole) els.heroRole.textContent = prof.title || "";
    if (els.heroBio) els.heroBio.textContent = prof.bio || "";
    if (els.heroEmailHint) {
      els.heroEmailHint.textContent =
        "顾问邮箱：" + (prof.contactEmail || "") + "（" + (prof.contactEmailNote || "演示占位") + "）";
    }
    if (els.contactRecipientDisplay) els.contactRecipientDisplay.textContent = prof.contactEmail || "";
    if (els.contactEmailNote) els.contactEmailNote.textContent = prof.contactEmailNote || "";

    if (els.heroMetrics && Array.isArray(prof.metrics)) {
      els.heroMetrics.innerHTML = prof.metrics
        .map(function (m) {
          return (
            '<li class="metric-row">' +
            '<span class="metric-label">' + escapeHtml(m.label) + "</span>" +
            '<span class="metric-val">' + escapeHtml(m.value) + "</span>" +
            "</li>"
          );
        })
        .join("");
    }

    // 分类胶囊
    if (els.categoryFilter && Array.isArray(data.categories)) {
      els.categoryFilter.innerHTML = data.categories
        .map(function (cat) {
          var active = state.filters.category === cat.id;
          return (
            '<button type="button" class="cat-pill" data-testid="category-option" data-category="' +
            escapeHtml(cat.id) +
            '" data-active="' +
            String(active) +
            '" aria-pressed="' +
            String(active) +
            '">' +
            escapeHtml(cat.label) +
            "</button>"
          );
        })
        .join("");
    }

    // 排序选项
    if (els.sortControl && Array.isArray(data.sortOptions)) {
      els.sortControl.innerHTML = data.sortOptions
        .map(function (opt) {
          return (
            '<option value="' +
            escapeHtml(opt.id) +
            '">' +
            escapeHtml(opt.label) +
            "</option>"
          );
        })
        .join("");
      els.sortControl.value = state.filters.sortBy;
    }

    // 恢复搜索框与收藏筛选状态
    if (els.searchInput) {
      els.searchInput.value = state.filters.query;
    }
    if (els.searchClearBtn) {
      els.searchClearBtn.hidden = !state.filters.query;
    }
    updateFavoriteFilterUI();
    renderEstimatorControls();
  }

  /* ========================================================================
     7. 检索、筛选与列表渲染（含异步竞态防护）
     ======================================================================== */
  function updateFavoriteFilterUI() {
    if (els.favCountBadge) {
      els.favCountBadge.textContent = String(state.favorites.length);
    }
    if (els.favoriteFilter) {
      var on = state.filters.favoritesOnly;
      els.favoriteFilter.setAttribute("data-active", String(on));
      els.favoriteFilter.setAttribute("aria-pressed", String(on));
    }
  }

  function runCatalogQuery(opts) {
    var token = nextChannelToken(channels.catalog);
    if (els.catalogStatus) {
      els.catalogStatus.textContent = "检索更新中…";
      els.catalogStatus.classList.add("is-loading");
    }

    var params = {
      query: state.filters.query,
      category: state.filters.category,
      sortBy: state.filters.sortBy,
      favoritesOnly: state.filters.favoritesOnly,
      favoriteIds: state.favorites.slice()
    };
    if (opts && opts.broadHint) {
      params._broadHint = true;
    }

    return API.queryCatalog(params, { signal: token.signal })
      .then(function (res) {
        if (token.seq !== channels.catalog.seq) return;
        state.catalog.projects = res.projects || [];
        state.catalog.articles = res.articles || [];
        // 缓存项目摘要供对比栏与咨询附件使用
        state.catalog.projects.forEach(function (p) {
          state.projectsById[p.id] = p;
        });
        if (els.catalogStatus) {
          els.catalogStatus.textContent = "";
          els.catalogStatus.classList.remove("is-loading");
        }
        renderCatalogLists();
        renderCompareBar();
      })
      .catch(function (err) {
        if (isAbortError(err) || token.seq !== channels.catalog.seq) return;
        if (els.catalogStatus) {
          els.catalogStatus.textContent = "检索暂未完成，请重试";
          els.catalogStatus.classList.remove("is-loading");
        }
      });
  }

  function renderCatalogLists() {
    var projects = state.catalog.projects || [];
    var articles = state.catalog.articles || [];

    if (els.projectCountTag) els.projectCountTag.textContent = String(projects.length);
    if (els.articleCountTag) els.articleCountTag.textContent = String(articles.length);

    var bothEmpty = projects.length === 0 && articles.length === 0;
    if (els.emptyState) {
      els.emptyState.hidden = !bothEmpty;
      if (bothEmpty && els.emptyReason) {
        if (state.filters.favoritesOnly && state.favorites.length === 0) {
          els.emptyReason.textContent = "您开启了“只看已收藏”，但当前尚未收藏任何项目。可关闭该开关或点选项目卡片的收藏按钮。";
        } else if (state.filters.query) {
          els.emptyReason.textContent = "未找到同时匹配“" + state.filters.query + "”的方案或手记，可点击下方建议词或一键重置条件。";
        } else {
          els.emptyReason.textContent = "当前筛选组合下没有匹配条目，点击下方按钮即可恢复全部内容。";
        }
      }
    }

    if (els.projectEmptyInline) {
      els.projectEmptyInline.hidden = !(projects.length === 0 && !bothEmpty);
    }
    if (els.articleEmptyInline) {
      els.articleEmptyInline.hidden = !(articles.length === 0 && !bothEmpty);
    }

    if (els.projectList) {
      els.projectList.innerHTML = projects
        .map(function (p) {
          var isFav = state.favorites.indexOf(p.id) !== -1;
          var isCmp = state.comparedIds.indexOf(p.id) !== -1;
          var delivs = (p.deliverables || [])
            .slice(0, 3)
            .map(function (d) {
              return "<li>" + escapeHtml(d) + "</li>";
            })
            .join("");
          var tags = (p.tags || [])
            .map(function (t) {
              return '<span class="tag-chip">' + escapeHtml(t) + "</span>";
            })
            .join("");
          return (
            '<article class="project-card' +
            (isCmp ? " is-compared" : "") +
            '" data-testid="project-card" data-id="' +
            escapeHtml(p.id) +
            '">' +
            '<div class="card-meta-row">' +
            '<span class="cat-badge">' + escapeHtml(p.categoryLabel) + "</span>" +
            '<span class="meta-right"><span>' +
            escapeHtml(p.date) +
            "</span><span>·</span><span>" +
            escapeHtml(p.durationHint) +
            "</span><span>·</span><span>深度 " +
            escapeHtml(p.depthScore) +
            "</span></span>" +
            "</div>" +
            '<h4 class="card-title">' + escapeHtml(p.title) + "</h4>" +
            '<p class="card-summary">' + escapeHtml(p.summary) + "</p>" +
            '<p class="card-scenario"><strong>适用场景：</strong>' + escapeHtml(p.scenario) + "</p>" +
            '<ul class="deliverable-list">' + delivs + "</ul>" +
            '<div class="tag-row">' + tags + "</div>" +
            '<div class="card-footer">' +
            '<button type="button" class="btn btn-secondary btn-sm" data-testid="project-open" data-id="' +
            escapeHtml(p.id) +
            '">查看方案详情</button>' +
            '<div class="card-action-group">' +
            '<button type="button" class="btn btn-ghost btn-sm fav-btn" data-testid="favorite-btn" data-id="' +
            escapeHtml(p.id) +
            '" data-favorited="' +
            String(isFav) +
            '" aria-pressed="' +
            String(isFav) +
            '">' +
            (isFav ? "★ 已收藏" : "☆ 收藏") +
            "</button>" +
            '<button type="button" class="btn btn-ghost btn-sm cmp-btn" data-testid="compare-toggle" data-id="' +
            escapeHtml(p.id) +
            '" data-compared="' +
            String(isCmp) +
            '" aria-pressed="' +
            String(isCmp) +
            '">' +
            (isCmp ? "✓ 已选对比" : "+ 加入对比") +
            "</button>" +
            "</div>" +
            "</div>" +
            "</article>"
          );
        })
        .join("");
    }

    if (els.articleList) {
      els.articleList.innerHTML = articles
        .map(function (a) {
          var tags = (a.tags || [])
            .map(function (t) {
              return '<span class="tag-chip">' + escapeHtml(t) + "</span>";
            })
            .join("");
          return (
            '<article class="article-card" data-testid="article-card" data-id="' +
            escapeHtml(a.id) +
            '">' +
            '<div class="card-meta-row">' +
            '<span class="cat-badge">' + escapeHtml(a.category) + "</span>" +
            '<span class="meta-right"><span>' +
            escapeHtml(a.date) +
            "</span><span>·</span><span>约 " +
            escapeHtml(a.readingMinutes) +
            " 分钟</span><span>·</span><span>" +
            escapeHtml(a.tocCount) +
            " 节</span></span>" +
            "</div>" +
            '<h4 class="card-title">' + escapeHtml(a.title) + "</h4>" +
            '<p class="card-summary">' + escapeHtml(a.summary) + "</p>" +
            '<div class="card-footer">' +
            '<div class="tag-row">' + tags + "</div>" +
            '<button type="button" class="btn btn-secondary btn-sm article-open-btn" data-testid="article-open" data-id="' +
            escapeHtml(a.id) +
            '">阅读全文 →</button>' +
            "</div>" +
            "</article>"
          );
        })
        .join("");
    }
  }

  function resetAllFilters() {
    state.filters.query = "";
    state.filters.category = "all";
    state.filters.sortBy = "featured";
    state.filters.favoritesOnly = false;
    if (els.searchInput) els.searchInput.value = "";
    if (els.searchClearBtn) els.searchClearBtn.hidden = true;
    if (els.sortControl) els.sortControl.value = "featured";
    syncCategoryButtonsUI();
    updateFavoriteFilterUI();
    savePersistedState({ filters: state.filters });
    runCatalogQuery();
  }

  function syncCategoryButtonsUI() {
    if (!els.categoryFilter) return;
    var btns = els.categoryFilter.querySelectorAll('[data-testid="category-option"]');
    btns.forEach(function (btn) {
      var active = btn.getAttribute("data-category") === state.filters.category;
      btn.setAttribute("data-active", String(active));
      btn.setAttribute("aria-pressed", String(active));
    });
  }

  /* ========================================================================
     8. 横向对比状态栏 + 原生 <svg> 雷达图 + 焦点闭环弹窗
     ======================================================================== */
  function toggleCompareProject(projId) {
    var idx = state.comparedIds.indexOf(projId);
    if (idx !== -1) {
      commitWorkbenchChange(function () {
        state.comparedIds.splice(idx, 1);
      });
    } else {
      if (state.comparedIds.length >= COMPARE_LIMIT) {
        showToast("最多同时对比 " + COMPARE_LIMIT + " 份代表方案，请先移除其中一项");
        return;
      }
      commitWorkbenchChange(function () {
        state.comparedIds.push(projId);
      });
    }
    renderCatalogLists();
    renderCompareBar();
  }

  function renderCompareBar() {
    var count = state.comparedIds.length;
    var showBar = count > 0 && state.view === "list";
    if (els.compareBar) {
      els.compareBar.hidden = !showBar;
    }
    els.body.classList.toggle("has-compare-bar", showBar);

    if (els.compareCount) {
      els.compareCount.textContent = String(count);
    }
    if (els.compareChips) {
      els.compareChips.innerHTML = state.comparedIds
        .map(function (id) {
          var proj = state.projectsById[id];
          var title = proj ? proj.title : id;
          return (
            '<span class="cmp-chip">' +
            '<span class="cmp-chip-name">' + escapeHtml(title) + "</span>" +
            '<button type="button" class="cmp-chip-remove" data-remove-compare="' +
            escapeHtml(id) +
            '" aria-label="移出对比 ' +
            escapeHtml(title) +
            '">×</button>' +
            "</span>"
          );
        })
        .join("");
    }
  }

  function getComparedProjects() {
    return state.comparedIds
      .map(function (id) {
        return state.projectsById[id];
      })
      .filter(Boolean);
  }

  function renderCompareRadarSvg(projects) {
    if (!els.compareChart) return;
    if (!projects.length) {
      els.compareChart.innerHTML = "";
      if (els.compareChartLegend) els.compareChartLegend.innerHTML = "";
      return;
    }

    var axes = projects[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var cx = 270;
    var cy = 170;
    var maxR = 104;
    var levels = [25, 50, 75, 100];
    var parts = [];

    // 背景网格多边形
    levels.forEach(function (lv) {
      var r = (maxR * lv) / 100;
      var pts = axes.map(function (_ax, i) {
        var ang = -Math.PI / 2 + (i * 2 * Math.PI) / axes.length;
        return (cx + r * Math.cos(ang)).toFixed(1) + "," + (cy + r * Math.sin(ang)).toFixed(1);
      });
      parts.push(
        '<polygon points="' +
          pts.join(" ") +
          '" fill="none" stroke="var(--border-strong)" stroke-width="1" stroke-opacity="0.65" />'
      );
      parts.push(
        '<text x="' +
          (cx + 4) +
          '" y="' +
          (cy - r + 12) +
          '" font-size="10" fill="var(--text-muted)">' +
          lv +
          "</text>"
      );
    });

    // 轴线与四维中文标签（防重叠与防截断留白）
    axes.forEach(function (ax, i) {
      var ang = -Math.PI / 2 + (i * 2 * Math.PI) / axes.length;
      var x2 = cx + maxR * Math.cos(ang);
      var y2 = cy + maxR * Math.sin(ang);
      parts.push(
        '<line x1="' +
          cx +
          '" y1="' +
          cy +
          '" x2="' +
          x2.toFixed(1) +
          '" y2="' +
          y2.toFixed(1) +
          '" stroke="var(--border-strong)" stroke-width="1" />'
      );

      var lx = cx + (maxR + 24) * Math.cos(ang);
      var ly = cy + (maxR + 22) * Math.sin(ang);
      var anchor = "middle";
      if (Math.cos(ang) > 0.35) {
        anchor = "start";
        lx += 4;
      } else if (Math.cos(ang) < -0.35) {
        anchor = "end";
        lx -= 4;
      }
      if (Math.sin(ang) < -0.5) ly -= 2;
      if (Math.sin(ang) > 0.5) ly += 10;

      parts.push(
        '<text x="' +
          lx.toFixed(1) +
          '" y="' +
          ly.toFixed(1) +
          '" text-anchor="' +
          anchor +
          '" font-size="13" font-weight="700" fill="var(--text-primary)">' +
          escapeHtml(ax) +
          "</text>"
      );
    });

    // 项目数据多边形与顶点
    projects.forEach(function (proj, pIdx) {
      var color = CHART_COLORS[pIdx % CHART_COLORS.length];
      var coords = axes.map(function (ax, i) {
        var score = Number(proj.metrics && proj.metrics[ax]) || 0;
        var r = (maxR * Math.max(0, Math.min(100, score))) / 100;
        var ang = -Math.PI / 2 + (i * 2 * Math.PI) / axes.length;
        return {
          x: cx + r * Math.cos(ang),
          y: cy + r * Math.sin(ang),
          score: score
        };
      });
      var polyPts = coords
        .map(function (c) {
          return c.x.toFixed(1) + "," + c.y.toFixed(1);
        })
        .join(" ");

      parts.push(
        '<polygon points="' +
          polyPts +
          '" fill="' +
          color +
          '" fill-opacity="0.18" stroke="' +
          color +
          '" stroke-width="2.4" stroke-linejoin="round" />'
      );
      coords.forEach(function (c) {
        parts.push(
          '<circle cx="' +
            c.x.toFixed(1) +
            '" cy="' +
            c.y.toFixed(1) +
            '" r="4.2" fill="' +
            color +
            '" stroke="var(--surface-card)" stroke-width="1.5" />'
        );
      });
    });

    els.compareChart.innerHTML = parts.join("");

    if (els.compareChartLegend) {
      els.compareChartLegend.innerHTML = projects
        .map(function (proj, pIdx) {
          var color = CHART_COLORS[pIdx % CHART_COLORS.length];
          return (
            '<span class="legend-item">' +
            '<span class="legend-swatch" style="background:' + color + '"></span>' +
            '<span>' + escapeHtml(proj.title) + "</span>" +
            "</span>"
          );
        })
        .join("");
    }
  }

  function renderCompareTable(projects) {
    if (!els.compareTable) return;
    if (!projects.length) {
      els.compareTable.innerHTML = "";
      return;
    }

    var axes = projects[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    var headCells = projects
      .map(function (p) {
        return "<th>" + escapeHtml(p.title) + "</th>";
      })
      .join("");

    var rows = [
      {
        label: "所属方向",
        cells: projects.map(function (p) {
          return escapeHtml(p.categoryLabel);
        })
      },
      {
        label: "参考周期",
        cells: projects.map(function (p) {
          return escapeHtml(p.durationHint);
        })
      },
      {
        label: "工程复杂度",
        cells: projects.map(function (p) {
          return escapeHtml(p.depthScore) + " / 100";
        })
      },
      {
        label: "适用场景",
        cells: projects.map(function (p) {
          return escapeHtml(p.scenario);
        })
      },
      {
        label: "核心交付物",
        cells: projects.map(function (p) {
          return (
            '<ul style="margin:0;padding-left:1.1rem">' +
            (p.deliverables || [])
              .map(function (d) {
                return "<li>" + escapeHtml(d) + "</li>";
              })
              .join("") +
            "</ul>"
          );
        })
      }
    ];

    axes.forEach(function (ax) {
      var maxScore = Math.max.apply(
        null,
        projects.map(function (p) {
          return Number(p.metrics && p.metrics[ax]) || 0;
        })
      );
      rows.push({
        label: ax,
        cells: projects.map(function (p) {
          var s = Number(p.metrics && p.metrics[ax]) || 0;
          var cls = projects.length > 1 && s === maxScore ? ' class="score-best"' : "";
          return "<span" + cls + ">" + s + " / 100</span>";
        })
      });
    });

    var bodyHtml = rows
      .map(function (r) {
        return (
          "<tr><th>" +
          escapeHtml(r.label) +
          "</th>" +
          r.cells
            .map(function (c) {
              return "<td>" + c + "</td>";
            })
            .join("") +
          "</tr>"
        );
      })
      .join("");

    els.compareTable.innerHTML =
      "<thead><tr><th>对比维度</th>" + headCells + "</tr></thead><tbody>" + bodyHtml + "</tbody>";
  }

  function renderCompareModal() {
    var projects = getComparedProjects();
    renderCompareRadarSvg(projects);
    renderCompareTable(projects);
  }

  function openCompareModal() {
    if (state.comparedIds.length === 0) return;
    state.modalOriginEl = document.activeElement;
    state.modalOpen = true;
    renderCompareModal();
    if (els.compareBackdrop) els.compareBackdrop.hidden = false;
    els.body.classList.add("modal-open");
    if (els.compareClose) {
      els.compareClose.focus();
    } else if (els.compareModal) {
      els.compareModal.focus();
    }
  }

  function closeCompareModal() {
    if (!state.modalOpen) return;
    state.modalOpen = false;
    if (els.compareBackdrop) els.compareBackdrop.hidden = true;
    els.body.classList.remove("modal-open");
    if (state.modalOriginEl && typeof state.modalOriginEl.focus === "function") {
      try {
        state.modalOriginEl.focus({ preventScroll: true });
      } catch (_e) {}
    }
    state.modalOriginEl = null;
  }

  function handleModalFocusTrap(e) {
    if (!state.modalOpen || e.key !== "Tab" || !els.compareModal) return;
    var focusables = els.compareModal.querySelectorAll(
      'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    );
    if (!focusables.length) return;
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

  /* ========================================================================
     9. 排期与预算测算工作台（14 周忙闲可视化 + 一键顺延连续空闲周）
     ======================================================================== */
  function findNearestFreeStartWeek(calendarWeeks, totalWeeks) {
    if (!Array.isArray(calendarWeeks) || totalWeeks <= 0) return null;
    var currentIdx = calendarWeeks.findIndex(function (w) {
      return w.week === state.plan.startWeek;
    });
    if (currentIdx < 0) currentIdx = 0;

    function isSpanFree(startIdx) {
      if (startIdx + totalWeeks > calendarWeeks.length) return false;
      for (var k = 0; k < totalWeeks; k++) {
        if (calendarWeeks[startIdx + k].busy) return false;
      }
      return true;
    }

    // 优先向后顺延寻找最近连续空闲周
    for (var i = currentIdx + 1; i < calendarWeeks.length; i++) {
      if (calendarWeeks[i].selectableAsStart && isSpanFree(i)) {
        return calendarWeeks[i];
      }
    }
    // 兜底检查从头开始的可选周（若向后已无可用连续窗口）
    for (var j = 0; j < currentIdx; j++) {
      if (calendarWeeks[j].selectableAsStart && isSpanFree(j)) {
        return calendarWeeks[j];
      }
    }
    return null;
  }

  function computeSelectedSpanWeekSet() {
    var cat = state.bootstrap && state.bootstrap.plannerCatalog;
    var set = {};
    if (!cat || !Array.isArray(cat.calendarWeeks)) return set;
    var weeks = cat.calendarWeeks;
    var startIdx = weeks.findIndex(function (w) {
      return w.week === state.plan.startWeek;
    });
    if (startIdx < 0) return set;
    var total = state.planResult ? state.planResult.totalWeeks : 2;
    for (var i = startIdx; i < Math.min(weeks.length, startIdx + total); i++) {
      set[weeks[i].week] = true;
    }
    return set;
  }

  function renderEstimatorControls() {
    if (!state.bootstrap || !state.bootstrap.plannerCatalog) return;
    var cat = state.bootstrap.plannerCatalog;

    if (els.estModeList) {
      els.estModeList.innerHTML = cat.modes
        .map(function (m) {
          var active = state.plan.modeId === m.id;
          return (
            '<button type="button" class="est-option-card" data-testid="est-type" data-mode="' +
            escapeHtml(m.id) +
            '" data-active="' +
            String(active) +
            '" aria-pressed="' +
            String(active) +
            '">' +
            '<span class="est-opt-title">' + escapeHtml(m.label) + "</span>" +
            '<span class="est-opt-meta">' +
            escapeHtml(m.baseWeeks) +
            " 周 · " +
            escapeHtml(m.baseMinK) +
            "k–" +
            escapeHtml(m.baseMaxK) +
            "k</span>" +
            '<span class="est-opt-desc">' + escapeHtml(m.description) + "</span>" +
            "</button>"
          );
        })
        .join("");
    }

    if (els.estAddonList) {
      els.estAddonList.innerHTML = cat.addons
        .map(function (a) {
          var active = state.plan.addonIds.indexOf(a.id) !== -1;
          return (
            '<button type="button" class="est-option-card addon-card" data-testid="est-addon" data-addon="' +
            escapeHtml(a.id) +
            '" data-active="' +
            String(active) +
            '" aria-pressed="' +
            String(active) +
            '">' +
            '<div>' +
            '<div class="est-opt-title">' + escapeHtml(a.label) + "</div>" +
            '<div class="est-opt-meta">+' +
            escapeHtml(a.addWeeks) +
            " 周 · +" +
            escapeHtml(a.addMinK) +
            "k–" +
            escapeHtml(a.addMaxK) +
            "k</div>" +
            "</div>" +
            '<span class="addon-check" aria-hidden="true">' +
            (active ? "✓" : "") +
            "</span>" +
            "</button>"
          );
        })
        .join("");
    }

    if (els.estScale) {
      els.estScale.innerHTML = cat.scales
        .map(function (s) {
          var active = state.plan.scaleId === s.id;
          var extra =
            (s.weekDelta > 0 ? "+" + s.weekDelta + "周 · " : "基准周期 · ") +
            s.priceMultiplier +
            "x";
          return (
            '<button type="button" class="est-option-card" data-scale="' +
            escapeHtml(s.id) +
            '" data-active="' +
            String(active) +
            '" aria-pressed="' +
            String(active) +
            '">' +
            '<span class="est-opt-title">' + escapeHtml(s.label) + "</span>" +
            '<span class="est-opt-meta">' + escapeHtml(extra) + "</span>" +
            "</button>"
          );
        })
        .join("");
    }

    renderWeekCalendar();
  }

  function renderWeekCalendar() {
    if (!els.estStartWeek || !state.bootstrap) return;
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks || [];
    var spanSet = computeSelectedSpanWeekSet();

    els.estStartWeek.innerHTML = weeks
      .map(function (w) {
        var isSelectedStart = w.week === state.plan.startWeek;
        var inSpan = Boolean(spanSet[w.week]);
        var classes = ["week-slot"];
        if (w.busy) classes.push("is-busy");
        if (inSpan) classes.push("is-in-span");
        if (!w.selectableAsStart) classes.push("is-horizon");

        var tagText = w.busy
          ? "已约满"
          : isSelectedStart
            ? "选定启动"
            : inSpan
              ? "排期占用"
              : w.selectableAsStart
                ? "空闲可选"
                : "后续窗口";

        if (w.selectableAsStart) {
          return (
            '<button type="button" class="' +
            classes.join(" ") +
            '" data-week="' +
            escapeHtml(w.week) +
            '" data-active="' +
            String(isSelectedStart) +
            '" aria-pressed="' +
            String(isSelectedStart) +
            '" title="' +
            escapeHtml(w.busy ? w.busyReason : w.label + "（可启动）") +
            '">' +
            '<span class="week-code">' + escapeHtml(w.week) + "</span>" +
            '<span class="week-label">' + escapeHtml(w.label) + "</span>" +
            '<span class="week-status-tag">' + escapeHtml(tagText) + "</span>" +
            "</button>"
          );
        }

        return (
          '<div class="' +
          classes.join(" ") +
          '" title="' +
          escapeHtml(w.busy ? w.busyReason : w.label + "（后续排期窗口）") +
          '">' +
          '<span class="week-code">' + escapeHtml(w.week) + "</span>" +
          '<span class="week-label">' + escapeHtml(w.label) + "</span>" +
          '<span class="week-status-tag">' + escapeHtml(tagText) + "</span>" +
          "</div>"
        );
      })
      .join("");
  }

  function renderPlanResult(res) {
    state.planResult = res;
    if (!res) return;

    if (els.estResult) {
      els.estResult.innerHTML =
        '<div class="est-kpi-row">' +
        '<div class="kpi-block">' +
        '<span class="kpi-label">预估总周期</span>' +
        '<span class="kpi-value">' + escapeHtml(res.totalWeeks) + " 周</span>" +
        "</div>" +
        '<div class="kpi-block">' +
        '<span class="kpi-label">参考预算区间</span>' +
        '<span class="kpi-value kpi-value-accent">¥ ' +
        escapeHtml(res.budgetMinK) +
        "k – " +
        escapeHtml(res.budgetMaxK) +
        "k</span>" +
        "</div>" +
        "</div>" +
        '<div class="est-window-line">' +
        "<strong>" + escapeHtml(res.modeLabel) + "</strong> · " +
        escapeHtml(res.scaleLabel) +
        " · 档期：" +
        escapeHtml(res.startWeekLabel) +
        " 至 " +
        escapeHtml(res.endWeekLabel) +
        "</div>";
    }

    if (els.estMilestones) {
      els.estMilestones.innerHTML = (res.milestones || [])
        .map(function (m) {
          return (
            '<li class="milestone-item">' +
            '<div class="milestone-top">' +
            '<span class="milestone-phase">' + escapeHtml(m.phase) + " · " + escapeHtml(m.weeks) + " 周</span>" +
            '<span class="milestone-span">' + escapeHtml(m.weekRangeLabel) + "</span>" +
            "</div>" +
            '<div class="milestone-name">' + escapeHtml(m.title) + "</div>" +
            '<div class="milestone-deliv">交付物：' + escapeHtml(m.deliverable) + "</div>" +
            "</li>"
          );
        })
        .join("");
    }

    // 冲突提示与一键顺延至连续空闲周
    if (els.estConflictBanner) {
      var hasConflict = Boolean(res.conflict && res.conflict.hasConflict);
      els.estConflictBanner.hidden = !hasConflict;
      if (hasConflict) {
        if (els.estConflictMsg) {
          els.estConflictMsg.textContent = res.conflict.message || "当前选定启动周与存量客户忙碌周重叠。";
        }
        var weeks = state.bootstrap ? state.bootstrap.plannerCatalog.calendarWeeks : [];
        var freeWeek = findNearestFreeStartWeek(weeks, res.totalWeeks);
        if (freeWeek && els.estAutoShiftBtn) {
          els.estAutoShiftBtn.hidden = false;
          els.estAutoShiftBtn.setAttribute("data-target-week", freeWeek.week);
          els.estAutoShiftBtn.textContent =
            "一键顺延至最近连续空闲周（" + freeWeek.label + "起）";
          if (els.estNoSlotMsg) els.estNoSlotMsg.hidden = true;
        } else {
          if (els.estAutoShiftBtn) els.estAutoShiftBtn.hidden = true;
          if (els.estNoSlotMsg) {
            els.estNoSlotMsg.hidden = false;
            els.estNoSlotMsg.textContent =
              "当前连续周期（" + res.totalWeeks + " 周）暂无无冲突连续空档，建议减少附加模块或调整规模档位。";
          }
        }
      }
    }

    renderWeekCalendar();
  }

  function runPlanEvaluation() {
    var token = nextChannelToken(channels.plan);
    if (els.estAsyncStatus) {
      els.estAsyncStatus.textContent = "测算更新中…";
      els.estAsyncStatus.classList.add("is-loading");
    }

    return API.evaluatePlan(
      {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      },
      { signal: token.signal }
    )
      .then(function (res) {
        if (token.seq !== channels.plan.seq) return;
        if (els.estAsyncStatus) {
          els.estAsyncStatus.textContent = "";
          els.estAsyncStatus.classList.remove("is-loading");
        }
        renderPlanResult(res);
      })
      .catch(function (err) {
        if (isAbortError(err) || token.seq !== channels.plan.seq) return;
        if (els.estAsyncStatus) {
          els.estAsyncStatus.textContent = "测算失败，请重试";
          els.estAsyncStatus.classList.remove("is-loading");
        }
      });
  }

  /* ========================================================================
     10. 详情阅读视图 + URL 路由 + 阅读进度 & 目录联动 + 焦点归位
     ======================================================================== */
  var scrollRafPending = false;

  function updateReadingProgressAndToc() {
    scrollRafPending = false;
    if (state.view !== "detail" || !state.detailTarget || state.detailTarget.type !== "article") {
      return;
    }
    var docEl = document.documentElement;
    var scrollTop = global.scrollY || docEl.scrollTop || 0;
    var maxScroll = Math.max(1, docEl.scrollHeight - global.innerHeight);
    var pct = Math.max(0, Math.min(100, (scrollTop / maxScroll) * 100));
    if (els.readProgressBar) {
      els.readProgressBar.style.width = pct.toFixed(1) + "%";
    }

    if (!els.detailBody || !els.articleToc) return;
    var headings = els.detailBody.querySelectorAll("h2[id]");
    if (!headings.length) return;
    var activeId = headings[0].id;
    for (var i = 0; i < headings.length; i++) {
      var rect = headings[i].getBoundingClientRect();
      if (rect.top <= 130) {
        activeId = headings[i].id;
      }
    }
    var links = els.articleToc.querySelectorAll("[data-toc-id]");
    links.forEach(function (link) {
      var match = link.getAttribute("data-toc-id") === activeId;
      link.classList.toggle("is-active", match);
      if (match) {
        link.setAttribute("aria-current", "location");
      } else {
        link.removeAttribute("aria-current");
      }
    });
  }

  function scheduleScrollUpdate() {
    if (state.view !== "detail" || scrollRafPending) return;
    scrollRafPending = true;
    global.requestAnimationFrame(updateReadingProgressAndToc);
  }

  function wrapDetailTables(containerEl) {
    if (!containerEl) return;
    var tables = containerEl.querySelectorAll("table");
    tables.forEach(function (tbl) {
      if (tbl.parentElement && tbl.parentElement.classList.contains("table-wrap")) return;
      var wrap = document.createElement("div");
      wrap.className = "table-wrap";
      tbl.parentNode.insertBefore(wrap, tbl);
      wrap.appendChild(tbl);
    });
  }

  function renderDetailContent(res) {
    state.detailData = res;
    if (!res || !res.item) return;

    if (res.type === "article") {
      var art = res.item;
      if (els.readProgressTrack) els.readProgressTrack.hidden = false;
      if (els.detailMeta) {
        els.detailMeta.innerHTML =
          '<span class="cat-badge">' + escapeHtml(art.category) + "</span>" +
          "<span>" + escapeHtml(art.date) + "</span>" +
          "<span>·</span>" +
          "<span>预计阅读 " + escapeHtml(art.readingMinutes) + " 分钟</span>";
      }
      if (els.detailTitle) els.detailTitle.textContent = art.title || "";
      if (els.detailSummary) els.detailSummary.textContent = art.summary || "";
      if (els.detailTags) {
        els.detailTags.innerHTML = (art.tags || [])
          .map(function (t) {
            return '<span class="tag-chip">' + escapeHtml(t) + "</span>";
          })
          .join("");
      }
      if (els.detailGrid) els.detailGrid.classList.remove("no-aside");
      if (els.detailAside) els.detailAside.hidden = false;

      if (els.detailBody) {
        els.detailBody.innerHTML = art.bodyHtml || "";
        wrapDetailTables(els.detailBody);
      }
      if (els.articleToc) {
        els.articleToc.innerHTML = (art.toc || [])
          .map(function (item, idx) {
            return (
              '<a class="toc-link' +
              (idx === 0 ? " is-active" : "") +
              '" href="#' +
              escapeHtml(item.id) +
              '" data-toc-id="' +
              escapeHtml(item.id) +
              '">' +
              escapeHtml(item.title) +
              "</a>"
            );
          })
          .join("");
      }
      if (els.detailPager) {
        els.detailPager.hidden = false;
        if (art.prevArticle && els.articlePrev && els.prevArticleTitle) {
          els.articlePrev.setAttribute("data-id", art.prevArticle.id);
          els.prevArticleTitle.textContent = art.prevArticle.title;
        }
        if (art.nextArticle && els.articleNext && els.nextArticleTitle) {
          els.articleNext.setAttribute("data-id", art.nextArticle.id);
          els.nextArticleTitle.textContent = art.nextArticle.title;
        }
      }
      scheduleScrollUpdate();
    } else if (res.type === "project") {
      var proj = res.item;
      if (els.readProgressTrack) els.readProgressTrack.hidden = true;
      if (els.detailMeta) {
        els.detailMeta.innerHTML =
          '<span class="cat-badge">' + escapeHtml(proj.categoryLabel) + "</span>" +
          "<span>" + escapeHtml(proj.date) + "</span>" +
          "<span>·</span>" +
          "<span>" + escapeHtml(proj.durationHint) + "</span>" +
          "<span>·</span>" +
          "<span>工程复杂度 " + escapeHtml(proj.depthScore) + " / 100</span>";
      }
      if (els.detailTitle) els.detailTitle.textContent = proj.title || "";
      if (els.detailSummary) els.detailSummary.textContent = proj.summary || "";
      if (els.detailTags) {
        els.detailTags.innerHTML = (proj.tags || [])
          .map(function (t) {
            return '<span class="tag-chip">' + escapeHtml(t) + "</span>";
          })
          .join("");
      }
      if (els.detailGrid) els.detailGrid.classList.add("no-aside");
      if (els.detailAside) els.detailAside.hidden = true;
      if (els.detailPager) els.detailPager.hidden = true;

      if (els.detailBody) {
        var paras = (proj.detailParagraphs || [])
          .map(function (p) {
            return "<p>" + escapeHtml(p) + "</p>";
          })
          .join("");
        var delivs = (proj.deliverables || [])
          .map(function (d) {
            return "<li>" + escapeHtml(d) + "</li>";
          })
          .join("");
        var metricsRows = (proj.metricList || [])
          .map(function (m) {
            return "<tr><td>" + escapeHtml(m.axis) + "</td><td><strong>" + escapeHtml(m.score) + " / 100</strong></td></tr>";
          })
          .join("");

        els.detailBody.innerHTML =
          '<div class="proj-detail-box"><h3>适用客户与痛点场景</h3><p>' +
          escapeHtml(proj.scenario) +
          "</p></div>" +
          "<h2>方案背景与设计拆解</h2>" +
          paras +
          '<div class="proj-detail-box"><h3>架构要点</h3><p>' +
          escapeHtml(proj.architectureNotes) +
          "</p></div>" +
          "<h2>标准交付清单</h2><ul>" +
          delivs +
          "</ul>" +
          '<h2>能力维度评估</h2><div class="table-wrap"><table><thead><tr><th>评估维度</th><th>指标评分</th></tr></thead><tbody>' +
          metricsRows +
          "</tbody></table></div>";
      }
    }
  }

  function loadDetail(type, id) {
    var token = nextChannelToken(channels.detail);
    if (els.detailAsyncStatus) {
      els.detailAsyncStatus.textContent = "加载全文中…";
    }
    return API.getDetail({ type: type, id: id }, { signal: token.signal })
      .then(function (res) {
        if (token.seq !== channels.detail.seq) return;
        if (els.detailAsyncStatus) els.detailAsyncStatus.textContent = "";
        renderDetailContent(res);
      })
      .catch(function (err) {
        if (isAbortError(err) || token.seq !== channels.detail.seq) return;
        if (els.detailAsyncStatus) els.detailAsyncStatus.textContent = "";
        if (els.detailTitle) els.detailTitle.textContent = "内容加载失败";
        if (els.detailBody) {
          els.detailBody.innerHTML =
            '<div class="form-error" role="alert">' +
            escapeHtml((err && err.message) || "无法加载该详情条目") +
            "</div>";
        }
      });
  }

  function showDetailView(type, id, options) {
    var opts = options || {};
    if (state.view === "list") {
      state.savedListScrollY = global.scrollY || 0;
      if (opts.triggerSelector) {
        state.lastTriggerSelector = opts.triggerSelector;
      }
    }
    state.view = "detail";
    state.detailTarget = { type: type, id: id };

    if (els.workbenchView) els.workbenchView.hidden = true;
    if (els.detailView) els.detailView.hidden = false;
    renderCompareBar();

    var targetHash = "#/detail/" + encodeURIComponent(type) + "/" + encodeURIComponent(id);
    if (!opts.fromHistory && global.location.hash !== targetHash) {
      try {
        global.history.pushState({ view: "detail", type: type, id: id }, "", targetHash);
      } catch (_e) {
        global.location.hash = targetHash;
      }
    }

    global.scrollTo(0, 0);
    loadDetail(type, id);
  }

  function returnToListView(options) {
    var opts = options || {};
    state.view = "list";
    state.detailTarget = null;
    if (els.detailView) els.detailView.hidden = true;
    if (els.workbenchView) els.workbenchView.hidden = false;
    if (els.readProgressTrack) els.readProgressTrack.hidden = true;
    renderCompareBar();

    // 不盲目调用 history.back()，确保从直链分享或连续切篇后始终稳健回到列表
    if (!opts.fromHistory && global.location.hash !== "#/" && global.location.hash !== "") {
      try {
        global.history.pushState({ view: "list" }, "", "#/");
      } catch (_e) {
        global.location.hash = "#/";
      }
    }

    var restoreY = state.savedListScrollY || 0;
    var triggerSel = state.lastTriggerSelector;
    global.requestAnimationFrame(function () {
      global.scrollTo(0, restoreY);
      if (triggerSel) {
        var originBtn = document.querySelector(triggerSel);
        if (originBtn && typeof originBtn.focus === "function") {
          try {
            originBtn.focus({ preventScroll: true });
          } catch (_e) {}
        }
      }
    });
  }

  function parseDetailHash(hashStr) {
    var m = /^#\/detail\/(project|article)\/([^/?#]+)/.exec(hashStr || "");
    if (!m) return null;
    return {
      type: decodeURIComponent(m[1]),
      id: decodeURIComponent(m[2])
    };
  }

  function syncRouteFromLocation() {
    var parsed = parseDetailHash(global.location.hash);
    if (parsed) {
      showDetailView(parsed.type, parsed.id, { fromHistory: true });
    } else if (state.view === "detail") {
      returnToListView({ fromHistory: true });
    }
  }

  /* ========================================================================
     11. 非破坏性方案带入 + 合作咨询单即时校验 + 503 容错恢复
     ======================================================================== */
  var WORKBENCH_BLOCK_RE = /\n*【工作台关联方案】[\s\S]*?【\/工作台关联方案】\n*/g;

  function buildWorkbenchSummaryBlock(planRes, comparedProjects) {
    var lines = ["【工作台关联方案】"];
    if (comparedProjects.length > 0) {
      lines.push(
        "参考对比方案：" +
          comparedProjects
            .map(function (p) {
              return p.title;
            })
            .join(" / ")
      );
    }
    if (planRes) {
      var addonText =
        planRes.addonLabels && planRes.addonLabels.length > 0
          ? " + " + planRes.addonLabels.join("、")
          : "";
      lines.push(
        "意向排期：" +
          planRes.modeLabel +
          addonText +
          "（" +
          planRes.scaleLabel +
          "）"
      );
      lines.push(
        "周期与预算：" +
          planRes.startWeekLabel +
          "启动，共 " +
          planRes.totalWeeks +
          " 周（至 " +
          planRes.endWeekLabel +
          "），参考预算 " +
          planRes.budgetMinK +
          "k–" +
          planRes.budgetMaxK +
          "k"
      );
      if (planRes.conflict && planRes.conflict.hasConflict) {
        lines.push("⚠ 当前存在档期冲突：" + planRes.conflict.message);
      }
    }
    lines.push("【/工作台关联方案】");
    return lines.join("\n");
  }

  function mergeWorkbenchIntoMessage(existingMsg, block) {
    var base = String(existingMsg || "").replace(WORKBENCH_BLOCK_RE, "\n").trim();
    if (!base) {
      return block;
    }
    var combined = base + "\n\n" + block;
    if (combined.length <= 500) {
      return combined;
    }
    // 若合计超过 500 字，保留用户手写正文并精简方案附件为单行紧凑摘要
    var compactLines = block
      .split("\n")
      .filter(function (line) {
        return line.indexOf("⚠") === -1;
      })
      .join("｜")
      .replace("【工作台关联方案】｜", "【工作台关联方案】")
      .replace("｜【/工作台关联方案】", "【/工作台关联方案】");
    var compactCombined = base + "\n\n" + compactLines;
    return compactCombined;
  }

  function persistContactDraft() {
    savePersistedState({
      contactDraft: {
        name: state.contact.name,
        email: state.contact.email,
        message: state.contact.message,
        attachedPlan: state.contact.attachedPlan,
        attachedComparedIds: state.contact.attachedComparedIds
      }
    });
  }

  function renderAttachedContext() {
    if (!els.contactAttachedBox || !els.contactAttachedChips) return;
    var hasPlan = Boolean(state.contact.attachedPlan);
    var cmpIds = state.contact.attachedComparedIds || [];
    if (!hasPlan && cmpIds.length === 0) {
      els.contactAttachedBox.hidden = true;
      return;
    }

    els.contactAttachedBox.hidden = false;
    var chips = [];
    cmpIds.forEach(function (id) {
      var proj = state.projectsById[id];
      chips.push(
        '<span class="attached-chip">对比方案：' + escapeHtml(proj ? proj.title : id) + "</span>"
      );
    });
    if (hasPlan) {
      var p = state.contact.attachedPlan;
      var label =
        (state.planResult && state.planResult.modeId === p.modeId && state.planResult.startWeek === p.startWeek)
          ? state.planResult.modeLabel + " · " + state.planResult.startWeekLabel + "起（" + state.planResult.totalWeeks + "周）"
          : "排期方案：" + p.modeId + " · " + p.startWeek;
      chips.push('<span class="attached-chip">' + escapeHtml(label) + "</span>");
    }
    els.contactAttachedChips.innerHTML = chips.join("");

    if (els.contactAttachedConflict) {
      var isConflict = false;
      if (hasPlan && state.bootstrap) {
        var weeks = state.bootstrap.plannerCatalog.calendarWeeks || [];
        var startIdx = weeks.findIndex(function (w) {
          return w.week === state.contact.attachedPlan.startWeek;
        });
        var tot = state.contact.attachedPlan.totalWeeks || 2;
        if (startIdx >= 0) {
          if (startIdx + tot > weeks.length) isConflict = true;
          for (var i = startIdx; i < Math.min(weeks.length, startIdx + tot); i++) {
            if (weeks[i].busy) isConflict = true;
          }
        }
      }
      els.contactAttachedConflict.hidden = !isConflict;
    }
  }

  function applyWorkbenchToContact() {
    var comparedProjects = getComparedProjects();
    var planSnap = {
      modeId: state.plan.modeId,
      addonIds: state.plan.addonIds.slice(),
      scaleId: state.plan.scaleId,
      startWeek: state.plan.startWeek,
      totalWeeks: state.planResult ? state.planResult.totalWeeks : undefined
    };

    state.contact.attachedPlan = planSnap;
    state.contact.attachedComparedIds = state.comparedIds.slice();

    var block = buildWorkbenchSummaryBlock(state.planResult, comparedProjects);
    var merged = mergeWorkbenchIntoMessage(els.contactMessage ? els.contactMessage.value : state.contact.message, block);

    state.contact.message = merged;
    if (els.contactMessage) {
      els.contactMessage.value = merged;
    }

    updateCharCounter();
    persistContactDraft();
    renderAttachedContext();
    revalidateErrorOnEdit("message");

    if (els.estApplyFeedback) {
      if (state.planResult && state.planResult.conflict && state.planResult.conflict.hasConflict) {
        els.estApplyFeedback.textContent = "已带入咨询表单（请注意：当前排期含忙碌冲突，建议先点击上方顺延按钮）。";
      } else {
        els.estApplyFeedback.textContent = "已非破坏性带入下方咨询表单，您原有留言内容已完整保留。";
      }
    }

    var contactEl = document.getElementById("contact-section");
    if (contactEl && typeof contactEl.scrollIntoView === "function") {
      contactEl.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  }

  function validateField(field, val) {
    var trimmed = String(val || "").trim();
    if (field === "name") {
      if (!trimmed || trimmed.length > 60) {
        return "请填写有效的姓名或团队称呼（1～60 字）。";
      }
      return "";
    }
    if (field === "email") {
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(trimmed)) {
        return "请填写格式正确的回复邮箱地址。";
      }
      return "";
    }
    if (field === "message") {
      if (trimmed.length < 10 || trimmed.length > 500) {
        return "合作留言需在 10～500 字之间（当前 " + trimmed.length + " 字）。";
      }
      return "";
    }
    return "";
  }

  function showFormError(msg, field) {
    state.contact.errorMessage = msg;
    state.contact.errorField = field || null;
    if (els.contactError) {
      els.contactError.textContent = msg;
      els.contactError.hidden = !msg;
    }
    [
      { key: "name", el: els.contactName },
      { key: "email", el: els.contactEmail },
      { key: "message", el: els.contactMessage }
    ].forEach(function (pair) {
      if (!pair.el) return;
      if (field && pair.key === field) {
        pair.el.setAttribute("aria-invalid", "true");
      } else {
        pair.el.removeAttribute("aria-invalid");
      }
    });
  }

  function clearFormError() {
    state.contact.errorMessage = "";
    state.contact.errorField = null;
    if (els.contactError) {
      els.contactError.textContent = "";
      els.contactError.hidden = true;
    }
    [els.contactName, els.contactEmail, els.contactMessage].forEach(function (el) {
      if (el) el.removeAttribute("aria-invalid");
    });
  }

  function revalidateErrorOnEdit(editedField) {
    if (!state.contact.errorMessage) return;
    // 若之前出错的就是当前字段（或未指定单字段），检查是否已改正
    if (!state.contact.errorField || state.contact.errorField === editedField) {
      var val =
        editedField === "name"
          ? state.contact.name
          : editedField === "email"
            ? state.contact.email
            : state.contact.message;
      if (!validateField(editedField, val)) {
        clearFormError();
      }
    }
  }

  function updateCharCounter() {
    if (!els.contactCharCount) return;
    var len = String(state.contact.message || "").trim().length;
    els.contactCharCount.textContent = len + " / 500 字";
    els.contactCharCount.classList.toggle("is-over", len > 500);
  }

  function renderReceipt(receipt) {
    state.contact.receipt = receipt;
    if (!els.contactReceipt) return;
    if (!receipt) {
      els.contactReceipt.hidden = true;
      return;
    }
    els.contactReceipt.hidden = false;
    if (els.receiptIdText) els.receiptIdText.textContent = receipt.inquiryId || "";
    if (els.receiptMetaText) {
      els.receiptMetaText.textContent =
        "受理时间：" + (receipt.receivedAt || "") + " · 顾问邮箱：" + (receipt.recipientEmail || "");
    }
    if (els.receiptSummaryText) {
      els.receiptSummaryText.textContent = receipt.formattedSummary || "";
    }
    if (els.contactCopy) {
      els.contactCopy.textContent = "复制回执摘要";
    }
  }

  function handleContactSubmit(e) {
    e.preventDefault();
    if (state.contact.isSubmitting) return;

    state.contact.name = els.contactName ? els.contactName.value : "";
    state.contact.email = els.contactEmail ? els.contactEmail.value : "";
    state.contact.message = els.contactMessage ? els.contactMessage.value : "";
    persistContactDraft();

    var fields = [
      { key: "name", val: state.contact.name, el: els.contactName },
      { key: "email", val: state.contact.email, el: els.contactEmail },
      { key: "message", val: state.contact.message, el: els.contactMessage }
    ];
    for (var i = 0; i < fields.length; i++) {
      var errText = validateField(fields[i].key, fields[i].val);
      if (errText) {
        showFormError(errText, fields[i].key);
        if (fields[i].el) fields[i].el.focus();
        return;
      }
    }

    state.contact.isSubmitting = true;
    if (els.contactSubmit) {
      els.contactSubmit.disabled = true;
      els.contactSubmit.textContent = "正在提交咨询…";
    }

    var payload = {
      name: state.contact.name,
      email: state.contact.email,
      message: state.contact.message,
      comparedProjectIds: state.contact.attachedComparedIds.length
        ? state.contact.attachedComparedIds.slice()
        : state.comparedIds.slice()
    };
    if (state.contact.attachedPlan) {
      payload.planSnapshot = {
        modeId: state.contact.attachedPlan.modeId,
        addonIds: state.contact.attachedPlan.addonIds || [],
        scaleId: state.contact.attachedPlan.scaleId,
        startWeek: state.contact.attachedPlan.startWeek
      };
    }

    API.submitInquiry(payload)
      .then(function (receipt) {
        clearFormError();
        renderReceipt(receipt);
        // 仅在提交成功落盘后清空待发草稿，避免下次刷新重复残留
        savePersistedState({ contactDraft: null });
        if (els.draftStatus) {
          els.draftStatus.textContent = "咨询单已生成回执（输入内容已保留供对照）";
        }
        showToast("提交成功！回执单号：" + receipt.inquiryId);
      })
      .catch(function (err) {
        var msg = (err && err.message) || "提交失败，请检查输入后重试。";
        var field = err && err.field ? err.field : null;
        showFormError(msg, field);
        if (err && err.code === "SERVICE_BUSY") {
          showToast("网关瞬时繁忙（503），内容已保留，请直接点击重试");
        }
      })
      .finally(function () {
        state.contact.isSubmitting = false;
        if (els.contactSubmit) {
          els.contactSubmit.disabled = false;
          els.contactSubmit.textContent =
            state.contact.errorMessage && state.contact.errorMessage.indexOf("503") !== -1
              ? "重新提交咨询单"
              : "提交合作咨询单";
        }
      });
  }

  function copyReceiptSummary() {
    if (!state.contact.receipt || !state.contact.receipt.formattedSummary) return;
    var text = state.contact.receipt.formattedSummary;

    // 同步/100ms 内瞬时反馈，不等待异步剪贴板权限定时
    if (els.contactCopy) {
      els.contactCopy.textContent = "✓ 已复制回执";
      setTimeout(function () {
        if (els.contactCopy) els.contactCopy.textContent = "复制回执摘要";
      }, 2200);
    }

    function fallbackCopy() {
      try {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.left = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      } catch (_e) {}
    }

    if (global.navigator && global.navigator.clipboard && typeof global.navigator.clipboard.writeText === "function") {
      global.navigator.clipboard.writeText(text).catch(fallbackCopy);
    } else {
      fallbackCopy();
    }
    showToast("已复制咨询回执摘要");
  }

  /* ========================================================================
     12. 事件绑定与初始化启动
     ======================================================================== */
  var searchDebounceTimer = null;

  function bindEvents() {
    // 主题切换
    if (els.themeToggle) {
      els.themeToggle.addEventListener("click", function () {
        applyTheme(state.theme === "dark" ? "light" : "dark");
      });
    }

    // 撤销 / 重做按钮与键盘快捷键（不劫持输入框内原生撤回）
    if (els.undoBtn) els.undoBtn.addEventListener("click", undoWorkbench);
    if (els.redoBtn) els.redoBtn.addEventListener("click", redoWorkbench);

    document.addEventListener("keydown", function (e) {
      if (state.modalOpen && e.key === "Escape") {
        e.preventDefault();
        closeCompareModal();
        return;
      }
      handleModalFocusTrap(e);

      if (isEditableElement(e.target) || isEditableElement(document.activeElement)) {
        return;
      }

      var mod = e.ctrlKey || e.metaKey;
      if (!mod) return;
      var k = String(e.key || "").toLowerCase();
      if (k === "z" && !e.shiftKey) {
        if (state.history.past.length > 0) {
          e.preventDefault();
          undoWorkbench();
        }
      } else if ((k === "z" && e.shiftKey) || (k === "y" && !e.shiftKey)) {
        if (state.history.future.length > 0) {
          e.preventDefault();
          redoWorkbench();
        }
      }
    });

    // 搜索框（防抖 + 即时清空按钮）
    if (els.searchInput) {
      els.searchInput.addEventListener("input", function () {
        var val = els.searchInput.value;
        state.filters.query = val;
        if (els.searchClearBtn) els.searchClearBtn.hidden = !val;
        savePersistedState({ filters: state.filters });
        if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
        searchDebounceTimer = setTimeout(function () {
          runCatalogQuery();
        }, 120);
      });
    }

    if (els.searchClearBtn) {
      els.searchClearBtn.addEventListener("click", function () {
        state.filters.query = "";
        if (els.searchInput) {
          els.searchInput.value = "";
          els.searchInput.focus();
        }
        els.searchClearBtn.hidden = true;
        savePersistedState({ filters: state.filters });
        if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
        runCatalogQuery();
      });
    }

    // 分类胶囊
    if (els.categoryFilter) {
      els.categoryFilter.addEventListener("click", function (e) {
        var btn = e.target.closest('[data-testid="category-option"]');
        if (!btn) return;
        var cat = btn.getAttribute("data-category") || "all";
        if (state.filters.category === cat) return;
        state.filters.category = cat;
        syncCategoryButtonsUI();
        savePersistedState({ filters: state.filters });
        runCatalogQuery();
      });
    }

    // 只看已收藏
    if (els.favoriteFilter) {
      els.favoriteFilter.addEventListener("click", function () {
        state.filters.favoritesOnly = !state.filters.favoritesOnly;
        updateFavoriteFilterUI();
        savePersistedState({ filters: state.filters });
        runCatalogQuery();
      });
    }

    // 排序
    if (els.sortControl) {
      els.sortControl.addEventListener("change", function () {
        state.filters.sortBy = els.sortControl.value || "featured";
        savePersistedState({ filters: state.filters });
        runCatalogQuery();
      });
    }

    // 空状态建议词与一键重置
    if (els.emptyState) {
      els.emptyState.addEventListener("click", function (e) {
        var sugg = e.target.closest("[data-suggest]");
        if (sugg) {
          var kw = sugg.getAttribute("data-suggest") || "";
          state.filters.query = kw;
          state.filters.category = "all";
          state.filters.favoritesOnly = false;
          if (els.searchInput) els.searchInput.value = kw;
          if (els.searchClearBtn) els.searchClearBtn.hidden = !kw;
          syncCategoryButtonsUI();
          updateFavoriteFilterUI();
          savePersistedState({ filters: state.filters });
          runCatalogQuery();
        }
      });
    }
    if (els.emptyResetBtn) els.emptyResetBtn.addEventListener("click", resetAllFilters);
    if (els.projResetInline) els.projResetInline.addEventListener("click", resetAllFilters);
    if (els.artResetInline) els.artResetInline.addEventListener("click", resetAllFilters);

    // 项目卡片事件委托（详情 / 收藏 / 对比）
    if (els.projectList) {
      els.projectList.addEventListener("click", function (e) {
        var favBtn = e.target.closest('[data-testid="favorite-btn"]');
        if (favBtn) {
          var fid = favBtn.getAttribute("data-id");
          var fIdx = state.favorites.indexOf(fid);
          if (fIdx === -1) state.favorites.push(fid);
          else state.favorites.splice(fIdx, 1);
          savePersistedState({ favorites: state.favorites });
          updateFavoriteFilterUI();
          if (state.filters.favoritesOnly) {
            runCatalogQuery();
          } else {
            renderCatalogLists();
          }
          return;
        }

        var cmpBtn = e.target.closest('[data-testid="compare-toggle"]');
        if (cmpBtn) {
          toggleCompareProject(cmpBtn.getAttribute("data-id"));
          return;
        }

        var openBtn = e.target.closest('[data-testid="project-open"]');
        if (openBtn) {
          var pid = openBtn.getAttribute("data-id");
          showDetailView("project", pid, {
            triggerSelector: '[data-testid="project-card"][data-id="' + pid + '"] [data-testid="project-open"]'
          });
        }
      });
    }

    // 文章卡片事件委托
    if (els.articleList) {
      els.articleList.addEventListener("click", function (e) {
        var openBtn = e.target.closest('[data-testid="article-open"]');
        var card = e.target.closest('[data-testid="article-card"]');
        if (!openBtn && !card) return;
        var aid = (openBtn || card).getAttribute("data-id");
        if (!aid) return;
        showDetailView("article", aid, {
          triggerSelector: '[data-testid="article-card"][data-id="' + aid + '"] [data-testid="article-open"]'
        });
      });
    }

    // 底部对比栏与模态弹窗
    if (els.compareChips) {
      els.compareChips.addEventListener("click", function (e) {
        var rm = e.target.closest("[data-remove-compare]");
        if (rm) toggleCompareProject(rm.getAttribute("data-remove-compare"));
      });
    }
    if (els.compareClear) {
      els.compareClear.addEventListener("click", function () {
        if (!state.comparedIds.length) return;
        commitWorkbenchChange(function () {
          state.comparedIds = [];
        });
        renderCatalogLists();
        renderCompareBar();
      });
    }
    if (els.compareOpen) els.compareOpen.addEventListener("click", openCompareModal);
    if (els.compareClose) els.compareClose.addEventListener("click", closeCompareModal);
    if (els.compareBackdrop) {
      els.compareBackdrop.addEventListener("click", function (e) {
        if (e.target === els.compareBackdrop) closeCompareModal();
      });
    }

    // 详情视图返回、目录跳转、上下篇切换
    if (els.detailBack) {
      els.detailBack.addEventListener("click", function () {
        returnToListView();
      });
    }
    if (els.articleToc) {
      els.articleToc.addEventListener("click", function (e) {
        var link = e.target.closest("[data-toc-id]");
        if (!link) return;
        e.preventDefault();
        var tid = link.getAttribute("data-toc-id");
        var targetHeading = document.getElementById(tid);
        if (targetHeading && typeof targetHeading.scrollIntoView === "function") {
          targetHeading.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      });
    }
    if (els.articlePrev) {
      els.articlePrev.addEventListener("click", function () {
        var pid = els.articlePrev.getAttribute("data-id");
        if (pid) showDetailView("article", pid);
      });
    }
    if (els.articleNext) {
      els.articleNext.addEventListener("click", function () {
        var nid = els.articleNext.getAttribute("data-id");
        if (nid) showDetailView("article", nid);
      });
    }

    global.addEventListener("scroll", scheduleScrollUpdate, { passive: true });
    global.addEventListener("popstate", syncRouteFromLocation);
    global.addEventListener("hashchange", syncRouteFromLocation);

    // 顶栏导航锚点（若处于详情页先返回列表再滚动）
    document.querySelectorAll("[data-nav-target]").forEach(function (navLink) {
      navLink.addEventListener("click", function (e) {
        var targetId = navLink.getAttribute("data-nav-target");
        if (state.view === "detail") {
          e.preventDefault();
          returnToListView();
          setTimeout(function () {
            var el = document.getElementById(targetId);
            if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
          }, 40);
        }
      });
    });

    // 排期规划台交互
    if (els.estModeList) {
      els.estModeList.addEventListener("click", function (e) {
        var btn = e.target.closest('[data-testid="est-type"]');
        if (!btn) return;
        var modeId = btn.getAttribute("data-mode");
        if (!modeId || state.plan.modeId === modeId) return;
        commitWorkbenchChange(function () {
          state.plan.modeId = modeId;
        });
        renderEstimatorControls();
        runPlanEvaluation();
      });
    }

    if (els.estAddonList) {
      els.estAddonList.addEventListener("click", function (e) {
        var btn = e.target.closest('[data-testid="est-addon"]');
        if (!btn) return;
        var addonId = btn.getAttribute("data-addon");
        if (!addonId) return;
        commitWorkbenchChange(function () {
          var idx = state.plan.addonIds.indexOf(addonId);
          if (idx === -1) state.plan.addonIds.push(addonId);
          else state.plan.addonIds.splice(idx, 1);
        });
        renderEstimatorControls();
        runPlanEvaluation();
      });
    }

    if (els.estScale) {
      els.estScale.addEventListener("click", function (e) {
        var btn = e.target.closest("[data-scale]");
        if (!btn) return;
        var scaleId = btn.getAttribute("data-scale");
        if (!scaleId || state.plan.scaleId === scaleId) return;
        commitWorkbenchChange(function () {
          state.plan.scaleId = scaleId;
        });
        renderEstimatorControls();
        runPlanEvaluation();
      });
    }

    if (els.estStartWeek) {
      els.estStartWeek.addEventListener("click", function (e) {
        var btn = e.target.closest("button[data-week]");
        if (!btn) return;
        var wk = btn.getAttribute("data-week");
        if (!wk || state.plan.startWeek === wk) return;
        commitWorkbenchChange(function () {
          state.plan.startWeek = wk;
        });
        renderEstimatorControls();
        runPlanEvaluation();
      });
    }

    if (els.estAutoShiftBtn) {
      els.estAutoShiftBtn.addEventListener("click", function () {
        var targetWeek = els.estAutoShiftBtn.getAttribute("data-target-week");
        if (!targetWeek) return;
        commitWorkbenchChange(function () {
          state.plan.startWeek = targetWeek;
        });
        renderEstimatorControls();
        runPlanEvaluation();
        showToast("已顺延至最近连续空闲周：" + targetWeek);
      });
    }

    if (els.estReset) {
      els.estReset.addEventListener("click", function () {
        if (!state.bootstrap || !state.bootstrap.defaultPlan) return;
        var def = state.bootstrap.defaultPlan;
        commitWorkbenchChange(function () {
          state.plan = {
            modeId: def.modeId,
            addonIds: (def.addonIds || []).slice(),
            scaleId: def.scaleId,
            startWeek: def.startWeek
          };
        });
        renderEstimatorControls();
        runPlanEvaluation();
        showToast("已重置排期与预算为默认配置");
      });
    }

    if (els.estApplyBtn) {
      els.estApplyBtn.addEventListener("click", applyWorkbenchToContact);
    }

    // 咨询表单输入、即时消错、同步与提交
    if (els.contactName) {
      els.contactName.value = state.contact.name;
      els.contactName.addEventListener("input", function () {
        state.contact.name = els.contactName.value;
        persistContactDraft();
        revalidateErrorOnEdit("name");
      });
    }
    if (els.contactEmail) {
      els.contactEmail.value = state.contact.email;
      els.contactEmail.addEventListener("input", function () {
        state.contact.email = els.contactEmail.value;
        persistContactDraft();
        revalidateErrorOnEdit("email");
      });
    }
    if (els.contactMessage) {
      els.contactMessage.value = state.contact.message;
      updateCharCounter();
      els.contactMessage.addEventListener("input", function () {
        state.contact.message = els.contactMessage.value;
        updateCharCounter();
        persistContactDraft();
        revalidateErrorOnEdit("message");
      });
    }

    if (els.contactSyncLatest) {
      els.contactSyncLatest.addEventListener("click", applyWorkbenchToContact);
    }
    if (els.contactForm) {
      els.contactForm.addEventListener("submit", handleContactSubmit);
    }
    if (els.contactCopy) {
      els.contactCopy.addEventListener("click", copyReceiptSummary);
    }
    if (els.contactNewBtn) {
      els.contactNewBtn.addEventListener("click", function () {
        state.contact.name = "";
        state.contact.email = "";
        state.contact.message = "";
        state.contact.attachedPlan = null;
        state.contact.attachedComparedIds = [];
        if (els.contactName) els.contactName.value = "";
        if (els.contactEmail) els.contactEmail.value = "";
        if (els.contactMessage) els.contactMessage.value = "";
        updateCharCounter();
        renderAttachedContext();
        clearFormError();
        renderReceipt(null);
        savePersistedState({ contactDraft: null });
        if (els.draftStatus) els.draftStatus.textContent = "草稿已自动本地留存";
      });
    }
  }

  /* ========================================================================
     13. 应用启动入口
     ======================================================================== */
  function bootstrapApp() {
    applyTheme(state.theme);
    bindEvents();
    updateHistoryButtons();
    renderAttachedContext();

    API.getBootstrap()
      .then(function (data) {
        renderBootstrap(data);
        renderAttachedContext();
        return Promise.all([runCatalogQuery(), runPlanEvaluation()]);
      })
      .then(function () {
        var initialDetail = parseDetailHash(global.location.hash);
        if (initialDetail) {
          showDetailView(initialDetail.type, initialDetail.id, { fromHistory: true });
        }
      });
  }

  bootstrapApp();
})(window);

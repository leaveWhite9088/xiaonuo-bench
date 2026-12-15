/* ==========================================================================
   林澈顾问工作台 · 状态架构、异步防竞态与交互控制逻辑 (app.js)
   经典脚本模式（兼容 file:// 离线打开） · 对接只读 window.LincheMockAPI
   ========================================================================== */
(function initLincheWorkbench() {
  "use strict";

  const STORAGE_KEYS = {
    theme: "linche_workbench_theme_v1",
    favorites: "linche_workbench_favs_v1",
    compared: "linche_workbench_cmp_v1",
    plan: "linche_workbench_plan_v1",
    draft: "linche_workbench_draft_v1"
  };

  const SUMMARY_BLOCK_START = "--- 工作台选型与排期 ---";
  const SUMMARY_BLOCK_END = "--- 方案摘要结束 ---";
  const MAX_COMPARE = 3;
  const MAX_HISTORY = 40;

  /* === 1. 本地存储与异步通道工厂（AbortController + 单调递增请求序号锁） === */
  function readStorageJson(key, fallback) {
    try {
      const raw = localStorage.getItem(key);
      if (!raw) return fallback;
      const parsed = JSON.parse(raw);
      return parsed ?? fallback;
    } catch (_e) {
      return fallback;
    }
  }

  function writeStorageJson(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (_e) {}
  }

  function removeStorageKey(key) {
    try { localStorage.removeItem(key); } catch (_e) {}
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function createAsyncChannel() {
    let seq = 0;
    let activeController = null;
    return {
      next() {
        if (activeController) {
          try { activeController.abort(); } catch (_e) {}
        }
        const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
        activeController = ctrl;
        const currentSeq = ++seq;
        return {
          seq: currentSeq,
          signal: ctrl ? ctrl.signal : undefined,
          isCurrent: () => currentSeq === seq && (!ctrl || !ctrl.signal.aborted)
        };
      },
      cancel() {
        if (activeController) {
          try { activeController.abort(); } catch (_e) {}
          activeController = null;
        }
        seq += 1;
      }
    };
  }

  const catalogChannel = createAsyncChannel();
  const detailChannel = createAsyncChannel();
  const planChannel = createAsyncChannel();

  /* === 2. 单一状态树与跨模块工作台撤销/重做历史栈 === */
  const state = {
    theme: document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light",
    bootstrap: null,
    projectById: {},
    catalog: { projects: [], articles: [] },
    filters: { query: "", category: "all", sortBy: "featured", favoritesOnly: false },
    favoriteIds: [],
    comparedIds: [],
    plan: { modeId: "diag", addonIds: [], scaleId: "standard", startWeek: "2026-W49" },
    latestPlanEval: null,
    undoStack: [],
    redoStack: [],
    activeDetail: null,
    detailData: null,
    savedListScrollY: 0,
    detailOriginSelector: null,
    compareModalOpen: false,
    modalOriginEl: null,
    contact: {
      name: "",
      email: "",
      message: "",
      attachedPlanSnapshot: null,
      attachedComparedIds: []
    },
    flaggedFields: { name: false, email: false, message: false },
    activeErrorType: null,
    isSubmitting: false,
    latestReceipt: null
  };

  function captureWorkbenchSnapshot() {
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

  function snapshotsEqual(a, b) {
    if (!a || !b) return false;
    if (a.comparedIds.join(",") !== b.comparedIds.join(",")) return false;
    if (a.plan.modeId !== b.plan.modeId || a.plan.scaleId !== b.plan.scaleId || a.plan.startWeek !== b.plan.startWeek) return false;
    return a.plan.addonIds.slice().sort().join(",") === b.plan.addonIds.slice().sort().join(",");
  }

  function persistWorkbenchState() {
    writeStorageJson(STORAGE_KEYS.compared, state.comparedIds);
    writeStorageJson(STORAGE_KEYS.plan, state.plan);
  }

  function commitWorkbenchMutation(mutatorFn, actionLabel) {
    const before = captureWorkbenchSnapshot();
    mutatorFn();
    const after = captureWorkbenchSnapshot();
    if (snapshotsEqual(before, after)) return false;
    state.undoStack.push({ snapshot: before, label: actionLabel || "工作台变更" });
    if (state.undoStack.length > MAX_HISTORY) state.undoStack.shift();
    state.redoStack = [];
    persistWorkbenchState();
    syncHistoryButtons();
    return true;
  }

  function applyWorkbenchSnapshot(snap) {
    state.comparedIds = snap.comparedIds.slice(0, MAX_COMPARE);
    state.plan = {
      modeId: snap.plan.modeId,
      addonIds: snap.plan.addonIds.slice(),
      scaleId: snap.plan.scaleId,
      startWeek: snap.plan.startWeek
    };
    persistWorkbenchState();
    syncHistoryButtons();
    renderProjectCards();
    renderCompareBar();
    if (state.compareModalOpen) renderCompareModalContent();
    renderEstimatorControls();
    runEvaluatePlan();
  }

  function workbenchUndo() {
    if (state.undoStack.length === 0) return;
    const current = captureWorkbenchSnapshot();
    const entry = state.undoStack.pop();
    state.redoStack.push({ snapshot: current, label: entry.label });
    applyWorkbenchSnapshot(entry.snapshot);
    announceStatus(`已撤销：${entry.label}`);
  }

  function workbenchRedo() {
    if (state.redoStack.length === 0) return;
    const current = captureWorkbenchSnapshot();
    const entry = state.redoStack.pop();
    state.undoStack.push({ snapshot: current, label: entry.label });
    applyWorkbenchSnapshot(entry.snapshot);
    announceStatus(`已重做：${entry.label}`);
  }

  /* === 3. URL 哈希路由与滚动锚点同步（兼容 file:// 刷新、新窗口打开与前进后退） === */
  function parseUrlHash() {
    const raw = window.location.hash || "";
    const qIdx = raw.indexOf("?");
    const paramStr = qIdx >= 0 ? raw.slice(qIdx + 1) : (raw.includes("=") ? raw.replace(/^#/, "") : "");
    const sp = new URLSearchParams(paramStr);
    const detailRaw = sp.get("detail") || "";
    let detail = null;
    if (detailRaw.includes(":")) {
      const [type, ...rest] = detailRaw.split(":");
      const id = rest.join(":");
      if ((type === "article" || type === "project") && id) detail = { type, id };
    }
    return {
      query: sp.get("q") || "",
      category: sp.get("cat") || "all",
      sortBy: sp.get("sort") || "featured",
      favoritesOnly: sp.get("fav") === "1",
      detail
    };
  }

  function buildUrlHash() {
    const sp = new URLSearchParams();
    if (state.filters.query) sp.set("q", state.filters.query);
    if (state.filters.category && state.filters.category !== "all") sp.set("cat", state.filters.category);
    if (state.filters.sortBy && state.filters.sortBy !== "featured") sp.set("sort", state.filters.sortBy);
    if (state.filters.favoritesOnly) sp.set("fav", "1");
    if (state.activeDetail) sp.set("detail", `${state.activeDetail.type}:${state.activeDetail.id}`);
    const qs = sp.toString();
    return qs ? `#?${qs}` : "";
  }

  function syncUrlHash(push) {
    const nextHash = buildUrlHash();
    const currentHash = window.location.hash || "";
    if (nextHash === currentHash || (!nextHash && currentHash === "#")) return;
    const baseUrl = window.location.href.split("#")[0];
    const targetUrl = nextHash ? baseUrl + nextHash : baseUrl;
    try {
      if (push) {
        window.history.pushState({ scrollY: state.savedListScrollY }, "", targetUrl);
      } else {
        window.history.replaceState({ scrollY: state.savedListScrollY }, "", targetUrl);
      }
    } catch (_e) {
      window.location.hash = nextHash;
    }
  }

  /* === 4. DOM 缓存与无障碍状态播报 === */
  const dom = {};
  const $id = (id) => document.getElementById(id);
  const DOM_MAP = {
    topbarName: "topbar-name", brandHomeLink: "brand-home-link", btnUndo: "btn-undo", btnRedo: "btn-redo",
    btnTheme: "btn-theme-toggle", themeIcon: "theme-icon", themeLabel: "theme-label",
    demoNoticeText: "demo-notice-text", toast: "workbench-toast", mainWorkspace: "main-workspace",
    heroStudio: "hero-studio", heroName: "hero-name", heroTitle: "hero-title", heroTagline: "hero-tagline",
    heroBio: "hero-bio", heroMetrics: "hero-metrics", heroLocation: "hero-location",
    heroEmail: "hero-email", heroEmailNote: "hero-email-note",
    searchInput: "catalog-search", btnClearSearch: "btn-clear-search", catalogSyncBadge: "catalog-sync-badge",
    categoryBar: "category-filter-bar", btnFavFilter: "btn-favorite-filter", favCountBadge: "fav-count-badge",
    sortSelect: "sort-select", emptyState: "catalog-empty-state", emptyTitle: "empty-state-title",
    emptyDesc: "empty-state-desc", btnEmptyReset: "btn-empty-reset",
    projectsMeta: "projects-meta-summary", projectGrid: "project-list-grid",
    articlesMeta: "articles-meta-summary", articleGrid: "article-list-grid",
    articleEmptyInline: "article-empty-inline", btnClearArticleQuery: "btn-clear-article-query",
    estModes: "est-modes-container", estAddons: "est-addons-container",
    estScaleSelect: "est-scale-select", estWeekSelect: "est-week-select", estCalendarStrip: "est-calendar-strip",
    estResultBox: "est-result-box", estStatusBadge: "est-status-badge", estSyncBadge: "est-sync-badge",
    estTotalWeeks: "est-total-weeks", estWeekSpan: "est-week-span", estBudgetRange: "est-budget-range",
    estScaleSummary: "est-scale-summary", estConfigPills: "est-config-pills",
    estConflictBox: "est-conflict-box", estConflictMsg: "est-conflict-msg",
    estConflictActions: "est-conflict-actions", estMilestonesList: "est-milestones-list",
    btnEstReset: "btn-est-reset", btnEstApply: "btn-est-apply",
    contactTargetEmail: "contact-target-email", contactTargetNote: "contact-target-note",
    contactAttachedCard: "contact-attached-card", btnDetachSnapshot: "btn-detach-snapshot",
    contactAttachedBody: "contact-attached-body", contactForm: "contact-form",
    inputName: "input-contact-name", hintName: "hint-contact-name",
    inputEmail: "input-contact-email", hintEmail: "hint-contact-email",
    inputMessage: "input-contact-message", charCounter: "contact-char-counter",
    contactErrorBox: "contact-error-box", draftSaveStatus: "draft-save-status",
    btnContactSubmit: "btn-contact-submit", receiptBox: "contact-receipt-box",
    receiptIdText: "receipt-id-text", btnContactCopy: "btn-contact-copy",
    receiptMetaText: "receipt-meta-text", receiptSummaryPre: "receipt-summary-pre",
    detailView: "detail-view-container", readingProgressBar: "reading-progress-bar",
    btnDetailBack: "btn-detail-back", detailActiveHeading: "detail-active-heading-label",
    detailProgressPct: "detail-progress-pct", detailSyncBadge: "detail-sync-badge",
    detailMetaBadges: "detail-meta-badges", detailTitle: "detail-title-el",
    detailSummary: "detail-summary-el", detailTags: "detail-tags-el",
    detailContentGrid: "detail-content-grid", articleTocBox: "article-toc-box",
    articleTocNav: "article-toc-nav", detailBody: "detail-body-el",
    projectDetailActions: "project-detail-actions", articlePagerBar: "article-pager-bar",
    btnArticlePrev: "btn-article-prev", prevArticleTitle: "prev-article-title",
    btnArticleNext: "btn-article-next", nextArticleTitle: "next-article-title",
    compareBar: "compare-bar", compareCountText: "compare-count-text", compareBarChips: "compare-bar-chips",
    btnCompareClear: "btn-compare-clear", btnCompareOpen: "btn-compare-open",
    compareModal: "compare-modal", compareModalDialog: "compare-modal-dialog",
    btnCompareToContact: "btn-compare-to-contact", btnCompareClose: "btn-compare-close",
    compareRadarSvg: "compare-radar-svg", compareSeriesLegend: "compare-series-legend",
    compareTableContainer: "compare-table-container"
  };

  function cacheDom() {
    Object.keys(DOM_MAP).forEach((k) => { dom[k] = $id(DOM_MAP[k]); });
  }

  let toastTimer = null;
  function announceStatus(msg) {
    if (!dom.toast) return;
    dom.toast.textContent = msg;
    dom.toast.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { dom.toast.hidden = true; }, 1800);
  }

  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    try { localStorage.setItem(STORAGE_KEYS.theme, state.theme); } catch (_e) {}
    if (dom.themeLabel) dom.themeLabel.textContent = state.theme === "dark" ? "浅色" : "深色";
    if (dom.themeIcon) dom.themeIcon.textContent = state.theme === "dark" ? "☀" : "☾";
  }

  function syncHistoryButtons() {
    const canUndo = state.undoStack.length > 0;
    const canRedo = state.redoStack.length > 0;
    dom.btnUndo.disabled = !canUndo;
    dom.btnUndo.setAttribute("aria-disabled", canUndo ? "false" : "true");
    dom.btnUndo.title = canUndo
      ? `撤销：${state.undoStack[state.undoStack.length - 1].label} (Ctrl+Z)`
      : "暂无可撤销的工作台操作 (Ctrl+Z)";
    dom.btnRedo.disabled = !canRedo;
    dom.btnRedo.setAttribute("aria-disabled", canRedo ? "false" : "true");
    dom.btnRedo.title = canRedo
      ? `重做：${state.redoStack[state.redoStack.length - 1].label} (Ctrl+Y)`
      : "暂无可重做的工作台操作 (Ctrl+Y)";
  }

  /* === 5. 首屏执业档案、检索筛选栏与卡片列表渲染 === */
  function renderBootstrapProfile() {
    if (!state.bootstrap) return;
    const p = state.bootstrap.profile;
    dom.topbarName.textContent = p.name;
    dom.demoNoticeText.textContent = `${p.demoNotice}（联系信箱 ${p.contactEmail} 为${p.contactEmailNote}）`;
    dom.heroStudio.textContent = p.studio;
    dom.heroName.textContent = p.name;
    dom.heroTitle.textContent = p.title;
    dom.heroTagline.textContent = p.tagline;
    dom.heroBio.textContent = p.bio;
    dom.heroLocation.textContent = p.location;
    dom.heroEmail.textContent = p.contactEmail;
    dom.heroEmailNote.textContent = p.contactEmailNote;
    dom.contactTargetEmail.textContent = p.contactEmail;
    dom.contactTargetNote.textContent = `${p.contactEmailNote} · 提交后将在本页生成带唯一单号的咨询回执供一键复制留存。`;
    dom.heroMetrics.innerHTML = (p.metrics || [])
      .map((m) => `<div class="metric-row"><dt>${escapeHtml(m.label)}</dt><dd>${escapeHtml(m.value)}</dd></div>`)
      .join("");
  }

  function renderFilterControls() {
    if (!state.bootstrap) return;
    dom.searchInput.value = state.filters.query;
    dom.btnClearSearch.hidden = !state.filters.query;
    dom.categoryBar.innerHTML = state.bootstrap.categories
      .map((cat) => {
        const active = state.filters.category === cat.id;
        return `<button type="button" class="btn-chip" data-testid="category-option" data-category="${escapeHtml(cat.id)}" aria-pressed="${active}" data-active="${active}">${escapeHtml(cat.label)}</button>`;
      })
      .join("");
    const favActive = Boolean(state.filters.favoritesOnly);
    dom.btnFavFilter.setAttribute("aria-pressed", String(favActive));
    dom.btnFavFilter.setAttribute("data-active", String(favActive));
    dom.favCountBadge.textContent = String(state.favoriteIds.length);
    if (dom.sortSelect.options.length === 0) {
      dom.sortSelect.innerHTML = state.bootstrap.sortOptions
        .map((opt) => `<option value="${escapeHtml(opt.id)}">${escapeHtml(opt.label)}</option>`)
        .join("");
    }
    dom.sortSelect.value = state.filters.sortBy;
  }

  function renderProjectCards() {
    const projects = state.catalog.projects || [];
    const articles = state.catalog.articles || [];
    dom.projectsMeta.textContent = `当前展示 ${projects.length} 份代表方案 · 支持最多勾选 3 份横向对比能力维度`;
    if (projects.length === 0) {
      dom.emptyState.hidden = false;
      if (articles.length === 0 && state.filters.query) {
        dom.emptyTitle.textContent = `未找到匹配「${state.filters.query}」的方案或手记`;
        dom.emptyDesc.textContent = "请检查关键词拼写、减少限定词，或点击下方按钮一键恢复全部顾问档案：";
      } else if (state.filters.favoritesOnly && state.favoriteIds.length === 0) {
        dom.emptyTitle.textContent = "收藏夹暂为空";
        dom.emptyDesc.textContent = "您尚未收藏任何代表方案，可关闭「只看已收藏」返回浏览全部方案：";
      } else {
        dom.emptyTitle.textContent = "当前筛选组合下暂无匹配项目";
        dom.emptyDesc.textContent = articles.length > 0
          ? `下方仍为您保留了 ${articles.length} 篇相关实测手记，您也可以一键重置筛选条件：`
          : "当前检索与分类组合下无匹配内容，可一键重置恢复：";
      }
    } else { dom.emptyState.hidden = true; }
    dom.projectGrid.innerHTML = projects
      .map((proj) => {
        const isFav = state.favoriteIds.includes(proj.id);
        const cmpIdx = state.comparedIds.indexOf(proj.id);
        const isCmp = cmpIdx !== -1;
        const miniMetrics = (proj.metricList || [])
          .map((m) => `<div class="mini-metric-item"><span>${escapeHtml(m.axis)}</span><strong>${escapeHtml(m.score)}</strong></div>`)
          .join("");
        const tagsHtml = (proj.tags || [])
          .map((t) => `<span class="tag-pill">${escapeHtml(t)}</span>`)
          .join("");
        return `
          <article class="project-card" data-testid="project-card" data-id="${escapeHtml(proj.id)}" data-compared="${isCmp}">
            <div>
              <div class="card-meta-top">
                <span class="cat-badge">${escapeHtml(proj.categoryLabel)}</span>
                <span class="card-submeta">${escapeHtml(proj.durationHint)} · 工程复杂度 ${escapeHtml(proj.depthScore)}</span>
              </div>
              <h3><button type="button" class="card-title-btn" data-action="open-project" data-id="${escapeHtml(proj.id)}">${escapeHtml(proj.title)}</button></h3>
              <p class="card-summary">${escapeHtml(proj.summary)}</p>
              <div class="card-scenario-box"><strong>适用场景：</strong>${escapeHtml(proj.scenario)}</div>
              <div class="card-metrics-mini">${miniMetrics}</div>
              <div class="tag-list">${tagsHtml}</div>
            </div>
            <div class="card-footer-actions">
              <div class="card-action-group">
                <button type="button" class="btn-card-toggle" data-testid="favorite-btn" data-action="toggle-fav" data-id="${escapeHtml(proj.id)}" aria-pressed="${isFav}" data-favorited="${isFav}">${isFav ? "★ 已收藏" : "☆ 收藏"}</button>
                <button type="button" class="btn-card-toggle" data-testid="compare-toggle" data-action="toggle-compare" data-id="${escapeHtml(proj.id)}" aria-pressed="${isCmp}" data-compared="${isCmp}">${isCmp ? `✓ 已对比 (${cmpIdx + 1})` : "+ 加入对比"}</button>
              </div>
              <button type="button" class="btn btn-secondary btn-sm" data-testid="project-open" data-action="open-project" data-id="${escapeHtml(proj.id)}">方案详情 →</button>
            </div>
          </article>`;
      })
      .join("");
  }

  function renderArticleCards() {
    const articles = state.catalog.articles || [];
    dom.articlesMeta.textContent = `共 ${articles.length} 篇实测复盘 · 支持目录高亮跟随与深链分享`;
    dom.articleEmptyInline.hidden = !(articles.length === 0 && state.catalog.projects.length > 0);
    dom.articleGrid.innerHTML = articles
      .map((art) => {
        const tagsHtml = (art.tags || []).map((t) => `<span class="tag-pill">${escapeHtml(t)}</span>`).join("");
        return `
          <article class="article-card" data-testid="article-card" data-id="${escapeHtml(art.id)}">
            <div>
              <div class="card-meta-top">
                <span class="cat-badge">${escapeHtml(art.category)}</span>
                <span class="card-submeta">${escapeHtml(art.date)} · 约 ${escapeHtml(art.readingMinutes)} 分钟阅读 · ${escapeHtml(art.tocCount)} 节</span>
              </div>
              <h3><button type="button" class="card-title-btn" data-action="open-article" data-id="${escapeHtml(art.id)}">${escapeHtml(art.title)}</button></h3>
              <p class="card-summary">${escapeHtml(art.summary)}</p>
            </div>
            <div class="article-footer">
              <div class="tag-list">${tagsHtml}</div>
              <button type="button" class="btn btn-secondary btn-sm" data-testid="article-open" data-action="open-article" data-id="${escapeHtml(art.id)}">阅读全文 →</button>
            </div>
          </article>`;
      })
      .join("");
  }

  function runCatalogQuery(opts = {}) {
    if (opts.syncUrl !== false) syncUrlHash(false);
    renderFilterControls();
    const ticket = catalogChannel.next();
    dom.catalogSyncBadge.hidden = false;
    dom.projectGrid.setAttribute("data-loading", "true");
    dom.articleGrid.setAttribute("data-loading", "true");
    return window.LincheMockAPI.queryCatalog(
      {
        query: state.filters.query,
        category: state.filters.category,
        sortBy: state.filters.sortBy,
        favoritesOnly: state.filters.favoritesOnly,
        favoriteIds: state.favoriteIds.slice()
      },
      { signal: ticket.signal }
    )
      .then((data) => {
        if (!ticket.isCurrent()) return;
        (data.projects || []).forEach((p) => { state.projectById[p.id] = p; });
        state.catalog.projects = data.projects || [];
        state.catalog.articles = data.articles || [];
        dom.catalogSyncBadge.hidden = true;
        dom.projectGrid.removeAttribute("data-loading");
        dom.articleGrid.removeAttribute("data-loading");
        renderProjectCards();
        renderArticleCards();
        renderCompareBar();
      })
      .catch((err) => {
        if (err && err.code === "ABORTED") return;
        if (!ticket.isCurrent()) return;
        dom.catalogSyncBadge.hidden = true;
        dom.projectGrid.removeAttribute("data-loading");
        dom.articleGrid.removeAttribute("data-loading");
        announceStatus("检索请求异常，请重试");
      });
  }

  /* === 6. 对比篮与原生 <svg> 四维雷达对比弹层（含焦点闭环与归位） === */
  function getComparedProjectObjects() {
    return state.comparedIds.map((id) => state.projectById[id] || null).filter(Boolean);
  }

  function ensureComparedProjectsLoaded() {
    state.comparedIds.forEach((pid) => {
      if (!state.projectById[pid]) {
        window.LincheMockAPI.getDetail({ type: "project", id: pid })
          .then((res) => {
            if (res && res.item) {
              state.projectById[pid] = res.item;
              renderCompareBar();
              if (state.compareModalOpen) renderCompareModalContent();
            }
          })
          .catch(() => {});
      }
    });
  }

  function renderCompareBar() {
    const count = state.comparedIds.length;
    if (count === 0) {
      dom.compareBar.hidden = true;
      document.body.classList.remove("has-compare-bar");
      return;
    }
    dom.compareBar.hidden = false;
    document.body.classList.add("has-compare-bar");
    dom.compareCountText.textContent = `已选对比 ${count}/${MAX_COMPARE}`;
    dom.compareBarChips.innerHTML = state.comparedIds
      .map((id) => {
        const title = state.projectById[id] ? state.projectById[id].title : id;
        return `<span class="cmp-mini-chip"><span>${escapeHtml(title)}</span><button type="button" class="cmp-chip-remove" data-action="remove-compare" data-id="${escapeHtml(id)}" aria-label="移出对比：${escapeHtml(title)}">✕</button></span>`;
      })
      .join("");
  }

  function renderCompareSvgChart(items) {
    const svg = dom.compareRadarSvg;
    if (!items || items.length === 0) {
      svg.innerHTML = `<text x="230" y="150" text-anchor="middle" fill="var(--chart-label)" font-size="14">请至少勾选 1 份代表方案进行可视化对比</text>`;
      dom.compareSeriesLegend.innerHTML = "";
      return;
    }
    const axes = items[0].radarAxes && items[0].radarAxes.length > 0
      ? items[0].radarAxes
      : ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    const cx = 230;
    const cy = 150;
    const radius = 94;
    const n = axes.length;
    const levels = [25, 50, 75, 100];
    const seriesColors = ["var(--chart-c1)", "var(--chart-c2)", "var(--chart-c3)"];
    const seriesDashes = ["none", "7 3", "3 3"];
    const polarPoint = (axisIdx, val) => {
      const angle = -Math.PI / 2 + (2 * Math.PI * axisIdx) / n;
      const r = (Math.max(0, Math.min(100, Number(val) || 0)) / 100) * radius;
      return {
        x: Number((cx + r * Math.cos(angle)).toFixed(1)),
        y: Number((cy + r * Math.sin(angle)).toFixed(1)),
        angle
      };
    };
    const parts = [];
    levels.forEach((lv) => {
      const pts = axes.map((_ax, idx) => {
        const p = polarPoint(idx, lv);
        return `${p.x},${p.y}`;
      }).join(" ");
      const dashAttr = lv === 50 || lv === 100 ? "" : `stroke-dasharray="3 3"`;
      parts.push(`<polygon points="${pts}" fill="none" stroke="var(--chart-grid)" stroke-width="1" ${dashAttr} />`);
      if (lv === 50 || lv === 75 || lv === 100) {
        const tickY = (cy - (lv / 100) * radius + 11).toFixed(1);
        parts.push(`<text x="${cx + 6}" y="${tickY}" fill="var(--text-muted)" font-size="10.5" font-weight="600">${lv}</text>`);
      }
    });
    axes.forEach((axName, idx) => {
      const outer = polarPoint(idx, 100);
      parts.push(`<line x1="${cx}" y1="${cy}" x2="${outer.x}" y2="${outer.y}" stroke="var(--chart-axis)" stroke-width="1.1" />`);
      const cosA = Math.cos(outer.angle);
      const sinA = Math.sin(outer.angle);
      let lx = cx + (radius + 20) * cosA;
      let ly = cy + (radius + 20) * sinA;
      let anchor = "middle";
      if (cosA > 0.25) {
        anchor = "start";
        lx = cx + radius + 16;
        ly = cy + 5;
      } else if (cosA < -0.25) {
        anchor = "end";
        lx = cx - radius - 16;
        ly = cy + 5;
      } else if (sinA < 0) {
        ly = cy - radius - 16;
      } else { ly = cy + radius + 24; }
      parts.push(`<text x="${lx.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="${anchor}" fill="var(--chart-label)" font-size="13" font-weight="700">${escapeHtml(axName)}</text>`);
    });
    items.forEach((item, sIdx) => {
      const color = seriesColors[sIdx % seriesColors.length];
      const dash = seriesDashes[sIdx % seriesDashes.length];
      const coords = axes.map((ax, axIdx) => polarPoint(axIdx, item.metrics ? item.metrics[ax] : 0));
      const polyPoints = coords.map((c) => `${c.x},${c.y}`).join(" ");
      const dashAttr = dash !== "none" ? `stroke-dasharray="${dash}"` : "";
      parts.push(`<polygon points="${polyPoints}" fill="${color}" fill-opacity="0.15" stroke="${color}" stroke-width="2.6" ${dashAttr} />`);
      coords.forEach((c) => {
        parts.push(`<circle cx="${c.x}" cy="${c.y}" r="4.5" fill="${color}" stroke="var(--bg-surface)" stroke-width="1.6" />`);
      });
    });
    svg.innerHTML = parts.join("");
    dom.compareSeriesLegend.innerHTML = items
      .map((item, sIdx) => {
        const color = seriesColors[sIdx % seriesColors.length];
        const scores = axes.map((ax) => Number((item.metrics && item.metrics[ax]) || 0));
        const avg = Math.round(scores.reduce((a, b) => a + b, 0) / Math.max(1, scores.length));
        return `<div class="series-legend-item"><div class="series-swatch-wrap"><span class="series-swatch" style="background:${color}"></span><span class="series-name">${escapeHtml(item.title)}</span></div><strong>均分 ${avg}</strong></div>`;
      })
      .join("");
  }

  function renderCompareModalContent() {
    const items = getComparedProjectObjects();
    renderCompareSvgChart(items);
    if (items.length === 0) {
      dom.compareTableContainer.innerHTML = "";
      return;
    }
    const axes = items[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    const maxDepth = Math.max(...items.map((it) => it.depthScore || 0));
    const headCols = items
      .map((it) => `<th><div>${escapeHtml(it.title)}</div><div style="margin-top:4px;font-weight:500;font-size:0.77rem;color:var(--text-muted)">${escapeHtml(it.categoryLabel)} · <button type="button" class="btn-link" data-action="remove-compare" data-id="${escapeHtml(it.id)}">移出</button></div></th>`)
      .join("");
    const rows = [
      `<tr><th>建议接入周期</th>${items.map((it) => `<td>${escapeHtml(it.durationHint)}（更新：${escapeHtml(it.date)}）</td>`).join("")}</tr>`,
      `<tr><th>工程复杂度指数</th>${items.map((it) => {
        const isTop = items.length > 1 && it.depthScore === maxDepth;
        return `<td>${isTop ? `<span class="compare-best-score">${escapeHtml(it.depthScore)} <span class="best-pill">最高</span></span>` : escapeHtml(it.depthScore)}</td>`;
      }).join("")}</tr>`
    ];
    axes.forEach((ax) => {
      const best = Math.max(...items.map((it) => (it.metrics && it.metrics[ax]) || 0));
      rows.push(
        `<tr><th>${escapeHtml(ax)}</th>${items.map((it) => {
          const val = (it.metrics && it.metrics[ax]) || 0;
          const isTop = items.length > 1 && val === best;
          return `<td>${isTop ? `<span class="compare-best-score">${val} / 100 <span class="best-pill">领先</span></span>` : `${val} / 100`}</td>`;
        }).join("")}</tr>`
      );
    });
    rows.push(`<tr><th>适用研发团队</th>${items.map((it) => `<td>${escapeHtml(it.scenario)}</td>`).join("")}</tr>`);
    rows.push(
      `<tr><th>核心交付物清单</th>${items.map((it) => {
        const list = (it.deliverables || []).map((d) => `<li>${escapeHtml(d)}</li>`).join("");
        return `<td style="min-width:210px"><ul style="margin:0;padding-left:1.1rem">${list}</ul></td>`;
      }).join("")}</tr>`
    );
    dom.compareTableContainer.innerHTML = `<table class="compare-table"><thead><tr><th>对比维度</th>${headCols}</tr></thead><tbody>${rows.join("")}</tbody></table>`;
  }

  function openCompareModal(triggerEl) {
    if (state.comparedIds.length === 0) return;
    state.modalOriginEl = triggerEl || document.activeElement;
    state.compareModalOpen = true;
    renderCompareModalContent();
    dom.compareModal.hidden = false;
    document.body.classList.add("modal-open");
    dom.btnCompareClose.focus({ preventScroll: true });
  }

  function closeCompareModal() {
    if (!state.compareModalOpen) return;
    state.compareModalOpen = false;
    dom.compareModal.hidden = true;
    document.body.classList.remove("modal-open");
    const origin = state.modalOriginEl;
    state.modalOriginEl = null;
    if (origin && typeof origin.focus === "function" && document.contains(origin)) {
      origin.focus({ preventScroll: true });
    }
  }

  function toggleCompareProject(projectId) {
    const exists = state.comparedIds.includes(projectId);
    if (!exists && state.comparedIds.length >= MAX_COMPARE) {
      dom.projectsMeta.textContent = `提示：对比篮最多同时容纳 ${MAX_COMPARE} 份方案，请先移除一项再添加`;
      announceStatus(`对比篮最多同时容纳 ${MAX_COMPARE} 份方案`);
      return;
    }
    const title = state.projectById[projectId] ? state.projectById[projectId].title : projectId;
    commitWorkbenchMutation(() => {
      state.comparedIds = exists
        ? state.comparedIds.filter((id) => id !== projectId)
        : state.comparedIds.concat([projectId]);
    }, `${exists ? "移出对比：" : "加入对比："}${title}`);
    renderProjectCards();
    renderCompareBar();
    if (state.compareModalOpen) {
      if (state.comparedIds.length === 0) closeCompareModal();
      else renderCompareModalContent();
    }
  }

  /* === 7. 沉浸式详情视图（长文宽表滚动包裹、阅读进度、目录跟随与安全返回） === */
  function wrapTablesInProse(container) {
    container.querySelectorAll("table").forEach((tbl) => {
      if (tbl.parentElement && tbl.parentElement.classList.contains("prose-table-wrap")) return;
      const wrap = document.createElement("div");
      wrap.className = "prose-table-wrap";
      tbl.parentNode.insertBefore(wrap, tbl);
      wrap.appendChild(tbl);
    });
  }

  function updateReadingProgressAndToc() {
    if (!state.activeDetail || dom.detailView.hidden) return;
    const docEl = document.documentElement;
    const scrollTop = window.scrollY || docEl.scrollTop || 0;
    const maxScroll = Math.max(1, docEl.scrollHeight - window.innerHeight);
    const pct = Math.max(0, Math.min(100, Math.round((scrollTop / maxScroll) * 100)));
    dom.readingProgressBar.style.width = `${pct}%`;
    dom.detailProgressPct.textContent = `阅读进度 ${pct}%`;
    if (state.activeDetail.type === "article" && !dom.articleTocBox.hidden) {
      const headings = dom.detailBody.querySelectorAll("h2[id], h3[id]");
      if (headings.length === 0) return;
      let activeId = headings[0].id;
      let activeText = headings[0].textContent || "";
      const threshold = Math.max(160, Math.round(window.innerHeight * 0.45));
      headings.forEach((h) => {
        if (h.getBoundingClientRect().top <= threshold) {
          activeId = h.id;
          activeText = h.textContent || "";
        }
      });
      if (scrollTop + window.innerHeight >= docEl.scrollHeight - 24) {
        const lastH = headings[headings.length - 1];
        activeId = lastH.id;
        activeText = lastH.textContent || "";
      }
      dom.detailActiveHeading.textContent = activeText;
      dom.articleTocNav.querySelectorAll("[data-toc-id]").forEach((btn) => {
        const isHit = btn.getAttribute("data-toc-id") === activeId;
        btn.setAttribute("data-active", String(isHit));
        if (isHit) btn.setAttribute("aria-current", "location");
        else btn.removeAttribute("aria-current");
      });
    } else { dom.detailActiveHeading.textContent = ""; }
  }

  function renderDetailPayload(payload) {
    state.detailData = payload;
    const item = payload.item;
    dom.detailTitle.textContent = item.title;
    dom.detailSummary.textContent = item.summary || "";
    dom.detailTags.innerHTML = (item.tags || []).map((t) => `<span class="tag-pill">${escapeHtml(t)}</span>`).join("");
    if (payload.type === "article") {
      dom.detailMetaBadges.innerHTML = `<span class="cat-badge">${escapeHtml(item.category)}</span><span>发布于 ${escapeHtml(item.date)}</span><span>预计阅读 ${escapeHtml(item.readingMinutes)} 分钟</span>`;
      dom.detailContentGrid.classList.remove("no-toc");
      dom.articleTocBox.hidden = false;
      dom.articleTocNav.innerHTML = `<ul class="toc-list">${(item.toc || [])
        .map((sec, idx) => `<li><button type="button" class="toc-link" data-toc-id="${escapeHtml(sec.id)}" data-active="${idx === 0}">${escapeHtml(sec.title)}</button></li>`)
        .join("")}</ul>`;
      dom.detailBody.innerHTML = item.bodyHtml || "";
      wrapTablesInProse(dom.detailBody);
      dom.projectDetailActions.hidden = true;
      dom.articlePagerBar.hidden = false;
      dom.btnArticlePrev.hidden = !item.prevArticle;
      if (item.prevArticle) {
        dom.btnArticlePrev.setAttribute("data-target-id", item.prevArticle.id);
        dom.prevArticleTitle.textContent = item.prevArticle.title;
      }
      dom.btnArticleNext.hidden = !item.nextArticle;
      if (item.nextArticle) {
        dom.btnArticleNext.setAttribute("data-target-id", item.nextArticle.id);
        dom.nextArticleTitle.textContent = item.nextArticle.title;
      }
    } else {
      state.projectById[item.id] = item;
      dom.detailMetaBadges.innerHTML = `<span class="cat-badge">${escapeHtml(item.categoryLabel)}</span><span>${escapeHtml(item.durationHint)}</span><span>工程复杂度 ${escapeHtml(item.depthScore)} / 100</span>`;
      dom.detailContentGrid.classList.add("no-toc");
      dom.articleTocBox.hidden = true;
      dom.articlePagerBar.hidden = true;
      const paraHtml = (item.detailParagraphs || []).map((p) => `<p>${escapeHtml(p)}</p>`).join("");
      const delivHtml = (item.deliverables || []).map((d) => `<li>${escapeHtml(d)}</li>`).join("");
      const metricRows = (item.metricList || []).map((m) => `<tr><td>${escapeHtml(m.axis)}</td><td><strong>${escapeHtml(m.score)} / 100</strong></td></tr>`).join("");
      dom.detailBody.innerHTML = `
        <h2>一、方案背景与核心设计</h2>
        ${paraHtml}
        <blockquote><strong>架构实现要点：</strong>${escapeHtml(item.architectureNotes)}</blockquote>
        <h2>二、适用团队与标准交付清单</h2>
        <p>${escapeHtml(item.scenario)}</p>
        <ul>${delivHtml}</ul>
        <h2>三、四维能力基线评估</h2>
        <div class="prose-table-wrap"><table><thead><tr><th>评估维度</th><th>基线分值</th></tr></thead><tbody>${metricRows}</tbody></table></div>`;
      const isCmp = state.comparedIds.includes(item.id);
      dom.projectDetailActions.hidden = false;
      dom.projectDetailActions.innerHTML = `
        <div><strong>对这套架构方案感兴趣？</strong><div style="font-size:0.83rem;color:var(--text-secondary)">可加入对比篮横向比对，或前往排期工作台试算交付周期</div></div>
        <div style="display:flex;flex-wrap:wrap;gap:0.5rem">
          <button type="button" class="btn btn-secondary btn-sm" data-action="toggle-compare-detail" data-id="${escapeHtml(item.id)}">${isCmp ? "✓ 已在对比篮（点击移出）" : "+ 加入方案对比篮"}</button>
          <button type="button" class="btn btn-primary btn-sm" data-action="detail-jump-estimator">前往排期与预算测算 →</button>
        </div>`;
    }
    updateReadingProgressAndToc();
  }

  function openDetail(type, id, opts = {}) {
    const enteringFromList = !state.activeDetail;
    if (enteringFromList) {
      state.savedListScrollY = window.scrollY || document.documentElement.scrollTop || 0;
      if (opts.originSelector) state.detailOriginSelector = opts.originSelector;
    }
    state.activeDetail = { type, id };
    if (opts.pushHistory !== false) syncUrlHash(true);
    dom.mainWorkspace.hidden = true;
    dom.detailView.hidden = false;
    dom.detailSyncBadge.hidden = false;
    if (enteringFromList || opts.scrollToTop !== false) window.scrollTo(0, 0);
    const ticket = detailChannel.next();
    return window.LincheMockAPI.getDetail({ type, id }, { signal: ticket.signal })
      .then((res) => {
        if (!ticket.isCurrent()) return;
        dom.detailSyncBadge.hidden = true;
        renderDetailPayload(res);
      })
      .catch((err) => {
        if (err && err.code === "ABORTED") return;
        if (!ticket.isCurrent()) return;
        dom.detailSyncBadge.hidden = true;
        dom.detailTitle.textContent = "未能找到对应档案";
        dom.detailSummary.textContent = (err && err.message) || "该条目不存在或链接已失效，请返回列表重新选择。";
        dom.detailBody.innerHTML = "";
        dom.articleTocBox.hidden = true;
        dom.articlePagerBar.hidden = true;
      });
  }

  function closeDetailToWorkspace(opts = {}) {
    detailChannel.cancel();
    state.activeDetail = null;
    state.detailData = null;
    if (opts.syncUrl !== false) syncUrlHash(true);
    dom.detailView.hidden = true;
    dom.mainWorkspace.hidden = false;
    dom.readingProgressBar.style.width = "0%";
    window.scrollTo(0, state.savedListScrollY || 0);
    if (state.detailOriginSelector) {
      const originEl = document.querySelector(state.detailOriginSelector);
      if (originEl && typeof originEl.focus === "function") originEl.focus({ preventScroll: true });
    }
  }

  /* === 8. 排期与预算测算台（14 周忙闲全景条 + 冲突自动诊断与连续空闲周推荐） === */
  function findFeasibleStartWeeks(totalWeeks, currentStartWeek) {
    if (!state.bootstrap) return { recommended: null, alternatives: [] };
    const cal = state.bootstrap.plannerCatalog.calendarWeeks || [];
    const curIdx = Math.max(0, cal.findIndex((w) => w.week === currentStartWeek));
    const feasible = cal.filter((w) => {
      if (!w.selectableAsStart || w.index + totalWeeks > cal.length) return false;
      return cal.slice(w.index, w.index + totalWeeks).every((cell) => !cell.busy);
    });
    const forward = feasible.find((w) => w.index > curIdx);
    const backward = feasible.filter((w) => w.index < curIdx).sort((a, b) => b.index - a.index)[0];
    const recommended = forward || backward || feasible[0] || null;
    const alternatives = feasible.filter((w) => !recommended || w.week !== recommended.week).slice(0, 3);
    return { recommended, alternatives };
  }

  function renderEstimatorControls() {
    if (!state.bootstrap) return;
    const cat = state.bootstrap.plannerCatalog;
    dom.estModes.innerHTML = cat.modes
      .map((m) => {
        const active = state.plan.modeId === m.id;
        return `
          <button type="button" class="mode-option-btn" data-testid="est-type" data-mode="${escapeHtml(m.id)}" role="radio" aria-checked="${active}" aria-pressed="${active}" data-active="${active}">
            <div class="mode-opt-top">
              <span class="mode-opt-title">${escapeHtml(m.label)}</span>
              <span class="mode-opt-price">${escapeHtml(m.baseWeeks)} 周 · ¥${escapeHtml(m.baseMinK)}k–${escapeHtml(m.baseMaxK)}k</span>
            </div>
            <span class="mode-opt-desc">${escapeHtml(m.description)}</span>
          </button>`;
      })
      .join("");
    dom.estAddons.innerHTML = cat.addons
      .map((ad) => {
        const active = state.plan.addonIds.includes(ad.id);
        return `
          <button type="button" class="addon-option-btn" data-testid="est-addon" data-addon="${escapeHtml(ad.id)}" role="checkbox" aria-checked="${active}" aria-pressed="${active}" data-active="${active}">
            <span class="addon-opt-name">${active ? "✓ " : "+ "}${escapeHtml(ad.label)}</span>
            <span class="addon-opt-meta">+${escapeHtml(ad.addWeeks)} 周 · +¥${escapeHtml(ad.addMinK)}k–${escapeHtml(ad.addMaxK)}k</span>
          </button>`;
      })
      .join("");
    if (dom.estScaleSelect.options.length === 0) {
      dom.estScaleSelect.innerHTML = cat.scales
        .map((sc) => {
          const deltaTxt = sc.weekDelta > 0 ? `（+${sc.weekDelta}周 · ${sc.priceMultiplier}x）` : "（基准周期 · 1.0x）";
          return `<option value="${escapeHtml(sc.id)}">${escapeHtml(sc.label + deltaTxt)}</option>`;
        })
        .join("");
    }
    dom.estScaleSelect.value = state.plan.scaleId;
    if (dom.estWeekSelect.options.length === 0) {
      dom.estWeekSelect.innerHTML = cat.calendarWeeks
        .filter((w) => w.selectableAsStart)
        .map((w) => `<option value="${escapeHtml(w.week)}" data-week="${escapeHtml(w.week)}">${escapeHtml(`${w.label} · ${w.week}${w.busy ? "（已约满）" : "（空闲可约）"}`)}</option>`)
        .join("");
    }
    dom.estWeekSelect.value = state.plan.startWeek;
    renderCalendarHorizon();
  }

  function renderCalendarHorizon() {
    if (!state.bootstrap) return;
    const cal = state.bootstrap.plannerCatalog.calendarWeeks || [];
    const startIdx = Math.max(0, cal.findIndex((w) => w.week === state.plan.startWeek));
    const totalWeeks = state.latestPlanEval ? state.latestPlanEval.totalWeeks : 2;
    dom.estCalendarStrip.innerHTML = cal
      .map((w, idx) => {
        const inSpan = idx >= startIdx && idx < startIdx + totalWeeks;
        const spanState = inSpan ? (w.busy ? "conflict" : "active") : "";
        const statusTxt = w.busy
          ? "已约满"
          : spanState === "active"
            ? (idx === startIdx ? "启动周" : "交付期")
            : (w.selectableAsStart ? "可约启动" : "顺延窗口");
        const attrs = `data-busy="${Boolean(w.busy)}"${spanState ? ` data-span="${spanState}"` : ""}${w.busyReason ? ` title="${escapeHtml(`${w.label}：${w.busyReason}`)}"` : ""}`;
        const inner = `<span class="cal-cell-week">${escapeHtml(w.label)}</span><span class="cal-cell-tag">${escapeHtml(statusTxt)}</span>`;
        return w.selectableAsStart
          ? `<button type="button" class="cal-cell" data-cal-pick="${escapeHtml(w.week)}" ${attrs}>${inner}</button>`
          : `<div class="cal-cell" role="listitem" ${attrs}>${inner}</div>`;
      })
      .join("");
  }

  function renderPlanEvaluation(evalRes) {
    state.latestPlanEval = evalRes;
    renderCalendarHorizon();
    dom.estTotalWeeks.textContent = `${evalRes.totalWeeks} 周`;
    dom.estWeekSpan.textContent = `${evalRes.startWeekLabel} 起 → ${evalRes.endWeekLabel} 止`;
    dom.estBudgetRange.textContent = `¥${evalRes.budgetMinK}k – ¥${evalRes.budgetMaxK}k`;
    dom.estScaleSummary.textContent = `${evalRes.scaleLabel} · ${evalRes.modeLabel}`;
    const pills = [evalRes.modeLabel, evalRes.scaleLabel].concat(evalRes.addonLabels || []);
    dom.estConfigPills.innerHTML = pills.map((txt) => `<span class="tag-pill">${escapeHtml(txt)}</span>`).join("");
    const hasConflict = Boolean(evalRes.conflict && evalRes.conflict.hasConflict);
    if (hasConflict) {
      dom.estStatusBadge.textContent = "档期撞期 · 建议顺延";
      dom.estStatusBadge.setAttribute("data-conflict", "true");
      dom.estConflictBox.hidden = false;
      dom.estConflictMsg.textContent = evalRes.conflict.message;
      const slots = findFeasibleStartWeeks(evalRes.totalWeeks, evalRes.startWeek);
      const actions = [];
      if (slots.recommended) {
        const cal = state.bootstrap.plannerCatalog.calendarWeeks;
        const isForward = cal.findIndex((w) => w.week === slots.recommended.week) > cal.findIndex((w) => w.week === evalRes.startWeek);
        const verb = isForward ? "一键顺延至最近连续空闲周：" : "一键调整至可行连续空闲周：";
        actions.push(`<button type="button" class="btn-resolve-primary" data-action="resolve-conflict" data-week="${escapeHtml(slots.recommended.week)}">${escapeHtml(`${verb}${slots.recommended.label}起（连续 ${evalRes.totalWeeks} 周无冲突）`)}</button>`);
      }
      slots.alternatives.forEach((alt) => {
        actions.push(`<button type="button" class="btn-resolve-alt" data-action="resolve-conflict" data-week="${escapeHtml(alt.week)}">改选 ${escapeHtml(alt.label)}</button>`);
      });
      dom.estConflictActions.innerHTML = actions.join("");
    } else {
      dom.estStatusBadge.textContent = `档期可约 · 连续 ${evalRes.totalWeeks} 周空闲`;
      dom.estStatusBadge.setAttribute("data-conflict", "false");
      dom.estConflictBox.hidden = true;
      dom.estConflictMsg.textContent = "";
      dom.estConflictActions.innerHTML = "";
      if (state.activeErrorType === "conflict") clearContactError();
    }
    dom.estMilestonesList.innerHTML = (evalRes.milestones || [])
      .map((ms) => `
        <li class="milestone-item">
          <div class="ms-top">
            <span class="ms-phase">${escapeHtml(ms.phase)}（${escapeHtml(ms.weeks)} 周）</span>
            <span class="ms-range">${escapeHtml(ms.weekRangeLabel)}</span>
          </div>
          <h4 class="ms-title">${escapeHtml(ms.title)}</h4>
          <p class="ms-deliv">交付物：${escapeHtml(ms.deliverable)}</p>
        </li>`)
      .join("");
  }

  function runEvaluatePlan() {
    const ticket = planChannel.next();
    dom.estSyncBadge.hidden = false;
    dom.estResultBox.setAttribute("data-loading", "true");
    return window.LincheMockAPI.evaluatePlan(
      {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      },
      { signal: ticket.signal }
    )
      .then((res) => {
        if (!ticket.isCurrent()) return;
        dom.estSyncBadge.hidden = true;
        dom.estResultBox.removeAttribute("data-loading");
        renderPlanEvaluation(res);
      })
      .catch((err) => {
        if (err && err.code === "ABORTED") return;
        if (!ticket.isCurrent()) return;
        dom.estSyncBadge.hidden = true;
        dom.estResultBox.removeAttribute("data-loading");
      });
  }

  /* === 9. 非破坏式方案合并、单字段即时消错、并发提交锁与 503 故障恢复 === */
  function buildSummaryBlockText(evalObj, comparedProjects, maxAllowedChars) {
    const addonTxt = evalObj && evalObj.addonLabels && evalObj.addonLabels.length > 0
      ? `（叠加：${evalObj.addonLabels.join("、")}）`
      : "";
    const planLine = evalObj
      ? `意向排期：${evalObj.modeLabel}${addonTxt}｜${evalObj.startWeekLabel}起共${evalObj.totalWeeks}周，预算${evalObj.budgetMinK}k–${evalObj.budgetMaxK}k`
      : "";
    const cmpLine = comparedProjects.length > 0
      ? `参考对比项目：${comparedProjects.map((p) => p.title).join(" / ")}`
      : "";
    let fullBlock = `${SUMMARY_BLOCK_START}\n${[planLine, cmpLine].filter(Boolean).join("\n")}\n${SUMMARY_BLOCK_END}`;
    if (maxAllowedChars && fullBlock.length > maxAllowedChars) {
      const compactPlan = evalObj ? `方案：${evalObj.modeLabel}｜${evalObj.startWeekLabel}起(${evalObj.totalWeeks}周,${evalObj.budgetMinK}k-${evalObj.budgetMaxK}k)` : "";
      const compactCmp = comparedProjects.length > 0 ? `对比：${comparedProjects.map((p) => p.title.slice(0, 10)).join("/")}` : "";
      fullBlock = `${SUMMARY_BLOCK_START}\n${[compactPlan, compactCmp].filter(Boolean).join("\n")}\n${SUMMARY_BLOCK_END}`;
    }
    return fullBlock;
  }

  function mergeWorkbenchIntoMessage(existingText, newBlock) {
    const raw = String(existingText || "");
    const startPos = raw.indexOf(SUMMARY_BLOCK_START);
    const endPos = raw.indexOf(SUMMARY_BLOCK_END);
    let userBefore = raw;
    let userAfter = "";
    if (startPos !== -1 && endPos !== -1 && endPos > startPos) {
      userBefore = raw.slice(0, startPos).replace(/\s+$/, "");
      userAfter = raw.slice(endPos + SUMMARY_BLOCK_END.length).replace(/^\s+/, "");
    } else { userBefore = raw.replace(/\s+$/, ""); }
    const sepLen = (userBefore ? 2 : 0) + (userAfter ? 2 : 0);
    const budgetForBlock = Math.max(60, 496 - userBefore.length - userAfter.length - sepLen);
    const safeBlock = newBlock.length > budgetForBlock ? newBlock.slice(0, budgetForBlock) : newBlock;
    const segments = [];
    if (userBefore) segments.push(userBefore);
    segments.push(safeBlock);
    if (userAfter) segments.push(userAfter);
    const merged = segments.join("\n\n");
    return merged.length > 500 ? merged.slice(0, 500) : merged;
  }

  function renderAttachedSnapshotCard() {
    const snap = state.contact.attachedPlanSnapshot;
    const cmpIds = state.contact.attachedComparedIds || [];
    if (!snap && cmpIds.length === 0) {
      dom.contactAttachedCard.hidden = true;
      dom.contactAttachedBody.innerHTML = "";
      return;
    }
    dom.contactAttachedCard.hidden = false;
    const lines = [];
    if (snap) {
      const detail = snap.totalWeeks ? `起（共 ${snap.totalWeeks} 周，¥${snap.budgetMinK}k–¥${snap.budgetMaxK}k）` : "";
      lines.push(`<div><strong>排期配置：</strong>${escapeHtml(snap.modeLabel || snap.modeId)} · ${escapeHtml(snap.startWeekLabel || snap.startWeek)}${escapeHtml(detail)}</div>`);
    }
    if (cmpIds.length > 0) {
      const names = cmpIds.map((id) => (state.projectById[id] ? state.projectById[id].title : id));
      lines.push(`<div><strong>对比项目：</strong>${escapeHtml(names.join(" / "))}</div>`);
    }
    dom.contactAttachedBody.innerHTML = lines.join("");
  }

  function applyWorkbenchToContact() {
    const finishMerge = (evalRes) => {
      const cmpObjs = getComparedProjectObjects();
      const rawUserLen = dom.inputMessage.value
        .replace(new RegExp(`${SUMMARY_BLOCK_START}[\\s\\S]*?${SUMMARY_BLOCK_END}`, "g"), "")
        .trim().length;
      const block = buildSummaryBlockText(evalRes, cmpObjs, Math.max(80, 490 - rawUserLen));
      const mergedMsg = mergeWorkbenchIntoMessage(dom.inputMessage.value, block);
      dom.inputMessage.value = mergedMsg;
      state.contact.message = mergedMsg;
      state.contact.attachedComparedIds = state.comparedIds.slice();
      state.contact.attachedPlanSnapshot = evalRes
        ? {
            modeId: evalRes.modeId,
            modeLabel: evalRes.modeLabel,
            addonIds: evalRes.addonIds.slice(),
            scaleId: evalRes.scaleId,
            startWeek: evalRes.startWeek,
            startWeekLabel: evalRes.startWeekLabel,
            totalWeeks: evalRes.totalWeeks,
            budgetMinK: evalRes.budgetMinK,
            budgetMaxK: evalRes.budgetMaxK
          }
        : { ...state.plan, addonIds: state.plan.addonIds.slice() };
      renderAttachedSnapshotCard();
      updateCharCounter();
      recheckFieldOnInput("message");
      if (state.activeErrorType === "conflict") clearContactError();
      saveContactDraft();
      dom.draftSaveStatus.textContent = "已将工作台选型与排期摘要合并至留言（保留原有文字）";
      const contactSec = $id("contact-anchor");
      if (contactSec) contactSec.scrollIntoView({ behavior: "smooth", block: "start" });
    };
    if (state.latestPlanEval && state.latestPlanEval.conflict && state.latestPlanEval.conflict.hasConflict) {
      const slots = findFeasibleStartWeeks(state.latestPlanEval.totalWeeks, state.plan.startWeek);
      if (slots.recommended) {
        const targetWeek = slots.recommended;
        commitWorkbenchMutation(() => { state.plan.startWeek = targetWeek.week; }, `顺延启动周至 ${targetWeek.label}`);
        renderEstimatorControls();
        runEvaluatePlan().then(() => {
          finishMerge(state.latestPlanEval);
          announceStatus(`已自动顺延至${targetWeek.label}并合并至咨询留言`);
        });
        return;
      }
    }
    finishMerge(state.latestPlanEval);
    announceStatus("已将选型与排期摘要非破坏式合并至咨询单");
  }

  function saveContactDraft() {
    state.contact.name = dom.inputName.value;
    state.contact.email = dom.inputEmail.value;
    state.contact.message = dom.inputMessage.value;
    writeStorageJson(STORAGE_KEYS.draft, state.contact);
  }

  function updateCharCounter() {
    const trimmedLen = dom.inputMessage.value.trim().length;
    dom.charCounter.textContent = `${trimmedLen} / 500 字（需 10～500 字）`;
    const outOfBounds = trimmedLen > 500 || (state.flaggedFields.message && trimmedLen < 10);
    dom.charCounter.setAttribute("data-invalid", String(outOfBounds));
  }

  function isFieldValid(field) {
    if (field === "name") {
      const n = dom.inputName.value.trim();
      return n.length >= 1 && n.length <= 60;
    }
    if (field === "email") return /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(dom.inputEmail.value.trim());
    if (field === "message") {
      const m = dom.inputMessage.value.trim();
      return m.length >= 10 && m.length <= 500;
    }
    return true;
  }

  function setFieldFlag(field, invalid, customHint) {
    state.flaggedFields[field] = Boolean(invalid);
    if (field === "name") {
      dom.inputName.setAttribute("aria-invalid", String(invalid));
      dom.hintName.setAttribute("data-invalid", String(invalid));
      dom.hintName.textContent = invalid ? (customHint || "请填写 1～60 字称呼") : "1～60 字";
    } else if (field === "email") {
      dom.inputEmail.setAttribute("aria-invalid", String(invalid));
      dom.hintEmail.setAttribute("data-invalid", String(invalid));
      dom.hintEmail.textContent = invalid ? (customHint || "请填写有效邮箱，如 name@company.com") : "用于接收排期确认回复";
    } else if (field === "message") {
      dom.inputMessage.setAttribute("aria-invalid", String(invalid));
      updateCharCounter();
    }
  }

  function showContactError(msg, type) {
    state.activeErrorType = type || "other";
    dom.contactErrorBox.textContent = msg;
    dom.contactErrorBox.hidden = false;
  }

  function clearContactError() {
    state.activeErrorType = null;
    dom.contactErrorBox.textContent = "";
    dom.contactErrorBox.hidden = true;
  }

  function recheckFieldOnInput(field) {
    if (state.flaggedFields[field] && isFieldValid(field)) setFieldFlag(field, false);
    const anyRemainingInvalid =
      (state.flaggedFields.name && !isFieldValid("name")) ||
      (state.flaggedFields.email && !isFieldValid("email")) ||
      (state.flaggedFields.message && !isFieldValid("message"));
    if (!anyRemainingInvalid && state.activeErrorType === "validation") clearContactError();
  }

  function handleContactSubmit(ev) {
    ev.preventDefault();
    if (state.isSubmitting) return;
    const nameValid = isFieldValid("name");
    const emailValid = isFieldValid("email");
    const msgValid = isFieldValid("message");
    if (!nameValid || !emailValid || !msgValid) {
      setFieldFlag("name", !nameValid);
      setFieldFlag("email", !emailValid);
      setFieldFlag("message", !msgValid);
      if (!nameValid) {
        showContactError("请填写有效的姓名或团队称呼（1～60 字）。", "validation");
        dom.inputName.focus();
      } else if (!emailValid) {
        showContactError("请填写格式正确的回复邮箱地址。", "validation");
        dom.inputEmail.focus();
      } else {
        showContactError(`合作留言需在 10～500 字之间（当前 ${dom.inputMessage.value.trim().length} 字）。`, "validation");
        dom.inputMessage.focus();
      }
      return;
    }
    setFieldFlag("name", false);
    setFieldFlag("email", false);
    setFieldFlag("message", false);
    clearContactError();
    const snapSrc = state.contact.attachedPlanSnapshot || state.plan;
    const planSnapPayload = {
      modeId: snapSrc.modeId,
      addonIds: (snapSrc.addonIds || []).slice(),
      scaleId: snapSrc.scaleId,
      startWeek: snapSrc.startWeek
    };
    const comparedPayload = state.contact.attachedComparedIds && state.contact.attachedComparedIds.length > 0
      ? state.contact.attachedComparedIds.slice()
      : state.comparedIds.slice();
    state.isSubmitting = true;
    dom.btnContactSubmit.disabled = true;
    dom.btnContactSubmit.setAttribute("aria-busy", "true");
    dom.btnContactSubmit.textContent = "正在提交咨询单…";
    window.LincheMockAPI.submitInquiry({
      name: dom.inputName.value.trim(),
      email: dom.inputEmail.value.trim(),
      message: dom.inputMessage.value.trim(),
      comparedProjectIds: comparedPayload,
      planSnapshot: planSnapPayload
    })
      .then((res) => {
        clearContactError();
        state.latestReceipt = res;
        dom.receiptIdText.textContent = res.inquiryId;
        dom.receiptMetaText.textContent = `收件信箱：${res.recipientEmail}（演示占位） · 您可一键复制下方摘要留存备查`;
        dom.receiptSummaryPre.textContent = res.formattedSummary;
        dom.btnContactCopy.textContent = "复制回执摘要";
        dom.btnContactCopy.removeAttribute("data-copied");
        dom.receiptBox.hidden = false;
        removeStorageKey(STORAGE_KEYS.draft);
        dom.draftSaveStatus.textContent = `咨询单已成功提交并生成回执单号 ${res.inquiryId}`;
        dom.btnContactSubmit.textContent = "提交合作咨询单";
        dom.receiptBox.scrollIntoView({ behavior: "instant", block: "nearest" });
        announceStatus(`提交成功！已生成咨询回执 ${res.inquiryId}`);
      })
      .catch((err) => {
        const code = err && err.code;
        if (code === "VALIDATION_ERROR") {
          if (err.field) setFieldFlag(err.field, true, err.message);
          showContactError(err.message, "validation");
          dom.btnContactSubmit.textContent = "提交合作咨询单";
        } else if (code === "SCHEDULE_CONFLICT") {
          showContactError(err.message, "conflict");
          dom.btnContactSubmit.textContent = "调整档期后重试";
        } else if (code === "SERVICE_BUSY") {
          showContactError(`${err.message}（您填写的姓名、邮箱与需求留言均已完好保留，请直接点击右侧按钮重试提交）`, "busy");
          dom.btnContactSubmit.textContent = "立即重试提交";
        } else {
          showContactError((err && err.message) || "提交未完成，请稍后重试。", "other");
          dom.btnContactSubmit.textContent = "立即重试提交";
        }
      })
      .finally(() => {
        state.isSubmitting = false;
        dom.btnContactSubmit.disabled = false;
        dom.btnContactSubmit.removeAttribute("aria-busy");
      });
  }

  let copyFeedbackTimer = null;
  function copyReceiptSummary() {
    const text = dom.receiptSummaryPre.textContent || "";
    if (!text) return;
    dom.btnContactCopy.setAttribute("data-copied", "true");
    dom.btnContactCopy.textContent = "已复制回执摘要 ✓";
    if (copyFeedbackTimer) clearTimeout(copyFeedbackTimer);
    copyFeedbackTimer = setTimeout(() => {
      dom.btnContactCopy.removeAttribute("data-copied");
      dom.btnContactCopy.textContent = "复制回执摘要";
    }, 2200);
    const fallbackCopy = () => {
      try {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "readonly");
        ta.style.position = "fixed";
        ta.style.top = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
      } catch (_e) {}
    };
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).catch(fallbackCopy);
    } else { fallbackCopy(); }
  }

  /* === 10. 事件绑定、键盘焦点陷阱与输入框原生 Ctrl+Z 保护 === */
  function bindEvents() {
    dom.btnTheme.addEventListener("click", () => applyTheme(state.theme === "dark" ? "light" : "dark"));
    dom.btnUndo.addEventListener("click", workbenchUndo);
    dom.btnRedo.addEventListener("click", workbenchRedo);
    dom.brandHomeLink.addEventListener("click", (ev) => {
      if (state.activeDetail) {
        ev.preventDefault();
        closeDetailToWorkspace();
        window.scrollTo(0, 0);
      }
    });
    document.addEventListener("click", (ev) => {
      const navEl = ev.target.closest("[data-nav-scroll]");
      if (navEl) {
        const sec = $id(navEl.getAttribute("data-nav-scroll"));
        if (sec) {
          ev.preventDefault();
          if (state.activeDetail) closeDetailToWorkspace();
          sec.scrollIntoView({ behavior: "smooth", block: "start" });
        }
        return;
      }
      const catBtn = ev.target.closest("[data-testid='category-option']");
      if (catBtn) {
        const nextCat = catBtn.getAttribute("data-category") || "all";
        if (state.filters.category !== nextCat) {
          state.filters.category = nextCat;
          runCatalogQuery();
        }
        return;
      }
      const suggestBtn = ev.target.closest("[data-suggest-query]");
      if (suggestBtn) {
        state.filters.query = suggestBtn.getAttribute("data-suggest-query") || "";
        state.filters.category = "all";
        state.filters.favoritesOnly = false;
        runCatalogQuery();
        return;
      }
      const calPick = ev.target.closest("[data-cal-pick]");
      if (calPick) {
        const pickedWeek = calPick.getAttribute("data-cal-pick");
        if (pickedWeek && pickedWeek !== state.plan.startWeek) {
          commitWorkbenchMutation(() => { state.plan.startWeek = pickedWeek; }, `切换启动周至 ${pickedWeek}`);
          renderEstimatorControls();
          runEvaluatePlan();
        }
        return;
      }
      const modeBtn = ev.target.closest("[data-testid='est-type']");
      if (modeBtn) {
        const mId = modeBtn.getAttribute("data-mode");
        if (mId && mId !== state.plan.modeId) {
          commitWorkbenchMutation(() => { state.plan.modeId = mId; }, "切换合作模式");
          renderEstimatorControls();
          runEvaluatePlan();
        }
        return;
      }
      const addonBtn = ev.target.closest("[data-testid='est-addon']");
      if (addonBtn) {
        const adId = addonBtn.getAttribute("data-addon");
        if (adId) {
          commitWorkbenchMutation(() => {
            state.plan.addonIds = state.plan.addonIds.includes(adId)
              ? state.plan.addonIds.filter((x) => x !== adId)
              : state.plan.addonIds.concat([adId]);
          }, "调整叠加交付模块");
          renderEstimatorControls();
          runEvaluatePlan();
        }
        return;
      }
      const tocBtn = ev.target.closest("[data-toc-id]");
      if (tocBtn) {
        const targetHeading = $id(tocBtn.getAttribute("data-toc-id"));
        if (targetHeading) {
          targetHeading.scrollIntoView({ behavior: "smooth", block: "start" });
          setTimeout(updateReadingProgressAndToc, 120);
        }
        return;
      }
      const actEl = ev.target.closest("[data-action]");
      if (!actEl) return;
      const action = actEl.getAttribute("data-action");
      const itemId = actEl.getAttribute("data-id");
      if (action === "toggle-fav" && itemId) {
        state.favoriteIds = state.favoriteIds.includes(itemId)
          ? state.favoriteIds.filter((x) => x !== itemId)
          : state.favoriteIds.concat([itemId]);
        writeStorageJson(STORAGE_KEYS.favorites, state.favoriteIds);
        renderFilterControls();
        if (state.filters.favoritesOnly) runCatalogQuery();
        else renderProjectCards();
      } else if (action === "toggle-compare" && itemId) {
        toggleCompareProject(itemId);
      } else if (action === "toggle-compare-detail" && itemId) {
        toggleCompareProject(itemId);
        if (state.detailData && state.detailData.type === "project") renderDetailPayload(state.detailData);
      } else if (action === "remove-compare" && itemId) {
        toggleCompareProject(itemId);
      } else if (action === "open-project" && itemId) {
        openDetail("project", itemId, { originSelector: `[data-testid='project-card'][data-id='${itemId}'] [data-testid='project-open']` });
      } else if (action === "open-article" && itemId) {
        openDetail("article", itemId, { originSelector: `[data-testid='article-card'][data-id='${itemId}'] [data-testid='article-open']` });
      } else if (action === "detail-jump-estimator") {
        closeDetailToWorkspace();
        const estSec = $id("estimator-anchor");
        if (estSec) estSec.scrollIntoView({ behavior: "smooth", block: "start" });
      } else if (action === "resolve-conflict") {
        const rWeek = actEl.getAttribute("data-week");
        if (rWeek && rWeek !== state.plan.startWeek) {
          commitWorkbenchMutation(() => { state.plan.startWeek = rWeek; }, "顺延启动周消解冲突");
          renderEstimatorControls();
          runEvaluatePlan();
        }
      }
    });
    dom.searchInput.addEventListener("input", () => {
      state.filters.query = dom.searchInput.value;
      dom.btnClearSearch.hidden = !state.filters.query;
      runCatalogQuery();
    });
    dom.btnClearSearch.addEventListener("click", () => {
      state.filters.query = "";
      dom.searchInput.value = "";
      dom.btnClearSearch.hidden = true;
      dom.searchInput.focus();
      runCatalogQuery();
    });
    dom.btnFavFilter.addEventListener("click", () => {
      state.filters.favoritesOnly = !state.filters.favoritesOnly;
      runCatalogQuery();
    });
    dom.sortSelect.addEventListener("change", () => {
      state.filters.sortBy = dom.sortSelect.value || "featured";
      runCatalogQuery();
    });
    dom.btnEmptyReset.addEventListener("click", () => {
      state.filters = { query: "", category: "all", sortBy: "featured", favoritesOnly: false };
      runCatalogQuery();
    });
    dom.btnClearArticleQuery.addEventListener("click", () => {
      state.filters.query = "";
      runCatalogQuery();
    });
    dom.estScaleSelect.addEventListener("change", () => {
      const nextScale = dom.estScaleSelect.value;
      if (nextScale && nextScale !== state.plan.scaleId) {
        commitWorkbenchMutation(() => { state.plan.scaleId = nextScale; }, "切换业务规模档位");
        renderEstimatorControls();
        runEvaluatePlan();
      }
    });
    dom.estWeekSelect.addEventListener("change", () => {
      const nextWeek = dom.estWeekSelect.value;
      if (nextWeek && nextWeek !== state.plan.startWeek) {
        commitWorkbenchMutation(() => { state.plan.startWeek = nextWeek; }, "切换期望启动周");
        renderEstimatorControls();
        runEvaluatePlan();
      }
    });
    dom.btnEstReset.addEventListener("click", () => {
      if (!state.bootstrap) return;
      const def = state.bootstrap.defaultPlan;
      const changed = commitWorkbenchMutation(() => {
        state.plan = { modeId: def.modeId, addonIds: (def.addonIds || []).slice(), scaleId: def.scaleId, startWeek: def.startWeek };
      }, "重置排期测算配置");
      if (changed) {
        renderEstimatorControls();
        runEvaluatePlan();
      }
    });
    dom.btnEstApply.addEventListener("click", applyWorkbenchToContact);
    dom.btnCompareOpen.addEventListener("click", () => openCompareModal(dom.btnCompareOpen));
    dom.btnCompareClear.addEventListener("click", () => {
      if (state.comparedIds.length === 0) return;
      commitWorkbenchMutation(() => { state.comparedIds = []; }, "清空对比篮");
      renderProjectCards();
      renderCompareBar();
      closeCompareModal();
    });
    dom.btnCompareClose.addEventListener("click", closeCompareModal);
    dom.compareModal.addEventListener("click", (ev) => { if (ev.target === dom.compareModal) closeCompareModal(); });
    dom.btnCompareToContact.addEventListener("click", () => {
      closeCompareModal();
      if (state.activeDetail) closeDetailToWorkspace();
      applyWorkbenchToContact();
    });
    dom.btnDetailBack.addEventListener("click", () => closeDetailToWorkspace());
    dom.btnArticlePrev.addEventListener("click", () => {
      const target = dom.btnArticlePrev.getAttribute("data-target-id");
      if (target) openDetail("article", target);
    });
    dom.btnArticleNext.addEventListener("click", () => {
      const target = dom.btnArticleNext.getAttribute("data-target-id");
      if (target) openDetail("article", target);
    });
    dom.inputName.addEventListener("input", () => { saveContactDraft(); recheckFieldOnInput("name"); });
    dom.inputEmail.addEventListener("input", () => { saveContactDraft(); recheckFieldOnInput("email"); });
    dom.inputMessage.addEventListener("input", () => { saveContactDraft(); updateCharCounter(); recheckFieldOnInput("message"); });
    dom.btnDetachSnapshot.addEventListener("click", () => {
      state.contact.attachedPlanSnapshot = null;
      state.contact.attachedComparedIds = [];
      renderAttachedSnapshotCard();
      saveContactDraft();
    });
    dom.contactForm.addEventListener("submit", handleContactSubmit);
    dom.btnContactCopy.addEventListener("click", copyReceiptSummary);
    let scrollTicking = false;
    const onScrollOrResize = () => {
      if (!state.activeDetail || scrollTicking) return;
      scrollTicking = true;
      window.requestAnimationFrame(() => {
        scrollTicking = false;
        updateReadingProgressAndToc();
      });
    };
    window.addEventListener("scroll", onScrollOrResize, { passive: true });
    window.addEventListener("resize", onScrollOrResize, { passive: true });
    window.addEventListener("popstate", () => {
      const parsed = parseUrlHash();
      const filtersChanged =
        parsed.query !== state.filters.query ||
        parsed.category !== state.filters.category ||
        parsed.sortBy !== state.filters.sortBy ||
        parsed.favoritesOnly !== state.filters.favoritesOnly;
      if (filtersChanged) {
        state.filters = {
          query: parsed.query,
          category: parsed.category,
          sortBy: parsed.sortBy,
          favoritesOnly: parsed.favoritesOnly
        };
        runCatalogQuery({ syncUrl: false });
      }
      if (parsed.detail) {
        if (!state.activeDetail || state.activeDetail.type !== parsed.detail.type || state.activeDetail.id !== parsed.detail.id) {
          openDetail(parsed.detail.type, parsed.detail.id, { pushHistory: false });
        }
      } else if (state.activeDetail) {
        closeDetailToWorkspace({ syncUrl: false });
      }
    });
    document.addEventListener("keydown", (ev) => {
      if (state.compareModalOpen) {
        if (ev.key === "Escape") {
          ev.preventDefault();
          closeCompareModal();
          return;
        }
        if (ev.key === "Tab") {
          const focusables = Array.from(
            dom.compareModalDialog.querySelectorAll('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')
          ).filter((el) => el.offsetParent !== null);
          if (focusables.length > 0) {
            const first = focusables[0];
            const last = focusables[focusables.length - 1];
            if (ev.shiftKey && document.activeElement === first) {
              ev.preventDefault();
              last.focus();
            } else if (!ev.shiftKey && document.activeElement === last) {
              ev.preventDefault();
              first.focus();
            }
          }
          return;
        }
      }
      const active = document.activeElement;
      const isTextControl =
        active &&
        ((active.tagName === "INPUT" && !["button", "checkbox", "radio", "submit", "reset"].includes(active.type)) ||
          active.tagName === "TEXTAREA" ||
          active.tagName === "SELECT" ||
          active.isContentEditable);
      if (isTextControl) return;
      if (!(ev.ctrlKey || ev.metaKey) || ev.altKey) return;
      const keyLower = (ev.key || "").toLowerCase();
      if (keyLower === "z" && !ev.shiftKey) {
        ev.preventDefault();
        workbenchUndo();
      } else if (keyLower === "y" || (keyLower === "z" && ev.shiftKey)) {
        ev.preventDefault();
        workbenchRedo();
      }
    });
  }

  /* === 11. 状态恢复、字典枚举对齐与首屏并发引导 === */
  function restorePersistedState() {
    const savedFavs = readStorageJson(STORAGE_KEYS.favorites, []);
    if (Array.isArray(savedFavs)) state.favoriteIds = savedFavs.filter((x) => typeof x === "string");
    const savedCmp = readStorageJson(STORAGE_KEYS.compared, []);
    if (Array.isArray(savedCmp)) state.comparedIds = savedCmp.filter((x) => typeof x === "string").slice(0, MAX_COMPARE);
    const savedPlan = readStorageJson(STORAGE_KEYS.plan, null);
    if (savedPlan && typeof savedPlan === "object") {
      if (typeof savedPlan.modeId === "string") state.plan.modeId = savedPlan.modeId;
      if (Array.isArray(savedPlan.addonIds)) state.plan.addonIds = savedPlan.addonIds.slice();
      if (typeof savedPlan.scaleId === "string") state.plan.scaleId = savedPlan.scaleId;
      if (typeof savedPlan.startWeek === "string") state.plan.startWeek = savedPlan.startWeek;
    }
    const savedDraft = readStorageJson(STORAGE_KEYS.draft, null);
    if (savedDraft && typeof savedDraft === "object") {
      state.contact.name = typeof savedDraft.name === "string" ? savedDraft.name : "";
      state.contact.email = typeof savedDraft.email === "string" ? savedDraft.email : "";
      state.contact.message = typeof savedDraft.message === "string" ? savedDraft.message : "";
      state.contact.attachedPlanSnapshot = savedDraft.attachedPlanSnapshot || null;
      state.contact.attachedComparedIds = Array.isArray(savedDraft.attachedComparedIds) ? savedDraft.attachedComparedIds : [];
    }
    const initialRoute = parseUrlHash();
    state.filters = {
      query: initialRoute.query,
      category: initialRoute.category,
      sortBy: initialRoute.sortBy,
      favoritesOnly: initialRoute.favoritesOnly
    };
    return initialRoute;
  }

  function validateStateAgainstBootstrap(boot) {
    if (!boot.categories.some((c) => c.id === state.filters.category)) state.filters.category = "all";
    if (!boot.sortOptions.some((s) => s.id === state.filters.sortBy)) state.filters.sortBy = "featured";
    const pCat = boot.plannerCatalog;
    const defPlan = boot.defaultPlan;
    if (!pCat.modes.some((m) => m.id === state.plan.modeId)) state.plan.modeId = defPlan.modeId;
    const validAddonIds = new Set(pCat.addons.map((a) => a.id));
    state.plan.addonIds = state.plan.addonIds.filter((id) => validAddonIds.has(id));
    if (!pCat.scales.some((s) => s.id === state.plan.scaleId)) state.plan.scaleId = defPlan.scaleId;
    if (!pCat.calendarWeeks.some((w) => w.selectableAsStart && w.week === state.plan.startWeek)) {
      state.plan.startWeek = defPlan.startWeek;
    }
  }

  function boot() {
    cacheDom();
    applyTheme(state.theme);
    const initialRoute = restorePersistedState();
    dom.inputName.value = state.contact.name;
    dom.inputEmail.value = state.contact.email;
    dom.inputMessage.value = state.contact.message;
    updateCharCounter();
    syncHistoryButtons();
    bindEvents();
    if (!window.LincheMockAPI) {
      dom.demoNoticeText.textContent = "错误：未检测到本地模拟后端服务 window.LincheMockAPI。";
      return;
    }
    const catalogTicket = catalogChannel.next();
    Promise.all([
      window.LincheMockAPI.getBootstrap(),
      window.LincheMockAPI.queryCatalog(
        {
          query: state.filters.query,
          category: state.filters.category,
          sortBy: state.filters.sortBy,
          favoritesOnly: state.filters.favoritesOnly,
          favoriteIds: state.favoriteIds.slice()
        },
        { signal: catalogTicket.signal }
      )
    ])
      .then(([bootData, catalogData]) => {
        state.bootstrap = bootData;
        validateStateAgainstBootstrap(bootData);
        renderBootstrapProfile();
        renderFilterControls();
        renderEstimatorControls();
        if (catalogTicket.isCurrent() && catalogData) {
          (catalogData.projects || []).forEach((p) => { state.projectById[p.id] = p; });
          state.catalog.projects = catalogData.projects || [];
          state.catalog.articles = catalogData.articles || [];
          renderProjectCards();
          renderArticleCards();
        }
        ensureComparedProjectsLoaded();
        renderCompareBar();
        renderAttachedSnapshotCard();
        runEvaluatePlan();
        if (initialRoute.detail) {
          openDetail(initialRoute.detail.type, initialRoute.detail.id, { pushHistory: false });
        }
      })
      .catch((err) => {
        if (err && err.code === "ABORTED") return;
        dom.demoNoticeText.textContent = `初始化模拟后端数据失败：${(err && err.message) || "未知错误"}`;
      });
  }
  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", boot); } else {
    boot();
  }
})();

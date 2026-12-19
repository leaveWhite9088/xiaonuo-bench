/* 林澈 · 顾问工作台前端应用（纯原生零依赖 · 离线 file:// · 异步竞态安全） */
(function initLincheWorkbench() {
  "use strict";

  var STORAGE_KEY = "linche_hub_state_v1";
  var MAX_COMPARE = 3;
  var MAX_HISTORY = 50;
  var PLAN_BLOCK_START = "【已附带工作台方案】";
  var PLAN_BLOCK_END = "【/已附带工作台方案】";
  var EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;
  var SERIES_COLOR_VARS = ["--series-1", "--series-2", "--series-3"];

  var state = {
    theme: "light",
    bootstrap: null,
    catalog: {
      query: "",
      category: "all",
      sortBy: "featured",
      favoritesOnly: false
    },
    projects: [],
    articles: [],
    projectIndex: Object.create(null),
    articleIndex: Object.create(null),
    suggestedKeywords: [],
    favoriteIds: [],
    comparedIds: [],
    plan: {
      modeId: "",
      addonIds: [],
      scaleId: "",
      startWeek: ""
    },
    planResult: null,
    planAttached: true,
    contactDraft: {
      name: "",
      email: "",
      message: ""
    },
    fieldErrors: {
      name: "",
      email: "",
      message: ""
    },
    bannerError: "",
    bannerErrorKind: "",
    receipt: null,
    isSubmitting: false,
    undoStack: [],
    redoStack: [],
    view: {
      mode: "list",
      detailType: null,
      detailId: null
    },
    currentDetail: null,
    lastListAnchor: {
      scrollY: 0,
      focusType: null,
      focusId: null
    },
    compareOpen: false,
    compareOriginEl: null,
    activeTocId: ""
  };

  var catalogChannel = { ctrl: null, seq: 0 };
  var detailChannel = { ctrl: null, seq: 0 };
  var planChannel = { ctrl: null, seq: 0 };
  var toastTimer = null;
  var copyResetTimer = null;
  var scrollTicking = false;
  var tocObserver = null;
  var isBooted = false;

  var dom = {};

  /* ==================== 工具函数 ==================== */
  function $(id) {
    return document.getElementById(id);
  }

  function escapeHtml(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function cloneJson(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function normalizeIds(ids) {
    if (!Array.isArray(ids)) return [];
    var seen = Object.create(null);
    var out = [];
    for (var i = 0; i < ids.length; i += 1) {
      var id = String(ids[i] || "").trim();
      if (id && !seen[id]) {
        seen[id] = true;
        out.push(id);
      }
    }
    return out;
  }

  function normalizePlan(plan) {
    var src = plan || {};
    var addons = normalizeIds(src.addonIds).sort();
    return {
      modeId: String(src.modeId || ""),
      addonIds: addons,
      scaleId: String(src.scaleId || ""),
      startWeek: String(src.startWeek || "")
    };
  }

  function snapshotWorkbench() {
    return {
      comparedIds: state.comparedIds.slice(0, MAX_COMPARE),
      plan: normalizePlan(state.plan)
    };
  }

  function snapshotsEqual(a, b) {
    if (!a || !b) return false;
    if (a.comparedIds.length !== b.comparedIds.length) return false;
    for (var i = 0; i < a.comparedIds.length; i += 1) {
      if (a.comparedIds[i] !== b.comparedIds[i]) return false;
    }
    var pa = normalizePlan(a.plan);
    var pb = normalizePlan(b.plan);
    if (
      pa.modeId !== pb.modeId ||
      pa.scaleId !== pb.scaleId ||
      pa.startWeek !== pb.startWeek ||
      pa.addonIds.length !== pb.addonIds.length
    ) {
      return false;
    }
    for (var j = 0; j < pa.addonIds.length; j += 1) {
      if (pa.addonIds[j] !== pb.addonIds[j]) return false;
    }
    return true;
  }

  function isAbortError(err) {
    return Boolean(err && (err.name === "AbortError" || err.code === "ABORTED"));
  }

  function getCssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function isEditableTarget(el) {
    if (!el || typeof el !== "object") return false;
    var tag = el.tagName ? el.tagName.toUpperCase() : "";
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
    if (el.isContentEditable) return true;
    return false;
  }

  function showToast(msg) {
    if (!dom.toastRegion) return;
    dom.toastRegion.textContent = msg;
    dom.toastRegion.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      dom.toastRegion.hidden = true;
    }, 2600);
  }

  /* ==================== 本地持久化 ==================== */
  function loadPersisted() {
    try {
      var raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return null;
      var data = JSON.parse(raw);
      return data && typeof data === "object" ? data : null;
    } catch (_e) {
      return null;
    }
  }

  function savePersisted() {
    try {
      var payload = {
        theme: state.theme,
        favoriteIds: state.favoriteIds.slice(),
        comparedIds: state.comparedIds.slice(0, MAX_COMPARE),
        plan: normalizePlan(state.plan),
        planAttached: Boolean(state.planAttached),
        contactDraft: {
          name: state.contactDraft.name,
          email: state.contactDraft.email,
          message: state.contactDraft.message
        }
      };
      localStorage.setItem(STORAGE_KEY, JSON.stringify(payload));
    } catch (_e) {}
  }

  function validateLoadedPlan(savedPlan, bootstrap) {
    var def = normalizePlan(bootstrap.defaultPlan);
    if (!savedPlan || typeof savedPlan !== "object") return def;
    var cat = bootstrap.plannerCatalog;
    var modeOk = cat.modes.some(function (m) { return m.id === savedPlan.modeId; });
    var scaleOk = cat.scales.some(function (s) { return s.id === savedPlan.scaleId; });
    var weekOk = cat.calendarWeeks.some(function (w) { return w.selectableAsStart && w.week === savedPlan.startWeek; });
    var validAddons = normalizeIds(savedPlan.addonIds).filter(function (aid) {
      return cat.addons.some(function (a) { return a.id === aid; });
    });
    return {
      modeId: modeOk ? savedPlan.modeId : def.modeId,
      addonIds: validAddons.sort(),
      scaleId: scaleOk ? savedPlan.scaleId : def.scaleId,
      startWeek: weekOk ? savedPlan.startWeek : def.startWeek
    };
  }

  /* ==================== 主题切换 ==================== */
  function applyTheme(theme, persist) {
    var next = theme === "dark" ? "dark" : "light";
    state.theme = next;
    document.documentElement.setAttribute("data-theme", next);
    if (dom.themeLabel) {
      dom.themeLabel.textContent = next === "dark" ? "浅色" : "深色";
    }
    if (dom.btnTheme) {
      var label = next === "dark" ? "切换为浅色主题" : "切换为深色主题";
      dom.btnTheme.setAttribute("aria-label", label);
      dom.btnTheme.setAttribute("title", label);
    }
    if (persist) savePersisted();
    if (state.compareOpen) {
      renderCompareModalContent();
    }
  }

  /* ==================== 工作台撤销 / 重做 ==================== */
  function updateHistoryButtons() {
    if (dom.btnUndo) dom.btnUndo.disabled = state.undoStack.length === 0;
    if (dom.btnRedo) dom.btnRedo.disabled = state.redoStack.length === 0;
  }

  function applyWorkbenchSnapshot(snap) {
    state.comparedIds = normalizeIds(snap.comparedIds).slice(0, MAX_COMPARE);
    state.plan = normalizePlan(snap.plan);
    savePersisted();
    syncProjectCardStates();
    renderCompareBar();
    renderEstimatorControlsState();
    renderCalendarGrid();
    renderContactAttachedCard();
    if (state.view.mode === "detail" && state.view.detailType === "project" && state.currentDetail) {
      renderProjectDetailActions(state.currentDetail);
    }
    if (state.compareOpen) {
      renderCompareModalContent();
    }
    runEvaluatePlan();
  }

  function commitWorkbench(mutator, reasonLabel) {
    var before = snapshotWorkbench();
    mutator();
    var after = snapshotWorkbench();
    if (snapshotsEqual(before, after)) {
      return false;
    }
    state.undoStack.push(before);
    if (state.undoStack.length > MAX_HISTORY) {
      state.undoStack.shift();
    }
    state.redoStack = [];
    updateHistoryButtons();
    savePersisted();
    if (reasonLabel) {
      showToast(reasonLabel);
    }
    return true;
  }

  function undoWorkbench() {
    if (state.undoStack.length === 0) return;
    var current = snapshotWorkbench();
    var prev = state.undoStack.pop();
    state.redoStack.push(current);
    updateHistoryButtons();
    applyWorkbenchSnapshot(prev);
    showToast("已撤销上一步工作台操作");
  }

  function redoWorkbench() {
    if (state.redoStack.length === 0) return;
    var current = snapshotWorkbench();
    var next = state.redoStack.pop();
    state.undoStack.push(current);
    updateHistoryButtons();
    applyWorkbenchSnapshot(next);
    showToast("已重做工作台操作");
  }

  /* ==================== 异步接口通道 ==================== */
  function runCatalogQuery() {
    if (catalogChannel.ctrl) {
      try {
        catalogChannel.ctrl.abort();
      } catch (_e) {}
    }
    var ctrl = new AbortController();
    catalogChannel.ctrl = ctrl;
    var seq = ++catalogChannel.seq;

    if (dom.catalogLoadingPill) dom.catalogLoadingPill.hidden = false;
    if (dom.projectList) dom.projectList.classList.add("is-updating");
    if (dom.articleList) dom.articleList.classList.add("is-updating");

    return window.LincheMockAPI.queryCatalog(
      {
        query: state.catalog.query,
        category: state.catalog.category,
        sortBy: state.catalog.sortBy,
        favoritesOnly: state.catalog.favoritesOnly,
        favoriteIds: state.favoriteIds.slice()
      },
      { signal: ctrl.signal }
    )
      .then(function (res) {
        if (seq !== catalogChannel.seq) return null;
        state.projects = Array.isArray(res.projects) ? res.projects : [];
        state.articles = Array.isArray(res.articles) ? res.articles : [];

        state.projects.forEach(function (p) {
          state.projectIndex[p.id] = p;
        });
        state.articles.forEach(function (a) {
          state.articleIndex[a.id] = a;
        });

        if (state.suggestedKeywords.length === 0 && (state.projects.length > 0 || state.articles.length > 0)) {
          buildSuggestedKeywords();
        }

        renderCatalogLists();
        renderCompareBar();
        renderContactAttachedCard();
        if (state.compareOpen) {
          renderCompareModalContent();
        }
        return res;
      })
      .catch(function (err) {
        if (isAbortError(err) || seq !== catalogChannel.seq) return null;
        if (dom.catalogStatusText) {
          dom.catalogStatusText.textContent = "加载列表时出现异常：" + (err && err.message ? err.message : "请重试");
        }
        return null;
      })
      .finally(function () {
        if (seq === catalogChannel.seq) {
          if (dom.catalogLoadingPill) dom.catalogLoadingPill.hidden = true;
          if (dom.projectList) dom.projectList.classList.remove("is-updating");
          if (dom.articleList) dom.articleList.classList.remove("is-updating");
        }
      });
  }

  function buildSuggestedKeywords() {
    var picks = [];
    var seen = Object.create(null);
    function pushTag(t) {
      var s = String(t || "").trim();
      if (!s || s.length > 6 || seen[s]) return;
      seen[s] = true;
      picks.push(s);
    }
    state.projects.forEach(function (p) {
      (p.tags || []).slice(0, 2).forEach(pushTag);
    });
    state.articles.forEach(function (a) {
      (a.tags || []).slice(0, 1).forEach(pushTag);
    });
    state.suggestedKeywords = picks.slice(0, 6);
  }

  function runEvaluatePlan() {
    if (!state.bootstrap) return Promise.resolve(null);
    if (planChannel.ctrl) {
      try {
        planChannel.ctrl.abort();
      } catch (_e) {}
    }
    var ctrl = new AbortController();
    planChannel.ctrl = ctrl;
    var seq = ++planChannel.seq;

    if (dom.estLoadingPill) dom.estLoadingPill.hidden = false;
    if (dom.estResult) dom.estResult.classList.add("is-updating");

    return window.LincheMockAPI.evaluatePlan(normalizePlan(state.plan), { signal: ctrl.signal })
      .then(function (res) {
        if (seq !== planChannel.seq) return null;
        state.planResult = res;
        renderEstimatorResult();
        renderCalendarGrid();
        renderContactAttachedCard();
        return res;
      })
      .catch(function (err) {
        if (isAbortError(err) || seq !== planChannel.seq) return null;
        if (dom.estResult) {
          dom.estResult.innerHTML = '<p class="field-error">测算失败：' + escapeHtml(err && err.message ? err.message : "请重试") + "</p>";
        }
        return null;
      })
      .finally(function () {
        if (seq === planChannel.seq) {
          if (dom.estLoadingPill) dom.estLoadingPill.hidden = true;
          if (dom.estResult) dom.estResult.classList.remove("is-updating");
        }
      });
  }

  function loadDetail(type, id) {
    if (detailChannel.ctrl) {
      try {
        detailChannel.ctrl.abort();
      } catch (_e) {}
    }
    var ctrl = new AbortController();
    detailChannel.ctrl = ctrl;
    var seq = ++detailChannel.seq;

    if (dom.detailLoadingPill) dom.detailLoadingPill.hidden = false;
    if (dom.detailBody) dom.detailBody.classList.add("is-updating");
    if (dom.detailErrorCard) dom.detailErrorCard.hidden = true;
    if (dom.detailLayout) dom.detailLayout.hidden = false;

    return window.LincheMockAPI.getDetail({ type: type, id: id }, { signal: ctrl.signal })
      .then(function (res) {
        if (seq !== detailChannel.seq) return null;
        if (state.view.mode !== "detail" || state.view.detailType !== type || state.view.detailId !== id) {
          return null;
        }
        state.currentDetail = res;
        if (res.type === "project") {
          state.projectIndex[res.item.id] = res.item;
          renderProjectDetail(res.item);
        } else {
          state.articleIndex[res.item.id] = res.item;
          renderArticleDetail(res.item);
        }
        updateReadingProgress();
        return res;
      })
      .catch(function (err) {
        if (isAbortError(err) || seq !== detailChannel.seq) return null;
        if (state.view.mode !== "detail") return null;
        state.currentDetail = null;
        if (dom.detailLayout) dom.detailLayout.hidden = true;
        if (dom.detailErrorCard) {
          dom.detailErrorCard.hidden = false;
          dom.detailErrorCard.innerHTML =
            '<p class="empty-title">找不到对应的内容档案</p>' +
            '<p class="empty-desc">' + escapeHtml(err && err.message ? err.message : "链接可能已失效。") + "</p>" +
            '<div class="empty-actions"><button type="button" class="btn btn-primary btn-sm" id="detail-err-back">返回方案与手记列表</button></div>';
          var back = $("detail-err-back");
          if (back) back.addEventListener("click", goBackToCatalog);
        }
        return null;
      })
      .finally(function () {
        if (seq === detailChannel.seq) {
          if (dom.detailLoadingPill) dom.detailLoadingPill.hidden = true;
          if (dom.detailBody) dom.detailBody.classList.remove("is-updating");
        }
      });
  }

  /* ==================== 排期冲突辅助 ==================== */
  function findNearestFreeStartWeek(totalWeeks) {
    if (!state.bootstrap) return null;
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks || [];
    var dur = Math.max(1, Number(totalWeeks) || 1);
    var curIdx = weeks.findIndex(function (w) { return w.week === state.plan.startWeek; });
    if (curIdx < 0) curIdx = 0;

    function isSpanFree(startIdx) {
      if (startIdx < 0 || startIdx + dur > weeks.length) return false;
      for (var k = startIdx; k < startIdx + dur; k += 1) {
        if (weeks[k].busy) return false;
      }
      return true;
    }

    for (var i = curIdx + 1; i < weeks.length; i += 1) {
      if (weeks[i].selectableAsStart && isSpanFree(i)) return weeks[i];
    }
    for (var j = 0; j < curIdx; j += 1) {
      if (weeks[j].selectableAsStart && isSpanFree(j)) return weeks[j];
    }
    return null;
  }

  function shiftToFreeStartWeek() {
    if (!state.planResult) return;
    var target = findNearestFreeStartWeek(state.planResult.totalWeeks);
    if (!target) {
      showToast("当前周期较长，暂无连续空闲窗口，请减少附加模块或调整规模");
      return;
    }
    var changed = commitWorkbench(function () {
      state.plan.startWeek = target.week;
    }, "已调整至最近空闲档期：" + target.label);
    if (changed) {
      renderEstimatorControlsState();
      renderCalendarGrid();
      runEvaluatePlan();
    }
  }

  /* ==================== 首屏与目录渲染 ==================== */
  function renderBootstrap() {
    var b = state.bootstrap;
    var p = b.profile;

    document.title = p.name + " · " + p.studio;
    if (dom.brandName) dom.brandName.textContent = p.name;
    if (dom.heroStudio) dom.heroStudio.textContent = p.studio;
    if (dom.heroTitle) dom.heroTitle.textContent = p.tagline;
    if (dom.heroBio) dom.heroBio.textContent = p.bio;
    if (dom.demoNotice) dom.demoNotice.textContent = p.demoNotice;
    if (dom.heroLocation) dom.heroLocation.textContent = p.location;
    if (dom.heroEmail) dom.heroEmail.textContent = p.contactEmail;
    if (dom.heroEmailNote) dom.heroEmailNote.textContent = p.contactEmailNote;
    if (dom.contactEmailDisplay) dom.contactEmailDisplay.textContent = p.contactEmail;
    if (dom.contactEmailNote) dom.contactEmailNote.textContent = p.contactEmailNote;
    if (dom.footerStudio) dom.footerStudio.textContent = p.studio;

    if (dom.heroMetrics) {
      dom.heroMetrics.innerHTML = (p.metrics || [])
        .map(function (m) {
          return (
            '<div class="ledger-metric-row">' +
            "<dt>" + escapeHtml(m.label) + "</dt>" +
            "<dd>" + escapeHtml(m.value) + "</dd>" +
            "</div>"
          );
        })
        .join("");
    }

    var weeks = b.plannerCatalog.calendarWeeks || [];
    var freeStartCount = weeks.filter(function (w) { return w.selectableAsStart && !w.busy; }).length;
    var busyCount = weeks.filter(function (w) { return w.busy; }).length;
    if (dom.heroAvailText) {
      dom.heroAvailText.textContent = "近期 " + freeStartCount + " 周可启动 · " + busyCount + " 周已约满";
    }
    if (dom.heroAvailStrip) {
      dom.heroAvailStrip.innerHTML = weeks
        .map(function (w) {
          var cls = "avail-cell";
          if (w.busy) cls += " is-busy";
          else if (!w.selectableAsStart) cls += " is-horizon";
          return '<span class="' + cls + '" title="' + escapeHtml(w.label + (w.busy ? " · " + w.busyReason : w.selectableAsStart ? " · 可启动" : " · 顺延校验")) + '"></span>';
        })
        .join("");
    }

    if (dom.categoryFilter) {
      dom.categoryFilter.innerHTML = (b.categories || [])
        .map(function (cat) {
          var active = state.catalog.category === cat.id;
          return (
            '<button type="button" class="chip-btn" data-testid="category-option" data-category="' +
            escapeHtml(cat.id) +
            '" aria-pressed="' +
            (active ? "true" : "false") +
            '" data-active="' +
            (active ? "true" : "false") +
            '">' +
            escapeHtml(cat.label) +
            "</button>"
          );
        })
        .join("");
    }

    if (dom.sortControl) {
      dom.sortControl.innerHTML = (b.sortOptions || [])
        .map(function (opt) {
          return '<option value="' + escapeHtml(opt.id) + '">' + escapeHtml(opt.label) + "</option>";
        })
        .join("");
      dom.sortControl.value = state.catalog.sortBy;
    }

    renderEstimatorStaticControls();
    updateFavFilterUI();
  }

  function updateCategoryFilterUI() {
    if (!dom.categoryFilter) return;
    var btns = dom.categoryFilter.querySelectorAll("[data-testid='category-option']");
    for (var i = 0; i < btns.length; i += 1) {
      var btn = btns[i];
      var active = btn.getAttribute("data-category") === state.catalog.category;
      btn.setAttribute("aria-pressed", active ? "true" : "false");
      btn.setAttribute("data-active", active ? "true" : "false");
    }
  }

  function updateFavFilterUI() {
    if (dom.favFilter) {
      var active = Boolean(state.catalog.favoritesOnly);
      dom.favFilter.setAttribute("aria-pressed", active ? "true" : "false");
      dom.favFilter.setAttribute("data-active", active ? "true" : "false");
    }
    if (dom.favFilterCount) {
      dom.favFilterCount.textContent = String(state.favoriteIds.length);
    }
  }

  function buildEmptyStateHtml(title, desc, showFavReset) {
    var btns = [];
    if (state.catalog.query) {
      btns.push('<button type="button" class="btn btn-primary btn-sm" data-empty-action="clear-query">清空搜索词</button>');
    }
    if (showFavReset) {
      btns.push('<button type="button" class="btn btn-secondary btn-sm" data-empty-action="clear-fav">取消只看收藏</button>');
    }
    btns.push('<button type="button" class="btn btn-secondary btn-sm" data-empty-action="reset-all">重置全部筛选</button>');

    var chipsHtml = "";
    if (state.suggestedKeywords.length > 0) {
      chipsHtml =
        '<div class="empty-suggestions"><span>试试这些关键词：</span>' +
        state.suggestedKeywords
          .map(function (kw) {
            return '<button type="button" class="suggestion-chip" data-empty-keyword="' + escapeHtml(kw) + '">' + escapeHtml(kw) + "</button>";
          })
          .join("") +
        "</div>";
    }

    return (
      '<p class="empty-title">' + escapeHtml(title) + "</p>" +
      '<p class="empty-desc">' + escapeHtml(desc) + "</p>" +
      '<div class="empty-actions">' + btns.join("") + "</div>" +
      chipsHtml
    );
  }

  function renderCatalogLists() {
    var pLen = state.projects.length;
    var aLen = state.articles.length;
    var hasQuery = Boolean(state.catalog.query.trim());
    var favSet = Object.create(null);
    state.favoriteIds.forEach(function (id) { favSet[id] = true; });
    var cmpSet = Object.create(null);
    state.comparedIds.forEach(function (id) { cmpSet[id] = true; });

    if (dom.catalogStatusText) {
      var parts = ["共匹配 " + pLen + " 份代表方案、" + aLen + " 篇实测手记"];
      if (hasQuery) parts.push("关键词：“" + state.catalog.query.trim() + "”");
      if (state.catalog.favoritesOnly) parts.push("仅显示已收藏方案");
      dom.catalogStatusText.textContent = parts.join(" · ");
    }

    if (dom.projectsCount) dom.projectsCount.textContent = pLen + " 份方案";
    if (dom.articlesCount) dom.articlesCount.textContent = aLen + " 篇手记";

    if (pLen === 0 && aLen === 0) {
      dom.globalEmptyState.setAttribute("data-testid", "empty-state");
      dom.globalEmptyState.innerHTML = buildEmptyStateHtml(
        "没有找到匹配的项目方案或实测手记",
        "当前搜索词或筛选组合未命中记录。你可以一键清空条件，或点击下方常用关键词继续检索。",
        state.catalog.favoritesOnly
      );
      dom.globalEmptyState.hidden = false;
      dom.projectsEmptyState.removeAttribute("data-testid");
      dom.projectsEmptyState.hidden = true;
    } else if (pLen === 0) {
      dom.globalEmptyState.removeAttribute("data-testid");
      dom.globalEmptyState.hidden = true;
      dom.projectsEmptyState.setAttribute("data-testid", "empty-state");
      dom.projectsEmptyState.innerHTML = buildEmptyStateHtml(
        state.catalog.favoritesOnly ? "当前收藏夹下暂无符合条件的方案" : "该筛选条件下暂无代表方案",
        state.catalog.favoritesOnly
          ? "先在方案卡片上点击“收藏”，或取消“只看收藏”开关浏览全部代表方案。"
          : "可以切换回全部方向或清空搜索词恢复展示。",
        state.catalog.favoritesOnly
      );
      dom.projectsEmptyState.hidden = false;
    } else {
      dom.globalEmptyState.setAttribute("data-testid", "empty-state");
      dom.globalEmptyState.hidden = true;
      dom.projectsEmptyState.removeAttribute("data-testid");
      dom.projectsEmptyState.hidden = true;
    }

    if (dom.projectList) {
      dom.projectList.innerHTML = state.projects
        .map(function (proj) {
          var isFav = Boolean(favSet[proj.id]);
          var isCmp = Boolean(cmpSet[proj.id]);
          var delivs = (proj.deliverables || [])
            .slice(0, 2)
            .map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; })
            .join("");
          var tags = (proj.tags || [])
            .map(function (t) { return '<span class="tag-pill">' + escapeHtml(t) + "</span>"; })
            .join("");
          return (
            '<article class="project-card' + (isCmp ? " is-compared" : "") + '" data-testid="project-card" data-id="' + escapeHtml(proj.id) + '">' +
            '<div class="card-meta-row">' +
            '<span class="cat-badge">' + escapeHtml(proj.categoryLabel) + "</span>" +
            "<span>" + escapeHtml(proj.date) + "</span>" +
            "<span>" + escapeHtml(proj.durationHint) + "</span>" +
            '<span class="depth-badge">复杂度 ' + escapeHtml(proj.depthScore) + "</span>" +
            "</div>" +
            '<button type="button" class="card-title-btn" data-open-type="project" data-open-id="' + escapeHtml(proj.id) + '">' + escapeHtml(proj.title) + "</button>" +
            '<p class="card-summary">' + escapeHtml(proj.summary) + "</p>" +
            '<ul class="card-deliverables">' + delivs + "</ul>" +
            '<div class="tag-row">' + tags + "</div>" +
            '<div class="card-footer-actions">' +
            '<button type="button" class="btn btn-secondary btn-sm card-open-btn" data-testid="project-open" data-open-type="project" data-open-id="' + escapeHtml(proj.id) + '">查看方案</button>' +
            '<button type="button" class="toggle-pill is-fav" data-testid="favorite-btn" data-id="' + escapeHtml(proj.id) + '" aria-pressed="' + (isFav ? "true" : "false") + '" data-favorited="' + (isFav ? "true" : "false") + '">' +
            (isFav ? "★ 已收藏" : "☆ 收藏") +
            "</button>" +
            '<button type="button" class="toggle-pill is-cmp" data-testid="compare-toggle" data-id="' + escapeHtml(proj.id) + '" aria-pressed="' + (isCmp ? "true" : "false") + '" data-compared="' + (isCmp ? "true" : "false") + '">' +
            (isCmp ? "✓ 已选对比" : "+ 对比") +
            "</button>" +
            "</div>" +
            "</article>"
          );
        })
        .join("");
    }

    if (dom.articleList) {
      if (aLen === 0 && pLen > 0) {
        dom.articleList.innerHTML =
          '<p class="muted-text">当前搜索词未命中实测手记，上方展示了匹配的项目方案。</p>';
      } else {
        dom.articleList.innerHTML = state.articles
          .map(function (art) {
            var tags = (art.tags || [])
              .map(function (t) { return '<span class="tag-pill">' + escapeHtml(t) + "</span>"; })
              .join("");
            return (
              '<article class="article-card" data-testid="article-card" data-id="' + escapeHtml(art.id) + '">' +
              '<div class="card-meta-row">' +
              '<span class="cat-badge">' + escapeHtml(art.category) + "</span>" +
              "<span>" + escapeHtml(art.date) + "</span>" +
              "<span>约 " + escapeHtml(art.readingMinutes) + " 分钟</span>" +
              "</div>" +
              '<button type="button" class="card-title-btn" data-open-type="article" data-open-id="' + escapeHtml(art.id) + '">' + escapeHtml(art.title) + "</button>" +
              '<p class="card-summary">' + escapeHtml(art.summary) + "</p>" +
              '<div class="tag-row">' + tags + "</div>" +
              '<div class="card-footer-actions">' +
              '<span class="toc-hint">' + escapeHtml(art.tocCount) + " 个章节</span>" +
              '<button type="button" class="btn btn-secondary btn-sm" data-testid="article-open" data-open-type="article" data-open-id="' + escapeHtml(art.id) + '">阅读全文</button>' +
              "</div>" +
              "</article>"
            );
          })
          .join("");
      }
    }
  }

  function syncProjectCardStates() {
    if (!dom.projectList) return;
    var favSet = Object.create(null);
    state.favoriteIds.forEach(function (id) { favSet[id] = true; });
    var cmpSet = Object.create(null);
    state.comparedIds.forEach(function (id) { cmpSet[id] = true; });

    var cards = dom.projectList.querySelectorAll("[data-testid='project-card']");
    for (var i = 0; i < cards.length; i += 1) {
      var card = cards[i];
      var id = card.getAttribute("data-id");
      var isFav = Boolean(favSet[id]);
      var isCmp = Boolean(cmpSet[id]);
      card.classList.toggle("is-compared", isCmp);
      var fBtn = card.querySelector("[data-testid='favorite-btn']");
      if (fBtn) {
        fBtn.setAttribute("aria-pressed", isFav ? "true" : "false");
        fBtn.setAttribute("data-favorited", isFav ? "true" : "false");
        fBtn.textContent = isFav ? "★ 已收藏" : "☆ 收藏";
      }
      var cBtn = card.querySelector("[data-testid='compare-toggle']");
      if (cBtn) {
        cBtn.setAttribute("aria-pressed", isCmp ? "true" : "false");
        cBtn.setAttribute("data-compared", isCmp ? "true" : "false");
        cBtn.textContent = isCmp ? "✓ 已选对比" : "+ 对比";
      }
    }
    updateFavFilterUI();
  }

  /* ==================== 对比栏与原生 SVG 多维对比弹窗 ==================== */
  function renderCompareBar() {
    if (!dom.compareBar) return;
    var visible = state.comparedIds.length > 0 && state.view.mode === "list";
    dom.compareBar.hidden = !visible;
    document.body.classList.toggle("has-compare-bar", visible);
    if (!visible) return;

    dom.compareCountBadge.textContent = "已选 " + state.comparedIds.length + " / " + MAX_COMPARE;
    dom.compareBarChips.innerHTML = state.comparedIds
      .map(function (id) {
        var proj = state.projectIndex[id];
        var label = proj ? proj.title : id;
        return (
          '<span class="cmp-bar-chip" title="' + escapeHtml(label) + '">' +
          escapeHtml(label) +
          '<button type="button" class="cmp-bar-chip-rm" data-cmp-remove="' + escapeHtml(id) + '" aria-label="移出对比 ' + escapeHtml(label) + '">×</button>' +
          "</span>"
        );
      })
      .join("");
  }

  function renderCompareRadarSvg(items) {
    if (!items || items.length === 0) {
      return "";
    }
    var axes = items[0].radarAxes || Object.keys(items[0].metrics || {});
    var axisCount = axes.length;
    if (axisCount < 3) return "";

    var w = 460;
    var h = 320;
    var cx = 230;
    var cy = 160;
    var r = 92;
    var levels = [25, 50, 75, 100];
    var colors = SERIES_COLOR_VARS.map(function (v) { return getCssVar(v) || "#0f4c5c"; });
    var gridColor = getCssVar("--chart-grid") || "#cbd5e1";
    var labelColor = getCssVar("--chart-label") || "#293645";
    var tickColor = getCssVar("--chart-tick") || "#526071";
    var surfaceColor = getCssVar("--surface") || "#ffffff";

    function pointAt(idx, ratio) {
      var angle = -Math.PI / 2 + (idx * 2 * Math.PI) / axisCount;
      return {
        x: cx + Math.cos(angle) * r * ratio,
        y: cy + Math.sin(angle) * r * ratio,
        angle: angle
      };
    }

    var parts = [
      '<svg class="compare-svg" data-testid="compare-chart" viewBox="0 0 ' + w + " " + h + '" width="' + w + '" height="' + h + '" role="img" aria-labelledby="compare-chart-title">',
      '<title id="compare-chart-title">所选方案多维能力对比雷达图</title>'
    ];

    levels.forEach(function (lv) {
      var ratio = lv / 100;
      var pts = [];
      for (var i = 0; i < axisCount; i += 1) {
        var pt = pointAt(i, ratio);
        pts.push(pt.x.toFixed(1) + "," + pt.y.toFixed(1));
      }
      parts.push(
        '<polygon points="' + pts.join(" ") + '" fill="none" stroke="' + escapeHtml(gridColor) + '" stroke-width="' + (lv === 100 ? "1.4" : "1") + '" stroke-dasharray="' + (lv === 100 ? "" : "3,3") + '" />'
      );
      if (lv === 50 || lv === 100) {
        parts.push(
          '<text x="' + (cx + 8) + '" y="' + (cy - r * ratio + (lv === 100 ? 15 : 11)) + '" fill="' + escapeHtml(tickColor) + '" font-size="10.5" font-family="inherit">' + lv + "</text>"
        );
      }
    });

    for (var i = 0; i < axisCount; i += 1) {
      var outer = pointAt(i, 1);
      parts.push(
        '<line x1="' + cx + '" y1="' + cy + '" x2="' + outer.x.toFixed(1) + '" y2="' + outer.y.toFixed(1) + '" stroke="' + escapeHtml(gridColor) + '" stroke-width="1" />'
      );
      var lbl = pointAt(i, 1.24);
      var cos = Math.cos(lbl.angle);
      var sin = Math.sin(lbl.angle);
      var anchor = "middle";
      var dx = 0;
      var dy = 4;
      if (cos > 0.25) {
        anchor = "start";
        dx = 6;
      } else if (cos < -0.25) {
        anchor = "end";
        dx = -6;
      }
      if (sin < -0.6) dy = -4;
      else if (sin > 0.6) dy = 14;
      parts.push(
        '<text x="' + (lbl.x + dx).toFixed(1) + '" y="' + (lbl.y + dy).toFixed(1) + '" text-anchor="' + anchor + '" fill="' + escapeHtml(labelColor) + '" font-size="13" font-weight="600" font-family="inherit">' +
        escapeHtml(axes[i]) +
        "</text>"
      );
    }

    items.forEach(function (item, sIdx) {
      var stroke = colors[sIdx % colors.length];
      var pts = [];
      var dots = [];
      for (var k = 0; k < axisCount; k += 1) {
        var score = Number(item.metrics && item.metrics[axes[k]]) || 0;
        var ratio = Math.max(0, Math.min(1, score / 100));
        var pt = pointAt(k, ratio);
        pts.push(pt.x.toFixed(1) + "," + pt.y.toFixed(1));
        dots.push(
          '<circle cx="' + pt.x.toFixed(1) + '" cy="' + pt.y.toFixed(1) + '" r="4" fill="' + escapeHtml(stroke) + '" stroke="' + escapeHtml(surfaceColor) + '" stroke-width="1.5"><title>' +
          escapeHtml(item.title + " · " + axes[k] + "：" + score) +
          "</title></circle>"
        );
      }
      parts.push(
        '<polygon points="' + pts.join(" ") + '" fill="' + escapeHtml(stroke) + '" fill-opacity="0.16" stroke="' + escapeHtml(stroke) + '" stroke-width="2.2" stroke-linejoin="round" />'
      );
      parts.push(dots.join(""));
    });

    parts.push("</svg>");
    return parts.join("");
  }

  function renderCompareModalContent() {
    var items = state.comparedIds
      .map(function (id) { return state.projectIndex[id]; })
      .filter(Boolean);

    if (items.length === 0) {
      dom.comparePanelSubtitle.textContent = "当前尚未选择对比项目";
      dom.compareChartWrap.innerHTML = '<p class="muted-text">请先在方案列表勾选 1～3 份代表方案再打开对比。</p>';
      dom.compareChartLegend.innerHTML = "";
      dom.compareTable.innerHTML = "";
      return;
    }

    var colors = SERIES_COLOR_VARS.map(function (v) { return getCssVar(v) || "#0f4c5c"; });
    dom.comparePanelSubtitle.textContent =
      items.length === 1
        ? "已选 1 份方案（建议再选 1～2 份进行横向对比）"
        : "正在横向对比 " + items.length + " 份代表方案 · 原生 SVG 多维能力图";

    dom.compareChartWrap.innerHTML = renderCompareRadarSvg(items);
    dom.compareChartLegend.innerHTML = items
      .map(function (item, idx) {
        return (
          '<div class="legend-item">' +
          '<span class="legend-swatch" style="background:' + escapeHtml(colors[idx % colors.length]) + '"></span>' +
          '<div class="legend-info"><strong>' + escapeHtml(item.title) + "</strong>" +
          "<span>" + escapeHtml(item.categoryLabel) + " · 复杂度 " + escapeHtml(item.depthScore) + " · " + escapeHtml(item.durationHint) + "</span></div>" +
          "</div>"
        );
      })
      .join("");

    var axes = items[0].radarAxes || [];
    var thead =
      "<thead><tr><th>对比维度</th>" +
      items
        .map(function (item, idx) {
          return (
            "<th><div class=\"cmp-col-head\">" +
            '<div class="cmp-col-top">' +
            '<span class="cat-badge" style="border:1px solid ' + escapeHtml(colors[idx % colors.length]) + '">' + escapeHtml(item.categoryLabel) + "</span>" +
            '<button type="button" class="link-btn" data-cmp-remove="' + escapeHtml(item.id) + '">移出</button>' +
            "</div>" +
            "<span>" + escapeHtml(item.title) + "</span>" +
            "</div></th>"
          );
        })
        .join("") +
      "</tr></thead>";

    var rows = [
      { label: "更新日期", fn: function (x) { return escapeHtml(x.date); } },
      { label: "参考周期", fn: function (x) { return escapeHtml(x.durationHint); } },
      { label: "工程复杂度", fn: function (x) { return "<strong>" + escapeHtml(x.depthScore) + "</strong> / 100"; } }
    ];

    axes.forEach(function (ax) {
      rows.push({
        label: ax,
        fn: function (x, idx) {
          var v = Number(x.metrics && x.metrics[ax]) || 0;
          return (
            '<div class="cmp-metric-cell">' +
            "<strong>" + v + "</strong>" +
            '<span class="cmp-bar-bg"><span class="cmp-bar-fill" style="width:' + Math.min(100, Math.max(0, v)) + "%;background:" + escapeHtml(colors[idx % colors.length]) + '"></span></span>' +
            "</div>"
          );
        }
      });
    });

    rows.push(
      { label: "适用场景", fn: function (x) { return escapeHtml(x.scenario); } },
      {
        label: "核心交付物",
        fn: function (x) {
          return '<ul class="compare-ul">' + (x.deliverables || []).map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; }).join("") + "</ul>";
        }
      },
      {
        label: "关键标签",
        fn: function (x) {
          return '<div class="tag-row" style="margin:0">' + (x.tags || []).map(function (t) { return '<span class="tag-pill">' + escapeHtml(t) + "</span>"; }).join("") + "</div>";
        }
      }
    );

    var tbody =
      "<tbody>" +
      rows
        .map(function (r) {
          return (
            "<tr><th>" + escapeHtml(r.label) + "</th>" +
            items.map(function (item, idx) { return "<td>" + r.fn(item, idx) + "</td>"; }).join("") +
            "</tr>"
          );
        })
        .join("") +
      "</tbody>";

    dom.compareTable.innerHTML = thead + tbody;
  }

  function openCompareModal(triggerEl) {
    if (state.comparedIds.length === 0) return;
    state.compareOriginEl = triggerEl || document.activeElement;
    state.compareOpen = true;
    renderCompareModalContent();
    dom.compareBackdrop.hidden = false;
    document.body.classList.add("modal-open");
    if (dom.compareClose) {
      dom.compareClose.focus({ preventScroll: true });
    }
  }

  function closeCompareModal() {
    if (!state.compareOpen) return;
    state.compareOpen = false;
    dom.compareBackdrop.hidden = true;
    document.body.classList.remove("modal-open");
    var origin = state.compareOriginEl;
    state.compareOriginEl = null;
    if (origin && document.body.contains(origin) && typeof origin.focus === "function") {
      origin.focus({ preventScroll: true });
    }
  }

  function toggleCompareProject(id) {
    if (!id) return;
    var exists = state.comparedIds.indexOf(id) !== -1;
    if (!exists && state.comparedIds.length >= MAX_COMPARE) {
      showToast("最多同时对比 " + MAX_COMPARE + " 份方案，请先移出 1 份再添加");
      return;
    }
    var proj = state.projectIndex[id];
    var title = proj ? proj.title : id;
    commitWorkbench(function () {
      if (exists) {
        state.comparedIds = state.comparedIds.filter(function (x) { return x !== id; });
      } else {
        state.comparedIds = state.comparedIds.concat([id]);
      }
    }, exists ? "已移出对比：" + title : "已加入对比：" + title);

    syncProjectCardStates();
    renderCompareBar();
    renderContactAttachedCard();
    if (state.view.mode === "detail" && state.view.detailType === "project" && state.currentDetail) {
      renderProjectDetailActions(state.currentDetail);
    }
    if (state.compareOpen) {
      if (state.comparedIds.length === 0) {
        closeCompareModal();
      } else {
        renderCompareModalContent();
      }
    }
  }

  function clearCompareProjects() {
    if (state.comparedIds.length === 0) return;
    commitWorkbench(function () {
      state.comparedIds = [];
    }, "已清空对比篮");
    syncProjectCardStates();
    renderCompareBar();
    renderContactAttachedCard();
    if (state.view.mode === "detail" && state.view.detailType === "project" && state.currentDetail) {
      renderProjectDetailActions(state.currentDetail);
    }
    if (state.compareOpen) {
      closeCompareModal();
    }
  }

  /* ==================== 排期与预算测算区渲染 ==================== */
  function renderEstimatorStaticControls() {
    var cat = state.bootstrap.plannerCatalog;

    if (dom.estModeList) {
      dom.estModeList.innerHTML = cat.modes
        .map(function (m) {
          return (
            '<button type="button" class="mode-card" data-testid="est-type" data-mode-id="' + escapeHtml(m.id) + '" aria-pressed="false" data-active="false">' +
            '<div class="mode-card-top">' +
            '<span class="mode-title">' + escapeHtml(m.label) + "</span>" +
            '<span class="mode-meta">' + escapeHtml(m.baseWeeks) + " 周 · " + escapeHtml(m.baseMinK) + "k–" + escapeHtml(m.baseMaxK) + "k</span>" +
            "</div>" +
            '<span class="mode-desc">' + escapeHtml(m.description) + "</span>" +
            "</button>"
          );
        })
        .join("");
    }

    if (dom.estAddonList) {
      dom.estAddonList.innerHTML = cat.addons
        .map(function (a) {
          return (
            '<button type="button" class="addon-card" data-testid="est-addon" data-addon-id="' + escapeHtml(a.id) + '" aria-pressed="false" data-active="false">' +
            '<div class="addon-top">' +
            '<span class="addon-name">' + escapeHtml(a.label) + "</span>" +
            '<span class="addon-check" aria-hidden="true">✓</span>' +
            "</div>" +
            '<span class="addon-meta">+' + escapeHtml(a.addWeeks) + " 周 · +" + escapeHtml(a.addMinK) + "k–" + escapeHtml(a.addMaxK) + "k</span>" +
            "</button>"
          );
        })
        .join("");
    }

    if (dom.estScale) {
      dom.estScale.innerHTML = cat.scales
        .map(function (s) {
          var hint = s.weekDelta > 0 ? "（+" + s.weekDelta + " 周 · ×" + s.priceMultiplier + "）" : "（基准周期与费率）";
          return '<option value="' + escapeHtml(s.id) + '">' + escapeHtml(s.label + " " + hint) + "</option>";
        })
        .join("");
    }

    if (dom.estStartWeek) {
      var selectable = cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; });
      dom.estStartWeek.innerHTML = selectable
        .map(function (w) {
          var suffix = w.busy ? " · 已约满" : " · 空闲";
          return '<option value="' + escapeHtml(w.week) + '">' + escapeHtml(w.label + "（" + w.week + suffix + "）") + "</option>";
        })
        .join("");
    }

    renderEstimatorControlsState();
    renderCalendarGrid();
  }

  function renderEstimatorControlsState() {
    var modeBtns = document.querySelectorAll("[data-testid='est-type']");
    for (var i = 0; i < modeBtns.length; i += 1) {
      var mBtn = modeBtns[i];
      var mActive = mBtn.getAttribute("data-mode-id") === state.plan.modeId;
      mBtn.setAttribute("aria-pressed", mActive ? "true" : "false");
      mBtn.setAttribute("data-active", mActive ? "true" : "false");
    }

    var addonSet = Object.create(null);
    state.plan.addonIds.forEach(function (id) { addonSet[id] = true; });
    var addonBtns = document.querySelectorAll("[data-testid='est-addon']");
    for (var j = 0; j < addonBtns.length; j += 1) {
      var aBtn = addonBtns[j];
      var aActive = Boolean(addonSet[aBtn.getAttribute("data-addon-id")]);
      aBtn.setAttribute("aria-pressed", aActive ? "true" : "false");
      aBtn.setAttribute("data-active", aActive ? "true" : "false");
    }

    if (dom.estScale && dom.estScale.value !== state.plan.scaleId) {
      dom.estScale.value = state.plan.scaleId;
    }
    if (dom.estStartWeek && dom.estStartWeek.value !== state.plan.startWeek) {
      dom.estStartWeek.value = state.plan.startWeek;
    }
  }

  function renderCalendarGrid() {
    if (!dom.calendarGrid || !state.bootstrap) return;
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks || [];
    var startIdx = weeks.findIndex(function (w) { return w.week === state.plan.startWeek; });
    var totalWeeks = state.planResult ? state.planResult.totalWeeks : 0;

    dom.calendarGrid.innerHTML = weeks
      .map(function (w, idx) {
        var inPlan = startIdx >= 0 && totalWeeks > 0 && idx >= startIdx && idx < startIdx + totalWeeks;
        var isStart = idx === startIdx;
        var isConflict = inPlan && w.busy;
        var cls = "cal-week-cell";
        var status = w.busy ? "已约满" : w.selectableAsStart ? "空闲" : "校验窗";

        if (isConflict) {
          cls += " is-conflict";
          status = "冲突";
        } else if (inPlan) {
          cls += " is-in-plan";
          status = isStart ? "启动" : "占用";
        } else if (w.busy) {
          cls += " is-busy";
        }
        if (isStart) cls += " is-start";

        var titleText = w.label + "（" + w.week + "）" + (w.busy ? " · " + w.busyReason : w.selectableAsStart ? " · 点击设为启动周" : " · 跨度校验窗口");

        return (
          '<button type="button" class="' + cls + '" data-cal-week="' + escapeHtml(w.week) + '" title="' + escapeHtml(titleText) + '"' +
          (w.selectableAsStart ? "" : " disabled") + ">" +
          '<span class="cal-week-label">' + escapeHtml(w.label) + "</span>" +
          '<span class="cal-week-code">' + escapeHtml(w.week.slice(5)) + "</span>" +
          '<span class="cal-week-status">' + escapeHtml(status) + "</span>" +
          "</button>"
        );
      })
      .join("");
  }

  function renderEstimatorResult() {
    var r = state.planResult;
    if (!r || !dom.estResult) return;

    var addonsText = r.addonLabels && r.addonLabels.length > 0 ? r.addonLabels.join("、") : "未叠加额外模块";
    dom.estResult.innerHTML =
      '<div class="est-kpi-grid">' +
      '<div class="est-kpi"><div class="est-kpi-label">预计总周期</div><div class="est-kpi-val">' + escapeHtml(r.totalWeeks) + " 周</div></div>" +
      '<div class="est-kpi"><div class="est-kpi-label">参考预算区间</div><div class="est-kpi-val">' + escapeHtml(r.budgetMinK) + "k–" + escapeHtml(r.budgetMaxK) + "k</div></div>" +
      "</div>" +
      '<ul class="est-detail-lines">' +
      "<li><span>合作模式</span><strong>" + escapeHtml(r.modeLabel) + "</strong></li>" +
      "<li><span>业务规模</span><strong>" + escapeHtml(r.scaleLabel) + "</strong></li>" +
      "<li><span>排期跨度</span><strong>" + escapeHtml(r.startWeekLabel + " – " + r.endWeekLabel) + "</strong></li>" +
      "<li><span>附加模块</span><strong>" + escapeHtml(addonsText) + "</strong></li>" +
      "</ul>";

    if (r.conflict && r.conflict.hasConflict) {
      dom.estConflictBox.hidden = false;
      dom.estConflictMsg.textContent = r.conflict.message;
      var target = findNearestFreeStartWeek(r.totalWeeks);
      if (target) {
        dom.estAutoShift.hidden = false;
        dom.estAutoShift.textContent = "一键顺延至最近空闲档期（" + target.label + "）";
      } else {
        dom.estAutoShift.hidden = true;
      }
    } else {
      dom.estConflictBox.hidden = true;
      dom.estAutoShift.hidden = true;
    }

    if (dom.estMilestones) {
      var total = Math.max(1, r.totalWeeks);
      dom.estMilestones.innerHTML = (r.milestones || [])
        .map(function (ms) {
          var pct = Math.min(100, Math.max(10, Math.round((ms.weeks / total) * 100)));
          return (
            '<li class="milestone-item">' +
            '<div class="milestone-top"><span>' + escapeHtml(ms.phase + " · " + ms.weeks + " 周") + "</span><span>" + escapeHtml(ms.weekRangeLabel) + "</span></div>" +
            '<div class="milestone-title">' + escapeHtml(ms.title) + "</div>" +
            '<p class="milestone-deliverable">交付：' + escapeHtml(ms.deliverable) + "</p>" +
            '<div class="milestone-bar-track"><div class="milestone-bar-fill" style="width:' + pct + '%"></div></div>' +
            "</li>"
          );
        })
        .join("");
    }
  }

  /* ==================== 详情视图（项目 & 长文） ==================== */
  function renderProjectDetailBarsSvg(item) {
    var list = item.metricList || [];
    if (list.length === 0) return "";
    var barColor = getCssVar("--accent") || "#0f4c5c";
    var trackColor = getCssVar("--surface-2") || "#edf1f5";
    var textColor = getCssVar("--ink") || "#111820";
    var mutedColor = getCssVar("--ink-3") || "#4f5e6e";
    var rowH = 38;
    var h = list.length * rowH + 14;
    var parts = [
      '<svg class="proj-metric-svg" viewBox="0 0 520 ' + h + '" width="520" height="' + h + '" role="img" aria-label="项目四维能力量化评分">'
    ];
    list.forEach(function (m, i) {
      var y = i * rowH + 18;
      var score = Math.max(0, Math.min(100, Number(m.score) || 0));
      var w = (score / 100) * 320;
      parts.push(
        '<text x="0" y="' + (y + 5) + '" fill="' + escapeHtml(textColor) + '" font-size="13.5" font-weight="600" font-family="inherit">' + escapeHtml(m.axis) + "</text>",
        '<rect x="130" y="' + (y - 7) + '" width="320" height="12" rx="6" fill="' + escapeHtml(trackColor) + '" />',
        '<rect x="130" y="' + (y - 7) + '" width="' + w.toFixed(1) + '" height="12" rx="6" fill="' + escapeHtml(barColor) + '" />',
        '<text x="466" y="' + (y + 5) + '" fill="' + escapeHtml(mutedColor) + '" font-size="13.5" font-weight="700" font-family="inherit">' + score + "</text>"
      );
    });
    parts.push("</svg>");
    return parts.join("");
  }

  function renderProjectDetailActions(detail) {
    if (!detail || detail.type !== "project" || !dom.detailProjectActions) return;
    var item = detail.item;
    var isFav = state.favoriteIds.indexOf(item.id) !== -1;
    var isCmp = state.comparedIds.indexOf(item.id) !== -1;
    dom.detailProjectActions.hidden = false;
    dom.detailProjectActions.innerHTML =
      '<button type="button" class="toggle-pill is-fav" data-detail-fav="' + escapeHtml(item.id) + '" aria-pressed="' + (isFav ? "true" : "false") + '">' +
      (isFav ? "★ 已收藏方案" : "☆ 收藏此方案") +
      "</button>" +
      '<button type="button" class="toggle-pill is-cmp" data-detail-cmp="' + escapeHtml(item.id) + '" aria-pressed="' + (isCmp ? "true" : "false") + '">' +
      (isCmp ? "✓ 已在对比篮" : "+ 加入横向对比") +
      "</button>" +
      '<button type="button" class="btn btn-primary btn-sm" id="detail-to-estimator">去排期测算工作台</button>';

    var fBtn = dom.detailProjectActions.querySelector("[data-detail-fav]");
    if (fBtn) {
      fBtn.addEventListener("click", function () {
        toggleFavorite(item.id);
        renderProjectDetailActions(state.currentDetail);
      });
    }
    var cBtn = dom.detailProjectActions.querySelector("[data-detail-cmp]");
    if (cBtn) {
      cBtn.addEventListener("click", function () {
        toggleCompareProject(item.id);
      });
    }
    var eBtn = $("detail-to-estimator");
    if (eBtn) {
      eBtn.addEventListener("click", function () {
        if (state.comparedIds.indexOf(item.id) === -1 && state.comparedIds.length < MAX_COMPARE) {
          toggleCompareProject(item.id);
        }
        goBackToCatalog("estimator-section");
      });
    }
  }

  function renderProjectDetail(item) {
    disconnectTocObserver();
    dom.detailLayout.classList.add("is-single-col");
    dom.detailTocAside.hidden = true;
    dom.detailTocMobile.hidden = true;
    dom.articlePager.hidden = true;
    dom.readingProgress.hidden = true;

    dom.detailTopbarMeta.textContent = "代表方案档案 · " + item.date;
    dom.detailMetaRow.innerHTML =
      '<span class="cat-badge">' + escapeHtml(item.categoryLabel) + "</span>" +
      "<span>" + escapeHtml(item.date) + "</span>" +
      "<span>" + escapeHtml(item.durationHint) + "</span>" +
      "<span>工程复杂度 " + escapeHtml(item.depthScore) + " / 100</span>";
    dom.detailTitle.textContent = item.title;
    dom.detailLead.textContent = item.summary;

    var paras = (item.detailParagraphs || [])
      .map(function (p) { return "<p>" + escapeHtml(p) + "</p>"; })
      .join("");
    var delivs = (item.deliverables || [])
      .map(function (d) { return "<li>" + escapeHtml(d) + "</li>"; })
      .join("");
    var tags = (item.tags || [])
      .map(function (t) { return '<span class="tag-pill">' + escapeHtml(t) + "</span>"; })
      .join("");

    dom.detailBody.innerHTML =
      "<h2>适用场景</h2>" +
      "<p>" + escapeHtml(item.scenario) + "</p>" +
      "<h2>工程拆解</h2>" +
      paras +
      '<div class="proj-detail-card"><h3>核心交付物</h3><ul>' + delivs + "</ul></div>" +
      '<div class="proj-detail-card"><h3>架构说明</h3><p style="margin:0">' + escapeHtml(item.architectureNotes) + "</p></div>" +
      '<div class="proj-detail-card"><h3>量化能力剖面</h3>' + renderProjectDetailBarsSvg(item) + "</div>" +
      '<div class="tag-row" style="margin-top:16px">' + tags + "</div>";

    renderProjectDetailActions(state.currentDetail);
    dom.detailTitle.focus({ preventScroll: true });
  }

  function disconnectTocObserver() {
    if (tocObserver) {
      tocObserver.disconnect();
      tocObserver = null;
    }
  }

  function setActiveTocHeading(headingId) {
    if (!headingId || state.activeTocId === headingId) return;
    state.activeTocId = headingId;
    var btns = document.querySelectorAll("[data-toc-id]");
    for (var i = 0; i < btns.length; i += 1) {
      var active = btns[i].getAttribute("data-toc-id") === headingId;
      btns[i].classList.toggle("is-active", active);
      btns[i].setAttribute("aria-current", active ? "true" : "false");
    }
  }

  function bindTocScrollSpy(tocList) {
    disconnectTocObserver();
    if (!tocList || tocList.length === 0) return;
    state.activeTocId = "";
    setActiveTocHeading(tocList[0].id);

    if (typeof IntersectionObserver !== "function") return;
    tocObserver = new IntersectionObserver(
      function (entries) {
        var visible = entries
          .filter(function (e) { return e.isIntersecting; })
          .sort(function (a, b) { return a.boundingClientRect.top - b.boundingClientRect.top; });
        if (visible.length > 0) {
          setActiveTocHeading(visible[0].target.id);
        }
      },
      { rootMargin: "-70px 0px -65% 0px", threshold: [0, 1] }
    );

    tocList.forEach(function (t) {
      var h = dom.detailBody.querySelector('[id="' + t.id + '"]');
      if (h) tocObserver.observe(h);
    });
  }

  function wrapTablesInScrollContainer(root) {
    var tables = root.querySelectorAll("table");
    for (var i = 0; i < tables.length; i += 1) {
      var tbl = tables[i];
      if (tbl.parentElement && tbl.parentElement.classList.contains("table-scroll")) continue;
      var wrap = document.createElement("div");
      wrap.className = "table-scroll";
      wrap.setAttribute("role", "region");
      wrap.setAttribute("aria-label", "数据对比表格");
      wrap.setAttribute("tabindex", "0");
      tbl.parentNode.insertBefore(wrap, tbl);
      wrap.appendChild(tbl);
    }
  }

  function renderArticleDetail(item) {
    dom.detailLayout.classList.remove("is-single-col");
    dom.detailProjectActions.hidden = true;
    dom.readingProgress.hidden = false;

    dom.detailTopbarMeta.textContent = "实测手记 · 约 " + item.readingMinutes + " 分钟";
    var tags = (item.tags || [])
      .map(function (t) { return '<span class="tag-pill">' + escapeHtml(t) + "</span>"; })
      .join("");
    dom.detailMetaRow.innerHTML =
      '<span class="cat-badge">' + escapeHtml(item.category) + "</span>" +
      "<span>" + escapeHtml(item.date) + "</span>" +
      "<span>阅读约 " + escapeHtml(item.readingMinutes) + " 分钟</span>" +
      tags;
    dom.detailTitle.textContent = item.title;
    dom.detailLead.textContent = item.summary;

    dom.detailBody.innerHTML = item.bodyHtml || "";
    wrapTablesInScrollContainer(dom.detailBody);

    var toc = Array.isArray(item.toc) ? item.toc : [];
    var tocHtml = toc
      .map(function (t) {
        return '<button type="button" class="toc-btn" data-toc-id="' + escapeHtml(t.id) + '">' + escapeHtml(t.title) + "</button>";
      })
      .join("");

    if (toc.length > 0) {
      dom.articleToc.innerHTML = tocHtml;
      dom.detailTocAside.hidden = false;
      dom.detailTocMobile.innerHTML = '<p class="toc-heading">章节目录</p><nav class="toc-nav">' + tocHtml + "</nav>";
      dom.detailTocMobile.hidden = window.innerWidth >= 1024;
    } else {
      dom.articleToc.innerHTML = "";
      dom.detailTocAside.hidden = true;
      dom.detailTocMobile.hidden = true;
    }

    if (item.prevArticle || item.nextArticle) {
      dom.articlePager.hidden = false;
      if (item.prevArticle) {
        dom.articlePrev.hidden = false;
        dom.articlePrev.setAttribute("data-nav-id", item.prevArticle.id);
        dom.articlePrevTitle.textContent = item.prevArticle.title;
      } else {
        dom.articlePrev.hidden = true;
      }
      if (item.nextArticle) {
        dom.articleNext.hidden = false;
        dom.articleNext.setAttribute("data-nav-id", item.nextArticle.id);
        dom.articleNextTitle.textContent = item.nextArticle.title;
      } else {
        dom.articleNext.hidden = true;
      }
    } else {
      dom.articlePager.hidden = true;
    }

    bindTocScrollSpy(toc);
    dom.detailTitle.focus({ preventScroll: true });
  }

  function updateReadingProgress() {
    if (state.view.mode !== "detail" || state.view.detailType !== "article" || !dom.readingProgressFill) {
      if (dom.readingProgress) dom.readingProgress.hidden = true;
      return;
    }
    var docH = document.documentElement.scrollHeight - window.innerHeight;
    var pct = docH > 0 ? Math.min(100, Math.max(0, (window.scrollY / docH) * 100)) : 0;
    dom.readingProgressFill.style.width = pct.toFixed(1) + "%";

    if (state.currentDetail && state.currentDetail.type === "article") {
      var toc = state.currentDetail.item.toc || [];
      var activeId = "";
      for (var i = 0; i < toc.length; i += 1) {
        var el = dom.detailBody.querySelector('[id="' + toc[i].id + '"]');
        if (el && el.getBoundingClientRect().top <= 140) {
          activeId = toc[i].id;
        }
      }
      if (activeId) {
        setActiveTocHeading(activeId);
      } else if (toc.length > 0 && window.scrollY < 100) {
        setActiveTocHeading(toc[0].id);
      }
    }
  }

  /* ==================== Hash 路由与焦点/滚动锚点栈 ==================== */
  function parseRouteHash(hashStr) {
    var raw = String(hashStr || "").replace(/^#/, "");
    var mProj = raw.match(/^\/project\/([^/?#]+)$/);
    if (mProj) return { mode: "detail", type: "project", id: decodeURIComponent(mProj[1]) };
    var mArt = raw.match(/^\/article\/([^/?#]+)$/);
    if (mArt) return { mode: "detail", type: "article", id: decodeURIComponent(mArt[1]) };
    return { mode: "list" };
  }

  function scrollInstantTo(y) {
    try {
      window.scrollTo({ top: y, left: 0, behavior: "instant" });
    } catch (_e) {
      window.scrollTo(0, y);
    }
  }

  function showDetailRoute(type, id, pushHash) {
    if (state.view.mode === "list") {
      state.lastListAnchor = {
        scrollY: window.scrollY || window.pageYOffset || 0,
        focusType: type,
        focusId: id
      };
    }

    state.view = { mode: "detail", detailType: type, detailId: id };
    dom.catalogView.hidden = true;
    dom.detailView.hidden = false;
    closeCompareModal();
    renderCompareBar();

    var targetHash = "#/" + type + "/" + encodeURIComponent(id);
    if (pushHash && location.hash !== targetHash) {
      history.pushState({ view: "detail", type: type, id: id }, "", targetHash);
    }

    scrollInstantTo(0);
    loadDetail(type, id);
  }

  function showListRoute(options) {
    var opts = options || {};
    disconnectTocObserver();
    if (detailChannel.ctrl) {
      try {
        detailChannel.ctrl.abort();
      } catch (_e) {}
    }

    state.view = { mode: "list", detailType: null, detailId: null };
    dom.detailView.hidden = true;
    dom.catalogView.hidden = false;
    dom.readingProgress.hidden = true;
    renderCompareBar();

    if (opts.scrollToSection) {
      requestAnimationFrame(function () {
        var sec = $(opts.scrollToSection);
        if (sec) sec.scrollIntoView({ behavior: "smooth", block: "start" });
      });
      return;
    }

    if (opts.restoreAnchor) {
      var savedY = state.lastListAnchor.scrollY || 0;
      var fType = state.lastListAnchor.focusType;
      var fId = state.lastListAnchor.focusId;
      requestAnimationFrame(function () {
        scrollInstantTo(savedY);
        if (fType && fId) {
          var sel =
            "[data-testid='" +
            fType +
            "-card'][data-id='" +
            fId.replace(/'/g, "\\'") +
            "'] [data-testid='" +
            fType +
            "-open']";
          var origin = document.querySelector(sel);
          if (origin && typeof origin.focus === "function") {
            origin.focus({ preventScroll: true });
          }
        }
      });
    }
  }

  function goBackToCatalog(scrollToSection) {
    if (location.hash !== "#/" && location.hash !== "" && location.hash !== "#") {
      history.pushState({ view: "list" }, "", "#/");
    }
    showListRoute({
      restoreAnchor: !scrollToSection,
      scrollToSection: scrollToSection || ""
    });
  }

  /* ==================== 收藏 ==================== */
  function toggleFavorite(id) {
    if (!id) return;
    var idx = state.favoriteIds.indexOf(id);
    var added = idx === -1;
    if (added) {
      state.favoriteIds = state.favoriteIds.concat([id]);
    } else {
      state.favoriteIds = state.favoriteIds.filter(function (x) { return x !== id; });
    }
    savePersisted();
    syncProjectCardStates();
    if (state.catalog.favoritesOnly) {
      runCatalogQuery();
    }
    showToast(added ? "已加入收藏夹" : "已取消收藏");
  }

  /* ==================== 合作咨询表单与容错 ==================== */
  function getPlanSummaryLines() {
    var lines = [];
    var comparedTitles = state.comparedIds
      .map(function (id) {
        var p = state.projectIndex[id];
        return p ? p.title : id;
      })
      .filter(Boolean);
    if (comparedTitles.length > 0) {
      lines.push("对比参考方案：" + comparedTitles.join(" / "));
    }
    if (state.planResult) {
      var r = state.planResult;
      lines.push(
        "意向排期：" +
          r.modeLabel +
          "（" +
          r.scaleLabel +
          "）｜" +
          r.startWeekLabel +
          "起共 " +
          r.totalWeeks +
          " 周｜参考预算 " +
          r.budgetMinK +
          "k–" +
          r.budgetMaxK +
          "k"
      );
      if (r.addonLabels && r.addonLabels.length > 0) {
        lines.push("叠加模块：" + r.addonLabels.join("、"));
      }
      if (r.conflict && r.conflict.hasConflict) {
        lines.push("注意：当前排期含档期冲突，提交前请顺延至空闲周。");
      }
    }
    return lines;
  }

  function renderContactAttachedCard() {
    if (!dom.contactAttachedBody || !dom.contactToggleAttach) return;
    if (!state.planAttached) {
      dom.contactToggleAttach.textContent = "重新关联";
      dom.contactAttachedBody.innerHTML = '<p class="muted-text" style="margin:0">未关联排期快照；仍可直接填写留言提交常规咨询。</p>';
      dom.contactConflictShift.hidden = true;
      return;
    }

    dom.contactToggleAttach.textContent = "移除关联";
    var chunks = [];
    if (state.comparedIds.length > 0) {
      chunks.push(
        '<div class="attached-chip-list">' +
          state.comparedIds
            .map(function (id) {
              var p = state.projectIndex[id];
              return '<span class="attached-chip">' + escapeHtml(p ? p.title : id) + "</span>";
            })
            .join("") +
          "</div>"
      );
    }
    if (state.planResult) {
      var r = state.planResult;
      chunks.push(
        "<div><strong>" + escapeHtml(r.modeLabel) + "</strong> · " + escapeHtml(r.scaleLabel) + "</div>" +
          '<div class="muted-text" style="margin:0">' +
          escapeHtml(r.startWeekLabel + " 启动 · " + r.totalWeeks + " 周 · 预算 " + r.budgetMinK + "k–" + r.budgetMaxK + "k") +
          "</div>"
      );
      if (r.conflict && r.conflict.hasConflict) {
        chunks.push('<p class="attached-conflict-note">当前关联排期存在繁忙周冲突，提交将被拦截。</p>');
        var target = findNearestFreeStartWeek(r.totalWeeks);
        if (target) {
          dom.contactConflictShift.hidden = false;
          dom.contactConflictShift.textContent = "调整至空闲档期（" + target.label + "）";
        } else {
          dom.contactConflictShift.hidden = true;
        }
      } else {
        dom.contactConflictShift.hidden = true;
      }
    } else {
      chunks.push('<p class="muted-text" style="margin:0">正在同步排期测算结果…</p>');
      dom.contactConflictShift.hidden = true;
    }

    dom.contactAttachedBody.innerHTML = chunks.join("");
  }

  function applyWorkbenchToContact() {
    state.planAttached = true;
    renderContactAttachedCard();

    var lines = getPlanSummaryLines();
    var existing = dom.contactMessage.value || "";
    var startIdx = existing.indexOf(PLAN_BLOCK_START);
    var endIdx = existing.indexOf(PLAN_BLOCK_END);

    var userPrefix = existing;
    var userSuffix = "";
    if (startIdx !== -1 && endIdx !== -1 && endIdx > startIdx) {
      userPrefix = existing.slice(0, startIdx).replace(/\s+$/, "");
      userSuffix = existing.slice(endIdx + PLAN_BLOCK_END.length).replace(/^\s+/, "");
    } else {
      userPrefix = existing.replace(/\s+$/, "");
    }

    var block = PLAN_BLOCK_START + "\n" + lines.join("\n") + "\n" + PLAN_BLOCK_END;
    var composed = "";
    if (!userPrefix && !userSuffix) {
      composed = "您好，希望就以下配置进一步沟通合作细节：\n\n" + block;
    } else {
      composed = userPrefix + (userSuffix ? "\n" + userSuffix : "") + "\n\n" + block;
    }

    if (composed.length > 500) {
      var shortLines = [];
      if (state.comparedIds.length > 0) {
        shortLines.push(
          "方案:" +
            state.comparedIds
              .map(function (id) {
                var p = state.projectIndex[id];
                return p ? p.title.slice(0, 8) : id;
              })
              .join("/")
        );
      }
      if (state.planResult) {
        shortLines.push(
          state.planResult.modeLabel + " " + state.planResult.startWeekLabel + " " + state.planResult.totalWeeks + "周 " + state.planResult.budgetMinK + "-" + state.planResult.budgetMaxK + "k"
        );
      }
      var compact = PLAN_BLOCK_START + " " + shortLines.join("；") + " " + PLAN_BLOCK_END;
      var keptUser = userPrefix + (userSuffix ? "\n" + userSuffix : "");
      if (keptUser.length + 2 + compact.length <= 500) {
        composed = keptUser + "\n\n" + compact;
      } else {
        // 绝不删减或覆盖访客已敲写的正文，仅关联结构化上下文
        composed = existing;
        showToast("已关联方案与对比项（留言接近 500 字上限，未改动您的正文）");
      }
    }

    if (composed !== existing) {
      dom.contactMessage.value = composed;
      state.contactDraft.message = composed;
      updateMessageCounter();
      validateSingleField("message");
      syncContactErrorUI();
    }

    savePersisted();
    dom.contactAttachedCard.classList.add("contact-card-pulse");
    setTimeout(function () {
      dom.contactAttachedCard.classList.remove("contact-card-pulse");
    }, 1200);

    dom.contactSection.scrollIntoView({ behavior: "smooth", block: "start" });
    showToast("已将对比方案与排期带入合作咨询区（原有留言已完整保留）");
  }

  function updateMessageCounter() {
    var len = (dom.contactMessage.value || "").length;
    dom.msgCounter.textContent = len + " / 500";
    dom.msgCounter.classList.toggle("is-invalid", len > 500);
  }

  function validateSingleField(field) {
    if (field === "name") {
      var n = (dom.contactName.value || "").trim();
      state.fieldErrors.name = !n || n.length > 60 ? "请填写有效的姓名或团队称呼（1～60 字）。" : "";
    } else if (field === "email") {
      var e = (dom.contactEmail.value || "").trim();
      state.fieldErrors.email = !EMAIL_RE.test(e) ? "请填写格式正确的回复邮箱地址。" : "";
    } else if (field === "message") {
      var m = (dom.contactMessage.value || "").trim();
      state.fieldErrors.message =
        m.length < 10 || m.length > 500
          ? "合作留言需在 10～500 字之间（当前 " + m.length + " 字）。"
          : "";
    }
  }

  function syncContactErrorUI() {
    var fields = ["name", "email", "message"];
    var mapEl = {
      name: { input: dom.contactName, err: dom.errName },
      email: { input: dom.contactEmail, err: dom.errEmail },
      message: { input: dom.contactMessage, err: dom.errMessage }
    };
    var remaining = [];
    fields.forEach(function (f) {
      var msg = state.fieldErrors[f];
      mapEl[f].input.classList.toggle("is-invalid", Boolean(msg));
      mapEl[f].input.setAttribute("aria-invalid", msg ? "true" : "false");
      mapEl[f].err.textContent = msg || "";
      mapEl[f].err.hidden = !msg;
      if (msg) remaining.push(msg);
    });

    if (state.bannerErrorKind === "validation") {
      if (remaining.length === 0) {
        state.bannerError = "";
        state.bannerErrorKind = "";
      } else {
        state.bannerError = remaining[0];
      }
    }

    if (state.bannerError) {
      dom.contactError.textContent = state.bannerError;
      dom.contactError.hidden = false;
    } else {
      dom.contactError.textContent = "";
      dom.contactError.hidden = true;
    }
  }

  function clearAllContactErrors() {
    state.fieldErrors = { name: "", email: "", message: "" };
    state.bannerError = "";
    state.bannerErrorKind = "";
    syncContactErrorUI();
  }

  function renderReceipt(res) {
    state.receipt = res;
    if (!res) {
      dom.contactReceipt.hidden = true;
      dom.contactForm.hidden = false;
      return;
    }
    dom.receiptId.textContent = res.inquiryId;
    dom.receiptMeta.textContent = "登记时间：" + res.receivedAt + " · 收件：" + res.recipientEmail;
    dom.receiptSummary.textContent = res.formattedSummary;
    dom.contactCopy.textContent = "复制回执摘要";
    dom.contactCopy.setAttribute("data-copied", "false");
    dom.contactCopy.classList.remove("btn-copied");
    dom.contactReceipt.hidden = false;
    dom.contactForm.hidden = true;
  }

  function handleContactSubmit(evt) {
    evt.preventDefault();
    if (state.isSubmitting) return;

    validateSingleField("name");
    validateSingleField("email");
    validateSingleField("message");
    if (state.fieldErrors.name || state.fieldErrors.email || state.fieldErrors.message) {
      state.bannerErrorKind = "validation";
      syncContactErrorUI();
      if (state.fieldErrors.name) dom.contactName.focus();
      else if (state.fieldErrors.email) dom.contactEmail.focus();
      else dom.contactMessage.focus();
      return;
    }

    state.isSubmitting = true;
    dom.contactSubmit.disabled = true;
    dom.contactSubmit.setAttribute("aria-busy", "true");
    var prevLabel = dom.contactSubmit.textContent;
    dom.contactSubmit.textContent = "正在提交…";

    var payload = {
      name: dom.contactName.value.trim(),
      email: dom.contactEmail.value.trim(),
      message: dom.contactMessage.value.trim(),
      comparedProjectIds: state.comparedIds.slice(),
      planSnapshot: state.planAttached ? normalizePlan(state.plan) : undefined
    };

    window.LincheMockAPI.submitInquiry(payload)
      .then(function (res) {
        clearAllContactErrors();
        renderReceipt(res);
        dom.contactSubmit.textContent = "提交合作咨询单";
        state.contactDraft = { name: "", email: "", message: "" };
        savePersisted();
        showToast("咨询已登记，回执编号：" + res.inquiryId);
      })
      .catch(function (err) {
        var code = err && err.code;
        var msg = (err && err.message) || "提交失败，请稍后重试。";
        if (code === "VALIDATION_ERROR") {
          state.bannerErrorKind = "validation";
          if (err.field && Object.prototype.hasOwnProperty.call(state.fieldErrors, err.field)) {
            state.fieldErrors[err.field] = msg;
          }
          state.bannerError = msg;
          dom.contactSubmit.textContent = "提交合作咨询单";
        } else if (code === "SERVICE_BUSY") {
          state.bannerErrorKind = "transient";
          state.bannerError = msg;
          dom.contactSubmit.textContent = "重试提交咨询单";
        } else if (code === "SCHEDULE_CONFLICT") {
          state.bannerErrorKind = "conflict";
          state.bannerError = msg;
          dom.contactSubmit.textContent = "提交合作咨询单";
          renderContactAttachedCard();
        } else {
          state.bannerErrorKind = "other";
          state.bannerError = msg;
          dom.contactSubmit.textContent = prevLabel;
        }
        syncContactErrorUI();
      })
      .finally(function () {
        state.isSubmitting = false;
        dom.contactSubmit.disabled = false;
        dom.contactSubmit.removeAttribute("aria-busy");
      });
  }

  function copyReceiptSummary() {
    if (!state.receipt) return;
    var text = state.receipt.formattedSummary || "";

    // 同步立即给出瞬时视觉反馈（<16ms），同时完成剪贴板写入
    function markCopied() {
      dom.contactCopy.textContent = "已复制回执";
      dom.contactCopy.setAttribute("data-copied", "true");
      dom.contactCopy.classList.add("btn-copied");
      showToast("回执摘要已复制到剪贴板");
      clearTimeout(copyResetTimer);
      copyResetTimer = setTimeout(function () {
        dom.contactCopy.textContent = "复制回执摘要";
        dom.contactCopy.setAttribute("data-copied", "false");
        dom.contactCopy.classList.remove("btn-copied");
      }, 2400);
    }

    function fallbackCopy() {
      try {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.top = "-9999px";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        ta.setSelectionRange(0, text.length);
        var ok = document.execCommand("copy");
        document.body.removeChild(ta);
        return ok;
      } catch (_e) {
        return false;
      }
    }

    markCopied();
    var copiedSync = fallbackCopy();
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      navigator.clipboard.writeText(text).catch(function () {
        if (!copiedSync) {
          showToast("当前浏览器限制自动复制，请手动选中上方摘要复制");
        }
      });
    }
  }

  /* ==================== 全局事件绑定 ==================== */
  function bindEvents() {
    dom.brandHome.addEventListener("click", function () {
      goBackToCatalog("");
      window.scrollTo({ top: 0, behavior: "smooth" });
    });

    dom.btnTheme.addEventListener("click", function () {
      applyTheme(state.theme === "dark" ? "light" : "dark", true);
    });

    dom.btnUndo.addEventListener("click", undoWorkbench);
    dom.btnRedo.addEventListener("click", redoWorkbench);

    document.querySelectorAll("[data-nav-target], [data-scroll-to]").forEach(function (link) {
      link.addEventListener("click", function (evt) {
        evt.preventDefault();
        var targetId = link.getAttribute("data-nav-target") || link.getAttribute("data-scroll-to");
        if (state.view.mode === "detail") {
          goBackToCatalog(targetId);
        } else {
          var target = $(targetId);
          if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
        }
      });
    });

    // 搜索与筛选
    dom.searchInput.addEventListener("input", function () {
      var val = dom.searchInput.value;
      state.catalog.query = val;
      dom.searchClear.hidden = !val;
      runCatalogQuery();
    });

    dom.searchClear.addEventListener("click", function () {
      dom.searchInput.value = "";
      state.catalog.query = "";
      dom.searchClear.hidden = true;
      dom.searchInput.focus();
      runCatalogQuery();
    });

    dom.categoryFilter.addEventListener("click", function (evt) {
      var btn = evt.target.closest("[data-testid='category-option']");
      if (!btn) return;
      var cat = btn.getAttribute("data-category");
      if (!cat || cat === state.catalog.category) return;
      state.catalog.category = cat;
      updateCategoryFilterUI();
      runCatalogQuery();
    });

    dom.favFilter.addEventListener("click", function () {
      state.catalog.favoritesOnly = !state.catalog.favoritesOnly;
      updateFavFilterUI();
      runCatalogQuery();
    });

    dom.sortControl.addEventListener("change", function () {
      state.catalog.sortBy = dom.sortControl.value;
      runCatalogQuery();
    });

    // 空状态恢复委托
    function handleEmptyAction(evt) {
      var kwBtn = evt.target.closest("[data-empty-keyword]");
      if (kwBtn) {
        var kw = kwBtn.getAttribute("data-empty-keyword");
        state.catalog.query = kw;
        state.catalog.category = "all";
        state.catalog.favoritesOnly = false;
        dom.searchInput.value = kw;
        dom.searchClear.hidden = false;
        updateCategoryFilterUI();
        updateFavFilterUI();
        runCatalogQuery();
        return;
      }
      var actBtn = evt.target.closest("[data-empty-action]");
      if (!actBtn) return;
      var action = actBtn.getAttribute("data-empty-action");
      if (action === "clear-query") {
        state.catalog.query = "";
        dom.searchInput.value = "";
        dom.searchClear.hidden = true;
      } else if (action === "clear-fav") {
        state.catalog.favoritesOnly = false;
        updateFavFilterUI();
      } else if (action === "reset-all") {
        state.catalog.query = "";
        state.catalog.category = "all";
        state.catalog.favoritesOnly = false;
        state.catalog.sortBy = "featured";
        dom.searchInput.value = "";
        dom.searchClear.hidden = true;
        dom.sortControl.value = "featured";
        updateCategoryFilterUI();
        updateFavFilterUI();
      }
      runCatalogQuery();
    }
    dom.globalEmptyState.addEventListener("click", handleEmptyAction);
    dom.projectsEmptyState.addEventListener("click", handleEmptyAction);

    // 项目与长文列表委托
    dom.projectList.addEventListener("click", function (evt) {
      var fav = evt.target.closest("[data-testid='favorite-btn']");
      if (fav) {
        toggleFavorite(fav.getAttribute("data-id"));
        return;
      }
      var cmp = evt.target.closest("[data-testid='compare-toggle']");
      if (cmp) {
        toggleCompareProject(cmp.getAttribute("data-id"));
        return;
      }
      var open = evt.target.closest("[data-open-type='project']");
      if (open) {
        showDetailRoute("project", open.getAttribute("data-open-id"), true);
      }
    });

    dom.articleList.addEventListener("click", function (evt) {
      var open = evt.target.closest("[data-open-type='article']");
      if (open) {
        showDetailRoute("article", open.getAttribute("data-open-id"), true);
      }
    });

    // 详情视图
    dom.detailBack.addEventListener("click", function () {
      goBackToCatalog("");
    });

    dom.articlePrev.addEventListener("click", function () {
      var id = dom.articlePrev.getAttribute("data-nav-id");
      if (id) showDetailRoute("article", id, true);
    });

    dom.articleNext.addEventListener("click", function () {
      var id = dom.articleNext.getAttribute("data-nav-id");
      if (id) showDetailRoute("article", id, true);
    });

    function handleTocClick(evt) {
      var btn = evt.target.closest("[data-toc-id]");
      if (!btn) return;
      var targetId = btn.getAttribute("data-toc-id");
      var h = dom.detailBody.querySelector('[id="' + targetId + '"]');
      if (h) {
        setActiveTocHeading(targetId);
        h.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }
    dom.articleToc.addEventListener("click", handleTocClick);
    dom.detailTocMobile.addEventListener("click", handleTocClick);

    // 对比栏与弹窗
    dom.compareOpen.addEventListener("click", function () {
      openCompareModal(dom.compareOpen);
    });
    dom.compareClear.addEventListener("click", clearCompareProjects);
    dom.compareModalClear.addEventListener("click", clearCompareProjects);
    dom.compareClose.addEventListener("click", closeCompareModal);
    dom.compareToEstimator.addEventListener("click", function () {
      closeCompareModal();
      $("estimator-section").scrollIntoView({ behavior: "smooth", block: "start" });
    });

    dom.compareBackdrop.addEventListener("click", function (evt) {
      if (evt.target === dom.compareBackdrop) {
        closeCompareModal();
      }
    });

    dom.compareBar.addEventListener("click", function (evt) {
      var rm = evt.target.closest("[data-cmp-remove]");
      if (rm) toggleCompareProject(rm.getAttribute("data-cmp-remove"));
    });

    dom.comparePanel.addEventListener("click", function (evt) {
      var rm = evt.target.closest("[data-cmp-remove]");
      if (rm) toggleCompareProject(rm.getAttribute("data-cmp-remove"));
    });

    // 排期测算区
    dom.estModeList.addEventListener("click", function (evt) {
      var btn = evt.target.closest("[data-testid='est-type']");
      if (!btn) return;
      var modeId = btn.getAttribute("data-mode-id");
      if (commitWorkbench(function () { state.plan.modeId = modeId; })) {
        renderEstimatorControlsState();
        runEvaluatePlan();
      }
    });

    dom.estAddonList.addEventListener("click", function (evt) {
      var btn = evt.target.closest("[data-testid='est-addon']");
      if (!btn) return;
      var addonId = btn.getAttribute("data-addon-id");
      if (
        commitWorkbench(function () {
          var exists = state.plan.addonIds.indexOf(addonId) !== -1;
          state.plan.addonIds = exists
            ? state.plan.addonIds.filter(function (x) { return x !== addonId; })
            : state.plan.addonIds.concat([addonId]).sort();
        })
      ) {
        renderEstimatorControlsState();
        runEvaluatePlan();
      }
    });

    dom.estScale.addEventListener("change", function () {
      var val = dom.estScale.value;
      if (commitWorkbench(function () { state.plan.scaleId = val; })) {
        renderEstimatorControlsState();
        runEvaluatePlan();
      }
    });

    dom.estStartWeek.addEventListener("change", function () {
      var val = dom.estStartWeek.value;
      if (commitWorkbench(function () { state.plan.startWeek = val; })) {
        renderEstimatorControlsState();
        renderCalendarGrid();
        runEvaluatePlan();
      }
    });

    dom.calendarGrid.addEventListener("click", function (evt) {
      var cell = evt.target.closest("[data-cal-week]");
      if (!cell || cell.disabled) return;
      var week = cell.getAttribute("data-cal-week");
      if (commitWorkbench(function () { state.plan.startWeek = week; })) {
        renderEstimatorControlsState();
        renderCalendarGrid();
        runEvaluatePlan();
      }
    });

    dom.estAutoShift.addEventListener("click", shiftToFreeStartWeek);
    dom.contactConflictShift.addEventListener("click", shiftToFreeStartWeek);

    dom.estReset.addEventListener("click", function () {
      if (!state.bootstrap) return;
      var def = normalizePlan(state.bootstrap.defaultPlan);
      if (commitWorkbench(function () { state.plan = def; }, "已重置为默认排期配置")) {
        renderEstimatorControlsState();
        renderCalendarGrid();
        runEvaluatePlan();
      } else {
        showToast("当前已是默认排期配置");
      }
    });

    dom.estApplyToContact.addEventListener("click", applyWorkbenchToContact);

    // 合作咨询区
    dom.contactToggleAttach.addEventListener("click", function () {
      state.planAttached = !state.planAttached;
      savePersisted();
      renderContactAttachedCard();
      if (state.bannerErrorKind === "conflict" && !state.planAttached) {
        state.bannerError = "";
        state.bannerErrorKind = "";
        syncContactErrorUI();
      }
    });

    ["name", "email", "message"].forEach(function (field) {
      var el = field === "name" ? dom.contactName : field === "email" ? dom.contactEmail : dom.contactMessage;
      el.addEventListener("input", function () {
        state.contactDraft[field] = el.value;
        if (field === "message") updateMessageCounter();
        savePersisted();
        if (state.fieldErrors[field] || state.bannerErrorKind === "validation") {
          validateSingleField(field);
          syncContactErrorUI();
        }
      });
    });

    dom.contactForm.addEventListener("submit", handleContactSubmit);
    dom.contactCopy.addEventListener("click", copyReceiptSummary);
    dom.receiptNew.addEventListener("click", function () {
      renderReceipt(null);
      dom.contactName.value = state.contactDraft.name;
      dom.contactEmail.value = state.contactDraft.email;
      dom.contactMessage.value = state.contactDraft.message;
      updateMessageCounter();
      dom.contactName.focus();
    });

    // 全局键盘（撤销重做严格避让可编辑控件，弹窗焦点闭环）
    document.addEventListener("keydown", function (evt) {
      if (evt.key === "Escape" && state.compareOpen) {
        evt.preventDefault();
        closeCompareModal();
        return;
      }

      if (evt.key === "Tab" && state.compareOpen) {
        var focusable = dom.comparePanel.querySelectorAll(
          'button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])'
        );
        if (focusable.length === 0) return;
        var first = focusable[0];
        var last = focusable[focusable.length - 1];
        if (evt.shiftKey && document.activeElement === first) {
          evt.preventDefault();
          last.focus();
        } else if (!evt.shiftKey && document.activeElement === last) {
          evt.preventDefault();
          first.focus();
        }
        return;
      }

      if (evt.altKey || !(evt.ctrlKey || evt.metaKey)) return;
      if (isEditableTarget(evt.target) || isEditableTarget(document.activeElement)) return;

      var key = evt.key.toLowerCase();
      if (key === "z" && !evt.shiftKey) {
        evt.preventDefault();
        undoWorkbench();
      } else if ((key === "z" && evt.shiftKey) || key === "y") {
        evt.preventDefault();
        redoWorkbench();
      }
    });

    // 滚动监听（被动节流，无无限 rAF 循环）
    window.addEventListener(
      "scroll",
      function () {
        if (scrollTicking || state.view.mode !== "detail") return;
        scrollTicking = true;
        requestAnimationFrame(function () {
          scrollTicking = false;
          updateReadingProgress();
        });
      },
      { passive: true }
    );

    window.addEventListener("resize", function () {
      if (state.view.mode === "detail" && state.currentDetail && state.currentDetail.type === "article") {
        var hasToc = Array.isArray(state.currentDetail.item.toc) && state.currentDetail.item.toc.length > 0;
        dom.detailTocMobile.hidden = !hasToc || window.innerWidth >= 1024;
      }
    });

    // 浏览器后退 / 前进与 Hash 变化
    function handleRouteChange() {
      var parsed = parseRouteHash(location.hash);
      if (parsed.mode === "detail") {
        if (
          state.view.mode !== "detail" ||
          state.view.detailType !== parsed.type ||
          state.view.detailId !== parsed.id
        ) {
          showDetailRoute(parsed.type, parsed.id, false);
        }
      } else if (state.view.mode !== "list") {
        showListRoute({ restoreAnchor: true });
      }
    }
    window.addEventListener("popstate", handleRouteChange);
    window.addEventListener("hashchange", handleRouteChange);
  }

  function cacheDom() {
    dom.brandHome = $("brand-home");
    dom.brandName = $("brand-name");
    dom.btnUndo = $("btn-undo");
    dom.btnRedo = $("btn-redo");
    dom.btnTheme = $("btn-theme");
    dom.themeLabel = $("theme-label");
    dom.readingProgress = $("reading-progress");
    dom.readingProgressFill = $("reading-progress-fill");

    dom.catalogView = $("catalog-view");
    dom.heroStudio = $("hero-studio");
    dom.heroTitle = $("hero-title");
    dom.heroBio = $("hero-bio");
    dom.demoNotice = $("demo-notice");
    dom.heroLocation = $("hero-location");
    dom.heroMetrics = $("hero-metrics");
    dom.heroAvailText = $("hero-avail-text");
    dom.heroAvailStrip = $("hero-avail-strip");
    dom.heroEmail = $("hero-email");
    dom.heroEmailNote = $("hero-email-note");

    dom.searchInput = $("search-input");
    dom.searchClear = $("search-clear");
    dom.categoryFilter = $("category-filter");
    dom.favFilter = $("favorite-filter");
    dom.favFilterCount = $("fav-filter-count");
    dom.sortControl = $("sort-control");
    dom.catalogStatusText = $("catalog-status-text");
    dom.catalogLoadingPill = $("catalog-loading-pill");

    dom.globalEmptyState = $("global-empty-state");
    dom.projectsEmptyState = $("projects-empty-state");
    dom.projectsCount = $("projects-count");
    dom.articlesCount = $("articles-count");
    dom.projectList = $("project-list");
    dom.articleList = $("article-list");

    dom.estModeList = $("est-mode-list");
    dom.estAddonList = $("est-addon-list");
    dom.estScale = $("est-scale");
    dom.estStartWeek = $("est-start-week");
    dom.calendarGrid = $("calendar-grid");
    dom.estLoadingPill = $("est-loading-pill");
    dom.estResult = $("est-result");
    dom.estConflictBox = $("est-conflict-box");
    dom.estConflictMsg = $("est-conflict-msg");
    dom.estAutoShift = $("est-auto-shift");
    dom.estMilestones = $("est-milestones");
    dom.estReset = $("est-reset");
    dom.estApplyToContact = $("est-apply-to-contact");

    dom.contactSection = $("contact-section");
    dom.contactEmailDisplay = $("contact-email-display");
    dom.contactEmailNote = $("contact-email-note");
    dom.contactAttachedCard = $("contact-attached-card");
    dom.contactToggleAttach = $("contact-toggle-attach");
    dom.contactAttachedBody = $("contact-attached-body");
    dom.contactConflictShift = $("contact-conflict-shift");
    dom.contactForm = $("contact-form");
    dom.contactName = $("contact-name");
    dom.contactEmail = $("contact-email");
    dom.contactMessage = $("contact-message");
    dom.msgCounter = $("msg-counter");
    dom.errName = $("err-name");
    dom.errEmail = $("err-email");
    dom.errMessage = $("err-message");
    dom.contactError = $("contact-error");
    dom.contactSubmit = $("contact-submit");
    dom.contactReceipt = $("contact-receipt");
    dom.receiptId = $("receipt-id");
    dom.receiptMeta = $("receipt-meta");
    dom.receiptSummary = $("receipt-summary");
    dom.contactCopy = $("contact-copy");
    dom.receiptNew = $("receipt-new");

    dom.detailView = $("detail-view");
    dom.detailBack = $("detail-back");
    dom.detailLoadingPill = $("detail-loading-pill");
    dom.detailTopbarMeta = $("detail-topbar-meta");
    dom.detailErrorCard = $("detail-error-card");
    dom.detailLayout = $("detail-layout");
    dom.detailMetaRow = $("detail-meta-row");
    dom.detailTitle = $("detail-title");
    dom.detailLead = $("detail-lead");
    dom.detailTocMobile = $("detail-toc-mobile");
    dom.detailBody = $("detail-body");
    dom.detailProjectActions = $("detail-project-actions");
    dom.articlePager = $("article-pager");
    dom.articlePrev = $("article-prev");
    dom.articlePrevTitle = $("article-prev-title");
    dom.articleNext = $("article-next");
    dom.articleNextTitle = $("article-next-title");
    dom.detailTocAside = $("detail-toc-aside");
    dom.articleToc = $("article-toc");

    dom.footerStudio = $("footer-studio");
    dom.compareBar = $("compare-bar");
    dom.compareCountBadge = $("compare-count-badge");
    dom.compareBarChips = $("compare-bar-chips");
    dom.compareOpen = $("compare-open");
    dom.compareClear = $("compare-clear");

    dom.compareBackdrop = $("compare-backdrop");
    dom.comparePanel = $("compare-panel");
    dom.compareClose = $("compare-close");
    dom.comparePanelSubtitle = $("compare-panel-subtitle");
    dom.compareChartWrap = $("compare-chart-wrap");
    dom.compareChartLegend = $("compare-chart-legend");
    dom.compareTable = $("compare-table");
    dom.compareModalClear = $("compare-modal-clear");
    dom.compareToEstimator = $("compare-to-estimator");

    dom.toastRegion = $("toast-region");
  }

  function init() {
    if (isBooted) return;
    isBooted = true;
    cacheDom();

    var persisted = loadPersisted();
    var initialTheme =
      (persisted && (persisted.theme === "dark" || persisted.theme === "light") && persisted.theme) ||
      document.documentElement.getAttribute("data-theme") ||
      "light";
    applyTheme(initialTheme, false);

    if (persisted) {
      state.favoriteIds = normalizeIds(persisted.favoriteIds);
      state.comparedIds = normalizeIds(persisted.comparedIds).slice(0, MAX_COMPARE);
      if (typeof persisted.planAttached === "boolean") {
        state.planAttached = persisted.planAttached;
      }
      if (persisted.contactDraft && typeof persisted.contactDraft === "object") {
        state.contactDraft.name = String(persisted.contactDraft.name || "");
        state.contactDraft.email = String(persisted.contactDraft.email || "");
        state.contactDraft.message = String(persisted.contactDraft.message || "");
      }
    }

    dom.contactName.value = state.contactDraft.name;
    dom.contactEmail.value = state.contactDraft.email;
    dom.contactMessage.value = state.contactDraft.message;
    updateMessageCounter();

    bindEvents();
    updateHistoryButtons();

    if (!window.LincheMockAPI) {
      if (dom.catalogStatusText) {
        dom.catalogStatusText.textContent = "未能加载本地模拟服务 mock_backend.js";
      }
      return;
    }

    // 检查初始 Hash 路由（支持直接刷新详情页或复制链接到新窗口直开）
    var initialRoute = parseRouteHash(location.hash);

    window.LincheMockAPI.getBootstrap()
      .then(function (boot) {
        state.bootstrap = boot;
        state.plan = validateLoadedPlan(persisted && persisted.plan, boot);
        renderBootstrap();
        renderContactAttachedCard();

        if (initialRoute.mode === "detail") {
          showDetailRoute(initialRoute.type, initialRoute.id, false);
        }

        // 并发启动目录加载与初始排期测算（即使处于详情页也同步拉取目录以供返回与对比栏使用）
        return Promise.all([runCatalogQuery(), runEvaluatePlan()]);
      })
      .catch(function (err) {
        if (dom.catalogStatusText) {
          dom.catalogStatusText.textContent = "初始化失败：" + (err && err.message ? err.message : "请刷新重试");
        }
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();

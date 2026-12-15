/* ===========================================================
   app.js · 应用编排层
   职责：
   1. 启动引导：bootstrap → 首屏渲染 → 首次检索 → 首次测算；
   2. 哈希路由：#/ 列表、#/project/:id、#/article/:id，
      支持刷新直达、浏览器后退/前进，返回列表时恢复滚动高度与焦点；
   3. 三条竞态通道（检索 / 详情 / 测算）统一走 LH.net.createChannel；
   4. 工作台撤销/重做（按钮 + Ctrl+Z 快捷键，输入框打字时不劫持）；
   5. 规划台冲突顺延、方案非破坏带入留言框、防连点提交与 503 恢复。
   =========================================================== */
(function (global) {
  "use strict";

  var LH = (global.LH = global.LH || {});
  var util = LH.util;
  var $ = util.$;
  var $all = util.$all;

  var els = null;
  var boot = null;                 // getBootstrap 结果
  var lastCatalog = null;          // 最近一次 queryCatalog 结果
  var lastPlanResult = null;       // 最近一次 evaluatePlan 结果
  var projectIndex = new Map();    // id → ProjectSummary（跨筛选累积）
  var suggestionPool = [];         // 空状态建议词（由全量目录的 tags 动态派生）
  var catalogChannel = LH.net.createChannel();
  var detailChannel = LH.net.createChannel();
  var planChannel = LH.net.createChannel();
  var planTimer = null;
  var submitBusy = false;          // 防连点提交锁
  var cameFromList = false;        // 详情是否由列表进入（决定返回用 back 还是 push）
  var savedReturn = { y: 0, el: null };
  var lastTriggerEl = null;
  var pendingGoto = null;
  var trap = null;                 // 对比面板焦点锁
  var spyHandler = null;
  var spyHeadings = [];

  /* ================= 启动引导 ================= */
  function init() {
    if (global.history && "scrollRestoration" in global.history) {
      global.history.scrollRestoration = "manual";
    }
    LH.store.init();
    LH.ui.cacheEls();
    els = LH.ui.els;
    trap = util.createFocusTrap($(".cmp-panel"), { onEscape: closeCompare });

    LH.ui.renderCatalogSkeleton();
    wireEvents();
    LH.ui.updateHistoryButtons();

    var route = parseRoute();
    if (route) { openDetail(route.type, route.id); }

    LH.net.bootstrap()
      .then(function (data) {
        boot = data;
        LH.ui.renderHero(data.profile);
        LH.ui.renderContactMeta(data.profile);
        LH.ui.renderCategories(data.categories);
        LH.ui.renderSortOptions(data.sortOptions);
        LH.ui.renderPlannerControls(data.plannerCatalog);
        LH.ui.fillContactDraft(LH.store.getDraft());
        LH.store.ensurePlan(data.defaultPlan);
        LH.ui.syncFilterControls(LH.store.getListCtx());
        return runCatalog();
      })
      .then(function () {
        if (boot && projectIndex.size) {
          LH.store.sanitizeCompare(Array.from(projectIndex.keys()));
        }
        schedulePlanEvaluate(0);
      })
      .catch(function (err) {
        util.toast("首屏数据加载失败：" + (err && err.message ? err.message : "未知错误") + "，请刷新重试。", "err", 6000);
      });
  }

  /* ================= 事件绑定 ================= */
  function wireEvents() {
    /* --- 主题切换 --- */
    els.btnTheme.addEventListener("click", function () {
      var cur = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
      var next = cur === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      LH.store.setTheme(next);
    });

    /* --- 撤销 / 重做 --- */
    els.btnUndo.addEventListener("click", doUndo);
    els.btnRedo.addEventListener("click", doRedo);
    document.addEventListener("keydown", function (e) {
      if (e.defaultPrevented) return;
      var mod = e.ctrlKey || e.metaKey;
      if (!mod) return;
      var key = (e.key || "").toLowerCase();
      var t = e.target;
      /* 输入类元素中 Ctrl+Z 交给原生文本撤销，绝不劫持 */
      if (t && t.closest && t.closest('input, textarea, select, [contenteditable="true"]')) return;
      if (key === "z" && !e.shiftKey) { e.preventDefault(); doUndo(); }
      else if ((key === "z" && e.shiftKey) || key === "y") { e.preventDefault(); doRedo(); }
    });

    /* --- 品牌返回顶部/列表 --- */
    $("#brandHome").addEventListener("click", function (e) {
      e.preventDefault();
      if (parseRoute()) { location.hash = "#/"; }
      else { util.scrollToY(0, true); }
    });

    /* --- 顶部导航锚点（详情模式下先退出详情再滚动） --- */
    $all("[data-goto]").forEach(function (a) {
      a.addEventListener("click", function (e) {
        e.preventDefault();
        var target = a.getAttribute("data-goto");
        if (!els.detailView.hidden) {
          pendingGoto = target;
          location.hash = "#/";
        } else {
          scrollToId(target);
        }
      });
    });

    /* --- 搜索（防抖 + 输入法 composition 保护 + 显式清空按钮） --- */
    var composing = false;
    els.searchInput.addEventListener("compositionstart", function () { composing = true; });
    els.searchInput.addEventListener("compositionend", function () {
      composing = false;
      onSearchInput();
    });
    els.searchInput.addEventListener("input", function () {
      if (!composing) onSearchInput();
    });
    els.searchInput.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        e.preventDefault();
        clearQuery();
        els.searchInput.focus();
      }
    });
    els.searchClear.addEventListener("click", function () {
      clearQuery();
      els.searchInput.focus();
    });

    /* --- 分类 / 收藏过滤 / 排序 --- */
    els.categoryFilter.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-category]");
      if (!btn) return;
      LH.store.setListCtx({ category: btn.getAttribute("data-category") });
      runCatalog();
    });
    els.favFilter.addEventListener("click", function () {
      var ctx = LH.store.getListCtx();
      LH.store.setListCtx({ favoritesOnly: !ctx.favoritesOnly });
      runCatalog();
    });
    els.sortSelect.addEventListener("change", function () {
      LH.store.setListCtx({ sortBy: els.sortSelect.value });
      runCatalog();
    });

    /* --- 空状态动作（事件委托） --- */
    els.emptyState.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-action]");
      if (!btn) return;
      var action = btn.getAttribute("data-action");
      if (action === "clear-query") {
        clearQuery();
        els.searchInput.focus();
      } else if (action === "reset-filters") {
        LH.store.setListCtx({ category: "all", favoritesOnly: false, query: "" });
        els.searchInput.value = "";
        els.searchClear.hidden = true;
        runCatalog();
      } else if (action === "suggest") {
        var w = btn.getAttribute("data-q") || "";
        LH.store.setListCtx({ query: w });
        els.searchInput.value = w;
        els.searchClear.hidden = false;
        runCatalog();
      } else if (action === "reload") {
        runCatalog();
      }
    });

    /* --- 项目 / 长文卡片（事件委托） --- */
    els.projectList.addEventListener("click", onProjectListClick);
    els.articleList.addEventListener("click", onArticleListClick);

    /* --- 收藏变化：同步按钮态与徽标；只看已收藏时重查 --- */
    LH.store.on("favorites", function () {
      LH.ui.syncCardButtonStates();
      LH.ui.syncFilterControls(LH.store.getListCtx());
      if (LH.store.getListCtx().favoritesOnly) runCatalog();
    });

    /* --- 工作台变化（含撤销/重做）：同步一切派生 UI + 重新测算 --- */
    LH.store.on("workbench", onWorkbenchChange);

    /* --- 对比条 --- */
    els.btnCompareOpen.addEventListener("click", function () { openCompare(els.btnCompareOpen); });
    els.btnCompareClear.addEventListener("click", function () {
      LH.store.clearCompare();
      util.toast("已清空对比篮（可 Ctrl+Z 撤销）。", "ok");
    });

    /* --- 对比面板关闭与移除 --- */
    els.btnCompareClose.addEventListener("click", function () { closeCompare(); });
    $(".modal-backdrop").addEventListener("click", function () { closeCompare(); });
    els.cmpTable.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-remove-id]");
      if (!btn) return;
      var id = btn.getAttribute("data-remove-id");
      var p = projectIndex.get(id);
      LH.store.removeCompare(id, "移出对比「" + (p ? p.title : id) + "」");
    });

    /* --- 规划台控件 --- */
    els.modeGroup.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-mode]");
      if (!btn) return;
      var id = btn.getAttribute("data-mode");
      var plan = LH.store.getPlan();
      if (plan && plan.modeId === id) return;
      LH.store.setPlan({ modeId: id }, "切换合作模式「" + (btn.querySelector("strong") || {}).textContent + "」");
    });
    els.addonGroup.addEventListener("change", function (e) {
      var cb = e.target.closest("[data-addon]");
      if (!cb) return;
      var ids = $all("[data-addon]", els.addonGroup).filter(function (x) { return x.checked; })
        .map(function (x) { return x.getAttribute("data-addon"); });
      var label = (cb.parentElement.querySelector("strong") || {}).textContent || "附加模块";
      LH.store.setPlan({ addonIds: ids }, (cb.checked ? "附加「" : "移除附加「") + label + "」");
    });
    els.scaleSelect.addEventListener("change", function () {
      var opt = els.scaleSelect.options[els.scaleSelect.selectedIndex];
      LH.store.setPlan({ scaleId: els.scaleSelect.value }, "切换业务规模「" + (opt ? opt.textContent : "") + "」");
    });
    els.startWeekSelect.addEventListener("change", function () {
      var opt = els.startWeekSelect.options[els.startWeekSelect.selectedIndex];
      LH.store.setPlan({ startWeek: els.startWeekSelect.value }, "启动周调整为" + (opt ? opt.textContent.split("（")[0] : "") );
    });
    $("#btnResetPlan").addEventListener("click", function () {
      if (!boot) return;
      LH.store.resetPlan(boot.defaultPlan, "重置测算配置");
      util.toast("已重置为默认测算配置（Ctrl+Z 可撤销）。", "ok");
    });

    /* --- 冲突顺延 / 回到规划台（规划台与报错区共用 data-do 委托） --- */
    document.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-do]");
      if (!btn) return;
      var act = btn.getAttribute("data-do");
      if (act === "defer") deferSchedule();
      else if (act === "goto-planner") scrollToId("workbench");
    });

    /* --- 方案带入咨询表单 --- */
    els.btnApplyPlan.addEventListener("click", applyPlanToContact);

    /* --- 详情视图内部（返回 / 目录 / 上下篇）事件委托 --- */
    els.detailView.addEventListener("click", onDetailClick);

    /* --- 咨询表单 --- */
    bindContactForm();
  }

  function doUndo() {
    var label = LH.store.undo();
    if (label) util.toast("已撤销：" + label, "ok");
  }
  function doRedo() {
    var label = LH.store.redo();
    if (label) util.toast("已重做：" + label, "ok");
  }

  /* ================= 搜索 ================= */
  function onSearchInput() {
    var v = els.searchInput.value;
    els.searchClear.hidden = !v;
    LH.store.setListCtx({ query: v });
    scheduleCatalog();
  }
  function clearQuery() {
    els.searchInput.value = "";
    els.searchClear.hidden = true;
    LH.store.setListCtx({ query: "" });
    runCatalog();
  }
  var scheduleCatalog = util.debounce(function () { runCatalog(); }, 200);

  function runCatalog() {
    var ctx = LH.store.getListCtx();
    LH.ui.syncFilterControls(ctx);
    LH.ui.setCatalogLoading(true);
    return catalogChannel.run(function (signal) {
      return LH.net.catalog({
        query: ctx.query,
        category: ctx.category,
        sortBy: ctx.sortBy,
        favoritesOnly: ctx.favoritesOnly,
        favoriteIds: LH.store.getFavorites()
      }, signal);
    }).then(function (res) {
      LH.ui.setCatalogLoading(false);
      if (!res.ok) {
        if (res.stale) return; /* 过期响应：直接丢弃，不闪屏 */
        util.toast("检索失败：" + (res.error && res.error.message ? res.error.message : "未知错误"), "err");
        return;
      }
      lastCatalog = res.data;
      mergeProjectIndex(res.data.projects);
      updateSuggestionPool(res.data, ctx);
      var out = LH.ui.renderCatalog(res.data, ctx);
      if (out.empty) LH.ui.renderEmptyState(ctx, suggestionPool);
    });
  }

  function mergeProjectIndex(projects) {
    (projects || []).forEach(function (p) { projectIndex.set(p.id, p); });
  }

  function updateSuggestionPool(data, ctx) {
    if (ctx.query) return; /* 只在全量结果上积累建议词 */
    var seen = {};
    var pool = [];
    (data.projects || []).concat(data.articles || []).forEach(function (item) {
      (item.tags || []).forEach(function (t) {
        if (!seen[t]) { seen[t] = true; pool.push(t); }
      });
    });
    suggestionPool = pool.slice(0, 10);
  }

  /* ================= 卡片点击 ================= */
  function onProjectListClick(e) {
    var fav = e.target.closest("[data-fav-id]");
    if (fav) {
      LH.store.toggleFavorite(fav.getAttribute("data-fav-id"));
      return;
    }
    var cmp = e.target.closest("[data-cmp-id]");
    if (cmp) {
      var id = cmp.getAttribute("data-cmp-id");
      toggleCompareGuarded(id, cmp);
      return;
    }
    var open = e.target.closest("[data-open-id]");
    if (open) {
      lastTriggerEl = open;
      location.hash = "#/project/" + open.getAttribute("data-open-id");
    }
  }

  function onArticleListClick(e) {
    var open = e.target.closest("[data-open-id]");
    if (open) {
      lastTriggerEl = open;
      location.hash = "#/article/" + open.getAttribute("data-open-id");
    }
  }

  function toggleCompareGuarded(id, btnEl) {
    var ids = LH.store.getCompareIds();
    var p = projectIndex.get(id);
    var title = p ? p.title : id;
    if (ids.indexOf(id) === -1 && ids.length >= 3) {
      util.toast("对比篮最多同时对比 3 份方案，请先移除一份。", "warn");
      LH.ui.shakeCompareBar();
      return;
    }
    var adding = ids.indexOf(id) === -1;
    LH.store.toggleCompare(id, (adding ? "加入对比「" : "移出对比「") + title + "」");
  }

  /* ================= 工作台联动 ================= */
  function onWorkbenchChange() {
    LH.ui.renderCompareBar();
    LH.ui.syncCardButtonStates();
    LH.ui.syncPlannerControls(LH.store.getPlan());
    LH.ui.updateHistoryButtons();
    /* 对比面板若开着，实时同步内容；清空则关闭 */
    if (!els.compareModal.hidden) {
      var projects = currentCompareProjects();
      if (!projects.length) closeCompare();
      else LH.ui.renderComparePanel(projects);
    }
    schedulePlanEvaluate(160);
  }

  function currentCompareProjects() {
    return LH.store.getCompareIds()
      .map(function (id) { return projectIndex.get(id); })
      .filter(Boolean);
  }

  /* ================= 对比面板 ================= */
  function openCompare(opener) {
    var projects = currentCompareProjects();
    if (!projects.length) {
      util.toast("对比篮为空，先在项目卡片上点「对比」。", "warn");
      return;
    }
    LH.ui.renderComparePanel(projects);
    LH.ui.openCompareModal();
    trap.open(opener || els.btnCompareOpen);
  }
  function closeCompare() {
    if (els.compareModal.hidden) return;
    LH.ui.closeCompareModal();
    trap.close();
  }

  /* ================= 规划台测算 ================= */
  function schedulePlanEvaluate(delay) {
    clearTimeout(planTimer);
    planTimer = setTimeout(runPlanEvaluate, typeof delay === "number" ? delay : 160);
  }

  function runPlanEvaluate() {
    var plan = LH.store.getPlan();
    if (!plan) return;
    LH.ui.planLoading(true);
    planChannel.run(function (signal) {
      return LH.net.plan(plan, signal);
    }).then(function (res) {
      LH.ui.planLoading(false);
      if (!res.ok) {
        if (res.stale) return; /* 旧测算结果作废，不倒灌 */
        util.toast("测算失败：" + (res.error && res.error.message ? res.error.message : "未知错误"), "err");
        return;
      }
      lastPlanResult = res.data;
      LH.ui.renderPlanResult(res.data);
    });
  }

  /* 顺延：从当前启动周向后找「连续 totalWeeks 周全空闲且不越界」的最近档期；
     向后找不到时再向前兜底，仍无解则给出明确的调参建议。 */
  function findFeasibleStart(weeks, fromIdx, totalWeeks) {
    function scan(begin, end, step) {
      for (var i = begin; step > 0 ? i < end : i >= 0; i += step) {
        var w = weeks[i];
        if (!w || !w.selectableAsStart) continue;
        if (i + totalWeeks > weeks.length) continue;
        var clash = false;
        for (var k = i; k < i + totalWeeks; k++) {
          if (weeks[k].busy) { clash = true; break; }
        }
        if (!clash) return w;
      }
      return null;
    }
    return scan(fromIdx, weeks.length, 1) || scan(Math.min(fromIdx - 1, weeks.length - 1), -1, -1);
  }

  function deferSchedule() {
    var r = lastPlanResult;
    var weeks = boot && boot.plannerCatalog ? boot.plannerCatalog.calendarWeeks : null;
    if (!r || !weeks) return;
    var total = r.totalWeeks;
    var curIdx = -1;
    for (var i = 0; i < weeks.length; i++) { if (weeks[i].week === r.startWeek) { curIdx = i; break; } }
    var alt = findFeasibleStart(weeks, Math.max(0, curIdx), total);
    if (!alt) {
      LH.ui.setDeferNote("近 14 周开放窗口内找不到能容纳 " + total + " 周连续交付的空闲档期：建议减少附加模块或改选更短的合作模式后再试。");
      return;
    }
    LH.store.setPlan({ startWeek: alt.week }, "顺延启动周至" + alt.label + "（消解档期冲突）");
    util.toast("已把启动周调整到 " + alt.label + "，新周期内均为空闲档期。", "ok");
  }

  /* ================= 方案带入留言框（非破坏合并） ================= */
  var PLAN_MARK = "【工作台带入方案】";

  function buildPlanBlock(r) {
    var lines = [];
    lines.push(PLAN_MARK);
    lines.push("- 意向模式：" + r.modeLabel + "（" + r.scaleLabel + "）");
    lines.push("- 启动周次：" + r.startWeekLabel + "（" + r.startWeek + "），预计 " + r.totalWeeks + " 周，至 " + r.endWeekLabel + " 结束");
    lines.push("- 参考预算区间：" + r.budgetMinK + "k – " + r.budgetMaxK + "k");
    if (r.addonLabels && r.addonLabels.length) {
      lines.push("- 附加交付模块：" + r.addonLabels.join("、"));
    }
    var titles = LH.store.getCompareIds().map(function (id) {
      var p = projectIndex.get(id);
      return p ? "《" + p.title + "》" : null;
    }).filter(Boolean);
    if (titles.length) lines.push("- 参考对比项目：" + titles.join("、"));
    return lines.join("\n");
  }

  /* 已有带入块则原位替换该块，其余文字（含访客手写内容）一字不动 */
  function mergePlanBlock(message, block) {
    var idx = message.indexOf(PLAN_MARK);
    if (idx === -1) return message ? block + "\n\n" + message : block;
    var tail = message.slice(idx);
    var blank = tail.match(/\n\s*\n/);
    if (!blank) return message.slice(0, idx) + block;
    return message.slice(0, idx) + block + message.slice(idx + blank.index);
  }

  function applyPlanToContact() {
    var r = lastPlanResult;
    if (!r) {
      util.toast("正在测算中，请稍候再带入方案。", "warn");
      return;
    }
    if (r.conflict && r.conflict.hasConflict) {
      LH.ui.pulseConflict();
      util.toast("当前方案存在忙碌档期冲突，已拦截带入咨询单；可点击「顺延到最近可行空闲周」。", "warn", 3600);
      return;
    }
    var ta = els.cMsg;
    var merged = mergePlanBlock(ta.value, buildPlanBlock(r));
    ta.value = merged;
    LH.store.setDraft({ message: merged });
    LH.ui.updateMsgCount();
    if (els.contactError.dataset.field === "message") LH.ui.clearContactError();
    util.toast("方案与对比项目已带入留言框，未覆盖你已填写的内容。", "ok");
    scrollToId("contact");
    try { ta.focus({ preventScroll: true }); } catch (e) { /* 移动端聚焦失败可忽略 */ }
  }

  /* ================= 哈希路由与返回恢复 ================= */
  function parseRoute() {
    var m = (location.hash || "").match(/^#\/(project|article)\/([A-Za-z0-9_\-]+)$/);
    if (!m) return null;
    return { type: m[1] === "project" ? "project" : "article", id: m[2] };
  }

  function saveListReturn() {
    savedReturn.y = global.scrollY || 0;
    var t = lastTriggerEl;
    savedReturn.el = (t && t.isConnected) ? t : document.activeElement;
    cameFromList = true;
  }

  function restoreListReturn() {
    var y = savedReturn.y;
    var el = savedReturn.el;
    savedReturn = { y: 0, el: null };
    if (pendingGoto) {
      var target = pendingGoto;
      pendingGoto = null;
      requestAnimationFrame(function () { scrollToId(target); });
      return;
    }
    requestAnimationFrame(function () {
      util.scrollToY(y, false);
      if (el && el.isConnected) {
        try { el.focus({ preventScroll: true }); } catch (e2) { /* 忽略 */ }
      }
    });
  }

  function onRouteChange() {
    var r = parseRoute();
    if (r) {
      var leavingList = els.detailView.hidden;
      if (leavingList) saveListReturn();
      teardownSpy();
      openDetail(r.type, r.id);
    } else {
      var wasDetail = !els.detailView.hidden;
      LH.ui.hideDetail();
      teardownSpy();
      cameFromList = false;
      if (wasDetail || pendingGoto) restoreListReturn();
    }
  }

  function openDetail(type, id) {
    LH.ui.renderDetailLoading(type);
    detailChannel.run(function (signal) {
      return LH.net.detail({ type: type, id: id }, signal);
    }).then(function (res) {
      /* 通道保证：过期响应直接丢弃（连点上/下篇时绝不互相顶掉） */
      if (!res.ok) {
        if (res.stale) return;
        LH.ui.renderDetailError(res.error);
        return;
      }
      var data = res.data;
      if (data.type === "article") {
        LH.ui.renderArticleDetail(data.item);
        setupSpy();
      } else {
        LH.ui.renderProjectDetail(data.item);
      }
      global.scrollTo(0, 0);
    });
  }

  function onDetailClick(e) {
    var back = e.target.closest("[data-testid='detail-back']");
    if (back) {
      if (cameFromList && global.history.length > 1) {
        cameFromList = false;
        global.history.back(); /* 触发 hashchange → 恢复列表滚动与焦点 */
      } else {
        cameFromList = false;
        location.hash = "#/";
      }
      return;
    }
    var tocLink = e.target.closest(".toc-link");
    if (tocLink) {
      e.preventDefault();
      var target = document.getElementById(tocLink.getAttribute("data-target"));
      if (target) {
        target.scrollIntoView({ behavior: util.prefersReducedMotion() ? "auto" : "smooth", block: "start" });
      }
      return;
    }
    var pn = e.target.closest("[data-nav-id]");
    if (pn) {
      location.hash = "#/article/" + pn.getAttribute("data-nav-id");
    }
  }

  /* ================= 目录滚动高亮（scroll spy） ================= */
  function setupSpy() {
    var body = $("#detailBody");
    if (!body) return;
    spyHeadings = $all("h2[id]", body);
    if (!spyHeadings.length) return;
    spyHandler = util.throttleRaf(updateSpy);
    global.addEventListener("scroll", spyHandler, { passive: true });
    updateSpy();
  }
  function updateSpy() {
    if (!spyHeadings.length) return;
    var probe = 150;
    var active = spyHeadings[0];
    for (var i = 0; i < spyHeadings.length; i++) {
      if (spyHeadings[i].getBoundingClientRect().top <= probe) active = spyHeadings[i];
      else break;
    }
    LH.ui.setTocActive(active ? active.id : "");
  }
  function teardownSpy() {
    if (spyHandler) {
      global.removeEventListener("scroll", spyHandler);
      spyHandler = null;
    }
    spyHeadings = [];
  }

  /* ================= 咨询表单 ================= */
  function bindContactForm() {
    var draftTimer = null;
    function saveDraft() {
      LH.store.setDraft({
        name: els.cName.value,
        email: els.cEmail.value,
        message: els.cMsg.value
      });
    }
    var scheduleDraft = util.debounce(saveDraft, 250);

    [els.cName, els.cEmail, els.cMsg].forEach(function (inp) {
      inp.addEventListener("input", function () {
        scheduleDraft();
        /* 单字段修正后即时消除对应错误提示 */
        if (els.contactError.dataset.field === inp.getAttribute("data-field")) {
          LH.ui.clearContactError();
        }
        if (submitBusy === false && els.btnSubmit.textContent.indexOf("重试") !== -1) {
          LH.ui.setSubmitState("idle");
        }
      });
    });
    els.cMsg.addEventListener("input", LH.ui.updateMsgCount);

    els.contactForm.addEventListener("submit", function (e) {
      e.preventDefault();
      if (submitBusy) return; /* 在途锁：手快连点只会命中一次 */
      LH.ui.clearContactError();

      var name = els.cName.value.trim();
      var email = els.cEmail.value.trim();
      var message = els.cMsg.value.trim();

      /* 客户端先行校验（与后端同规），拦截明显不合规提交 */
      if (!name || name.length > 60) {
        LH.ui.showContactError({ field: "name", message: "请填写有效的姓名或团队称呼（1～60 字）。" });
        return;
      }
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email)) {
        LH.ui.showContactError({ field: "email", message: "请填写格式正确的回复邮箱地址。" });
        return;
      }
      if (message.length < 10 || message.length > 500) {
        LH.ui.showContactError({ field: "message", message: "合作留言需在 10～500 字之间（当前 " + message.length + " 字）。" });
        return;
      }
      /* 带冲突的方案不允许进咨询单 */
      var plan = LH.store.getPlan();
      if (plan && lastPlanResult && lastPlanResult.conflict && lastPlanResult.conflict.hasConflict) {
        LH.ui.showContactError({
          field: "startWeek",
          message: "提交被拦截：所选排期仍存在忙碌周冲突——" + lastPlanResult.conflict.message,
          withDefer: true
        });
        scrollToId("workbench");
        return;
      }

      submitBusy = true;
      LH.ui.setSubmitState("loading");
      var payload = {
        name: name,
        email: email,
        message: message,
        comparedProjectIds: LH.store.getCompareIds(),
        planSnapshot: plan || undefined
      };

      LH.net.submit(payload).then(function (res) {
        submitBusy = false;
        LH.ui.setSubmitState("idle");
        LH.ui.renderReceipt(res);       /* 服务端回执落盘后才归档草稿 */
        LH.store.clearDraft();
        util.toast("咨询单提交成功，回执单号 " + res.inquiryId + "。", "ok", 4200);
      }, function (err) {
        submitBusy = false;
        LH.ui.setSubmitState(err && err.retryable ? "retry" : "idle");
        var code = err && err.code;
        if (code === "VALIDATION_ERROR") {
          LH.ui.showContactError({ field: err.field, message: err.message });
        } else if (code === "SERVICE_BUSY") {
          LH.ui.showContactError({ retry: true, message: "咨询网关瞬时繁忙（503）：" + err.message });
          util.toast("网关瞬时繁忙，内容已保留，点「重试提交」即可。", "warn", 3600);
        } else if (code === "SCHEDULE_CONFLICT") {
          LH.ui.showContactError({ field: err.field, message: err.message, withDefer: true });
        } else if (code === "DUPLICATE_SUBMIT") {
          LH.ui.showContactError({ retry: true, message: "上一笔请求仍在处理中，请稍候再提交。" });
        } else {
          LH.ui.showContactError({ message: "提交失败：" + (err && err.message ? err.message : "未知错误") });
        }
      });
    });
  }

  /* ================= 工具 ================= */
  function scrollToId(id) {
    var elx = document.getElementById(id);
    if (elx) elx.scrollIntoView({ behavior: util.prefersReducedMotion() ? "auto" : "smooth", block: "start" });
  }

  global.addEventListener("hashchange", onRouteChange);

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})(typeof window !== "undefined" ? window : globalThis);

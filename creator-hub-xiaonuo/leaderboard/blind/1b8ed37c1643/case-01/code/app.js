/* ==========================================================================
   app.js · 控制器层
   1 状态恢复与持久化  2 路由  3 异步数据流  4 工作台操作与撤销
   5 对比篮  6 详情  7 咨询提交  8 事件绑定与启动
   ========================================================================== */
(function (global) {
  'use strict';

  var LC = global.LC;
  var util = LC.util;
  var views = LC.views;
  var wbHistory = LC.history;
  var S = LC.state;
  var doc = document;
  var LIST_ROUTE = '#/';
  var BLOCK_START = '—— 方案附注（自动带入，可编辑）——';
  var BLOCK_END = '—— 方案附注结束 ——';

  function byId(id) {
    return doc.getElementById(id);
  }

  /* ---------- 1. 状态恢复与持久化 ---------- */
  function asStringArray(value) {
    if (!Array.isArray(value)) return [];
    return value.filter(function (item) {
      return typeof item === 'string' && item;
    });
  }

  function clonePlan(plan) {
    return {
      modeId: plan.modeId,
      addonIds: (plan.addonIds || []).slice(),
      scaleId: plan.scaleId,
      startWeek: plan.startWeek
    };
  }

  function restorePersisted() {
    S.theme = LC.persist.get('theme', 'light') === 'dark' ? 'dark' : 'light';
    S.favorites = asStringArray(LC.persist.get('favorites', []));
    S.compare = asStringArray(LC.persist.get('compare', [])).slice(0, LC.MAX_COMPARE);

    var filters = LC.persist.get('filters', {}) || {};
    S.category = typeof filters.category === 'string' ? filters.category : 'all';
    S.sortBy = typeof filters.sortBy === 'string' ? filters.sortBy : 'featured';
    S.favoritesOnly = !!filters.favoritesOnly;

    var draft = LC.persist.get('draft', {}) || {};
    S.draft = {
      name: typeof draft.name === 'string' ? draft.name : '',
      email: typeof draft.email === 'string' ? draft.email : '',
      message: typeof draft.message === 'string' ? draft.message : ''
    };
  }

  function persistFilters() {
    LC.persist.set('filters', { category: S.category, sortBy: S.sortBy, favoritesOnly: S.favoritesOnly });
  }

  function persistWorkbench() {
    LC.persist.set('compare', S.compare);
    LC.persist.set('plan', clonePlan(S.plan));
  }

  function persistDraft() {
    LC.persist.set('draft', S.draft);
  }

  /** 用接口字典校正持久化下来的枚举值，避免与后端字典脱节。 */
  function normalizeAfterBootstrap() {
    var boot = S.bootstrap;
    var catalog = boot.plannerCatalog;

    if (!boot.categories.some(function (c) { return c.id === S.category; })) S.category = 'all';
    if (!boot.sortOptions.some(function (o) { return o.id === S.sortBy; })) S.sortBy = 'featured';

    var saved = LC.persist.get('plan', null);
    var valid = !!saved &&
      catalog.modes.some(function (m) { return m.id === saved.modeId; }) &&
      catalog.scales.some(function (s) { return s.id === saved.scaleId; }) &&
      catalog.calendarWeeks.some(function (w) { return w.week === saved.startWeek && w.selectableAsStart; }) &&
      Array.isArray(saved.addonIds) &&
      saved.addonIds.every(function (id) {
        return catalog.addons.some(function (a) { return a.id === id; });
      });
    S.plan = valid ? clonePlan(saved) : clonePlan(boot.defaultPlan);
  }

  function applyDraftToInputs() {
    [['contactName', 'name'], ['contactEmail', 'email'], ['contactMessage', 'message']].forEach(function (pair) {
      var node = byId(pair[0]);
      if (node && node.value !== S.draft[pair[1]]) node.value = S.draft[pair[1]];
    });
  }

  /* ---------- 2. 路由（哈希路由：刷新、复制地址、前进后退都保持一致） ---------- */
  var navIndex = 0;
  var routeStack = [];

  function parseRoute(hash) {
    var value = String(hash || '');
    if (value.indexOf('#/article/') === 0) {
      return { name: 'article', id: decodeURIComponent(value.slice('#/article/'.length)) };
    }
    if (value.indexOf('#/project/') === 0) {
      return { name: 'project', id: decodeURIComponent(value.slice('#/project/'.length)) };
    }
    if (value === '' || value === '#' || value === '#/' || value.indexOf('#/') === 0) {
      return { name: 'list', id: '' };
    }
    return null; /* #main 之类的页面内锚点不参与路由 */
  }

  function currentHistoryIndex() {
    var state = global.history.state;
    return state && typeof state.idx === 'number' ? state.idx : -1;
  }

  function navigate(route) {
    var next = currentHistoryIndex();
    next = next >= 0 ? next + 1 : navIndex + 1;
    try {
      global.history.pushState({ idx: next }, '', route);
    } catch (err) {
      global.location.hash = route;
    }
    navIndex = next;
    routeStack[next] = route;
    syncRoute();
  }

  function showListView() {
    byId('listView').hidden = false;
    byId('detailView').hidden = true;
  }

  function showDetailView() {
    byId('listView').hidden = true;
    byId('detailView').hidden = false;
  }

  function syncRoute() {
    var parsed = parseRoute(global.location.hash);
    if (!parsed) return;
    if (parsed.name === S.route.name && parsed.id === S.route.id) return;
    var previous = S.route;
    S.route = parsed;
    if (parsed.name === 'list') {
      enterList(previous);
    } else {
      enterDetail(parsed, previous);
    }
  }

  function enterList(previous) {
    var fromDetail = !!previous && previous.name !== 'list';
    LC.channels.detail.cancel();
    S.detail = null;
    S.detailPending = false;
    S.detailError = null;
    S.activeTocId = '';
    S.readingProgress = 0;
    showListView();
    renderAll();
    if (fromDetail) {
      global.scrollTo(0, S.listScrollY || 0);
      restoreListFocus();
    } else {
      global.scrollTo(0, 0);
    }
  }

  function restoreListFocus() {
    var key = S.listFocusKey;
    S.listFocusKey = '';
    if (!key) return;
    var node = doc.querySelector('[data-fkey="' + key + '"]');
    if (node && typeof node.focus === 'function') {
      try {
        node.focus({ preventScroll: true });
      } catch (err) {
        node.focus();
      }
    }
  }

  function focusDetailTitle() {
    var title = byId('detailTitle');
    if (title && typeof title.focus === 'function') {
      try {
        title.focus({ preventScroll: true });
      } catch (err) {
        title.focus();
      }
    }
  }

  function seedFor(type, id) {
    var base = type === 'project' ? S.projectIndex[id] : S.articleIndex[id];
    if (!base) return null;
    var seed = Object.assign({}, base);
    if (type === 'article') {
      var known = S.articleNeighbors[id];
      if (known) {
        seed.prevArticle = known.prev;
        seed.nextArticle = known.next;
      }
    }
    return seed;
  }

  function enterDetail(route, previous) {
    if (previous && previous.name === 'list') {
      S.listScrollY = global.scrollY || 0;
      var active = doc.activeElement;
      S.listFocusKey = active && active.getAttribute ? active.getAttribute('data-fkey') || '' : '';
    }
    var type = route.name === 'project' ? 'project' : 'article';
    var seed = seedFor(type, route.id);
    S.detail = seed ? { type: type, item: seed, partial: true } : null;
    S.detailPending = true;
    S.detailError = null;
    S.activeTocId = '';
    S.readingProgress = 0;
    showDetailView();
    global.scrollTo(0, 0);
    views.renderDetail();
    focusDetailTitle();
    fetchDetail(type, route.id);
  }

  function detailBack() {
    var current = currentHistoryIndex();
    if (current > 0 && routeStack[current - 1] === LIST_ROUTE) {
      global.history.back();
      return;
    }
    navigate(LIST_ROUTE);
  }

  /* ---------- 3. 异步数据流 ---------- */
  function indexCatalog(data) {
    (data.projects || []).forEach(function (p) {
      S.projectIndex[p.id] = p;
    });
    (data.articles || []).forEach(function (a) {
      S.articleIndex[a.id] = a;
    });
    var seen = {};
    S.knownTags.forEach(function (t) {
      seen[t] = true;
    });
    var push = function (tags) {
      (tags || []).forEach(function (t) {
        if (t && !seen[t]) {
          seen[t] = true;
          S.knownTags.push(t);
        }
      });
    };
    (data.projects || []).forEach(function (p) { push(p.tags); });
    (data.articles || []).forEach(function (a) { push(a.tags); });
  }

  function ensureCompareIndexed() {
    var missing = S.compare.filter(function (id) {
      return !S.projectIndex[id];
    });
    if (!missing.length || !S.ready) return;
    LC.api.query({ query: '', category: 'all', sortBy: 'featured' }).then(function (data) {
      indexCatalog(data);
      renderAll();
    }).catch(function () {
      /* 补索引失败不影响主流程 */
    });
  }

  function queryParams() {
    return {
      query: S.query,
      category: S.category,
      sortBy: S.sortBy,
      favoritesOnly: S.favoritesOnly,
      favoriteIds: S.favorites.slice()
    };
  }

  function runQuery() {
    if (!S.ready) return;
    S.catalogPending = true;
    S.catalogError = null;
    views.syncToolbar();

    LC.channels.catalog.run(function (signal) {
      return LC.api.query(queryParams(), signal);
    }).then(function (res) {
      if (res.stale) return;
      S.catalogPending = false;
      if (!res.ok) {
        S.catalogError = res.error || { message: '检索失败' };
        views.syncToolbar();
        views.renderEmpty();
        LC.toast('检索请求失败，请重试', 'warn');
        return;
      }
      var data = res.value;
      S.catalog = {
        projects: data.projects || [],
        articles: data.articles || [],
        requestSeq: data.requestSeq,
        query: data.query,
        category: data.category,
        sortBy: data.sortBy
      };
      S.catalogLoaded = true;
      S.catalogError = null;
      indexCatalog(data);
      ensureCompareIndexed();
      views.syncToolbar();
      renderLists();
      refreshDetailSeed();
    });
  }

  function refreshDetailSeed() {
    if (S.route.name === 'list' || !S.detailPending) return;
    if (S.detail && !S.detail.partial) return;
    var type = S.route.name === 'project' ? 'project' : 'article';
    var seed = seedFor(type, S.route.id);
    if (!seed) return;
    S.detail = { type: type, item: seed, partial: true };
    views.renderDetail();
  }

  function fetchDetail(type, id) {
    LC.channels.detail.run(function (signal) {
      return LC.api.detail({ type: type, id: id }, signal);
    }).then(function (res) {
      if (res.stale) return;
      if (S.route.name === 'list' || S.route.id !== id) return;
      S.detailPending = false;
      if (!res.ok) {
        S.detailError = res.error || { message: '内容加载失败' };
        S.detail = null;
        views.renderDetail();
        return;
      }
      var payload = res.value;
      if (payload.type === 'project') {
        S.projectIndex[payload.item.id] = payload.item;
      } else {
        S.articleIndex[payload.item.id] = payload.item;
        S.articleNeighbors[payload.item.id] = {
          prev: payload.item.prevArticle || null,
          next: payload.item.nextArticle || null
        };
      }
      S.detail = { type: payload.type, item: payload.item, partial: false };
      S.detailError = null;
      views.renderDetail();
      if (doc.activeElement === doc.body) focusDetailTitle();
      updateScrollIndicators();
    });
  }

  function runPlan() {
    if (!S.ready) return;
    S.planPending = true;
    S.planError = null;
    views.renderEstResult();

    LC.channels.plan.run(function (signal) {
      return LC.api.plan({
        modeId: S.plan.modeId,
        addonIds: S.plan.addonIds.slice(),
        scaleId: S.plan.scaleId,
        startWeek: S.plan.startWeek
      }, signal);
    }).then(function (res) {
      if (res.stale) return;
      S.planPending = false;
      if (!res.ok) {
        S.planError = res.error || { message: '排期测算失败' };
        views.renderEstResult();
        return;
      }
      S.planResult = res.value;
      S.planError = null;
      if (S.attached && util.samePlan(S.attached.plan, S.plan)) S.attached.result = res.value;
      views.syncCalendar();
      views.renderEstResult();
      views.renderMilestones();
      views.renderWorkbenchSummary();
      views.renderAttached();
    });
  }

  /* ---------- 4. 工作台操作与撤销 / 重做 ---------- */
  function snapshotWorkbench() {
    return { compare: S.compare.slice(), plan: clonePlan(S.plan) };
  }

  function sameWorkbench(a, b) {
    return util.sameList(a.compare, b.compare) && util.samePlan(a.plan, b.plan);
  }

  function commitWorkbench(label, mutate) {
    var before = snapshotWorkbench();
    mutate();
    var after = snapshotWorkbench();
    if (sameWorkbench(before, after)) return false;
    var planChanged = !util.samePlan(before.plan, after.plan);
    wbHistory.push(label, before, after);
    persistWorkbench();
    if (planChanged) runPlan();
    renderAll();
    return true;
  }

  function applyWorkbench(snapshot) {
    var planChanged = !util.samePlan(snapshot.plan, S.plan);
    S.compare = snapshot.compare.slice(0, LC.MAX_COMPARE);
    S.plan = clonePlan(snapshot.plan);
    persistWorkbench();
    if (planChanged) runPlan();
    renderAll();
  }

  function doUndo() {
    var entry = wbHistory.undo();
    if (!entry) return;
    applyWorkbench(entry.snapshot);
    LC.toast('已撤销：' + entry.label);
  }

  function doRedo() {
    var entry = wbHistory.redo();
    if (!entry) return;
    applyWorkbench(entry.snapshot);
    LC.toast('已重做：' + entry.label);
  }

  function catalogOf() {
    return S.bootstrap ? S.bootstrap.plannerCatalog : null;
  }

  function labelOf(list, id, key) {
    for (var i = 0; i < list.length; i++) {
      if (list[i][key || 'id'] === id) return list[i].label;
    }
    return id;
  }

  function setMode(modeId) {
    var catalog = catalogOf();
    if (!catalog || S.plan.modeId === modeId) return;
    commitWorkbench('合作模式 → ' + labelOf(catalog.modes, modeId), function () {
      S.plan.modeId = modeId;
    });
  }

  function toggleAddon(addonId) {
    var catalog = catalogOf();
    if (!catalog) return;
    var index = S.plan.addonIds.indexOf(addonId);
    var label = labelOf(catalog.addons, addonId);
    commitWorkbench((index === -1 ? '附加模块 + ' : '附加模块 − ') + label, function () {
      if (index === -1) S.plan.addonIds.push(addonId);
      else S.plan.addonIds.splice(index, 1);
    });
  }

  function setScale(scaleId) {
    var catalog = catalogOf();
    if (!catalog || S.plan.scaleId === scaleId) return;
    commitWorkbench('业务规模 → ' + labelOf(catalog.scales, scaleId), function () {
      S.plan.scaleId = scaleId;
    });
  }

  function setStartWeek(week) {
    var catalog = catalogOf();
    if (!catalog || S.plan.startWeek === week) return;
    commitWorkbench('启动周 → ' + labelOf(catalog.calendarWeeks, week, 'week'), function () {
      S.plan.startWeek = week;
    });
  }

  function resetPlan() {
    if (!S.bootstrap) return;
    commitWorkbench('重置测算配置', function () {
      S.plan = clonePlan(S.bootstrap.defaultPlan);
    });
    LC.toast('已恢复默认测算配置');
  }

  function shiftPlan() {
    var catalog = catalogOf();
    var res = S.planResult;
    if (!catalog || !res) return;
    var target = LC.planner.findFeasibleStart(catalog.calendarWeeks, res.totalWeeks, res.startWeek);
    if (!target) {
      LC.toast('14 周窗口内没有可行档期，请减少附加模块', 'warn');
      return;
    }
    if (target.week === S.plan.startWeek) return;
    commitWorkbench('顺延档期至 ' + target.label, function () {
      S.plan.startWeek = target.week;
    });
    LC.toast('已顺延至 ' + target.label + '，档期冲突已消解');
  }

  /* ---------- 5. 对比篮 ---------- */
  function toggleFavorite(id) {
    var index = S.favorites.indexOf(id);
    var project = S.projectIndex[id];
    var title = project ? project.title : id;
    if (index === -1) S.favorites.push(id);
    else S.favorites.splice(index, 1);
    LC.persist.set('favorites', S.favorites);
    LC.toast(index === -1 ? '已收藏：' + title : '已取消收藏：' + title);
    if (S.favoritesOnly) runQuery();
    renderAll();
    if (S.route.name !== 'list') {
      util.withFocusRestore(function () {
        views.renderDetail();
      });
    }
  }

  function toggleCompare(id) {
    var index = S.compare.indexOf(id);
    var project = S.projectIndex[id];
    var title = project ? project.title : id;
    if (index !== -1) {
      commitWorkbench('移出对比：' + title, function () {
        S.compare.splice(index, 1);
      });
      if (S.compareOpen) views.renderComparePanel();
      return;
    }
    if (S.compare.length >= LC.MAX_COMPARE) {
      LC.toast('最多同时对比 ' + LC.MAX_COMPARE + ' 份方案，请先移出一份', 'warn');
      var button = doc.querySelector('[data-fkey="cmp:' + id + '"]');
      if (button) {
        button.classList.add('is-shake');
        setTimeout(function () {
          button.classList.remove('is-shake');
        }, 340);
      }
      return;
    }
    commitWorkbench('加入对比：' + title, function () {
      S.compare.push(id);
    });
    if (S.route.name !== 'list') {
      util.withFocusRestore(function () {
        views.renderDetail();
      });
    }
  }

  function removeCompare(id) {
    var index = S.compare.indexOf(id);
    if (index === -1) return;
    var project = S.projectIndex[id];
    commitWorkbench('移出对比：' + (project ? project.title : id), function () {
      S.compare.splice(index, 1);
    });
    if (S.compareOpen) views.renderComparePanel();
  }

  function clearCompare() {
    if (!S.compare.length) {
      closeCompare();
      return;
    }
    commitWorkbench('清空对比篮', function () {
      S.compare = [];
    });
    if (S.compareOpen) closeCompare();
    LC.toast('对比篮已清空');
  }

  var compareTrigger = null;

  function openCompare() {
    if (!S.compare.length) {
      LC.toast('对比篮为空，先在列表里挑选 2～3 份方案');
      return;
    }
    compareTrigger = doc.activeElement;
    S.compareOpen = true;
    byId('compareModal').hidden = false;
    views.renderCompareBar();
    views.renderComparePanel();
    var close = doc.querySelector("[data-testid='compare-close']");
    if (close) close.focus();
  }

  function closeCompare() {
    if (!S.compareOpen) return;
    S.compareOpen = false;
    byId('compareModal').hidden = true;
    var headActions = byId('compareHeadActions');
    if (headActions) headActions.innerHTML = '';
    views.renderCompareBar();
    var target = compareTrigger && doc.body.contains(compareTrigger) ? compareTrigger : null;
    compareTrigger = null;
    if (!target) target = doc.querySelector("[data-testid='compare-open']") || doc.querySelector("[data-testid='compare-toggle']");
    if (target && typeof target.focus === 'function') {
      try {
        target.focus({ preventScroll: true });
      } catch (err) {
        target.focus();
      }
    }
  }

  function focusSeries(index) {
    var svg = doc.querySelector("[data-testid='compare-chart']");
    if (!svg) return;
    if (svg.getAttribute('data-focus') === String(index)) svg.removeAttribute('data-focus');
    else svg.setAttribute('data-focus', String(index));
  }

  /* ---------- 6. 详情交互 ---------- */
  function updateScrollIndicators() {
    if (S.route.name !== 'article') {
      views.syncToc('');
      return;
    }
    var body = byId('detailBody');
    if (!body) return;
    var rect = body.getBoundingClientRect();
    var start = rect.top + global.scrollY;
    var end = start + rect.height - global.innerHeight;
    var y = global.scrollY;
    S.readingProgress = end > start ? util.clamp((y - start) / (end - start), 0, 1) : (y >= start ? 1 : 0);

    var active = '';
    var threshold = Math.max(140, Math.round(global.innerHeight * 0.32));
    util.qsa('h2[id]', body).forEach(function (heading) {
      if (heading.getBoundingClientRect().top <= threshold) active = heading.id;
    });
    if (!active) {
      var first = body.querySelector('h2[id]');
      if (first) active = first.id;
    }
    S.activeTocId = active;
    views.syncToc(active);
  }

  function tocJump(targetId) {
    var target = byId(targetId);
    if (!target) return;
    target.scrollIntoView({ block: 'start', behavior: 'auto' });
    try {
      target.focus({ preventScroll: true });
    } catch (err) {
      /* 标题不可聚焦时忽略 */
    }
    var nav = byId('articleToc');
    if (nav && nav.getAttribute('data-open') === 'true') {
      nav.setAttribute('data-open', 'false');
      var toggle = nav.querySelector('.toc-toggle');
      if (toggle) toggle.setAttribute('aria-expanded', 'false');
    }
    updateScrollIndicators();
  }

  function toggleToc() {
    var nav = byId('articleToc');
    if (!nav) return;
    var open = nav.getAttribute('data-open') === 'true';
    nav.setAttribute('data-open', open ? 'false' : 'true');
    var toggle = nav.querySelector('.toc-toggle');
    if (toggle) toggle.setAttribute('aria-expanded', open ? 'false' : 'true');
  }

  function copyText(text) {
    try {
      var area = doc.createElement('textarea');
      area.value = text;
      area.setAttribute('readonly', '');
      area.style.position = 'fixed';
      area.style.top = '-1000px';
      area.style.opacity = '0';
      doc.body.appendChild(area);
      area.select();
      var ok = doc.execCommand('copy');
      doc.body.removeChild(area);
      if (ok) return true;
    } catch (err) {
      /* 继续尝试异步剪贴板 */
    }
    if (global.navigator && global.navigator.clipboard && global.navigator.clipboard.writeText) {
      global.navigator.clipboard.writeText(text).catch(function () {
        /* 权限受限：降级为手动选中 */
      });
      return true;
    }
    return false;
  }

  function copyReceipt() {
    if (!S.receipt) return;
    S.copyState = 'done';
    views.renderReceipt();
    if (!copyText(S.receipt.formattedSummary)) {
      S.copyState = 'manual';
      views.renderReceipt();
      var pre = byId('receiptPre');
      if (pre && global.getSelection) {
        var range = doc.createRange();
        range.selectNodeContents(pre);
        var selection = global.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
      }
      return;
    }
    LC.toast('回执摘要已复制到剪贴板');
  }

  function copyLink() {
    var ok = copyText(global.location.href);
    LC.toast(ok ? '本篇链接已复制，可直接发给同事' : '浏览器限制自动复制，请手动复制地址栏链接');
  }

  /* ---------- 7. 合作咨询：带入方案、校验、提交 ---------- */
  function buildPlanBlock(result, compareIds) {
    var titles = compareIds.map(function (id) {
      var p = S.projectIndex[id];
      return p ? p.title : id;
    });
    var lines = [BLOCK_START];
    lines.push('合作模式：' + result.modeLabel + '（' + result.scaleLabel + '）');
    lines.push('意向排期：' + result.startWeekLabel + ' 起，共 ' + result.totalWeeks + ' 周，参考预算 ' +
      result.budgetMinK + 'k–' + result.budgetMaxK + 'k');
    if (result.addonLabels && result.addonLabels.length) lines.push('附加模块：' + result.addonLabels.join('、'));
    if (titles.length) lines.push('参考对比项目：' + titles.join(' / '));
    lines.push(BLOCK_END);
    return lines.join('\n');
  }

  /** 把方案块并入留言：保留访客已写的文字，只替换自动带入的附注块。 */
  function mergePlanIntoMessage(result, compareIds) {
    var block = buildPlanBlock(result, compareIds);
    var text = S.draft.message || '';
    var startIndex = text.indexOf(BLOCK_START);
    var endIndex = text.indexOf(BLOCK_END);
    if (startIndex !== -1 && endIndex !== -1 && endIndex > startIndex) {
      text = text.slice(0, startIndex) + block + text.slice(endIndex + BLOCK_END.length);
    } else {
      text = text.replace(/\s+$/, '');
      text = (text ? text + '\n\n' : '') + block;
    }
    S.draft.message = text;
    applyDraftToInputs();
    persistDraft();
    views.renderFormState();
  }

  function deriveResultForWeek(result, calendar, weekInfo) {
    var copy = JSON.parse(JSON.stringify(result));
    copy.startWeek = weekInfo.week;
    copy.startWeekLabel = weekInfo.label;
    copy.endWeekLabel = LC.planner.weekLabelAt(calendar, weekInfo.index + result.totalWeeks - 1);
    var offset = 0;
    copy.milestones.forEach(function (m) {
      m.weekRangeLabel = LC.planner.rangeLabel(calendar, weekInfo.index + offset, m.weeks);
      offset += m.weeks;
    });
    copy.conflict = { hasConflict: false, busyWeeks: [], message: '' };
    return copy;
  }

  function applyPlanToContact() {
    var catalog = catalogOf();
    var res = S.planResult;
    if (!catalog || !res) {
      LC.toast('排期测算尚未完成，请稍候再试', 'warn');
      return;
    }
    var shifted = null;
    var result = res;
    if (res.conflict.hasConflict) {
      shifted = LC.planner.findFeasibleStart(catalog.calendarWeeks, res.totalWeeks, res.startWeek);
      if (shifted) {
        commitWorkbench('顺延档期至 ' + shifted.label, function () {
          S.plan.startWeek = shifted.week;
        });
        result = deriveResultForWeek(res, catalog.calendarWeeks, shifted);
      }
    }
    S.attached = {
      plan: clonePlan(S.plan),
      result: result,
      comparedProjectIds: S.compare.slice()
    };
    mergePlanIntoMessage(result, S.attached.comparedProjectIds);
    renderAll();
    LC.toast(shifted
      ? '检测到档期冲突，已顺延至 ' + shifted.label + ' 并带入咨询单'
      : '方案与对比项目已带入合作咨询单');
    jumpTo('contactSection');
  }

  function syncAttached() {
    if (!S.attached) return;
    var res = S.planResult;
    if (!res) return;
    S.attached.plan = clonePlan(S.plan);
    S.attached.result = res;
    S.attached.comparedProjectIds = S.compare.slice();
    mergePlanIntoMessage(res, S.attached.comparedProjectIds);
    renderAll();
    LC.toast('已同步工作台最新方案');
  }

  function fixAttached() {
    if (!S.attached) return;
    var catalog = catalogOf();
    var res = S.attached.result || S.planResult;
    if (!catalog || !res) return;
    var target = LC.planner.findFeasibleStart(catalog.calendarWeeks, res.totalWeeks, S.attached.plan.startWeek);
    if (!target) {
      LC.toast('14 周窗口内没有可行档期，请减少附加模块', 'warn');
      return;
    }
    commitWorkbench('顺延档期至 ' + target.label, function () {
      S.plan.startWeek = target.week;
    });
    S.attached.plan = clonePlan(S.plan);
    S.attached.result = deriveResultForWeek(res, catalog.calendarWeeks, target);
    mergePlanIntoMessage(S.attached.result, S.attached.comparedProjectIds);
    S.formError = null;
    renderAll();
    LC.toast('已顺延至 ' + target.label + ' 并同步方案');
  }

  function validateField(key) {
    var value = (S.draft[key] || '').trim();
    if (key === 'name') {
      if (!value) return '请填写姓名或团队称呼。';
      if (value.length > 60) return '姓名或团队称呼需在 60 字以内（当前 ' + value.length + ' 字）。';
      return '';
    }
    if (key === 'email') {
      if (!value) return '请填写回复邮箱。';
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(value)) return '邮箱格式不正确，请检查后重试。';
      return '';
    }
    if (key === 'message') {
      if (!value) return '请填写合作需求留言。';
      if (value.length < 10) return '合作留言需至少 10 字（当前 ' + value.length + ' 字）。';
      if (value.length > 500) return '合作留言不能超过 500 字（当前 ' + value.length + ' 字）。';
      return '';
    }
    return '';
  }

  function validateAll() {
    var errors = {};
    ['name', 'email', 'message'].forEach(function (key) {
      var message = validateField(key);
      if (message) errors[key] = message;
    });
    S.fieldErrors = errors;
    return Object.keys(errors).length === 0;
  }

  function focusFirstInvalid() {
    var order = [['name', 'contactName'], ['email', 'contactEmail'], ['message', 'contactMessage']];
    for (var i = 0; i < order.length; i++) {
      if (S.fieldErrors[order[i][0]]) {
        var node = byId(order[i][1]);
        if (node) node.focus();
        return;
      }
    }
  }

  function buildPayload() {
    var payload = {
      name: (S.draft.name || '').trim(),
      email: (S.draft.email || '').trim(),
      message: (S.draft.message || '').trim(),
      comparedProjectIds: S.attached ? S.attached.comparedProjectIds.slice() : S.compare.slice()
    };
    if (S.attached) payload.planSnapshot = clonePlan(S.attached.plan);
    return payload;
  }

  var lastSubmitted = null;

  function payloadFingerprint(payload) {
    var plan = payload.planSnapshot;
    return [
      payload.name,
      payload.email,
      payload.message,
      plan ? [plan.modeId, (plan.addonIds || []).join('+'), plan.scaleId, plan.startWeek].join('|') : '-',
      (payload.comparedProjectIds || []).join('+')
    ].join('\u0001');
  }

  function submitForm() {
    if (S.submitState === 'submitting' || S.submitState === 'retrying') return;
    if (!validateAll()) {
      S.formError = { message: '还有 ' + Object.keys(S.fieldErrors).length + ' 项需要修正后才能提交。', kind: 'validation' };
      views.renderFormState();
      focusFirstInvalid();
      return;
    }

    var payload = buildPayload();
    var fingerprint = payloadFingerprint(payload);

    /* 幂等守卫：手快连点或成功后重复点击同一份内容，不再发出第二笔咨询单。 */
    if (lastSubmitted && lastSubmitted.fingerprint === fingerprint && Date.now() - lastSubmitted.at < 20000) {
      S.formError = null;
      views.renderFormState();
      LC.toast('该咨询单已提交成功（回执 ' + lastSubmitted.inquiryId + '），无需重复提交');
      return;
    }

    S.formError = null;
    S.submitState = 'submitting';
    views.renderFormState();

    var attempts = 0;
    var maxAttempts = 3;

    function attempt() {
      attempts += 1;
      return LC.api.submit(payload).then(
        function (value) {
          return { ok: true, value: value };
        },
        function (error) {
          return { ok: false, error: error };
        }
      );
    }

    function loop() {
      return attempt().then(function (res) {
        if (res.ok) return res;
        var err = res.error || {};
        if (err.code === 'SERVICE_BUSY' && err.retryable && attempts < maxAttempts) {
          S.submitState = 'retrying';
          S.formError = { message: '咨询网关瞬时繁忙（503），你填写的内容已保留，正在自动重试…', retryable: true, kind: 'retry' };
          views.renderFormState();
          return util.sleep(450).then(loop);
        }
        return res;
      });
    }

    loop().then(function (res) {
      S.submitState = 'idle';
      if (res.ok) {
        S.receipt = res.value;
        S.formError = null;
        S.fieldErrors = {};
        S.copyState = '';
        lastSubmitted = { fingerprint: fingerprint, at: Date.now(), inquiryId: res.value.inquiryId };
        renderAll();
        LC.toast('咨询单已提交，回执单号 ' + res.value.inquiryId);
        return;
      }
      var err = res.error || {};
      if (err.code === 'VALIDATION_ERROR') {
        var field = err.field || 'message';
        S.fieldErrors[field] = err.message || '请检查该字段。';
        S.formError = { message: err.message || '提交内容不合规，请修正后重试。', kind: 'validation' };
      } else if (err.code === 'SCHEDULE_CONFLICT') {
        S.formError = { message: err.message || '所选排期存在档期冲突。', action: 'shift-attached', kind: 'conflict' };
      } else if (err.code === 'SERVICE_BUSY') {
        S.formError = { message: err.message || '网关繁忙，请重试。', retryable: true, action: 'retry', kind: 'retry' };
      } else {
        S.formError = { message: err.message || '提交失败，请稍后重试。', action: 'retry', kind: 'error' };
      }
      views.renderFormState();
    });
  }

  /* ---------- 8. 事件绑定与启动 ---------- */
  function jumpTo(id) {
    var node = byId(id);
    if (!node) return;
    node.scrollIntoView({ block: 'start', behavior: 'auto' });
    if (!node.hasAttribute('tabindex')) node.setAttribute('tabindex', '-1');
    try {
      node.focus({ preventScroll: true });
    } catch (err) {
      /* 忽略 */
    }
  }

  function toggleTheme() {
    S.theme = S.theme === 'dark' ? 'light' : 'dark';
    LC.persist.set('theme', S.theme);
    views.renderHeader();
  }

  function resetFilters() {
    S.query = '';
    S.category = 'all';
    S.sortBy = 'featured';
    S.favoritesOnly = false;
    persistFilters();
    var input = byId('searchInput');
    if (input) input.value = '';
    renderAll();
    runQuery();
    LC.toast('已清空搜索与筛选条件');
  }

  function clearSearch() {
    if (!S.query) return;
    S.query = '';
    var input = byId('searchInput');
    if (input) {
      input.value = '';
      input.focus();
    }
    views.syncToolbar();
    runQuery();
  }

  function setQuery(value) {
    S.query = value;
    var input = byId('searchInput');
    if (input && input.value !== value) input.value = value;
    views.syncToolbar();
    runQuery();
  }

  var handleAction = {
    'go-list': function () { navigate(LIST_ROUTE); },
    undo: doUndo,
    redo: doRedo,
    theme: toggleTheme,
    jump: function (node) { jumpTo(node.getAttribute('data-target')); },
    'set-category': function (node) {
      var id = node.getAttribute('data-category');
      if (!id || id === S.category) return;
      S.category = id;
      persistFilters();
      renderAll();
      runQuery();
    },
    'toggle-favonly': function () {
      S.favoritesOnly = !S.favoritesOnly;
      persistFilters();
      renderAll();
      runQuery();
    },
    'clear-search': clearSearch,
    'reset-filters': resetFilters,
    suggest: function (node) { setQuery(node.getAttribute('data-term') || ''); },
    'open-project': function (node) { navigate('#/project/' + encodeURIComponent(node.getAttribute('data-id'))); },
    'open-article': function (node) { navigate('#/article/' + encodeURIComponent(node.getAttribute('data-id'))); },
    'toggle-fav': function (node) { toggleFavorite(node.getAttribute('data-id')); },
    'toggle-compare': function (node) { toggleCompare(node.getAttribute('data-id')); },
    'remove-compare': function (node) { removeCompare(node.getAttribute('data-id')); },
    'clear-compare': clearCompare,
    'open-compare': openCompare,
    'close-compare': closeCompare,
    'focus-series': function (node) { focusSeries(node.getAttribute('data-series')); },
    'detail-back': detailBack,
    'article-prev': function (node) {
      var id = node.getAttribute('data-id');
      if (id) navigate('#/article/' + encodeURIComponent(id));
    },
    'article-next': function (node) {
      var id = node.getAttribute('data-id');
      if (id) navigate('#/article/' + encodeURIComponent(id));
    },
    'toc-jump': function (node) { tocJump(node.getAttribute('data-target')); },
    'toggle-toc': toggleToc,
    'copy-link': copyLink,
    'set-mode': function (node) { setMode(node.getAttribute('data-mode')); },
    'toggle-addon': function (node) { toggleAddon(node.getAttribute('data-addon')); },
    'set-week': function (node) { setStartWeek(node.getAttribute('data-week')); },
    'reset-plan': resetPlan,
    'shift-plan': shiftPlan,
    'retry-plan': runPlan,
    'apply-plan': applyPlanToContact,
    'sync-attached': syncAttached,
    'remove-attached': function () {
      S.attached = null;
      renderAll();
      LC.toast('已移除带入的方案');
    },
    'fix-attached': fixAttached,
    'copy-receipt': copyReceipt,
    'retry-submit': submitForm
  };

  function onClick(event) {
    var node = event.target && event.target.closest ? event.target.closest('[data-action]') : null;
    if (!node) return;
    var action = node.getAttribute('data-action');
    var handler = handleAction[action];
    if (!handler) return;
    if (node.tagName === 'A') event.preventDefault();
    handler(node);
  }

  function trapFocus(event) {
    var panel = byId('comparePanel');
    if (!panel) return;
    var focusables = util.qsa('a[href], button:not([disabled]), select:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])', panel)
      .filter(function (node) {
        return node.offsetParent !== null;
      });
    if (!focusables.length) return;
    var first = focusables[0];
    var last = focusables[focusables.length - 1];
    if (event.shiftKey && doc.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && doc.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  function onKeyDown(event) {
    if (S.compareOpen) {
      if (event.key === 'Escape') {
        event.preventDefault();
        closeCompare();
        return;
      }
      if (event.key === 'Tab') {
        trapFocus(event);
        return;
      }
    }
    if (!(event.ctrlKey || event.metaKey)) return;
    var key = String(event.key || '').toLowerCase();
    if (key !== 'z' && key !== 'y') return;
    if (util.isTextEntry(event.target)) return; /* 输入框内的 Ctrl+Z 属于原生文本撤销 */
    event.preventDefault();
    if (key === 'y' || event.shiftKey) doRedo();
    else doUndo();
  }

  function renderLists() {
    util.withFocusRestore(function () {
      views.renderProjects();
      views.renderArticles();
      views.renderEmpty();
    });
  }

  function renderAll() {
    views.renderHeader();
    views.syncToolbar();
    renderLists();
    views.renderCompareBar();
    views.syncEstimator();
    views.renderEstResult();
    views.renderMilestones();
    views.renderWorkbenchSummary();
    views.renderAttached();
    views.renderFormState();
    views.renderReceipt();
    if (S.compareOpen) views.renderComparePanel();
  }

  function boot() {
    try {
      global.history.scrollRestoration = 'manual';
    } catch (err) {
      /* 旧浏览器忽略 */
    }

    restorePersisted();
    views.renderHeader();
    applyDraftToInputs();
    views.renderFormState();

    var state = global.history.state;
    navIndex = state && typeof state.idx === 'number' ? state.idx : 0;
    routeStack[navIndex] = global.location.hash || LIST_ROUTE;
    if (!state) {
      try {
        global.history.replaceState({ idx: navIndex }, '', global.location.href);
      } catch (err) {
        /* file:// 下 pushState 受限时退回 location.hash */
      }
    }

    var initial = parseRoute(global.location.hash) || { name: 'list', id: '' };
    S.route = initial;
    if (initial.name === 'list') {
      showListView();
      global.scrollTo(0, 0);
    } else {
      enterDetail(initial, null);
    }

    LC.api.bootstrap().then(function (data) {
      S.bootstrap = data;
      S.ready = true;
      normalizeAfterBootstrap();
      views.bindProfile();
      views.buildToolbar();
      views.buildEstimator();
      renderAll();
      runQuery();
      runPlan();
      refreshDetailSeed();
    }).catch(function (err) {
      S.bootstrapError = err;
      LC.toast('初始化数据加载失败：' + (err && err.message ? err.message : '未知错误'), 'warn');
      setHtmlFallback();
    });
  }

  function setHtmlFallback() {
    var meta = byId('projectsMeta');
    if (meta) meta.textContent = '初始化失败，请刷新页面重试';
    var list = byId('projectList');
    if (list) list.innerHTML = '<div class="inline-empty"><p>首屏数据加载失败，请刷新页面重试。</p></div>';
  }

  function bindEvents() {
    doc.addEventListener('click', onClick);
    doc.addEventListener('keydown', onKeyDown);
    global.addEventListener('popstate', syncRoute);
    global.addEventListener('hashchange', syncRoute);

    var scrollTicking = false;
    global.addEventListener('scroll', function () {
      if (scrollTicking) return;
      scrollTicking = true;
      global.requestAnimationFrame(function () {
        scrollTicking = false;
        updateScrollIndicators();
      });
    }, { passive: true });

    global.addEventListener('resize', util.debounce(function () {
      views.markScrollables();
      updateScrollIndicators();
    }, 200));

    var searchInput = byId('searchInput');
    var debouncedSearch = util.debounce(function () {
      runQuery();
    }, 160);
    if (searchInput) {
      searchInput.addEventListener('input', function () {
        S.query = searchInput.value;
        views.syncToolbar();
        debouncedSearch();
      });
      searchInput.addEventListener('keydown', function (event) {
        if (event.key === 'Enter') {
          event.preventDefault();
          debouncedSearch.cancel();
          runQuery();
        }
      });
    }

    var sortControl = byId('sortControl');
    if (sortControl) {
      sortControl.addEventListener('change', function () {
        S.sortBy = sortControl.value;
        persistFilters();
        renderAll();
        runQuery();
      });
    }

    var scaleSelect = byId('scaleSelect');
    if (scaleSelect) {
      scaleSelect.addEventListener('change', function () {
        setScale(scaleSelect.value);
      });
    }

    [['contactName', 'name'], ['contactEmail', 'email'], ['contactMessage', 'message']].forEach(function (pair) {
      var node = byId(pair[0]);
      if (!node) return;
      node.addEventListener('input', function () {
        S.draft[pair[1]] = node.value;
        if (S.fieldErrors[pair[1]]) {
          var message = validateField(pair[1]);
          if (!message) {
            delete S.fieldErrors[pair[1]];
            if (S.formError && S.formError.kind === 'validation' && !Object.keys(S.fieldErrors).length) {
              S.formError = null;
            }
          } else {
            S.fieldErrors[pair[1]] = message;
          }
        }
        persistDraft();
        views.renderFormState();
      });
    });

    var form = byId('contactForm');
    if (form) {
      form.addEventListener('submit', function (event) {
        event.preventDefault();
        submitForm();
      });
    }
  }

  bindEvents();
  boot();
})(window);

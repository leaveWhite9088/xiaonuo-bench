/*!
 * 林澈顾问工作台 · 接线与路由（app.main.js）
 * 职责：事件委托、哈希路由（刷新 / 新窗口 / 前进后退保持一致）、键盘快捷键、弹层焦点闭环与启动流程。
 */
(function (global) {
  'use strict';

  var App = global.LincheApp, S = App.state, A = App.actions, R = App.render;
  var $ = App.$, $$ = App.$$;

  /* ================= 路由 ================= */
  var DETAIL_RE = /^#\/(project|article)\/([A-Za-z0-9_-]+)$/;
  var ANCHOR_RE = /^#(projects|articles|estimator|contact)$/;

  function scrollToAnchor(id) {
    var node = document.getElementById(id);
    if (node && node.scrollIntoView) node.scrollIntoView({ block: 'start' });
  }

  function route() {
    var hash = global.location.hash || '';
    var detail = DETAIL_RE.exec(hash);
    var anchor = ANCHOR_RE.exec(hash);
    var cur = S.route;
    if (detail) {
      var type = detail[1], id = detail[2];
      if (cur.view === 'detail' && cur.type === type && cur.id === id) return;
      S.route = { view: 'detail', type: type, id: id };
      R.showDetailView();
      if (S.detail.item && S.detail.type === type && S.detail.id === id) R.renderDetail();
      else App.loadDetail(type, id);
      return;
    }
    if (cur.view !== 'list') {
      S.route = { view: 'list', type: '', id: '' };
      R.showListView();
    }
    if (anchor) scrollToAnchor(anchor[1]);
  }

  App.navigate = function (hash) {
    if (global.location.hash === hash) { route(); return; }
    global.location.hash = hash;
    route();   /* 同步渲染一次，不等 hashchange 事件 */
  };

  /** 原地改写哈希（不新增历史条目）：优先 replaceState，file:// 受限时退回 location.replace。 */
  App.replaceHash = function (hash) {
    try {
      global.history.replaceState(global.history.state, '', hash);
      return;
    } catch (err) { /* file:// 下可能受限 */ }
    try { global.location.replace(hash); } catch (err2) { /* 忽略：视图已同步切回 */ }
  };

  /* ================= 事件委托 ================= */
  var BY_TESTID = {
    'theme-toggle': function () { A.toggleTheme(); },
    'workbench-undo': function () { A.undo(); },
    'workbench-redo': function () { A.redo(); },
    'favorite-filter': function () { A.setFavoritesOnly(!S.query.favoritesOnly); },
    'favorite-btn': function (node) { A.toggleFavorite(node.getAttribute('data-id')); },
    'compare-toggle': function (node) { A.toggleCompare(node.getAttribute('data-id')); },
    'project-open': function (node) { A.openDetail('project', node.getAttribute('data-id'), node); },
    'article-open': function (node) { A.openDetail('article', node.getAttribute('data-id'), node); },
    'category-option': function (node) { A.setCategory(node.getAttribute('data-category')); },
    'compare-open': function () { A.openCompare(); },
    'compare-clear': function () { A.clearCompare(); },
    'compare-close': function () { A.closeCompare(); },
    'detail-back': function () { A.backToList(); },
    'article-prev': function (node) { A.openDetail('article', node.getAttribute('data-id'), node); },
    'article-next': function (node) { A.openDetail('article', node.getAttribute('data-id'), node); },
    'est-type': function (node) { A.setPlanField('modeId', node.getAttribute('data-mode')); },
    'est-addon': function (node) { A.toggleAddon(node.getAttribute('data-addon')); },
    'est-reset': function () { A.resetPlan(); },
    'est-resolve-conflict': function () { A.shiftToFeasible(); },
    'est-apply-to-contact': function () { A.applyToContact(); },
    'contact-submit': function () { A.submit(); },
    'contact-copy': function () { A.copyReceipt(); }
  };

  var BY_ACTION = {
    'clear-search': function () { A.setQueryText(''); var input = $('[data-testid="search-input"]'); if (input) input.focus(); },
    'reset-filters': function () { A.resetFilters(); },
    'close-compare': function () { A.closeCompare(); },
    'retry-plan': function () { App.refreshPlan(); },
    'retry-detail': function () { if (S.route.view === 'detail') App.loadDetail(S.route.type, S.route.id); },
    'remove-applied': function () { A.removeApplied(); },
    'sync-applied': function () { A.applyToContact(); }
  };

  document.addEventListener('click', function (ev) {
    var target = ev.target;
    if (!target || typeof target.closest !== 'function') return;

    var actionNode = target.closest('[data-action]');
    if (actionNode && BY_ACTION[actionNode.getAttribute('data-action')]) {
      ev.preventDefault();
      BY_ACTION[actionNode.getAttribute('data-action')](actionNode);
      return;
    }
    var tidNode = target.closest('[data-testid]');
    if (tidNode && BY_TESTID[tidNode.getAttribute('data-testid')]) {
      ev.preventDefault();
      BY_TESTID[tidNode.getAttribute('data-testid')](tidNode);
      return;
    }
    var suggest = target.closest('[data-suggest]');
    if (suggest) { A.suggestTerm(suggest.getAttribute('data-suggest')); return; }
    var remove = target.closest('[data-remove-compare]');
    if (remove) { A.removeCompare(remove.getAttribute('data-remove-compare')); return; }
    var cell = target.closest('.cal-cell[data-week]');
    if (cell && cell.tagName === 'BUTTON') { A.setPlanField('startWeek', cell.getAttribute('data-week')); return; }
    var toc = target.closest('[data-toc]');
    if (toc) {
      ev.preventDefault();
      var section = document.getElementById(toc.getAttribute('data-toc'));
      if (section) { section.scrollIntoView({ block: 'start' }); R.updateReadingState(); }
    }
  });

  document.addEventListener('input', function (ev) {
    var node = ev.target;
    var tid = node && node.getAttribute ? node.getAttribute('data-testid') : null;
    if (tid === 'search-input') A.setQueryText(node.value);
    else if (tid === 'contact-name') A.setFormField('name', node.value);
    else if (tid === 'contact-email') A.setFormField('email', node.value);
    else if (tid === 'contact-message') A.setFormField('message', node.value);
  });

  document.addEventListener('change', function (ev) {
    var node = ev.target;
    var tid = node && node.getAttribute ? node.getAttribute('data-testid') : null;
    if (tid === 'sort-control') A.setSort(node.value);
    else if (tid === 'est-scale') A.setPlanField('scaleId', node.value);
    else if (tid === 'est-start-week') A.setPlanField('startWeek', node.value);
  });

  document.addEventListener('submit', function (ev) {
    if (ev.target && ev.target.getAttribute('data-form') === 'inquiry') {
      ev.preventDefault();
      A.submit();
    }
  });

  /* ================= 键盘 ================= */
  function isEditable(node) {
    if (!node || !node.tagName) return false;
    return node.tagName === 'INPUT' || node.tagName === 'TEXTAREA' || node.tagName === 'SELECT' || node.isContentEditable;
  }

  function trapFocus(ev) {
    var panel = $('[data-testid="compare-panel"]');
    if (!panel || panel.hidden) return;
    var nodes = $$('button, [href], select, input, textarea, [tabindex]:not([tabindex="-1"])', panel)
      .filter(function (n) { return !n.disabled && n.offsetParent !== null; });
    if (!nodes.length) return;
    var first = nodes[0], last = nodes[nodes.length - 1];
    if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); }
    else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
  }

  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape' && S.ui.compareOpen) { ev.preventDefault(); A.closeCompare(); return; }
    if (ev.key === 'Tab' && S.ui.compareOpen) { trapFocus(ev); return; }
    if (!(ev.ctrlKey || ev.metaKey) || ev.altKey) return;
    var key = String(ev.key).toLowerCase();
    if (key !== 'z' && key !== 'y') return;
    if (isEditable(ev.target)) return;   /* 输入框内保留浏览器原生撤销，不劫持 */
    ev.preventDefault();
    if (key === 'y' || ev.shiftKey) A.redo(); else A.undo();
  });

  /* ================= 滚动与尺寸 ================= */
  var ticking = false;
  global.addEventListener('scroll', function () {
    if (ticking) return;
    ticking = true;
    global.requestAnimationFrame(function () { ticking = false; R.updateReadingState(); });
  }, { passive: true });

  var resizeTimer = null;
  global.addEventListener('resize', function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () { R.refreshCharts(); R.updateReadingState(); }, 160);
  });

  global.addEventListener('hashchange', route);
  global.addEventListener('popstate', route);
  global.addEventListener('pagehide', function () { App.save(); });

  /* ================= 启动 ================= */
  function init() {
    try { global.history.scrollRestoration = 'manual'; } catch (err) { /* 忽略 */ }
    App.load();
    App.applyTheme();
    R.syncTheme();
    R.syncHistory();
    if (!App.api) {
      S.bootError = '未找到 window.LincheMockAPI';
      R.renderBootError();
      return;
    }
    route();
    A.bootstrap().then(function () {
      if (!S.boot) return;
      R.renderCompareBar();
      R.renderApplied();
      R.renderFormErrors();
      R.renderSubmitState();
      R.renderReceipt();
      R.syncFormFields();
      App.refreshCatalog();
      App.refreshPlan();
      route();
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})(typeof window !== 'undefined' ? window : globalThis);

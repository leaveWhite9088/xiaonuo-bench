/*!
 * 林澈顾问工作台 · 核心层（app.core.js）
 * 职责：状态与本地持久化、工作台撤销/重做历史、带中止信号 + 递增序号的异步通道、业务动作。
 * 依赖：mock_backend.js 提供 window.LincheMockAPI；渲染见 app.render.js；接线与路由见 app.main.js。
 */
(function (global) {
  'use strict';

  var api = global.LincheMockAPI || null;
  var STORAGE_KEY = 'linche-workbench-v1';
  var MAX_COMPARE = 3;
  var HISTORY_LIMIT = 40;
  var PLAN_MARK = '【已带入方案】';

  /* ================= 工具 ================= */
  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  function applyProps(node, props) {
    if (!props) return;
    Object.keys(props).forEach(function (key) {
      var val = props[key];
      if (val === null || val === undefined || val === false) return;
      if (key === 'class') node.setAttribute('class', val);
      else if (key === 'text') node.textContent = val;
      else node.setAttribute(key, val === true ? '' : String(val));
    });
  }
  function appendKids(node, kids) {
    (kids || []).forEach(function (kid) {
      if (kid === null || kid === undefined || kid === false) return;
      if (Array.isArray(kid)) return appendKids(node, kid);
      node.appendChild(typeof kid === 'string' ? document.createTextNode(kid) : kid);
    });
  }
  function el(tag, props, kids) {
    var node = document.createElement(tag);
    applyProps(node, props);
    appendKids(node, kids);
    return node;
  }
  function svgEl(tag, props, kids) {
    var node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    applyProps(node, props);
    appendKids(node, kids);
    return node;
  }
  function icon(id) {
    return svgEl('svg', { class: 'icon', 'aria-hidden': 'true' }, [svgEl('use', { href: '#' + id })]);
  }
  function clamp(v, lo, hi) { return Math.min(hi, Math.max(lo, v)); }
  function clone(v) { return JSON.parse(JSON.stringify(v)); }
  function isAbort(err) { return !!err && (err.name === 'AbortError' || err.code === 'ABORTED'); }
  function sameJson(a, b) { return JSON.stringify(a) === JSON.stringify(b); }
  function wait(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms); }); }
  function debounce(fn, ms) {
    var timer = null;
    return function () {
      clearTimeout(timer);
      timer = setTimeout(fn, ms);
    };
  }

  /* ================= 状态 ================= */
  var S = {
    boot: null,
    bootError: '',
    theme: 'light',
    favorites: [],
    compare: [],
    plan: null,
    applied: null,
    form: { name: '', email: '', message: '' },
    query: { text: '', category: 'all', sortBy: 'featured', favoritesOnly: false },
    route: { view: 'list', type: '', id: '' },
    /* 以下为运行期状态，不持久化 */
    catalog: { projects: [], articles: [], loading: false, error: '' },
    detail: { item: null, type: '', id: '', loading: false, error: '' },
    planResult: null,
    planLoading: false,
    planError: '',
    submit: { busy: false, kind: '', banner: '', field: '', errors: { name: '', email: '', message: '' }, receipt: null, lastKey: '' },
    ui: {
      compareOpen: false,
      listScrollY: 0,
      detailTrigger: null,
      vocab: [],
      projectIndex: {},
      articleIndex: {}
    }
  };

  function load() {
    try {
      var raw = global.localStorage.getItem(STORAGE_KEY);
      if (!raw) return;
      var data = JSON.parse(raw);
      if (!data || typeof data !== 'object') return;
      if (data.theme === 'dark' || data.theme === 'light') S.theme = data.theme;
      if (Array.isArray(data.favorites)) S.favorites = data.favorites.filter(Boolean);
      if (Array.isArray(data.compare)) S.compare = data.compare.filter(Boolean).slice(0, MAX_COMPARE);
      if (data.plan && typeof data.plan === 'object') S.plan = data.plan;
      if (data.applied && typeof data.applied === 'object') S.applied = data.applied;
      if (data.form && typeof data.form === 'object') {
        S.form = {
          name: String(data.form.name || ''),
          email: String(data.form.email || ''),
          message: String(data.form.message || '')
        };
      }
      if (data.query && typeof data.query === 'object') {
        S.query = {
          text: String(data.query.text || ''),
          category: String(data.query.category || 'all'),
          sortBy: String(data.query.sortBy || 'featured'),
          favoritesOnly: Boolean(data.query.favoritesOnly)
        };
      }
      if (data.receipt && typeof data.receipt === 'object') S.submit.receipt = data.receipt;
      if (typeof data.lastKey === 'string') S.submit.lastKey = data.lastKey;
    } catch (err) { /* 存储不可用或数据损坏：退回默认状态 */ }
  }

  function save() {
    try {
      global.localStorage.setItem(STORAGE_KEY, JSON.stringify({
        theme: S.theme,
        favorites: S.favorites,
        compare: S.compare,
        plan: S.plan,
        applied: S.applied,
        form: S.form,
        query: S.query,
        receipt: S.submit.receipt,
        lastKey: S.submit.lastKey
      }));
    } catch (err) { /* file:// 或隐私模式下可能不可写，忽略即可 */ }
  }
  var saveSoon = debounce(save, 260);

  /* ================= 字典与工具查询 ================= */
  function catalog() { return (S.boot && S.boot.plannerCatalog) || { modes: [], addons: [], scales: [], calendarWeeks: [] }; }
  function findBy(list, id) { return (list || []).filter(function (x) { return x.id === id; })[0] || null; }
  function titleOf(id) { var p = S.ui.projectIndex[id]; return p ? p.title : id; }
  function weekIndex(week) {
    var list = catalog().calendarWeeks;
    for (var i = 0; i < list.length; i++) { if (list[i].week === week) return i; }
    return -1;
  }
  function weekById(week) { return catalog().calendarWeeks[weekIndex(week)] || null; }

  /** 校正持久化配置，避免与后端字典脱节（枚举值不存在时回落到默认值）。 */
  function normalizePlan(plan, boot) {
    var cat = boot.plannerCatalog, def = boot.defaultPlan;
    var mode = findBy(cat.modes, plan.modeId) ? plan.modeId : def.modeId;
    var scale = findBy(cat.scales, plan.scaleId) ? plan.scaleId : def.scaleId;
    var start = weekById(plan.startWeek);
    var week = start && start.selectableAsStart ? start.week : def.startWeek;
    var addons = [];
    (Array.isArray(plan.addonIds) ? plan.addonIds : []).forEach(function (id) {
      if (findBy(cat.addons, id) && addons.indexOf(id) === -1) addons.push(id);
    });
    return { modeId: mode, addonIds: addons, scaleId: scale, startWeek: week };
  }

  /** 在 14 周窗口内寻找可容纳 totalWeeks 的连续空闲启动周（优先不早于当前启动周）。 */
  function findFeasibleStart(totalWeeks, fromWeek) {
    var weeks = catalog().calendarWeeks;
    var from = Math.max(0, weekIndex(fromWeek));
    function scan(startIdx) {
      for (var i = startIdx; i < weeks.length; i++) {
        if (!weeks[i].selectableAsStart) continue;
        if (i + totalWeeks > weeks.length) break;
        var free = true;
        for (var j = i; j < i + totalWeeks; j++) { if (weeks[j].busy) { free = false; break; } }
        if (free) return weeks[i];
      }
      return null;
    }
    return scan(from) || scan(0);
  }

  /* ================= 异步通道：中止信号 + 单调序号 ================= */
  function makeChannel() { return { seq: 0, ctrl: null }; }
  var channels = { boot: makeChannel(), catalog: makeChannel(), detail: makeChannel(), plan: makeChannel() };

  function run(ch, invoke, onOk, onErr) {
    if (ch.ctrl) { try { ch.ctrl.abort(); } catch (err) { /* 已结束 */ } }
    var ctrl = new AbortController();
    var seq = ++ch.seq;
    ch.ctrl = ctrl;
    return Promise.resolve()
      .then(function () { return invoke(ctrl.signal); })
      .then(function (data) {
        if (seq !== ch.seq) return false;   /* 已有更新的请求在路上，丢弃本次结果 */
        ch.ctrl = null;
        onOk(data);
        return true;
      }, function (err) {
        if (seq !== ch.seq || isAbort(err)) return false;
        ch.ctrl = null;
        onErr(err);
        return false;
      });
  }

  /* ================= 工作台历史（撤销 / 重做） ================= */
  var past = [];
  var future = [];

  function commitWorkbench(label, mutate) {
    past.push({ label: label, compare: S.compare.slice(), plan: S.plan ? clone(S.plan) : null });
    if (past.length > HISTORY_LIMIT) past.shift();
    future.length = 0;
    mutate();
    save();
    App.render.syncHistory();
  }
  function applySnapshot(entry) {
    var planChanged = !sameJson(entry.plan, S.plan);
    S.compare = entry.compare.slice();
    if (entry.plan) S.plan = clone(entry.plan);
    save();
    App.render.syncHistory();
    App.render.syncCompare();
    App.render.syncEstimatorControls();
    if (planChanged) refreshPlan();
  }

  /* ================= 数据加载 ================= */
  function collectIndexes(data) {
    (data.projects || []).forEach(function (p) { S.ui.projectIndex[p.id] = p; });
    (data.articles || []).forEach(function (a) { S.ui.articleIndex[a.id] = a; });
    var seen = S.ui.vocab;
    (data.projects || []).forEach(function (p) { (p.tags || []).forEach(function (t) { if (seen.indexOf(t) === -1) seen.push(t); }); });
    (data.articles || []).forEach(function (a) { (a.tags || []).forEach(function (t) { if (seen.indexOf(t) === -1) seen.push(t); }); });
  }

  function refreshCatalog() {
    var q = S.query;
    S.catalog.loading = true;
    S.catalog.error = '';
    App.render.setCatalogBusy(true);
    return run(channels.catalog, function (signal) {
      return api.queryCatalog({
        query: q.text,
        category: q.category,
        sortBy: q.sortBy,
        favoritesOnly: q.favoritesOnly,
        favoriteIds: S.favorites.slice()
      }, { signal: signal });
    }, function (data) {
      S.catalog.loading = false;
      S.catalog.projects = data.projects || [];
      S.catalog.articles = data.articles || [];
      collectIndexes(data);
      App.render.renderCatalog();
    }, function (err) {
      S.catalog.loading = false;
      S.catalog.error = (err && err.message) || '检索失败，请重试。';
      App.render.renderCatalog();
    });
  }

  function refreshPlan() {
    if (!S.plan) return Promise.resolve(false);
    S.planLoading = true;
    S.planError = '';
    App.render.setPlanBusy(true);
    return run(channels.plan, function (signal) {
      return api.evaluatePlan({
        modeId: S.plan.modeId,
        addonIds: S.plan.addonIds.slice(),
        scaleId: S.plan.scaleId,
        startWeek: S.plan.startWeek
      }, { signal: signal });
    }, function (data) {
      S.planLoading = false;
      S.planResult = data;
      App.render.renderPlanResult();
    }, function (err) {
      S.planLoading = false;
      S.planError = (err && err.message) || '测算失败，请重试。';
      App.render.renderPlanError();
    });
  }

  function loadDetail(type, id) {
    S.detail.loading = true;
    S.detail.error = '';
    App.render.renderDetailLoading();
    return run(channels.detail, function (signal) {
      return api.getDetail({ type: type, id: id }, { signal: signal });
    }, function (data) {
      S.detail.loading = false;
      S.detail.item = data.item;
      S.detail.type = data.type;
      S.detail.id = data.item.id;
      if (data.type === 'project') S.ui.projectIndex[data.item.id] = data.item;
      else S.ui.articleIndex[data.item.id] = data.item;
      App.render.renderDetail();
    }, function (err) {
      S.detail.loading = false;
      S.detail.error = (err && err.message) || '内容加载失败。';
      App.render.renderDetailError();
    });
  }

  /* ================= 表单校验 ================= */
  var EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;

  function validateField(field, value) {
    var v = String(value || '').trim();
    if (field === 'name') return v.length >= 1 && v.length <= 60 ? '' : '请填写姓名或团队称呼（1～60 字）。';
    if (field === 'email') return EMAIL_RE.test(v) ? '' : '请填写格式正确的回复邮箱地址。';
    if (field === 'message') return v.length >= 10 && v.length <= 500 ? '' : '合作留言需在 10～500 字之间（当前 ' + v.length + ' 字）。';
    return '';
  }

  /** 把方案摘要写成留言里的一行；已存在同标记行时原地替换，绝不覆盖访客手写内容。 */
  function mergeBlock(message, block) {
    var lines = String(message || '').split('\n');
    for (var i = 0; i < lines.length; i++) {
      if (lines[i].indexOf(PLAN_MARK) === 0) { lines[i] = block; return lines.join('\n'); }
    }
    var body = lines.join('\n').replace(/\s+$/, '');
    return body ? body + '\n\n' + block : block;
  }

  function buildPlanBlock(result, compareIds) {
    var parts = [];
    if (compareIds.length) parts.push('参考对比：' + compareIds.map(titleOf).join(' / '));
    parts.push('意向排期：' + result.modeLabel + '｜' + result.startWeekLabel + '启动，共 ' + result.totalWeeks +
      ' 周，参考预算 ' + result.budgetMinK + 'k–' + result.budgetMaxK + 'k');
    return PLAN_MARK + parts.join('；');
  }

  function legacyCopy(text) {
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.cssText = 'position:fixed;top:-1000px;left:-1000px;opacity:0';
    var prev = document.activeElement;
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); } catch (err) { /* 忽略：保留按钮反馈即可 */ }
    document.body.removeChild(ta);
    if (prev && typeof prev.focus === 'function') prev.focus({ preventScroll: true });
  }

  /* ================= 业务动作 ================= */
  var A = {};

  A.toggleTheme = function () {
    S.theme = S.theme === 'dark' ? 'light' : 'dark';
    save();
    App.applyTheme();
    App.render.syncTheme();
  };

  A.toggleFavorite = function (id) {
    var i = S.favorites.indexOf(id);
    if (i === -1) S.favorites.push(id); else S.favorites.splice(i, 1);
    save();
    App.render.syncCardButtons();
    App.render.syncFavoritesCount();
    if (S.query.favoritesOnly) refreshCatalog();
  };

  A.toggleCompare = function (id) {
    var i = S.compare.indexOf(id);
    if (i !== -1) {
      commitWorkbench('移出对比：' + titleOf(id), function () { S.compare.splice(i, 1); });
    } else if (S.compare.length >= MAX_COMPARE) {
      App.render.toast('对比篮最多同时放 ' + MAX_COMPARE + ' 份方案，先移出一份再添加。');
      return;
    } else {
      commitWorkbench('加入对比：' + titleOf(id), function () { S.compare.push(id); });
    }
    if (!S.compare.length) S.ui.compareOpen = false;
    App.render.syncCompare();
  };

  A.removeCompare = function (id) {
    var i = S.compare.indexOf(id);
    if (i === -1) return;
    commitWorkbench('移出对比：' + titleOf(id), function () { S.compare.splice(i, 1); });
    if (!S.compare.length) S.ui.compareOpen = false;
    App.render.syncCompare();
  };

  A.clearCompare = function () {
    if (!S.compare.length) return;
    commitWorkbench('清空对比篮', function () { S.compare = []; });
    S.ui.compareOpen = false;
    App.render.syncCompare();
  };

  A.openCompare = function () {
    if (!S.compare.length) { App.render.toast('对比篮还是空的，先在项目卡片上点「加入对比」。'); return; }
    S.ui.compareOpen = true;
    S.ui.compareTrigger = document.activeElement;
    App.render.renderComparePanel();
    App.render.focusComparePanel();
  };

  A.closeCompare = function () {
    if (!S.ui.compareOpen) return;
    S.ui.compareOpen = false;
    App.render.renderComparePanel();
    App.render.restoreCompareFocus();
  };

  A.setQueryText = function (text) {
    if (S.query.text === text) return;
    S.query.text = text;
    saveSoon();
    App.render.syncSearchField();
    refreshCatalog();
  };

  A.setCategory = function (id) {
    if (S.query.category === id) return;
    S.query.category = id;
    save();
    App.render.syncFilterControls();
    refreshCatalog();
  };

  A.setSort = function (id) {
    if (S.query.sortBy === id) return;
    S.query.sortBy = id;
    save();
    App.render.syncFilterControls();
    refreshCatalog();
  };

  A.setFavoritesOnly = function (on) {
    if (S.query.favoritesOnly === on) return;
    S.query.favoritesOnly = on;
    save();
    App.render.syncFilterControls();
    refreshCatalog();
  };

  A.resetFilters = function () {
    S.query = { text: '', category: 'all', sortBy: 'featured', favoritesOnly: false };
    save();
    App.render.syncSearchField();
    App.render.syncFilterControls();
    refreshCatalog();
  };

  A.suggestTerm = function (term) {
    S.query = { text: term, category: 'all', sortBy: S.query.sortBy, favoritesOnly: false };
    save();
    App.render.syncSearchField();
    App.render.syncFilterControls();
    refreshCatalog();
  };

  A.setPlanField = function (field, value) {
    if (!S.plan || S.plan[field] === value) return;
    var label = field === 'modeId' ? (findBy(catalog().modes, value) || {}).label
      : field === 'scaleId' ? (findBy(catalog().scales, value) || {}).label
        : (weekById(value) || {}).label;
    var name = { modeId: '合作模式', scaleId: '业务规模', startWeek: '启动周' }[field];
    commitWorkbench('调整' + name + '：' + (label || value), function () { S.plan[field] = value; });
    App.render.syncEstimatorControls();
    refreshPlan();
  };

  A.toggleAddon = function (id) {
    var has = S.plan.addonIds.indexOf(id) !== -1;
    var label = (findBy(catalog().addons, id) || {}).label || id;
    commitWorkbench((has ? '取消模块：' : '加入模块：') + label, function () {
      S.plan.addonIds = has
        ? S.plan.addonIds.filter(function (x) { return x !== id; })
        : S.plan.addonIds.concat([id]);
    });
    App.render.syncEstimatorControls();
    refreshPlan();
  };

  A.resetPlan = function () {
    var def = S.boot && S.boot.defaultPlan;
    if (!def) return;
    if (sameJson(S.plan, def)) { App.render.toast('当前已经是默认测算配置。'); return; }
    commitWorkbench('重置为默认测算', function () { S.plan = clone(def); });
    App.render.syncEstimatorControls();
    refreshPlan();
    App.render.toast('已重置为默认测算配置，可按 Ctrl+Z 撤回。');
  };

  A.shiftToFeasible = function () {
    var r = S.planResult;
    if (!r) return;
    var target = findFeasibleStart(r.totalWeeks, r.startWeek);
    if (!target) {
      App.render.toast('近期档期内找不到连续 ' + r.totalWeeks + ' 周的空闲窗口，建议缩短周期或拆分阶段。');
      return;
    }
    if (target.week === S.plan.startWeek) { App.render.toast('当前启动周已经是可行档期。'); return; }
    var verb = target.index < weekIndex(S.plan.startWeek) ? '提前至' : '顺延至';
    commitWorkbench(verb + ' ' + target.label, function () { S.plan.startWeek = target.week; });
    App.render.syncEstimatorControls();
    refreshPlan();
    App.render.toast('已' + verb + ' ' + target.label + '，可按 Ctrl+Z 撤回。');
  };

  A.applyToContact = async function () {
    var r = S.planResult;
    if (!r) { App.render.toast('测算结果尚未就绪，请稍候再试。'); return; }
    var note = '';
    if (r.conflict.hasConflict) {
      var target = findFeasibleStart(r.totalWeeks, r.startWeek);
      if (target && target.week !== S.plan.startWeek) {
        var verb = target.index < weekIndex(S.plan.startWeek) ? '提前' : '顺延';
        commitWorkbench(verb + '至 ' + target.label, function () { S.plan.startWeek = target.week; });
        App.render.syncEstimatorControls();
        await refreshPlan();
        note = '原排期撞上已约满周次，已自动' + verb + '至 ' + target.label + '。';
      }
    }
    r = S.planResult;
    if (!r || r.conflict.hasConflict) { App.render.toast('当前排期仍有忙碌周冲突，请先在规划台调整。'); return; }
    var ids = S.compare.slice();
    S.applied = { plan: clone(S.plan), compareIds: ids, block: buildPlanBlock(r, ids) };
    S.form.message = mergeBlock(S.form.message, S.applied.block);
    save();
    App.render.renderApplied();
    App.render.syncFormFields();
    App.render.toast(note + '已把' + (ids.length ? ids.length + ' 份对比项目与' : '') + '排期方案带入咨询单。');
    App.render.scrollToContact();
  };

  A.resolveConflictAndReapply = async function () {
    var r = S.planResult;
    if (!r) return false;
    var target = findFeasibleStart(r.totalWeeks, r.startWeek);
    if (!target) return false;
    if (target.week !== S.plan.startWeek) {
      commitWorkbench('顺延至 ' + target.label, function () { S.plan.startWeek = target.week; });
      App.render.syncEstimatorControls();
      await refreshPlan();
    }
    var now = S.planResult;
    if (!now || now.conflict.hasConflict) return false;
    var ids = S.compare.slice();
    S.applied = { plan: clone(S.plan), compareIds: ids, block: buildPlanBlock(now, ids) };
    S.form.message = mergeBlock(S.form.message, S.applied.block);
    save();
    App.render.renderApplied();
    App.render.syncFormFields();
    return true;
  };

  A.setFormField = function (field, value) {
    S.form[field] = value;
    var sub = S.submit, errs = sub.errors;
    var msg = validateField(field, value);
    if (errs[field]) {
      errs[field] = msg;
      if (!msg && !errs.name && !errs.email && !errs.message && sub.kind === 'error') {
        sub.banner = ''; sub.field = ''; sub.kind = '';
      }
      App.render.renderFormErrors();
    } else if (sub.kind === 'error' && sub.field === field && !msg) {
      sub.banner = ''; sub.field = ''; sub.kind = '';
      App.render.renderFormErrors();
    }
    if (field === 'message') App.render.syncCounter();
    saveSoon();
  };

  A.submit = async function () {
    var sub = S.submit;
    if (sub.busy) return;
    var name = S.form.name.trim(), email = S.form.email.trim(), message = S.form.message.trim();
    var errs = { name: validateField('name', name), email: validateField('email', email), message: validateField('message', message) };
    sub.errors = errs;
    var bad = ['name', 'email', 'message'].filter(function (f) { return errs[f]; });
    if (bad.length) {
      sub.kind = 'error';
      sub.field = bad[0];
      sub.banner = '还有 ' + bad.length + ' 处需要修改，改对后对应错误会即时消失。';
      App.render.renderFormErrors();
      App.render.focusField(bad[0]);
      return;
    }
    var key = [name, email, message, S.applied ? S.applied.block : ''].join('\u0001');
    if (sub.receipt && key === sub.lastKey) {
      App.render.toast('该咨询单已提交（' + sub.receipt.inquiryId + '），修改内容后可再次提交。');
      App.render.flashReceipt();
      return;
    }
    var body = { name: name, email: email, message: message };
    if (S.applied) {
      body.comparedProjectIds = S.applied.compareIds.slice();
      body.planSnapshot = clone(S.applied.plan);
    }
    sub.busy = true; sub.kind = ''; sub.banner = ''; sub.field = '';
    App.render.renderFormErrors();
    App.render.renderSubmitState();

    var attempt = 0, err = null, shifted = false;
    while (attempt < 3) {
      attempt++;
      try {
        var res = await api.submitInquiry(body, {});
        sub.busy = false;
        sub.receipt = res; sub.lastKey = key; sub.kind = ''; sub.banner = ''; sub.field = '';
        save();
        App.render.renderFormErrors();
        App.render.renderSubmitState();
        App.render.renderReceipt();
        return;
      } catch (e) {
        err = e;
        if (e && e.code === 'SERVICE_BUSY' && attempt < 3) {
          sub.kind = 'status';
          sub.banner = '网关瞬时繁忙（503），填写内容已保留，正在自动重试…';
          App.render.renderFormErrors();
          await wait(520);
          continue;
        }
        if (e && e.code === 'SCHEDULE_CONFLICT' && !shifted && attempt < 3) {
          shifted = true;
          if (await A.resolveConflictAndReapply()) {
            body.planSnapshot = clone(S.applied.plan);
            sub.kind = 'status';
            sub.banner = '所选排期撞上忙碌周，已顺延至可行档期并重试…';
            App.render.renderFormErrors();
            continue;
          }
        }
        break;
      }
    }
    sub.busy = false;
    sub.kind = 'error';
    sub.field = (err && err.field) || '';
    sub.banner = (err && err.message) || '提交失败，请稍后重试。';
    if (err && err.code === 'VALIDATION_ERROR' && err.field) sub.errors[err.field] = err.message;
    App.render.renderFormErrors();
    App.render.renderSubmitState();
  };

  A.copyReceipt = function () {
    var sub = S.submit;
    if (!sub.receipt) return;
    App.render.setCopyState('copied');
    clearTimeout(copyTimer);
    copyTimer = setTimeout(function () { App.render.setCopyState('idle'); }, 2000);
    var text = sub.receipt.formattedSummary;
    if (global.navigator && global.navigator.clipboard && global.navigator.clipboard.writeText) {
      global.navigator.clipboard.writeText(text).catch(function () { legacyCopy(text); });
    } else {
      legacyCopy(text);
    }
  };
  var copyTimer = null;

  A.undo = function () {
    if (!past.length) { App.render.toast('暂无可撤销的工作台操作。'); return; }
    var entry = past.pop();
    future.push({ label: entry.label, compare: S.compare.slice(), plan: S.plan ? clone(S.plan) : null });
    applySnapshot(entry);
    App.render.toast('已撤销：' + entry.label);
  };

  A.redo = function () {
    if (!future.length) { App.render.toast('暂无可重做的操作。'); return; }
    var entry = future.pop();
    past.push({ label: entry.label, compare: S.compare.slice(), plan: S.plan ? clone(S.plan) : null });
    applySnapshot(entry);
    App.render.toast('已重做：' + entry.label);
  };

  A.openDetail = function (type, id, trigger) {
    if (trigger) S.ui.detailTrigger = trigger;
    if (S.route.view === 'list') S.ui.listScrollY = global.scrollY || global.pageYOffset || 0;
    App.navigate('#/' + type + '/' + id);
  };

  /**
   * 返回列表：同步切回列表视图并原地替换哈希。
   * 不调用 history.back()（在点击回调里可能被浏览器忽略，且深链场景会误退到站外），
   * 浏览器自带的后退/前进仍由 hashchange/popstate 驱动，行为一致。
   */
  A.backToList = function () {
    if (S.route.view === 'list') return;
    S.route = { view: 'list', type: '', id: '' };
    App.replaceHash('#/');
    App.render.showListView();
  };

  A.bootstrap = function () {
    return run(channels.boot, function (signal) { return api.getBootstrap({ signal: signal }); },
      function (data) {
        S.boot = data;
        S.plan = normalizePlan(S.plan || data.defaultPlan, data);
        if (!findBy(data.categories, S.query.category)) S.query.category = 'all';
        if (!findBy(data.sortOptions, S.query.sortBy)) S.query.sortBy = 'featured';
        App.render.renderHero();
        App.render.renderFilterControls();
        App.render.renderEstimatorControls();
      },
      function (err) {
        S.bootError = (err && err.message) || '初始化失败';
        App.render.renderBootError();
      });
  };

  A.removeApplied = function () {
    if (!S.applied) return;
    S.applied = null;
    S.form.message = String(S.form.message || '').split('\n')
      .filter(function (line) { return line.indexOf(PLAN_MARK) !== 0; })
      .join('\n').replace(/\n{3,}/g, '\n\n').replace(/^\s+|\s+$/g, '');
    save();
    App.render.renderApplied();
    App.render.syncFormFields();
    App.render.toast('已移除带入的方案摘要，你写的内容保持不变。');
  };

  /* ================= 导出 ================= */
  var App = (global.LincheApp = {
    api: api,
    state: S,
    actions: A,
    render: {},
    channels: channels,
    history: {
      canUndo: function () { return past.length > 0; },
      canRedo: function () { return future.length > 0; },
      undoLabel: function () { return past.length ? past[past.length - 1].label : ''; },
      redoLabel: function () { return future.length ? future[future.length - 1].label : ''; }
    },
    MAX_COMPARE: MAX_COMPARE,
    PLAN_MARK: PLAN_MARK,
    $: $, $$: $$, el: el, svgEl: svgEl, icon: icon,
    clamp: clamp, clone: clone, isAbort: isAbort, sameJson: sameJson, wait: wait,
    load: load, save: save, saveSoon: saveSoon,
    catalog: catalog, findBy: findBy, titleOf: titleOf, weekById: weekById, weekIndex: weekIndex,
    findFeasibleStart: findFeasibleStart, validateField: validateField,
    refreshCatalog: refreshCatalog, refreshPlan: refreshPlan, loadDetail: loadDetail,
    applyTheme: function () {
      document.documentElement.setAttribute('data-theme', S.theme);
    }
  });
})(typeof window !== 'undefined' ? window : globalThis);

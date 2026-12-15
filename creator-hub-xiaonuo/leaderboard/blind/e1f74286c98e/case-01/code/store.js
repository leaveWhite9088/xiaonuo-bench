/* store.js — 工作台单一状态源：持久化、撤销/重做历史、变更分发，以及对接 mock_backend 的独立异步通道 */
(function (LC) {
  'use strict';
  const { local, loadJSON, createChannel, pick } = LC.core;

  const KEY_STATE = 'linche.state.v1';
  const KEY_FORM = 'linche.form.v1';
  const COMPARE_MAX = 3;
  /* 参与「撤销 / 重做」的工作台切片；搜索词、表单草稿、主题刻意不在其中，避免误撤访客敲的字 */
  const WB = ['favorites', 'compare', 'plan', 'category', 'sortBy', 'favoritesOnly'];
  const api = () => window.LincheMockAPI;

  const state = {
    favorites: [],
    compare: [],
    plan: null,
    category: null,
    sortBy: null,
    favoritesOnly: false,
    query: '',
    theme: document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light',
    form: { name: '', email: '', message: '' },
    applied: null, // 已带入咨询单的方案快照 { signature, comparedIds, planSnapshot, summary, line }
  };
  /* 运行期数据：来自接口的字典与结果缓存，不进撤销历史 */
  const rt = {
    boot: null, catalog: null, tags: [], cache: new Map(),
    plan: null, planSig: '', planPromise: null, receipt: null, submitting: false,
  };
  const undoStack = [];
  const redoStack = [];
  const listeners = new Map();

  const on = (events, fn) => events.split(' ').forEach((e) => {
    if (!listeners.has(e)) listeners.set(e, new Set());
    listeners.get(e).add(fn);
  });
  const emit = (event, payload) => { (listeners.get(event) || []).forEach((fn) => fn(payload)); };
  const idsOf = (list) => (Array.isArray(list) ? list.filter((v) => typeof v === 'string') : []);
  const proj = (id) => rt.cache.get(id);
  const short = (p) => (p && (p.tags[0] || p.title)) || '方案';
  const signature = () => JSON.stringify([state.compare, state.plan]);

  /* ---------- 持久化 ---------- */
  function persist() {
    local.set(KEY_STATE, JSON.stringify(pick(state, [...WB, 'query', 'theme'])));
    local.set(KEY_FORM, JSON.stringify({ form: state.form, applied: state.applied }));
  }

  function hydrate() {
    const s = loadJSON(local.get(KEY_STATE)) || {};
    const f = loadJSON(local.get(KEY_FORM)) || {};
    const draft = f.form && typeof f.form === 'object' ? f.form : {};
    state.category = typeof s.category === 'string' ? s.category : null;
    state.sortBy = typeof s.sortBy === 'string' ? s.sortBy : null;
    state.query = typeof s.query === 'string' ? s.query.slice(0, 80) : '';
    state.favoritesOnly = s.favoritesOnly === true;
    state.favorites = idsOf(s.favorites);
    state.compare = idsOf(s.compare).slice(0, COMPARE_MAX);
    state.plan = s.plan && typeof s.plan.modeId === 'string' ? { ...s.plan, addonIds: idsOf(s.plan.addonIds) } : null;
    for (const k of ['name', 'email', 'message']) state.form[k] = typeof draft[k] === 'string' ? draft[k] : '';
    const a = f.applied;
    state.applied = a && a.planSnapshot && typeof a.summary === 'string'
      ? { signature: a.signature, comparedIds: idsOf(a.comparedIds), planSnapshot: { ...a.planSnapshot }, summary: a.summary, line: typeof a.line === 'string' ? a.line : '' }
      : null;
  }

  /** 字典到达后逐项校验本地恢复的枚举值，与后端字典脱节的项各自回落到接口默认值，合法项保留 */
  function reconcile(boot) {
    const cat = boot.plannerCatalog;
    const d = boot.defaultPlan;
    const p = state.plan;
    const known = (list, id) => list.some((x) => x.id === id);
    const pickOr = (list, id, fallback) => (known(list, id) ? id : known(list, fallback) ? fallback : list[0].id);
    const openWeek = (id) => cat.calendarWeeks.some((w) => w.week === id && w.selectableAsStart);
    const addons = p ? idsOf(p.addonIds).filter((id) => known(cat.addons, id)) : idsOf(d.addonIds);
    state.category = pickOr(boot.categories, state.category, boot.categories[0].id);
    state.sortBy = pickOr(boot.sortOptions, state.sortBy, boot.sortOptions[0].id);
    state.plan = {
      modeId: pickOr(cat.modes, p && p.modeId, d.modeId),
      addonIds: cat.addons.filter((a) => addons.includes(a.id)).map((a) => a.id),
      scaleId: pickOr(cat.scales, p && p.scaleId, d.scaleId),
      startWeek: [p && p.startWeek, d.startWeek].find(openWeek) || cat.calendarWeeks.find((w) => w.selectableAsStart).week,
    };
    persist();
  }

  /* ---------- 撤销 / 重做：对工作台切片做整体快照 ---------- */
  const snap = () => JSON.stringify(pick(state, WB));
  function emitChange(before) {
    const b = JSON.parse(before);
    const diff = {};
    for (const k of WB) if (JSON.stringify(b[k]) !== JSON.stringify(state[k])) diff[k] = true;
    emit('change', diff);
  }
  /** 记录一次可撤销的工作台操作；patch 为发生变化的工作台切片 */
  function commit(label, patch) {
    const before = snap();
    Object.assign(state, patch);
    const after = snap();
    if (before === after) return false;
    undoStack.push({ label, wb: before });
    redoStack.length = 0;
    persist();
    emitChange(before);
    return true;
  }
  function travel(from, to) {
    const entry = from.pop();
    if (!entry) return null;
    const before = snap();
    to.push({ label: entry.label, wb: before });
    Object.assign(state, JSON.parse(entry.wb));
    persist();
    emitChange(before);
    return entry.label;
  }
  /** 下一步撤销 / 重做将回放的操作名；栈空时为空串 */
  const peek = (stack) => (stack.length ? stack[stack.length - 1].label : '');
  const undo = () => travel(undoStack, redoStack);
  const redo = () => travel(redoStack, undoStack);
  const nextUndo = () => peek(undoStack);
  const nextRedo = () => peek(redoStack);

  /* ---------- 异步通道：目录 / 排期 / 详情各自独立，提交单独加在途锁 ---------- */
  const catalogCh = createChannel();
  const planCh = createChannel();
  const detailCh = createChannel();

  async function loadCatalog() {
    emit('catalog:loading', true);
    const params = {
      query: state.query, category: state.category, sortBy: state.sortBy,
      favoritesOnly: state.favoritesOnly, favoriteIds: state.favorites,
    };
    const res = await catalogCh.run((signal) => api().queryCatalog(params, { signal }));
    if (res.stale) return; // 已被更新的请求顶替：保持 loading 态，由新请求落定后收尾
    emit('catalog:loading', false);
    if (!res.ok) { emit('catalog:error', res.err); return; }
    rt.catalog = res.data;
    res.data.projects.forEach((p) => rt.cache.set(p.id, p));
    const broad = !params.query.trim() && params.category === rt.boot.categories[0].id && !params.favoritesOnly;
    if (broad) {
      rt.tags = [...new Set([...res.data.projects, ...res.data.articles].flatMap((x) => x.tags))];
      // 全量目录到手后清掉本地残留的失效 ID，并通知视图同步收藏态与对比篮
      const alive = new Set(res.data.projects.map((x) => x.id));
      const favorites = state.favorites.filter((id) => alive.has(id));
      const compare = state.compare.filter((id) => alive.has(id));
      if (favorites.length !== state.favorites.length || compare.length !== state.compare.length) {
        state.favorites = favorites;
        state.compare = compare;
        persist();
        emit('change', { favorites: true, compare: true });
      }
    }
    emit('catalog:data');
  }

  function evaluate() {
    const sig = JSON.stringify(state.plan);
    emit('plan:loading', true);
    rt.planPromise = planCh.run((signal) => api().evaluatePlan({ ...state.plan, addonIds: [...state.plan.addonIds] }, { signal })).then((res) => {
      if (res.stale) return;
      rt.planSig = sig; // 出错时也视为“已落定”：保留上一次结果并提示，避免等待方死循环
      if (res.ok) { rt.plan = res.data; emit('plan:data'); } else emit('plan:error', res.err);
    });
    return rt.planPromise;
  }
  /** 等与当前配置对应的那次测算落定（期间又被新测算顶替则继续等），再返回结果 */
  async function settledPlan() {
    while (rt.planSig !== JSON.stringify(state.plan)) await (rt.planPromise || evaluate());
    return rt.plan;
  }

  const loadDetail = (type, id) => detailCh.run((signal) => api().getDetail({ type, id }, { signal }));
  const cancelDetail = () => detailCh.cancel();

  async function submit(payload) {
    if (rt.submitting) return { ok: false, err: { code: 'DUPLICATE_SUBMIT', message: '' } };
    rt.submitting = true;
    emit('submit:loading', true);
    try {
      rt.receipt = await api().submitInquiry(payload);
      return { ok: true, data: rt.receipt };
    } catch (err) {
      return { ok: false, err };
    } finally {
      rt.submitting = false;
      emit('submit:loading', false);
    }
  }

  /** 基于接口返回的忙闲日历，就近寻找能完整容纳当前周期的启动周：优先顺延，其次提前 */
  function findFeasibleStart() {
    const weeks = rt.boot.plannerCatalog.calendarWeeks;
    const total = rt.plan ? rt.plan.totalWeeks : 0;
    const cur = weeks.findIndex((w) => w.week === state.plan.startWeek);
    const fits = (i) => i >= 0 && i < weeks.length && weeks[i].selectableAsStart
      && i + total <= weeks.length && weeks.slice(i, i + total).every((w) => !w.busy);
    for (let i = cur + 1; i < weeks.length; i++) if (fits(i)) return { week: weeks[i], earlier: false };
    for (let i = cur - 1; i >= 0; i--) if (fits(i)) return { week: weeks[i], earlier: true };
    return null;
  }

  /* ---------- 工作台动作 ---------- */
  function toggleFavorite(id) {
    const on = state.favorites.includes(id);
    commit((on ? '取消收藏「' : '收藏「') + short(proj(id)) + '」', { favorites: on ? state.favorites.filter((x) => x !== id) : [...state.favorites, id] });
  }
  /** 返回 full 表示对比篮已满、本次未加入 */
  function toggleCompare(id) {
    const on = state.compare.includes(id);
    if (!on && state.compare.length >= COMPARE_MAX) return 'full';
    commit((on ? '移出对比「' : '加入对比「') + short(proj(id)) + '」', { compare: on ? state.compare.filter((x) => x !== id) : [...state.compare, id] });
    return on ? 'removed' : 'added';
  }
  const clearCompare = () => commit('清空对比篮', { compare: [] });
  const setPlan = (label, patch) => commit(label, { plan: { ...state.plan, ...patch } });

  function setQuery(value) {
    const next = String(value || '').slice(0, 80);
    if (next === state.query) return Promise.resolve();
    state.query = next;
    persist();
    return loadCatalog();
  }
  function setTheme(theme) {
    state.theme = theme;
    document.documentElement.setAttribute('data-theme', theme);
    persist();
  }
  const setField = (name, value) => { state.form[name] = value; persist(); };
  const setApplied = (applied) => { state.applied = applied; persist(); };
  function resetForm() {
    state.form = { name: '', email: '', message: '' };
    state.applied = null;
    persist();
  }

  LC.store = {
    state, rt, COMPARE_MAX, api, on,
    hydrate, reconcile,
    commit, undo, redo, nextUndo, nextRedo,
    loadCatalog, evaluate, settledPlan, loadDetail, cancelDetail, submit, findFeasibleStart,
    toggleFavorite, toggleCompare, clearCompare, setPlan,
    setQuery, setTheme, setField, setApplied, resetForm,
    proj, short, signature,
  };
})(window.LC = window.LC || {});

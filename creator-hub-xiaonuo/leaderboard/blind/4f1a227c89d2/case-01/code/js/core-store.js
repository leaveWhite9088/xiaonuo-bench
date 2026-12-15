/* =====================================================================
   core-store.js —— 全局状态 / 工作台历史栈 / 本地持久化
   职责：
     1. 唯一的全局状态容器（state），视图层只读不写；
     2. 工作台「撤销 / 重做」历史栈：跨模块统一快照
        （对比篮 + 排期配置 + 收藏），而不是只覆盖单一局部模块；
     3. localStorage 持久化：收藏、对比篮、排期配置、主题偏好、未提交表单草稿；
        sessionStorage 记忆列表滚动位置，供返回时精确归位。
   ===================================================================== */
(function (global) {
  'use strict';

  var Linche = global.Linche || (global.Linche = {});
  var KEY = 'linche.v1.';
  var MAX_HISTORY = 60;

  /* ---------- 安全的本地存储访问（fil<REDACTED_PATH> 下个别环境可能禁用） ---------- */
  var memoryStore = {};

  function readRaw(store, key) {
    try { return store.getItem(key); } catch (e) { return Object.prototype.hasOwnProperty.call(memoryStore, key) ? memoryStore[key] : null; }
  }
  function writeRaw(store, key, value) {
    try { store.setItem(key, value); return true; } catch (e) { memoryStore[key] = value; return false; }
  }
  function readJSON(key, fallback) {
    var raw = readRaw(global.localStorage, KEY + key);
    if (!raw) return fallback;
    try { return JSON.parse(raw); } catch (e) { return fallback; }
  }
  function writeJSON(key, value) {
    return writeRaw(global.localStorage, KEY + key, JSON.stringify(value));
  }

  var Store = {
    state: {
      ready: false,
      bootstrap: null,

      /* 检索条件（刷新后保留，方便访客继续沿用上次的筛选上下文） */
      filters: { query: '', category: 'all', sortBy: 'featured', favoritesOnly: false },

      /* 目录数据 */
      catalog: { projects: [], articles: [], pending: false, error: null, loaded: false },

      /* 全量项目索引：即使被筛选条件过滤掉，对比篮与方案摘要仍能取到标题 */
      projectIndex: {},

      /* 工作台状态 */
      favorites: [],
      compare: [],
      plan: { modeId: 'diag', addonIds: [], scaleId: 'standard', startWeek: '2026-W49' },
      planResult: null,
      planPending: false,

      /* 详情视图 */
      detail: { type: null, id: null, item: null, pending: false, error: null },

      /* 当前路由 */
      route: { name: 'catalog', id: null },

      /* 合作咨询表单 */
      contact: { name: '', email: '', message: '', appliedBlock: null, appliedMeta: null },
      submit: { phase: 'idle', error: null, field: null, retryable: false, busy: false },
      receipt: null,

      /* 主题 */
      theme: 'light'
    },

    /* ---------- 事件订阅 ---------- */
    _listeners: {},

    on: function (topic, fn) {
      (this._listeners[topic] = this._listeners[topic] || []).push(fn);
      return this;
    },

    emit: function (topic, payload) {
      var fns = this._listeners[topic] || [];
      for (var i = 0; i < fns.length; i++) {
        try { fns[i](payload); } catch (e) { if (global.console) console.error(e); }
      }
    },

    /** 把检索到的项目登记进全量索引，供对比篮与方案摘要取用 */
    rememberProjects: function (list) {
      var idx = this.state.projectIndex;
      (list || []).forEach(function (p) { if (p && p.id) idx[p.id] = p; });
    },

    /* ---------- 持久化 ---------- */
    persistFavorites: function () { writeJSON('favorites', this.state.favorites); },
    persistCompare: function () { writeJSON('compare', this.state.compare); },
    persistPlan: function () {
      writeJSON('plan', {
        modeId: this.state.plan.modeId,
        addonIds: this.state.plan.addonIds,
        scaleId: this.state.plan.scaleId,
        startWeek: this.state.plan.startWeek
      });
    },
    persistFilters: function () { writeJSON('filters', this.state.filters); },
    persistContact: function () { writeJSON('contact', this.state.contact); },
    persistReceipt: function () { writeJSON('receipt', this.state.receipt); },
    persistTheme: function (t) { writeRaw(global.localStorage, KEY + 'theme', t); },

    loadPersisted: function () {
      var s = this.state;
      var fav = readJSON('favorites', []);
      var cmp = readJSON('compare', []);
      var plan = readJSON('plan', null);
      var filters = readJSON('filters', null);
      var contact = readJSON('contact', null);
      var theme = readRaw(global.localStorage, KEY + 'theme');

      s.favorites = Array.isArray(fav) ? fav.slice() : [];
      s.compare = Array.isArray(cmp) ? cmp.slice(0, 3) : [];
      if (plan && typeof plan === 'object') {
        s.plan = {
          modeId: typeof plan.modeId === 'string' ? plan.modeId : 'diag',
          addonIds: Array.isArray(plan.addonIds) ? plan.addonIds.slice() : [],
          scaleId: typeof plan.scaleId === 'string' ? plan.scaleId : 'standard',
          startWeek: typeof plan.startWeek === 'string' ? plan.startWeek : '2026-W49'
        };
      }
      if (filters && typeof filters === 'object') {
        s.filters = {
          query: typeof filters.query === 'string' ? filters.query : '',
          category: typeof filters.category === 'string' ? filters.category : 'all',
          sortBy: typeof filters.sortBy === 'string' ? filters.sortBy : 'featured',
          favoritesOnly: Boolean(filters.favoritesOnly)
        };
      }
      var receipt = readJSON('receipt', null);
      if (receipt && typeof receipt === 'object' && receipt.inquiryId) {
        s.receipt = receipt;
      }
      if (contact && typeof contact === 'object') {
        s.contact = {
          name: typeof contact.name === 'string' ? contact.name : '',
          email: typeof contact.email === 'string' ? contact.email : '',
          message: typeof contact.message === 'string' ? contact.message : '',
          appliedBlock: typeof contact.appliedBlock === 'string' ? contact.appliedBlock : null,
          appliedMeta: contact.appliedMeta && typeof contact.appliedMeta === 'object' ? contact.appliedMeta : null
        };
      }
      if (theme === 'dark' || theme === 'light') {
        s.theme = theme;
        document.documentElement.setAttribute('data-theme', theme);
      }
    },

    /* ---------- 滚动位置记忆（sessionStorage，刷新后同样可恢复） ---------- */
    saveScroll: function (key, y) {
      try { global.sessionStorage.setItem(KEY + 'scroll.' + key, String(Math.round(y))); } catch (e) { /* 忽略 */ }
    },
    readScroll: function (key) {
      try {
        var raw = global.sessionStorage.getItem(KEY + 'scroll.' + key);
        return raw == null ? null : parseInt(raw, 10);
      } catch (e) { return null; }
    },

    /* ---------- 工作台历史栈：跨模块统一快照 ---------- */
    history: [],

    /** 取当前工作台状态快照（对比篮 + 排期配置 + 收藏） */
    snapshot: function () {
      return {
        compare: this.state.compare.slice(),
        plan: {
          modeId: this.state.plan.modeId,
          addonIds: this.state.plan.addonIds.slice(),
          scaleId: this.state.plan.scaleId,
          startWeek: this.state.plan.startWeek
        },
        favorites: this.state.favorites.slice()
      };
    },

    sameSnapshot: function (a, b) {
      if (!a || !b) return false;
      if (a.compare.join('|') !== b.compare.join('|')) return false;
      if (a.favorites.join('|') !== b.favorites.join('|')) return false;
      if (a.plan.modeId !== b.plan.modeId) return false;
      if (a.plan.scaleId !== b.plan.scaleId) return false;
      if (a.plan.startWeek !== b.plan.startWeek) return false;
      if (a.plan.addonIds.join('|') !== b.plan.addonIds.join('|')) return false;
      return true;
    },

    /**
     * 提交一次工作台操作：先取快照 → 执行变更 → 若确有差异则压栈。
     * 所有模块（对比篮增删、排期配置调整、收藏切换）都走同一条通道，
     * 因此撤销 / 重做天然是跨模块的。
     */
    commit: function (label, mutator) {
      var before = this.snapshot();
      mutator();
      var after = this.snapshot();
      if (this.sameSnapshot(before, after)) return false;
      this.history = this.history.slice(0, this.historyIndex + 1);
      this.history.push({ label: label, before: before, after: after });
      if (this.history.length > MAX_HISTORY) this.history.shift();
      this.historyIndex = this.history.length - 1;
      this.persistFavorites();
      this.persistCompare();
      this.persistPlan();
      this.emit('history', this.historyState());
      return true;
    },

    historyIndex: -1,

    historyState: function () {
      return {
        canUndo: this.historyIndex >= 0,
        canRedo: this.historyIndex < this.history.length - 1,
        undoLabel: this.historyIndex >= 0 ? this.history[this.historyIndex].label : '',
        redoLabel: this.historyIndex < this.history.length - 1 ? this.history[this.historyIndex + 1].label : ''
      };
    },

    applySnapshot: function (snap) {
      this.state.compare = snap.compare.slice();
      this.state.plan = {
        modeId: snap.plan.modeId,
        addonIds: snap.plan.addonIds.slice(),
        scaleId: snap.plan.scaleId,
        startWeek: snap.plan.startWeek
      };
      this.state.favorites = snap.favorites.slice();
      this.persistFavorites();
      this.persistCompare();
      this.persistPlan();
    },

    undo: function () {
      if (this.historyIndex < 0) return null;
      var entry = this.history[this.historyIndex];
      this.applySnapshot(entry.before);
      this.historyIndex -= 1;
      this.emit('history', this.historyState());
      this.emit('workbench', { reason: 'undo', label: entry.label });
      return entry;
    },

    redo: function () {
      if (this.historyIndex >= this.history.length - 1) return null;
      this.historyIndex += 1;
      var entry = this.history[this.historyIndex];
      this.applySnapshot(entry.after);
      this.emit('history', this.historyState());
      this.emit('workbench', { reason: 'redo', label: entry.label });
      return entry;
    },

    /* ---------- 常用小工具 ---------- */
    toggleFavorite: function (id) {
      var self = this;
      var idx = this.state.favorites.indexOf(id);
      var nowFavorited = idx === -1;
      this.commit(nowFavorited ? '收藏方案' : '取消收藏', function () {
        if (nowFavorited) self.state.favorites.push(id);
        else self.state.favorites.splice(idx, 1);
      });
      return nowFavorited;
    },

    toggleCompare: function (id) {
      var self = this;
      var idx = this.state.compare.indexOf(id);
      var inCompare = idx !== -1;
      if (!inCompare && this.state.compare.length >= 3) {
        return { ok: false, reason: 'full' };
      }
      this.commit(inCompare ? '移出对比篮' : '加入对比篮', function () {
        if (inCompare) self.state.compare.splice(idx, 1);
        else self.state.compare.push(id);
      });
      return { ok: true, added: !inCompare };
    },

    setPlan: function (patch, label) {
      var self = this;
      var changed = false;
      this.commit(label || '调整排期配置', function () {
        if (patch.modeId !== undefined && patch.modeId !== self.state.plan.modeId) {
          self.state.plan.modeId = patch.modeId;
          changed = true;
        }
        if (patch.scaleId !== undefined && patch.scaleId !== self.state.plan.scaleId) {
          self.state.plan.scaleId = patch.scaleId;
          changed = true;
        }
        if (patch.startWeek !== undefined && patch.startWeek !== self.state.plan.startWeek) {
          self.state.plan.startWeek = patch.startWeek;
          changed = true;
        }
        if (patch.addonIds !== undefined) {
          var a = patch.addonIds.slice().sort().join('|');
          var b = self.state.plan.addonIds.slice().sort().join('|');
          if (a !== b) { self.state.plan.addonIds = patch.addonIds.slice(); changed = true; }
        }
      });
      return changed;
    }
  };

  /* clearCompare 内部引用 self 的闭包修正 */
  var self = Store;
  Store.clearCompare = function () {
    if (!this.state.compare.length) return false;
    this.commit('清空对比篮', function () {
      self.state.compare = [];
    });
    return true;
  };

  Linche.Store = Store;
})(window);

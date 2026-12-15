/* ===========================================================
   store.js · 全局工作台状态与撤销历史栈层
   职责：
   1. 集中管理收藏 / 对比篮 / 测算配置 / 列表上下文 / 表单草稿 / 主题，
      并统一持久化到 localStorage（键名：linche-hub:v1）；
   2. 撤销历史栈只覆盖「工作台切片」（对比篮 + 测算配置），
      与输入框文字、收藏无关 —— 打字时的 Ctrl+Z 永远是原生文本撤销；
   3. 变更通过 commit() 落历史栈并广播 workbench 事件。
   =========================================================== */
(function (global) {
  "use strict";

  var LH = (global.LH = global.LH || {});
  var util = LH.util;

  var LS_KEY = "linche-hub:v1";
  var HISTORY_LIMIT = 50;

  var state = null;
  var undoStack = [];
  var redoStack = [];
  var listeners = {};
  var saveTimer = null;

  function defaults() {
    return {
      theme: null,            // null 表示跟随系统
      favorites: [],          // 项目 id 列表
      compareIds: [],         // 对比篮（≤3）
      plan: null,             // { modeId, addonIds[], scaleId, startWeek }
      listCtx: { query: "", category: "all", sortBy: "featured", favoritesOnly: false },
      contactDraft: { name: "", email: "", message: "" }
    };
  }

  function load() {
    var base = defaults();
    try {
      var raw = util.storageGet(LS_KEY);
      if (!raw) return base;
      var saved = JSON.parse(raw);
      if (!saved || typeof saved !== "object") return base;
      var merged = Object.assign(base, saved);
      // 字段级卫生校验
      if (!Array.isArray(merged.favorites)) merged.favorites = [];
      if (!Array.isArray(merged.compareIds)) merged.compareIds = [];
      if (!merged.listCtx || typeof merged.listCtx !== "object") merged.listCtx = base.listCtx;
      if (!merged.contactDraft || typeof merged.contactDraft !== "object") merged.contactDraft = base.contactDraft;
      if (merged.listCtx.favoritesOnly == null) merged.listCtx.favoritesOnly = false;
      return merged;
    } catch (e) {
      return base;
    }
  }

  function save() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(function () {
      util.storageSet(LS_KEY, JSON.stringify(state));
    }, 120);
  }

  function emit(evt) {
    (listeners[evt] || []).slice().forEach(function (fn) {
      try { fn(); } catch (e) { /* 渲染异常不阻断状态层 */ }
    });
  }

  function init() {
    state = load();
  }

  /* ---------- 工作台切片快照（对比篮 + 测算配置） ---------- */
  function snap() {
    return {
      label: "",
      compareIds: state.compareIds.slice(),
      plan: state.plan ? JSON.parse(JSON.stringify(state.plan)) : null
    };
  }

  function commit(label, mutate) {
    var before = snap();
    before.label = label || "调整工作台";
    mutate();
    undoStack.push(before);
    if (undoStack.length > HISTORY_LIMIT) undoStack.shift();
    redoStack.length = 0;
    save();
    emit("workbench");
  }

  /* ---------- 主题 ---------- */
  function getTheme() { return state.theme; }
  function setTheme(t) { state.theme = t; save(); }

  /* ---------- 收藏（不入撤销历史：属于列表偏好而非工作台方案操作） ---------- */
  function getFavorites() { return state.favorites.slice(); }
  function isFavorite(id) { return state.favorites.indexOf(id) !== -1; }
  function toggleFavorite(id) {
    var i = state.favorites.indexOf(id);
    if (i === -1) state.favorites.push(id);
    else state.favorites.splice(i, 1);
    save();
    emit("favorites");
  }

  /* ---------- 对比篮（入撤销历史） ---------- */
  function getCompareIds() { return state.compareIds.slice(); }
  function compareCount() { return state.compareIds.length; }
  function isCompared(id) { return state.compareIds.indexOf(id) !== -1; }
  function toggleCompare(id, label) {
    commit(label, function () {
      var i = state.compareIds.indexOf(id);
      if (i === -1) state.compareIds.push(id);
      else state.compareIds.splice(i, 1);
    });
  }
  function removeCompare(id, label) {
    if (state.compareIds.indexOf(id) === -1) return;
    commit(label || ("移出对比「" + id + "」"), function () {
      state.compareIds = state.compareIds.filter(function (x) { return x !== id; });
    });
  }
  function clearCompare() {
    if (!state.compareIds.length) return;
    commit("清空对比篮", function () { state.compareIds = []; });
  }
  /* 首屏数据到位后剔除已失效的对比 id（不入历史栈） */
  function sanitizeCompare(validIds) {
    var before = state.compareIds.length;
    state.compareIds = state.compareIds.filter(function (id) { return validIds.indexOf(id) !== -1; });
    if (state.compareIds.length !== before) { save(); emit("workbench"); }
  }

  /* ---------- 测算配置（入撤销历史） ---------- */
  function getPlan() { return state.plan ? JSON.parse(JSON.stringify(state.plan)) : null; }
  function ensurePlan(defaultPlan) {
    if (!state.plan || !state.plan.modeId) {
      state.plan = JSON.parse(JSON.stringify(defaultPlan));
      save();
      emit("workbench");
    }
  }
  function setPlan(patch, label) {
    commit(label || "调整测算配置", function () {
      state.plan = Object.assign(JSON.parse(JSON.stringify(state.plan || {})), patch);
    });
  }
  function resetPlan(defaultPlan, label) {
    commit(label || "重置测算配置", function () {
      state.plan = JSON.parse(JSON.stringify(defaultPlan));
    });
  }

  /* ---------- 列表上下文（不入撤销历史） ---------- */
  function getListCtx() { return Object.assign({}, state.listCtx); }
  function setListCtx(patch) {
    state.listCtx = Object.assign(state.listCtx, patch);
    save();
  }

  /* ---------- 表单草稿（不入撤销历史） ---------- */
  function getDraft() { return Object.assign({}, state.contactDraft); }
  function setDraft(patch) {
    state.contactDraft = Object.assign(state.contactDraft, patch);
    save();
  }
  function clearDraft() {
    state.contactDraft = { name: "", email: "", message: "" };
    save();
  }

  /* ---------- 撤销 / 重做 ---------- */
  function applySnapshot(s) {
    state.compareIds = s.compareIds.slice();
    state.plan = s.plan ? JSON.parse(JSON.stringify(s.plan)) : null;
    save();
    emit("workbench");
  }
  function undo() {
    if (!undoStack.length) return "";
    var s = undoStack.pop();
    redoStack.push(snap());
    applySnapshot(s);
    return s.label;
  }
  function redo() {
    if (!redoStack.length) return "";
    var s = redoStack.pop();
    undoStack.push(snap());
    applySnapshot(s);
    return s.label;
  }
  function canUndo() { return undoStack.length > 0; }
  function canRedo() { return redoStack.length > 0; }
  function undoLabel() { return undoStack.length ? undoStack[undoStack.length - 1].label : ""; }
  function redoLabel() { return redoStack.length ? redoStack[redoStack.length - 1].label : ""; }

  LH.store = {
    init: init,
    on: function (evt, fn) { (listeners[evt] = listeners[evt] || []).push(fn); },

    getTheme: getTheme, setTheme: setTheme,
    getFavorites: getFavorites, isFavorite: isFavorite, toggleFavorite: toggleFavorite,
    getCompareIds: getCompareIds, compareCount: compareCount, isCompared: isCompared,
    toggleCompare: toggleCompare, removeCompare: removeCompare, clearCompare: clearCompare, sanitizeCompare: sanitizeCompare,
    getPlan: getPlan, ensurePlan: ensurePlan, setPlan: setPlan, resetPlan: resetPlan,
    getListCtx: getListCtx, setListCtx: setListCtx,
    getDraft: getDraft, setDraft: setDraft, clearDraft: clearDraft,
    undo: undo, redo: redo, canUndo: canUndo, canRedo: canRedo, undoLabel: undoLabel, redoLabel: redoLabel
  };
})(typeof window !== "undefined" ? window : globalThis);

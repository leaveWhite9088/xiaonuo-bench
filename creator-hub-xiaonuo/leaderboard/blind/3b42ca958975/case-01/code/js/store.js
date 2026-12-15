/* ==========================================================================
 * store.js · 工作台状态、持久化与撤销/重做历史栈
 * --------------------------------------------------------------------------
 * 职责边界：
 *   1. 维护页面唯一的可变状态树（state）；
 *   2. 负责 localStorage / sessionStorage 的读写与容错（隐私模式下静默降级）；
 *   3. 维护工作台“对比篮 + 排期配置”的快照式撤销/重做栈。
 * 本文件不直接渲染 DOM，也不直接发起网络请求。
 * ========================================================================== */
(function (global) {
  "use strict";

  var KEYS = {
    theme: "linche.theme.v1",
    favorites: "linche.favorites.v1",
    compare: "linche.compare.v1",
    planner: "linche.planner.v1",
    draft: "linche.draft.v1"
  };
  var SESSION_SCROLL_KEY = "linche.listScroll.v1";
  var HISTORY_LIMIT = 60;

  function readJSON(storage, key, fallback) {
    try {
      var raw = storage.getItem(key);
      if (raw === null || raw === undefined) return fallback;
      var parsed = JSON.parse(raw);
      return parsed === null || parsed === undefined ? fallback : parsed;
    } catch (err) {
      return fallback;
    }
  }

  function writeJSON(storage, key, value) {
    try {
      storage.setItem(key, JSON.stringify(value));
      return true;
    } catch (err) {
      return false;
    }
  }

  function clone(value) {
    return JSON.parse(JSON.stringify(value));
  }

  var storedCompare = readJSON(global.localStorage, KEYS.compare, []);
  if (!Array.isArray(storedCompare)) storedCompare = [];

  var storedDraft = readJSON(global.localStorage, KEYS.draft, null);
  if (!storedDraft || typeof storedDraft !== "object") storedDraft = { name: "", email: "", message: "" };

  var state = {
    /* 首屏字典：profile / categories / sortOptions / defaultPlan / plannerCatalog */
    bootstrap: null,

    /* 目录检索状态（query/category/sortBy/favoritesOnly + 最近一次结果） */
    catalog: {
      query: "",
      category: "all",
      sortBy: "featured",
      favoritesOnly: false,
      projects: [],
      articles: [],
      loading: true,
      error: null,
      loaded: false
    },

    favorites: new Set(readJSON(global.localStorage, KEYS.favorites, [])),
    compare: storedCompare.filter(function (id) { return typeof id === "string"; }).slice(0, 3),

    /* 排期规划配置 { modeId, addonIds[], scaleId, startWeek } —— bootstrap 后校验 */
    planner: readJSON(global.localStorage, KEYS.planner, null),
    plan: null,
    planLoading: false,
    planError: null,

    /* 路由：{ name: 'home' } | { name: 'detail', type, id } */
    route: { name: "home", type: null, id: null },
    detailFromList: false,
    listScrollY: Number(readJSON(global.sessionStorage, SESSION_SCROLL_KEY, 0)) || 0,

    /* 工作台历史栈：entry = { label, snapshot } */
    undoStack: [],
    redoStack: [],

    submitting: false,
    receipt: null,

    /* 当前页面生命周期内见过的项目（供对比篮在筛选后仍能取到数据） */
    projectCache: new Map()
  };

  function snapshotPlanner(planner) {
    if (!planner) return null;
    return {
      modeId: planner.modeId,
      addonIds: Array.isArray(planner.addonIds) ? planner.addonIds.slice() : [],
      scaleId: planner.scaleId,
      startWeek: planner.startWeek
    };
  }

  function snapshotWorkbench() {
    return {
      compare: state.compare.slice(),
      planner: snapshotPlanner(state.planner)
    };
  }

  function sameSnapshot(a, b) {
    return JSON.stringify(a) === JSON.stringify(b);
  }

  function persistFavorites() {
    writeJSON(global.localStorage, KEYS.favorites, Array.from(state.favorites));
  }

  function persistCompare() {
    writeJSON(global.localStorage, KEYS.compare, state.compare);
  }

  function persistPlanner() {
    writeJSON(global.localStorage, KEYS.planner, state.planner);
  }

  function persistAll() {
    persistFavorites();
    persistCompare();
    persistPlanner();
  }

  /**
   * 提交一次工作台变更：
   *   - 若与当前快照一致，视为无操作，不污染历史栈；
   *   - 否则把变更前快照压入 undo 栈，并清空 redo 栈。
   * @returns {boolean} 是否发生了真实变更
   */
  function commitWorkbench(label, nextSnapshot) {
    var before = snapshotWorkbench();
    if (sameSnapshot(before, nextSnapshot)) return false;
    state.undoStack.push({ label: label, snapshot: before });
    if (state.undoStack.length > HISTORY_LIMIT) state.undoStack.shift();
    state.redoStack = [];
    applyWorkbench(nextSnapshot);
    return true;
  }

  function applyWorkbench(snapshot) {
    if (!snapshot) return;
    state.compare = snapshot.compare.slice(0, 3);
    state.planner = snapshotPlanner(snapshot.planner);
    persistCompare();
    persistPlanner();
  }

  function undo() {
    if (state.undoStack.length === 0) return null;
    var entry = state.undoStack.pop();
    state.redoStack.push({ label: entry.label, snapshot: snapshotWorkbench() });
    applyWorkbench(entry.snapshot);
    return entry;
  }

  function redo() {
    if (state.redoStack.length === 0) return null;
    var entry = state.redoStack.pop();
    state.undoStack.push({ label: entry.label, snapshot: snapshotWorkbench() });
    applyWorkbench(entry.snapshot);
    return entry;
  }

  function saveScroll(value) {
    state.listScrollY = Math.max(0, Number(value) || 0);
    try { global.sessionStorage.setItem(SESSION_SCROLL_KEY, String(state.listScrollY)); } catch (err) { /* noop */ }
  }

  function readDraft() {
    return {
      name: typeof storedDraft.name === "string" ? storedDraft.name : "",
      email: typeof storedDraft.email === "string" ? storedDraft.email : "",
      message: typeof storedDraft.message === "string" ? storedDraft.message : ""
    };
  }

  function saveDraft(draft) {
    storedDraft = {
      name: String((draft && draft.name) || ""),
      email: String((draft && draft.email) || ""),
      message: String((draft && draft.message) || "")
    };
    writeJSON(global.localStorage, KEYS.draft, storedDraft);
  }

  function clearDraft() {
    storedDraft = { name: "", email: "", message: "" };
    try { global.localStorage.removeItem(KEYS.draft); } catch (err) { /* noop */ }
  }

  function rememberProjects(projects) {
    (projects || []).forEach(function (project) { state.projectCache.set(project.id, project); });
  }

  function getProject(id) {
    return state.projectCache.get(id) || null;
  }

  global.LincheStore = {
    KEYS: KEYS,
    state: state,
    clone: clone,
    readJSON: readJSON,
    writeJSON: writeJSON,
    snapshotWorkbench: snapshotWorkbench,
    commitWorkbench: commitWorkbench,
    applyWorkbench: applyWorkbench,
    undo: undo,
    redo: redo,
    persistFavorites: persistFavorites,
    persistCompare: persistCompare,
    persistPlanner: persistPlanner,
    persistAll: persistAll,
    saveScroll: saveScroll,
    readDraft: readDraft,
    saveDraft: saveDraft,
    clearDraft: clearDraft,
    rememberProjects: rememberProjects,
    getProject: getProject
  };
})(window);

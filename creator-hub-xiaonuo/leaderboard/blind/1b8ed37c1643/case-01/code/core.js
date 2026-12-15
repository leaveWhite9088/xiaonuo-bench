/* ==========================================================================
   core.js · 基础设施层
   1 工具  2 本地持久化  3 工作台撤销/重做  4 异步防竞态通道  5 接口封装  6 提示条
   依赖：window.LincheMockAPI（官方只读模拟后端）
   ========================================================================== */
(function (global) {
  'use strict';

  var LC = (global.LC = global.LC || {});

  /* ---------- 1. 工具 ---------- */
  var util = {};

  util.esc = function (value) {
    return String(value == null ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  };

  util.qs = function (selector, root) {
    return (root || document).querySelector(selector);
  };

  util.qsa = function (selector, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(selector));
  };

  util.debounce = function (fn, wait) {
    var timer = null;
    var wrapped = function () {
      var args = arguments;
      var self = this;
      if (timer) clearTimeout(timer);
      timer = setTimeout(function () {
        timer = null;
        fn.apply(self, args);
      }, wait);
    };
    wrapped.cancel = function () {
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
    };
    return wrapped;
  };

  util.clamp = function (value, min, max) {
    return Math.min(max, Math.max(min, value));
  };

  util.sleep = function (ms) {
    return new Promise(function (resolve) {
      setTimeout(resolve, ms);
    });
  };

  util.sameList = function (a, b) {
    if (a.length !== b.length) return false;
    for (var i = 0; i < a.length; i++) {
      if (a[i] !== b[i]) return false;
    }
    return true;
  };

  util.samePlan = function (a, b) {
    return (
      a.modeId === b.modeId &&
      a.scaleId === b.scaleId &&
      a.startWeek === b.startWeek &&
      util.sameList(a.addonIds || [], b.addonIds || [])
    );
  };

  /** 重绘容器后把焦点还给同一 data-fkey 的元素（不产生滚动跳动）。 */
  util.withFocusRestore = function (renderFn) {
    var active = document.activeElement;
    var key = active && active.getAttribute ? active.getAttribute('data-fkey') : null;
    renderFn();
    if (!key) return;
    var next = document.querySelector('[data-fkey="' + key + '"]');
    if (next && next !== document.activeElement && typeof next.focus === 'function') {
      try {
        next.focus({ preventScroll: true });
      } catch (err) {
        next.focus();
      }
    }
  };

  util.isTextEntry = function (el) {
    if (!el || !el.tagName) return false;
    var tag = el.tagName;
    if (tag === 'TEXTAREA') return true;
    if (el.isContentEditable) return true;
    if (tag === 'INPUT') {
      var type = (el.getAttribute('type') || 'text').toLowerCase();
      return type !== 'checkbox' && type !== 'radio' && type !== 'button' && type !== 'submit';
    }
    return false;
  };

  LC.util = util;

  /* ---------- 2. 本地持久化（file:// 下 localStorage 不可用时退回内存） ---------- */
  var NAMESPACE = 'linche.workbench.v1.';
  var memoryFallback = {};

  function readStore(key, fallback, useSession) {
    try {
      var store = useSession ? global.sessionStorage : global.localStorage;
      var raw = store.getItem(NAMESPACE + key);
      return raw == null ? fallback : JSON.parse(raw);
    } catch (err) {
      return Object.prototype.hasOwnProperty.call(memoryFallback, key) ? memoryFallback[key] : fallback;
    }
  }

  function writeStore(key, value, useSession) {
    memoryFallback[key] = value;
    try {
      var store = useSession ? global.sessionStorage : global.localStorage;
      store.setItem(NAMESPACE + key, JSON.stringify(value));
    } catch (err) {
      /* 隐私模式或配额受限：保留内存副本即可 */
    }
  }

  LC.persist = {
    get: function (key, fallback) {
      return readStore(key, fallback, false);
    },
    set: function (key, value) {
      writeStore(key, value, false);
    },
    sessionGet: function (key, fallback) {
      return readStore(key, fallback, true);
    },
    sessionSet: function (key, value) {
      writeStore(key, value, true);
    }
  };

  /* ---------- 3. 工作台撤销 / 重做 ----------
     仅覆盖「工作台」切片（对比篮 + 排期配置），绝不触碰输入框里的文字。 */
  var history = (function () {
    var undoStack = [];
    var redoStack = [];
    var listeners = [];
    var LIMIT = 60;

    function notify() {
      listeners.forEach(function (fn) {
        try {
          fn();
        } catch (err) {
          /* 监听器异常不应影响主流程 */
        }
      });
    }

    return {
      push: function (label, before, after) {
        undoStack.push({ label: label, before: before, after: after });
        if (undoStack.length > LIMIT) undoStack.shift();
        redoStack.length = 0;
        notify();
      },
      undo: function () {
        var entry = undoStack.pop();
        if (!entry) return null;
        redoStack.push(entry);
        notify();
        return { label: entry.label, snapshot: entry.before };
      },
      redo: function () {
        var entry = redoStack.pop();
        if (!entry) return null;
        undoStack.push(entry);
        notify();
        return { label: entry.label, snapshot: entry.after };
      },
      canUndo: function () {
        return undoStack.length > 0;
      },
      canRedo: function () {
        return redoStack.length > 0;
      },
      peekUndo: function () {
        var entry = undoStack[undoStack.length - 1];
        return entry ? entry.label : '';
      },
      peekRedo: function () {
        var entry = redoStack[redoStack.length - 1];
        return entry ? entry.label : '';
      },
      clear: function () {
        undoStack.length = 0;
        redoStack.length = 0;
        notify();
      },
      onChange: function (fn) {
        listeners.push(fn);
      }
    };
  })();

  LC.history = history;

  /* ---------- 4. 异步防竞态通道 ----------
     每条业务通道独立持有 AbortController + 单调递增序号：
     新请求作废在途旧请求，回调落盘前二次核验序号，杜绝慢响应倒灌。 */
  function createChannel(name) {
    var seq = 0;
    var controller = null;

    return {
      name: name,
      run: function (task) {
        if (controller) {
          try {
            controller.abort();
          } catch (err) {
            /* 旧控制器已结束 */
          }
        }
        var mine = new AbortController();
        controller = mine;
        var token = ++seq;

        return Promise.resolve()
          .then(function () {
            return task(mine.signal);
          })
          .then(
            function (value) {
              return token === seq ? { ok: true, value: value } : { ok: false, stale: true };
            },
            function (error) {
              if (error && (error.name === 'AbortError' || error.code === 'ABORTED')) {
                return { ok: false, stale: true, aborted: true };
              }
              return token === seq ? { ok: false, error: error } : { ok: false, stale: true };
            }
          );
      },
      cancel: function () {
        if (controller) {
          try {
            controller.abort();
          } catch (err) {
            /* ignore */
          }
          controller = null;
        }
        seq += 1;
      }
    };
  }

  LC.createChannel = createChannel;
  LC.channels = {
    catalog: createChannel('catalog'),
    plan: createChannel('plan'),
    detail: createChannel('detail')
  };

  /* ---------- 5. 接口封装（唯一数据来源，页面不得硬编码后端数据） ---------- */
  function backend() {
    var api = global.LincheMockAPI;
    if (!api) throw new Error('本地模拟后端 mock_backend.js 未加载');
    return api;
  }

  LC.api = {
    bootstrap: function (signal) {
      return backend().getBootstrap({ signal: signal });
    },
    query: function (params, signal) {
      return backend().queryCatalog(params, { signal: signal });
    },
    detail: function (params, signal) {
      return backend().getDetail(params, { signal: signal });
    },
    plan: function (params, signal) {
      return backend().evaluatePlan(params, { signal: signal });
    },
    submit: function (payload) {
      return backend().submitInquiry(payload);
    }
  };

  /* ---------- 6. 提示条 ---------- */
  var toastTimer = null;

  LC.toast = function (message, kind) {
    var region = document.getElementById('toastRegion');
    if (!region) return;
    region.innerHTML = '';
    var node = document.createElement('div');
    node.className = 'toast' + (kind ? ' is-' + kind : '');
    node.textContent = message;
    region.appendChild(node);
    global.requestAnimationFrame(function () {
      node.classList.add('is-in');
    });
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      node.classList.remove('is-in');
      setTimeout(function () {
        if (node.parentNode) node.parentNode.removeChild(node);
      }, 240);
    }, 2800);
  };

  /* ---------- 7. 排期推演（纯函数，基于接口返回的日历字典，不含任何硬编码业务数据） ---------- */
  LC.planner = {
    weekLabelAt: function (calendar, index) {
      var hit = calendar[index];
      return hit ? hit.label : '顺延第' + (index + 1) + '周';
    },
    rangeLabel: function (calendar, startIndex, length) {
      if (length <= 1) return LC.planner.weekLabelAt(calendar, startIndex);
      return LC.planner.weekLabelAt(calendar, startIndex) + ' – ' + LC.planner.weekLabelAt(calendar, startIndex + length - 1);
    },
    /** 找到能容纳 totalWeeks 的最近可行启动周：优先向后顺延，其次向前回退。 */
    findFeasibleStart: function (calendar, totalWeeks, currentWeek) {
      if (!calendar || !calendar.length || !totalWeeks) return null;
      var currentIndex = -1;
      calendar.forEach(function (w) {
        if (w.week === currentWeek) currentIndex = w.index;
      });
      var candidates = calendar.filter(function (w) {
        return w.selectableAsStart;
      });
      candidates.sort(function (a, b) {
        var da = a.index - currentIndex;
        var db = b.index - currentIndex;
        var ka = da > 0 ? da : 1000 + Math.abs(da);
        var kb = db > 0 ? db : 1000 + Math.abs(db);
        return ka - kb;
      });
      for (var i = 0; i < candidates.length; i++) {
        var start = candidates[i];
        if (start.index + totalWeeks > calendar.length) continue;
        var conflict = false;
        for (var j = start.index; j < start.index + totalWeeks; j++) {
          if (calendar[j].busy) {
            conflict = true;
            break;
          }
        }
        if (!conflict) return start;
      }
      return null;
    }
  };

  /* ---------- 8. 全局状态（单一事实来源） ---------- */
  LC.state = {
    ready: false,
    bootstrapError: null,

    theme: 'light',

    route: { name: 'list', id: '' },
    listScrollY: 0,
    listFocusKey: '',

    query: '',
    category: 'all',
    sortBy: 'featured',
    favoritesOnly: false,
    favorites: [],
    compare: [],

    plan: { modeId: '', addonIds: [], scaleId: '', startWeek: '' },
    planResult: null,
    planPending: false,
    planError: null,

    catalog: { projects: [], articles: [], requestSeq: 0, query: '', category: 'all', sortBy: 'featured' },
    catalogPending: false,
    catalogError: null,
    catalogLoaded: false,

    projectIndex: {},
    articleIndex: {},
    articleNeighbors: {},
    knownTags: [],

    detail: null,
    detailPending: false,
    detailError: null,
    activeTocId: '',
    readingProgress: 0,

    draft: { name: '', email: '', message: '' },
    fieldErrors: {},
    formError: null,
    submitState: 'idle',
    receipt: null,
    copyState: '',
    attached: null,

    compareOpen: false
  };

  LC.MAX_COMPARE = 3;
  LC.SERIES_COLORS = ['var(--series-1)', 'var(--series-2)', 'var(--series-3)'];
})(window);

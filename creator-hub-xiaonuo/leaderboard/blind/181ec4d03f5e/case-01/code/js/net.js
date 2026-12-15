/* ===========================================================
   net.js · 异步时序守卫层
   职责：
   1. 对 mock_backend.js（window.LincheMockAPI）的薄封装，统一传 AbortSignal；
   2. 提供「竞态通道」RaceChannel：每条异步业务通道（检索 / 详情 / 测算）
      维护单调递增请求令牌 + AbortController。新请求发出即中止旧请求，
      旧响应晚到时按令牌判定为过期（stale）直接丢弃，杜绝慢响应倒灌闪跳。
   =========================================================== */
(function (global) {
  "use strict";

  var LH = (global.LH = global.LH || {});

  function createChannel() {
    var seq = 0;
    var ctrl = null;

    return {
      get seq() { return seq; },
      /* executor(signal) 需返回 Promise；返回统一裁决结果：
         { ok:true, data } 或 { ok:false, stale:true } 或 { ok:false, error } */
      run: function (executor) {
        if (ctrl) {
          try { ctrl.abort(); } catch (e) { /* 忽略中止异常 */ }
        }
        ctrl = (typeof AbortController === "function") ? new AbortController() : null;
        var mine = ++seq;
        var signal = ctrl ? ctrl.signal : undefined;

        return Promise.resolve()
          .then(function () { return executor(signal); })
          .then(
            function (data) {
              if (mine !== seq) return { ok: false, stale: true, aborted: true };
              return { ok: true, data: data, seq: mine };
            },
            function (err) {
              var aborted = err && (err.name === "AbortError" || err.code === "ABORTED");
              if (aborted) return { ok: false, stale: true, aborted: true, error: err };
              if (mine !== seq) return { ok: false, stale: true, error: err };
              return { ok: false, stale: false, error: err, seq: mine };
            }
          );
      }
    };
  }

  /* ---------- 官方只读后端的薄封装 ---------- */
  var api = global.LincheMockAPI;

  function ensureApi() {
    if (!api) throw new Error("未检测到 window.LincheMockAPI，请确认 mock_backend.js 已加载");
    return api;
  }

  LH.net = {
    createChannel: createChannel,

    bootstrap: function (signal) { return ensureApi().getBootstrap({ signal: signal }); },

    catalog: function (params, signal) { return ensureApi().queryCatalog(params || {}, { signal: signal }); },

    detail: function (params, signal) { return ensureApi().getDetail(params, { signal: signal }); },

    plan: function (params, signal) { return ensureApi().evaluatePlan(params, { signal: signal }); },

    /* 提交不接 signal：提交在途期间由 UI 提交锁防连点，不允许被新请求中断 */
    submit: function (payload) { return ensureApi().submitInquiry(payload); }
  };
})(typeof window !== "undefined" ? window : globalThis);

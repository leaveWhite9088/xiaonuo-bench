/* ==========================================================================
 * api.js · 异步请求通道与防竞态工具
 * --------------------------------------------------------------------------
 * 每个业务通道（目录检索 / 详情阅读 / 排期测算）各持有一个 RequestChannel：
 *   - 新请求发起时主动 abort 上一笔在途请求；
 *   - 用单调递增的 seq 令牌在回调落盘前二次核验；
 *   - 只有最新一次请求允许驱动视图，杜绝慢响应倒灌覆盖新状态。
 * ========================================================================== */
(function (global) {
  "use strict";

  function RequestChannel(name) {
    this.name = name || "channel";
    this.controller = null;
    this.seq = 0;
  }

  /**
   * 执行一次受控请求。
   * @param {(opts: {signal: AbortSignal}) => Promise<any>} task
   * @returns {Promise<{status:'ok'|'aborted'|'stale'|'error', data?:any, error?:any, seq:number}>}
   */
  RequestChannel.prototype.run = function (task) {
    var self = this;
    if (this.controller) {
      try { this.controller.abort(); } catch (err) { /* 忽略重复 abort */ }
    }
    var controller = new AbortController();
    this.controller = controller;
    var seq = ++this.seq;

    return Promise.resolve()
      .then(function () { return task({ signal: controller.signal }); })
      .then(function (data) {
        if (seq !== self.seq) return { status: "stale", seq: seq };
        return { status: "ok", data: data, seq: seq };
      })
      .catch(function (error) {
        if (error && (error.name === "AbortError" || error.code === "ABORTED")) {
          return { status: "aborted", seq: seq };
        }
        if (seq !== self.seq) return { status: "stale", seq: seq };
        return { status: "error", error: error, seq: seq };
      });
  };

  RequestChannel.prototype.abort = function () {
    if (this.controller) {
      try { this.controller.abort(); } catch (err) { /* noop */ }
      this.controller = null;
    }
  };

  /**
   * 尾沿防抖：连续调用只执行最后一次。
   * 额外提供 cancel() / pending()，便于搜索框、测算台做即时清理。
   */
  function debounce(fn, wait) {
    var timer = null;
    function debounced() {
      var args = arguments;
      var ctx = this;
      if (timer !== null) clearTimeout(timer);
      timer = setTimeout(function () {
        timer = null;
        fn.apply(ctx, args);
      }, Math.max(0, Number(wait) || 0));
    }
    debounced.cancel = function () {
      if (timer !== null) clearTimeout(timer);
      timer = null;
    };
    debounced.pending = function () { return timer !== null; };
    return debounced;
  }

  global.LincheApi = {
    RequestChannel: RequestChannel,
    debounce: debounce,
    channels: {
      catalog: new RequestChannel("catalog"),
      detail: new RequestChannel("detail"),
      plan: new RequestChannel("plan")
    },
    api: function () {
      if (!global.LincheMockAPI) throw new Error("本地模拟服务 mock_backend.js 未加载");
      return global.LincheMockAPI;
    }
  };
})(window);

/* =====================================================================
   core-api.js —— 异步请求层（只读对接 window.LincheMockAPI）
   职责：
     1. 每条异步通道（catalog / detail / plan）各自维护「单调递增请求令牌」；
     2. 发起新请求前主动 abort 在途旧请求，落盘前二次核验令牌，
        确保慢响应永远不会倒灌覆盖新状态；
     3. 统一把后端异常收敛成 { status: 'ok' | 'stale' | 'error' } 结构，
        视图层只关心 status，不直接接触 Promise 竞态细节。
   ===================================================================== */
(function (global) {
  'use strict';

  var Linche = global.Linche || (global.Linche = {});
  var backend = global.LincheMockAPI;

  /**
   * 单条异步通道。
   * seq          —— 本地单调递增令牌，越大越新；
   * ctrl         —— 在途请求的 AbortController；
   * pending      —— 当前是否有请求在途（用于「计算中」过渡态）；
   * remoteSeq    —— 后端返回的 requestSeq，用于二次交叉校验乱序。
   */
  function Channel(name) {
    this.name = name;
    this.seq = 0;
    this.ctrl = null;
    this.pending = false;
    this.remoteSeq = 0;
  }

  Channel.prototype.abort = function () {
    if (this.ctrl) {
      try { this.ctrl.abort(); } catch (e) { /* 忽略 */ }
      this.ctrl = null;
    }
  };

  /**
   * 统一的守卫式执行：令牌不匹配 / 已中止 一律判定为 stale（静默丢弃）。
   */
  Channel.prototype.run = function (executor) {
    var self = this;
    this.abort();
    var ctrl = new AbortController();
    this.ctrl = ctrl;
    var seq = ++this.seq;
    this.pending = true;

    return Promise.resolve()
      .then(function () { return executor(ctrl.signal); })
      .then(function (data) {
        if (seq !== self.seq) return { status: 'stale', data: data };
        self.pending = false;
        self.ctrl = null;
        return { status: 'ok', data: data };
      })
      .catch(function (err) {
        var aborted = err && (err.name === 'AbortError' || err.code === 'ABORTED');
        if (aborted || seq !== self.seq) return { status: 'stale', error: err };
        self.pending = false;
        self.ctrl = null;
        return { status: 'error', error: err };
      });
  };

  var channels = {
    catalog: new Channel('catalog'),
    detail: new Channel('detail'),
    plan: new Channel('plan')
  };

  var Api = {
    channels: channels,

    /** 首屏初始化元数据（只触发一次，不参与竞态通道） */
    bootstrap: function () {
      return backend.getBootstrap().then(
        function (data) { return { status: 'ok', data: data }; },
        function (err) { return { status: 'error', error: err }; }
      );
    },

    /**
     * 跨项目与长文检索。
     * 除本地令牌外，还与后端 requestSeq 做交叉校验：
     * 若某个更早发出的请求反而返回得更晚（后端 requestSeq 更大却先落盘），
     * 用「后端序号必须单调递增」这一不变量再兜一层。
     */
    queryCatalog: function (params) {
      var ch = channels.catalog;
      return ch.run(function (signal) {
        return backend.queryCatalog(params, { signal: signal });
      }).then(function (res) {
        if (res.status !== 'ok' || !res.data || typeof res.data.requestSeq !== 'number') return res;
        if (res.data.requestSeq < ch.remoteSeq) {
          return { status: 'stale', data: res.data };
        }
        ch.remoteSeq = res.data.requestSeq;
        return res;
      });
    },

    /** 单份项目方案 / 单篇长文详情 */
    getDetail: function (type, id) {
      return channels.detail.run(function (signal) {
        return backend.getDetail({ type: type, id: id }, { signal: signal });
      });
    },

    /** 合作周期 / 预算 / 里程碑 / 忙闲冲突测算 */
    evaluatePlan: function (params) {
      return channels.plan.run(function (signal) {
        return backend.evaluatePlan(params, { signal: signal });
      });
    },

    /**
     * 提交合作咨询单。
     * 提交通道刻意不参与 abort：一次点击对应一次服务端落盘，
     * 中途切页也不应把访客的表单请求掐断；并发防护由应用层提交锁负责。
     */
    submitInquiry: function (payload) {
      return backend.submitInquiry(payload).then(
        function (data) { return { status: 'ok', data: data }; },
        function (err) { return { status: 'error', error: err }; }
      );
    },

    /** 供自检使用：只读遥测快照 */
    telemetry: function () {
      return backend.getTelemetry();
    },

    /** 中止某条通道当前在途请求（页面卸载时调用，避免无谓回写） */
    abortAll: function () {
      Object.keys(channels).forEach(function (k) { channels[k].abort(); });
    }
  };

  Linche.Api = Api;
})(window);

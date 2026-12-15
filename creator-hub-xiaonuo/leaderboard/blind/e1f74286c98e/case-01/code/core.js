/* core.js — 与业务无关的通用底座：DOM/字符串工具、安全存储、异步通道、焦点闭环、剪贴板与轻提示 */
(function (LC) {
  'use strict';

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
  const icon = (name, cls) => '<svg class="ico' + (cls ? ' ' + cls : '') + '" aria-hidden="true"><use href="#i-' + name + '"></use></svg>';
  const clamp = (n, lo, hi) => Math.min(hi, Math.max(lo, n));
  const pick = (obj, keys) => keys.reduce((out, k) => ((out[k] = obj[k]), out), {});

  function debounce(fn, wait) {
    let timer = 0;
    return function () {
      const args = arguments;
      clearTimeout(timer);
      timer = setTimeout(() => fn.apply(null, args), wait);
    };
  }

  /* 仅在滚动事件到来时申请一帧，空闲时不空转 */
  function rafThrottle(fn) {
    let queued = false;
    return function () {
      if (queued) return;
      const args = arguments;
      queued = true;
      requestAnimationFrame(() => { queued = false; fn.apply(null, args); });
    };
  }

  /* localStorage 在高隐私模式下可能抛异常：读取失败返回 null，写入失败静默降级为仅内存态 */
  function area(name) {
    try { return window[name]; } catch (e) { return { getItem: () => null, setItem() {}, removeItem() {} }; }
  }
  const storage = (a) => ({
    get: (k) => { try { return a.getItem(k); } catch (e) { return null; } },
    set: (k, v) => { try { a.setItem(k, v); } catch (e) { /* 忽略：仅内存态 */ } },
    del: (k) => { try { a.removeItem(k); } catch (e) { /* 忽略 */ } },
  });
  const local = storage(area('localStorage'));
  const session = storage(area('sessionStorage'));
  const loadJSON = (raw) => {
    try { const v = JSON.parse(raw); return v && typeof v === 'object' ? v : null; } catch (e) { return null; }
  };

  /**
   * 独立异步通道：发起新请求时主动中止在途旧请求（AbortController），
   * 落盘前再核验递增序号，双重保险杜绝“慢响应晚一步回来顶掉新内容”。
   */
  function createChannel() {
    let ctrl = null;
    let seq = 0;
    return {
      run(fn) {
        if (ctrl) ctrl.abort();
        ctrl = new AbortController();
        const mine = ++seq;
        return fn(ctrl.signal).then(
          (data) => (mine === seq ? { ok: true, data } : { stale: true }),
          (err) => (mine === seq ? { ok: false, err } : { stale: true })
        );
      },
      cancel() {
        if (ctrl) ctrl.abort();
        seq += 1; // 让在途结果一律判为过期
        ctrl = null;
      },
    };
  }

  /** 模态焦点闭环：Tab 在容器内循环，关闭后焦点归还触发元素 */
  function trapFocus(container) {
    const prev = document.activeElement;
    const SELECTOR = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
    const onKey = (e) => {
      if (e.key !== 'Tab') return;
      const items = $$(SELECTOR, container).filter((el) => el.getClientRects().length > 0);
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      const outside = !container.contains(document.activeElement);
      if (e.shiftKey && (outside || document.activeElement === first)) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && (outside || document.activeElement === last)) { e.preventDefault(); first.focus(); }
    };
    document.addEventListener('keydown', onKey, true);
    return () => {
      document.removeEventListener('keydown', onKey, true);
      if (prev && prev.isConnected && prev.focus) prev.focus({ preventScroll: true });
    };
  };

  /**
   * 复制文本：先用同步的 execCommand 拿到即时结果，失败再回退到异步 Clipboard API。
   * 两个分支都完成前 Promise 不会落定，调用方在 then 里一次性给出准确的“已复制/失败”反馈。
   */
  async function copyText(text) {
    const prev = document.activeElement;
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.className = 'offscreen';
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    ta.remove();
    if (prev && prev.isConnected && prev.focus) prev.focus({ preventScroll: true });
    if (!ok && navigator.clipboard && navigator.clipboard.writeText) {
      try { await navigator.clipboard.writeText(text); ok = true; } catch (e) { ok = false; }
    }
    return ok;
  }

  /* 轻提示：最多同时 3 条，自动消退；访客开始操作别处时可立即清场，避免挡住正要点的按钮 */
  const Toast = {
    show(msg, tone, ms) {
      const region = $('#toasts');
      if (!region) return;
      while (region.children.length >= 3) region.firstElementChild.remove();
      const el = document.createElement('div');
      el.className = 'toast toast--' + (tone || 'info');
      const glyph = tone === 'ok' ? 'check' : tone === 'warn' ? 'alert' : 'info';
      el.innerHTML = icon(glyph) + '<span>' + esc(msg) + '</span>';
      region.appendChild(el);
      setTimeout(() => { el.classList.add('is-leaving'); setTimeout(() => el.remove(), 200); }, ms || 2400);
    },
    clear() {
      const region = $('#toasts');
      if (region) region.innerHTML = '';
    },
  };

  /* 局部重绘时的键盘焦点保护：用「testid + 所在卡片」或元素 id 描述一个可聚焦元素，重绘后按图索骥 */
  const focusKey = (el) => {
    const host = el.closest('[data-id]');
    return { id: el.id, tid: el.getAttribute('data-testid'), card: host ? host.dataset.id : '' };
  };
  const refocus = (key) => {
    if (!key) return;
    const el = key.id ? document.getElementById(key.id)
      : $$('[data-testid="' + key.tid + '"]').find((n) => { const h = n.closest('[data-id]'); return h && h.dataset.id === key.card; });
    if (el && el !== document.activeElement) el.focus({ preventScroll: true });
  };
  /** 重绘列表等集合后，把焦点还给原先那个逻辑元素（同一 testid + 同一卡片） */
  function keepFocus(render) {
    const active = document.activeElement;
    const key = active && active !== document.body && active.isConnected ? focusKey(active) : null;
    render();
    refocus(key);
  }
  /** 整块替换容器内容；若原焦点元素被替换掉，则把焦点落在容器上避免丢位 */
  function paint(el, html) {
    const had = el.contains(document.activeElement);
    el.innerHTML = html;
    if (had && !el.contains(document.activeElement)) {
      if (!el.hasAttribute('tabindex')) el.tabIndex = -1;
      el.focus({ preventScroll: true });
    }
  }
  /** 标记发生横向溢出的滚动容器，供窄屏显示“可左右滑动”的提示 */
  const syncOverflow = () => $$('.table-scroll').forEach((box) => box.classList.toggle('is-overflow', box.scrollWidth > box.clientWidth + 1));
  /** 让元素短暂高亮一下，提示“刚更新/请注意这里” */
  const flash = (el) => { el.classList.remove('is-flash'); void el.offsetWidth; el.classList.add('is-flash'); };
  const money = (k) => '¥' + k + 'k';

  LC.core = { $, $$, esc, icon, clamp, pick, debounce, rafThrottle, local, session, loadJSON, createChannel, trapFocus, copyText, Toast, keepFocus, paint, syncOverflow, flash, money, focusKey, refocus };
})(window.LC = window.LC || {});

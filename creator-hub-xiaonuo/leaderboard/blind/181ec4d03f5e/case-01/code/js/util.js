/* ===========================================================
   util.js · 通用工具层
   职责：DOM 查询、字符串转义、防抖、本地存储、轻提示（toast）、
        剪贴板复制（含 fil<REDACTED_PATH> 降级）、模态焦点锁等与业务无关的纯工具。
   全局命名空间：window.LH
   =========================================================== */
(function (global) {
  "use strict";

  var LH = (global.LH = global.LH || {});

  /* ---------- DOM 快捷查询 ---------- */
  function $(sel, root) { return (root || document).querySelector(sel); }
  function $all(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  /* ---------- 字符串 ---------- */
  var ESC_MAP = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return ESC_MAP[c]; });
  }

  function debounce(fn, ms) {
    var t = null;
    return function () {
      var args = arguments, self = this;
      clearTimeout(t);
      t = setTimeout(function () { fn.apply(self, args); }, ms);
    };
  }

  /* rAF 节流：用于 scroll 高频事件（目录高亮） */
  function throttleRaf(fn) {
    var ticking = false, lastArgs = null;
    function run() {
      ticking = false;
      fn.apply(null, lastArgs);
    }
    return function () {
      lastArgs = arguments;
      if (!ticking) {
        ticking = true;
        requestAnimationFrame(run);
      }
    };
  }

  /* ---------- 本地持久化（fil<REDACTED_PATH> 下 localStorage 受限时静默降级） ---------- */
  function storageGet(key) {
    try { return localStorage.getItem(key); } catch (e) { return null; }
  }
  function storageSet(key, val) {
    try { localStorage.setItem(key, val); } catch (e) { /* 隐私模式等场景忽略 */ }
  }

  /* ---------- 轻提示 ---------- */
  var toastHost = null;
  function toast(message, kind, ms) {
    if (!toastHost) toastHost = $("#toastHost");
    if (!toastHost) return;
    var el = document.createElement("div");
    el.className = "toast" + (kind ? " t-" + kind : "");
    el.textContent = message;
    toastHost.appendChild(el);
    var life = typeof ms === "number" ? ms : 2400;
    setTimeout(function () {
      el.classList.add("is-out");
      setTimeout(function () { el.remove(); }, 300);
    }, life);
  }

  /* ---------- 剪贴板（fil<REDACTED_PATH> 环境 ClipboardAPI 不可用时降级 execCommand） ---------- */
  function copyText(text) {
    return new Promise(function (resolve) {
      var done = function (ok) { resolve(!!ok); };
      try {
        if (navigator.clipboard && navigator.clipboard.writeText && window.isSecureContext) {
          navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(legacyCopy(text)); });
          return;
        }
      } catch (e) { /* 继续走降级 */ }
      done(legacyCopy(text));
    });
  }
  function legacyCopy(text) {
    try {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.top = "-1000px";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      ta.setSelectionRange(0, ta.value.length);
      var ok = document.execCommand("copy");
      ta.remove();
      return ok;
    } catch (e) {
      return false;
    }
  }

  /* ---------- 复制按钮的 100ms 瞬时反馈 ---------- */
  function bindCopyFeedback(btn, getText) {
    if (!btn) return;
    var original = btn.textContent;
    var timer = null;
    btn.addEventListener("click", function () {
      var payload = typeof getText === "function" ? getText() : original;
      // 先瞬时反馈（不等待复制结果），再异步执行真实复制
      btn.classList.add("is-copied");
      btn.textContent = "✓ 已复制";
      clearTimeout(timer);
      timer = setTimeout(function () {
        btn.classList.remove("is-copied");
        btn.textContent = original;
      }, 1600);
      copyText(payload).then(function (ok) {
        if (!ok) { btn.textContent = "复制失败，请手动选择文本"; }
      });
    });
  }

  /* ---------- 模态焦点锁 ---------- */
  var FOCUSABLE = 'a[href], area[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), button:not([disabled]), iframe, object, embed, [tabindex]:not([tabindex="-1"]), [contenteditable="true"]';

  function createFocusTrap(panel, opts) {
    opts = opts || {};
    var lastFocused = null;
    var active = false;
    var onKeyDown = null;

    function focusables() {
      return $all(FOCUSABLE, panel).filter(function (el) {
        return el.offsetParent !== null && !el.hasAttribute("disabled");
      });
    }

    function handle(e) {
      if (e.key === "Escape" || e.key === "Esc") {
        e.preventDefault();
        opts.onEscape && opts.onEscape();
        return;
      }
      if (e.key !== "Tab") return;
      var list = focusables();
      if (!list.length) { e.preventDefault(); return; }
      var first = list[0];
      var last = list[list.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      } else if (!panel.contains(document.activeElement)) {
        e.preventDefault();
        first.focus();
      }
    }

    return {
      open: function (opener) {
        lastFocused = opener || document.activeElement;
        active = true;
        onKeyDown = handle;
        document.addEventListener("keydown", onKeyDown, true);
        var list = focusables();
        if (list.length) list[0].focus();
      },
      close: function () {
        if (!active) return;
        active = false;
        document.removeEventListener("keydown", onKeyDown, true);
        if (lastFocused && typeof lastFocused.focus === "function") {
          try { lastFocused.focus({ preventScroll: true }); } catch (e) { lastFocused.focus(); }
        }
        lastFocused = null;
      }
    };
  }

  /* ---------- 其他 ---------- */
  function prefersReducedMotion() {
    return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }

  function scrollToY(y, smooth) {
    if (smooth && !prefersReducedMotion()) {
      window.scrollTo({ top: y, behavior: "smooth" });
    } else {
      window.scrollTo(0, y);
    }
  }

  LH.util = {
    $: $,
    $all: $all,
    esc: esc,
    debounce: debounce,
    throttleRaf: throttleRaf,
    storageGet: storageGet,
    storageSet: storageSet,
    toast: toast,
    copyText: copyText,
    bindCopyFeedback: bindCopyFeedback,
    createFocusTrap: createFocusTrap,
    scrollToY: scrollToY,
    prefersReducedMotion: prefersReducedMotion
  };
})(typeof window !== "undefined" ? window : globalThis);

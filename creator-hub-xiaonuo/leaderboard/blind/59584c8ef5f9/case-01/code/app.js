/* ============================================================
   林澈顾问工作台 · 应用逻辑层（app.js）
   ------------------------------------------------------------
   分层职责：
   1) makeChannel()      —— 异步请求与时序控制层（AbortController + 单调递增序号令牌）
   2) store / history    —— 全局工作台状态与撤销重做历史栈层
   3) render* / buildRadarSvg —— SVG 图表与视图渲染层
   4) styles.css :root   —— 样式主题变量层（配色/字号/间距令牌）
   通过 fil<REDACTED_PATH> 打开 index.html，全部数据来自只读 window.LincheMockAPI。
   ============================================================ */
(function () {
  "use strict";

  var api = window.LincheMockAPI;

  /* ---------------- 小工具 ---------------- */
  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function debounce(fn, ms) {
    var t = null;
    return function () {
      var args = arguments, self = this;
      clearTimeout(t);
      t = setTimeout(function () { fn.apply(self, args); }, ms);
    };
  }
  function rafThrottle(fn) {
    var queued = false;
    return function () {
      if (queued) return;
      queued = true;
      requestAnimationFrame(function () { queued = false; fn(); });
    };
  }

  var storage = {
    get: function (key, fallback) {
      try {
        var raw = localStorage.getItem(key);
        return raw == null ? fallback : JSON.parse(raw);
      } catch (_e) { return fallback; }
    },
    set: function (key, value) {
      try { localStorage.setItem(key, JSON.stringify(value)); } catch (_e) {}
    },
    remove: function (key) {
      try { localStorage.removeItem(key); } catch (_e) {}
    }
  };

  /* ---------------- 异步时序控制层 ----------------
     每条异步通道一个实例：发起新请求时 abort 在途旧请求，
     且回调落盘前二次核验序号令牌，杜绝慢响应倒灌。 */
  function makeChannel() {
    var seq = 0;
    var ctrl = null;
    return {
      run: function (task) {
        if (ctrl) { try { ctrl.abort(); } catch (_e) {} }
        ctrl = new AbortController();
        var mySeq = ++seq;
        return Promise.resolve()
          .then(function () { return task(ctrl.signal); })
          .then(function (data) {
            if (mySeq !== seq) return { stale: true };
            return { stale: false, data: data };
          })
          .catch(function (err) {
            if (err && (err.code === "ABORTED" || err.name === "AbortError")) return { stale: true };
            if (mySeq !== seq) return { stale: true };
            throw err;
          });
      }
    };
  }
  var catalogChannel = makeChannel();
  var detailChannel = makeChannel();
  var planChannel = makeChannel();

  /* ---------------- 全局工作台状态 ---------------- */
  var store = {
    bootstrap: null,
    query: "",
    category: "all",
    sortBy: "featured",
    favoritesOnly: false,
    favorites: storage.get("linche.favorites", []),
    compare: storage.get("linche.compare", []),
    plan: storage.get("linche.plan", null),
    catalog: { projects: [], articles: [] },
    lastPlan: null,
    undoStack: [],
    redoStack: []
  };

  /* ---------------- Toast ---------------- */
  var toastTimer = null;
  function toast(msg, ms) {
    var el = $("#toast");
    el.textContent = msg;
    el.classList.add("is-show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { el.classList.remove("is-show"); }, ms || 2400);
  }

  /* ---------------- 主题 ---------------- */
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    storage.set("linche.theme", theme);
    var btn = $("#themeToggle");
    btn.setAttribute("aria-pressed", theme === "dark" ? "true" : "false");
    $("#themeToggleLabel").textContent = theme === "dark" ? "浅色" : "深色";
  }

  /* ---------------- 路由与滚动上下文 ---------------- */
  try { history.scrollRestoration = "manual"; } catch (_e) {}
  var scrollMap = storage.get("linche.scroll", {});
  var navSeq = (history.state && typeof history.state.nav === "number") ? history.state.nav : 0;
  if (!history.state) {
    try { history.replaceState({ nav: 0 }, "", location.href); } catch (_e) {}
  }
  function navKey() {
    return "k" + ((history.state && typeof history.state.nav === "number") ? history.state.nav : 0);
  }
  window.addEventListener("scroll", rafThrottle(function () {
    scrollMap[navKey()] = Math.round(window.scrollY);
    storage.set("linche.scroll", scrollMap);
  }), { passive: true });

  function navigate(hash, opts) {
    opts = opts || {};
    if (location.hash === hash && !opts.force) return;
    if (opts.replace) {
      history.replaceState({ nav: navSeq }, "", hash);
    } else {
      navSeq += 1;
      history.pushState({ nav: navSeq }, "", hash);
    }
    handleRoute(false);
  }
  window.addEventListener("popstate", function () { handleRoute(true); });

  function restoreScrollIfAny(isPop, isDetail) {
    var y = isPop ? (scrollMap[navKey()] || 0) : 0;
    requestAnimationFrame(function () {
      window.scrollTo(0, isDetail && !isPop ? 0 : y);
    });
  }

  function parseRoute() {
    var h = location.hash || "#/";
    var m = h.match(/^#\/(article|project)\/([\w-]+)/);
    if (m) return { view: "detail", type: m[1], id: m[2] };
    return { view: "list" };
  }

  function handleRoute(isPop) {
    var r = parseRoute();
    if (r.view === "detail") {
      $("#listView").hidden = true;
      $("#detailView").hidden = false;
      openDetail(r.type, r.id);
      restoreScrollIfAny(isPop, true);
    } else {
      $("#detailView").hidden = true;
      $("#listView").hidden = false;
      document.title = "林澈 · 应用研究与工程顾问";
      restoreScrollIfAny(isPop, false);
    }
    updateCompareBarVisibility();
  }

  var didPushNav = false;
  function goToDetail(type, id) {
    didPushNav = true;
    navigate("#/" + type + "/" + id);
  }
  function goBackToList() {
    if (didPushNav && history.length > 1) {
      history.back();
    } else {
      navigate("#/", { replace: true, force: true });
    }
  }

  /* ---------------- 撤销 / 重做（工作台历史栈） ---------------- */
  function snapshotWorkbench() {
    return {
      compare: store.compare.slice(),
      plan: JSON.parse(JSON.stringify(store.plan))
    };
  }
  function pushHistory(label) {
    store.undoStack.push({ label: label, snap: snapshotWorkbench() });
    if (store.undoStack.length > 60) store.undoStack.shift();
    store.redoStack = [];
    updateUndoRedoButtons();
  }
  function applySnapshot(snap) {
    store.compare = snap.compare.slice(0, 3);
    store.plan = JSON.parse(JSON.stringify(snap.plan));
    storage.set("linche.compare", store.compare);
    storage.set("linche.plan", store.plan);
    renderCompareBar();
    refreshCardStates();
    renderPlannerControls();
    schedulePlanEvaluate(0);
  }
  function undoWorkbench() {
    if (!store.undoStack.length) return;
    store.redoStack.push(snapshotWorkbench());
    var entry = store.undoStack.pop();
    applySnapshot(entry.snap);
    updateUndoRedoButtons();
    toast("已撤销：" + entry.label);
  }
  function redoWorkbench() {
    if (!store.redoStack.length) return;
    store.undoStack.push({ label: "重做", snap: snapshotWorkbench() });
    var snap = store.redoStack.pop();
    applySnapshot(snap);
    updateUndoRedoButtons();
    toast("已重做上一步操作");
  }
  function updateUndoRedoButtons() {
    $("#undoBtn").disabled = store.undoStack.length === 0;
    $("#redoBtn").disabled = store.redoStack.length === 0;
  }
  function isEditableTarget(t) {
    if (!t) return false;
    var tag = (t.tagName || "").toLowerCase();
    return tag === "input" || tag === "textarea" || tag === "select" || t.isContentEditable;
  }

  /* ---------------- 首屏与字典 ---------------- */
  function renderBootstrap(b) {
    var p = b.profile;
    $("#heroStudio").textContent = p.studio;
    $("#heroName").textContent = p.name;
    $("#heroTitle").textContent = p.title;
    $("#heroTagline").textContent = p.tagline;
    $("#heroBio").textContent = p.bio;
    $("#heroLocation").textContent = p.location;
    $("#heroMetrics").innerHTML = p.metrics.map(function (m) {
      return "<li><b>" + esc(m.label) + "</b><span>" + esc(m.value) + "</span></li>";
    }).join("");
    $("#demoNoticeText").textContent = p.demoNotice + "（演示联系邮箱：" + p.contactEmail + "，" + p.contactEmailNote + "）";
    $("#contactEmailNote").textContent =
      "提交后将生成带回执单号的咨询摘要 · 收件邮箱 " + p.contactEmail + "（" + p.contactEmailNote + "）";

    $("#categoryFilter").innerHTML = b.categories.map(function (c) {
      return '<button type="button" class="chip" data-testid="category-option" data-category="' + esc(c.id) +
        '" aria-pressed="' + (c.id === store.category) + '">' + esc(c.label) + "</button>";
    }).join("");

    $("#sortControl").innerHTML = b.sortOptions.map(function (s) {
      return '<option value="' + esc(s.id) + '"' + (s.id === store.sortBy ? " selected" : "") + ">" + esc(s.label) + "</option>";
    }).join("");

    if (!store.plan) store.plan = JSON.parse(JSON.stringify(b.defaultPlan));
    renderPlannerControls();
  }

  /* ---------------- 目录检索（搜索/筛选/排序/收藏） ---------------- */
  function fetchCatalog() {
    var params = {
      query: store.query,
      category: store.category,
      sortBy: store.sortBy,
      favoritesOnly: store.favoritesOnly,
      favoriteIds: store.favorites
    };
    $("#projectList").classList.add("is-pending");
    $("#articleList").classList.add("is-pending");
    catalogChannel.run(function (signal) {
      return api.queryCatalog(params, { signal: signal });
    }).then(function (res) {
      if (res.stale) return;
      store.catalog = res.data;
      renderCatalog();
    }).catch(function (err) {
      $("#projectList").classList.remove("is-pending");
      $("#articleList").classList.remove("is-pending");
      toast("检索失败：" + (err && err.message ? err.message : "未知错误"));
    });
  }

  function renderCatalog() {
    var projects = store.catalog.projects || [];
    var articles = store.catalog.articles || [];
    $("#projectList").classList.remove("is-pending");
    $("#articleList").classList.remove("is-pending");
    $("#projectList").innerHTML = projects.map(projectCardHtml).join("");
    $("#articleList").innerHTML = articles.map(articleCardHtml).join("") ||
      (projects.length ? '<p class="section__sub">没有匹配的手记，项目结果见上方。</p>' : "");
    renderEmptyState(projects.length + articles.length === 0);
    refreshCardStates();
  }

  function projectCardHtml(p) {
    return '<article class="project-card" data-testid="project-card" data-id="' + esc(p.id) + '">' +
      '<div class="project-card__top">' +
        '<span class="project-card__cat">' + esc(p.categoryLabel) + "</span>" +
        '<div class="project-card__icons">' +
          '<button type="button" class="icon-btn" data-testid="favorite-btn" data-id="' + esc(p.id) +
            '" aria-pressed="false" aria-label="收藏「' + esc(p.title) + '」" title="收藏">' + heartSvg() + "</button>" +
          '<button type="button" class="icon-btn" data-testid="compare-toggle" data-id="' + esc(p.id) +
            '" aria-pressed="false" aria-label="把「' + esc(p.title) + '」加入对比" title="加入对比">' + scaleSvg() + "</button>" +
        "</div>" +
      "</div>" +
      '<h3 class="project-card__title"><button type="button" data-testid="project-open" data-id="' + esc(p.id) + '">' +
        esc(p.title) + "</button></h3>" +
      '<p class="project-card__summary">' + esc(p.summary) + "</p>" +
      '<div class="project-card__meta"><span>' + esc(p.date) + '</span><span>复杂度 ' + p.depthScore + "</span><span>" + esc(p.durationHint) + "</span></div>" +
      '<div class="project-card__tags">' + p.tags.map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join("") + "</div>" +
      '<div class="project-card__foot"><button type="button" class="link-btn" data-testid="project-open" data-id="' + esc(p.id) + '">查看完整方案 →</button></div>' +
    "</article>";
  }

  function articleCardHtml(a) {
    return '<article class="article-card" data-testid="article-card" data-id="' + esc(a.id) + '">' +
      '<time class="article-card__date">' + esc(a.date) + "</time>" +
      '<div class="article-card__main">' +
        '<h3 class="article-card__title"><button type="button" data-testid="article-open" data-id="' + esc(a.id) + '">' +
          esc(a.title) + "</button></h3>" +
        '<p class="article-card__summary">' + esc(a.summary) + "</p>" +
      "</div>" +
      '<div class="article-card__side">' + esc(a.category) + "<br>" + a.readingMinutes + " 分钟 · " + a.tocCount + " 节</div>" +
    "</article>";
  }

  function heartSvg() {
    return '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M8 13.4S2.6 10 2.6 6.2A2.9 2.9 0 0 1 8 4.4a2.9 2.9 0 0 1 5.4 1.8C13.4 10 8 13.4 8 13.4Z" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/></svg>';
  }
  function scaleSvg() {
    return '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M8 2.2v11.6M3.4 4.6 8 2.6l4.6 2" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/><path d="M1.8 8.6 3.4 4.6 5 8.6a1.8 1.8 0 0 1-3.2 0ZM11 8.6 12.6 4.6 14.2 8.6a1.8 1.8 0 0 1-3.2 0Z" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/></svg>';
  }

  /* ---------------- 空状态引导 ---------------- */
  var SUGGESTIONS = ["回归门禁", "状态机", "离线 检索", "竞态", "表格 分块", "深色模式"];
  function renderEmptyState(show) {
    var box = $("#emptyState");
    box.hidden = !show;
    if (!show) return;
    var parts = [];
    if (store.query) parts.push("搜索词「" + store.query + "」");
    if (store.category !== "all") parts.push("当前分类");
    if (store.favoritesOnly) parts.push("「只看收藏」");
    $("#emptyHint").textContent = parts.length
      ? (parts.join("、") + " 组合下没有命中结果。可以换个词，或一键回到完整列表：")
      : "当前筛选条件下没有内容，试试重置筛选。";
    $("#emptyClearSearch").style.display = store.query ? "" : "none";
    $("#emptySuggestions").innerHTML = SUGGESTIONS.map(function (w) {
      return '<button type="button" class="chip" data-suggest="' + esc(w) + '">试试「' + esc(w) + "」</button>";
    }).join("");
  }

  /* ---------------- 搜索输入（IME 保护 + 防抖 + 显式清空） ---------------- */
  var isComposing = false;
  var debouncedQuery = debounce(function (value) {
    store.query = value.trim();
    fetchCatalog();
  }, 220);
  function bindSearch() {
    var input = $("#searchInput");
    input.addEventListener("compositionstart", function () { isComposing = true; });
    input.addEventListener("compositionend", function () {
      isComposing = false;
      $("#searchClear").hidden = !input.value;
      debouncedQuery(input.value);
    });
    input.addEventListener("input", function () {
      $("#searchClear").hidden = !input.value;
      if (isComposing) return;
      debouncedQuery(input.value);
    });
    input.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && input.value) {
        input.value = "";
        $("#searchClear").hidden = true;
        store.query = "";
        fetchCatalog();
      }
    });
    $("#searchClear").addEventListener("click", function () {
      input.value = "";
      $("#searchClear").hidden = true;
      store.query = "";
      fetchCatalog();
      input.focus();
    });
    $("#emptyClearSearch").addEventListener("click", function () {
      input.value = "";
      $("#searchClear").hidden = true;
      store.query = "";
      fetchCatalog();
    });
    $("#emptyResetAll").addEventListener("click", function () {
      input.value = "";
      $("#searchClear").hidden = true;
      store.query = "";
      store.category = "all";
      store.favoritesOnly = false;
      $("#favoriteFilter").setAttribute("aria-pressed", "false");
      syncCategoryChips();
      fetchCatalog();
    });
    $("#emptySuggestions").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-suggest]");
      if (!btn) return;
      input.value = btn.getAttribute("data-suggest");
      $("#searchClear").hidden = false;
      store.query = input.value;
      fetchCatalog();
    });
  }

  function syncCategoryChips() {
    $$("#categoryFilter .chip").forEach(function (chip) {
      chip.setAttribute("aria-pressed", chip.getAttribute("data-category") === store.category ? "true" : "false");
    });
  }

  /* ---------------- 收藏 ---------------- */
  function toggleFavorite(id) {
    var idx = store.favorites.indexOf(id);
    if (idx >= 0) store.favorites.splice(idx, 1);
    else store.favorites.push(id);
    storage.set("linche.favorites", store.favorites);
    refreshCardStates();
    if (store.favoritesOnly) fetchCatalog();
  }

  function refreshCardStates() {
    $$('[data-testid="favorite-btn"]').forEach(function (btn) {
      btn.setAttribute("aria-pressed", store.favorites.indexOf(btn.getAttribute("data-id")) >= 0 ? "true" : "false");
    });
    var full = store.compare.length >= 3;
    $$('[data-testid="compare-toggle"]').forEach(function (btn) {
      var inCompare = store.compare.indexOf(btn.getAttribute("data-id")) >= 0;
      btn.setAttribute("aria-pressed", inCompare ? "true" : "false");
      btn.disabled = !inCompare && full;
      btn.title = inCompare ? "移出对比" : (full ? "对比篮已满（最多 3 份）" : "加入对比");
    });
  }

  /* ---------------- 对比篮与横向对比面板 ---------------- */
  function findProject(id) {
    return (store.catalog.projects || []).find(function (p) { return p.id === id; }) || null;
  }
  function toggleCompare(id) {
    var idx = store.compare.indexOf(id);
    if (idx >= 0) {
      pushHistory("移出对比项目");
      store.compare.splice(idx, 1);
    } else {
      if (store.compare.length >= 3) { toast("最多同时对比 3 份方案"); return; }
      pushHistory("加入对比项目");
      store.compare.push(id);
    }
    storage.set("linche.compare", store.compare);
    renderCompareBar();
    refreshCardStates();
    if (!$("#comparePanel").hidden) renderComparePanel();
  }
  function clearCompare() {
    if (!store.compare.length) return;
    pushHistory("清空对比篮");
    store.compare = [];
    storage.set("linche.compare", store.compare);
    renderCompareBar();
    refreshCardStates();
    if (!$("#comparePanel").hidden) closeComparePanel();
  }
  function renderCompareBar() {
    $("#compareCount").textContent = String(store.compare.length);
    $("#compareChips").innerHTML = store.compare.map(function (id) {
      var p = findProject(id);
      var title = p ? p.title : id;
      return '<span class="compare-chip"><span>' + esc(title) + '</span>' +
        '<button type="button" data-remove-compare="' + esc(id) + '" aria-label="移出「' + esc(title) + '」">×</button></span>';
    }).join("");
    $("#compareOpen").disabled = store.compare.length === 0;
    updateCompareBarVisibility();
  }
  function updateCompareBarVisibility() {
    var show = store.compare.length > 0 && $("#detailView").hidden;
    $("#compareBar").hidden = !show;
  }

  var lastCompareOpener = null;
  function openComparePanel() {
    if (!store.compare.length) return;
    lastCompareOpener = document.activeElement;
    renderComparePanel();
    $("#compareOverlay").hidden = false;
    $("#comparePanel").hidden = false;
    document.body.style.overflow = "hidden";
    $("#compareClose").focus();
  }
  function closeComparePanel() {
    $("#compareOverlay").hidden = true;
    $("#comparePanel").hidden = true;
    document.body.style.overflow = "";
    if (lastCompareOpener && typeof lastCompareOpener.focus === "function") {
      lastCompareOpener.focus({ preventScroll: true });
    }
  }
  function trapCompareFocus(e) {
    if ($("#comparePanel").hidden) return;
    if (e.key === "Escape") { closeComparePanel(); return; }
    if (e.key !== "Tab") return;
    var focusables = $$("button, a[href], [tabindex]:not([tabindex='-1'])", $("#comparePanel"))
      .filter(function (el) { return !el.disabled && el.getClientRects().length > 0; });
    if (!focusables.length) return;
    var first = focusables[0], last = focusables[focusables.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }

  function renderComparePanel() {
    var projects = store.compare.map(findProject).filter(Boolean);
    var axes = projects.length && projects[0].radarAxes ? projects[0].radarAxes : [];
    $("#comparePanelSub").textContent = projects.map(function (p) { return p.title; }).join(" ｜ ");
    $("#compareChartHost").innerHTML = buildRadarSvg(projects, axes);
    $("#compareLegend").innerHTML = projects.map(function (p, i) {
      return '<span><i style="background:var(--chart-' + (i + 1) + ')"></i>' + esc(p.title) + "</span>";
    }).join("");
    $("#compareTableHost").innerHTML = buildCompareTable(projects, axes);
  }

  /* 原生 <svg> 多维雷达对比图：网格环 + 轴线 + 各项目多边形。
     标签只放在轴端外侧（上下左右），数值明细放在并排表格，避免任何文字重叠。 */
  function buildRadarSvg(projects, axes) {
    if (!projects.length || !axes.length) return "";
    var W = 420, H = 380, cx = W / 2, cy = H / 2 - 6, R = 118;
    var n = axes.length;
    function point(i, ratio) {
      var ang = -Math.PI / 2 + (Math.PI * 2 * i) / n;
      return [cx + Math.cos(ang) * R * ratio, cy + Math.sin(ang) * R * ratio];
    }
    var parts = [];
    [0.25, 0.5, 0.75, 1].forEach(function (ratio) {
      var pts = [];
      for (var i = 0; i < n; i++) pts.push(point(i, ratio).map(function (v) { return v.toFixed(1); }).join(","));
      parts.push('<polygon class="chart-grid" points="' + pts.join(" ") + '"/>');
    });
    for (var a = 0; a < n; a++) {
      var edge = point(a, 1);
      parts.push('<line class="chart-axis-line" x1="' + cx + '" y1="' + cy + '" x2="' + edge[0].toFixed(1) + '" y2="' + edge[1].toFixed(1) + '"/>');
    }
    for (var t = 0; t < n; t++) {
      var lp = point(t, 1.22);
      var anchor = "middle";
      var ang = -Math.PI / 2 + (Math.PI * 2 * t) / n;
      var cos = Math.cos(ang);
      if (cos > 0.35) anchor = "start";
      else if (cos < -0.35) anchor = "end";
      var dy = Math.sin(ang) < -0.5 ? "-0.1em" : (Math.sin(ang) > 0.5 ? "0.95em" : "0.35em");
      parts.push('<text class="chart-axis-label" x="' + lp[0].toFixed(1) + '" y="' + lp[1].toFixed(1) +
        '" text-anchor="' + anchor + '" dy="' + dy + '">' + esc(axes[t]) + "</text>");
    }
    projects.forEach(function (p, idx) {
      var pts = axes.map(function (ax, i) {
        var score = Math.max(0, Math.min(100, Number((p.metrics || {})[ax]) || 0));
        return point(i, score / 100).map(function (v) { return v.toFixed(1); }).join(",");
      });
      parts.push('<polygon class="chart-poly-' + idx + '" points="' + pts.join(" ") + '"/>');
      axes.forEach(function (ax, i) {
        var score = Math.max(0, Math.min(100, Number((p.metrics || {})[ax]) || 0));
        var dp = point(i, score / 100);
        parts.push('<circle class="chart-dot-' + idx + '" cx="' + dp[0].toFixed(1) + '" cy="' + dp[1].toFixed(1) + '" r="2.6"/>');
      });
    });
    return '<svg data-testid="compare-chart" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="对比项目量化能力多维图">' +
      parts.join("") + "</svg>";
  }

  function buildCompareTable(projects, axes) {
    if (!projects.length) return "";
    var head = "<tr><th scope='col'>对比项</th>" + projects.map(function (p, i) {
      return "<th scope='col'><i style='background:var(--chart-" + (i + 1) + ")'></i>" + esc(p.title) + "</th>";
    }).join("") + "</tr>";
    var rows = [];
    function row(label, fn) {
      rows.push("<tr><th scope='row'>" + label + "</th>" + projects.map(function (p) {
        return "<td>" + fn(p) + "</td>";
      }).join("") + "</tr>");
    }
    row("业务方向", function (p) { return esc(p.categoryLabel); });
    row("更新", function (p) { return esc(p.date); });
    row("工程复杂度", function (p) { return '<span class="metric-cell"><b>' + p.depthScore + "</b> / 100</span>"; });
    row("交付节奏", function (p) { return esc(p.durationHint); });
    row("适合谁", function (p) { return esc(p.scenario); });
    axes.forEach(function (ax) {
      row(esc(ax), function (p) {
        return '<span class="metric-cell"><b>' + ((p.metrics || {})[ax] || 0) + "</b> / 100</span>";
      });
    });
    row("核心交付", function (p) {
      return "<ul style='margin:0;padding-left:1.1em'>" + p.deliverables.map(function (d) {
        return "<li>" + esc(d) + "</li>";
      }).join("") + "</ul>";
    });
    row("标签", function (p) {
      return p.tags.map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join(" ");
    });
    return '<table class="compare-table"><thead>' + head + "</thead><tbody>" + rows.join("") + "</tbody></table>";
  }

  /* ---------------- 详情视图 ---------------- */
  var tocObserver = null;
  function openDetail(type, id) {
    $("#detailLoading").hidden = false;
    $("#detailError").hidden = true;
    $("#detailContent").hidden = true;
    $("#detailCrumb").textContent = type === "article" ? "实测手记" : "代表方案";
    if (tocObserver) { tocObserver.disconnect(); tocObserver = null; }

    detailChannel.run(function (signal) {
      return api.getDetail({ type: type, id: id }, { signal: signal });
    }).then(function (res) {
      if (res.stale) return;
      $("#detailLoading").hidden = true;
      if (type === "article") renderArticleDetail(res.data.item);
      else renderProjectDetail(res.data.item);
      $("#detailContent").hidden = false;
    }).catch(function (err) {
      $("#detailLoading").hidden = true;
      $("#detailErrorText").textContent = (err && err.message) || "内容加载失败";
      $("#detailError").hidden = false;
    });
  }

  function renderArticleDetail(item) {
    document.title = item.title + " · 林澈";
    $("#detailTitle").textContent = item.title;
    $("#detailMeta").textContent = item.date + " · 约 " + item.readingMinutes + " 分钟 · " + item.category;
    $("#detailTags").innerHTML = (item.tags || []).map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join("");
    $("#detailActions").innerHTML = "";
    $("#articleToc").hidden = false;
    $("#articleToc").innerHTML = (item.toc || []).map(function (t) {
      return '<a href="javascript:void(0)" data-toc-target="' + esc(t.id) + '">' + esc(t.title) + "</a>";
    }).join("");
    $("#detailBody").innerHTML = item.bodyHtml;
    $$("table", $("#detailBody")).forEach(function (table) {
      var wrap = document.createElement("div");
      wrap.className = "table-scroll";
      table.parentNode.insertBefore(wrap, table);
      wrap.appendChild(table);
    });
    setupTocScrollspy();
    var prev = $("#articlePrev"), next = $("#articleNext");
    prev.hidden = false; next.hidden = false;
    prev.textContent = "← 上一篇：" + item.prevArticle.title;
    next.textContent = "下一篇：" + item.nextArticle.title + " →";
    prev.onclick = function () { goToDetail("article", item.prevArticle.id); };
    next.onclick = function () { goToDetail("article", item.nextArticle.id); };
  }

  function renderProjectDetail(p) {
    document.title = p.title + " · 林澈";
    $("#detailTitle").textContent = p.title;
    $("#detailMeta").textContent = p.date + " · " + p.categoryLabel + " · 复杂度 " + p.depthScore + " · " + p.durationHint;
    $("#detailTags").innerHTML = (p.tags || []).map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join("");
    $("#articleToc").hidden = true;
    $("#articleToc").innerHTML = "";
    var inFav = store.favorites.indexOf(p.id) >= 0;
    var inCmp = store.compare.indexOf(p.id) >= 0;
    $("#detailActions").innerHTML =
      '<button type="button" class="btn btn--ghost" id="detailFavBtn" aria-pressed="' + inFav + '">' +
        (inFav ? "已收藏 · 点击取消" : "收藏此方案") + "</button>" +
      '<button type="button" class="btn btn--ghost" id="detailCmpBtn" aria-pressed="' + inCmp + '">' +
        (inCmp ? "已在对比篮 · 点击移出" : "加入对比篮") + "</button>";
    $("#detailFavBtn").onclick = function () { toggleFavorite(p.id); renderProjectDetail(p); };
    $("#detailCmpBtn").onclick = function () {
      toggleCompare(p.id);
      renderProjectDetail(p);
    };
    var html = '<p class="detail-para">' + esc(p.scenario) + "</p>" +
      (p.detailParagraphs || []).map(function (para) { return '<p class="detail-para">' + esc(para) + "</p>"; }).join("") +
      '<div class="detail-note"><b>架构与工程说明</b>' + esc(p.architectureNotes) + "</div>" +
      '<h2 style="font-family:var(--font-sans);font-size:var(--fs-xl);margin:var(--space-8) 0 var(--space-3)">核心交付物</h2>' +
      '<ul class="detail-deliver">' + (p.deliverables || []).map(function (d) { return "<li>" + esc(d) + "</li>"; }).join("") + "</ul>" +
      '<h2 style="font-family:var(--font-sans);font-size:var(--fs-xl);margin:var(--space-8) 0 var(--space-3)">量化能力自评</h2>' +
      '<div style="max-width:24rem">' + buildRadarSvg([p], p.radarAxes || []).replace('data-testid="compare-chart"', "") + "</div>";
    $("#detailBody").innerHTML = html;
    $("#articlePrev").hidden = true;
    $("#articleNext").hidden = true;
  }

  function setupTocScrollspy() {
    var heads = $$("h2[id]", $("#detailBody"));
    if (!heads.length || !("IntersectionObserver" in window)) return;
    var links = $$("a[data-toc-target]", $("#articleToc"));
    tocObserver = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        var id = entry.target.id;
        links.forEach(function (a) {
          a.setAttribute("data-active", a.getAttribute("data-toc-target") === id ? "true" : "false");
        });
      });
    }, { rootMargin: "-15% 0px -70% 0px", threshold: 0 });
    heads.forEach(function (h) { tocObserver.observe(h); });
  }

  /* ---------------- 排期测算规划台 ---------------- */
  function plannerCatalog() {
    return store.bootstrap ? store.bootstrap.plannerCatalog : { modes: [], addons: [], scales: [], calendarWeeks: [] };
  }

  function renderPlannerControls() {
    var cat = plannerCatalog();
    var plan = store.plan;
    if (!plan) return;

    $("#estModes").innerHTML = cat.modes.map(function (m) {
      return '<button type="button" class="est-option est-option--mode" data-testid="est-type" data-mode="' + esc(m.id) +
        '" aria-pressed="' + (m.id === plan.modeId) + '">' + esc(m.label) +
        "<small>" + esc(m.description) + "（基准 " + m.baseWeeks + " 周）</small></button>";
    }).join("");

    $("#estAddons").innerHTML = cat.addons.map(function (a) {
      var checked = plan.addonIds.indexOf(a.id) >= 0;
      return '<label class="est-option est-option--addon' + (checked ? '" data-active="true' : "") + '">' +
        '<input type="checkbox" data-testid="est-addon" value="' + esc(a.id) + '"' + (checked ? " checked" : "") + ">" +
        esc(a.label) + "</label>";
    }).join("");

    $("#estScales").innerHTML = cat.scales.map(function (s) {
      return '<button type="button" class="est-option" data-scale="' + esc(s.id) +
        '" aria-pressed="' + (s.id === plan.scaleId) + '">' + esc(s.label) + "</button>";
    }).join("");

    var sel = $("#estStartWeek");
    sel.innerHTML = cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; }).map(function (w) {
      return '<option value="' + esc(w.week) + '"' + (w.week === plan.startWeek ? " selected" : "") + ">" +
        esc(w.label) + (w.busy ? "（" + esc(w.busyReason) + "）" : "（空闲）") + "</option>";
    }).join("");
    updateWeekNote();
  }

  function updateWeekNote() {
    var cat = plannerCatalog();
    var w = cat.calendarWeeks.find(function (x) { return x.week === store.plan.startWeek; });
    var note = $("#estWeekNote");
    if (!w) { note.textContent = ""; return; }
    note.textContent = w.busy ? ("⚠ 启动周本身撞档：" + w.busyReason) : ("✓ " + w.label + " 可作为启动周");
    note.classList.toggle("is-busy", !!w.busy);
  }

  var schedulePlanEvaluate = (function () {
    var run = function () { evaluatePlan(); };
    var debounced = debounce(run, 160);
    return function (ms) { if (ms === 0) run(); else debounced(); };
  })();

  function mutatePlan(label, fn) {
    pushHistory(label);
    fn(store.plan);
    storage.set("linche.plan", store.plan);
    renderPlannerControls();
    schedulePlanEvaluate(160);
  }

  function evaluatePlan() {
    var box = $("#estResult");
    box.classList.add("is-pending");
    var params = {
      modeId: store.plan.modeId,
      addonIds: store.plan.addonIds.slice(),
      scaleId: store.plan.scaleId,
      startWeek: store.plan.startWeek
    };
    planChannel.run(function (signal) {
      return api.evaluatePlan(params, { signal: signal });
    }).then(function (res) {
      if (res.stale) return;
      box.classList.remove("is-pending");
      store.lastPlan = res.data;
      renderPlanResult(res.data);
    }).catch(function (err) {
      box.classList.remove("is-pending");
      box.innerHTML = '<div class="est-result__loading">测算失败：' + esc(err && err.message ? err.message : "未知错误") + "</div>";
    });
  }

  function renderPlanResult(plan) {
    var html = '<div class="est-result__weeks"><b>' + plan.totalWeeks + "</b><span>周总周期 · " +
      esc(plan.startWeekLabel) + " 启动 → " + esc(plan.endWeekLabel) + " 收尾</span></div>" +
      '<div class="est-result__budget">' + plan.budgetMinK + "k – " + plan.budgetMaxK + "k" +
      "<small>参考预算区间（千元）· 规模系数已计入</small></div>" +
      '<p class="est-result__plan">' + esc(plan.modeLabel) +
      (plan.addonLabels.length ? "＋" + plan.addonLabels.map(esc).join("、") : "") +
      " · " + esc(plan.scaleLabel) + "</p>";
    if (!plan.conflict.hasConflict) {
      html += '<p class="est-result__ok">✓ 排期与近期忙碌档期无冲突，可放心带入咨询单。</p>';
    }
    $("#estResult").innerHTML = html;

    $("#estMilestones").innerHTML = (plan.milestones || []).map(function (m, i) {
      return '<li data-phase="' + (i + 1) + '"><b>' + esc(m.title) + "</b>" +
        '<span class="ms-range">' + esc(m.phase) + " · " + m.weeks + " 周（" + esc(m.weekRangeLabel) + "）</span>" +
        '<span class="ms-deliver">交付：' + esc(m.deliverable) + "</span></li>";
    }).join("");

    renderConflict(plan);
    $("#estApply").disabled = plan.conflict.hasConflict;
    $("#estApply").title = plan.conflict.hasConflict ? "存在档期冲突，请先顺延至空闲档期" : "把当前对比项目与排期方案合并带入留言（不清空你已写的内容）";
  }

  function findFreeStart(totalWeeks, afterIdx) {
    var weeks = plannerCatalog().calendarWeeks;
    var order = [];
    for (var i = afterIdx + 1; i < weeks.length; i++) order.push(i);
    for (var j = 0; j <= afterIdx && j < weeks.length; j++) order.push(j);
    for (var k = 0; k < order.length; k++) {
      var idx = order[k];
      var w = weeks[idx];
      if (!w || !w.selectableAsStart) continue;
      var span = weeks.slice(idx, idx + totalWeeks);
      if (span.length < totalWeeks) continue;
      if (span.some(function (x) { return x.busy; })) continue;
      return w;
    }
    return null;
  }

  function renderConflict(plan) {
    var box = $("#estConflict");
    if (!plan.conflict.hasConflict) { box.hidden = true; box.innerHTML = ""; return; }
    var weeks = plannerCatalog().calendarWeeks;
    var curIdx = weeks.findIndex(function (w) { return w.week === plan.startWeek; });
    var suggestion = findFreeStart(plan.totalWeeks, curIdx);
    var html = "<h4>档期冲突提醒</h4><p>" + esc(plan.conflict.message) + "</p><ul>" +
      (plan.conflict.busyWeeks || []).map(function (b) {
        return "<li>" + esc(b.label) + " — " + esc(b.reason) + "</li>";
      }).join("") + "</ul>";
    if (suggestion) {
      html += '<div class="est-conflict__fix">' +
        '<button type="button" class="btn btn--primary btn--sm" data-shift-week="' + esc(suggestion.week) + '">' +
        "顺延至 " + esc(suggestion.label) + "（连续 " + plan.totalWeeks + " 周空闲）</button></div>";
    } else {
      html += '<div class="est-conflict__fix"><p>近期 8 个可选启动周内容纳不下当前 ' + plan.totalWeeks +
        " 周方案，建议减少附加模块或选择更短合作模式。</p></div>";
    }
    box.innerHTML = html;
    box.hidden = false;
  }

  function resetPlan() {
    if (!store.bootstrap) return;
    mutatePlan("重置测算配置", function (plan) {
      var d = store.bootstrap.defaultPlan;
      plan.modeId = d.modeId;
      plan.addonIds = d.addonIds.slice();
      plan.scaleId = d.scaleId;
      plan.startWeek = d.startWeek;
    });
    toast("已重置为默认测算配置");
  }

  /* ---------------- 方案带入留言（非破坏合并） ---------------- */
  var SNAP_START = "——— 工作台方案快照（自动带入，可直接编辑）———";
  var SNAP_END = "——— 快照结束 ———";
  function buildSnapshotText() {
    var plan = store.lastPlan;
    var titles = store.compare.map(function (id) {
      var p = findProject(id);
      return p ? p.title : id;
    });
    var lines = [SNAP_START];
    lines.push("对比关注方案：" + (titles.length ? titles.join(" / ") : "（未加入对比项目）"));
    if (plan) {
      lines.push("意向合作模式：" + plan.modeLabel +
        (plan.addonLabels.length ? "＋" + plan.addonLabels.join("、") : ""));
      lines.push("期望排期：" + plan.startWeekLabel + " 启动，共 " + plan.totalWeeks + " 周（至 " + plan.endWeekLabel + "）");
      lines.push("参考预算：" + plan.budgetMinK + "k – " + plan.budgetMaxK + "k（" + plan.scaleLabel + "）");
    }
    lines.push(SNAP_END);
    return lines.join("\n");
  }
  function applyToContact() {
    if (!store.lastPlan || store.lastPlan.conflict.hasConflict) return;
    var ta = $("#contactMessage");
    var snap = buildSnapshotText();
    var text = ta.value;
    var si = text.indexOf(SNAP_START);
    var ei = text.indexOf(SNAP_END);
    if (si >= 0 && ei > si) {
      ta.value = text.slice(0, si) + snap + text.slice(ei + SNAP_END.length);
    } else {
      var base = text.replace(/\s+$/g, "");
      ta.value = base ? base + "\n\n" + snap : snap;
    }
    updateMessageCounter();
    saveDraft();
    toast("已带入当前方案，你原来写的留言都保留着");
    $("#contactSection").scrollIntoView({ behavior: "smooth", block: "start" });
    ta.focus({ preventScroll: true });
  }

  /* ---------------- 咨询表单：草稿、校验、提交容错 ---------------- */
  var draftLoaded = false;
  function loadDraft() {
    if (draftLoaded) return;
    draftLoaded = true;
    var d = storage.get("linche.draft", null);
    if (!d) return;
    $("#contactName").value = d.name || "";
    $("#contactEmail").value = d.email || "";
    $("#contactMessage").value = d.message || "";
    updateMessageCounter();
  }
  var saveDraft = debounce(function () {
    storage.set("linche.draft", {
      name: $("#contactName").value,
      email: $("#contactEmail").value,
      message: $("#contactMessage").value
    });
  }, 300);

  function updateMessageCounter() {
    var len = $("#contactMessage").value.trim().length;
    $("#messageCounter").textContent = len + " / 500" + (len > 0 && len < 10 ? "（还差 " + (10 - len) + " 字）" : "");
  }

  function setFieldError(fieldId, msg) {
    var map = { name: ["#contactName", "#nameError"], email: ["#contactEmail", "#emailError"], message: ["#contactMessage", "#messageError"] };
    var pair = map[fieldId];
    if (!pair) return;
    var input = $(pair[0]), err = $(pair[1]);
    if (msg) {
      err.textContent = msg;
      err.hidden = false;
      input.closest(".form-field").classList.add("is-invalid");
    } else {
      err.hidden = true;
      input.closest(".form-field").classList.remove("is-invalid");
    }
  }
  function showContactError(msg) {
    var el = $("#contactError");
    if (msg) { el.textContent = msg; el.hidden = false; }
    else { el.hidden = true; }
  }

  function validateContact() {
    var name = $("#contactName").value.trim();
    var email = $("#contactEmail").value.trim();
    var message = $("#contactMessage").value.trim();
    var errs = {};
    if (!name || name.length > 60) errs.name = "请填写有效的姓名或团队称呼（1～60 字）。";
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email)) errs.email = "请填写格式正确的回复邮箱地址。";
    if (message.length < 10 || message.length > 500) errs.message = "合作留言需在 10～500 字之间（当前 " + message.length + " 字）。";
    ["name", "email", "message"].forEach(function (f) { setFieldError(f, errs[f] || null); });
    return errs;
  }

  var submitInFlight = false;
  function setSubmitBusy(busy, label) {
    submitInFlight = busy;
    var btn = $("#contactSubmit");
    btn.disabled = busy;
    btn.classList.toggle("is-busy", busy);
    $("#contactSubmitLabel").textContent = label || (busy ? "提交中…" : "提交合作咨询单");
  }

  function doSubmit(attempt) {
    var payload = {
      name: $("#contactName").value.trim(),
      email: $("#contactEmail").value.trim(),
      message: $("#contactMessage").value.trim(),
      comparedProjectIds: store.compare.slice()
    };
    if (store.lastPlan && !store.lastPlan.conflict.hasConflict) {
      payload.planSnapshot = {
        modeId: store.plan.modeId,
        addonIds: store.plan.addonIds.slice(),
        scaleId: store.plan.scaleId,
        startWeek: store.plan.startWeek
      };
    }
    api.submitInquiry(payload).then(function (res) {
      setSubmitBusy(false);
      showContactError(null);
      storage.remove("linche.draft");
      $("#contactReceipt").hidden = false;
      $("#receiptId").textContent = res.inquiryId;
      $("#receiptSummary").textContent = res.formattedSummary;
      $("#contactForm").style.display = "none";
      $("#contactReceipt").scrollIntoView({ behavior: "smooth", block: "center" });
    }).catch(function (err) {
      if (err && err.code === "SERVICE_BUSY" && err.retryable && attempt < 2) {
        setSubmitBusy(true, "网关繁忙，已保留内容并自动重试（" + (attempt + 1) + "/2）…");
        setTimeout(function () { doSubmit(attempt + 1); }, 650);
        return;
      }
      setSubmitBusy(false);
      if (err && err.code === "VALIDATION_ERROR" && err.field) {
        setFieldError(err.field, err.message);
        showContactError("请先修正表单中的问题再提交，你的内容都还在。");
        var focusMap = { name: "#contactName", email: "#contactEmail", message: "#contactMessage" };
        var target = $(focusMap[err.field] || "#contactMessage");
        if (target) target.focus();
      } else if (err && err.code === "SCHEDULE_CONFLICT") {
        showContactError(err.message + "（已自动撤下带冲突的排期方案，请调整档期后重新带入。）");
        $("#estimatorSection").scrollIntoView({ behavior: "smooth", block: "start" });
      } else if (err && err.code === "SERVICE_BUSY") {
        showContactError("网关持续繁忙（503）。你的姓名、邮箱与留言均已保留，请稍后再点一次提交即可。");
      } else {
        showContactError("提交失败：" + (err && err.message ? err.message : "未知错误") + "。内容未丢失，可重试。");
      }
    });
  }

  function bindContact() {
    ["#contactName", "#contactEmail", "#contactMessage"].forEach(function (sel) {
      $(sel).addEventListener("input", function () {
        var field = sel === "#contactName" ? "name" : (sel === "#contactEmail" ? "email" : "message");
        setFieldError(field, null);
        showContactError(null);
        if (sel === "#contactMessage") updateMessageCounter();
        saveDraft();
      });
    });
    $("#contactForm").addEventListener("submit", function (e) {
      e.preventDefault();
      if (submitInFlight) return;
      var errs = validateContact();
      var keys = Object.keys(errs);
      if (keys.length) {
        showContactError("还有 " + keys.length + " 处需要补全，已在对应位置标出。");
        var first = { name: "#contactName", email: "#contactEmail", message: "#contactMessage" }[keys[0]];
        $(first).focus();
        return;
      }
      setSubmitBusy(true);
      doSubmit(0);
    });
    $("#contactCopy").addEventListener("click", function () {
      var btn = this;
      var text = $("#receiptSummary").textContent;
      // 点击即刻反馈（<100ms），复制动作异步兜底
      btn.textContent = "已复制 ✓";
      btn.classList.add("is-copied");
      setTimeout(function () {
        btn.textContent = "复制回执留底";
        btn.classList.remove("is-copied");
      }, 1600);
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).catch(function () { fallbackCopy(text); });
      } else {
        fallbackCopy(text);
      }
    });
    $("#receiptNew").addEventListener("click", function () {
      $("#contactReceipt").hidden = true;
      $("#contactForm").style.display = "";
      ["#contactName", "#contactEmail", "#contactMessage"].forEach(function (sel) { $(sel).value = ""; });
      updateMessageCounter();
      $("#contactName").focus();
    });
  }
  function fallbackCopy(text) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand("copy"); } catch (_e) {}
    document.body.removeChild(ta);
  }

  /* ---------------- 事件绑定（静态区域） ---------------- */
  function bindStaticEvents() {
    $("#themeToggle").addEventListener("click", function () {
      applyTheme(document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark");
    });
    $("#undoBtn").addEventListener("click", undoWorkbench);
    $("#redoBtn").addEventListener("click", redoWorkbench);
    $("#brandLink").addEventListener("click", function (e) {
      e.preventDefault();
      goBackToList();
    });

    $("#categoryFilter").addEventListener("click", function (e) {
      var chip = e.target.closest("[data-category]");
      if (!chip) return;
      store.category = chip.getAttribute("data-category");
      syncCategoryChips();
      fetchCatalog();
    });
    $("#favoriteFilter").addEventListener("click", function () {
      store.favoritesOnly = !store.favoritesOnly;
      this.setAttribute("aria-pressed", store.favoritesOnly ? "true" : "false");
      fetchCatalog();
    });
    $("#sortControl").addEventListener("change", function () {
      store.sortBy = this.value;
      fetchCatalog();
    });

    document.addEventListener("click", function (e) {
      var openProj = e.target.closest('[data-testid="project-open"]');
      if (openProj) { goToDetail("project", openProj.getAttribute("data-id")); return; }
      var openArt = e.target.closest('[data-testid="article-open"]');
      if (openArt) { goToDetail("article", openArt.getAttribute("data-id")); return; }
      var fav = e.target.closest('[data-testid="favorite-btn"]');
      if (fav) { toggleFavorite(fav.getAttribute("data-id")); return; }
      var cmp = e.target.closest('[data-testid="compare-toggle"]');
      if (cmp && !cmp.disabled) { toggleCompare(cmp.getAttribute("data-id")); return; }
      var rm = e.target.closest("[data-remove-compare]");
      if (rm) { toggleCompare(rm.getAttribute("data-remove-compare")); return; }
      var shift = e.target.closest("[data-shift-week]");
      if (shift) {
        var wk = shift.getAttribute("data-shift-week");
        mutatePlan("顺延至空闲档期", function (plan) { plan.startWeek = wk; });
        toast("已顺延至空闲档期，冲突消解");
        return;
      }
      var mode = e.target.closest("[data-mode]");
      if (mode) {
        var mid = mode.getAttribute("data-mode");
        if (store.plan.modeId !== mid) {
          mutatePlan("切换合作模式", function (plan) { plan.modeId = mid; });
        }
        return;
      }
      var scale = e.target.closest("[data-scale]");
      if (scale) {
        var sid = scale.getAttribute("data-scale");
        if (store.plan.scaleId !== sid) {
          mutatePlan("调整业务规模", function (plan) { plan.scaleId = sid; });
        }
        return;
      }
      var toc = e.target.closest("a[data-toc-target]");
      if (toc) {
        var target = document.getElementById(toc.getAttribute("data-toc-target"));
        if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });

    $("#estAddons").addEventListener("change", function (e) {
      var input = e.target.closest('input[data-testid="est-addon"]');
      if (!input) return;
      var id = input.value;
      var checked = input.checked;
      var has = store.plan.addonIds.indexOf(id) >= 0;
      if (checked === has) { renderPlannerControls(); return; }
      mutatePlan(checked ? "勾选附加模块" : "取消附加模块", function (plan) {
        var i = plan.addonIds.indexOf(id);
        if (checked && i < 0) plan.addonIds.push(id);
        if (!checked && i >= 0) plan.addonIds.splice(i, 1);
      });
    });
    $("#estStartWeek").addEventListener("change", function () {
      var wk = this.value;
      if (store.plan.startWeek !== wk) {
        mutatePlan("调整期望启动周", function (plan) { plan.startWeek = wk; });
      }
    });
    $("#estReset").addEventListener("click", resetPlan);
    $("#estApply").addEventListener("click", applyToContact);

    $("#detailBack").addEventListener("click", goBackToList);
    $("#detailErrorBack").addEventListener("click", goBackToList);

    $("#compareOpen").addEventListener("click", openComparePanel);
    $("#compareClose").addEventListener("click", closeComparePanel);
    $("#compareClear").addEventListener("click", clearCompare);
    $("#compareOverlay").addEventListener("click", closeComparePanel);

    document.addEventListener("keydown", function (e) {
      trapCompareFocus(e);
      if (e.defaultPrevented) return;
      var key = (e.key || "").toLowerCase();
      var mod = e.ctrlKey || e.metaKey;
      if (mod && key === "z" && !isEditableTarget(e.target)) {
        e.preventDefault();
        if (e.shiftKey) redoWorkbench(); else undoWorkbench();
      } else if (mod && key === "y" && !isEditableTarget(e.target)) {
        e.preventDefault();
        redoWorkbench();
      }
    });
  }

  /* ---------------- 启动 ---------------- */
  function init() {
    var savedTheme = storage.get("linche.theme", null);
    if (!savedTheme) {
      savedTheme = (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) ? "dark" : "light";
    }
    applyTheme(savedTheme);
    updateUndoRedoButtons();
    bindStaticEvents();
    bindSearch();
    bindContact();
    loadDraft();
    renderCompareBar();

    api.getBootstrap().then(function (b) {
      store.bootstrap = b;
      renderBootstrap(b);
      fetchCatalog();
      schedulePlanEvaluate(0);
      handleRoute(false);
    }).catch(function (err) {
      toast("初始化数据加载失败：" + (err && err.message ? err.message : "未知错误"), 4000);
    });
  }

  init();
})();

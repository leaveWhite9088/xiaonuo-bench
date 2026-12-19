/* ==========================================================================
   林澈顾问工作台 · 应用逻辑（经典脚本，离线 file:// 可直开）
   模块：状态与持久化 / 异步通道与竞态防护 / 目录渲染 / 对比 / 详情路由
        / 排期测算与冲突顺延 / 工作台撤销重做 / 咨询表单提交容错
   ========================================================================== */
(function () {
  "use strict";

  var API = window.LincheMockAPI;
  var STORE_KEY = "linche.workbench.v1";
  var RETURN_KEY = "linche.returnPoint.v1";
  var $ = function (id) { return document.getElementById(id); };
  var root = document.documentElement;

  /* --------------------------------------------------------------- 工具 */

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function clone(o) {
    return o == null ? o : JSON.parse(JSON.stringify(o));
  }

  function debounce(fn, wait) {
    var t = null;
    return function () {
      var args = arguments, self = this;
      if (t) clearTimeout(t);
      t = setTimeout(function () { t = null; fn.apply(self, args); }, wait);
    };
  }

  function isAbort(err) {
    return !!err && (err.name === "AbortError" || err.code === "ABORTED");
  }

  function isTextField(el) {
    if (!el) return false;
    var tag = (el.tagName || "").toLowerCase();
    return tag === "input" || tag === "textarea" || tag === "select" || el.isContentEditable;
  }

  function scrollToEl(el, offset) {
    if (!el) return;
    var top = el.getBoundingClientRect().top + window.pageYOffset - (offset || 0);
    window.scrollTo({ top: Math.max(0, top), behavior: "smooth" });
  }

  /* --------------------------------------------------------------- 本地存储 */

  var memoryStore = null;

  function loadStore() {
    try {
      var raw = window.localStorage.getItem(STORE_KEY);
      return raw ? JSON.parse(raw) : {};
    } catch (e) {
      return memoryStore ? clone(memoryStore) : {};
    }
  }

  function saveStore(data) {
    memoryStore = clone(data);
    try {
      window.localStorage.setItem(STORE_KEY, JSON.stringify(data));
    } catch (e) { /* 隐私模式或配额限制时静默降级为内存态 */ }
  }

  var persisted = loadStore();
  var saveState = debounce(function () {
    saveStore({
      theme: state.theme,
      favorites: state.favorites,
      compareIds: state.compareIds,
      plan: state.plan,
      planDraft: state.planDraft,
      contactDraft: state.contactDraft,
      catalog: { query: state.query, category: state.category, sortBy: state.sortBy, favoritesOnly: state.favoritesOnly }
    });
  }, 220);

  /* --------------------------------------------------------------- 全局状态 */

  var state = {
    theme: persisted.theme === "dark" ? "dark" : persisted.theme === "light" ? "light" : (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"),
    bootstrap: null,
    favorites: Array.isArray(persisted.favorites) ? persisted.favorites : [],
    compareIds: Array.isArray(persisted.compareIds) ? persisted.compareIds.slice(0, 3) : [],
    plan: null,
    planDraft: persisted.planDraft || null,
    planHasDraft: !!persisted.planDraft,
    planDirty: false,
    planResult: null,
    planLoading: false,
    contactDraft: Object.assign({ name: "", email: "", message: "" }, persisted.contactDraft || {}),
    query: (persisted.catalog && persisted.catalog.query) || "",
    category: (persisted.catalog && persisted.catalog.category) || "all",
    sortBy: (persisted.catalog && persisted.catalog.sortBy) || "featured",
    favoritesOnly: !!(persisted.catalog && persisted.catalog.favoritesOnly),
    catalog: null,
    projects: [],
    articles: [],
    catalogLoaded: false,
    submitting: false,
    lastSubmitPayload: null,
    receipt: null,
    modalReturnFocus: null,
    history: [],
    historyIndex: -1,
    scrollRestore: null,
    returnPoint: null
  };

  var MAX_COMPARE = 3;
  var SLOT_COLORS = ["var(--c1)", "var(--c2)", "var(--c3)"];

  /* --------------------------------------------------------------- 主题 */

  function applyTheme() {
    root.setAttribute("data-theme", state.theme);
    var btn = $("themeToggle");
    var isDark = state.theme === "dark";
    btn.setAttribute("aria-pressed", String(isDark));
    btn.querySelector(".theme-glyph").textContent = isDark ? "☀" : "☾";
    btn.querySelector(".theme-label").textContent = isDark ? "浅色" : "深色";
  }

  function toggleTheme() {
    state.theme = state.theme === "dark" ? "light" : "dark";
    applyTheme();
    saveState();
  }

  /* --------------------------------------------------------------- 提示条 */

  var toastTimer = null;
  function toast(msg, kind) {
    var el = $("toast");
    el.textContent = msg;
    el.hidden = false;
    if (kind === "warn") el.style.background = "var(--warn)"; else el.style.background = "";
    requestAnimationFrame(function () { el.classList.add("is-show"); });
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.classList.remove("is-show");
      setTimeout(function () { el.hidden = true; }, 220);
    }, 2200);
  }

  /* --------------------------------------------------------------- 目录查询 */

  var catalogSeq = 0;
  var catalogCtrl = null;

  function renderSkeleton() {
    var plist = $("projectList");
    if (plist.dataset.skeleton === "1") return;
    plist.dataset.skeleton = "1";
    var html = "";
    for (var i = 0; i < 4; i++) {
      html += '<div class="project-card" aria-hidden="true"><div class="skel-line" style="width:40%;margin-bottom:.7rem"></div><div class="skel-line" style="width:88%"></div><div class="skel-line" style="width:70%;margin-top:.4rem"></div><div class="skel-line" style="width:55%;margin-top:.4rem"></div></div>';
    }
    plist.innerHTML = html;
  }

  function requestCatalog(opts) {
    var isFirst = !state.catalogLoaded;
    if (isFirst) renderSkeleton();

    if (catalogCtrl) catalogCtrl.abort();
    catalogCtrl = new AbortController();
    var ctrl = catalogCtrl;
    var seq = ++catalogSeq;
    $("searchSpinner").hidden = false;

    var params = {
      query: state.query,
      category: state.category,
      sortBy: state.sortBy,
      favoritesOnly: state.favoritesOnly,
      favoriteIds: state.favorites.slice()
    };

    return API.queryCatalog(params, { signal: ctrl.signal })
      .then(function (data) {
        if (seq !== catalogSeq) return; // 旧请求晚回，直接丢弃
        $("searchSpinner").hidden = true;
        $("projectList").dataset.skeleton = "0";
        state.catalog = data;
        state.catalogLoaded = true;
        state.projects = data.projects;
        state.articles = data.articles;
        renderCatalog();
        renderCompareBar();
        saveState();
      })
      .catch(function (err) {
        if (isAbort(err) || seq !== catalogSeq) return;
        $("searchSpinner").hidden = true;
        $("projectList").dataset.skeleton = "0";
        state.catalogLoaded = true;
        $("projectList").innerHTML = "";
        $("articleList").innerHTML = "";
        showEmpty(true, "目录加载失败，请稍后重试。");
        toast("目录数据加载失败：" + (err && err.message ? err.message : "未知错误"), "warn");
      });
  }

  var scheduleCatalog = debounce(function () { requestCatalog(); }, 120);

  /* --------------------------------------------------------------- 目录渲染 */

  function favIcon(on) { return on ? "★" : "☆"; }

  function projectCardHtml(p) {
    var fav = state.favorites.indexOf(p.id) !== -1;
    var cmpIdx = state.compareIds.indexOf(p.id);
    var cmp = cmpIdx !== -1;
    var tags = (p.tags || []).map(function (t) { return '<span class="pc-tag">#' + esc(t) + "</span>"; }).join("");
    return (
      '<article class="project-card" data-testid="project-card" data-id="' + esc(p.id) + '" data-compared="' + cmp + '" aria-label="' + esc(p.title) + '">' +
        '<div class="pc-top"><span class="pc-cat">' + esc(p.categoryLabel) + "</span>" +
          (cmp ? '<span class="pc-cat" style="background:var(--accent);color:var(--accent-ink);border-color:var(--accent)">对比 #' + (cmpIdx + 1) + "</span>" : "") +
          '<span class="pc-date">' + esc(p.date) + "</span></div>" +
        '<h3 class="pc-title"><button type="button" data-testid="project-open" data-open="project" data-id="' + esc(p.id) + '">' + esc(p.title) + "</button></h3>" +
        '<p class="pc-summary">' + esc(p.summary) + "</p>" +
        '<div class="pc-meta"><span>复杂度 <strong>' + esc(p.depthScore) + '</strong></span><span>' + esc(p.durationHint) + "</span></div>" +
        '<div class="pc-tags">' + tags + "</div>" +
        '<div class="pc-actions">' +
          '<button type="button" class="fav-btn" data-testid="favorite-btn" data-fav="' + esc(p.id) + '" aria-pressed="' + fav + '" data-favorited="' + fav + '" aria-label="' + (fav ? "取消收藏 " : "收藏 ") + esc(p.title) + '">' + favIcon(fav) + "<span>" + (fav ? "已收藏" : "收藏") + "</span></button>" +
          '<button type="button" class="cmp-btn" data-testid="compare-toggle" data-cmp="' + esc(p.id) + '" aria-pressed="' + cmp + '" data-compared="' + cmp + '" aria-label="' + (cmp ? "移出对比 " : "加入对比 ") + esc(p.title) + '">' + (cmp ? "✓ 已对比" : "+ 对比") + "</button>" +
          '<button type="button" class="btn btn-quiet btn-sm pc-open" data-open="project" data-id="' + esc(p.id) + '">详情</button>' +
        "</div>" +
      "</article>"
    );
  }

  function articleCardHtml(a) {
    return (
      '<div class="article-card" data-testid="article-card" data-id="' + esc(a.id) + '">' +
        '<button type="button" class="article-open" data-testid="article-open" data-open="article" data-id="' + esc(a.id) + '">' +
          '<div class="ac-top"><span class="ac-cat">' + esc(a.category) + "</span><span>" + esc(a.date) + '</span><span class="ac-time">' + esc(a.readingMinutes) + " 分钟 · " + esc(a.tocCount) + " 节</span></div>" +
          '<h3 class="ac-title">' + esc(a.title) + "</h3>" +
          '<p class="ac-summary">' + esc(a.summary) + "</p>" +
        "</button>" +
      "</div>"
    );
  }

  function renderCatalog() {
    var plist = $("projectList");
    var alist = $("articleList");
    var projects = state.projects;
    var articles = state.articles;

    plist.innerHTML = projects.map(projectCardHtml).join("");
    alist.innerHTML = articles.map(articleCardHtml).join("");

    var empty = projects.length === 0 && articles.length === 0;
    showEmpty(empty);

    $("projectCount").textContent = projects.length ? projects.length + " 份" : "";
    $("articleCount").textContent = articles.length ? articles.length + " 篇" : "";
    var rc = $("resultCount");
    if (state.query || state.category !== "all" || state.favoritesOnly) {
      rc.textContent = "命中 " + projects.length + " 个项目 · " + articles.length + " 篇手记";
    } else {
      rc.textContent = "";
    }
    $("searchClear").hidden = !state.query;
  }

  function showEmpty(show, customHint) {
    var es = $("emptyState");
    es.hidden = !show;
    if (!show) return;
    var hint;
    if (customHint) hint = customHint;
    else if (state.favoritesOnly) hint = "还没有收藏项目。先在上方卡片点「收藏」，或关闭「只看已收藏」。";
    else if (state.query) hint = "换个更短或更通用的关键词试试，多个词请用空格分隔（需同时命中）。";
    else hint = "当前方向暂时没有内容，试试切换回「全部方向」。";
    $("emptyHint").textContent = hint;

    var suggests = [];
    if (state.favoritesOnly) suggests.push({ t: "关闭只看收藏", act: "favoff" });
    if (state.category !== "all") suggests.push({ t: "全部方向", act: "cat-all" });
    if (state.query) {
      ["回归", "竞态", "表格", "离线"].forEach(function (q) { suggests.push({ t: q, act: "q:" + q }); });
      suggests.push({ t: "清空搜索", act: "q:" });
    }
    var box = $("emptySuggest");
    box.innerHTML = suggests.slice(0, 5).map(function (s) {
      return '<button type="button" class="suggest-chip" data-act="' + esc(s.act) + '">' + esc(s.t) + "</button>";
    }).join("");
  }

  function clearAllFilters() {
    state.query = "";
    state.category = "all";
    state.favoritesOnly = false;
    $("searchInput").value = "";
    syncFilterUI();
    requestCatalog();
  }

  /* --------------------------------------------------------------- 筛选 UI */

  function renderFilters() {
    var cats = state.bootstrap ? state.bootstrap.categories : [];
    $("categoryFilter").innerHTML = cats.map(function (c) {
      return '<button type="button" class="chip" data-testid="category-option" data-category="' + esc(c.id) + '" data-active="' + (c.id === state.category) + '" aria-pressed="' + (c.id === state.category) + '">' + esc(c.label) + "</button>";
    }).join("");

    var sorts = state.bootstrap ? state.bootstrap.sortOptions : [];
    $("sortControl").innerHTML = sorts.map(function (s) {
      return '<option value="' + esc(s.id) + '">' + esc(s.label) + "</option>";
    }).join("");
    $("sortControl").value = state.sortBy;
    syncFilterUI();
  }

  function syncFilterUI() {
    var chips = $("categoryFilter").querySelectorAll("[data-testid='category-option']");
    Array.prototype.forEach.call(chips, function (el) {
      var on = el.getAttribute("data-category") === state.category;
      el.setAttribute("aria-pressed", String(on));
      el.setAttribute("data-active", String(on));
    });
    var ff = $("favoriteFilter");
    ff.setAttribute("aria-pressed", String(state.favoritesOnly));
    if ($("searchInput").value !== state.query) $("searchInput").value = state.query;
    if ($("sortControl").value !== state.sortBy) $("sortControl").value = state.sortBy;
    $("searchClear").hidden = !state.query;
  }

  /* --------------------------------------------------------------- 收藏与对比 */

  function toggleFavorite(id) {
    var i = state.favorites.indexOf(id);
    if (i === -1) {
      state.favorites.push(id);
      toast("已加入收藏");
    } else {
      state.favorites.splice(i, 1);
      toast("已取消收藏");
    }
    saveState();
    requestCatalog();
  }

  function toggleCompare(id) {
    var i = state.compareIds.indexOf(id);
    if (i === -1) {
      if (state.compareIds.length >= MAX_COMPARE) {
        toast("最多同时对比 " + MAX_COMPARE + " 份方案，请先移出一份");
        return;
      }
      state.compareIds.push(id);
      toast("已加入对比篮（" + state.compareIds.length + "/" + MAX_COMPARE + "）");
    } else {
      state.compareIds.splice(i, 1);
    }
    saveState();
    requestCatalog();
    renderCompareBar();
  }

  function removeCompare(id) {
    var i = state.compareIds.indexOf(id);
    if (i !== -1) state.compareIds.splice(i, 1);
    saveState();
    requestCatalog();
    renderCompareBar();
  }

  function clearCompare() {
    state.compareIds = [];
    saveState();
    requestCatalog();
    renderCompareBar();
    toast("已清空对比篮");
  }

  function renderCompareBar() {
    var bar = $("compareBar");
    var ids = state.compareIds;
    document.body.classList.toggle("has-compare-bar", ids.length > 0);
    if (!ids.length) {
      bar.hidden = true;
      return;
    }
    bar.hidden = false;
    var byId = {};
    (state.projects || []).forEach(function (p) { byId[p.id] = p; });
    $("compareSlots").innerHTML = ids.map(function (id, idx) {
      var p = byId[id];
      var title = p ? p.title : id;
      return (
        '<span class="slot-chip"><span class="slot-dot" style="background:' + SLOT_COLORS[idx] + '"></span><span title="' + esc(title) + '">' + esc(title) + '</span>' +
        '<button type="button" class="slot-remove" data-rm="' + esc(id) + '" aria-label="移出对比 ' + esc(title) + '">×</button></span>'
      );
    }).join("");
    var open = $("compareOpen");
    open.disabled = ids.length < 2;
    open.setAttribute("aria-disabled", String(ids.length < 2));
    $("compareOpenCount").textContent = "(" + ids.length + ")";
    if (ids.length < 2) open.title = "至少选择 2 份方案才能对比";
    else open.title = "";
  }

  /* --------------------------------------------------------------- 对比面板 */

  var RADAR_LEVELS = [0.25, 0.5, 0.75, 1];

  function polar(cx, cy, r, angle) {
    return [cx + r * Math.sin(angle), cy - r * Math.cos(angle)];
  }

  function radarSvg(projects) {
    var size = 360, cx = size / 2, cy = size / 2 + 6, R = 128;
    var axes = projects[0].radarAxes;
    var n = axes.length;
    var angleStep = (Math.PI * 2) / n;
    var out = [];
    out.push('<svg class="compare-chart" data-testid="compare-chart" viewBox="0 0 ' + size + " " + size + '" role="img" aria-label="各项目量化能力维度雷达图" xmlns="http://www.w3.org/2000/svg">');
    out = out.concat(radarFrame(cx, cy, R, axes, angleStep));

    // 数据多边形
    projects.forEach(function (p, idx) {
      var color = SLOT_COLORS[idx];
      var pts = [];
      axes.forEach(function (ax, i) {
        var score = Math.max(0, Math.min(100, Number(p.metrics[ax]) || 0));
        var pt = polar(cx, cy, (R * score) / 100, i * angleStep);
        pts.push(pt[0].toFixed(1) + "," + pt[1].toFixed(1));
      });
      out.push('<polygon points="' + pts.join(" ") + '" fill="' + color + '" fill-opacity="0.14" stroke="' + color + '" stroke-width="2" stroke-linejoin="round"/>');
      axes.forEach(function (ax, i) {
        var score = Math.max(0, Math.min(100, Number(p.metrics[ax]) || 0));
        var pt = polar(cx, cy, (R * score) / 100, i * angleStep);
        out.push('<circle cx="' + pt[0].toFixed(1) + '" cy="' + pt[1].toFixed(1) + '" r="3.2" fill="' + color + '"/>');
      });
    });
    out.push("</svg>");
    return out.join("");
  }

  // 雷达图坐标框架（网格 + 轴线 + 轴标签），无数据时也可独立绘制
  function radarFrame(cx, cy, R, axes, angleStep) {
    var n = axes.length;
    var out = [];
    RADAR_LEVELS.forEach(function (lv) {
      var pts = [];
      for (var i = 0; i < n; i++) {
        var pt = polar(cx, cy, R * lv, i * angleStep);
        pts.push(pt[0].toFixed(1) + "," + pt[1].toFixed(1));
      }
      out.push('<polygon points="' + pts.join(" ") + '" fill="none" stroke="' + (lv === 1 ? "var(--line-strong)" : "var(--line)") + '" stroke-width="1"/>');
    });
    for (var i = 0; i < n; i++) {
      var end = polar(cx, cy, R, i * angleStep);
      out.push('<line x1="' + cx + '" y1="' + cy + '" x2="' + end[0].toFixed(1) + '" y2="' + end[1].toFixed(1) + '" stroke="var(--line)" stroke-width="1"/>');
      var lp = polar(cx, cy, R + 24, i * angleStep);
      var anchor = Math.abs(lp[0] - cx) < 6 ? "middle" : lp[0] > cx ? "start" : "end";
      out.push('<text x="' + lp[0].toFixed(1) + '" y="' + (lp[1] + 4).toFixed(1) + '" text-anchor="' + anchor + '" font-size="11.5" fill="var(--ink-3)" font-family="inherit">' + esc(axes[i]) + "</text>");
    }
    out.push('<text x="' + (cx + 3) + '" y="' + (cy - R + 10) + '" font-size="9.5" fill="var(--ink-4)">100</text>');
    out.push('<text x="' + (cx + 3) + '" y="' + (cy - R * 0.5 + 10) + '" font-size="9.5" fill="var(--ink-4)">50</text>');
    return out;
  }

  function chartPlaceholderSvg(axes) {
    var size = 360, cx = size / 2, cy = size / 2 + 6, R = 128;
    var angleStep = (Math.PI * 2) / axes.length;
    return '<svg class="compare-chart" data-testid="compare-chart" viewBox="0 0 ' + size + " " + size + '" role="img" aria-label="各项目量化能力维度雷达图" xmlns="http://www.w3.org/2000/svg">' +
      radarFrame(cx, cy, R, axes, angleStep).join("") +
      '<text x="' + cx + '" y="' + (cy + 4) + '" text-anchor="middle" font-size="11" fill="var(--ink-4)" font-family="inherit">载入中…</text>' +
      "</svg>";
  }

  function metricBarsHtml(p) {
    return '<div class="metric-bars">' + p.metricList.map(function (m) {
      return (
        '<div class="metric-bar"><span>' + esc(m.axis) + '</span>' +
          '<span class="bar-track"><span class="bar-fill" style="width:' + Math.max(0, Math.min(100, Number(m.score) || 0)) + "%;background:var(--accent)\"></span></span>" +
          '<span class="bar-val">' + esc(m.score) + "</span></div>"
      );
    }).join("") + "</div>";
  }

  function compareTableHtml(projects) {
    var rows = [
      { label: "业务方向", fn: function (p) { return esc(p.categoryLabel); } },
      { label: "交付周期", fn: function (p) { return esc(p.durationHint); } },
      { label: "工程复杂度", fn: function (p) { return "<strong>" + esc(p.depthScore) + "</strong> / 100"; } },
      { label: "适用场景", fn: function (p) { return esc(p.scenario); } },
      { label: "量化能力", fn: function (p) { return metricBarsHtml(p); } },
      { label: "核心交付物", fn: function (p) { return "<ul>" + (p.deliverables || []).map(function (d) { return "<li>" + esc(d) + "</li>"; }).join("") + "</ul>"; } },
      { label: "标签", fn: function (p) { return (p.tags || []).map(function (t) { return '<span class="pc-tag">#' + esc(t) + "</span>"; }).join(" "); } }
    ];
    var head = '<tr><th scope="col">对比维度</th>' + projects.map(function (p, i) {
      return '<th scope="col"><span class="slot-dot" style="display:inline-block;vertical-align:middle;margin-right:.4rem;background:' + SLOT_COLORS[i] + '"></span>' + esc(p.title) + "</th>";
    }).join("") + "</tr>";
    var body = rows.map(function (r) {
      return '<tr><th scope="row">' + r.label + "</th>" + projects.map(function (p) { return "<td>" + r.fn(p) + "</td>"; }).join("") + "</tr>";
    }).join("");
    return '<div class="compare-table-scroll"><table class="compare-table"><thead>' + head + "</thead><tbody>" + body + "</tbody></table></div>";
  }

  function openCompare() {
    if (state.compareIds.length < 2) {
      toast("至少选择 2 份方案才能横向对比");
      return;
    }
    var panel = $("comparePanel");
    state.modalReturnFocus = document.activeElement;
    panel.hidden = false;
    document.body.style.overflow = "hidden";
    var axes = (state.projects[0] && state.projects[0].radarAxes) || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    $("compareBody").innerHTML =
      '<div class="compare-grid">' +
        '<div class="compare-chart-wrap"><h3>量化能力维度</h3>' + chartPlaceholderSvg(axes) +
        '<div class="chart-legend" id="compareLegend"></div></div>' +
        '<div id="compareDetailCol"><h3 class="col-title" style="margin-bottom:.6rem">并排明细</h3>' +
        '<div class="est-skeleton"><div class="skel-line" style="width:70%"></div><div class="skel-line" style="width:52%"></div><div class="skel-line" style="height:120px;margin-top:.5rem"></div></div></div>' +
      "</div>";

    var ids = state.compareIds.slice();
    Promise.all(ids.map(function (id) {
      return API.getDetail({ type: "project", id: id }).then(function (r) { return r.item; });
    }))
      .then(function (items) {
        renderComparePanel(items);
      })
      .catch(function (err) {
        $("compareBody").innerHTML = '<p class="field-error">对比数据加载失败：' + esc(err && err.message ? err.message : "未知错误") + "</p>";
      });

    setTimeout(function () {
      var close = $("compareClose");
      if (close) close.focus();
    }, 30);
  }

  function renderComparePanel(items) {
    var legend = items.map(function (it, i) {
      return '<span><span class="slot-dot" style="background:' + SLOT_COLORS[i] + '"></span>' + esc(it.title) + "</span>";
    }).join("");
    $("compareBody").innerHTML =
      '<div class="compare-grid">' +
        '<div class="compare-chart-wrap"><h3>量化能力维度</h3>' + radarSvg(items) + '<div class="chart-legend">' + legend + "</div></div>" +
        '<div><h3 class="col-title" style="margin-bottom:.6rem">并排明细</h3>' + compareTableHtml(items) +
          '<p class="compare-note">横向滚动可查看全部项目列；数据来自本地模拟服务实时接口。</p></div>' +
      "</div>";
  }

  function closeCompare() {
    var panel = $("comparePanel");
    if (panel.hidden) return;
    panel.hidden = true;
    document.body.style.overflow = "";
    var back = state.modalReturnFocus;
    state.modalReturnFocus = null;
    if (back && typeof back.focus === "function") {
      try { back.focus({ preventScroll: true }); } catch (e) { back.focus(); }
    }
  }

  function trapFocus(e) {
    var panel = $("comparePanel");
    if (panel.hidden || e.key !== "Tab") return;
    var focusables = panel.querySelectorAll('button:not([disabled]), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])');
    if (!focusables.length) return;
    var first = focusables[0];
    var last = focusables[focusables.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  }

  /* --------------------------------------------------------------- 详情与路由 */

  var routeSeq = 0;
  var routeCtrl = null;
  var activeRoute = { type: "home", id: null };

  function parseHash() {
    var h = (window.location.hash || "").replace(/^#\/?/, "");
    var m = h.match(/^(project|article)\/([^/@]+)(?:@([^/]+))?$/);
    if (m) {
      return {
        type: m[1],
        id: decodeURIComponent(m[2]),
        anchor: m[3] ? decodeURIComponent(m[3]) : null
      };
    }
    return { type: "home", id: null, anchor: null };
  }

  function renderDetailSkeleton(type, id) {
    $("detailKicker").textContent = type === "project" ? "项目方案" : "实测手记";
    $("detailTitle").textContent = "正在载入…";
    $("detailMeta").textContent = "";
    $("detailBody").innerHTML = '<div class="est-skeleton"><div class="skel-line" style="width:100%"></div><div class="skel-line" style="width:92%"></div><div class="skel-line" style="width:80%"></div><div class="skel-line" style="height:100px;margin-top:.8rem"></div></div>';
    $("articleToc").hidden = true;
    $("articleToc").innerHTML = "";
    $("articlePrev").hidden = true;
    $("articleNext").hidden = true;
  }

  function openRoute(route, fromHash) {
    var section = $("detail");
    var shell = $("detailShell");
    var list = $("projects");

    if (activeRoute.type === "home") state.listHash = route.type + "/" + route.id;

    // 只有「列表当前真实可见」时才记录返回点：
    //  - 点击卡片 -> openDetail 已经记录过（保留第一次）
    //  - 刷新详情页 / 直接在详情 hash 打开 -> 列表不可见，不可记录
    if (activeRoute.type === "home" && !state.returnPoint && !list.hidden && !fromHash) {
      captureReturnPoint();
    }

    section.hidden = false;
    shell.hidden = false;
    list.hidden = true;
    $("articles").hidden = true;

    if (routeCtrl) routeCtrl.abort();
    routeCtrl = new AbortController();
    var seq = ++routeSeq;
    activeRoute = route;

    renderDetailSkeleton(route.type, route.id);

    API.getDetail({ type: route.type, id: route.id }, { signal: routeCtrl.signal })
      .then(function (res) {
        if (seq !== routeSeq) return;
        if (res.type === "article") renderArticleDetail(res.item);
        else renderProjectDetail(res.item);
        if (route.anchor) {
          var anchorEl = document.getElementById(route.anchor);
          if (anchorEl) {
            var off = ($("siteHeader") ? $("siteHeader").offsetHeight : 64) + 20;
            window.scrollTo({ top: Math.max(0, anchorEl.getBoundingClientRect().top + window.pageYOffset - off), behavior: "auto" });
          }
        } else {
          window.scrollTo({ top: 0, behavior: "auto" });
        }
        window.requestAnimationFrame(function () {
          if (seq !== routeSeq) return;
          updateReadingProgress();
          updateSpy();
        });
      })
      .catch(function (err) {
        if (isAbort(err) || seq !== routeSeq) return;
        renderDetailError(err, route);
      });
  }

  // 进入详情前记录列表上下文（滚动位置 + 触发元素），返回时原样归还
  function captureReturnPoint() {
    var projects = $("projects");
    var restoredY = state.returnPoint ? state.returnPoint.y : 0;
    var liveY = window.pageYOffset;
    var y = liveY > 4 ? liveY : restoredY;
    state.returnPoint = { y: y, el: document.activeElement };
    try {
      window.sessionStorage.setItem(RETURN_KEY, JSON.stringify({ y: y, at: Date.now(), from: window.location.hash || "" }));
    } catch (e) { /* 隐私模式下静默忽略 */ }
  }

  function restoreReturnPointFromStorage() {
    try {
      var raw = window.sessionStorage.getItem(RETURN_KEY);
      if (!raw) return;
      var v = JSON.parse(raw);
      if (v && typeof v.y === "number" && v.y > 0 && Date.now() - v.at < 30 * 60 * 1000) {
        // 返回点只在「从列表进入详情」时使用，且 closeRoute 后立即清除，
        // 因此首页/新标签页打开时不会误用；这里只需恢复即可
        state.returnPoint = { y: v.y, el: null };
      }
    } catch (e) {}
  }

  function closeRoute(silent) {
    routeSeq++;
    if (routeCtrl) routeCtrl.abort();
    var section = $("detail");
    section.hidden = true;
    $("detailShell").hidden = true;
    $("detailBody").innerHTML = "";
    $("articleToc").hidden = true;
    $("projects").hidden = false;
    $("articles").hidden = false;
    activeRoute = { type: "home", id: null };
    $("readingProgress").firstElementChild.style.width = "0";
    if (!silent) {
      var saved = state.returnPoint;
      state.scrollRestore = null;
      try { window.sessionStorage.removeItem(RETURN_KEY); } catch (e) {}
      var targetY = saved ? saved.y : 0;
      var targetEl = saved ? saved.el : null;
      // 临时关闭平滑滚动，保证返回列表时位置瞬时归位而非缓慢滑回去
      var prevBehavior = root.style.scrollBehavior;
      root.style.scrollBehavior = "auto";
      var tries = 0;
      var settle = function () {
        window.scrollTo(0, targetY);
        tries += 1;
        // 列表恢复后文档高度分帧增长，必要时多等几帧再归位一次
        if (tries < 4 && Math.abs(window.pageYOffset - targetY) > 2) {
          window.requestAnimationFrame(settle);
        } else {
          root.style.scrollBehavior = prevBehavior;
          if (targetEl && typeof targetEl.focus === "function" && document.contains(targetEl)) {
            try { targetEl.focus({ preventScroll: true }); } catch (e) {}
          }
        }
      };
      window.requestAnimationFrame(settle);
    }
  }

  function renderDetailError(err, route) {
    $("detailTitle").textContent = "内容载入失败";
    $("detailMeta").textContent = "";
    $("detailBody").innerHTML =
      '<p>' + esc(err && err.message ? err.message : "请求未能完成。") + "</p>" +
      '<p><button type="button" class="btn btn-quiet btn-sm" id="detailRetry">重试</button></p>';
    var retry = $("detailRetry");
    if (retry) retry.addEventListener("click", function () { openRoute(route); });
  }

  function renderArticleDetail(item) {
    activeRoute = { type: "article", id: item.id };
    $("detailKicker").textContent = "实测手记 · " + item.category;
    $("detailTitle").textContent = item.title;
    $("detailMeta").innerHTML =
      "<span>" + esc(item.date) + "</span><span>约 " + esc(item.readingMinutes) + " 分钟</span>" +
      "<span>" + item.tags.map(function (t) { return "#" + esc(t); }).join(" ") + "</span>";
    $("detailBody").innerHTML = item.bodyHtml;
    $("detailBody").classList.add("prose");

    var toc = $("articleToc");
    if (item.toc && item.toc.length) {
      toc.innerHTML = '<p class="toc-title">目录</p><ul class="toc-list">' + item.toc.map(function (s) {
        return '<li><button type="button" class="toc-link" data-toc="' + esc(s.id) + '" data-level="' + esc(s.level) + '">' + esc(s.title) + "</button></li>";
      }).join("") + "</ul>";
      toc.hidden = false;
    } else {
      toc.innerHTML = "";
      toc.hidden = true;
    }

    $("articlePrev").hidden = false;
    $("articleNext").hidden = false;
    $("articlePrev").dataset.id = item.prevArticle.id;
    $("articleNext").dataset.id = item.nextArticle.id;
    $("articlePrev").textContent = "‹ 上一篇";
    $("articleNext").textContent = "下一篇 ›";

    // 记录目录锚点，供 hashchange 时跳转
    state.tocIds = item.toc.map(function (s) { return s.id; });
    updateSpy();
    saveState();
  }

  function renderProjectDetail(item) {
    activeRoute = { type: "project", id: item.id };
    $("detailKicker").textContent = "项目方案 · " + item.categoryLabel;
    $("detailTitle").textContent = item.title;
    $("detailMeta").innerHTML =
      "<span>" + esc(item.date) + "</span><span>复杂度 " + esc(item.depthScore) + " / 100</span><span>" + esc(item.durationHint) + "</span>";
    $("articlePrev").hidden = true;
    $("articleNext").hidden = true;
    $("articleToc").hidden = true;
    var fav = state.favorites.indexOf(item.id) !== -1;
    var cmp = state.compareIds.indexOf(item.id) !== -1;
    $("detailBody").innerHTML =
      '<div class="project-detail">' +
        '<section class="pd-block"><p class="pd-label">项目背景</p><div class="pd-paras">' + (item.detailParagraphs || []).map(function (p) { return "<p>" + esc(p) + "</p>"; }).join("") + "</div></section>" +
        '<section class="pd-block"><p class="pd-label">适用场景</p><p>' + esc(item.scenario) + "</p></section>" +
        '<section class="pd-block"><p class="pd-label">核心交付物</p><ul class="pd-deliverables">' + (item.deliverables || []).map(function (d) { return "<li>" + esc(d) + "</li>"; }).join("") + "</ul></section>" +
        '<section class="pd-block"><p class="pd-label">量化能力</p>' + metricBarsHtml(item) + "</section>" +
        '<section class="pd-block"><p class="pd-label">架构说明</p><div class="pd-arch">' + esc(item.architectureNotes) + "</div></section>" +
        '<div class="pd-actions">' +
          '<button type="button" class="btn btn-primary btn-sm" data-detail-fav="' + esc(item.id) + '" aria-pressed="' + fav + '">' + (fav ? "★ 已收藏" : "☆ 收藏项目") + "</button>" +
          '<button type="button" class="btn btn-quiet btn-sm" data-detail-cmp="' + esc(item.id) + '" aria-pressed="' + cmp + '">' + (cmp ? "✓ 已加入对比" : "+ 加入对比") + "</button>" +
        "</div>" +
      "</div>";
    $("detailBody").classList.remove("prose");
    saveState();
  }

  function openDetail(type, id) {
    // 仅在从列表进入时记录一次返回点；连续翻篇保持首次记录，避免被中途滚动覆盖
    if (activeRoute.type === "home") captureReturnPoint();
    var h = "#" + type + "/" + encodeURIComponent(id);
    try {
      history.pushState(history.state, "", h);
    } catch (e) {
      try { location.hash = h; } catch (e2) {}
    }
    openRoute({ type: type, id: id });
  }

  function routeFromHash() {
    var route = parseHash();
    if (route.type === "home") {
      var leaving = activeRoute.type !== "home";
      if (leaving) closeRoute(false);
      else closeRoute(true);
    } else {
      var same = activeRoute.type === route.type && activeRoute.id === route.id;
      if (!same) {
        openRoute(route, true);
      } else if (route.anchor) {
        jumpToToc(route.anchor);
      }
    }
  }

  /* --------------------------------------------------------------- 目录高亮与阅读进度 */

  var tocLinks = [];
  var spyTimer = null;

  function updateSpy() {
    var body = $("detailBody");
    if (!body) return;
    var toc = $("articleToc");
    if (!toc.hidden && tocLinks.length === 0) {
      tocLinks = Array.prototype.slice.call(toc.querySelectorAll(".toc-link"));
    }
    var links = tocLinks;
    if (!links.length) return;
    var anchorTop = ($("siteHeader") ? $("siteHeader").offsetHeight : 64) + 24;
    var current = null;
    links.forEach(function (link) {
      var id = link.getAttribute("data-toc");
      var el = document.getElementById(id);
      if (!el) return;
      if (el.getBoundingClientRect().top - anchorTop <= 8) current = link;
    });
    links.forEach(function (link) {
      var on = link === current;
      link.setAttribute("aria-current", on ? "true" : "false");
      if (on && typeof link.scrollIntoView === "function" && toc.scrollWidth > toc.clientWidth + 4) {
        link.scrollIntoView({ block: "nearest", inline: "center", behavior: "smooth" });
      }
    });
  }

  function updateReadingProgress() {
    if (activeRoute.type !== "article") {
      $("readingProgress").firstElementChild.style.width = "0";
      return;
    }
    var body = $("detailBody");
    var rect = body.getBoundingClientRect();
    var total = rect.height - window.innerHeight * 0.35;
    var scrolled = -rect.top + window.innerHeight * 0.2;
    var pct = total > 0 ? Math.max(0, Math.min(1, scrolled / total)) : (scrolled > 0 ? 1 : 0);
    $("readingProgress").firstElementChild.style.width = (pct * 100).toFixed(1) + "%";
  }

  function onScroll() {
    var header = $("siteHeader");
    header.classList.toggle("is-scrolled", window.pageYOffset > 8);
    if (activeRoute.type !== "home") {
      updateReadingProgress();
      if (spyTimer) return;
      spyTimer = setTimeout(function () {
        spyTimer = null;
        updateSpy();
      }, 80);
    }
  }

  function jumpToToc(id) {
    var el = document.getElementById(id);
    if (!el) return;
    var offset = ($("siteHeader") ? $("siteHeader").offsetHeight : 64) + 20;
    window.scrollTo({ top: el.getBoundingClientRect().top + window.pageYOffset - offset, behavior: "smooth" });
    if (history.replaceState) {
      history.replaceState(null, "", "#article/" + encodeURIComponent(activeRoute.id) + "@" + encodeURIComponent(id));
    }
  }

  /* --------------------------------------------------------------- 排期测算 */

  var planSeq = 0;
  var planCtrl = null;
  var planInitialized = false;

  function snapshotPlan() {
    return clone(state.plan);
  }

  function planKey(p) {
    return JSON.stringify({ m: p.modeId, a: p.addonIds.slice().sort(), s: p.scaleId, w: p.startWeek });
  }

  function pushHistory(snap) {
    if (state.historyIndex >= 0 && state.historyIndex < state.history.length - 1) {
      state.history = state.history.slice(0, state.historyIndex + 1);
    }
    var last = state.history[state.history.length - 1];
    if (last && planKey(last) === planKey(snap)) return;
    state.history.push(clone(snap));
    if (state.history.length > 40) state.history.shift();
    state.historyIndex = state.history.length - 1;
    syncHistoryButtons();
  }

  function syncHistoryButtons() {
    var undo = $("workbenchUndo");
    var redo = $("workbenchRedo");
    var canUndo = state.historyIndex > 0;
    var canRedo = state.historyIndex < state.history.length - 1;
    undo.disabled = !canUndo;
    redo.disabled = !canRedo;
    undo.setAttribute("aria-disabled", String(!canUndo));
    redo.setAttribute("aria-disabled", String(!canRedo));
  }

  function initPlan() {
    var cat = state.bootstrap.plannerCatalog;
    state.plan = state.planDraft ? clone(state.planDraft) : clone(state.bootstrap.defaultPlan);
    renderPlanControls();
    pushHistory(snapshotPlan());
    syncHistoryButtons();
    evaluate();
  }

  function renderPlanControls() {
    var cat = state.bootstrap.plannerCatalog;
    var plan = state.plan;

    $("estTypeList").innerHTML = cat.modes.map(function (m) {
      var on = m.id === plan.modeId;
      return (
        '<button type="button" class="est-type" data-testid="est-type" data-mode="' + esc(m.id) + '" aria-pressed="' + on + '" data-active="' + on + '">' +
          '<span class="est-type-name">' + esc(m.label) + "</span>" +
          '<span class="est-type-desc">' + esc(m.description) + "</span>" +
          '<span class="est-type-desc">基础 ' + esc(m.baseWeeks) + " 周 · " + esc(m.baseMinK) + "k–" + esc(m.baseMaxK) + "k</span>" +
        "</button>"
      );
    }).join("");

    $("estAddonList").innerHTML = cat.addons.map(function (a) {
      var on = plan.addonIds.indexOf(a.id) !== -1;
      return (
        '<label class="est-addon" data-testid="est-addon" data-addon="' + esc(a.id) + '" data-active="' + on + '">' +
          '<input type="checkbox" data-addon-input="' + esc(a.id) + '" ' + (on ? "checked" : "") + "/>" +
          '<span>' + esc(a.label) + '<span class="addon-meta">+' + esc(a.addWeeks) + " 周 · +" + esc(a.addMinK) + "k–" + esc(a.addMaxK) + "k</span></span>" +
        "</label>"
      );
    }).join("");

    $("estScale").innerHTML = cat.scales.map(function (s) {
      return '<option value="' + esc(s.id) + '">' + esc(s.label) + "</option>";
    }).join("");
    $("estScale").value = plan.scaleId;

    $("estStartWeek").innerHTML = cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; }).map(function (w) {
      return '<option value="' + esc(w.week) + '">' + esc(w.label) + (w.busy ? "（已约满）" : "") + "</option>";
    }).join("");
    $("estStartWeek").value = plan.startWeek;

    renderCalendarStrip();
  }

  function syncPlanControls() {
    var plan = state.plan;
    Array.prototype.forEach.call($("estTypeList").querySelectorAll("[data-testid='est-type']"), function (el) {
      var on = el.getAttribute("data-mode") === plan.modeId;
      el.setAttribute("aria-pressed", String(on));
      el.setAttribute("data-active", String(on));
    });
    Array.prototype.forEach.call($("estAddonList").querySelectorAll("[data-testid='est-addon']"), function (el) {
      var id = el.getAttribute("data-addon");
      var on = plan.addonIds.indexOf(id) !== -1;
      el.setAttribute("data-active", String(on));
      var input = el.querySelector("input");
      if (input) input.checked = on;
    });
    $("estScale").value = plan.scaleId;
    $("estStartWeek").value = plan.startWeek;
  }

  function renderCalendarStrip() {
    var cat = state.bootstrap.plannerCatalog;
    var strip = $("calendarStrip");
    if (!strip) return;
    var plan = state.plan;
    var result = state.planResult;
    var startIdx = cat.calendarWeeks.findIndex(function (w) { return w.week === plan.startWeek; });
    var span = result ? result.totalWeeks : 0;
    strip.innerHTML = cat.calendarWeeks.map(function (w) {
      var inSpan = startIdx >= 0 && w.index >= startIdx && w.index < startIdx + span;
      var cls = "cal-week" + (w.busy ? " is-busy" : "") + (inSpan ? " is-span" : "") + (w.index === startIdx ? " is-start" : "");
      var tag = w.busy ? "约满" : (w.selectableAsStart ? "可启动" : "可排期");
      return '<div class="' + cls + '" title="' + esc(w.label + (w.busyReason ? " · " + w.busyReason : "")) + '">' +
        '<span class="cw-label">' + esc(w.week.replace("2026-", "").replace("2027-", "")) + "</span>" +
        '<span class="cw-tag">' + esc(tag) + "</span></div>";
    }).join("");
    strip.setAttribute("aria-label", "未来 14 周档期忙闲，其中 " + (result ? result.totalWeeks : 0) + " 周为本次方案占用");
  }

  function skeletonResult() {
    $("estResult").innerHTML =
      '<div class="est-skeleton"><div class="skel-line" style="width:35%;height:22px"></div><div class="skel-line" style="width:60%;margin-top:.4rem"></div><div class="skel-line" style="width:80%;margin-top:.6rem"></div><div class="skel-line" style="width:55%;margin-top:.4rem"></div></div>';
  }

  function evaluate() {
    if (!state.plan) return;
    if (planCtrl) planCtrl.abort();
    planCtrl = new AbortController();
    var seq = ++planSeq;
    var wasLoading = state.planLoading;
    state.planLoading = true;
    if (!wasLoading) $("estResult").classList.add("is-loading");
    if (!state.planResult) skeletonResult();

    API.evaluatePlan(clone(state.plan), { signal: planCtrl.signal })
      .then(function (res) {
        if (seq !== planSeq) return;
        state.planLoading = false;
        state.planResult = res;
        $("estResult").classList.remove("is-loading");
        renderPlanResult(res);
        renderMilestones(res);
        renderCalendarStrip();
      })
      .catch(function (err) {
        if (isAbort(err) || seq !== planSeq) return;
        state.planLoading = false;
        $("estResult").classList.remove("is-loading");
        $("estResult").innerHTML = '<p class="field-error">测算失败：' + esc(err && err.message ? err.message : "未知错误") + "</p>";
      });
  }

  function nearestFreeWeek(plan, totalWeeks) {
    var cat = state.bootstrap.plannerCatalog;
    var starts = cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; });
    var curIdx = cat.calendarWeeks.findIndex(function (w) { return w.week === plan.startWeek; });
    var ordered = starts.slice().sort(function (a, b) {
      var da = Math.abs(a.index - curIdx);
      var db = Math.abs(b.index - curIdx);
      if (da !== db) return da - db;
      return a.index - b.index;
    });
    for (var i = 0; i < ordered.length; i++) {
      var s = ordered[i];
      if (s.index === curIdx) continue;
      var span = cat.calendarWeeks.slice(s.index, s.index + totalWeeks);
      if (span.length < totalWeeks) continue;
      var ok = span.every(function (w) { return !w.busy; });
      if (ok) return s;
    }
    return null;
  }

  function renderPlanResult(res) {
    var box = $("estResult");
    var conflict = res.conflict && res.conflict.hasConflict;
    var html = "";
    html +=
      '<div class="est-headline">' +
        '<div class="est-budget"><span class="est-budget-num">' + esc(res.budgetMinK) + "k–" + esc(res.budgetMaxK) + "k</span><span class=\"est-budget-unit\">参考预算</span></div>" +
        '<div class="est-cycle">总周期 <strong>' + esc(res.totalWeeks) + " 周</strong><br/>" + esc(res.startWeekLabel) + " – " + esc(res.endWeekLabel) + "</div>" +
      "</div>" +
      '<dl class="est-facts">' +
        "<div><dt>合作模式</dt><dd>" + esc(res.modeLabel) + "</dd></div>" +
        "<div><dt>附加模块</dt><dd>" + (res.addonLabels.length ? esc(res.addonLabels.join("、")) : "未选") + "</dd></div>" +
        "<div><dt>业务规模</dt><dd>" + esc(res.scaleLabel) + "</dd></div>" +
        "<div><dt>启动周次</dt><dd>" + esc(res.startWeekLabel) + "</dd></div>" +
      "</dl>";

    if (conflict) {
      var totalWeeks = res.totalWeeks;
      var fix = nearestFreeWeek(state.plan, totalWeeks);
      html +=
        '<div class="conflict-box" role="alert">' +
          '<div class="conflict-head">⚠ 档期冲突：所选时段撞上已约满周次</div>' +
          '<ul class="conflict-list">' + res.conflict.busyWeeks.map(function (b) {
            return "<li><strong>" + esc(b.label) + "</strong> — " + esc(b.reason) + "</li>";
          }).join("") + "</ul>" +
          '<div class="conflict-actions">' +
            (fix
              ? '<button type="button" class="btn-fix" data-fix-week="' + esc(fix.week) + '">一键顺延到 ' + esc(fix.label) + "（连续空闲 " + esc(totalWeeks) + " 周）</button>"
              : '<span style="font-size:.8rem">当前周期较长，近期窗口内没有连续空闲档期，建议减少附加模块或缩短合作规模。</span>') +
            '<button type="button" class="btn btn-quiet btn-sm" data-fix-reduce="1">缩减模块看可行档期</button>' +
          "</div>" +
        "</div>";
    } else {
      html += '<div class="conflict-clear"><span aria-hidden="true">✓</span> 档期检查通过：所选时段无存量客户占用，可放心带入咨询单。</div>';
    }
    box.innerHTML = html;
  }

  function renderMilestones(res) {
    $("estMilestones").innerHTML = res.milestones.map(function (m, i) {
      return (
        '<li><span class="ms-idx">' + (i + 1) + "</span>" +
          '<div class="ms-body"><span class="ms-phase">' + esc(m.phase) + " · " + esc(m.weeks) + ' 周</span>' +
          '<span class="ms-title">' + esc(m.title) + "</span>" +
          '<span class="ms-range">' + esc(m.weekRangeLabel) + "</span>" +
          '<span class="ms-deliverable">交付：' + esc(m.deliverable) + "</span></div></li>"
      );
    }).join("");
  }

  function mutatePlan(mutator, label) {
    if (!state.plan) return;
    var before = planKey(state.plan);
    mutator(state.plan);
    if (planKey(state.plan) !== before) {
      // 先把「变更后」状态写入历史栈，撤销即可精确回到上一步
      pushHistory(snapshotPlan());
    }
    state.planDirty = true;
    state.planDraft = clone(state.plan);
    syncPlanControls();
    saveState();
    evaluate();
  }

  function undo() {
    if (state.historyIndex <= 0) return;
    state.historyIndex--;
    applyHistory();
    toast("已撤销：恢复到「" + describePlan(state.history[state.historyIndex]) + "」");
  }

  function redo() {
    if (state.historyIndex >= state.history.length - 1) return;
    state.historyIndex++;
    applyHistory();
    toast("已重做：" + describePlan(state.history[state.historyIndex]));
  }

  function applyHistory() {
    state.plan = clone(state.history[state.historyIndex]);
    state.planDraft = clone(state.plan);
    state.planDirty = true;
    syncPlanControls();
    syncHistoryButtons();
    saveState();
    evaluate();
  }

  function describePlan(p) {
    var cat = state.bootstrap && state.bootstrap.plannerCatalog;
    if (!cat || !p) return "默认配置";
    var mode = cat.modes.find(function (m) { return m.id === p.modeId; });
    var week = cat.calendarWeeks.find(function (w) { return w.week === p.startWeek; });
    return (mode ? mode.label : p.modeId) + " · " + (week ? week.label : p.startWeek);
  }

  function resetPlan() {
    if (!state.bootstrap) return;
    pushHistory(snapshotPlan());
    state.plan = clone(state.bootstrap.defaultPlan);
    state.planDirty = false;
    state.planDraft = null;
    state.planHasDraft = false;
    syncPlanControls();
    saveState();
    evaluate();
    toast("已重置为默认测算配置");
  }

  function applyPlanToContact() {
    if (!state.plan || !state.planResult) return;
    var res = state.planResult;
    var chips = [];
    if (state.compareIds.length) {
      var byId = {};
      state.projects.forEach(function (p) { byId[p.id] = p; });
      chips.push("已选对比项目：" + state.compareIds.map(function (id) { return (byId[id] || {}).title || id; }).join(" / "));
    }
    chips.push("意向方案：" + res.modeLabel + "｜" + res.startWeekLabel + " 启动，共 " + res.totalWeeks + " 周，参考预算 " + res.budgetMinK + "k–" + res.budgetMaxK + "k");
    chips.push("附加模块：" + (res.addonLabels.length ? res.addonLabels.join("、") : "无"));
    chips.push("业务规模：" + res.scaleLabel);
    chips.push("档期状态：" + (res.conflict.hasConflict ? "⚠ 仍有冲突，建议先顺延到空闲档期再提交" : "✓ 无冲突"));
    $("planChip").hidden = false;
    $("planChip").innerHTML = "<strong>即将带入的方案</strong>" + chips.map(function (c) { return "<span>" + esc(c) + "</span>"; }).join("");

    var message = state.contactDraft.message || "";
    var block = "【方案参考】\n" + chips.join("\n");
    if (message.indexOf("【方案参考】") !== -1) {
      message = message.replace(/【方案参考】[\s\S]*$/, block);
    } else {
      message = message.trim() ? message.trim() + "\n\n" + block : block;
    }
    state.contactDraft.message = message;
    $("contactMessage").value = message;
    updateMessageCounter();
    clearFieldError("message");
    saveState();
    scrollToEl($("contact-section"), ($("siteHeader") ? $("siteHeader").offsetHeight : 64) + 12);
    setTimeout(function () {
      var ta = $("contactMessage");
      if (ta) {
        try { ta.focus({ preventScroll: true }); } catch (e) {}
      }
    }, 320);
    toast("方案已带入留言框（原有内容已保留）");
  }

  /* --------------------------------------------------------------- 咨询表单 */

  function updateMessageCounter() {
    var len = ($("contactMessage").value || "").length;
    var c = $("msgCounter");
    c.textContent = len + " / 500";
    c.classList.toggle("is-over", len > 500);
  }

  function setFieldError(field, msg) {
    var wrap = document.querySelector('.field[data-field="' + field + '"]');
    if (!wrap) return;
    wrap.classList.add("is-invalid");
    var input = wrap.querySelector(".input");
    if (input) input.setAttribute("aria-invalid", "true");
    var box = wrap.querySelector(".field-error");
    if (box) {
      box.hidden = false;
      box.textContent = msg;
    }
  }

  function clearFieldError(field) {
    var wrap = document.querySelector('.field[data-field="' + field + '"]');
    if (!wrap) return;
    wrap.classList.remove("is-invalid");
    var input = wrap.querySelector(".input");
    if (input) input.removeAttribute("aria-invalid");
    var box = wrap.querySelector(".field-error");
    if (box) {
      box.hidden = true;
      box.textContent = "";
    }
  }

  function clearAllFieldErrors() {
    ["name", "email", "message"].forEach(clearFieldError);
  }

  function showContactError(html, busy) {
    var el = $("contactError");
    el.hidden = false;
    el.classList.toggle("is-busy", !!busy);
    el.innerHTML = html;
  }

  function hideContactError() {
    var el = $("contactError");
    el.hidden = true;
    el.innerHTML = "";
    el.classList.remove("is-busy");
  }

  function setSubmitting(on) {
    state.submitting = on;
    var btn = $("contactSubmit");
    btn.classList.toggle("is-busy", on);
    btn.disabled = on;
    btn.setAttribute("aria-busy", String(on));
    btn.querySelector(".btn-label").textContent = on ? "提交中…" : "提交咨询单";
  }

  function validateForm() {
    clearAllFieldErrors();
    var ok = true;
    var name = ($("contactName").value || "").trim();
    var email = ($("contactEmail").value || "").trim();
    var message = ($("contactMessage").value || "").trim();

    if (!name) {
      setFieldError("name", "请填写姓名或团队称呼。");
      ok = false;
    }
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email)) {
      setFieldError("email", "邮箱格式不正确，例如 name@company.com。");
      ok = false;
    }
    if (message.length < 10) {
      setFieldError("message", "合作留言至少 10 字（当前 " + message.length + " 字）。");
      ok = false;
    } else if (message.length > 500) {
      setFieldError("message", "合作留言最多 500 字（当前 " + message.length + " 字）。");
      ok = false;
    }
    return ok;
  }

  function buildPayload() {
    var payload = {
      name: ($("contactName").value || "").trim(),
      email: ($("contactEmail").value || "").trim(),
      message: ($("contactMessage").value || "").trim()
    };
    if (state.compareIds.length) payload.comparedProjectIds = state.compareIds.slice();
    if (state.plan && state.planResult && !state.planResult.conflict.hasConflict) {
      payload.planSnapshot = {
        modeId: state.plan.modeId,
        addonIds: state.plan.addonIds.slice(),
        scaleId: state.plan.scaleId,
        startWeek: state.plan.startWeek
      };
    }
    return payload;
  }

  function submitInquiry(retry) {
    if (state.submitting) return;
    hideContactError();
    clearFieldError("message");

    if (!retry) {
      if (!validateForm()) {
        showContactError("请先修正上方标红的字段再提交。", false);
        var firstBad = document.querySelector(".field.is-invalid .input");
        if (firstBad) firstBad.focus();
        return;
      }
    }
    var payload = state.lastSubmitPayload && retry ? state.lastSubmitPayload : buildPayload();
    state.lastSubmitPayload = payload;

    setSubmitting(true);
    API.submitInquiry(payload)
      .then(function (res) {
        setSubmitting(false);
        state.receipt = res;
        showReceipt(res);
        state.contactDraft = { name: "", email: "", message: "" };
        $("contactName").value = "";
        $("contactEmail").value = "";
        $("contactMessage").value = "";
        updateMessageCounter();
        saveState();
        toast("咨询单提交成功：" + res.inquiryId);
      })
      .catch(function (err) {
        setSubmitting(false);
        if (isAbort(err)) return;
        handleSubmitError(err);
      });
  }

  function handleSubmitError(err) {
    var code = err && err.code;
    if (code === "VALIDATION_ERROR") {
      if (err.field) setFieldError(err.field, err.message);
      showContactError(esc(err.message), false);
    } else if (code === "SCHEDULE_CONFLICT") {
      showContactError(
        esc(err.message) + ' <button type="button" class="error-retry" data-jump-plan="1">去调整排期</button>',
        false
      );
    } else if (code === "SERVICE_BUSY") {
      showContactError(
        "咨询网关瞬时繁忙（503），你的填写内容与方案已完整保留。 " +
        '<button type="button" class="error-retry" data-retry-submit="1">重试提交</button>',
        true
      );
    } else if (code === "DUPLICATE_SUBMIT") {
      showContactError("上一笔咨询仍在处理中，请稍候。", true);
    } else {
      showContactError(esc((err && err.message) || "提交失败，请稍后再试。"), true);
    }
  }

  function showReceipt(res) {
    var r = $("contactReceipt");
    r.hidden = false;
    $("receiptId").textContent = res.inquiryId;
    $("receiptSummary").textContent = res.formattedSummary;
    $("contactSubmit").hidden = true;
    hideContactError();
    scrollToEl(r, ($("siteHeader") ? $("siteHeader").offsetHeight : 64) + 20);
  }

  function resetContactForm() {
    $("contactReceipt").hidden = true;
    $("contactSubmit").hidden = false;
    $("receiptId").textContent = "";
    $("receiptSummary").textContent = "";
    hideContactError();
    clearAllFieldErrors();
    updateMessageCounter();
    scrollToEl($("contact-section"), ($("siteHeader") ? $("siteHeader").offsetHeight : 64) + 12);
    setTimeout(function () {
      var el = $("contactName");
      if (el) try { el.focus({ preventScroll: true }); } catch (e) {}
    }, 260);
  }

  function copyReceipt() {
    var text = $("receiptSummary").textContent;
    if (!text) return;
    var done = function () {
      var btn = $("contactCopy");
      btn.textContent = "✓ 已复制";
      toast("回执摘要已复制到剪贴板");
      setTimeout(function () { btn.textContent = "复制回执摘要"; }, 1600);
    };
    var fail = function () {
      toast("复制失败，请手动选择文本复制", "warn");
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, fail);
    } else {
      try {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        document.body.removeChild(ta);
        done();
      } catch (e) {
        fail();
      }
    }
  }

  /* --------------------------------------------------------------- 首屏初始化 */

  function renderHero(bootstrap) {
    var p = bootstrap.profile;
    $("heroStudio").textContent = p.studio;
    $("heroName").textContent = p.name;
    $("heroTitle").textContent = p.title;
    $("heroTagline").textContent = p.tagline;
    $("heroBio").textContent = p.bio;
    $("heroLocation").textContent = p.location;
    $("heroMetrics").innerHTML = p.metrics.map(function (m) {
      return "<div><dt>" + esc(m.label) + "</dt><dd>" + esc(m.value) + "</dd></div>";
    }).join("");
    document.querySelector(".demo-text").textContent = p.demoNotice;
    $("contactEmailNote").innerHTML =
      "演示联系邮箱：<strong>" + esc(p.contactEmail) + "</strong> · " + esc(p.contactEmailNote);
  }

  function restoreContactDraft() {
    var d = state.contactDraft;
    $("contactName").value = d.name || "";
    $("contactEmail").value = d.email || "";
    $("contactMessage").value = d.message || "";
    updateMessageCounter();
  }

  function applyInitialCatalogParams() {
    if (state.category === "all") return;
    // 保持持久化筛选，但校验分类字典存在
    var cats = state.bootstrap.categories || [];
    if (!cats.some(function (c) { return c.id === state.category; })) state.category = "all";
  }

  /* --------------------------------------------------------------- 事件绑定 */

  function bindEvents() {
    $("themeToggle").addEventListener("click", toggleTheme);

    // 搜索
    var search = $("searchInput");
    search.addEventListener("input", function () {
      state.query = search.value.trim();
      $("searchClear").hidden = !state.query;
      scheduleCatalog();
    });
    search.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && search.value) {
        search.value = "";
        state.query = "";
        $("searchClear").hidden = true;
        requestCatalog();
      }
    });
    $("searchClear").addEventListener("click", function () {
      search.value = "";
      state.query = "";
      $("searchClear").hidden = true;
      requestCatalog();
      search.focus();
    });

    // 分类
    $("categoryFilter").addEventListener("click", function (e) {
      var chip = e.target.closest("[data-testid='category-option']");
      if (!chip) return;
      var cat = chip.getAttribute("data-category");
      if (cat === state.category) return;
      state.category = cat;
      syncFilterUI();
      requestCatalog();
    });

    // 收藏筛选
    $("favoriteFilter").addEventListener("click", function () {
      state.favoritesOnly = !state.favoritesOnly;
      syncFilterUI();
      requestCatalog();
    });

    // 排序
    $("sortControl").addEventListener("change", function () {
      state.sortBy = $("sortControl").value;
      requestCatalog();
    });

    // 空状态操作
    $("emptyState").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-act]");
      if (!btn) return;
      var act = btn.getAttribute("data-act");
      if (act === "favoff") {
        state.favoritesOnly = false;
      } else if (act === "cat-all") {
        state.category = "all";
      } else if (act.indexOf("q:") === 0) {
        state.query = act.slice(2);
        $("searchInput").value = state.query;
      }
      syncFilterUI();
      requestCatalog();
    });
    $("emptyReset").addEventListener("click", clearAllFilters);

    // 列表委托：打开详情 / 收藏 / 对比
    document.addEventListener("click", function (e) {
      var openBtn = e.target.closest("[data-open]");
      if (openBtn) {
        var type = openBtn.getAttribute("data-open");
        var id = openBtn.getAttribute("data-id");
        if (type && id) {
          state.listHash = type + "/" + id;
          openDetail(type, id);
        }
        return;
      }
      var favBtn = e.target.closest("[data-fav]");
      if (favBtn) {
        toggleFavorite(favBtn.getAttribute("data-fav"));
        return;
      }
      var cmpBtn = e.target.closest("[data-cmp]");
      if (cmpBtn) {
        toggleCompare(cmpBtn.getAttribute("data-cmp"));
        return;
      }
      var rmBtn = e.target.closest("[data-rm]");
      if (rmBtn) {
        removeCompare(rmBtn.getAttribute("data-rm"));
        return;
      }
      var detailFav = e.target.closest("[data-detail-fav]");
      if (detailFav) {
        var dfId = detailFav.getAttribute("data-detail-fav");
        toggleFavorite(dfId);
        var on = state.favorites.indexOf(dfId) !== -1;
        detailFav.textContent = on ? "★ 已收藏" : "☆ 收藏项目";
        detailFav.setAttribute("aria-pressed", String(on));
        return;
      }
      var detailCmp = e.target.closest("[data-detail-cmp]");
      if (detailCmp) {
        var dcId = detailCmp.getAttribute("data-detail-cmp");
        toggleCompare(dcId);
        var dOn = state.compareIds.indexOf(dcId) !== -1;
        detailCmp.textContent = dOn ? "✓ 已加入对比" : "+ 加入对比";
        detailCmp.setAttribute("aria-pressed", String(dOn));
        return;
      }
      var tocBtn = e.target.closest("[data-toc]");
      if (tocBtn) {
        jumpToToc(tocBtn.getAttribute("data-toc"));
        return;
      }
      var fixWeek = e.target.closest("[data-fix-week]");
      if (fixWeek) {
        var wk = fixWeek.getAttribute("data-fix-week");
        mutatePlan(function (p) { p.startWeek = wk; }, "顺延档期");
        toast("已顺延到连续空闲档期");
        return;
      }
      var fixReduce = e.target.closest("[data-fix-reduce]");
      if (fixReduce) {
        mutatePlan(function (p) { p.addonIds = []; }, "缩减模块");
        toast("已清空附加模块，可继续选择档期");
        return;
      }
      var retryBtn = e.target.closest("[data-retry-submit]");
      if (retryBtn) {
        submitInquiry(true);
        return;
      }
      var jumpPlan = e.target.closest("[data-jump-plan]");
      if (jumpPlan) {
        scrollToEl($("estimator-section"), ($("siteHeader") ? $("siteHeader").offsetHeight : 64) + 12);
        return;
      }
      var closeScrim = e.target.closest("[data-close]");
      if (closeScrim) {
        closeCompare();
        return;
      }
    });

    // 详情返回 / 上下篇
    $("detailBack").addEventListener("click", function () {
      if (location.hash && location.hash !== "#top") {
        // 先用 replaceState 摘掉 hash，避免浏览器把 "#top" 当作锚点触发滚动
        try {
          history.replaceState(history.state, "", location.pathname + location.search);
        } catch (e) { /* 某些沙盒环境不支持，静默忽略 */ }
      }
      closeRoute(false);
    });
    $("articlePrev").addEventListener("click", function () {
      var id = $("articlePrev").dataset.id;
      if (id) openDetail("article", id);
    });
    $("articleNext").addEventListener("click", function () {
      var id = $("articleNext").dataset.id;
      if (id) openDetail("article", id);
    });

    // 对比
    $("compareOpen").addEventListener("click", openCompare);
    $("compareClear").addEventListener("click", clearCompare);
    $("compareClose").addEventListener("click", closeCompare);
    $("compareApply").addEventListener("click", function () {
      closeCompare();
      applyPlanToContact();
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        if (!$("comparePanel").hidden) {
          closeCompare();
          return;
        }
      }
      trapFocus(e);
    });

    // 排期测算
    $("estTypeList").addEventListener("click", function (e) {
      var btn = e.target.closest("[data-mode]");
      if (!btn) return;
      var mode = btn.getAttribute("data-mode");
      if (mode === state.plan.modeId) return;
      mutatePlan(function (p) { p.modeId = mode; }, "切换模式");
    });
    $("estAddonList").addEventListener("change", function (e) {
      var input = e.target.closest("[data-addon-input]");
      if (!input) return;
      var id = input.getAttribute("data-addon-input");
      var checked = input.checked;
      mutatePlan(function (p) {
        var i = p.addonIds.indexOf(id);
        if (checked && i === -1) p.addonIds.push(id);
        if (!checked && i !== -1) p.addonIds.splice(i, 1);
      }, "切换模块");
    });
    $("estScale").addEventListener("change", function () {
      mutatePlan(function (p) { p.scaleId = $("estScale").value; }, "切换规模");
    });
    $("estStartWeek").addEventListener("change", function () {
      mutatePlan(function (p) { p.startWeek = $("estStartWeek").value; }, "调整启动周");
    });
    $("estReset").addEventListener("click", resetPlan);
    $("estApply").addEventListener("click", applyPlanToContact);
    $("workbenchUndo").addEventListener("click", undo);
    $("workbenchRedo").addEventListener("click", redo);

    // 表单输入
    $("contactName").addEventListener("input", function () {
      state.contactDraft.name = $("contactName").value;
      if ($("contactName").value.trim()) clearFieldError("name");
      saveState();
    });
    $("contactEmail").addEventListener("input", function () {
      state.contactDraft.email = $("contactEmail").value;
      var v = $("contactEmail").value.trim();
      if (/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(v)) clearFieldError("email");
      saveState();
    });
    $("contactMessage").addEventListener("input", function () {
      state.contactDraft.message = $("contactMessage").value;
      updateMessageCounter();
      var len = $("contactMessage").value.trim().length;
      if (len >= 10 && len <= 500) clearFieldError("message");
      saveState();
    });
    $("contactForm").addEventListener("submit", function (e) {
      e.preventDefault();
      submitInquiry(false);
    });
    $("contactCopy").addEventListener("click", copyReceipt);
    $("contactNew").addEventListener("click", resetContactForm);

    // 键盘快捷键：撤销 / 重做
    document.addEventListener("keydown", function (e) {
      var mod = e.ctrlKey || e.metaKey;
      if (!mod) return;
      var key = (e.key || "").toLowerCase();
      if (key === "z" && !e.shiftKey) {
        if (isTextField(document.activeElement)) return;
        e.preventDefault();
        undo();
      } else if ((key === "y") || (key === "z" && e.shiftKey)) {
        if (isTextField(document.activeElement)) return;
        e.preventDefault();
        redo();
      }
    });

    // 全局 Escape 关闭详情
    document.addEventListener("keydown", function (e) {
      if (e.key !== "Escape") return;
      if (!$("comparePanel").hidden) return;
      if (activeRoute.type !== "home" && !isTextField(document.activeElement)) {
        $("detailBack").click();
      }
    });

    window.addEventListener("hashchange", routeFromHash);
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", function () {
      if (activeRoute.type !== "home") updateReadingProgress();
    });
  }

  /* --------------------------------------------------------------- 启动 */

  function boot() {
    applyTheme();
    restoreReturnPointFromStorage();
    bindEvents();
    updateMessageCounter();

    API.getBootstrap()
      .then(function (bs) {
        state.bootstrap = bs;
        renderHero(bs);
        renderFilters();
        applyInitialCatalogParams();
        restoreContactDraft();
        initPlan();
        renderCompareBar();
        return requestCatalog();
      })
      .then(function () {
        routeFromHash();
        onScroll();
      })
      .catch(function (err) {
        toast("首屏初始化失败：" + (err && err.message ? err.message : "未知错误"), "warn");
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();

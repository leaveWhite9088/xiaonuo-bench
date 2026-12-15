/* =============================================================
   林澈顾问工作台 · app.js
   架构说明：
   - 三条异步通道（检索 / 详情 / 测算）各自持有 AbortController +
     单调递增序号，晚到的旧响应一律丢弃，杜绝慢请求倒灌；
   - 哈希路由（#/proj/<id>、#/art/<id>）支撑刷新、复制链接与
     浏览器前进后退；返回列表时恢复滚动位置与焦点；
   - 工作台快照式撤销栈（对比篮 / 收藏 / 排期配置），键盘
     Ctrl+Z / Ctrl+Shift+Z 仅在非输入态生效，不劫持输入框；
   - 全部业务数据经 window.LincheMockAPI 异步获取，无硬编码。
   ============================================================= */
(function () {
  "use strict";

  /* ==================== 0. 通用工具 ==================== */
  var $ = function (sel, root) { return (root || document).querySelector(sel); };
  var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function icon(name, cls) {
    return '<svg class="icon' + (cls ? " " + cls : "") + '" aria-hidden="true"><use href="#i-' + name + '"/></svg>';
  }
  function debounce(fn, ms) {
    var t = null;
    return function () {
      var args = arguments, self = this;
      clearTimeout(t);
      t = setTimeout(function () { fn.apply(self, args); }, ms);
    };
  }
  function rafGuard(fn) {
    var queued = false;
    return function () {
      if (queued) return;
      queued = true;
      requestAnimationFrame(function () { queued = false; fn(); });
    };
  }
  function shortWeek(label) {
    return String(label).replace("月第", "·").replace("周", "");
  }
  function clone(o) { return JSON.parse(JSON.stringify(o)); }

  /* ==================== 1. 本地持久化 ==================== */
  var LS_PREFIX = "linche.v1.";
  var LS = {
    get: function (k, d) {
      try {
        var raw = localStorage.getItem(LS_PREFIX + k);
        return raw == null ? d : JSON.parse(raw);
      } catch (e) { return d; }
    },
    set: function (k, v) {
      try { localStorage.setItem(LS_PREFIX + k, JSON.stringify(v)); } catch (e) { /* 隐私模式等场景静默降级 */ }
    },
    del: function (k) {
      try { localStorage.removeItem(LS_PREFIX + k); } catch (e) {}
    }
  };

  /* ==================== 2. 竞态安全异步通道 ==================== */
  function makeChannel() {
    var seq = 0;
    var ctrl = null;
    return function run(task) {
      if (ctrl) { try { ctrl.abort(); } catch (e) {} }
      var myCtrl = new AbortController();
      ctrl = myCtrl;
      var mySeq = ++seq;
      return task({ signal: myCtrl.signal }).then(
        function (data) { return mySeq === seq ? { ok: true, data: data } : { ok: false, stale: true }; },
        function (err) { return mySeq === seq ? { ok: false, err: err } : { ok: false, stale: true }; }
      );
    };
  }
  var listCh = makeChannel();
  var detailCh = makeChannel();
  var planCh = makeChannel();

  /* ==================== 3. 全局状态 ==================== */
  var state = {
    boot: null,
    filters: LS.get("filters", { query: "", category: "all", sortBy: "featured", favoritesOnly: false }),
    listData: { projects: [], articles: [] },
    listLoaded: false,
    projectIndex: {},                    // id -> ProjectSummary 索引（对比面板取数用）
    favIds: new Set(LS.get("favIds", [])),
    compareIds: LS.get("compareIds", []).slice(0, 3),
    plan: null,
    planResult: null,
    planPending: false,
    detail: { active: false, type: null, id: null, data: null, loading: false, originFocus: null, originScroll: 0 },
    form: { attached: LS.get("formAttach", null), submitting: false, receipt: null },
    undoStack: [],
    redoStack: [],
    routePushes: 0,
    spy: null
  };

  var U = {}; // DOM 引用集合，init 时填充

  /* ==================== 4. 轻提示 ==================== */
  function toast(msg, kind) {
    var iconName = kind === "ok" ? "check" : kind === "warn" || kind === "err" ? "alert" : "info";
    var node = document.createElement("div");
    node.className = "toast t-" + (kind || "info");
    node.innerHTML = icon(iconName) + "<span>" + esc(msg) + "</span>";
    U.toasts.appendChild(node);
    requestAnimationFrame(function () { node.classList.add("show"); });
    setTimeout(function () {
      node.classList.remove("show");
      setTimeout(function () { node.remove(); }, 300);
    }, 2800);
  }

  /* ==================== 5. 主题 ==================== */
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
  }
  function toggleTheme() {
    var next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    applyTheme(next);
    LS.set("theme", next);
  }

  /* ==================== 6. 首屏引导 ==================== */
  function bootFail() {
    var box = $("#hero-bio");
    if (box) box.textContent = "本地模拟服务初始化失败，请确认 mock_backend.js 与页面同目录后刷新重试。";
  }

  function renderHero() {
    var p = state.boot.profile;
    $("#hero-studio").textContent = p.studio;
    $("#hero-location").textContent = p.location;
    $("#hero-bio").textContent = p.bio;
    $("#demo-notice-text").textContent = p.demoNotice;
    /* 主标题由接口 tagline 数据驱动，避免硬编码后端文案 */
    var parts = String(p.tagline || "").split("，");
    $("#hero-title").innerHTML = parts.length >= 2
      ? esc(parts[0]) + "，<br />打磨成<em>" + esc(parts.slice(1).join("，")) + "</em>"
      : esc(p.tagline || "");
    $("#hero-metrics").innerHTML = p.metrics.map(function (m) {
      return '<div class="metric-card"><small>' + esc(m.label) + '</small><strong>' + esc(m.value) + "</strong></div>";
    }).join("");
    $("#contact-email-text").textContent = p.contactEmail;
    $("#contact-email-note").textContent = p.contactEmailNote;
    $("#contact-location").textContent = p.location;
    $("#contact-demo-note").textContent = p.demoNotice;
    $("#footer-studio").textContent = p.studio;
    $("#footer-notice").textContent = p.demoNotice;
    document.title = p.studio + " · " + p.title;
  }

  /* ==================== 7. 检索、筛选与列表 ==================== */
  function catLabel(id) {
    var cat = state.boot.categories.filter(function (c) { return c.id === id; })[0];
    return cat ? cat.label : "";
  }

  function syncToolbar() {
    var f = state.filters;
    U.searchInput.value = f.query || "";
    U.searchClear.hidden = !f.query;
    $$(".chip[data-category]", U.categoryFilter).forEach(function (chip) {
      var on = chip.dataset.category === f.category;
      chip.setAttribute("aria-pressed", on ? "true" : "false");
      chip.dataset.active = on ? "true" : "false";
    });
    U.favoriteFilter.setAttribute("aria-pressed", f.favoritesOnly ? "true" : "false");
    U.favCount.hidden = state.favIds.size === 0;
    U.favCount.textContent = String(state.favIds.size);
    if (U.sortControl.value !== f.sortBy) U.sortControl.value = f.sortBy;
  }

  function persistFilters() { LS.set("filters", state.filters); }

  /* 用接口字典渲染分类芯片与排序选项，并对本地残留的筛选做消毒 */
  function buildFilterControls() {
    var cats = state.boot.categories;
    var sorts = state.boot.sortOptions.map(function (s) { return s.id; });
    if (sorts.indexOf(state.filters.sortBy) === -1) state.filters.sortBy = sorts[0] || "featured";
    if (!cats.some(function (c) { return c.id === state.filters.category; })) state.filters.category = "all";
    state.filters.query = String(state.filters.query || "");

    U.categoryFilter.innerHTML = cats.map(function (c) {
      return '<button type="button" class="chip" data-testid="category-option" data-category="' + esc(c.id) + '" aria-pressed="false">' + esc(c.label) + "</button>";
    }).join("");

    U.sortControl.innerHTML = state.boot.sortOptions.map(function (s) {
      return '<option value="' + esc(s.id) + '">' + esc(s.label) + "</option>";
    }).join("");
  }

  function runListQuery() {
    var f = state.filters;
    if (!state.listLoaded) {
      U.projectList.innerHTML = skeletonCards(4, true);
      U.articleList.innerHTML = skeletonCards(4, false);
    } else {
      U.projectList.classList.add("refreshing");
      U.articleList.classList.add("refreshing");
      U.listStatus.hidden = false;
    }
    listCh(function (sig) {
      return LincheMockAPI.queryCatalog({
        query: f.query || "",
        category: f.category || "all",
        sortBy: f.sortBy,
        favoritesOnly: Boolean(f.favoritesOnly),
        favoriteIds: Array.from(state.favIds)
      }, sig);
    }).then(function (res) {
      if (!res.ok) {
        if (res.stale) return;
        U.listStatus.hidden = true;
        toast("检索接口异常：" + (res.err && res.err.message ? res.err.message : "未知错误"), "err");
        return;
      }
      var d = res.data;
      var articles = d.articles;
      if (f.category !== "all") {
        var label = catLabel(f.category);
        articles = articles.filter(function (a) { return a.category === label; });
      }
      d.projects.forEach(function (p) { state.projectIndex[p.id] = p; });
      state.listData = { projects: d.projects, articles: articles };
      state.listLoaded = true;
      U.listStatus.hidden = true;
      U.projectList.classList.remove("refreshing");
      U.articleList.classList.remove("refreshing");
      renderLists();
    });
  }

  var runListQueryDebounced = null; // init 中绑定 debounce

  function skeletonCards(n, isProject) {
    var out = [];
    for (var i = 0; i < n; i++) {
      out.push(
        '<div class="skel-card" aria-hidden="true">' +
        '<div class="skel skel-line w-40"></div>' +
        '<div class="skel skel-line h-20' + (isProject ? " w-90" : " w-70") + '"></div>' +
        '<div class="skel skel-line w-70"></div>' +
        '<div class="skel skel-line w-90"></div>' +
        "</div>"
      );
    }
    return out.join("");
  }

  function projectCardHtml(p) {
    var fav = state.favIds.has(p.id);
    var cmp = state.compareIds.indexOf(p.id) !== -1;
    return (
      '<article class="pcard" data-testid="project-card" data-id="' + esc(p.id) + '">' +
      '<div class="pcard-top"><span class="cat-tag">' + esc(p.categoryLabel) + '</span>' +
      '<span class="pcard-date">' + esc(p.date) + "</span></div>" +
      '<h3 class="pcard-title"><button type="button" class="card-title-btn" data-action="open-project" data-id="' + esc(p.id) + '">' + esc(p.title) + "</button></h3>" +
      '<p class="pcard-sum">' + esc(p.summary) + "</p>" +
      '<div class="pcard-mid"><span class="depth-num">' + p.depthScore + "<small>/100 复杂度</small></span>" +
      '<span class="pcard-dur">' + icon("clock") + esc(p.durationHint) + "</span></div>" +
      '<div class="tag-row">' + p.tags.map(function (t) { return '<span class="tag-item">' + esc(t) + "</span>"; }).join("") + "</div>" +
      '<footer class="card-actions">' +
      '<button type="button" class="act-btn" data-action="fav" data-id="' + esc(p.id) + '" data-testid="favorite-btn" aria-pressed="' + fav + '"' + (fav ? ' data-favorited="true"' : "") + ">" + icon("heart") + (fav ? "已收藏" : "收藏") + "</button>" +
      '<button type="button" class="act-btn" data-action="compare" data-id="' + esc(p.id) + '" data-testid="compare-toggle" aria-pressed="' + cmp + '"' + (cmp ? ' data-compared="true"' : "") + ">" + icon("compare") + (cmp ? "已入对比" : "加入对比") + "</button>" +
      '<button type="button" class="act-open" data-action="open-project" data-id="' + esc(p.id) + '" data-testid="project-open">查看方案' + icon("arrow-r") + "</button>" +
      "</footer></article>"
    );
  }

  function articleCardHtml(a) {
    return (
      '<article class="acard" data-testid="article-card" data-id="' + esc(a.id) + '">' +
      '<div class="acard-meta"><span class="cat-tag">' + esc(a.category) + '</span><span class="m-dot">·</span>' +
      "<span>" + esc(a.date) + '</span><span class="m-dot">·</span><span>' + a.readingMinutes + ' 分钟阅读</span><span class="m-dot">·</span><span>' + a.tocCount + " 节</span></div>" +
      '<h3 class="acard-title"><button type="button" class="card-title-btn" data-action="open-article" data-id="' + esc(a.id) + '" data-testid="article-open">' + esc(a.title) + "</button></h3>" +
      '<p class="acard-sum">' + esc(a.summary) + "</p>" +
      '<div class="acard-foot"><span class="tag-row">' + a.tags.map(function (t) { return '<span class="tag-item">' + esc(t) + "</span>"; }).join("") + "</span>" +
      '<button type="button" class="read-link" data-action="open-article" data-id="' + esc(a.id) + '">继续阅读' + icon("arrow-r") + "</button></div>" +
      "</article>"
    );
  }

  function renderLists() {
    var f = state.filters;
    var d = state.listData;

    if (d.projects.length === 0) {
      U.projectList.innerHTML = "";
      var title, desc;
      if (f.query) {
        title = "没有找到与「" + f.query + "」匹配的项目";
        desc = "试试减少关键词、只保留一个核心词，或切换下方建议词重新检索。";
      } else if (f.favoritesOnly) {
        title = "收藏夹还是空的";
        desc = "在项目卡片上点「收藏」，之后可以在这里快速只看心仪方案。";
      } else if (f.category !== "all") {
        title = catLabel(f.category) + "方向下暂无项目";
        desc = "换个业务方向看看，或清除筛选浏览全部代表项目。";
      } else {
        title = "暂无项目数据";
        desc = "本地模拟服务未返回项目档案，请刷新页面重试。";
      }
      $("#empty-title").textContent = title;
      $("#empty-desc").textContent = desc;
      var sug = $("#empty-suggest");
      if (f.query || f.favoritesOnly || f.category !== "all") {
        sug.innerHTML = "<span>试试：</span>" + state.boot.categories
          .filter(function (c) { return c.id !== "all"; })
          .map(function (c) { return '<button type="button" class="chip" data-action="suggest" data-word="' + esc(c.label) + '">' + esc(c.label) + "</button>"; })
          .join("");
        sug.hidden = false;
      } else {
        sug.hidden = true;
      }
      U.emptyProjects.hidden = false;
    } else {
      U.emptyProjects.hidden = true;
      U.projectList.innerHTML = d.projects.map(projectCardHtml).join("");
    }

    if (d.articles.length === 0) {
      U.articleList.innerHTML = "";
      U.emptyArticles.hidden = d.projects.length === 0; // 双空时由项目空状态统一表达
    } else {
      U.emptyArticles.hidden = true;
      U.articleList.innerHTML = d.articles.map(articleCardHtml).join("");
    }
    syncToolbar();
  }

  function resetFiltersAndQuery() {
    state.filters = { query: "", category: "all", sortBy: state.filters.sortBy, favoritesOnly: false };
    persistFilters();
    runListQuery();
  }

  /* ==================== 8. 哈希路由与详情视图 ==================== */
  function routeHash(type, id) { return "#/" + (type === "project" ? "proj" : "art") + "/" + id; }

  function navigateToDetail(type, id, opts) {
    opts = opts || {};
    var hash = routeHash(type, id);
    if (location.hash === hash) { routeFromLocation(); return; }
    /* 仅从列表进入详情时记录返回锚点；文章间连续切换不得覆盖列表原始位置 */
    if (!state.detail.active) {
      var ae = document.activeElement;
      state.detail.originFocus = ae && ae instanceof HTMLElement ? ae : null;
      state.detail.originScroll = window.scrollY;
    }
    if (opts.replace) {
      /* 上下篇切换替换当前历史条目：浏览链路保持 home → 当前文章，
         「返回列表」与浏览器后退都能一步落回列表上下文 */
      location.replace(location.href.split("#")[0] + hash);
    } else {
      state.routePushes += 1;
      location.hash = hash;
    }
  }

  function routeFromLocation() {
    var h = location.hash || "";
    var m = h.match(/^#\/(proj|art)\/([A-Za-z0-9_-]+)$/);
    if (m) {
      var type = m[1] === "proj" ? "project" : "article";
      if (state.detail.active && state.detail.type === type && state.detail.id === m[2]) return;
      openDetail(type, m[2]);
    } else {
      ensureHomeView(h);
    }
  }

  function ensureHomeView(h) {
    if (!state.detail.active) return;
    var isAnchor = h.length > 1 && h.charAt(1) !== "/";
    closeDetail(!isAnchor);
  }

  function goBackToList() {
    if (state.routePushes > 0) {
      history.back();
    } else if (location.hash && location.hash !== "#/" && location.hash !== "#") {
      location.hash = "#/";
    } else {
      closeDetail(true);
    }
  }

  function openDetail(type, id) {
    stopArticleSpy();
    state.detail.active = true;
    state.detail.type = type;
    state.detail.id = id;
    state.detail.data = null;
    state.detail.loading = true;
    U.homeView.hidden = true;
    U.detailView.hidden = false;
    document.body.classList.add("reading");
    window.scrollTo(0, 0);
    renderDetailSkeleton(type);
    loadDetailAsync(type, id);
  }

  function closeDetail(restore) {
    stopArticleSpy();
    state.detail.active = false;
    state.detail.type = null;
    state.detail.id = null;
    state.detail.data = null;
    U.detailView.hidden = true;
    U.homeView.hidden = false;
    document.body.classList.remove("reading");
    if (restore) {
      window.scrollTo(0, state.detail.originScroll || 0);
      var f = state.detail.originFocus;
      if (f && document.contains(f)) { try { f.focus({ preventScroll: true }); } catch (e) {} }
    }
    state.detail.originFocus = null;
    state.detail.originScroll = 0;
  }

  function renderDetailSkeleton(type) {
    U.detailKicker.textContent = type === "project" ? "代表项目 · 加载中" : "实测手记 · 加载中";
    U.detailTitle.innerHTML = '<span class="skel skel-line h-20 w-70" style="display:block;height:26px;"></span>';
    U.detailMeta.innerHTML = '<span class="skel skel-line w-40" style="display:block;height:12px;"></span>';
    U.detailBody.innerHTML =
      '<div class="detail-skel">' +
      '<div class="skel skel-line w-90" style="height:14px;"></div>'.repeat(3) +
      '<div class="skel skel-line w-70" style="height:14px;"></div>'.repeat(2) +
      "</div>";
    U.tocCard.hidden = true;
    U.detailActions.hidden = true;
    U.articlePager.hidden = true;
  }

  function loadDetailAsync(type, id) {
    detailCh(function (sig) {
      return LincheMockAPI.getDetail({ type: type, id: id }, sig);
    }).then(function (res) {
      if (!res.ok) {
        if (res.stale) return;
        renderDetailError(res.err);
        return;
      }
      // 二次校验：渲染前确认用户仍停留在该详情
      if (!state.detail.active || state.detail.id !== id || state.detail.type !== type) return;
      state.detail.data = res.data;
      state.detail.loading = false;
      renderDetail();
    });
  }

  function renderDetailError(err) {
    var msg = err && err.message ? err.message : "内容加载失败";
    U.detailKicker.textContent = "加载失败";
    U.detailTitle.textContent = "暂时打不开这份内容";
    U.detailMeta.innerHTML = "";
    U.detailBody.innerHTML = '<div class="detail-error"><p>' + esc(msg) + "</p>" +
      '<p style="margin-top:12px;"><button type="button" class="btn btn-ghost" data-action="back-list">返回列表</button></p></div>';
    U.tocCard.hidden = true;
    U.detailActions.hidden = true;
    U.articlePager.hidden = true;
  }

  function renderDetail() {
    var data = state.detail.data;
    if (data.type === "article") renderArticleDetail(data.item);
    else renderProjectDetail(data.item);
  }

  function renderArticleDetail(item) {
    U.detailKicker.textContent = "实测手记 · " + item.category;
    U.detailTitle.textContent = item.title;
    U.detailMeta.innerHTML =
      "<span>" + esc(item.date) + '</span><span class="m-dot">·</span>' +
      "<span>" + item.readingMinutes + ' 分钟阅读</span><span class="m-dot">·</span>' +
      "<span>" + item.toc.length + " 节</span>" +
      '<span class="tag-row">' + item.tags.map(function (t) { return '<span class="tag-item">' + esc(t) + "</span>"; }).join("") + "</span>";

    U.detailBody.innerHTML = '<div class="prose">' + item.bodyHtml + "</div>";

    U.tocCard.hidden = false;
    U.tocList.innerHTML = item.toc.map(function (t, i) {
      return '<button type="button" class="toc-item" data-action="toc-go" data-target="' + esc(t.id) + '">' +
        '<span class="toc-no">' + String(i + 1).padStart(2, "0") + "</span><span>" + esc(t.title) + "</span></button>";
    }).join("");

    U.detailActions.hidden = true;

    U.articlePager.hidden = false;
    U.articlePrev.innerHTML = "<small>" + icon("arrow-l") + "上一篇</small><strong>" + esc(item.prevArticle.title) + "</strong>";
    U.articlePrev.dataset.id = item.prevArticle.id;
    U.articleNext.innerHTML = "<small>下一篇" + icon("arrow-r") + "</small><strong>" + esc(item.nextArticle.title) + "</strong>";
    U.articleNext.dataset.id = item.nextArticle.id;

    initArticleSpy();
  }

  function renderProjectDetail(item) {
    U.detailKicker.textContent = "代表项目 · " + item.categoryLabel;
    U.detailTitle.textContent = item.title;
    U.detailMeta.innerHTML =
      "<span>" + esc(item.date) + '</span><span class="m-dot">·</span>' +
      "<span><strong>" + item.depthScore + "</strong> / 100 工程复杂度</span><span class=\"m-dot\">·</span>" +
      "<span>" + esc(item.durationHint) + "</span>" +
      '<span class="tag-row">' + item.tags.map(function (t) { return '<span class="tag-item">' + esc(t) + "</span>"; }).join("") + "</span>";

    var html = '<p class="proj-lead">' + esc(item.summary) + "</p>";
    html += '<div class="callout"><strong>适用场景</strong><span>' + esc(item.scenario) + "</span></div>";
    html += '<div class="prose" style="margin-top:26px;">' +
      item.detailParagraphs.map(function (p) { return "<p>" + esc(p) + "</p>"; }).join("") +
      '<div class="callout"><strong>架构注记</strong><span>' + esc(item.architectureNotes) + "</span></div>" +
      "</div>";
    html += '<div style="margin-top:30px;"><h3 style="font-size:15px;margin-bottom:12px;">交付清单</h3><ul class="deliver-list">' +
      item.deliverables.map(function (dl) { return "<li>" + icon("check") + "<span>" + esc(dl) + "</span></li>"; }).join("") +
      "</ul></div>";
    html += '<div class="mini-chart-card"><h3>量化能力维度</h3><p class="sub">满分 100 · 数据来自本地模拟服务演示样本</p>' +
      radarSvgHtml([item]) + "</div>";
    U.detailBody.innerHTML = html;

    U.tocCard.hidden = true;
    U.articlePager.hidden = true;

    var fav = state.favIds.has(item.id);
    var cmp = state.compareIds.indexOf(item.id) !== -1;
    U.detailActions.hidden = false;
    U.detailActions.innerHTML =
      '<p class="hint">顺手加入收藏或对比篮：</p>' +
      '<button type="button" class="act-btn" data-action="fav" data-id="' + esc(item.id) + '" data-testid="favorite-btn" aria-pressed="' + fav + '">' + icon("heart") + (fav ? "已收藏" : "收藏该项目") + "</button>" +
      '<button type="button" class="act-btn" data-action="compare" data-id="' + esc(item.id) + '" data-testid="compare-toggle" aria-pressed="' + cmp + '">' + icon("compare") + (cmp ? "已入对比篮" : "加入对比篮") + "</button>";

    // 项目详情同样提供阅读进度
    initArticleSpy(true);
  }

  /* 阅读进度 + 目录高亮（仅文章与项目详情正文存在标题时生效） */
  function stopArticleSpy() {
    if (state.spy) { state.spy.disconnect(); state.spy = null; }
    document.removeEventListener("scroll", onReadingScroll, { passive: true });
    U.progressBar.style.width = "0%";
  }

  function initArticleSpy(skipToc) {
    if (state.spy) { state.spy.disconnect(); state.spy = null; }
    var body = U.detailBody;
    var heads = $$("h2[id], h3[id]", body);
    if (!skipToc) {
      var links = $$(".toc-item", U.tocList);
      if (heads.length && links.length) {
        var io = new IntersectionObserver(function (entries) {
          entries.forEach(function (en) {
            if (en.isIntersecting) {
              links.forEach(function (l) { l.classList.toggle("active", l.dataset.target === en.target.id); });
            }
          });
        }, { rootMargin: "-88px 0px -68% 0px", threshold: 0 });
        heads.forEach(function (h) { io.observe(h); });
        state.spy = io;
        links[0].classList.add("active");
      }
    }
    document.addEventListener("scroll", onReadingScroll, { passive: true });
    onReadingScroll();
  }

  function onReadingScroll() {
    if (!state.detail.active) return;
    var body = U.detailBody;
    var rect = body.getBoundingClientRect();
    var total = rect.height - window.innerHeight + 120;
    var done = Math.min(Math.max(-rect.top + 80, 0), Math.max(total, 1));
    U.progressBar.style.width = Math.round((done / Math.max(total, 1)) * 100) + "%";
  }

  /* ==================== 9. 收藏与对比篮 ==================== */
  function persistWorkbench() {
    LS.set("favIds", Array.from(state.favIds));
    LS.set("compareIds", state.compareIds.slice(0, 3));
    LS.set("plan", state.plan);
  }

  function projTitle(id) {
    var p = state.projectIndex[id];
    return p ? p.title : id;
  }

  function toggleFavorite(id) {
    var before = workbenchSnapshot();
    if (state.favIds.has(id)) {
      state.favIds.delete(id);
      toast("已取消收藏《" + projTitle(id) + "》");
      pushUndo(before, "取消收藏《" + projTitle(id) + "》");
    } else {
      state.favIds.add(id);
      toast("已收藏《" + projTitle(id) + "》", "ok");
      pushUndo(before, "收藏《" + projTitle(id) + "》");
    }
    persistWorkbench();
    if (state.filters.favoritesOnly) runListQuery();
    else renderLists();
  }

  function toggleCompare(id) {
    var before = workbenchSnapshot();
    var idx = state.compareIds.indexOf(id);
    if (idx !== -1) {
      state.compareIds.splice(idx, 1);
      pushUndo(before, "移出对比《" + projTitle(id) + "》");
    } else {
      if (state.compareIds.length >= 3) {
        toast("对比篮已满（最多 3 份），请先移出一项再继续", "warn");
        return;
      }
      state.compareIds.push(id);
      pushUndo(before, "加入对比《" + projTitle(id) + "》");
      if (state.compareIds.length === 1) toast("已加入对比篮，再挑 1 份即可并排对比");
    }
    persistWorkbench();
    renderLists();
    renderCompareBar();
    syncDetailActions();
  }

  function clearCompare() {
    if (!state.compareIds.length) return;
    var before = workbenchSnapshot();
    state.compareIds = [];
    pushUndo(before, "清空对比篮");
    persistWorkbench();
    renderLists();
    renderCompareBar();
    syncDetailActions();
  }

  function syncDetailActions() {
    if (!state.detail.active || state.detail.type !== "project") return;
    var id = state.detail.id;
    $$("[data-action]", U.detailActions).forEach(function (btn) {
      if (btn.dataset.action === "fav") {
        var fav = state.favIds.has(id);
        btn.setAttribute("aria-pressed", fav ? "true" : "false");
        btn.innerHTML = icon("heart") + (fav ? "已收藏" : "收藏该项目");
      } else if (btn.dataset.action === "compare") {
        var cmp = state.compareIds.indexOf(id) !== -1;
        btn.setAttribute("aria-pressed", cmp ? "true" : "false");
        btn.innerHTML = icon("compare") + (cmp ? "已入对比篮" : "加入对比篮");
      }
    });
  }

  function renderCompareBar() {
    var ids = state.compareIds;
    U.compareBar.hidden = ids.length === 0;
    document.body.classList.toggle("has-cmpbar", ids.length > 0);
    U.compareCount.textContent = String(ids.length);
    U.compareChips.innerHTML = ids.map(function (id, i) {
      return '<span class="cmp-chip"><i style="background:var(--cmp' + (i + 1) + ')"></i>' +
        "<span>" + esc(projTitle(id)) + "</span>" +
        '<button type="button" data-action="compare" data-id="' + esc(id) + '" aria-label="移出对比篮">' + icon("x") + "</button></span>";
    }).join("");
    U.compareOpen.disabled = ids.length < 2;
    U.compareOpen.title = ids.length < 2 ? "至少选择 2 份项目开始对比" : "打开横向对比视图";
  }

  /* ---------- 对比面板 ---------- */
  var comparePanelOpen = false;
  var compareLastFocus = null;

  function openComparePanel() {
    var ids = state.compareIds;
    if (ids.length < 2) { toast("至少选择 2 份项目才能并排对比", "warn"); return; }
    var items = ids.map(function (id) { return state.projectIndex[id]; }).filter(Boolean);
    if (items.length < 2) { toast("对比项目数据尚未就绪，请稍候再试", "warn"); return; }

    U.cmpBody.innerHTML = buildCompareContent(items);
    compareLastFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    U.compareOverlay.hidden = false;
    document.body.classList.add("modal-open");
    comparePanelOpen = true;
    var firstBtn = $(".compare-panel-head .icon-btn", U.comparePanel);
    if (firstBtn) firstBtn.focus();
  }

  function closeComparePanel() {
    if (!comparePanelOpen) return;
    comparePanelOpen = false;
    U.compareOverlay.hidden = true;
    document.body.classList.remove("modal-open");
    if (compareLastFocus && document.contains(compareLastFocus)) {
      try { compareLastFocus.focus({ preventScroll: true }); } catch (e) {}
    }
  }

  function buildCompareContent(items) {
    var legend = '<div class="cmp-legend">' + items.map(function (it, i) {
      return '<span class="cmp-legend-item"><i style="background:var(--cmp' + (i + 1) + ')"></i><span>' + esc(it.title) + "</span></span>";
    }).join("") + "</div>";

    var chart = '<div class="cmp-chart-wrap">' + radarSvgHtml(items) + "</div>";

    function cell(html) { return "<td>" + html + "</td>"; }
    function row(label, cellsHtml) {
      return '<tr><th class="row-label" scope="row">' + label + "</th>" + cellsHtml + "</tr>";
    }
    function scoreCell(v) {
      var colors = ["var(--cmp1)", "var(--cmp2)", "var(--cmp3)"];
      var i = arguments.length > 1 ? arguments[1] : 0;
      return '<span class="score-bar"><span class="track"><i style="width:' + v + "%;background:" + colors[i] + '"></i></span><b>' + v + "</b></span>";
    }

    var head = "<thead><tr><th class=\"row-label\">对比维度</th>" +
      items.map(function (it, i) {
        return '<th><span class="proj-name"><i style="background:var(--cmp' + (i + 1) + ')"></i>' + esc(it.title) + "</span></th>";
      }).join("") + "</tr></thead>";

    var body = "<tbody>";
    body += row("业务方向", items.map(function (it) { return cell('<span class="cat-tag">' + esc(it.categoryLabel) + "</span>"); }).join(""));
    body += row("更新时间", items.map(function (it) { return cell(esc(it.date)); }).join(""));
    body += row("工程复杂度", items.map(function (it, i) { return cell(scoreCell(it.depthScore, i)); }).join(""));
    body += row("交付周期", items.map(function (it) { return cell(esc(it.durationHint)); }).join(""));
    (items[0].radarAxes || []).forEach(function (ax) {
      body += row(esc(ax), items.map(function (it, i) { return cell(scoreCell(Number(it.metrics[ax] || 0), i)); }).join(""));
    });
    body += row("核心交付", items.map(function (it) {
      return cell("<ul>" + it.deliverables.map(function (d) { return "<li>" + esc(d) + "</li>"; }).join("") + "</ul>");
    }).join(""));
    body += row("适用场景", items.map(function (it) { return cell(esc(it.scenario)); }).join(""));
    body += row("技术标签", items.map(function (it) {
      return cell('<span class="tag-row">' + it.tags.map(function (t) { return '<span class="tag-item">' + esc(t) + "</span>"; }).join("") + "</span>");
    }).join(""));
    body += "</tbody>";

    return legend + chart + '<div class="cmp-table-wrap"><table class="cmp-table">' + head + body + "</table></div>";
  }

  /* ---------- 原生 SVG 雷达图（零图表库依赖） ---------- */
  function radarSvgHtml(items) {
    var axes = (items[0].radarAxes || []).slice();
    var n = Math.max(axes.length, 3);
    var cx = 190, cy = 152, R = 94;
    function f1(v) { return (Math.round(v * 10) / 10).toFixed(1); }
    function pt(i, v) {
      var ang = -Math.PI / 2 + (2 * Math.PI * i) / n;
      var r = (R * v) / 100;
      return [cx + Math.cos(ang) * r, cy + Math.sin(ang) * r];
    }

    var s = '<svg data-testid="compare-chart" viewBox="0 0 380 304" role="img" aria-label="' +
      (items.length > 1 ? "多维能力对比图" : "量化能力维度图") + '">';
    [25, 50, 75, 100].forEach(function (v) {
      var pts = axes.map(function (_, i) { var p = pt(i, v); return f1(p[0]) + "," + f1(p[1]); }).join(" ");
      s += '<polygon class="cmp-chart-grid' + (v === 100 ? " major" : "") + '" points="' + pts + '"/>';
    });
    axes.forEach(function (ax, i) {
      var p = pt(i, 100);
      s += '<line class="cmp-chart-grid" x1="' + cx + '" y1="' + cy + '" x2="' + f1(p[0]) + '" y2="' + f1(p[1]) + '"/>';
      var lp = pt(i, 130);
      var dx = lp[0] - cx;
      var anchor = Math.abs(dx) < 24 ? "middle" : dx > 0 ? "start" : "end";
      s += '<text class="cmp-chart-axis" x="' + f1(lp[0]) + '" y="' + f1(lp[1] + 4) + '" text-anchor="' + anchor + '">' + esc(ax) + "</text>";
    });
    items.forEach(function (it, k) {
      var pts = axes.map(function (ax) { return pt(axes.indexOf(ax), Number(it.metrics[ax] || 0)); });
      var poly = pts.map(function (p) { return f1(p[0]) + "," + f1(p[1]); }).join(" ");
      var tip = it.title + "：" + axes.map(function (ax) { return ax + " " + (it.metrics[ax] || 0); }).join(" / ");
      s += '<polygon class="cmp-shape-' + (k + 1) + '" stroke-width="2" stroke-linejoin="round" points="' + poly + '"><title>' + esc(tip) + "</title></polygon>";
      pts.forEach(function (p) {
        s += '<circle class="cmp-dot-' + (k + 1) + '" cx="' + f1(p[0]) + '" cy="' + f1(p[1]) + '" r="3.2"/>';
      });
    });
    s += "</svg>";
    return s;
  }

  /* ==================== 10. 排期规划台 ==================== */
  function sanitizePlan(plan) {
    var cat = state.boot.plannerCatalog;
    var modes = cat.modes.map(function (m) { return m.id; });
    var scales = cat.scales.map(function (m) { return m.id; });
    var addons = cat.addons.map(function (m) { return m.id; });
    var weeks = cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; }).map(function (w) { return w.week; });
    var def = state.boot.defaultPlan;
    var out = {
      modeId: modes.indexOf(plan.modeId) !== -1 ? plan.modeId : def.modeId,
      addonIds: Array.isArray(plan.addonIds) ? plan.addonIds.filter(function (a) { return addons.indexOf(a) !== -1; }) : [],
      scaleId: scales.indexOf(plan.scaleId) !== -1 ? plan.scaleId : def.scaleId,
      startWeek: weeks.indexOf(plan.startWeek) !== -1 ? plan.startWeek : def.startWeek
    };
    return out;
  }

  function buildEstimatorControls() {
    var cat = state.boot.plannerCatalog;
    U.estModes.innerHTML = cat.modes.map(function (m) {
      return '<button type="button" class="mode-card" role="radio" data-testid="est-type" data-id="' + esc(m.id) + '" aria-checked="false">' +
        '<span class="mode-top"><span class="mode-radio" aria-hidden="true"></span>' + esc(m.label) + "</span>" +
        '<span class="mode-meta">约 ' + m.baseWeeks + " 周 · 基准 " + m.baseMinK + "k–" + m.baseMaxK + "k</span>" +
        '<span class="mode-desc">' + esc(m.description) + "</span></button>";
    }).join("");

    U.estAddons.innerHTML = cat.addons.map(function (a) {
      return '<button type="button" class="addon-chip" role="checkbox" data-testid="est-addon" data-id="' + esc(a.id) + '" aria-checked="false">' +
        '<span class="addon-check" aria-hidden="true">' + icon("check") + "</span>" + esc(a.label) +
        '<span class="addon-meta">+' + a.addWeeks + "周 +" + a.addMinK + "–" + a.addMaxK + "k</span></button>";
    }).join("");

    U.estScale.innerHTML = cat.scales.map(function (s) {
      return '<option value="' + esc(s.id) + '">' + esc(s.label) + "（周期" + (s.weekDelta >= 0 ? "+" : "") + s.weekDelta + "周 · 预算×" + s.priceMultiplier + "）</option>";
    }).join("");

    U.estStartWeek.innerHTML = cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; }).map(function (w) {
      return '<option value="' + esc(w.week) + '">' + esc(w.label) + (w.busy ? "（该周已有安排）" : "") + "</option>";
    }).join("");
  }

  function syncEstimatorUI() {
    var plan = state.plan;
    $$("[data-testid='est-type']", U.estModes).forEach(function (b) {
      b.setAttribute("aria-checked", b.dataset.id === plan.modeId ? "true" : "false");
    });
    $$("[data-testid='est-addon']", U.estAddons).forEach(function (b) {
      b.setAttribute("aria-checked", plan.addonIds.indexOf(b.dataset.id) !== -1 ? "true" : "false");
    });
    if (U.estScale.value !== plan.scaleId) U.estScale.value = plan.scaleId;
    if (U.estStartWeek.value !== plan.startWeek) U.estStartWeek.value = plan.startWeek;
  }

  function setPlan(patch, historyLabel) {
    var before = workbenchSnapshot();
    state.plan = sanitizePlan(Object.assign({}, state.plan, patch));
    pushUndo(before, historyLabel);
    persistWorkbench();
    syncEstimatorUI();
    schedulePlanEval();
  }

  var schedulePlanEval = null; // init 中绑定 debounce

  function runPlanEval() {
    state.planPending = true;
    U.planPendingChip.hidden = false;
    renderPlanResult();
    planCh(function (sig) {
      return LincheMockAPI.evaluatePlan(clone(state.plan), sig);
    }).then(function (res) {
      if (!res.ok) {
        if (res.stale) return;
        state.planPending = false;
        U.planPendingChip.hidden = true;
        toast("测算接口异常：" + (res.err && res.err.message ? res.err.message : "未知错误"), "err");
        return;
      }
      state.planResult = res.data;
      state.planPending = false;
      U.planPendingChip.hidden = true;
      renderPlanResult();
      renderCalStrip();
    });
  }

  function renderPlanResult() {
    var box = U.estResult;
    var r = state.planResult;
    if (!r) {
      box.innerHTML = '<div class="est-result-loading"><span class="spinner"></span>正在测算周期与预算…</div>';
      U.estMilestones.innerHTML = "";
      return;
    }
    box.classList.toggle("is-pending", state.planPending);

    function num(label, value, unit) {
      return '<div class="est-num"><small>' + label + "</small><strong>" + value +
        (unit ? '<span class="unit">' + unit + "</span>" : "") + "</strong></div>";
    }
    box.innerHTML =
      '<div class="est-result-inner">' +
      '<div class="est-result-top"><span class="est-result-mode">' + esc(r.modeLabel) + "</span>" +
      '<span class="est-result-addons">' + (r.addonLabels.length ? esc(r.addonLabels.join(" · ")) : "未叠加附加模块") + "</span></div>" +
      '<div class="est-nums">' +
      num("总周期", r.totalWeeks, "周") +
      num("参考预算", r.budgetMinK + "–" + r.budgetMaxK, "k") +
      num("启动档期", esc(r.startWeekLabel), "") +
      "</div>" +
      '<p class="est-range">' + icon("calendar") + esc(r.startWeekLabel) + " 启动 — " + esc(r.endWeekLabel) + " 完成 · " + esc(r.scaleLabel) + "</p>" +
      "</div>";

    /* 里程碑时间线 */
    U.estMilestones.innerHTML = r.milestones.map(function (m) {
      return '<li class="ms-item">' +
        '<span class="ms-phase">' + esc(m.phase) + " · " + m.weeks + '周</span>' +
        '<div class="ms-body">' +
        '<span class="ms-title">' + esc(m.title) + "</span>" +
        '<span class="ms-meta">' + esc(m.weekRangeLabel) + "</span>" +
        '<span class="ms-deliver">' + esc(m.deliverable) + "</span>" +
        "</div></li>";
    }).join("");

    /* 冲突警示与带入按钮状态 */
    var c = r.conflict;
    if (c && c.hasConflict) {
      var weeksHtml = c.busyWeeks.map(function (w) {
        return '<div class="ca-week"><strong>' + esc(w.label) + "</strong><span>" + esc(w.reason || "已有存量安排") + "</span></div>";
      }).join("");
      U.estConflict.innerHTML =
        '<div class="ca-title">' + icon("alert") + "当前排期与忙碌档期冲突</div>" +
        '<div class="ca-weeks">' + weeksHtml + "</div>" +
        '<button type="button" class="btn btn-primary btn-sm" data-action="defer-start">' + icon("calendar") + "一键顺延至连续空闲档期</button>";
      U.estConflict.hidden = false;
      U.estApply.disabled = true;
      U.estApply.title = "存在未消解的档期冲突，请先顺延到空闲档期";
      U.estApplyHint.textContent = "当前方案存在档期冲突，消解后才能带入咨询单。";
    } else {
      U.estConflict.hidden = true;
      U.estApply.disabled = false;
      U.estApply.title = "";
      U.estApplyHint.textContent = "带入时会保留你已填写的留言内容，仅追加方案附注。";
    }
  }

  function renderCalStrip() {
    var weeks = state.boot.plannerCatalog.calendarWeeks;
    var r = state.planResult;
    var startIdx = -1;
    weeks.forEach(function (w, i) { if (w.week === state.plan.startWeek) startIdx = i; });
    var spanEnd = r ? startIdx + r.totalWeeks : startIdx + 1;
    U.calStrip.innerHTML = weeks.map(function (w, i) {
      var cls = ["cal-cell"];
      if (w.busy) cls.push("busy");
      if (r && i >= startIdx && i < spanEnd) cls.push("in-span");
      if (i === startIdx) cls.push("is-start");
      if (w.selectableAsStart) cls.push("selectable");
      var tip = w.label + (w.busy ? " · " + w.busyReason : " · 空闲") +
        (w.selectableAsStart ? " · 可设为启动周" : " · 供长周期跨度校验");
      return '<div class="' + cls.join(" ") + '" role="listitem" data-week="' + esc(w.week) + '" data-idx="' + i + '" title="' + esc(tip) + '">' +
        "<span>" + esc(shortWeek(w.label)) + '</span><span class="cw">' + esc(w.week.slice(5)) + "</span>" +
        (i === startIdx ? '<span class="start-flag">启动</span>' : "") +
        "</div>";
    }).join("");
  }

  function deferToFreeWeek() {
    var weeks = state.boot.plannerCatalog.calendarWeeks;
    var total = state.planResult ? state.planResult.totalWeeks : 1;
    var curIdx = -1;
    weeks.forEach(function (w, i) { if (w.week === state.plan.startWeek) curIdx = i; });
    function feasible(i) {
      if (i < 0 || !weeks[i] || !weeks[i].selectableAsStart) return false;
      if (i + total > weeks.length) return false;
      for (var k = i; k < i + total; k++) if (weeks[k].busy) return false;
      return true;
    }
    var found = -1;
    for (var i = Math.max(curIdx, 0); i < weeks.length; i++) { if (feasible(i)) { found = i; break; } }
    if (found < 0) for (var j = 0; j < weeks.length; j++) { if (feasible(j)) { found = j; break; } }
    if (found < 0) {
      toast("14 周窗口内暂无连续空闲档期，可减少附加模块或缩短周期后重试", "warn");
      return;
    }
    var w = weeks[found];
    setPlan({ startWeek: w.week }, "顺延启动周至" + w.label);
    toast("已顺延至 " + w.label + "：连续 " + total + " 周空闲，冲突已消解", "ok");
  }

  function resetPlan() {
    setPlan(clone(state.boot.defaultPlan), "重置测算配置");
    toast("已恢复默认测算配置");
  }

  /* ==================== 11. 合作咨询表单 ==================== */
  var ATTACH_MARK = "―― 附：工作台意向方案（自动带入，可自由编辑）――";

  function validateName(v) {
    v = String(v || "").trim();
    if (!v) return "请填写姓名或团队称呼";
    if (v.length > 60) return "姓名请控制在 60 字以内（当前 " + v.length + " 字）";
    return null;
  }
  function validateEmail(v) {
    v = String(v || "").trim();
    if (!v) return "请填写回复邮箱";
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(v)) return "邮箱格式不正确，例如 name@example.com";
    return null;
  }
  function validateMessage(v) {
    var len = String(v || "").trim().length;
    if (len < 10) return "合作留言至少 10 字（当前 " + len + " 字）";
    if (len > 500) return "合作留言不能超过 500 字（当前 " + len + " 字）";
    return null;
  }
  var validators = { name: validateName, email: validateEmail, message: validateMessage };

  function setFieldError(key, msg) {
    var input = U["contact" + key.charAt(0).toUpperCase() + key.slice(1)];
    var err = U["err" + key.charAt(0).toUpperCase() + key.slice(1)];
    var field = input.closest(".field");
    if (msg) {
      field.classList.add("invalid");
      err.textContent = msg;
      err.hidden = false;
      input.setAttribute("aria-invalid", "true");
    } else {
      field.classList.remove("invalid");
      err.textContent = "";
      err.hidden = true;
      input.removeAttribute("aria-invalid");
    }
  }

  function updateCharCount() {
    var len = U.contactMessage.value.trim().length;
    U.charCount.textContent = len + " / 500";
    U.charCount.classList.toggle("over", len > 500);
  }

  var saveDraft = null; // init 中绑定 debounce

  function clearFormAlert() {
    U.contactError.hidden = true;
    U.contactError.className = "form-alert";
    U.contactError.innerHTML = "";
  }

  function showFormAlert(kind, html) {
    var iconName = kind === "error" ? "alert" : kind === "ok" ? "check" : "info";
    U.contactError.className = "form-alert f-" + kind;
    U.contactError.innerHTML = icon(iconName) + '<div class="alert-body">' + html + "</div>";
    U.contactError.hidden = false;
  }

  function renderAttachment() {
    var a = state.form.attached;
    if (!a || !a.plan) {
      U.formAttachment.hidden = true;
      U.formAttachment.innerHTML = "";
      return;
    }
    var names = (a.comparedIds || []).map(projTitle).join("、");
    U.formAttachment.innerHTML =
      icon("spark") +
      '<div class="attach-text">已附带意向方案：<strong>' + esc(a.brief) + "</strong>" +
      (names ? "<br />将一并引用对比项目：" + esc(names) : "") + "</div>" +
      '<button type="button" data-action="detach-plan">移除</button>';
    U.formAttachment.hidden = false;
  }

  function applyPlanToContact() {
    var r = state.planResult;
    if (!r || (r.conflict && r.conflict.hasConflict)) {
      toast("当前方案存在档期冲突，顺延到空闲档期后即可带入", "warn");
      return;
    }
    var brief = r.modeLabel + " · " + r.startWeekLabel + "启动 · 共" + r.totalWeeks + "周 · 预算 " + r.budgetMinK + "k–" + r.budgetMaxK + "k";
    state.form.attached = {
      comparedIds: state.compareIds.slice(0, 3),
      plan: clone(state.plan),
      brief: brief
    };
    LS.set("formAttach", state.form.attached);
    renderAttachment();

    /* 非破坏合并：仅替换旧附注块，绝不覆盖访客已敲的正文 */
    var ta = U.contactMessage;
    var userPart = ta.value.split(ATTACH_MARK)[0].replace(/\s+$/, "");
    var lines = [ATTACH_MARK, "合作模式：" + r.modeLabel];
    if (r.addonLabels.length) lines.push("附加模块：" + r.addonLabels.join("、"));
    lines.push("启动档期：" + r.startWeekLabel + "（" + r.startWeek + "）起，共 " + r.totalWeeks + " 周，至 " + r.endWeekLabel);
    lines.push("参考预算：" + r.budgetMinK + "k–" + r.budgetMaxK + "k（" + r.scaleLabel + "）");
    var names = state.compareIds.map(projTitle);
    if (names.length) lines.push("关注对比项目：" + names.map(function (t) { return "《" + t + "》"; }).join(""));
    ta.value = userPart ? userPart + "\n\n" + lines.join("\n") : lines.join("\n");
    updateCharCount();
    setFieldError("message", null);
    if (saveDraft) saveDraft();

    var cmpN = state.compareIds.length;
    toast("已带入方案与 " + cmpN + " 份对比项目（保留了你已填写的内容）", "ok");
    U.contactSection.scrollIntoView({ behavior: "smooth", block: "start" });
    setTimeout(function () { try { U.contactName.focus({ preventScroll: true }); } catch (e) {} }, 380);
  }

  function detachPlan() {
    state.form.attached = null;
    LS.del("formAttach");
    renderAttachment();
    toast("已移除附带的方案快照（留言文字保持不变）");
  }

  function onSubmitInquiry(ev) {
    ev.preventDefault();
    if (state.form.submitting) return; // 在途锁：手快连点直接忽略
    clearFormAlert();

    var vals = {
      name: U.contactName.value,
      email: U.contactEmail.value,
      message: U.contactMessage.value
    };
    var firstBad = null;
    Object.keys(validators).forEach(function (key) {
      var msg = validators[key](vals[key]);
      setFieldError(key, msg);
      if (msg && !firstBad) firstBad = key;
    });
    if (firstBad) {
      showFormAlert("error", "请先修正标红字段的格式问题，再重新提交。");
      var badInput = U["contact" + firstBad.charAt(0).toUpperCase() + firstBad.slice(1)];
      try { badInput.focus(); } catch (e) {}
      return;
    }

    state.form.submitting = true;
    U.contactSubmit.disabled = true;
    U.contactSubmit.innerHTML = '<span class="spinner"></span>提交中…';

    var a = state.form.attached;
    var payload = {
      name: vals.name,
      email: vals.email,
      message: vals.message
    };
    if (a && a.plan) {
      payload.comparedProjectIds = a.comparedIds || [];
      payload.planSnapshot = clone(a.plan);
    }

    LincheMockAPI.submitInquiry(payload).then(
      function (receipt) {
        state.form.submitting = false;
        U.contactSubmit.disabled = false;
        U.contactSubmit.textContent = "重新提交一份新咨询";
        state.form.receipt = receipt;
        renderReceipt(receipt);
        /* 成功后清空表单与本地草稿（回执已完整留底） */
        U.contactName.value = "";
        U.contactEmail.value = "";
        U.contactMessage.value = "";
        updateCharCount();
        LS.del("formDraft");
        state.form.attached = null;
        LS.del("formAttach");
        renderAttachment();
        showFormAlert("ok", "提交成功！回执单号 <strong>" + esc(receipt.inquiryId) + "</strong>，摘要已生成，可一键复制留底。");
        toast("咨询单提交成功：" + receipt.inquiryId, "ok");
        U.contactReceipt.scrollIntoView({ behavior: "smooth", block: "center" });
      },
      function (err) {
        state.form.submitting = false;
        U.contactSubmit.disabled = false;
        U.contactSubmit.textContent = "重新提交";
        var code = err && err.code ? err.code : "";
        if (code === "VALIDATION_ERROR") {
          var key = err.field === "name" || err.field === "email" || err.field === "message" ? err.field : null;
          if (key) setFieldError(key, err.message);
          showFormAlert("error", esc(err.message || "填写内容未通过校验。"));
        } else if (code === "SCHEDULE_CONFLICT") {
          showFormAlert("error", esc(err.message || "排期存在冲突。") +
            '<div class="alert-actions"><button type="button" class="btn btn-ghost btn-sm" data-action="goto-estimator">去规划台顺延档期</button></div>');
        } else if (code === "SERVICE_BUSY") {
          showFormAlert("warn", "咨询网关瞬时繁忙（503）：你填写的姓名、邮箱与留言都已完整保留，稍候直接点「重新提交」即可，无需重填。");
          toast("网关瞬时繁忙，内容未丢失，可直接重试", "warn");
        } else if (code === "DUPLICATE_SUBMIT") {
          showFormAlert("warn", "上一笔咨询请求仍在处理中，请等结果返回后再操作。");
        } else {
          showFormAlert("error", esc(err && err.message ? err.message : "提交失败，请稍后重试。"));
        }
      }
    );
  }

  function renderReceipt(r) {
    U.contactReceipt.innerHTML =
      '<div class="receipt-head"><span class="ok-badge">' + icon("check") + "</span>" +
      "<div><strong>咨询摘要已生成</strong><div class=\"receipt-id\">回执单号 <b>" + esc(r.inquiryId) + "</b> · 接收于 " + esc(r.receivedAt.replace("T", " ").slice(0, 19)) + "</div></div></div>" +
      '<pre class="receipt-pre">' + esc(r.formattedSummary) + "</pre>" +
      '<div class="receipt-actions">' +
      '<button type="button" class="btn btn-primary" data-action="copy-receipt" data-testid="contact-copy">' + icon("copy") + "一键复制留底</button>" +
      '<button type="button" class="btn btn-ghost" data-action="new-inquiry">再提交一份新咨询</button>' +
      "</div>";
    U.contactReceipt.hidden = false;
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(function () { return true; }, function () { return legacyCopy(text); });
    }
    return Promise.resolve(legacyCopy(text));
  }
  function legacyCopy(text) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    ta.remove();
    return ok;
  }

  function onCopyReceipt(btn) {
    var text = state.form.receipt ? state.form.receipt.formattedSummary : "";
    if (!text) return;
    var original = btn.innerHTML;
    btn.innerHTML = icon("check") + "已复制"; // 100ms 内的瞬时反馈
    btn.classList.add("btn-copied");
    copyText(text).then(function (ok) {
      if (!ok) toast("复制失败，请手动选中文本复制", "warn");
      else toast("回执摘要已复制到剪贴板", "ok");
      setTimeout(function () {
        btn.innerHTML = original;
        btn.classList.remove("btn-copied");
      }, 1800);
    });
  }

  /* ==================== 12. 工作台撤销 / 重做 ==================== */
  function workbenchSnapshot() {
    return {
      compareIds: state.compareIds.slice(0, 3),
      favIds: Array.from(state.favIds),
      plan: clone(state.plan)
    };
  }
  function pushUndo(before, label) {
    state.undoStack.push({ snap: before, label: label });
    if (state.undoStack.length > 60) state.undoStack.shift();
    state.redoStack.length = 0;
    updateUndoUI();
  }
  function applySnapshot(snap) {
    state.compareIds = snap.compareIds.slice(0, 3);
    state.favIds = new Set(snap.favIds);
    state.plan = sanitizePlan(snap.plan);
    persistWorkbench();
    renderCompareBar();
    syncEstimatorUI();
    schedulePlanEval();
    if (state.filters.favoritesOnly) runListQuery();
    else renderLists();
    syncDetailActions();
  }
  function undoWorkbench() {
    var entry = state.undoStack.pop();
    if (!entry) return;
    state.redoStack.push({ snap: workbenchSnapshot(), label: entry.label });
    applySnapshot(entry.snap);
    toast("已撤销：" + entry.label);
    updateUndoUI();
  }
  function redoWorkbench() {
    var entry = state.redoStack.pop();
    if (!entry) return;
    state.undoStack.push({ snap: workbenchSnapshot(), label: entry.label });
    applySnapshot(entry.snap);
    toast("已重做：" + entry.label);
    updateUndoUI();
  }
  function updateUndoUI() {
    var u = state.undoStack[state.undoStack.length - 1];
    var r = state.redoStack[state.redoStack.length - 1];
    U.workbenchUndo.disabled = !u;
    U.workbenchRedo.disabled = !r;
    U.workbenchUndo.title = u ? "撤销：" + u.label + "（Ctrl+Z）" : "暂无可撤销的工作台操作（Ctrl+Z）";
    U.workbenchRedo.title = r ? "重做：" + r.label + "（Ctrl+Shift+Z）" : "暂无可重做的工作台操作（Ctrl+Shift+Z）";
  }

  /* ==================== 13. 事件绑定 ==================== */
  function bindEvents() {
    /* 主题与工作台撤销/重做 */
    U.themeToggle.addEventListener("click", toggleTheme);
    U.workbenchUndo.addEventListener("click", undoWorkbench);
    U.workbenchRedo.addEventListener("click", redoWorkbench);

    /* 全局按钮代理：统一 data-action 分发 */
    document.addEventListener("click", function (e) {
      var btn = e.target.closest("[data-action]");
      if (btn) {
        var a = btn.dataset.action;
        if (a === "open-project") navigateToDetail("project", btn.dataset.id);
        else if (a === "open-article") navigateToDetail("article", btn.dataset.id);
        else if (a === "fav") toggleFavorite(btn.dataset.id);
        else if (a === "compare") toggleCompare(btn.dataset.id);
        else if (a === "toc-go") {
          var head = $("#" + CSS.escape(btn.dataset.target), U.detailBody);
          if (head) head.scrollIntoView({ behavior: "smooth", block: "start" });
        }
        else if (a === "back-list") goBackToList();
        else if (a === "suggest") {
          state.filters.query = btn.dataset.word;
          persistFilters();
          syncToolbar();
          runListQuery();
        }
        else if (a === "defer-start") deferToFreeWeek();
        else if (a === "goto-estimator") {
          U.estSection.scrollIntoView({ behavior: "smooth", block: "start" });
        }
        else if (a === "copy-receipt") onCopyReceipt(btn);
        else if (a === "new-inquiry") {
          U.contactReceipt.hidden = true;
          clearFormAlert();
          U.contactName.focus();
        }
        else if (a === "detach-plan") detachPlan();
        return;
      }
      /* 卡片空白区域点击同样进入详情（按钮已在上面拦截） */
      var card = e.target.closest(".pcard[data-id]");
      if (card && !e.target.closest("button, a, input, select, textarea")) {
        navigateToDetail("project", card.dataset.id);
        return;
      }
      var acard = e.target.closest(".acard[data-id]");
      if (acard && !e.target.closest("button, a, input, select, textarea")) {
        navigateToDetail("article", acard.dataset.id);
      }
    });

    /* 搜索 */
    U.searchInput.addEventListener("input", function () {
      state.filters.query = U.searchInput.value.trim();
      U.searchClear.hidden = !U.searchInput.value;
      persistFilters();
      runListQueryDebounced();
    });
    U.searchInput.addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); runListQuery(); }
      if (e.key === "Escape" && U.searchInput.value) {
        U.searchInput.value = "";
        state.filters.query = "";
        U.searchClear.hidden = true;
        persistFilters();
        runListQuery();
      }
    });
    U.searchClear.addEventListener("click", function () {
      U.searchInput.value = "";
      state.filters.query = "";
      U.searchClear.hidden = true;
      persistFilters();
      runListQuery();
      U.searchInput.focus();
    });

    /* 分类 / 收藏 / 排序 */
    U.categoryFilter.addEventListener("click", function (e) {
      var chip = e.target.closest(".chip[data-category]");
      if (!chip) return;
      state.filters.category = chip.dataset.category;
      persistFilters();
      syncToolbar();
      runListQuery();
    });
    U.favoriteFilter.addEventListener("click", function () {
      state.filters.favoritesOnly = !state.filters.favoritesOnly;
      persistFilters();
      syncToolbar();
      runListQuery();
    });
    U.sortControl.addEventListener("change", function () {
      state.filters.sortBy = U.sortControl.value;
      persistFilters();
      runListQuery();
    });
    U.emptyReset.addEventListener("click", resetFiltersAndQuery);

    /* 详情返回与上下篇切换 */
    U.detailBack.addEventListener("click", goBackToList);
    U.articlePrev.addEventListener("click", function () {
      if (this.dataset.id) navigateToDetail("article", this.dataset.id, { replace: true });
    });
    U.articleNext.addEventListener("click", function () {
      if (this.dataset.id) navigateToDetail("article", this.dataset.id, { replace: true });
    });

    /* 规划台 */
    U.estModes.addEventListener("click", function (e) {
      var card = e.target.closest("[data-testid='est-type']");
      if (!card || card.dataset.id === state.plan.modeId) return;
      var m = state.boot.plannerCatalog.modes.filter(function (x) { return x.id === card.dataset.id; })[0];
      setPlan({ modeId: card.dataset.id }, "切换合作模式为「" + (m ? m.label : card.dataset.id) + "」");
    });
    U.estAddons.addEventListener("click", function (e) {
      var chip = e.target.closest("[data-testid='est-addon']");
      if (!chip) return;
      var id = chip.dataset.id;
      var has = state.plan.addonIds.indexOf(id) !== -1;
      var a = state.boot.plannerCatalog.addons.filter(function (x) { return x.id === id; })[0];
      var next = has ? state.plan.addonIds.filter(function (x) { return x !== id; }) : state.plan.addonIds.concat([id]);
      setPlan({ addonIds: next }, (has ? "取消附加模块「" : "叠加附加模块「") + (a ? a.label : id) + "」");
    });
    U.estScale.addEventListener("change", function () {
      var s = state.boot.plannerCatalog.scales.filter(function (x) { return x.id === U.estScale.value; })[0];
      setPlan({ scaleId: U.estScale.value }, "调整业务规模为「" + (s ? s.label : U.estScale.value) + "」");
    });
    U.estStartWeek.addEventListener("change", function () {
      var w = state.boot.plannerCatalog.calendarWeeks.filter(function (x) { return x.week === U.estStartWeek.value; })[0];
      setPlan({ startWeek: U.estStartWeek.value }, "调整启动周至" + (w ? w.label : U.estStartWeek.value));
    });
    U.calStrip.addEventListener("click", function (e) {
      var cell = e.target.closest(".cal-cell");
      if (!cell) return;
      var w = state.boot.plannerCatalog.calendarWeeks[Number(cell.dataset.idx)];
      if (!w || !w.selectableAsStart || w.week === state.plan.startWeek) return;
      setPlan({ startWeek: w.week }, "调整启动周至" + w.label);
    });
    U.estReset.addEventListener("click", resetPlan);
    U.estApply.addEventListener("click", applyPlanToContact);

    /* 对比篮 */
    U.compareOpen.addEventListener("click", openComparePanel);
    U.compareClear.addEventListener("click", clearCompare);
    U.compareClose.addEventListener("click", closeComparePanel);
    U.compareOverlay.addEventListener("mousedown", function (e) {
      if (e.target === U.compareOverlay) closeComparePanel();
    });

    /* 咨询表单 */
    U.contactForm.addEventListener("submit", onSubmitInquiry);
    ["Name", "Email", "Message"].forEach(function (suffix) {
      var input = U["contact" + suffix];
      var key = suffix.toLowerCase();
      input.addEventListener("input", function () {
        if (saveDraft) saveDraft();
        if (key === "message") updateCharCount();
        /* 字段改对即时消错：仅在该字段已标红时复核 */
        var field = input.closest(".field");
        if (field.classList.contains("invalid")) {
          setFieldError(key, validators[key](input.value));
        }
        if (key !== "message" && !U.contactError.hidden && U.contactError.classList.contains("f-error")) {
          // 表单级错误随任一字段修改即让位，避免旧报错残留
          clearFormAlert();
        }
      });
    });

    /* 键盘：撤销重做快捷键、Esc、/ 聚焦搜索 */
    document.addEventListener("keydown", function (e) {
      var inInput = e.target.closest && e.target.closest("input, textarea, select, [contenteditable]");
      var mod = e.ctrlKey || e.metaKey;
      if (mod && !inInput && (e.key === "z" || e.key === "Z")) {
        e.preventDefault();
        if (e.shiftKey) redoWorkbench();
        else undoWorkbench();
        return;
      }
      if (mod && !inInput && (e.key === "y" || e.key === "Y")) {
        e.preventDefault();
        redoWorkbench();
        return;
      }
      if (e.key === "Escape" && comparePanelOpen) {
        e.preventDefault();
        closeComparePanel();
        return;
      }
      if (e.key === "/" && !inInput && !comparePanelOpen) {
        e.preventDefault();
        U.searchInput.focus();
        U.searchInput.select();
        return;
      }
      /* 对比面板焦点闭环（Tab 不漏到背景页） */
      if (e.key === "Tab" && comparePanelOpen) {
        var focusables = $$("button, [href], input, select, textarea", U.comparePanel)
          .filter(function (n) { return !n.disabled && n.offsetParent !== null; });
        if (!focusables.length) return;
        var first = focusables[0], last = focusables[focusables.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      }
    });

    /* 路由 */
    window.addEventListener("hashchange", routeFromLocation);
  }

  /* ==================== 14. 初始化 ==================== */
  function fillDomRefs() {
    U.toasts = $("#toasts");
    U.themeToggle = $("#theme-toggle");
    U.workbenchUndo = $("#workbench-undo");
    U.workbenchRedo = $("#workbench-redo");
    U.progressBar = $("#reading-progress i");
    U.homeView = $("#home-view");
    U.detailView = $("#detail-view");
    U.searchInput = $("#search-input");
    U.searchClear = $("#search-clear");
    U.categoryFilter = $("#category-filter");
    U.favoriteFilter = $("#favorite-filter");
    U.favCount = $("#fav-count");
    U.sortControl = $("#sort-control");
    U.projectList = $("#project-list");
    U.articleList = $("#article-list");
    U.emptyProjects = $("#empty-projects");
    U.emptyReset = $("#empty-reset");
    U.emptyArticles = $("#empty-articles");
    U.listStatus = $("#list-status");
    U.compareBar = $("#compare-bar");
    U.compareCount = $("#compare-count");
    U.compareChips = $("#compare-chips");
    U.compareOpen = $("#compare-open");
    U.compareClear = $("#compare-clear");
    U.compareOverlay = $("#compare-overlay");
    U.comparePanel = $(".compare-panel");
    U.compareClose = $("#compare-close");
    U.cmpBody = $("#compare-panel-body");
    U.estSection = $("#sec-estimator");
    U.estModes = $("#est-modes");
    U.estAddons = $("#est-addons");
    U.estScale = $("#est-scale");
    U.estStartWeek = $("#est-start-week");
    U.estResult = $("#est-result");
    U.estMilestones = $("#est-milestones");
    U.estConflict = $("#est-conflict");
    U.estReset = $("#est-reset");
    U.estApply = $("#est-apply-to-contact");
    U.estApplyHint = $("#est-apply-hint");
    U.planPendingChip = $("#plan-pending");
    U.calStrip = $("#cal-strip");
    U.contactSection = $("#sec-contact");
    U.contactForm = $("#contact-form");
    U.contactName = $("#contact-name");
    U.contactEmail = $("#contact-email");
    U.contactMessage = $("#contact-message");
    U.errName = $("#err-name");
    U.errEmail = $("#err-email");
    U.errMessage = $("#err-message");
    U.charCount = $("#char-count");
    U.contactError = $("#contact-error");
    U.contactSubmit = $("#contact-submit");
    U.contactReceipt = $("#contact-receipt");
    U.formAttachment = $("#form-attachment");
    U.detailBack = $("#detail-back");
    U.detailKicker = $("#detail-kicker");
    U.detailTitle = $("#detail-title");
    U.detailMeta = $("#detail-meta");
    U.detailBody = $("#detail-body");
    U.tocCard = $("#article-toc");
    U.tocList = $("#toc-list");
    U.detailActions = $("#detail-actions");
    U.articlePager = $("#article-pager");
    U.articlePrev = $("#article-prev");
    U.articleNext = $("#article-next");
  }

  function init() {
    fillDomRefs();
    bindEvents();

    var savedTheme = LS.get("theme", null);
    applyTheme(savedTheme || (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"));

    /* 防抖器绑定 */
    runListQueryDebounced = debounce(runListQuery, 300);
    schedulePlanEval = debounce(runPlanEval, 160);
    saveDraft = debounce(function () {
      LS.set("formDraft", {
        name: U.contactName.value,
        email: U.contactEmail.value,
        message: U.contactMessage.value
      });
    }, 350);

    /* 表单草稿恢复（刷新不丢） */
    var draft = LS.get("formDraft", null);
    if (draft) {
      U.contactName.value = draft.name || "";
      U.contactEmail.value = draft.email || "";
      U.contactMessage.value = draft.message || "";
    }
    updateCharCount();
    renderAttachment();

    LincheMockAPI.getBootstrap().then(
      function (boot) {
        state.boot = boot;
        var savedPlan = LS.get("plan", null);
        state.plan = sanitizePlan(savedPlan || clone(boot.defaultPlan));
        if (!savedPlan) persistWorkbench();

        renderHero();
        buildFilterControls();
        buildEstimatorControls();
        syncEstimatorUI();
        syncToolbar();
        updateUndoUI();
        renderCompareBar();
        renderCalStrip();
        renderPlanResult();
        runPlanEval();
        runListQuery();
        routeFromLocation(); // 支持刷新 / 复制链接直接落在详情页
      },
      function (err) {
        bootFail();
        toast("本地模拟服务初始化失败：" + (err && err.message ? err.message : "未知错误"), "err");
      }
    );
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();

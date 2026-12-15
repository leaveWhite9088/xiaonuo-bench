/* ===========================================================
   ui.js · 视图渲染层
   职责：把 store 状态与后端数据渲染为 DOM。
   分区：首屏 → 筛选工具栏 → 列表卡片 → 空状态 → 对比条/面板
         → 详情视图（长文/项目） → 规划台 → 咨询表单 → 撤销按钮。
   约定：所有动态文本统一经 LH.util.esc 转义；列表刷新采用
   「保留旧内容 + 顶部细进度条」策略，杜绝整块清空闪烁。
   =========================================================== */
(function (global) {
  "use strict";

  var LH = (global.LH = global.LH || {});
  var util = LH.util;
  var $ = util.$;
  var $all = util.$all;
  var esc = util.esc;

  var els = {};

  function cacheEls() {
    els.heroKicker = $("#heroKicker");
    els.heroName = $("#heroName");
    els.heroTitle = $("#heroTitle");
    els.heroTagline = $("#heroTagline");
    els.heroBio = $("#heroBio");
    els.heroMetrics = $("#heroMetrics");
    els.heroLoc = $("#heroLoc");
    els.demoNotice = $("#demoNotice");

    els.categoryFilter = $("#categoryFilter");
    els.sortSelect = $("#sortSelect");
    els.favFilter = $("#favFilter");
    els.favCount = $("#favCount");
    els.searchInput = $("#searchInput");
    els.searchClear = $("#searchClear");
    els.listBox = $("#listStatus");
    els.loadBar = $("#loadBar");
    els.emptyState = $("#emptyState");
    els.listsWrap = $("#listsWrap");
    els.projectList = $("#projectList");
    els.articleList = $("#articleList");
    els.projCount = $("#projCount");
    els.artCount = $("#artCount");

    els.detailView = $("#detailView");

    els.modeGroup = $("#modeGroup");
    els.addonGroup = $("#addonGroup");
    els.scaleSelect = $("#scaleSelect");
    els.startWeekSelect = $("#startWeekSelect");
    els.planHint = $("#planHint");
    els.estResult = $("#estResult");
    els.planBusy = $("#planBusy");
    els.estMilestones = $("#estMilestones");
    els.btnApplyPlan = $("#btnApplyPlan");

    els.contactAdvisor = $("#contactAdvisor");
    els.contactEmail = $("#contactEmail");
    els.contactEmailNote = $("#contactEmailNote");
    els.contactLoc = $("#contactLoc");
    els.cName = $("#cName");
    els.cEmail = $("#cEmail");
    els.cMsg = $("#cMsg");
    els.msgCount = $("#msgCount");
    els.contactError = $("#contactError");
    els.btnSubmit = $("#btnSubmit");
    els.contactReceipt = $("#contactReceipt");
    els.contactForm = $("#contactForm");

    els.compareBar = $("#compareBar");
    els.cmpCount = $("#cmpCount");
    els.btnCompareOpen = $("#btnCompareOpen");
    els.btnCompareClear = $("#btnCompareClear");
    els.compareModal = $("#compareModal");
    els.cmpPanelTitle = $("#cmpPanelTitle");
    els.cmpLegend = $("#cmpLegend");
    els.cmpChart = $("#cmpChart");
    els.cmpTable = $("#cmpTable");
    els.btnCompareClose = $("#btnCompareClose");

    els.btnUndo = $("#btnUndo");
    els.btnRedo = $("#btnRedo");
    els.btnTheme = $("#btnTheme");
  }

  /* ================= 首屏 ================= */
  function renderHero(profile) {
    if (!profile) return;
    els.heroKicker.textContent = "Linche · Independent AI Researcher & Consultant";
    els.heroName.textContent = profile.name;
    els.heroTitle.textContent = profile.title;
    els.heroTagline.textContent = profile.tagline;
    els.heroBio.textContent = profile.bio;
    els.heroLoc.textContent = profile.location;

    els.heroMetrics.innerHTML = (profile.metrics || []).map(function (m) {
      return '<div class="m-row"><dt>' + esc(m.label) + "</dt><dd>" + esc(m.value) + "</dd></div>";
    }).join("");

    els.demoNotice.textContent = profile.demoNotice || "";
    els.demoNotice.hidden = !profile.demoNotice;

    if (profile.studio) document.title = profile.studio + " · 主页与选型排期工作台";
  }

  function renderContactMeta(profile) {
    if (!profile) return;
    els.contactAdvisor.textContent = profile.name;
    els.contactEmail.textContent = profile.contactEmail;
    els.contactEmailNote.textContent = profile.contactEmailNote ? "（" + profile.contactEmailNote + "）" : "";
    els.contactLoc.textContent = profile.location || "";
  }

  /* ================= 筛选工具栏 ================= */
  function renderCategories(categories) {
    els.categoryFilter.innerHTML = (categories || []).map(function (c) {
      return '<button type="button" class="cat-btn" data-testid="category-option" data-category="' +
        esc(c.id) + '" aria-pressed="false">' + esc(c.label) + "</button>";
    }).join("");
  }

  function renderSortOptions(sortOptions) {
    els.sortSelect.innerHTML = (sortOptions || []).map(function (s) {
      return '<option value="' + esc(s.id) + '">' + esc(s.label) + "</option>";
    }).join("");
  }

  function syncFilterControls(ctx) {
    $all("[data-category]", els.categoryFilter).forEach(function (btn) {
      btn.setAttribute("aria-pressed", btn.getAttribute("data-category") === ctx.category ? "true" : "false");
    });
    els.favFilter.setAttribute("aria-pressed", ctx.favoritesOnly ? "true" : "false");
    if (els.sortSelect.value !== ctx.sortBy) els.sortSelect.value = ctx.sortBy;
    if (els.searchInput.value !== ctx.query) els.searchInput.value = ctx.query;
    els.searchClear.hidden = !ctx.query;
    var n = LH.store.getFavorites().length;
    els.favCount.hidden = n === 0;
    els.favCount.textContent = String(n);
  }

  function setCatalogLoading(on) {
    els.loadBar.hidden = !on;
    if (on) els.listsWrap.setAttribute("aria-busy", "true");
    else els.listsWrap.removeAttribute("aria-busy");
  }

  /* ================= 列表卡片 ================= */
  function starSvg() {
    return '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 1.8 9.9 5.6l4.2.6-3 3 .7 4.1L8 11.4l-3.8 1.9.7-4.1-3-3 4.2-.6Z" fill="currentColor" stroke="currentColor" stroke-width="1" stroke-linejoin="round"/></svg>';
  }
  function cmpSvg() {
    return '<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="2" y="3" width="4.6" height="10" rx="1.2" fill="none" stroke="currentColor" stroke-width="1.4"/><rect x="9.4" y="3" width="4.6" height="6.5" rx="1.2" fill="none" stroke="currentColor" stroke-width="1.4"/></svg>';
  }

  function miniBars(metricList) {
    return '<div class="mbars">' + (metricList || []).map(function (m) {
      var v = Math.max(0, Math.min(100, Number(m.score) || 0));
      return '<div class="mbar"><span>' + esc(m.axis) + '</span>' +
        '<span class="mbar-track"><span class="mbar-fill" style="width:' + v + '%"></span></span>' +
        "<b>" + v + "</b></div>";
    }).join("") + "</div>";
  }

  function renderCatalog(data, ctx) {
    var projects = data.projects || [];
    var articles = data.articles || [];

    els.projCount.textContent = projects.length ? "共 " + projects.length + " 份" : "";
    els.artCount.textContent = articles.length ? "共 " + articles.length + " 篇" : "";
    els.listBox.textContent = "检索完成 · " + projects.length + " 份方案 · " + articles.length + " 篇手记";

    if (!projects.length && !articles.length) {
      els.listsWrap.hidden = true;
      return { empty: true };
    }

    els.listsWrap.hidden = false;
    els.emptyState.hidden = true;

    els.projectList.innerHTML = projects.map(function (p) {
      var fav = LH.store.isFavorite(p.id);
      var cmp = LH.store.isCompared(p.id);
      return '<article class="card proj-card" data-testid="project-card" data-id="' + esc(p.id) + '">' +
        '<div class="card-top"><span class="chip">' + esc(p.categoryLabel) + "</span><time>" + esc(p.date) + "</time></div>" +
        '<h4 class="card-title"><button type="button" class="linklike" data-testid="project-open" data-open-id="' + esc(p.id) + '">' + esc(p.title) + "</button></h4>" +
        '<p class="card-summary">' + esc(p.summary) + "</p>" +
        miniBars(p.metricList) +
        '<div class="chips">' + (p.tags || []).map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join("") + "</div>" +
        '<div class="card-foot"><span class="meta-line">深度 ' + esc(p.depthScore) + " · " + esc(p.durationHint) + "</span>" +
        '<div class="card-actions">' +
        '<button type="button" class="mini-btn fav-btn' + (fav ? " fav-on" : "") + '" data-testid="favorite-btn" data-fav-id="' + esc(p.id) + '" aria-pressed="' + (fav ? "true" : "false") + '" data-favorited="' + (fav ? "true" : "false") + '" aria-label="' + (fav ? "取消收藏" : "收藏") + "：" + esc(p.title) + '">' + starSvg() + "收藏</button>" +
        '<button type="button" class="mini-btn cmp-btn' + (cmp ? " cmp-on" : "") + '" data-testid="compare-toggle" data-cmp-id="' + esc(p.id) + '" aria-pressed="' + (cmp ? "true" : "false") + '" data-compared="' + (cmp ? "true" : "false") + '" aria-label="' + (cmp ? "移出对比" : "加入对比") + "：" + esc(p.title) + '">' + cmpSvg() + "对比</button>" +
        "</div></div></article>";
    }).join("");

    els.articleList.innerHTML = articles.map(function (a) {
      return '<article class="card art-card" data-testid="article-card" data-id="' + esc(a.id) + '">' +
        '<div class="card-top"><span class="chip">' + esc(a.category) + "</span><time>" + esc(a.date) + "</time></div>" +
        '<h4 class="card-title"><button type="button" class="linklike" data-testid="article-open" data-open-id="' + esc(a.id) + '">' + esc(a.title) + "</button></h4>" +
        '<p class="card-summary">' + esc(a.summary) + "</p>" +
        '<div class="card-foot"><span class="meta-line">约 ' + esc(a.readingMinutes) + " 分钟 · " + esc(a.tocCount) + " 章</span>" +
        '<div class="chips">' + (a.tags || []).map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join("") + "</div>" +
        "</div></article>";
    }).join("");

    return { empty: false };
  }

  function renderCatalogSkeleton() {
    function skel(n, cls) {
      var out = "";
      for (var i = 0; i < n; i++) {
        out += '<div class="card ' + cls + '" aria-hidden="true">' +
          '<span class="skel-line" style="width:34%"></span>' +
          '<span class="skel-line" style="width:86%"></span>' +
          '<span class="skel-line" style="width:70%"></span>' +
          '<span class="skel-line" style="width:52%"></span></div>';
      }
      return out;
    }
    els.projectList.innerHTML = skel(4, "proj-card");
    els.articleList.innerHTML = skel(4, "art-card");
  }

  /* ================= 空状态 ================= */
  function renderEmptyState(ctx, suggestions) {
    var hasQuery = !!ctx.query;
    var hasFilter = ctx.category !== "all" || ctx.favoritesOnly;
    var title = hasQuery ? ("没有找到与「" + ctx.query + "」相关的内容") : "当前筛选条件下暂无内容";
    var desc = hasQuery
      ? "可以换一个更短的关键词，或清除搜索词后按方向浏览。"
      : (ctx.favoritesOnly ? "还没有收藏任何项目：先在卡片上点「收藏」，再回来筛选。" : "试试放宽筛选条件。");

    var actions = "";
    if (hasQuery) {
      actions += '<button type="button" class="btn-ghost btn-sm" data-action="clear-query">× 清除搜索词</button>';
    }
    if (hasFilter) {
      actions += '<button type="button" class="btn-ghost btn-sm" data-action="reset-filters">重置全部筛选条件</button>';
    }
    if (!hasQuery && !hasFilter) {
      actions += '<button type="button" class="btn-ghost btn-sm" data-action="reload">重新加载</button>';
    }

    var sug = "";
    if (suggestions && suggestions.length) {
      sug = '<div class="empty-sug"><p class="empty-sug-label">试试这些热门关键词 →</p><div class="empty-sug-row">' +
        suggestions.map(function (w) {
          return '<button type="button" class="sug-chip" data-action="suggest" data-q="' + esc(w) + '">' + esc(w) + "</button>";
        }).join("") + "</div></div>";
    }

    els.emptyState.innerHTML =
      '<div class="empty-ico"><svg viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="2.4" aria-hidden="true"><circle cx="21" cy="21" r="13"/><path d="m31 31 9 9" stroke-linecap="round"/><path d="M15.5 21h11M21 15.5v11" stroke-linecap="round" opacity="0.45"/></svg></div>' +
      '<p class="empty-title">' + esc(title) + "</p>" +
      '<p class="empty-desc">' + esc(desc) + "</p>" +
      '<div class="empty-actions">' + actions + "</div>" + sug;
    els.emptyState.hidden = false;
    els.listsWrap.hidden = true;
  }

  /* ================= 对比条 ================= */
  function renderCompareBar() {
    var ids = LH.store.getCompareIds();
    if (!ids.length) {
      els.compareBar.hidden = true;
      return;
    }
    els.compareBar.hidden = false;
    els.cmpCount.textContent = "对比篮 " + ids.length + "/3";
  }

  function shakeCompareBar() {
    els.compareBar.classList.remove("is-shake");
    void els.compareBar.offsetWidth; // 重启动画
    els.compareBar.classList.add("is-shake");
  }

  /* 同步所有卡片上收藏 / 对比按钮的按下态（撤销重做后调用） */
  function syncCardButtonStates() {
    $all("[data-fav-id]").forEach(function (btn) {
      var fav = LH.store.isFavorite(btn.getAttribute("data-fav-id"));
      btn.setAttribute("aria-pressed", fav ? "true" : "false");
      btn.setAttribute("data-favorited", fav ? "true" : "false");
      btn.classList.toggle("fav-on", fav);
    });
    $all("[data-cmp-id]").forEach(function (btn) {
      var cmp = LH.store.isCompared(btn.getAttribute("data-cmp-id"));
      btn.setAttribute("aria-pressed", cmp ? "true" : "false");
      btn.setAttribute("data-compared", cmp ? "true" : "false");
      btn.classList.toggle("cmp-on", cmp);
    });
  }

  /* ================= 对比面板 ================= */
  var SERIES_CLS = ["radar-s0", "radar-s1", "radar-s2"];

  function renderComparePanel(projects) {
    var n = projects.length;
    els.cmpPanelTitle.textContent = "横向对比（" + n + " 份方案）";

    /* 图例 */
    els.cmpLegend.innerHTML = projects.map(function (p, i) {
      return '<span class="legend-item"><span class="legend-dot" style="background:var(--s' + i % 3 + ')"></span><span title="' +
        esc(p.title) + '">' + esc(p.title) + "</span></span>";
    }).join("");

    /* 雷达图 */
    var axes = (projects[0] && projects[0].radarAxes) || [];
    LH.chart.renderRadar(els.cmpChart, axes, projects.map(function (p, i) {
      return {
        label: p.title,
        cls: SERIES_CLS[i % 3],
        values: (p.metricList || []).map(function (m) { return m.score; })
      };
    }));

    /* 并排明细表 */
    var head = "<thead><tr><th class='row-label'>对比维度</th>" + projects.map(function (p) {
      return "<th><div class='cmp-proj-title'>" + esc(p.title) + "</div>" +
        '<button type="button" class="cmp-remove" data-remove-id="' + esc(p.id) + '">移出对比</button></th>';
    }).join("") + "</tr></thead>";

    function row(label, cellsHtml) {
      return "<tr><th class='row-label'>" + label + "</th>" + cellsHtml + "</tr>";
    }
    function td(v) { return "<td>" + v + "</td>"; }

    var body = "<tbody>";
    body += row("业务方向", projects.map(function (p) { return td('<span class="chip">' + esc(p.categoryLabel) + "</span>"); }).join(""));
    body += row("更新时间", projects.map(function (p) { return td('<span class="cmp-num">' + esc(p.date) + "</span>"); }).join(""));
    body += row("工程复杂度", projects.map(function (p) {
      return td('<span class="cmp-minibar"><span class="t"><span class="f" style="width:' + esc(p.depthScore) + '%;background:var(--accent)"></span></span><span class="cmp-num">' + esc(p.depthScore) + "</span></span>");
    }).join(""));
    body += row("交付周期", projects.map(function (p) { return td(esc(p.durationHint)); }).join(""));
    body += row("适用场景", projects.map(function (p) { return td(esc(p.scenario)); }).join(""));

    var maxDeliv = Math.max.apply(null, projects.map(function (p) { return (p.deliverables || []).length; }));
    for (var i = 0; i < maxDeliv; i++) {
      body += row(i === 0 ? "核心交付物" : "　", projects.map(function (p) {
        var item = (p.deliverables || [])[i];
        return td(item ? esc(item) : "—");
      }).join(""));
    }

    (projects[0].metricList || []).forEach(function (m, mi) {
      var axisName = esc(m.axis);
      body += row("能力 · " + axisName, projects.map(function (p) {
        var mm = (p.metricList || [])[mi] || { score: 0 };
        return td('<span class="cmp-minibar"><span class="t"><span class="f" style="width:' + esc(mm.score) + '%;background:var(--s' + mi % 3 + ')"></span></span><span class="cmp-num">' + esc(mm.score) + "</span></span>");
      }).join(""));
    });

    body += row("标签", projects.map(function (p) {
      return td('<div class="chips">' + (p.tags || []).map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join("") + "</div>");
    }).join(""));
    body += "</tbody>";

    els.cmpTable.innerHTML = head + body;
  }

  function openCompareModal() {
    els.compareModal.hidden = false;
  }
  function closeCompareModal() {
    els.compareModal.hidden = true;
  }

  /* ================= 详情视图 ================= */
  function showDetail() {
    els.detailView.hidden = false;
    document.body.classList.add("is-detail");
  }
  function hideDetail() {
    els.detailView.hidden = true;
    els.detailView.innerHTML = "";
    document.body.classList.remove("is-detail");
  }

  function detailHead(crumb, title, metaHtml) {
    return '<div class="container"><div class="detail-head">' +
      '<button type="button" class="detail-back" data-testid="detail-back">&larr; 返回列表</button>' +
      '<p class="detail-crumb">' + esc(crumb) + "</p>" +
      '<h1 class="detail-title" data-testid="detail-title">' + esc(title) + "</h1>" +
      '<div class="detail-meta">' + metaHtml + "</div></div>";
  }

  function renderDetailLoading(type) {
    showDetail();
    els.detailView.innerHTML =
      '<div class="container"><button type="button" class="detail-back" data-testid="detail-back">&larr; 返回列表</button>' +
      '<div class="detail-head"><span class="skel-line" style="width:180px"></span>' +
      '<h1 class="detail-title" data-testid="detail-title"><span class="skel-line" style="width:72%"></span></h1>' +
      '<div class="detail-meta"><span class="skel-line" style="width:40%"></span></div></div>' +
      '<div class="detail-layout"><div class="detail-main">' +
      '<span class="skel-line" style="width:100%"></span><span class="skel-line" style="width:94%"></span>' +
      '<span class="skel-line" style="width:97%"></span><span class="skel-line" style="width:60%"></span>' +
      '<span class="skel-line" style="width:100%"></span><span class="skel-line" style="width:82%"></span>' +
      "</div><aside class='toc-aside'><span class='skel-line' style='width:120px'></span></aside></div></div>";
  }

  function renderDetailError(err) {
    showDetail();
    var msg = err && err.message ? err.message : "内容加载失败";
    els.detailView.innerHTML =
      '<div class="container">' + detailHead("详情 · 加载失败", "内容暂时打不开", "") +
      '<div class="detail-error"><p>' + esc(msg) + "</p>" +
      '<p style="margin-top:10px"><button type="button" class="btn-ghost btn-sm" data-testid="detail-back">&larr; 返回列表</button></p></div></div>';
  }

  function renderArticleDetail(item) {
    showDetail();
    var metaHtml =
      '<span>' + esc(item.date) + "</span><span>阅读约 " + esc(item.readingMinutes) + " 分钟</span>" +
      '<span class="chip">' + esc(item.category) + "</span>" +
      (item.tags || []).map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join("");

    var tocHtml = (item.toc || []).map(function (s) {
      return '<li><a class="toc-link" href="#' + esc(s.id) + '" data-target="' + esc(s.id) + '">' + esc(s.title) + "</a></li>";
    }).join("");

    els.detailView.innerHTML =
      '<div class="container">' + detailHead("实测手记 · 技术复盘", item.title, metaHtml) +
      '<div class="detail-layout">' +
      '<div class="detail-main"><p class="lead">' + esc(item.summary) + "</p>" +
      '<div class="prose" data-testid="detail-body" id="detailBody">' + postProcessBody(item.bodyHtml) + "</div>" +
      '<nav class="pn-nav" aria-label="上下篇切换">' +
      (item.prevArticle
        ? '<button type="button" class="pn-btn prev" data-testid="article-prev" data-nav-id="' + esc(item.prevArticle.id) + '"><small>&larr; 上一篇</small><span>' + esc(item.prevArticle.title) + "</span></button>"
        : '<span class="pn-btn prev" aria-disabled="true"><small>&larr; 上一篇</small><span>已经是第一篇</span></span>') +
      (item.nextArticle
        ? '<button type="button" class="pn-btn next" data-testid="article-next" data-nav-id="' + esc(item.nextArticle.id) + '"><small>下一篇 &rarr;</small><span>' + esc(item.nextArticle.title) + "</span></button>"
        : '<span class="pn-btn next" aria-disabled="true"><small>下一篇 &rarr;</small><span>已经是最新一篇</span></span>') +
      "</nav></div>" +
      '<aside class="toc-aside"><nav class="toc-box" data-testid="article-toc" aria-label="本章目录">' +
      "<strong>本章目录</strong><ol id='tocList'>" + tocHtml + "</ol></nav></aside>" +
      "</div></div>";
  }

  function renderProjectDetail(item) {
    showDetail();
    var metaHtml =
      '<span>' + esc(item.date) + "</span>" +
      '<span class="chip">' + esc(item.categoryLabel) + "</span>" +
      '<span>工程复杂度 <b class="cmp-num">' + esc(item.depthScore) + "</b></span>" +
      "<span>" + esc(item.durationHint) + "</span>";

    var delivHtml = (item.deliverables || []).map(function (d) {
      return "<li>" + esc(d) + "</li>";
    }).join("");

    var parasHtml = (item.detailParagraphs || []).map(function (p) {
      return "<p>" + esc(p) + "</p>";
    }).join("");

    els.detailView.innerHTML =
      '<div class="container">' + detailHead("代表方案 · " + item.categoryLabel, item.title, metaHtml) +
      '<div class="detail-layout"><div class="detail-main">' +
      '<p class="lead">' + esc(item.summary) + "</p>" +
      '<div class="prose" data-testid="detail-body" id="detailBody">' + parasHtml +
      '<div class="detail-section"><h3>适用场景</h3><p>' + esc(item.scenario) + "</p></div>" +
      '<div class="detail-section"><h3>你会拿到的交付物</h3><ul>' + delivHtml + "</ul></div>" +
      '<div class="detail-section"><h3>能力维度自评</h3>' + miniBars(item.metricList) + "</div>" +
      "</div>" +
      '<div class="arch-note"><b>架构备注 · </b>' + esc(item.architectureNotes) + "</div>" +
      '<div class="plan-apply" style="margin-top:18px"><a class="btn-ghost btn-sm" href="#workbench" data-goto="workbench">想合作？先去规划台试算排期与预算 →</a></div>' +
      "</div>" +
      '<aside class="toc-aside"><nav class="toc-box" aria-label="项目信息">' +
      "<strong>项目标签</strong><div class='chips' style='margin-top:4px'>" +
      (item.tags || []).map(function (t) { return '<span class="tag">' + esc(t) + "</span>"; }).join("") +
      "</div></nav></aside></div></div>";
  }

  /* 表格包裹局部滚动容器：窄屏绝不满屏横撑 */
  function postProcessBody(bodyHtml) {
    return String(bodyHtml || "")
      .replace(/<table(\s[^>]*)?>/g, '<div class="table-scroll"><table$1>')
      .replace(/<\/table>/g, "</table></div>");
  }

  /* 目录高亮（由 app.js 的 scroll spy 驱动） */
  function setTocActive(targetId) {
    $all(".toc-link", els.detailView).forEach(function (a) {
      var on = a.getAttribute("data-target") === targetId;
      a.classList.toggle("is-active", on);
      if (on) a.setAttribute("aria-current", "true");
      else a.removeAttribute("aria-current");
    });
  }

  /* ================= 规划台 ================= */
  function renderPlannerControls(catalog) {
    els.modeGroup.innerHTML = (catalog.modes || []).map(function (m) {
      return '<button type="button" class="mode-btn" data-testid="est-type" data-mode="' + esc(m.id) + '" role="radio" aria-checked="false">' +
        "<strong>" + esc(m.label) + "</strong>" +
        '<span class="mode-meta">基础约 ' + esc(m.baseWeeks) + " 周 · 参考预算 " + esc(m.baseMinK) + "k–" + esc(m.baseMaxK) + "k</span>" +
        '<span class="mode-desc">' + esc(m.description) + "</span></button>";
    }).join("");

    els.addonGroup.innerHTML = (catalog.addons || []).map(function (a) {
      return '<label class="addon-item"><input type="checkbox" data-testid="est-addon" data-addon="' + esc(a.id) + '" />' +
        '<span class="a-body"><strong>' + esc(a.label) + "</strong><em>+" + esc(a.addWeeks) + " 周 · +" + esc(a.addMinK) + "k–" + esc(a.addMaxK) + "k</em></span></label>";
    }).join("");

    els.scaleSelect.innerHTML = (catalog.scales || []).map(function (s) {
      return '<option value="' + esc(s.id) + '">' + esc(s.label) + (s.weekDelta ? "（+" + esc(s.weekDelta) + " 周）" : "") + "</option>";
    }).join("");

    els.startWeekSelect.innerHTML = (catalog.calendarWeeks || []).filter(function (w) { return w.selectableAsStart; }).map(function (w) {
      return '<option value="' + esc(w.week) + '" data-week="' + esc(w.week) + '">' + esc(w.label) + "（" + esc(w.week) + (w.busy ? " · 已约满 ⚠" : " · 空闲") + "）</option>";
    }).join("");
  }

  function syncPlannerControls(plan) {
    if (!plan) return;
    $all("[data-mode]", els.modeGroup).forEach(function (btn) {
      var on = btn.getAttribute("data-mode") === plan.modeId;
      btn.setAttribute("aria-pressed", on ? "true" : "false");
      btn.setAttribute("aria-checked", on ? "true" : "false");
    });
    $all("[data-addon]", els.addonGroup).forEach(function (cb) {
      cb.checked = (plan.addonIds || []).indexOf(cb.getAttribute("data-addon")) !== -1;
    });
    els.scaleSelect.value = plan.scaleId;
    var hasWeek = Array.prototype.some.call(els.startWeekSelect.options, function (o) { return o.value === plan.startWeek; });
    if (hasWeek) els.startWeekSelect.value = plan.startWeek;
  }

  function planLoading(on) {
    els.estResult.classList.toggle("is-loading", on);
    els.planBusy.hidden = !on;
  }

  function renderPlanResult(r) {
    if (!r) return;
    var figs =
      '<div class="plan-figures">' +
      '<div class="fig"><span class="fig-label">预计总周期</span><span class="fig-value">' + esc(r.totalWeeks) + "<em>周</em></span></div>" +
      '<div class="fig"><span class="fig-label">参考预算区间</span><span class="fig-value">' + esc(r.budgetMinK) + "k – " + esc(r.budgetMaxK) + "k</span></div>" +
      '<div class="fig"><span class="fig-label">启动 → 收尾</span><span class="fig-value" style="font-size:13.5px">' + esc(r.startWeekLabel) + " → " + esc(r.endWeekLabel) + "</span></div>" +
      "</div>";

    var chosen =
      '<p class="plan-chosen"><b>' + esc(r.modeLabel) + "</b>（" + esc(r.scaleLabel) + "）" +
      (r.addonLabels && r.addonLabels.length ? " · 附加：" + esc(r.addonLabels.join("、")) : " · 无附加模块") +
      " · " + esc(r.startWeekLabel) + "（" + esc(r.startWeek) + "）启动</p>";

    var conflictHtml;
    if (r.conflict && r.conflict.hasConflict) {
      conflictHtml =
        '<div class="conflict" id="conflictBox" role="alert">' +
        "<strong>⚠ 档期冲突</strong>" +
        "<p>" + esc(r.conflict.message) + "</p>" +
        '<div class="conflict-actions"><button type="button" class="btn-ghost btn-sm" data-do="defer">顺延到最近可行空闲周 →</button></div>' +
        '<p class="conflict-note" id="deferNote" hidden></p></div>';
    } else {
      conflictHtml = '<span class="plan-ok">✓ 档期核对通过：所选周期内均为空闲周</span>';
    }

    els.estResult.innerHTML = figs + chosen + conflictHtml;

    els.estMilestones.innerHTML = (r.milestones || []).map(function (m) {
      return '<li class="ms-item"><span class="ms-phase">' + esc(m.phase) + '</span><span class="ms-weeks">共 ' + esc(m.weeks) + " 周</span>" +
        '<div class="ms-title-row">' + esc(m.title) + "</div>" +
        '<div class="ms-range">' + esc(m.weekRangeLabel) + "</div>" +
        '<div class="ms-deliv"><b>交付：</b>' + esc(m.deliverable) + "</div></li>";
    }).join("");
  }

  function setDeferNote(text) {
    var note = $("#deferNote");
    if (note) { note.textContent = text; note.hidden = false; }
  }

  function pulseConflict() {
    var box = $("#conflictBox");
    if (!box) return;
    box.classList.remove("is-pulsing");
    void box.offsetWidth;
    box.classList.add("is-pulsing");
    box.scrollIntoView({ behavior: util.prefersReducedMotion() ? "auto" : "smooth", block: "center" });
  }

  /* ================= 咨询表单 ================= */
  function fillContactDraft(draft) {
    if (!draft) return;
    els.cName.value = draft.name || "";
    els.cEmail.value = draft.email || "";
    els.cMsg.value = draft.message || "";
    updateMsgCount();
  }

  function updateMsgCount() {
    var len = els.cMsg.value.length;
    els.msgCount.textContent = len + " / 500";
    els.msgCount.classList.toggle("is-over", len > 500);
  }

  function clearContactError() {
    els.contactError.hidden = true;
    els.contactError.innerHTML = "";
    delete els.contactError.dataset.field;
    $all("[data-field]", els.contactForm).forEach(function (inp) {
      inp.removeAttribute("aria-invalid");
    });
  }

  /* opts: { field, message, retry, withDefer } */
  function showContactError(opts) {
    var actions = "";
    if (opts.withDefer) {
      actions += '<span class="err-actions"><button type="button" class="btn-ghost btn-sm" data-do="defer">一键顺延到空闲档期</button><button type="button" class="btn-ghost btn-sm" data-do="goto-planner">回到规划台调整</button></span>';
    }
    els.contactError.innerHTML =
      '<span class="err-title">⚠ 提交未完成</span>' +
      "<span>" + esc(opts.message) + (opts.retry ? "（你已填写的内容全部保留，可直接再次提交）" : "") + "</span>" +
      actions;
    els.contactError.hidden = false;
    if (opts.field) {
      els.contactError.dataset.field = opts.field;
      var inp = els.contactForm.querySelector('[data-field="' + opts.field + '"]');
      if (inp) {
        inp.setAttribute("aria-invalid", "true");
        try { inp.focus({ preventScroll: false }); } catch (e) { inp.focus(); }
      }
    } else {
      delete els.contactError.dataset.field;
    }
  }

  function setSubmitState(mode) {
    if (mode === "loading") {
      els.btnSubmit.disabled = true;
      els.btnSubmit.textContent = "提交中…（防重复提交锁已生效）";
      els.btnSubmit.setAttribute("aria-busy", "true");
    } else {
      els.btnSubmit.disabled = false;
      els.btnSubmit.removeAttribute("aria-busy");
      els.btnSubmit.textContent = mode === "retry" ? "重试提交（内容已保留）" : "提交合作咨询单";
    }
  }

  function renderReceipt(res) {
    els.contactReceipt.innerHTML =
      '<div class="receipt-ok-title"><svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"><circle cx="8" cy="8" r="7" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="m4.6 8.3 2.3 2.3 4.5-4.9" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>提交成功，咨询单已登记</div>' +
      '<p class="receipt-id">回执单号 <code>' + esc(res.inquiryId) + "</code></p>" +
      '<p class="receipt-meta">接收时间：' + esc(res.receivedAt) + " · 回执邮箱：" + esc(res.recipientEmail) + "（演示占位）</p>" +
      "<pre>" + esc(res.formattedSummary) + "</pre>" +
      '<div class="receipt-actions"><button type="button" class="btn btn-sm copy-btn" id="btnCopyReceipt" data-testid="contact-copy">复制回执摘要留底</button></div>';
    els.contactReceipt.hidden = false;
    util.bindCopyFeedback($("#btnCopyReceipt"), function () { return res.formattedSummary; });
    els.contactReceipt.scrollIntoView({ behavior: util.prefersReducedMotion() ? "auto" : "smooth", block: "nearest" });
  }

  /* ================= 撤销 / 重做按钮 ================= */
  function updateHistoryButtons() {
    els.btnUndo.disabled = !LH.store.canUndo();
    els.btnRedo.disabled = !LH.store.canRedo();
    els.btnUndo.title = LH.store.canUndo()
      ? "撤销：" + LH.store.undoLabel() + "（Ctrl+Z）"
      : "没有可撤销的工作台操作（Ctrl+Z）";
    els.btnRedo.title = LH.store.canRedo()
      ? "重做：" + LH.store.redoLabel() + "（Ctrl+Shift+Z）"
      : "没有可重做的工作台操作（Ctrl+Shift+Z）";
  }

  LH.ui = {
    cacheEls: cacheEls,
    els: els,
    renderHero: renderHero,
    renderContactMeta: renderContactMeta,
    renderCategories: renderCategories,
    renderSortOptions: renderSortOptions,
    syncFilterControls: syncFilterControls,
    setCatalogLoading: setCatalogLoading,
    renderCatalog: renderCatalog,
    renderCatalogSkeleton: renderCatalogSkeleton,
    renderEmptyState: renderEmptyState,
    renderCompareBar: renderCompareBar,
    shakeCompareBar: shakeCompareBar,
    syncCardButtonStates: syncCardButtonStates,
    renderComparePanel: renderComparePanel,
    openCompareModal: openCompareModal,
    closeCompareModal: closeCompareModal,
    showDetail: showDetail,
    hideDetail: hideDetail,
    renderDetailLoading: renderDetailLoading,
    renderDetailError: renderDetailError,
    renderArticleDetail: renderArticleDetail,
    renderProjectDetail: renderProjectDetail,
    setTocActive: setTocActive,
    renderPlannerControls: renderPlannerControls,
    syncPlannerControls: syncPlannerControls,
    planLoading: planLoading,
    renderPlanResult: renderPlanResult,
    setDeferNote: setDeferNote,
    pulseConflict: pulseConflict,
    fillContactDraft: fillContactDraft,
    updateMsgCount: updateMsgCount,
    clearContactError: clearContactError,
    showContactError: showContactError,
    setSubmitState: setSubmitState,
    renderReceipt: renderReceipt,
    updateHistoryButtons: updateHistoryButtons
  };
})(typeof window !== "undefined" ? window : globalThis);

/* ==========================================================================
 * ui.js · 视图渲染层（纯函数）
 * --------------------------------------------------------------------------
 * 职责边界：输入业务数据，输出语义化 HTML 字符串；不读取全局状态、不绑定事件。
 * 事件统一由 app.js 通过容器委托处理，保持视图层可测试、可替换。
 * ========================================================================== */
(function (global) {
  "use strict";

  var Charts = global.LincheCharts;

  function escapeHtml(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function escapeRegExp(value) {
    return String(value).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  /** 关键词高亮：先转义 HTML，再对每个空格分词做安全包裹 */
  function highlight(text, query) {
    var safe = escapeHtml(text);
    var tokens = String(query || "").trim().split(/\s+/).filter(Boolean);
    if (tokens.length === 0) return safe;
    tokens.sort(function (a, b) { return b.length - a.length; });
    tokens.forEach(function (token) {
      var pattern = escapeRegExp(escapeHtml(token));
      if (!pattern) return;
      safe = safe.replace(new RegExp("(" + pattern + ")", "gi"), "<mark>$1</mark>");
    });
    return safe;
  }

  var ICONS = {
    star: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3.6 2.6 5.3 5.8.8-4.2 4.1 1 5.8-5.2-2.7-5.2 2.7 1-5.8L3.6 9.7l5.8-.8Z"/></svg>',
    compare: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3.8" y="4.5" width="6.4" height="15" rx="1.2"/><rect x="13.8" y="4.5" width="6.4" height="15" rx="1.2"/><path d="M6.2 8h1.6M16.2 8h1.6"/></svg>',
    close: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18"/></svg>',
    arrowUpRight: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 17 17 7M9 7h8v8"/></svg>',
    arrowLeft: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 12H5M11 6l-6 6 6 6"/></svg>',
    warning: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.8 21 20H3L12 3.8Z"/><path d="M12 9.5v5M12 17.2v.4"/></svg>',
    checkCircle: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8.6"/><path d="m8.4 12 2.3 2.3 4.9-5"/></svg>',
    check: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12 5 5 9-10"/></svg>',
    search: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="10.8" cy="10.8" r="6.8"/><path d="m15.8 15.8 4.4 4.4"/></svg>',
    calendar: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="4" y="5.5" width="16" height="15" rx="2"/><path d="M8 3.5v4M16 3.5v4M4 10h16"/></svg>',
    copy: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8.5" y="8.5" width="11" height="12" rx="2"/><path d="M15.5 5.5h-9a2 2 0 0 0-2 2v9"/></svg>'
  };

  function icon(name) {
    return ICONS[name] || "";
  }

  function categoryButtons(categories, activeCategory) {
    return (categories || []).map(function (category) {
      var active = category.id === activeCategory;
      return '<button type="button" class="category-option" data-testid="category-option" data-category="' +
        escapeHtml(category.id) + '" aria-pressed="' + (active ? "true" : "false") + '"' +
        (active ? ' data-active="true"' : "") + ">" + escapeHtml(category.label) + "</button>";
    }).join("");
  }

  function sortOptions(options, activeId) {
    return (options || []).map(function (option) {
      return '<option value="' + escapeHtml(option.id) + '"' + (option.id === activeId ? " selected" : "") + ">" +
        escapeHtml(option.label) + "</option>";
    }).join("");
  }

  function projectCard(project, ctx) {
    var isFavorite = Boolean(ctx && ctx.isFavorite);
    var isCompared = Boolean(ctx && ctx.isCompared);
    var query = (ctx && ctx.query) || "";
    return (
      '<article class="project-card" data-testid="project-card" data-id="' + escapeHtml(project.id) + '">' +
        '<div class="card-top">' +
          '<span class="chip">' + escapeHtml(project.categoryLabel) + "</span>" +
          '<span class="card-date">' + escapeHtml(project.date) + "</span>" +
        "</div>" +
        '<h3><button class="title-link" type="button" data-testid="project-open" data-action="open-project" data-id="' +
          escapeHtml(project.id) + '">' + highlight(project.title, query) + "</button></h3>" +
        '<p class="card-summary">' + highlight(project.summary, query) + "</p>" +
        '<div class="card-meta">' +
          '<span class="depth-wrap">复杂度 <span class="depth-meter"><i style="width:' + Math.max(0, Math.min(100, Number(project.depthScore) || 0)) + '%"></i></span> ' +
            escapeHtml(project.depthScore) + "</span>" +
          '<span class="duration-hint">' + escapeHtml(project.durationHint) + "</span>" +
        "</div>" +
        '<ul class="tag-list">' + (project.tags || []).map(function (tag) { return "<li>" + escapeHtml(tag) + "</li>"; }).join("") + "</ul>" +
        '<div class="card-actions">' +
          '<button class="card-action favorite" type="button" data-testid="favorite-btn" data-action="toggle-favorite" data-id="' +
            escapeHtml(project.id) + '" aria-pressed="' + (isFavorite ? "true" : "false") + '"' +
            (isFavorite ? ' data-favorited="true"' : "") + ' aria-label="' + (isFavorite ? "取消收藏" : "收藏") + ' ' + escapeHtml(project.title) + '">' +
            icon("star") + "<span>" + (isFavorite ? "已收藏" : "收藏") + "</span></button>" +
          '<button class="card-action compare" type="button" data-testid="compare-toggle" data-action="toggle-compare" data-id="' +
            escapeHtml(project.id) + '" aria-pressed="' + (isCompared ? "true" : "false") + '"' +
            (isCompared ? ' data-compared="true"' : "") + ' aria-label="' + (isCompared ? "移出对比" : "加入对比") + ' ' + escapeHtml(project.title) + '">' +
            icon("compare") + "<span>" + (isCompared ? "已加入对比" : "加入对比") + "</span></button>" +
        "</div>" +
      "</article>"
    );
  }

  function articleCard(article, query) {
    return (
      '<article class="article-card" data-testid="article-card" data-id="' + escapeHtml(article.id) + '">' +
        '<div class="article-card-inner">' +
          '<div class="article-date-col">' +
            '<span class="article-date">' + escapeHtml(article.date) + "</span>" +
            '<span class="article-reading">' + escapeHtml(article.readingMinutes) + " 分钟</span>" +
          "</div>" +
          "<div>" +
            '<h3><button class="title-link" type="button" data-testid="article-open" data-action="open-article" data-id="' +
              escapeHtml(article.id) + '">' + highlight(article.title, query) + "</button></h3>" +
            '<p class="article-summary">' + highlight(article.summary, query) + "</p>" +
            '<div class="article-foot">' +
              '<span class="article-cat">' + escapeHtml(article.category) + "</span>" +
              '<span class="article-toc-count">' + escapeHtml(article.tocCount) + " 节目录</span>" +
              (article.tags || []).slice(0, 2).map(function (tag) { return '<span class="article-toc-count">#' + escapeHtml(tag) + "</span>"; }).join("") +
            "</div>" +
          "</div>" +
        "</div>" +
        '<span class="article-arrow" aria-hidden="true">' + icon("arrowUpRight") + "</span>" +
      "</article>"
    );
  }

  function sectionEmpty(message) {
    return '<div class="section-empty">' + escapeHtml(message) + "</div>";
  }

  function emptyState(options) {
    var query = (options && options.query) || "";
    var favoritesOnly = Boolean(options && options.favoritesOnly);
    var hasSearch = Boolean(query.trim());
    var title = favoritesOnly && !hasSearch ? "收藏夹里还是空的" : '没有找到与「' + escapeHtml(query || "当前条件") + '」匹配的内容';
    var desc = hasSearch
      ? "可以换一个更宽泛的词，或清空搜索与筛选回到全部内容。长文与项目会同时参与检索。"
      : "当前筛选条件下没有任何内容，试试恢复全部条件。";
    var suggestions = ["回归", "状态机", "离线", "竞态", "排版"];
    return (
      '<div class="empty-icon" aria-hidden="true">' + icon("search") + "</div>" +
      "<h3>" + title + "</h3>" +
      "<p>" + desc + "</p>" +
      '<div class="empty-actions">' +
        (hasSearch ? '<button class="primary-btn small" type="button" data-action="clear-search">清空搜索</button>' : "") +
        '<button class="ghost-btn" type="button" data-action="reset-filters">恢复全部内容</button>' +
      "</div>" +
      (hasSearch
        ? '<div class="suggestion-row"><span>试试这些关键词</span>' + suggestions.map(function (word) {
            return '<button class="suggestion-chip" type="button" data-suggest="' + escapeHtml(word) + '">' + escapeHtml(word) + "</button>";
          }).join("") + "</div>"
        : "")
    );
  }

  function modeOptions(modes, activeId) {
    return (modes || []).map(function (mode) {
      var active = mode.id === activeId;
      return (
        '<button class="mode-option" type="button" data-testid="est-type" data-mode-id="' + escapeHtml(mode.id) + '" aria-pressed="' +
        (active ? "true" : "false") + '"' + (active ? ' data-active="true"' : "") + ">" +
          '<span class="mode-title">' + escapeHtml(mode.label) + "</span>" +
          '<span class="mode-meta">' + escapeHtml(mode.baseWeeks) + " 周 · " + escapeHtml(mode.baseMinK) + "k–" + escapeHtml(mode.baseMaxK) + "k</span>" +
          '<span class="mode-desc">' + escapeHtml(mode.description) + "</span>" +
        "</button>"
      );
    }).join("");
  }

  function addonOptions(addons, selectedIds) {
    var selected = Array.isArray(selectedIds) ? selectedIds : [];
    return (addons || []).map(function (addon) {
      var active = selected.indexOf(addon.id) !== -1;
      return (
        '<button class="addon-option" type="button" data-testid="est-addon" data-addon-id="' + escapeHtml(addon.id) + '" aria-pressed="' +
        (active ? "true" : "false") + '"' + (active ? ' data-active="true"' : "") + ">" +
          '<span class="addon-check" aria-hidden="true">' + icon("check") + "</span>" +
          '<span class="addon-body"><span class="addon-title">' + escapeHtml(addon.label) + "</span>" +
          '<span class="addon-meta">+' + escapeHtml(addon.addWeeks) + " 周 · +" + escapeHtml(addon.addMinK) + "k–" + escapeHtml(addon.addMaxK) + "k</span></span>" +
        "</button>"
      );
    }).join("");
  }

  function scaleOptions(scales, activeId) {
    return (scales || []).map(function (scale) {
      return '<option value="' + escapeHtml(scale.id) + '"' + (scale.id === activeId ? " selected" : "") + ">" +
        escapeHtml(scale.label) + "</option>";
    }).join("");
  }

  function weekOptions(weeks, activeWeek) {
    return (weeks || []).filter(function (week) { return week.selectableAsStart; }).map(function (week) {
      return '<option value="' + escapeHtml(week.week) + '"' + (week.week === activeWeek ? " selected" : "") + ">" +
        escapeHtml(week.label) + "</option>";
    }).join("");
  }

  function shortWeekLabel(week) {
    var label = String(week.label || "").replace("第", "").replace("周", "");
    return label || week.week;
  }

  function weekNumber(week) {
    var match = String(week.week || "").match(/W(\d+)/);
    return match ? "W" + match[1] : week.week;
  }

  function weekStrip(weeks, startWeek, compact) {
    var list = compact ? (weeks || []).slice(0, 8) : (weeks || []);
    return list.map(function (week) {
      var classes = ["week-cell"];
      if (week.busy) classes.push("busy");
      if (week.week === startWeek) classes.push("current");
      var title = week.label + (week.busy ? " · 已约满：" + week.busyReason : " · 可约");
      return '<div class="' + classes.join(" ") + '" title="' + escapeHtml(title) + '" aria-label="' + escapeHtml(title) + '">' +
        "<strong>" + escapeHtml(weekNumber(week)) + "</strong><span>" + escapeHtml(shortWeekLabel(week)) + "</span></div>";
    }).join("");
  }

  function resultSkeleton() {
    return '<div class="skeleton-block"><span></span><span></span><span></span></div>';
  }

  function planResult(plan, options) {
    if (!plan) return resultSkeleton();
    var loading = Boolean(options && options.loading);
    var suggestion = options && options.suggestion;
    var hasConflict = Boolean(plan.conflict && plan.conflict.hasConflict);
    var addonText = plan.addonLabels && plan.addonLabels.length
      ? plan.addonLabels.join("、")
      : "无附加模块";
    var budgetText = escapeHtml(plan.budgetMinK) + '<span class="unit">k</span> – ' + escapeHtml(plan.budgetMaxK) + '<span class="unit">k</span>';
    return (
      '<div class="result-head">' +
        '<div><p class="eyebrow">测算结果</p>' +
          (loading ? '<div class="result-loading" style="margin-top:8px"><span class="spinner"></span>正在重新测算…</div>' : "") +
        "</div>" +
        '<span class="status-pill ' + (hasConflict ? "bad" : "ok") + '">' + (hasConflict ? "发现档期冲突" : "档期可约") + "</span>" +
      "</div>" +
      '<div class="result-metrics">' +
        '<div class="result-metric"><div class="result-value">' + escapeHtml(plan.totalWeeks) + '<span class="unit">周</span></div><div class="result-label">总交付周期</div></div>' +
        '<div class="result-metric"><div class="result-value">' + budgetText + '</div><div class="result-label">参考预算区间</div></div>' +
        '<div class="result-metric"><div class="result-value small-text">' + escapeHtml(plan.startWeekLabel) + " → " + escapeHtml(plan.endWeekLabel) + '</div><div class="result-label">启动与结束档期</div></div>' +
      "</div>" +
      '<p class="result-desc"><strong>' + escapeHtml(plan.modeLabel) + "</strong> · " + escapeHtml(plan.scaleLabel) +
        " · 附加：" + escapeHtml(addonText) + "</p>" +
      (hasConflict
        ? '<div class="conflict-callout">' +
            "<h4>" + icon("warning") + "档期冲突提醒</h4>" +
            "<p>" + escapeHtml(plan.conflict.message) + "</p>" +
            '<div class="conflict-actions">' +
              '<button class="resolve-btn" type="button" data-testid="est-resolve-conflict" data-action="resolve-conflict">' +
                "顺延到最近空闲档期" + (suggestion ? " · " + escapeHtml(suggestion.label) : "") + "</button>" +
              '<span class="resolve-hint">只调整启动周，其余配置保持不变</span>' +
            "</div>" +
          "</div>"
        : '<div class="ok-note">' + icon("checkCircle") + "所选档期与存量客户工作不冲突，可放心带入咨询单。</div>")
    );
  }

  function planMilestones(plan) {
    if (!plan) return '<div class="skeleton-block"><span></span><span></span></div>';
    var milestones = plan.milestones || [];
    return (
      '<div class="milestones-head"><h3>分阶段里程碑</h3><span>共 ' + escapeHtml(plan.totalWeeks) + " 周 · " + escapeHtml(milestones.length) + " 个阶段</span></div>" +
      '<div class="milestone-list">' +
        milestones.map(function (milestone, index) {
          return (
            '<div class="milestone">' +
              '<div class="milestone-dot" aria-hidden="true">' + (index + 1) + "</div>" +
              '<div class="milestone-body">' +
                '<div class="milestone-top"><span class="milestone-phase">' + escapeHtml(milestone.phase) + " · " +
                  (milestone.weeks > 1 ? escapeHtml(milestone.weeks) + " 周" : "1 周") + '</span>' +
                  '<span class="milestone-weeks">' + escapeHtml(milestone.weekRangeLabel) + "</span></div>" +
                '<div class="milestone-title">' + escapeHtml(milestone.title) + "</div>" +
                '<div class="milestone-deliverable">交付：' + escapeHtml(milestone.deliverable) + "</div>" +
              "</div>" +
            "</div>"
          );
        }).join("") +
      "</div>"
    );
  }

  function comparePanel(projects) {
    var list = projects || [];
    var axes = list.length ? (list[0].radarAxes || []) : [];
    var chart = Charts.radarChart(list);
    var legend = list.map(function (project, index) {
      return '<span class="legend-item"><i class="legend-swatch" style="background:' + Charts.seriesColor(index) + '"></i>' +
        escapeHtml(project.title) + "<small>复杂度 " + escapeHtml(project.depthScore) + "</small></span>";
    }).join("");
    var headCells = list.map(function (project) {
      return '<th scope="col">' + escapeHtml(project.title) + "</th>";
    }).join("");
    var axisRows = axes.map(function (axis) {
      return "<tr><th scope=\"row\">" + escapeHtml(axis) + "</th>" + list.map(function (project) {
        var score = project.metrics ? project.metrics[axis] : 0;
        return '<td class="score-cell">' + escapeHtml(score) + " / 100</td>";
      }).join("") + "</tr>";
    }).join("");
    return (
      '<div class="compare-modal" role="dialog" aria-modal="true" aria-labelledby="compare-modal-title" data-testid="compare-panel">' +
        '<div class="compare-modal-head">' +
          "<div><p class=\"eyebrow\">多方案横向评估</p><h2 id=\"compare-modal-title\">把差异摊开来看</h2></div>" +
          '<button class="modal-close" type="button" data-testid="compare-close" data-action="close-compare" aria-label="关闭对比面板">' + icon("close") + "</button>" +
        "</div>" +
        '<div class="compare-body">' +
          '<div class="compare-chart-block">' +
            '<div class="compare-block-head"><h3>量化能力维度</h3><p>四个维度均为 0–100 分，越靠外越强；具体分值见参数对照表。</p></div>' +
            '<div class="compare-chart-scroll">' + chart + "</div>" +
            '<div class="chart-legend">' + legend + "</div>" +
          "</div>" +
          '<div class="compare-table-block">' +
            "<h3>逐项参数对照</h3>" +
          '<div class="compare-table-scroll"><table class="compare-table"><thead><tr><th scope="col">对比维度</th>' + headCells + "</tr></thead><tbody>" +
            '<tr><th scope="row">业务方向</th>' + list.map(function (project) { return "<td>" + escapeHtml(project.categoryLabel) + "</td>"; }).join("") + "</tr>" +
            '<tr><th scope="row">工程复杂度</th>' + list.map(function (project) { return '<td class="score-cell">' + escapeHtml(project.depthScore) + " / 100</td>"; }).join("") + "</tr>" +
            '<tr><th scope="row">建议周期</th>' + list.map(function (project) { return "<td>" + escapeHtml(project.durationHint) + "</td>"; }).join("") + "</tr>" +
            axisRows +
            '<tr><th scope="row">核心交付</th>' + list.map(function (project) {
              return '<td class="deliverable-cell"><ul>' + (project.deliverables || []).slice(0, 3).map(function (item) {
                return "<li>" + escapeHtml(item) + "</li>";
              }).join("") + "</ul></td>";
            }).join("") + "</tr>" +
            '<tr><th scope="row">适用场景</th>' + list.map(function (project) { return "<td>" + escapeHtml(project.scenario) + "</td>"; }).join("") + "</tr>" +
          "</tbody></table></div>" +
          "</div>" +
        "</div>" +
      "</div>"
    );
  }

  function wrapTables(html) {
    return String(html || "")
      .replace(/<table>/g, '<div class="table-scroll"><table>')
      .replace(/<\/table>/g, "</table></div>");
  }

  function detailArticle(item) {
    var tocLinks = (item.toc || []).map(function (entry) {
      return '<a class="toc-link" href="#' + escapeHtml(entry.id) + '" data-toc-target="' + escapeHtml(entry.id) + '">' + escapeHtml(entry.title) + "</a>";
    }).join("");
    var tags = (item.tags || []).map(function (tag) { return '<span class="tag">#' + escapeHtml(tag) + "</span>"; }).join("");
    return (
      '<div class="reading-progress" id="reading-progress" aria-hidden="true"></div>' +
      '<div class="detail-topbar">' +
        '<button class="back-btn" type="button" data-testid="detail-back" data-action="detail-back">' + icon("arrowLeft") + "返回列表</button>" +
        '<span class="detail-type">实测手记 · ' + escapeHtml(item.category) + "</span>" +
      "</div>" +
      '<div class="detail-layout">' +
        '<aside class="article-toc" data-testid="article-toc" aria-label="本文目录">' +
          '<p class="toc-label">本文目录</p>' +
          '<nav class="toc-nav">' + tocLinks + "</nav>" +
          '<div class="toc-meta">阅读时长约 ' + escapeHtml(item.readingMinutes) + " 分钟<br>更新于 " + escapeHtml(item.date) + "</div>" +
        "</aside>" +
        '<article class="detail-article">' +
          '<header class="detail-header">' +
            '<p class="eyebrow">实测手记 / ' + escapeHtml(item.category) + "</p>" +
            '<h1 class="detail-title" data-testid="detail-title" tabindex="-1">' + escapeHtml(item.title) + "</h1>" +
            '<div class="detail-meta"><span>' + escapeHtml(item.date) + "</span><span>·</span><span>" + escapeHtml(item.readingMinutes) +
              " 分钟阅读</span><span>·</span>" + tags + "</div>" +
            '<p class="detail-summary">' + escapeHtml(item.summary) + "</p>" +
          "</header>" +
          '<div class="detail-body" data-testid="detail-body">' + wrapTables(item.bodyHtml) + "</div>" +
          '<footer class="detail-footer">' +
            '<button class="adjacent-btn" type="button" data-testid="article-prev" data-action="detail-prev" data-id="' + escapeHtml(item.prevArticle.id) + '">' +
              "<span>← 上一篇</span><strong>" + escapeHtml(item.prevArticle.title) + "</strong></button>" +
            '<button class="adjacent-btn next" type="button" data-testid="article-next" data-action="detail-next" data-id="' + escapeHtml(item.nextArticle.id) + '">' +
              "<span>下一篇 →</span><strong>" + escapeHtml(item.nextArticle.title) + "</strong></button>" +
          "</footer>" +
        "</article>" +
      "</div>"
    );
  }

  function detailProject(item) {
    var facts = (
      '<div class="project-facts">' +
        '<div class="project-fact"><span>业务方向</span><strong>' + escapeHtml(item.categoryLabel) + "</strong></div>" +
        '<div class="project-fact"><span>工程复杂度</span><strong>' + escapeHtml(item.depthScore) + " / 100</strong></div>" +
        '<div class="project-fact"><span>建议周期</span><strong>' + escapeHtml(item.durationHint) + "</strong></div>" +
      "</div>"
    );
    var paragraphs = (item.detailParagraphs || []).map(function (paragraph) { return "<p>" + escapeHtml(paragraph) + "</p>"; }).join("");
    var deliverables = (item.deliverables || []).map(function (deliverable) { return "<li>" + escapeHtml(deliverable) + "</li>"; }).join("");
    return (
      '<div class="detail-topbar">' +
        '<button class="back-btn" type="button" data-testid="detail-back" data-action="detail-back">' + icon("arrowLeft") + "返回列表</button>" +
        '<span class="detail-type">代表项目 · ' + escapeHtml(item.categoryLabel) + "</span>" +
      "</div>" +
      '<div class="detail-article project-detail">' +
        '<header class="detail-header">' +
          '<p class="eyebrow">代表项目 / ' + escapeHtml(item.categoryLabel) + "</p>" +
          '<h1 class="detail-title" data-testid="detail-title" tabindex="-1">' + escapeHtml(item.title) + "</h1>" +
          '<div class="detail-meta"><span>' + escapeHtml(item.date) + "</span><span>·</span><span>" + escapeHtml(item.durationHint) + "</span>" +
            (item.tags || []).map(function (tag) { return '<span class="tag">#' + escapeHtml(tag) + "</span>"; }).join("") + "</div>" +
          '<p class="detail-summary">' + escapeHtml(item.summary) + "</p>" +
        "</header>" +
        '<div class="detail-body" data-testid="detail-body">' +
          paragraphs +
          facts +
          '<h2>核心交付物</h2><ul class="deliverable-list">' + deliverables + "</ul>" +
          '<div class="architecture-note"><h3>架构说明</h3><p>' + escapeHtml(item.architectureNotes) + "</p></div>" +
          '<div class="architecture-note"><h3>适用场景</h3><p>' + escapeHtml(item.scenario) + "</p></div>" +
        "</div>" +
      "</div>"
    );
  }

  function detailSkeleton(type) {
    return (
      '<div class="detail-topbar"><span class="detail-type">正在载入' + (type === "article" ? "实测手记" : "项目档案") + "…</span></div>" +
      '<div class="detail-loading"><div class="skeleton-block"><span></span><span></span><span style="width:92%"></span><span></span><span style="width:76%"></span></div></div>'
    );
  }

  function detailError(message) {
    return (
      '<div class="detail-topbar"><button class="back-btn" type="button" data-testid="detail-back" data-action="detail-back">' + icon("arrowLeft") + "返回列表</button></div>" +
      '<div class="detail-error"><h2>这一页暂时打不开</h2><p style="margin-top:10px;color:var(--muted);font-size:13px">' + escapeHtml(message) + "</p>" +
      '<button class="primary-btn" style="margin-top:22px" type="button" data-action="retry-detail">重新载入</button></div>'
    );
  }

  function receiptHtml(receipt) {
    return (
      '<div class="receipt-head">' +
        '<span class="receipt-check" aria-hidden="true">✓</span>' +
        '<div><p class="eyebrow">咨询单已受理</p><h3>收到，我会在一个工作日内回复你</h3></div>' +
      "</div>" +
      '<p class="receipt-id-row">回执单号<strong data-receipt-id>' + escapeHtml(receipt.inquiryId) + "</strong></p>" +
      '<pre class="receipt-summary" id="receipt-summary-text">' + escapeHtml(receipt.formattedSummary) + "</pre>" +
      '<div class="receipt-actions">' +
        '<button class="copy-btn" type="button" data-testid="contact-copy" data-action="copy-receipt">' + icon("copy") + "复制回执摘要</button>" +
        '<button class="text-btn" type="button" data-action="new-inquiry">再写一单</button>' +
      "</div>"
    );
  }

  global.LincheUI = {
    escapeHtml: escapeHtml,
    highlight: highlight,
    icon: icon,
    categoryButtons: categoryButtons,
    sortOptions: sortOptions,
    projectCard: projectCard,
    articleCard: articleCard,
    sectionEmpty: sectionEmpty,
    emptyState: emptyState,
    modeOptions: modeOptions,
    addonOptions: addonOptions,
    scaleOptions: scaleOptions,
    weekOptions: weekOptions,
    weekStrip: weekStrip,
    resultSkeleton: resultSkeleton,
    planResult: planResult,
    planMilestones: planMilestones,
    comparePanel: comparePanel,
    detailArticle: detailArticle,
    detailProject: detailProject,
    detailSkeleton: detailSkeleton,
    detailError: detailError,
    receiptHtml: receiptHtml
  };
})(window);

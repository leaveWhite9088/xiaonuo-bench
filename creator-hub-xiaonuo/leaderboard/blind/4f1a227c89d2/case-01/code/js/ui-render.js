/* =====================================================================
   ui-render.js —— 视图渲染层
   职责：把 store 中的状态「渲染」成 DOM，不持有业务状态、不发请求。
   原则：
     1. 渲染是整块替换，但「请求在途」时不先清空旧内容，
        而是给容器打 data-pending 标记做弱化过渡，避免整块闪空；
     2. 所有用户可见文本均经 esc() 转义，模板字符串只用于内部可信数据；
     3. 长文正文按块级元素补齐横向滚动容器，窄屏不撑破视口。
   ===================================================================== */
(function (global) {
  'use strict';

  var Linche = global.Linche || (global.Linche = {});
  var Store = Linche.Store;

  function $(id) { return document.getElementById(id); }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function projectById(id) {
    var list = Store.state.catalog.projects || [];
    for (var i = 0; i < list.length; i++) if (list[i].id === id) return list[i];
    return Store.state.projectIndex[id] || null;
  }

  function allProjects() {
    var boot = Store.state.bootstrap;
    var out = [];
    if (!boot) return out;
    return out;
  }

  /* ------------------------------------------------------------------ */
  /* 首屏                                                                */
  /* ------------------------------------------------------------------ */
  function renderHero() {
    var boot = Store.state.bootstrap;
    if (!boot) return;
    var p = boot.profile;
    $('heroKicker').textContent = p.title + ' · ' + String(p.location).split('（')[0];
    $('heroTitle').textContent = p.tagline;
    $('heroLede').textContent = p.bio;
    $('heroMetrics').innerHTML = (p.metrics || []).map(function (m) {
      return '<dl class="hero-metric"><dt>' + esc(m.label) + '</dt><dd>' + esc(m.value) + '</dd></dl>';
    }).join('');
    $('demoNotice').innerHTML =
      '<strong>' + esc(p.demoNotice) + '</strong>' +
      ' 收件邮箱 <code>' + esc(p.contactEmail) + '</code>（' + esc(p.contactEmailNote) + '）';
    $('footerLine').textContent = p.studio + ' · ' + p.location;
    $('contactEmailText').textContent = p.contactEmail;
    $('contactEmailNote').textContent = p.contactEmailNote;
    $('contactLocation').textContent = p.location;
    $('sideDemoNote').textContent = p.demoNotice;
  }

  /* ------------------------------------------------------------------ */
  /* 检索条件                                                            */
  /* ------------------------------------------------------------------ */
  function renderFilters() {
    var boot = Store.state.bootstrap;
    if (!boot) return;
    var s = Store.state;

    $('categoryFilter').innerHTML = (boot.categories || []).map(function (c) {
      var active = s.filters.category === c.id;
      return '<button type="button" data-testid="category-option" data-category="' + esc(c.id) + '"' +
        ' aria-pressed="' + (active ? 'true' : 'false') + '">' + esc(c.label) + '</button>';
    }).join('');

    var sort = $('sortControl');
    if (sort.options.length !== (boot.sortOptions || []).length) {
      sort.innerHTML = (boot.sortOptions || []).map(function (o) {
        return '<option value="' + esc(o.id) + '">' + esc(o.label) + '</option>';
      }).join('');
    }
    sort.value = s.filters.sortBy;

    $('favoriteFilter').setAttribute('aria-pressed', s.filters.favoritesOnly ? 'true' : 'false');
  }

  /* ------------------------------------------------------------------ */
  /* 目录列表                                                            */
  /* ------------------------------------------------------------------ */
  function projectCard(p) {
    var s = Store.state;
    var fav = s.favorites.indexOf(p.id) !== -1;
    var cmp = s.compare.indexOf(p.id) !== -1;
    return '' +
      '<article class="card project-card" data-testid="project-card" data-id="' + esc(p.id) + '">' +
        '<div class="card-head">' +
          '<span class="chip">' + esc(p.categoryLabel) + '</span>' +
          '<span class="card-meta">' + esc(p.date) + ' · ' + esc(p.durationHint) + '</span>' +
        '</div>' +
        '<h3 class="card-title"><button type="button" class="link-btn" data-testid="project-open" data-id="' +
          esc(p.id) + '">' + esc(p.title) + '</button></h3>' +
        '<p class="card-summary">' + esc(p.summary) + '</p>' +
        '<div class="tag-row">' + (p.tags || []).map(function (t) {
          return '<span class="tag">' + esc(t) + '</span>';
        }).join('') + '</div>' +
        '<div class="card-foot">' +
          '<span class="depth"><b>' + esc(p.depthScore) + '</b>工程复杂度</span>' +
          '<div class="card-actions">' +
            '<button type="button" class="mini-btn" data-testid="favorite-btn" data-id="' + esc(p.id) + '"' +
              ' aria-pressed="' + (fav ? 'true' : 'false') + '">' + (fav ? '已收藏' : '收藏') + '</button>' +
            '<button type="button" class="mini-btn" data-testid="compare-toggle" data-id="' + esc(p.id) + '"' +
              ' aria-pressed="' + (cmp ? 'true' : 'false') + '">' + (cmp ? '已加入对比' : '加入对比') + '</button>' +
          '</div>' +
        '</div>' +
      '</article>';
  }

  function articleCard(a) {
    return '' +
      '<article class="card article-card" data-testid="article-card" data-id="' + esc(a.id) + '">' +
        '<div class="card-head">' +
          '<span class="chip plain">' + esc(a.category) + '</span>' +
          '<span class="card-meta">' + esc(a.date) + ' · 约 ' + esc(a.readingMinutes) + ' 分钟 · ' +
            esc(a.tocCount) + ' 个小节</span>' +
        '</div>' +
        '<h3 class="card-title"><button type="button" class="link-btn" data-testid="article-open" data-id="' +
          esc(a.id) + '">' + esc(a.title) + '</button></h3>' +
        '<p class="card-summary">' + esc(a.summary) + '</p>' +
        '<div class="tag-row">' + (a.tags || []).map(function (t) {
          return '<span class="tag">' + esc(t) + '</span>';
        }).join('') + '</div>' +
      '</article>';
  }

  var SUGGESTIONS = ['回归门禁', '异步竞态', '智能体', '离线工具', '语义漂移', '快照回放'];

  function renderCatalog() {
    var s = Store.state;
    var projects = s.catalog.projects || [];
    var articles = s.catalog.articles || [];

    $('projectList').innerHTML = projects.map(projectCard).join('');
    $('articleList').innerHTML = articles.map(articleCard).join('');
    $('projectCount').textContent = projects.length ? '（' + projects.length + ' 份）' : '';
    $('articleCount').textContent = articles.length ? '（' + articles.length + ' 篇）' : '';

    var pending = s.catalog.pending;
    $('projectList').classList.toggle('list-pending', pending);
    $('articleList').classList.toggle('list-pending', pending);

    var line = '';
    if (pending) line += '<span class="pending-dot"></span><span>检索中…</span>';
    line += '<span>共 ' + projects.length + ' 份项目 · ' + articles.length + ' 篇手记</span>';
    if (s.filters.query) line += '<span>· 关键词「' + esc(s.filters.query) + '」</span>';
    if (s.filters.favoritesOnly) line += '<span>· 只看已收藏</span>';
    $('resultLine').innerHTML = line;

    var empty = !pending && projects.length === 0 && articles.length === 0;
    var emptyEl = $('emptyState');
    emptyEl.hidden = !empty;
    /* 无结果时收起两个列表标题，避免留下两段空标题与大片空白 */
    var blocks = document.querySelectorAll('#catalog .list-block');
    for (var bi = 0; bi < blocks.length; bi++) blocks[bi].hidden = empty;
    if (empty) {
      var cond = [];
      if (s.filters.query) cond.push('关键词「' + s.filters.query + '」');
      if (s.filters.category !== 'all') {
        var cat = (Store.state.bootstrap.categories || []).filter(function (c) { return c.id === s.filters.category; })[0];
        cond.push('方向「' + (cat ? cat.label : s.filters.category) + '」');
      }
      if (s.filters.favoritesOnly) cond.push('「只看已收藏」');
      $('emptyDesc').textContent = cond.length
        ? '当前筛选条件：' + cond.join(' + ') + '。放宽条件或直接清空，就能重新看到全部内容。'
        : '当前没有可展示的内容，清空条件即可回到完整目录。';
      $('suggestRow').innerHTML = SUGGESTIONS.map(function (w) {
        return '<button type="button" class="suggest-chip" data-suggest="' + esc(w) + '">' + esc(w) + '</button>';
      }).join('');
    }
  }

  /* ------------------------------------------------------------------ */
  /* 对比篮状态栏                                                        */
  /* ------------------------------------------------------------------ */
  function renderCompareBar() {
    var s = Store.state;
    var bar = $('compareBar');
    var ids = s.compare;
    document.body.classList.toggle('has-compare', ids.length > 0);

    if (!ids.length) {
      bar.hidden = true;
      bar.innerHTML = '';
      return;
    }
    bar.hidden = false;
    var items = ids.map(function (id) {
      var p = projectById(id);
      var title = p ? p.title : id;
      return '<span class="cmp-chip" data-id="' + esc(id) + '"><span>' + esc(title) + '</span>' +
        '<button type="button" data-remove="' + esc(id) + '" aria-label="移除 ' + esc(title) + '">×</button></span>';
    }).join('');
    bar.innerHTML =
      '<div class="shell compare-bar-inner">' +
        '<div class="cmp-left">' +
          '<span class="cmp-count">已选 ' + ids.length + ' / 3</span>' +
          '<div class="cmp-chips">' + items + '</div>' +
        '</div>' +
        '<div class="cmp-right">' +
          '<button type="button" class="ghost-btn cmp-btn" id="cmpClear" data-testid="compare-clear">清空</button>' +
          '<button type="button" class="btn primary cmp-btn" id="cmpOpen" data-testid="compare-open">打开对比</button>' +
        '</div>' +
      '</div>';
  }

  /* ------------------------------------------------------------------ */
  /* 横向对比面板                                                        */
  /* ------------------------------------------------------------------ */
  function renderComparePanel() {
    var s = Store.state;
    var body = $('compareBody');
    var projects = s.compare.map(projectById).filter(Boolean);

    if (!projects.length) {
      body.innerHTML = '<p class="cmp-empty">对比篮是空的，先在项目卡片上点「加入对比」。</p>';
      return;
    }

    var chart = '<figure class="chart-figure">' +
      '<figcaption class="chart-cap"><b>四维能力对比</b><span>满分为 100，数值越高表示该维度能力越强</span></figcaption>' +
      '<svg class="chart-svg" data-testid="compare-chart" xmlns="htt<REDACTED_PATH>"></svg>' +
      '<ul class="chart-legend">' + projects.map(function (p, i) {
        return '<li><i class="legend-swatch" style="background:' + Linche.Chart.SERIES[i % 3] + '"></i>' + esc(p.title) + '</li>';
      }).join('') + '</ul>' +
      '</figure>';

    var axes = projects[0].metricList || [];
    var rows = axes.map(function (m) {
      return '<tr><th scope="row">' + esc(m.axis) + '</th>' + projects.map(function (p) {
        var hit = (p.metricList || []).filter(function (x) { return x.axis === m.axis; })[0];
        return '<td>' + esc(hit ? hit.score : '—') + '</td>';
      }).join('') + '</tr>';
    }).join('');

    var staticRows = [
      ['业务方向', function (p) { return p.categoryLabel; }],
      ['更新时间', function (p) { return p.date; }],
      ['接入周期', function (p) { return p.durationHint; }],
      ['工程复杂度', function (p) { return String(p.depthScore); }],
      ['适用场景', function (p) { return p.scenario; }],
      ['交付物', function (p) { return (p.deliverables || []).join('；'); }]
    ].map(function (row) {
      return '<tr><th scope="row">' + esc(row[0]) + '</th>' + projects.map(function (p) {
        return '<td>' + esc(row[1](p)) + '</td>';
      }).join('') + '</tr>';
    }).join('');

    var table =
      '<div class="cmp-table-wrap"><table class="cmp-table">' +
        '<caption class="cmp-empty" style="text-align:left;padding:0 0 8px;">并排对照表</caption>' +
        '<thead><tr><th scope="col">对比项</th>' + projects.map(function (p) {
          return '<th scope="col">' + esc(p.title) + '</th>';
        }).join('') + '</tr></thead>' +
        '<tbody>' + rows + staticRows + '</tbody>' +
      '</table></div>';

    body.innerHTML = chart + table;

    var svg = body.querySelector('[data-testid="compare-chart"]');
    if (svg) Linche.Chart.renderRadar(svg, projects);
  }

  /* ------------------------------------------------------------------ */
  /* 排期与预算测算                                                      */
  /* ------------------------------------------------------------------ */
  function renderPlanControls() {
    var boot = Store.state.bootstrap;
    if (!boot) return;
    var s = Store.state;
    var cat = boot.plannerCatalog;

    $('modeGroup').innerHTML = (cat.modes || []).map(function (m) {
      var active = s.plan.modeId === m.id;
      return '<button type="button" class="opt-btn" data-testid="est-type" data-mode="' + esc(m.id) + '"' +
        ' aria-pressed="' + (active ? 'true' : 'false') + '">' +
        '<span class="opt-name">' + esc(m.label) + ' · ' + esc(m.baseWeeks) + ' 周起</span>' +
        '<span class="opt-desc">' + esc(m.description) + '</span></button>';
    }).join('');
    $('modeHint').textContent = '基础周期由合作模式决定，其余模块在此基础上叠加。';

    $('addonGroup').innerHTML = (cat.addons || []).map(function (a) {
      var active = s.plan.addonIds.indexOf(a.id) !== -1;
      return '<button type="button" class="opt-chip" data-testid="est-addon" data-addon="' + esc(a.id) + '"' +
        ' aria-pressed="' + (active ? 'true' : 'false') + '">' + esc(a.label) + '（+' + esc(a.addWeeks) + ' 周）</button>';
    }).join('');

    var scale = $('scaleSelect');
    if (scale.options.length !== (cat.scales || []).length) {
      scale.innerHTML = (cat.scales || []).map(function (sc) {
        return '<option value="' + esc(sc.id) + '">' + esc(sc.label) + '</option>';
      }).join('');
    }
    scale.value = s.plan.scaleId;

    var weeks = (cat.calendarWeeks || []).filter(function (w) { return w.selectableAsStart; });
    $('weekPicker').innerHTML = weeks.map(function (w) {
      var active = s.plan.startWeek === w.week;
      return '<button type="button" class="week-btn" data-week="' + esc(w.week) + '"' +
        ' aria-pressed="' + (active ? 'true' : 'false') + '">' +
        '<b>' + esc(w.label) + '</b><small>' + esc(w.week) + (w.busy ? ' · 忙碌' : '') + '</small></button>';
    }).join('');
  }

  function renderPlanResult() {
    var s = Store.state;
    var res = s.planResult;
    var body = $('resultBody');
    $('planPending').hidden = !s.planPending;

    if (!res) {
      body.innerHTML = '<p class="result-note">正在准备测算配置…</p>';
      return;
    }
    var conflict = res.conflict && res.conflict.hasConflict;
    var cells = [
      ['总交付周期', res.totalWeeks + '<small>周</small>'],
      ['参考预算区间', res.budgetMinK + '–' + res.budgetMaxK + '<small>k</small>'],
      ['启动周', '<span style="font-size:16px">' + esc(res.startWeekLabel) + '</span>'],
      ['交付结束', '<span style="font-size:16px">' + esc(res.endWeekLabel) + '</span>']
    ].map(function (c) {
      return '<div class="result-cell"><div class="result-key">' + esc(c[0]) + '</div>' +
        '<div class="result-val">' + c[1] + '</div></div>';
    }).join('');

    var status = conflict
      ? '<span class="status-line bad">档期冲突，需调整后提交</span>'
      : '<span class="status-line">档期可行，无忙碌周冲突</span>';

    var note = '合作模式：' + esc(res.modeLabel) + '；业务规模：' + esc(res.scaleLabel) +
      '；附加模块：' + (res.addonLabels && res.addonLabels.length ? esc(res.addonLabels.join('、')) : '未叠加') + '。';

    body.innerHTML = '<div class="result-grid">' + cells + '</div>' + status + '<p class="result-note">' + note + '</p>';
  }

  function renderCalendar() {
    var boot = Store.state.bootstrap;
    if (!boot) return;
    var s = Store.state;
    var weeks = boot.plannerCatalog.calendarWeeks || [];
    var res = s.planResult;
    var span = [];
    if (res) {
      var startIdx = -1;
      for (var i = 0; i < weeks.length; i++) if (weeks[i].week === res.startWeek) startIdx = i;
      for (var j = startIdx; j >= 0 && j < startIdx + res.totalWeeks && j < weeks.length; j++) span.push(weeks[j].week);
    }
    $('calendarTrack').innerHTML = weeks.map(function (w) {
      var inSpan = span.indexOf(w.week) !== -1;
      return '<div class="cal-week" data-week="' + esc(w.week) + '" data-busy="' + (w.busy ? 'true' : 'false') +
        '" data-span="' + (inSpan ? 'true' : 'false') + '" title="' + esc(w.busy ? w.busyReason : '当前可排期') + '">' +
        '<b>' + esc(w.label) + '</b>' + esc(w.week) +
        '<span class="cal-state">' + (w.busy ? '已被占用' : (w.selectableAsStart ? '可作为启动周' : '可作为后续周')) + '</span>' +
        '</div>';
    }).join('');
    $('calendarSub').textContent = '共 14 周档期，前 8 周可作为启动周';
  }

  function renderConflict() {
    var res = Store.state.planResult;
    var panel = $('conflictPanel');
    if (!res || !res.conflict || !res.conflict.hasConflict) {
      panel.hidden = true;
      return;
    }
    panel.hidden = false;
    $('conflictMessage').textContent = res.conflict.message;
    $('conflictList').innerHTML = (res.conflict.busyWeeks || []).map(function (b) {
      return '<li><b>' + esc(b.label) + '</b>（' + esc(b.week) + '）：' + esc(b.reason) + '</li>';
    }).join('');
  }

  function renderMilestones() {
    var res = Store.state.planResult;
    var list = $('estMilestones');
    if (!res || !res.milestones || !res.milestones.length) {
      list.innerHTML = '<li class="result-note">暂无里程碑数据。</li>';
      return;
    }
    list.innerHTML = res.milestones.map(function (m) {
      return '<li class="milestone">' +
        '<div class="ms-phase">' + esc(m.phase) + '<br>' + esc(m.weeks) + ' 周</div>' +
        '<div><div class="ms-title">' + esc(m.title) + '</div>' +
        '<div class="ms-meta">' + esc(m.weekRangeLabel) + ' · ' + esc(m.deliverable) + '</div></div>' +
        '</li>';
    }).join('');
  }

  function renderPlan() {
    renderPlanControls();
    renderPlanResult();
    renderCalendar();
    renderConflict();
    renderMilestones();
  }

  /* ------------------------------------------------------------------ */
  /* 合作咨询表单                                                        */
  /* ------------------------------------------------------------------ */
  function renderContactSide() {
    var s = Store.state;
    var titles = s.compare.map(function (id) {
      var p = projectById(id);
      return p ? p.title : id;
    });
    $('sideCompare').textContent = titles.length ? titles.join(' / ') : '尚未选择';

    var res = s.planResult;
    $('sidePlan').textContent = res
      ? (res.modeLabel + ' · ' + res.startWeekLabel + '启动 · ' + res.totalWeeks + ' 周 · ' +
         res.budgetMinK + 'k–' + res.budgetMaxK + 'k')
      : '尚未测算';

    var conflictEl = $('sideConflict');
    if (res && res.conflict && res.conflict.hasConflict) {
      conflictEl.textContent = '存在忙碌周冲突';
      conflictEl.style.color = 'var(--danger)';
    } else {
      conflictEl.textContent = '无';
      conflictEl.style.color = '';
    }
  }

  function renderApplied() {
    var s = Store.state;
    var card = $('appliedCard');
    var meta = s.contact.appliedMeta;
    if (!meta) {
      card.hidden = true;
      card.innerHTML = '';
      return;
    }
    card.hidden = false;
    $('appliedBody').innerHTML =
      '<div>合作模式：' + esc(meta.modeLabel) + '</div>' +
      '<div>启动周次：' + esc(meta.startWeekLabel) + ' · 共 ' + esc(meta.totalWeeks) + ' 周 · ' +
        esc(meta.budgetMinK) + 'k–' + esc(meta.budgetMaxK) + 'k</div>' +
      '<div>参考对比项目：' + (meta.projectTitles && meta.projectTitles.length
        ? esc(meta.projectTitles.join('、')) : '（未选择）') + '</div>';
  }

  function renderReceipt() {
    var r = Store.state.receipt;
    var box = $('contactReceipt');
    if (!r) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    $('receiptId').textContent = r.inquiryId;
    $('receiptSummary').textContent = r.formattedSummary;
    $('receiptTime').textContent = '接收时间 ' + (r.receivedAt || '');
  }

  function renderSubmitState() {
    var st = Store.state.submit;
    var btn = $('submitBtn');
    var errBox = $('contactError');
    btn.disabled = !!st.busy;
    btn.setAttribute('data-busy', st.busy ? 'true' : 'false');
    btn.textContent = st.busy ? '提交中…' : '提交合作咨询';

    if (st.error) {
      errBox.hidden = false;
      errBox.setAttribute('data-kind', st.retryable ? 'warn' : 'bad');
      var html = '<div>' + esc(st.error) + '</div>';
      if (st.retryable) {
        html += '<div style="margin-top:8px;">姓名、邮箱与留言均已原样保留，可直接重试：</div>' +
          '<button type="button" class="btn" style="margin-top:8px;" data-testid="contact-retry">重试提交</button>';
      }
      errBox.innerHTML = html;
    } else {
      errBox.hidden = true;
      errBox.textContent = '';
    }
  }

  /* ------------------------------------------------------------------ */
  /* 详情视图                                                            */
  /* ------------------------------------------------------------------ */
  function renderToc(item) {
    var toc = $('articleToc');
    if (!item || !item.toc || !item.toc.length) {
      toc.hidden = true;
      toc.innerHTML = '';
      return;
    }
    toc.hidden = false;
    toc.innerHTML = '<p class="toc-title">本文目录</p><ul class="toc-list">' + item.toc.map(function (t) {
      return '<li><a href="#" data-toc="' + esc(t.id) + '">' + esc(t.title) + '</a></li>';
    }).join('') + '</ul>';
  }

  function wrapTables(root) {
    var tables = root.querySelectorAll('table');
    for (var i = 0; i < tables.length; i++) {
      var t = tables[i];
      if (t.parentNode && t.parentNode.classList.contains('table-scroll')) continue;
      var wrap = document.createElement('div');
      wrap.className = 'table-scroll';
      t.parentNode.insertBefore(wrap, t);
      wrap.appendChild(t);
    }
  }

  function renderDetail() {
    var d = Store.state.detail;
    var body = $('detailBody');
    var pager = $('detailPager');
    var grid = document.querySelector('.detail-grid');
    if (grid) grid.classList.toggle('is-single', d.type === 'project');

    if (!d.item) {
      body.innerHTML = '<p class="result-note">' + (d.pending ? '正在加载正文…' : '') + '</p>';
      return;
    }
    var item = d.item;

    if (d.type === 'article') {
      $('detailCrumb').textContent = '实测手记 / ' + item.category;
      $('detailMeta').innerHTML =
        '<span class="chip plain">' + esc(item.category) + '</span>' +
        '<span>' + esc(item.date) + '</span><span>约 ' + esc(item.readingMinutes) + ' 分钟</span>' +
        '<span>' + (item.toc || []).length + ' 个小节</span>';
      $('detailTitle').textContent = item.title;
      $('detailSummary').hidden = false;
      $('detailSummary').textContent = item.summary;
      body.innerHTML = item.bodyHtml;
      wrapTables(body);
      renderToc(item);
      pager.hidden = false;
      $('articlePrev').textContent = '← 上一篇：' + (item.prevArticle ? item.prevArticle.title : '无');
      $('articleNext').textContent = '下一篇：' + (item.nextArticle ? item.nextArticle.title : '无') + ' →';
      $('articlePrev').dataset.id = item.prevArticle ? item.prevArticle.id : '';
      $('articleNext').dataset.id = item.nextArticle ? item.nextArticle.id : '';
      $('detailSideCard').hidden = true;
    } else {
      var p = item;
      $('detailCrumb').textContent = '代表项目 / ' + p.categoryLabel;
      $('detailMeta').innerHTML =
        '<span class="chip">' + esc(p.categoryLabel) + '</span>' +
        '<span>' + esc(p.date) + '</span><span>' + esc(p.durationHint) + '</span>';
      $('detailTitle').textContent = p.title;
      $('detailSummary').hidden = false;
      $('detailSummary').textContent = p.summary;
      var facts = [
        ['工程复杂度', String(p.depthScore)],
        ['接入周期', p.durationHint],
        ['业务方向', p.categoryLabel],
        ['更新时间', p.date]
      ].map(function (f) {
        return '<dl class="fact"><dt>' + esc(f[0]) + '</dt><dd>' + esc(f[1]) + '</dd></dl>';
      }).join('');
      body.innerHTML =
        '<div class="detail-facts">' + facts + '</div>' +
        '<h2>适合什么团队</h2><p>' + esc(p.scenario) + '</p>' +
        '<h2>交付内容</h2><ul class="deliver-list">' + (p.deliverables || []).map(function (d2) {
          return '<li>' + esc(d2) + '</li>';
        }).join('') + '</ul>' +
        '<h2>方案说明</h2>' + (p.detailParagraphs || []).map(function (t) {
          return '<p>' + esc(t) + '</p>';
        }).join('') +
        '<h2>架构要点</h2><p>' + esc(p.architectureNotes) + '</p>' +
        '<figure class="chart-figure"><figcaption class="chart-cap"><b>四维能力画像</b>' +
        '<span>满分为 100</span></figcaption>' +
        '<svg class="chart-svg" data-testid="detail-chart" xmlns="htt<REDACTED_PATH>"></svg></figure>';
      var svg = body.querySelector('[data-testid="detail-chart"]');
      if (svg && Linche.Chart.renderRadar) {
        Linche.Chart.renderRadar(svg, [{
          title: p.title,
          metricList: p.metricList
        }]);
      }
      renderToc(null);
      pager.hidden = true;
    }
  }

  function renderDetailError() {
    var d = Store.state.detail;
    var box = $('detailError');
    if (!d.error) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    $('detailErrorText').textContent = d.error;
  }

  /* ------------------------------------------------------------------ */
  function renderHistoryButtons() {
    var hs = Store.historyState();
    var undo = $('undoBtn');
    var redo = $('redoBtn');
    undo.disabled = !hs.canUndo;
    redo.disabled = !hs.canRedo;
    undo.title = hs.canUndo ? '撤销：' + hs.undoLabel + '（Ctrl+Z）' : '暂无可撤销的操作';
    redo.title = hs.canRedo ? '重做：' + hs.redoLabel + '（Ctrl+Shift+Z）' : '暂无可重做的操作';
  }

  function renderTheme() {
    var dark = document.documentElement.getAttribute('data-theme') === 'dark';
    $('themeText').textContent = dark ? '浅色' : '深色';
    $('themeToggle').setAttribute('aria-pressed', dark ? 'true' : 'false');
    $('themeToggle').setAttribute('aria-label', dark ? '切换到浅色主题' : '切换到深色主题');
  }

  Linche.Render = {
    esc: esc,
    $: $,
    renderHero: renderHero,
    renderFilters: renderFilters,
    renderCatalog: renderCatalog,
    renderCompareBar: renderCompareBar,
    renderComparePanel: renderComparePanel,
    renderPlanControls: renderPlanControls,
    renderPlanResult: renderPlanResult,
    renderPlan: renderPlan,
    renderContactSide: renderContactSide,
    renderApplied: renderApplied,
    renderReceipt: renderReceipt,
    renderSubmitState: renderSubmitState,
    renderDetail: renderDetail,
    renderDetailError: renderDetailError,
    renderHistoryButtons: renderHistoryButtons,
    renderTheme: renderTheme,
    projectById: projectById
  };
})(window);

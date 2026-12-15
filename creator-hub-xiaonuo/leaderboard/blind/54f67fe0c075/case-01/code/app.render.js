/*!
 * 林澈顾问工作台 · 渲染层（app.render.js）
 * 职责：把 App.state 映射成 DOM——首屏、检索列表、对比面板与原生 <svg> 图表、详情阅读、测算台、咨询单。
 * 约定：只读状态、不直接调用后端接口；局部同步（按钮状态、选择器）优先于整块重建，保留键盘焦点。
 */
(function (global) {
  'use strict';

  var App = global.LincheApp;
  var S = App.state, R = App.render;
  var $ = App.$, $$ = App.$$, el = App.el, svgEl = App.svgEl, icon = App.icon, clamp = App.clamp;

  function setText(sel, text) { var node = $(sel); if (node) node.textContent = text; }
  function shortWeek(week) { return String(week).replace(/^\d{4}-/, ''); }

  /* ================= 首屏 ================= */
  R.renderHero = function () {
    var boot = S.boot;
    if (!boot) return;
    var p = boot.profile;
    setText('[data-hero="name"]', p.name);
    setText('[data-hero="title"]', p.title);
    setText('[data-hero="tagline"]', p.tagline);
    setText('[data-hero="bio"]', p.bio);
    setText('[data-hero="studio"]', p.studio);
    setText('[data-hero="location"]', p.location);
    setText('[data-testid="demo-notice"]', p.demoNotice);
    setText('[data-hero="email"]', p.contactEmail);
    setText('[data-hero="email-note"]', p.contactEmailNote);
    var box = $('[data-hero="metrics"]');
    box.textContent = '';
    (p.metrics || []).forEach(function (m) {
      box.appendChild(el('div', { class: 'metric' }, [el('dt', { text: m.label }), el('dd', { text: m.value })]));
    });
    var cal = $('[data-hero="calendar"]');
    cal.textContent = '';
    var weeks = boot.plannerCatalog.calendarWeeks;
    weeks.forEach(function (w) {
      cal.appendChild(el('span', {
        class: 'mini-week' + (w.busy ? ' is-busy' : ''),
        title: w.label + '（' + w.week + '）' + (w.busy ? ' 已约满：' + w.busyReason : ' 空闲')
      }, [shortWeek(w.week)]));
    });
    var free = weeks.filter(function (w) { return !w.busy; }).length;
    var startable = weeks.filter(function (w) { return w.selectableAsStart; }).length;
    setText('[data-hero="calendar-note"]', '近期 ' + weeks.length + ' 周中 ' + free + ' 周空闲；前 ' + startable + ' 周可作为启动周。');
    document.title = p.name + ' · 应用研究与工程顾问工作台';
  };

  R.renderBootError = function () {
    setText('[data-hero="tagline"]', '初始化失败：' + S.bootError + '（请确认同目录 mock_backend.js 未被改动）');
  };

  /* ================= 检索与筛选 ================= */
  R.renderFilterControls = function () {
    var box = $('[data-testid="category-filter"]');
    box.textContent = '';
    (S.boot.categories || []).forEach(function (c) {
      box.appendChild(el('button', {
        type: 'button', class: 'chip', 'data-testid': 'category-option', 'data-category': c.id,
        'aria-pressed': 'false', 'data-active': 'false', text: c.label
      }));
    });
    var sel = $('[data-testid="sort-control"]');
    sel.textContent = '';
    (S.boot.sortOptions || []).forEach(function (o) {
      sel.appendChild(el('option', { value: o.id, text: o.label }));
    });
    R.syncFilterControls();
    R.syncFavoritesCount();
    R.syncSearchField();
  };

  R.syncFilterControls = function () {
    $$('[data-testid="category-option"]').forEach(function (btn) {
      var on = btn.getAttribute('data-category') === S.query.category;
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      btn.setAttribute('data-active', on ? 'true' : 'false');
    });
    var fav = $('[data-testid="favorite-filter"]');
    fav.setAttribute('aria-pressed', S.query.favoritesOnly ? 'true' : 'false');
    fav.setAttribute('data-active', S.query.favoritesOnly ? 'true' : 'false');
    var sel = $('[data-testid="sort-control"]');
    if (sel.value !== S.query.sortBy) sel.value = S.query.sortBy;
  };

  R.syncFavoritesCount = function () {
    var span = $('[data-testid="favorite-filter"] span');
    if (span) span.textContent = '只看已收藏' + (S.favorites.length ? '（' + S.favorites.length + '）' : '');
  };

  R.syncSearchField = function () {
    var input = $('[data-testid="search-input"]');
    if (input && input.value !== S.query.text) input.value = S.query.text;
    var clear = $('[data-action="clear-search"]');
    if (clear) clear.hidden = !S.query.text;
  };

  R.setCatalogBusy = function (on) {
    ['[data-testid="project-list"]', '[data-testid="article-list"]'].forEach(function (sel) {
      var node = $(sel);
      if (node) node.setAttribute('aria-busy', on ? 'true' : 'false');
    });
    var status = $('[data-catalog="status"]');
    if (status) status.setAttribute('data-busy', on ? 'true' : 'false');
  };

  /* ================= 卡片 ================= */
  function favButton(id) {
    return el('button', {
      type: 'button', class: 'icon-btn', 'data-testid': 'favorite-btn', 'data-id': id,
      'aria-pressed': 'false', 'data-favorited': 'false', title: '收藏该项目'
    }, [icon('i-star'), el('span', { class: 'btn-text', text: '收藏' })]);
  }

  function cmpButton(id) {
    return el('button', {
      type: 'button', class: 'icon-btn', 'data-testid': 'compare-toggle', 'data-id': id,
      'aria-pressed': 'false', 'data-compared': 'false', title: '加入对比篮'
    }, [icon('i-layers'), el('span', { class: 'btn-text', text: '加入对比' })]);
  }

  function projectCard(p) {
    return el('article', {
      class: 'card project-card', 'data-testid': 'project-card', 'data-id': p.id, 'data-category': p.category
    }, [
      el('div', { class: 'card-top' }, [
        el('span', { class: 'chip chip-cat', text: p.categoryLabel }),
        el('span', { class: 'card-meta', text: p.date + ' · 复杂度 ' + p.depthScore })
      ]),
      el('h3', { class: 'card-title' }, [
        el('button', { type: 'button', class: 'title-link', 'data-testid': 'project-open', 'data-id': p.id, text: p.title })
      ]),
      el('p', { class: 'card-summary', text: p.summary }),
      el('ul', { class: 'tag-row' }, (p.tags || []).map(function (t) { return el('li', { class: 'tag', text: t }); })),
      el('div', { class: 'card-foot' }, [
        el('span', { class: 'card-hint', text: p.durationHint }),
        el('div', { class: 'card-actions' }, [favButton(p.id), cmpButton(p.id)])
      ])
    ]);
  }

  function articleCard(a) {
    return el('article', { class: 'card article-card', 'data-testid': 'article-card', 'data-id': a.id }, [
      el('div', { class: 'card-top' }, [
        el('span', { class: 'chip chip-ghost', text: a.category }),
        el('span', { class: 'card-meta', text: a.date + ' · 约 ' + a.readingMinutes + ' 分钟 · ' + a.tocCount + ' 节' })
      ]),
      el('h3', { class: 'card-title' }, [
        el('button', { type: 'button', class: 'title-link', 'data-testid': 'article-open', 'data-id': a.id, text: a.title })
      ]),
      el('p', { class: 'card-summary', text: a.summary }),
      el('ul', { class: 'tag-row' }, (a.tags || []).map(function (t) { return el('li', { class: 'tag', text: t }); }))
    ]);
  }

  /** 收藏/对比按钮的局部同步：不重建卡片，保留点击后的键盘焦点。 */
  R.syncCardButtons = function () {
    $$('[data-testid="favorite-btn"]').forEach(function (btn) {
      var on = S.favorites.indexOf(btn.getAttribute('data-id')) !== -1;
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      btn.setAttribute('data-favorited', on ? 'true' : 'false');
      btn.classList.toggle('is-on', on);
      btn.title = on ? '取消收藏' : '收藏该项目';
      var text = $('.btn-text', btn);
      if (text) text.textContent = on ? '已收藏' : '收藏';
    });
    $$('[data-testid="compare-toggle"]').forEach(function (btn) {
      var on = S.compare.indexOf(btn.getAttribute('data-id')) !== -1;
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      btn.setAttribute('data-compared', on ? 'true' : 'false');
      btn.classList.toggle('is-on', on);
      btn.title = on ? '移出对比篮' : '加入对比篮';
      var text = $('.btn-text', btn);
      if (text) text.textContent = on ? '已加入对比' : '加入对比';
    });
  };

  function renderEmptyState(show) {
    var box = $('[data-testid="empty-state"]');
    box.hidden = !show;
    if (!show) return;
    var q = S.query.text.trim();
    box.textContent = '';
    box.appendChild(el('div', { class: 'empty-icon' }, [icon('i-search')]));
    box.appendChild(el('h3', { class: 'empty-title', text: q ? '没有找到与「' + q + '」匹配的内容' : '当前筛选条件下没有可展示的内容' }));
    box.appendChild(el('p', { class: 'empty-desc', text: '换个说法、减少关键词，或者直接点下面的建议词重新检索；也可以一键清空全部筛选条件。' }));
    var suggest = el('div', { class: 'empty-suggest' }, [el('span', { class: 'empty-label', text: '试试这些词：' })]);
    S.ui.vocab.slice(0, 6).forEach(function (term) {
      suggest.appendChild(el('button', { type: 'button', class: 'chip', 'data-suggest': term, text: term }));
    });
    box.appendChild(suggest);
    box.appendChild(el('button', { type: 'button', class: 'btn btn-primary', 'data-action': 'reset-filters', text: '清空检索与筛选条件' }));
  }

  R.renderCatalog = function () {
    var c = S.catalog;
    R.setCatalogBusy(false);
    var pbox = $('[data-testid="project-list"]'), abox = $('[data-testid="article-list"]');
    pbox.textContent = '';
    abox.textContent = '';
    c.projects.forEach(function (p) { pbox.appendChild(projectCard(p)); });
    c.articles.forEach(function (a) { abox.appendChild(articleCard(a)); });
    pbox.parentNode.hidden = !c.projects.length;
    abox.parentNode.hidden = !c.articles.length;
    setText('[data-count="projects"]', c.projects.length + ' 份');
    setText('[data-count="articles"]', c.articles.length + ' 篇');
    var q = S.query.text.trim();
    var status = $('[data-catalog="status"]');
    if (c.error) status.textContent = '检索出错：' + c.error;
    else {
      status.textContent = (q ? '检索「' + q + '」：' : '当前展示：') + c.projects.length + ' 个项目 · ' + c.articles.length + ' 篇手记' +
        (S.query.favoritesOnly ? '（仅看已收藏）' : '');
    }
    renderEmptyState(!c.error && !c.projects.length && !c.articles.length);
    R.syncCardButtons();
  };

  /* ================= 对比篮与对比面板 ================= */
  R.renderCompareBar = function () {
    var bar = $('[data-testid="compare-bar"]');
    var n = S.compare.length;
    bar.hidden = n === 0;
    document.body.classList.toggle('has-compare-bar', n > 0);
    if (!n) return;
    setText('[data-compare="count"]', n + ' / ' + App.MAX_COMPARE);
    var chips = $('[data-compare="chips"]');
    chips.textContent = '';
    S.compare.forEach(function (id) {
      var title = App.titleOf(id);
      chips.appendChild(el('span', { class: 'cmp-chip' }, [
        el('span', { class: 'cmp-chip-text', text: title }),
        el('button', { type: 'button', class: 'cmp-chip-x', 'data-remove-compare': id, 'aria-label': '从对比篮移除 ' + title }, [icon('i-close')])
      ]));
    });
  };

  R.syncCompare = function () {
    R.syncCardButtons();
    R.renderCompareBar();
    R.renderComparePanel();
  };

  function setInert(on) {
    ['main', '.site-header', '[data-testid="compare-bar"]'].forEach(function (sel) {
      var node = $(sel);
      if (!node) return;
      if (on) node.setAttribute('inert', ''); else node.removeAttribute('inert');
    });
  }

  R.renderComparePanel = function () {
    var panel = $('[data-testid="compare-panel"]');
    var open = S.ui.compareOpen && S.compare.length > 0;
    panel.hidden = !open;
    document.body.classList.toggle('is-modal', open);
    setInert(open);
    if (!open) return;
    var items = S.compare.map(function (id) { return S.ui.projectIndex[id]; }).filter(Boolean);
    if (!items.length) return;
    var axes = items[0].radarAxes || Object.keys(items[0].metrics || {});
    setText('[data-compare="sub"]', items.length + ' 份方案 · ' + axes.length + ' 个能力维度（0～100 分）');
    var legend = $('[data-compare="legend"]');
    legend.textContent = '';
    items.forEach(function (it, i) {
      legend.appendChild(el('span', { class: 'cmp-legend-item' }, [
        el('span', { class: 'cmp-swatch s' + (i + 1) }),
        el('span', { text: it.title })
      ]));
    });
    var box = $('[data-compare="chart"]');
    box.textContent = '';
    box.appendChild(buildChart(items, axes, box.clientWidth));
    buildCompareTable(items, axes);
  };

  R.focusComparePanel = function () {
    var btn = $('[data-testid="compare-close"]');
    if (btn) btn.focus({ preventScroll: true });
  };

  R.restoreCompareFocus = function () {
    var trigger = S.ui.compareTrigger;
    S.ui.compareTrigger = null;
    if (trigger && document.body.contains(trigger) && typeof trigger.focus === 'function') {
      trigger.focus({ preventScroll: true });
      return;
    }
    var open = $('[data-testid="compare-open"]');
    if (open) open.focus({ preventScroll: true });
  };

  /** 原生 <svg> 分组条形图：按容器实际宽度以真实像素排版，文字不缩放、不重叠。 */
  function buildChart(items, axes, width) {
    var W = Math.max(280, Math.round(width || 620));
    var fs = W < 460 ? 12 : 13;
    var maxChars = axes.reduce(function (m, a) { return Math.max(m, String(a).length); }, 2);
    var labelW = clamp(maxChars * fs + 14, 84, 132);
    var trackW = Math.max(80, W - labelW - 40);
    var barH = W < 460 ? 12 : 14;
    var gap = 6;
    var rowPad = 18;
    var rowH = items.length * (barH + gap) - gap + rowPad;
    var top = 8;
    var H = top + axes.length * rowH + 20;
    var svg = svgEl('svg', {
      'data-testid': 'compare-chart', viewBox: '0 0 ' + W + ' ' + H, width: W, height: H,
      role: 'img', 'aria-label': items.length + ' 份方案在 ' + axes.length + ' 个能力维度上的得分对比（0～100 分）'
    });
    [0, 50, 100].forEach(function (v) {
      var x = labelW + trackW * v / 100;
      svg.appendChild(svgEl('line', { x1: x, x2: x, y1: top - 4, y2: H - 18, class: 'chart-grid' }));
      svg.appendChild(svgEl('text', {
        x: x, y: H - 4, 'text-anchor': v === 0 ? 'start' : (v === 100 ? 'end' : 'middle'),
        class: 'chart-tick', 'font-size': 10.5
      }, [String(v)]));
    });
    axes.forEach(function (axis, ai) {
      var y0 = top + ai * rowH;
      var scores = items.map(function (it) { return clamp(Number(it.metrics && it.metrics[axis]) || 0, 0, 100); });
      var best = Math.max.apply(null, scores);
      svg.appendChild(svgEl('text', {
        x: 0, y: y0 + (rowH - rowPad) / 2 + fs * 0.36, class: 'chart-axis', 'font-size': fs
      }, [String(axis)]));
      scores.forEach(function (score, ii) {
        var y = y0 + ii * (barH + gap);
        svg.appendChild(svgEl('rect', { x: labelW, y: y, width: trackW, height: barH, rx: 3, class: 'chart-track' }));
        svg.appendChild(svgEl('rect', {
          x: labelW, y: y, width: Math.max(2, trackW * score / 100), height: barH, rx: 3, class: 'chart-bar s' + (ii + 1)
        }));
        svg.appendChild(svgEl('text', {
          x: labelW + trackW * score / 100 + 6, y: y + barH / 2 + fs * 0.36,
          class: 'chart-val' + (items.length > 1 && score === best ? ' is-best' : ''), 'font-size': fs - 0.5
        }, [String(score)]));
      });
    });
    return svg;
  }

  function buildCompareTable(items, axes) {
    var table = $('[data-compare="table"]');
    table.textContent = '';
    var headRow = el('tr', null, [el('th', { scope: 'col', text: '对比维度' })]);
    items.forEach(function (it, i) {
      headRow.appendChild(el('th', { scope: 'col' }, [
        el('div', { class: 'col-head' }, [
          el('span', { class: 'cmp-swatch s' + (i + 1) }),
          el('span', { class: 'col-title', text: it.title }),
          el('button', { type: 'button', class: 'col-remove', 'data-remove-compare': it.id, text: '移出对比' })
        ])
      ]));
    });
    table.appendChild(el('thead', null, [headRow]));
    var tbody = el('tbody');

    function row(label, get, opts) {
      opts = opts || {};
      var raws = items.map(get);
      var best = null;
      if (opts.numeric && items.length > 1) {
        best = Math.max.apply(null, raws.map(function (v) { return Number(v) || 0; }));
      }
      var tr = el('tr', null, [el('th', { scope: 'row', text: label })]);
      raws.forEach(function (raw, i) {
        var isBest = best !== null && Number(raw) === best;
        var td = el('td', { class: isBest ? 'is-best' : null });
        var content = opts.render ? opts.render(raw, items[i]) : String(raw);
        if (typeof content === 'string') td.textContent = content; else td.appendChild(content);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    }

    row('业务方向', function (it) { return it.categoryLabel; });
    row('最近更新', function (it) { return it.date; });
    row('工程复杂度', function (it) { return it.depthScore; }, {
      numeric: true,
      render: function (v) { return v + ' 分'; }
    });
    row('建议周期', function (it) { return it.durationHint; });
    row('适用场景', function (it) { return it.scenario; });
    row('交付物', function (it) { return it.deliverables; }, {
      render: function (list) {
        return el('ul', null, (list || []).map(function (d) { return el('li', { text: d }); }));
      }
    });
    row('能力维度得分', function (it) { return it.metrics; }, {
      render: function (metrics) {
        var ul = el('ul');
        axes.forEach(function (axis) {
          var score = Number(metrics && metrics[axis]) || 0;
          var top = Math.max.apply(null, items.map(function (x) { return Number(x.metrics && x.metrics[axis]) || 0; }));
          ul.appendChild(el('li', { class: 'metric-line' + (items.length > 1 && score === top ? ' is-best' : '') }, [
            el('span', { text: axis }),
            el('span', { text: String(score) })
          ]));
        });
        return ul;
      }
    });
    row('标签', function (it) { return it.tags; }, {
      render: function (tags) {
        return el('ul', { class: 'tag-row' }, (tags || []).map(function (t) { return el('li', { class: 'tag', text: t }); }));
      }
    });
    table.appendChild(tbody);
  }

  /* ================= 详情阅读 ================= */
  var ALLOWED_TAGS = {
    H2: 1, H3: 1, H4: 1, P: 1, UL: 1, OL: 1, LI: 1, BLOCKQUOTE: 1, PRE: 1, CODE: 1, TABLE: 1, THEAD: 1,
    TBODY: 1, TR: 1, TH: 1, TD: 1, STRONG: 1, EM: 1, A: 1, BR: 1, HR: 1, SPAN: 1, DL: 1, DT: 1, DD: 1
  };
  var ALLOWED_ATTRS = { id: 1, class: 1, title: 1, colspan: 1, rowspan: 1, scope: 1, href: 1, lang: 1 };

  /** 正文来自本地模拟服务；仍按白名单清洗标签与属性，并给宽表格套上横向滚动容器。 */
  function setTrustedHtml(container, html) {
    var doc = new DOMParser().parseFromString('<div>' + String(html || '') + '</div>', 'text/html');
    var root = doc.body.firstChild;
    $$('*', root).forEach(function (node) {
      if (!ALLOWED_TAGS[node.tagName]) {
        var parent = node.parentNode;
        while (node.firstChild) parent.insertBefore(node.firstChild, node);
        parent.removeChild(node);
        return;
      }
      Array.prototype.slice.call(node.attributes).forEach(function (attr) {
        var name = attr.name.toLowerCase();
        if (!ALLOWED_ATTRS[name] || (name === 'href' && /^\s*(javascript|data|vbscript):/i.test(attr.value))) {
          node.removeAttribute(attr.name);
        }
      });
    });
    container.textContent = '';
    var imported = document.importNode(root, true);
    while (imported.firstChild) container.appendChild(imported.firstChild);
    $$('table', container).forEach(function (table) {
      var wrap = el('div', { class: 'table-scroll', tabindex: '0', role: 'region', 'aria-label': '数据表格，可横向滚动' });
      table.parentNode.insertBefore(wrap, table);
      wrap.appendChild(table);
    });
  }

  function projectToc() {
    return [
      { id: 'sec-scenario', title: '适用场景与背景' },
      { id: 'sec-deliverables', title: '交付物清单' },
      { id: 'sec-arch', title: '架构与实现要点' },
      { id: 'sec-metrics', title: '能力维度自评' }
    ];
  }

  function buildProjectBody(body, item) {
    body.textContent = '';
    body.appendChild(el('h2', { id: 'sec-scenario', text: '适用场景与背景' }));
    body.appendChild(el('p', { text: item.scenario }));
    (item.detailParagraphs || []).forEach(function (t) { body.appendChild(el('p', { text: t })); });
    body.appendChild(el('h2', { id: 'sec-deliverables', text: '交付物清单' }));
    body.appendChild(el('ul', null, (item.deliverables || []).map(function (d) { return el('li', { text: d }); })));
    body.appendChild(el('h2', { id: 'sec-arch', text: '架构与实现要点' }));
    body.appendChild(el('p', { text: item.architectureNotes }));
    body.appendChild(el('h2', { id: 'sec-metrics', text: '能力维度自评' }));
    var box = el('div', { class: 'detail-chart' });
    body.appendChild(box);
    box.appendChild(buildChart([item], item.radarAxes || Object.keys(item.metrics || {}), box.clientWidth));
  }

  function renderToc(toc) {
    var box = $('[data-testid="article-toc"]');
    box.textContent = '';
    box.appendChild(el('p', { class: 'toc-title', text: '本节目录' }));
    var list = el('ol', { class: 'toc-list' });
    (toc || []).forEach(function (t) {
      list.appendChild(el('li', { class: 'toc-item' }, [
        el('a', { class: 'toc-link', href: '#' + t.id, 'data-toc': t.id, text: t.title })
      ]));
    });
    box.appendChild(list);
  }

  R.showDetailView = function () {
    document.body.classList.add('is-detail');
    $('[data-testid="hero-section"]').hidden = true;
    $('#projects').hidden = true;
    $('[data-testid="detail-view"]').hidden = false;
    global.scrollTo(0, 0);
  };

  R.showListView = function () {
    document.body.classList.remove('is-detail');
    $('[data-testid="detail-view"]').hidden = true;
    $('[data-testid="hero-section"]').hidden = false;
    $('#projects').hidden = false;
    global.scrollTo(0, S.ui.listScrollY || 0);
    var trigger = S.ui.detailTrigger;
    S.ui.detailTrigger = null;
    if (trigger && document.body.contains(trigger) && typeof trigger.focus === 'function') {
      trigger.focus({ preventScroll: true });
    }
  };

  R.renderDetailLoading = function () {
    var view = $('[data-testid="detail-view"]');
    if (S.detail.item) { view.setAttribute('data-loading', 'true'); return; }
    view.removeAttribute('data-loading');
    setText('[data-testid="detail-title"]', '正在载入…');
    setText('[data-detail="kicker"]', '');
    setText('[data-detail="summary"]', '');
    $('[data-detail="actions"]').textContent = '';
    var body = $('[data-testid="detail-body"]');
    body.textContent = '';
    body.appendChild(el('div', { class: 'skeleton' }, [el('i'), el('i'), el('i'), el('i')]));
    $('[data-testid="article-toc"]').textContent = '';
    $('[data-detail="nav"]').hidden = true;
  };

  R.renderDetail = function () {
    var d = S.detail, item = d.item;
    if (!item) return;
    var view = $('[data-testid="detail-view"]');
    view.removeAttribute('data-loading');
    view.setAttribute('data-type', d.type);
    setText('[data-testid="detail-title"]', item.title);
    setText('[data-detail="summary"]', item.summary || '');
    setText('[data-detail="kicker"]', d.type === 'article'
      ? '实测手记 · ' + item.category + ' · ' + item.date + ' · 约 ' + item.readingMinutes + ' 分钟'
      : '代表项目 · ' + item.categoryLabel + ' · ' + item.date + ' · 复杂度 ' + item.depthScore);
    var actions = $('[data-detail="actions"]');
    actions.textContent = '';
    if (d.type === 'project') {
      actions.appendChild(favButton(item.id));
      actions.appendChild(cmpButton(item.id));
    }
    var body = $('[data-testid="detail-body"]');
    if (d.type === 'article') setTrustedHtml(body, item.bodyHtml);
    else buildProjectBody(body, item);
    renderToc(d.type === 'article' ? item.toc : projectToc());
    var nav = $('[data-detail="nav"]');
    var isArticle = d.type === 'article' && item.prevArticle && item.nextArticle;
    nav.hidden = !isArticle;
    if (isArticle) {
      $('[data-testid="article-prev"]').setAttribute('data-id', item.prevArticle.id);
      $('[data-testid="article-next"]').setAttribute('data-id', item.nextArticle.id);
      setText('[data-nav="prev"]', '上一篇：' + item.prevArticle.title);
      setText('[data-nav="next"]', '下一篇：' + item.nextArticle.title);
    }
    R.syncCardButtons();
    R.updateReadingState();
    var title = $('[data-testid="detail-title"]');
    if (title) title.focus({ preventScroll: true });
  };

  R.renderDetailError = function () {
    var body = $('[data-testid="detail-body"]');
    setText('[data-testid="detail-title"]', '暂时无法打开该内容');
    setText('[data-detail="summary"]', '');
    $('[data-detail="actions"]').textContent = '';
    $('[data-detail="nav"]').hidden = true;
    body.textContent = '';
    body.appendChild(el('div', { class: 'empty-state' }, [
      el('h3', { class: 'empty-title', text: S.detail.error || '内容加载失败' }),
      el('p', { class: 'empty-desc', text: '可以返回列表重新选择，或者重试一次。' }),
      el('button', { type: 'button', class: 'btn btn-primary', 'data-action': 'retry-detail', text: '重试加载' })
    ]));
  };

  /** 阅读进度 + 目录高亮：仅在滚动/渲染时计算，不常驻 rAF。 */
  R.updateReadingState = function () {
    var view = $('[data-testid="detail-view"]');
    if (!view || view.hidden) return;
    var body = $('[data-testid="detail-body"]');
    if (!body) return;
    var vh = global.innerHeight || document.documentElement.clientHeight || 1;
    var y = global.scrollY || global.pageYOffset || 0;
    var rect = body.getBoundingClientRect();
    var top = rect.top + y;
    var end = top + rect.height - vh;
    var progress = end > top ? clamp((y - top) / (end - top), 0, 1) : (y >= top ? 1 : 0);
    var pct = Math.round(progress * 100);
    var fill = $('[data-reading="fill"]');
    if (fill) fill.style.width = pct + '%';
    setText('[data-reading="text"]', '阅读进度 ' + pct + '%');
    view.setAttribute('data-progress', String(pct));
    var heads = $$('h2[id], h3[id]', body);
    var active = '';
    heads.forEach(function (h) { if (h.getBoundingClientRect().top <= 150) active = h.id; });
    if (!active && heads.length) active = heads[0].id;
    $$('[data-toc]', view).forEach(function (link) {
      var on = link.getAttribute('data-toc') === active;
      link.classList.toggle('is-active', on);
      if (on) link.setAttribute('aria-current', 'true'); else link.removeAttribute('aria-current');
    });
  };

  /* ================= 测算台 ================= */
  R.renderEstimatorControls = function () {
    var cat = App.catalog();
    var modes = $('[data-est="modes"]');
    modes.textContent = '';
    cat.modes.forEach(function (m) {
      modes.appendChild(el('button', {
        type: 'button', class: 'opt-card', 'data-testid': 'est-type', 'data-mode': m.id,
        'aria-pressed': 'false', 'data-active': 'false'
      }, [
        el('span', { class: 'opt-title', text: m.label }),
        el('span', { class: 'opt-meta', text: '基础 ' + m.baseWeeks + ' 周 · ' + m.baseMinK + 'k–' + m.baseMaxK + 'k' }),
        el('span', { class: 'opt-desc', text: m.description })
      ]));
    });
    var addons = $('[data-est="addons"]');
    addons.textContent = '';
    cat.addons.forEach(function (a) {
      var base = '+' + a.addWeeks + ' 周 · ' + a.addMinK + 'k–' + a.addMaxK + 'k';
      addons.appendChild(el('button', {
        type: 'button', class: 'opt-toggle', 'data-testid': 'est-addon', 'data-addon': a.id,
        'aria-pressed': 'false', 'data-active': 'false', 'data-base': base
      }, [
        el('span', { class: 'opt-title', text: a.label }),
        el('span', { class: 'opt-check', text: base })
      ]));
    });
    var scale = $('[data-testid="est-scale"]');
    scale.textContent = '';
    cat.scales.forEach(function (s) { scale.appendChild(el('option', { value: s.id, text: s.label })); });
    var week = $('[data-testid="est-start-week"]');
    week.textContent = '';
    cat.calendarWeeks.filter(function (w) { return w.selectableAsStart; }).forEach(function (w) {
      week.appendChild(el('option', { value: w.week, text: w.label }));
    });
    R.syncEstimatorControls();
  };

  R.syncEstimatorControls = function () {
    var p = S.plan;
    if (!p) return;
    $$('[data-testid="est-type"]').forEach(function (btn) {
      var on = btn.getAttribute('data-mode') === p.modeId;
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      btn.setAttribute('data-active', on ? 'true' : 'false');
    });
    $$('[data-testid="est-addon"]').forEach(function (btn) {
      var on = p.addonIds.indexOf(btn.getAttribute('data-addon')) !== -1;
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      btn.setAttribute('data-active', on ? 'true' : 'false');
      var check = $('.opt-check', btn);
      if (check) check.textContent = (on ? '已选 · ' : '') + btn.getAttribute('data-base');
    });
    var scale = $('[data-testid="est-scale"]');
    if (scale && scale.value !== p.scaleId) scale.value = p.scaleId;
    var week = $('[data-testid="est-start-week"]');
    if (week && week.value !== p.startWeek) week.value = p.startWeek;
  };

  R.setPlanBusy = function (on) {
    var box = $('[data-testid="est-result"]');
    if (box) box.setAttribute('data-loading', on ? 'true' : 'false');
  };

  function stat(label, value, note) {
    return el('dl', { class: 'res-stat' }, [
      el('dt', { text: label }),
      el('dd', null, [value, el('span', { class: 'res-note', text: note })])
    ]);
  }

  function budgetBar(r) {
    var max = 140;
    var left = clamp(r.budgetMinK / max * 100, 0, 100);
    var width = clamp((r.budgetMaxK - r.budgetMinK) / max * 100, 1.5, 100 - left);
    return el('div', { class: 'budget-bar' }, [
      el('div', {
        class: 'budget-track', role: 'img',
        'aria-label': '参考预算区间 ' + r.budgetMinK + 'k 至 ' + r.budgetMaxK + 'k'
      }, [el('span', { class: 'budget-fill', style: 'left:' + left.toFixed(1) + '%;width:' + width.toFixed(1) + '%' })]),
      el('div', { class: 'budget-scale' }, [el('span', { text: '0' }), el('span', { text: '70k' }), el('span', { text: '140k+' })])
    ]);
  }

  function renderConflict(r) {
    var slot = $('[data-est="conflict"]');
    slot.textContent = '';
    var c = r.conflict;
    var box = el('div', {
      class: 'conflict-box' + (c.hasConflict ? '' : ' is-ok'), 'data-testid': 'est-conflict',
      role: 'status', 'data-conflict': c.hasConflict ? 'true' : 'false'
    }, [
      el('div', { class: 'conflict-head' }, [
        el('span', { class: 'badge ' + (c.hasConflict ? 'badge-warn' : 'badge-ok'), text: c.hasConflict ? '档期冲突' : '档期可行' }),
        el('strong', { text: c.hasConflict ? '本方案撞上 ' + c.busyWeeks.length + ' 个已约满周次' : '所选周次全部空闲' })
      ])
    ]);
    if (c.hasConflict) {
      box.appendChild(el('p', { class: 'conflict-msg', text: c.message }));
      var list = el('ul', { class: 'busy-list' });
      c.busyWeeks.forEach(function (b) { list.appendChild(el('li', { text: b.label + '（' + b.week + '）：' + b.reason })); });
      box.appendChild(list);
      var actions = el('div', { class: 'conflict-actions' });
      var target = App.findFeasibleStart(r.totalWeeks, r.startWeek);
      if (target && target.week !== r.startWeek) {
        var verb = target.index < App.weekIndex(r.startWeek) ? '提前至' : '顺延至';
        actions.appendChild(el('button', {
          type: 'button', class: 'btn btn-warn btn-sm', 'data-testid': 'est-resolve-conflict',
          text: verb + ' ' + target.label + '（连续 ' + r.totalWeeks + ' 周空闲）'
        }));
        actions.appendChild(el('span', { class: 'apply-note', text: '也可以在下方日历里直接点选其他空闲周。' }));
      } else {
        actions.appendChild(el('span', { class: 'apply-note', text: '近期窗口内没有连续 ' + r.totalWeeks + ' 周的空闲档期，建议缩短周期或拆分阶段。' }));
      }
      box.appendChild(actions);
    } else {
      box.appendChild(el('p', { class: 'conflict-msg', text: '从 ' + r.startWeekLabel + ' 起连续 ' + r.totalWeeks + ' 周均可排期，可直接带入咨询单。' }));
    }
    slot.appendChild(box);
  }

  function renderMilestones(r) {
    var list = $('[data-testid="est-milestones"]');
    list.textContent = '';
    r.milestones.forEach(function (m) {
      list.appendChild(el('li', { class: 'ms-item' }, [
        el('span', { class: 'ms-phase', text: m.phase }),
        el('p', { class: 'ms-title', text: m.title }),
        el('p', { class: 'ms-meta', text: m.weekRangeLabel + ' · ' + m.weeks + ' 周' }),
        el('p', { class: 'ms-deliver', text: '交付：' + m.deliverable })
      ]));
    });
  }

  function renderCalendar(r) {
    var box = $('[data-est="calendar"]');
    box.textContent = '';
    var weeks = App.catalog().calendarWeeks;
    var startIdx = App.weekIndex(r.startWeek);
    weeks.forEach(function (w, i) {
      var inSpan = startIdx >= 0 && i >= startIdx && i < startIdx + r.totalWeeks;
      var conflict = inSpan && w.busy;
      var tip = w.label + '（' + w.week + '）' + (w.busy ? ' 已约满：' + w.busyReason : ' 空闲') +
        (inSpan ? ' · 本方案占用' : '') + (conflict ? ' · 冲突' : '');
      var props = {
        class: 'cal-cell' + (w.busy ? ' is-busy' : ' is-free') + (inSpan ? ' in-span' : '') +
          (conflict ? ' is-conflict' : '') + (i === startIdx ? ' is-start' : ''),
        'data-week': w.week,
        'data-busy': w.busy ? 'true' : 'false',
        'data-in-span': inSpan ? 'true' : 'false',
        title: tip
      };
      if (w.selectableAsStart) {
        props.type = 'button';
        props['aria-pressed'] = i === startIdx ? 'true' : 'false';
        props['aria-label'] = tip;
      }
      box.appendChild(el(w.selectableAsStart ? 'button' : 'span', props, [
        el('span', { class: 'cal-week', text: shortWeek(w.week) }),
        el('span', { class: 'cal-state', text: conflict ? '冲突' : (w.busy ? '满' : (inSpan ? '占' : '闲')) })
      ]));
    });
  }

  R.renderPlanResult = function () {
    var r = S.planResult;
    R.setPlanBusy(false);
    if (!r) return;
    var box = $('[data-testid="est-result"]');
    box.textContent = '';
    box.appendChild(el('div', { class: 'res-main' }, [
      stat('总周期', r.totalWeeks + ' 周', r.startWeekLabel + ' → ' + r.endWeekLabel),
      stat('参考预算', r.budgetMinK + 'k – ' + r.budgetMaxK + 'k', '按' + r.scaleLabel + '测算'),
      stat('交付阶段', r.milestones.length + ' 个阶段', r.addonLabels.length ? '含 ' + r.addonLabels.length + ' 个附加模块' : '未选附加模块')
    ]));
    box.appendChild(budgetBar(r));
    renderConflict(r);
    renderMilestones(r);
    renderCalendar(r);
    R.syncEstimatorControls();
    R.renderApplied();
  };

  R.renderPlanError = function () {
    R.setPlanBusy(false);
    var slot = $('[data-est="conflict"]');
    slot.textContent = '';
    slot.appendChild(el('div', { class: 'conflict-box' }, [
      el('div', { class: 'conflict-head' }, [
        el('span', { class: 'badge badge-warn', text: '测算失败' }),
        el('strong', { text: S.planError })
      ]),
      el('div', { class: 'conflict-actions' }, [
        el('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'data-action': 'retry-plan', text: '重试测算' })
      ])
    ]));
  };

  /** 视口变化后按新宽度重绘原生 SVG 图表，避免文字被整体缩放。 */
  R.refreshCharts = function () {
    if (S.ui.compareOpen) R.renderComparePanel();
    var box = $('.detail-chart');
    if (box && S.detail.type === 'project' && S.detail.item) {
      box.textContent = '';
      box.appendChild(buildChart([S.detail.item], S.detail.item.radarAxes || Object.keys(S.detail.item.metrics || {}), box.clientWidth));
    }
  };

  /* ================= 咨询单 ================= */
  R.renderApplied = function () {
    var box = $('[data-testid="contact-applied"]');
    var a = S.applied;
    box.hidden = !a;
    if (!a) return;
    box.textContent = '';
    var drift = !App.sameJson(a.plan, S.plan) || !App.sameJson(a.compareIds, S.compare);
    box.appendChild(el('div', { class: 'applied-head' }, [
      el('span', { text: '已带入的方案' + (a.compareIds.length ? '（含 ' + a.compareIds.length + ' 份对比项目）' : '') }),
      el('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'data-action': 'remove-applied', text: '移除' })
    ]));
    var list = el('ul', { class: 'applied-list' });
    if (a.compareIds.length) list.appendChild(el('li', { text: '参考对比：' + a.compareIds.map(App.titleOf).join(' / ') }));
    list.appendChild(el('li', { text: a.block }));
    box.appendChild(list);
    if (drift) {
      box.appendChild(el('div', { class: 'applied-foot' }, [
        el('span', { class: 'applied-drift', text: '工作台里的方案已变动，留言里的摘要仍是带入时的版本。' }),
        el('button', { type: 'button', class: 'btn btn-ghost btn-sm', 'data-action': 'sync-applied', text: '同步最新方案' })
      ]));
    }
  };

  R.renderFormErrors = function () {
    var sub = S.submit;
    ['name', 'email', 'message'].forEach(function (field) {
      var msg = sub.errors[field] || '';
      var err = $('[data-err="' + field + '"]');
      if (err) { err.hidden = !msg; err.textContent = msg; }
      var input = $('[data-testid="contact-' + field + '"]');
      if (input) { if (msg) input.setAttribute('aria-invalid', 'true'); else input.removeAttribute('aria-invalid'); }
    });
    var banner = $('[data-testid="contact-error"]');
    banner.hidden = !sub.banner;
    banner.textContent = '';
    if (sub.banner) {
      banner.setAttribute('data-kind', sub.kind || 'error');
      banner.appendChild(icon(sub.kind === 'status' ? 'i-clock' : 'i-alert'));
      banner.appendChild(el('span', { text: sub.banner }));
    }
  };

  R.renderSubmitState = function () {
    var btn = $('[data-testid="contact-submit"]');
    var busy = S.submit.busy;
    btn.disabled = busy;
    btn.setAttribute('data-busy', busy ? 'true' : 'false');
    btn.textContent = '';
    if (busy) {
      btn.appendChild(el('span', { class: 'spinner', 'aria-hidden': 'true' }));
      btn.appendChild(el('span', { text: '提交中…' }));
    } else {
      btn.appendChild(el('span', { text: '提交合作咨询单' }));
    }
    var hint = $('[data-submit="hint"]');
    if (hint) {
      hint.textContent = busy ? '正在提交，请勿关闭页面…'
        : S.submit.receipt ? '已生成回执 ' + S.submit.receipt.inquiryId + '，修改内容后可再次提交。'
          : '内容会先在本地留底，提交成功后生成回执单号。';
    }
  };

  R.renderReceipt = function () {
    var r = S.submit.receipt;
    var box = $('[data-testid="contact-receipt"]');
    box.hidden = !r;
    if (!r) return;
    setText('[data-receipt="id"]', r.inquiryId);
    setText('[data-receipt="meta"]', '已投递至 ' + r.recipientEmail + '（演示占位）· 受理时间 ' + String(r.receivedAt || '').replace('T', ' ').slice(0, 16));
    $('[data-receipt="body"]').textContent = r.formattedSummary;
    R.setCopyState('idle');
  };

  R.setCopyState = function (state) {
    var btn = $('[data-testid="contact-copy"]');
    if (!btn) return;
    btn.setAttribute('data-state', state);
    var label = $('[data-copy-label]', btn);
    if (label) label.textContent = state === 'copied' ? '已复制' : '复制回执摘要';
  };

  R.flashReceipt = function () {
    var box = $('[data-testid="contact-receipt"]');
    if (!box) return;
    box.setAttribute('data-flash', 'true');
    setTimeout(function () { box.removeAttribute('data-flash'); }, 900);
  };

  R.syncFormFields = function () {
    ['name', 'email', 'message'].forEach(function (field) {
      var input = $('[data-testid="contact-' + field + '"]');
      if (input && input.value !== S.form[field]) input.value = S.form[field];
    });
    R.syncCounter();
  };

  R.syncCounter = function () {
    var n = String(S.form.message || '').trim().length;
    var node = $('[data-counter]');
    if (node) {
      node.textContent = n + ' / 500 字';
      node.setAttribute('data-over', n > 500 ? 'true' : 'false');
    }
  };

  R.focusField = function (field) {
    var input = $('[data-testid="contact-' + field + '"]');
    if (input && typeof input.focus === 'function') input.focus();
  };

  R.scrollToContact = function () {
    var sec = document.getElementById('contact');
    if (sec && sec.scrollIntoView) sec.scrollIntoView({ block: 'start' });
  };

  /* ================= 顶栏状态与提示 ================= */
  R.syncTheme = function () {
    var btn = $('[data-testid="theme-toggle"]');
    if (!btn) return;
    var dark = S.theme === 'dark';
    btn.setAttribute('aria-pressed', dark ? 'true' : 'false');
    btn.title = dark ? '切换到浅色主题' : '切换到深色主题';
    setText('[data-theme-label]', dark ? '浅色' : '深色');
    var use = $('[data-theme-icon]', btn);
    if (use) use.setAttribute('href', dark ? '#i-sun' : '#i-moon');
  };

  R.syncHistory = function () {
    var h = App.history;
    var undo = $('[data-testid="workbench-undo"]'), redo = $('[data-testid="workbench-redo"]');
    if (!undo || !redo) return;
    undo.setAttribute('data-empty', h.canUndo() ? 'false' : 'true');
    redo.setAttribute('data-empty', h.canRedo() ? 'false' : 'true');
    undo.title = h.canUndo() ? '撤销：' + h.undoLabel() + '（Ctrl+Z）' : '暂无可撤销的操作';
    redo.title = h.canRedo() ? '重做：' + h.redoLabel() + '（Ctrl+Y）' : '暂无可重做的操作';
    undo.setAttribute('aria-label', undo.title);
    redo.setAttribute('aria-label', redo.title);
  };

  var toastTimer = null;
  R.toast = function (msg) {
    var host = $('[data-toast-host]');
    if (!host) return;
    host.textContent = '';
    var node = el('div', { class: 'toast', role: 'status', text: msg });
    host.appendChild(node);
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { if (node.parentNode) node.parentNode.removeChild(node); }, 2600);
  };
})(typeof window !== 'undefined' ? window : globalThis);

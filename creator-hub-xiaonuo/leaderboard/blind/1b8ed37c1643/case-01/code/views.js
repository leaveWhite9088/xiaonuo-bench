/* ==========================================================================
   views.js · 视图层（只读 LC.state，只写 DOM，不含业务决策）
   1 通用  2 首屏  3 检索栏  4 项目/长文  5 对比  6 详情
   7 测算  8 咨询  9 头部
   ========================================================================== */
(function (global) {
  'use strict';

  var LC = global.LC;
  var util = LC.util;
  var esc = util.esc;
  var views = {};

  function byId(id) {
    return document.getElementById(id);
  }

  function setHtml(node, html) {
    if (node) node.innerHTML = html;
  }

  /* ---------- 1. 通用 ---------- */

  /** 把后端返回的富文本做一次轻量净化，再插入正文。 */
  function sanitizeHtml(html) {
    var tpl = document.createElement('template');
    tpl.innerHTML = String(html || '');
    var blocked = tpl.content.querySelectorAll('script, style, iframe, object, embed, link, meta');
    Array.prototype.forEach.call(blocked, function (node) {
      node.parentNode.removeChild(node);
    });
    var all = tpl.content.querySelectorAll('*');
    Array.prototype.forEach.call(all, function (node) {
      Array.prototype.slice.call(node.attributes).forEach(function (attr) {
        var name = attr.name.toLowerCase();
        if (name.indexOf('on') === 0 || (name === 'href' && /^\s*javascript:/i.test(attr.value))) {
          node.removeAttribute(attr.name);
        }
      });
    });
    return tpl.innerHTML;
  }

  /** 给正文里的宽表格与代码块套上局部横向滚动容器，避免撑破窄屏。 */
  function enhanceBody(host) {
    function wrapScrollable(node, className, label, hintText) {
      var parent = node.parentNode;
      if (!parent || (parent.classList && parent.classList.contains(className))) return;
      var wrap = document.createElement('div');
      wrap.className = className;
      wrap.setAttribute('tabindex', '0');
      wrap.setAttribute('role', 'region');
      wrap.setAttribute('aria-label', label);
      parent.insertBefore(wrap, node);
      wrap.appendChild(node);
      var hint = document.createElement('p');
      hint.className = 'scroll-hint';
      hint.textContent = hintText;
      hint.hidden = true;
      parent.insertBefore(hint, wrap.nextSibling);
    }

    util.qsa('table', host).forEach(function (table) {
      wrapScrollable(table, 'table-scroll', '数据表格，可横向滚动', '表格较宽，可左右滑动查看完整内容');
    });
    util.qsa('pre', host).forEach(function (pre) {
      wrapScrollable(pre, 'code-scroll', '代码片段，可横向滚动', '代码较宽，可左右滑动查看完整内容');
    });
    util.qsa('h2, h3', host).forEach(function (heading) {
      heading.setAttribute('tabindex', '-1');
    });
    markScrollables();
  }

  /** 溢出时才显示「可左右滑动」提示，缩放窗口后重新判定。 */
  function markScrollables() {
    util.qsa('.table-scroll, .code-scroll').forEach(function (box) {
      var hint = box.nextElementSibling;
      if (!hint || !hint.classList.contains('scroll-hint')) return;
      hint.hidden = !(box.scrollWidth > box.clientWidth + 4);
    });
  }

  views.markScrollables = markScrollables;

  function skeletonCards(count) {
    var html = '';
    for (var i = 0; i < count; i++) html += '<div class="skeleton sk-card"></div>';
    return html;
  }

  function skeletonRows(count) {
    var html = '';
    for (var i = 0; i < count; i++) html += '<div class="skeleton sk-row"></div>';
    return html;
  }

  function metricMiniHtml(metricList) {
    return (
      '<div class="metric-mini">' +
      (metricList || [])
        .map(function (m) {
          var score = Number(m.score) || 0;
          return (
            '<div><span>' + esc(m.axis) + '</span><b>' + score + '</b>' +
            '<div class="bar"><i style="width:' + util.clamp(score, 0, 100) + '%"></i></div></div>'
          );
        })
        .join('') +
      '</div>'
    );
  }

  function tagsHtml(tags) {
    if (!tags || !tags.length) return '';
    return '<div class="tag-row">' + tags.map(function (t) {
      return '<span class="tag">' + esc(t) + '</span>';
    }).join('') + '</div>';
  }

  /* ---------- 原生 SVG 多维对比图（无任何外部图表库） ---------- */
  function radarSvg(series, axes, opts) {
    var options = opts || {};
    var W = options.width || 540;
    var H = options.height || 400;
    var cx = options.cx || W / 2;
    var cy = options.cy || H / 2;
    var R = options.radius || 124;
    var labelSize = options.labelSize || 16;
    var testid = options.testid || 'compare-chart';
    var count = axes.length;
    if (!count) return '';

    function polar(index, ratio) {
      var angle = -Math.PI / 2 + (index * 2 * Math.PI) / count;
      return [cx + Math.cos(angle) * R * ratio, cy + Math.sin(angle) * R * ratio];
    }

    function points(ratio) {
      var list = [];
      for (var i = 0; i < count; i++) {
        var p = polar(i, ratio);
        list.push(p[0].toFixed(1) + ',' + p[1].toFixed(1));
      }
      return list.join(' ');
    }

    var parts = [];
    parts.push(
      '<svg class="radar" data-testid="' + esc(testid) + '" viewBox="0 0 ' + W + ' ' + H + '" role="img" ' +
      'aria-label="' + esc(options.label || '多维能力对比图') + '">'
    );
    parts.push('<title>' + esc(options.label || '多维能力对比图') + '</title>');

    for (var ring = 1; ring <= 5; ring++) {
      parts.push('<polygon class="radar-ring" points="' + points(ring / 5) + '" />');
    }
    for (var a = 0; a < count; a++) {
      var tip = polar(a, 1);
      parts.push(
        '<line class="radar-axis" x1="' + cx + '" y1="' + cy + '" x2="' + tip[0].toFixed(1) + '" y2="' + tip[1].toFixed(1) + '" />'
      );
      var lp = polar(a, 1.22);
      var anchor = Math.abs(lp[0] - cx) < 8 ? 'middle' : lp[0] > cx ? 'start' : 'end';
      parts.push(
        '<text class="radar-label" style="font-size:' + labelSize + 'px" x="' + lp[0].toFixed(1) + '" y="' +
        (lp[1] + labelSize * 0.34).toFixed(1) + '" text-anchor="' + anchor + '">' + esc(axes[a]) + '</text>'
      );
    }

    series.forEach(function (item, index) {
      var pts = [];
      var dots = '';
      item.values.forEach(function (raw, axisIndex) {
        var score = util.clamp(Number(raw) || 0, 0, 100);
        var p = polar(axisIndex, score / 100);
        pts.push(p[0].toFixed(1) + ',' + p[1].toFixed(1));
        dots +=
          '<circle class="radar-dot" cx="' + p[0].toFixed(1) + '" cy="' + p[1].toFixed(1) + '" r="5">' +
          '<title>' + esc(item.name + ' · ' + axes[axisIndex] + '：' + score + ' 分') + '</title></circle>';
      });
      parts.push(
        '<g class="radar-series" data-series="' + index + '" style="--c:' + item.color + '">' +
        '<polygon class="radar-area" points="' + pts.join(' ') + '" />' +
        '<polyline class="radar-line" points="' + pts.join(' ') + '" />' + dots + '</g>'
      );
    });

    parts.push('</svg>');
    return parts.join('');
  }

  views.radarSvg = radarSvg;

  /* ---------- 2. 首屏 ---------- */
  views.bindProfile = function () {
    var S = LC.state;
    if (!S.bootstrap) return;
    var root = S.bootstrap;
    util.qsa('[data-bind]').forEach(function (node) {
      var path = node.getAttribute('data-bind').split('.');
      var value = root;
      for (var i = 0; i < path.length && value != null; i++) value = value[path[i]];
      if (value != null) node.textContent = value;
    });
    var profile = root.profile;
    setHtml(
      byId('heroMetrics'),
      (profile.metrics || []).map(function (m) {
        return '<div><dt>' + esc(m.label) + '</dt><dd>' + esc(m.value) + '</dd></div>';
      }).join('')
    );
  };

  views.renderWorkbenchSummary = function () {
    var S = LC.state;
    var host = byId('wbSummary');
    if (!host) return;
    var res = S.planResult;
    var rows = [
      { k: '已收藏方案', v: S.favorites.length + ' 份' },
      { k: '对比篮', v: S.compare.length + ' / ' + LC.MAX_COMPARE },
      { k: '当前排期', v: res ? res.modeLabel + ' · ' + res.totalWeeks + ' 周' : '测算中…' },
      { k: '参考预算', v: res ? res.budgetMinK + 'k–' + res.budgetMaxK + 'k' : '—' },
      {
        k: '档期状态',
        v: res ? (res.conflict.hasConflict ? '撞上忙碌档期' : '可行') : '—',
        cls: res ? (res.conflict.hasConflict ? 'warn' : 'ok') : ''
      }
    ];
    host.innerHTML = rows.map(function (row) {
      return '<li><span class="wb-k">' + esc(row.k) + '</span><span class="wb-v ' + (row.cls || '') + '">' + esc(row.v) + '</span></li>';
    }).join('');
  };

  /* ---------- 3. 检索栏 ---------- */
  views.buildToolbar = function () {
    var S = LC.state;
    if (!S.bootstrap) return;
    setHtml(
      byId('categoryFilter'),
      S.bootstrap.categories.map(function (c) {
        return (
          '<button type="button" class="chip" data-testid="category-option" data-category="' + esc(c.id) + '" ' +
          'data-action="set-category" data-fkey="cat:' + esc(c.id) + '" aria-pressed="false">' + esc(c.label) + '</button>'
        );
      }).join('')
    );
    setHtml(
      byId('sortControl'),
      S.bootstrap.sortOptions.map(function (o) {
        return '<option value="' + esc(o.id) + '">' + esc(o.label) + '</option>';
      }).join('')
    );
  };

  views.syncToolbar = function () {
    var S = LC.state;
    util.qsa('#categoryFilter [data-category]').forEach(function (node) {
      node.setAttribute('aria-pressed', node.getAttribute('data-category') === S.category ? 'true' : 'false');
    });
    var favFilter = document.querySelector("[data-testid='favorite-filter']");
    if (favFilter) favFilter.setAttribute('aria-pressed', S.favoritesOnly ? 'true' : 'false');
    var favCount = byId('favCount');
    if (favCount) favCount.textContent = String(S.favorites.length);
    var sort = byId('sortControl');
    if (sort && sort.value !== S.sortBy) sort.value = S.sortBy;
    var input = byId('searchInput');
    if (input && document.activeElement !== input && input.value !== S.query) input.value = S.query;
    var clear = document.querySelector('.search-clear');
    if (clear) clear.hidden = !S.query;
    var status = byId('searchStatus');
    if (status) {
      status.textContent = S.catalogPending ? '搜索中…' : S.catalogLoaded ? S.catalog.projects.length + ' 项 · ' + S.catalog.articles.length + ' 篇' : '';
    }
  };

  /* ---------- 4. 项目与长文 ---------- */
  views.renderProjects = function () {
    var S = LC.state;
    var host = byId('projectList');
    var meta = byId('projectsMeta');
    if (!host) return;
    if (!S.catalogLoaded) {
      setHtml(host, skeletonCards(4));
      if (meta) meta.textContent = '正在加载…';
      return;
    }

    var list = S.catalog.projects;
    if (meta) {
      meta.textContent = list.length
        ? '共 ' + list.length + ' 份方案 · 可加入对比篮（最多 ' + LC.MAX_COMPARE + ' 份）'
        : '当前条件下没有匹配的项目';
    }

    if (!list.length) {
      setHtml(
        host,
        '<div class="inline-empty"><p>' +
        (S.favoritesOnly ? '「只看已收藏」已开启，但还没有收藏任何方案。' : '没有匹配的项目。') +
        '</p><button type="button" class="btn ghost sm" data-action="reset-filters" data-fkey="proj-reset">清空搜索与筛选条件</button></div>'
      );
      return;
    }

    setHtml(
      host,
      list.map(function (p) {
        var favored = S.favorites.indexOf(p.id) !== -1;
        var compared = S.compare.indexOf(p.id) !== -1;
        return (
          '<article class="project-card" data-testid="project-card" data-id="' + esc(p.id) + '" data-compared="' + (compared ? 'true' : 'false') + '">' +
          '<div class="card-top"><span class="pill accent">' + esc(p.categoryLabel) + '</span>' +
          '<span class="card-meta">' + esc(p.date) + ' · 复杂度 ' + esc(p.depthScore) + '</span></div>' +
          '<h3 class="project-title"><a href="#/project/' + esc(p.id) + '" data-testid="project-open" data-action="open-project" data-id="' +
          esc(p.id) + '" data-fkey="open:' + esc(p.id) + '">' + esc(p.title) + '</a></h3>' +
          '<p class="project-summary">' + esc(p.summary) + '</p>' +
          metricMiniHtml(p.metricList) +
          '<div class="card-facts"><span>工期参考 <b>' + esc(p.durationHint) + '</b></span></div>' +
          tagsHtml(p.tags) +
          '<div class="card-actions">' +
          '<button type="button" class="link-btn" data-action="open-project" data-id="' + esc(p.id) + '" data-fkey="more:' + esc(p.id) + '">查看方案' +
          '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6" /></svg></button>' +
          '<span class="spacer"></span>' +
          '<button type="button" class="icon-btn fav" data-testid="favorite-btn" data-action="toggle-fav" data-id="' + esc(p.id) +
          '" data-fkey="fav:' + esc(p.id) + '" aria-pressed="' + (favored ? 'true' : 'false') + '">' +
          '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3.6 2.6 5.5 5.9.8-4.3 4.2 1 5.9-5.2-2.8-5.2 2.8 1-5.9L3.5 9.9l5.9-.8Z" /></svg>' +
          '<span>' + (favored ? '已收藏' : '收藏') + '</span></button>' +
          '<button type="button" class="icon-btn" data-testid="compare-toggle" data-action="toggle-compare" data-id="' + esc(p.id) +
          '" data-fkey="cmp:' + esc(p.id) + '" aria-pressed="' + (compared ? 'true' : 'false') + '">' +
          '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h7v14H4zM13 5h7v14h-7z" /></svg>' +
          '<span>' + (compared ? '已加入对比' : '加入对比') + '</span></button>' +
          '</div></article>'
        );
      }).join('')
    );
  };

  views.renderArticles = function () {
    var S = LC.state;
    var host = byId('articleList');
    var meta = byId('articlesMeta');
    if (!host) return;

    if (!S.catalogLoaded) {
      setHtml(host, skeletonRows(4));
      if (meta) meta.textContent = '正在加载…';
      return;
    }

    var list = S.catalog.articles;
    if (meta) meta.textContent = list.length ? '共 ' + list.length + ' 篇 · 点开可读全文并跳转章节' : '当前条件下没有匹配的长文';

    if (!list.length) {
      setHtml(host, '<div class="inline-empty"><p>没有匹配的长文。</p></div>');
      return;
    }

    setHtml(
      host,
      list.map(function (a) {
        return (
          '<article class="article-card" data-testid="article-card" data-id="' + esc(a.id) + '">' +
          '<div class="article-side"><span class="date">' + esc(a.date) + '</span><span class="pill">' + esc(a.category) + '</span>' +
          '<span>' + esc(a.readingMinutes) + ' 分钟读完</span></div>' +
          '<div class="article-main"><h3 class="article-title"><a href="#/article/' + esc(a.id) + '" data-testid="article-open" ' +
          'data-action="open-article" data-id="' + esc(a.id) + '" data-fkey="aopen:' + esc(a.id) + '">' + esc(a.title) + '</a></h3>' +
          '<p class="article-summary">' + esc(a.summary) + '</p>' +
          '<div class="article-foot">' + tagsHtml(a.tags) + '<span class="spacer"></span>' +
          '<span>目录 ' + esc(a.tocCount) + ' 节</span>' +
          '<button type="button" class="link-btn" data-action="open-article" data-id="' + esc(a.id) + '">阅读全文' +
          '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6" /></svg></button>' +
          '</div></div></article>'
        );
      }).join('')
    );
  };

  views.renderEmpty = function () {
    var S = LC.state;
    var host = byId('emptyState');
    if (!host) return;
    var both = S.catalogLoaded && !S.catalog.projects.length && !S.catalog.articles.length;
    host.hidden = !both;
    var projectsBlock = byId('projectsBlock');
    var articlesBlock = byId('articlesBlock');
    if (projectsBlock) projectsBlock.hidden = both;
    if (articlesBlock) articlesBlock.hidden = both;
    if (!both) return;

    var title = byId('emptyTitle');
    var desc = byId('emptyDesc');
    var q = (S.catalog.query || '').trim();
    if (title) title.textContent = q ? '没有找到与「' + q + '」相关的内容' : '当前筛选条件下没有内容';
    if (desc) {
      desc.textContent = q
        ? '多个词需要同时命中才会返回结果，可以换更短的关键词，或直接清空条件回到全部内容。'
        : '可以先取消「只看已收藏」或切换业务方向。';
    }

    var chips = byId('suggestChips');
    if (chips) {
      var suggestions = S.knownTags.filter(function (tag) {
        return !q || tag.toLowerCase().indexOf(q.toLowerCase()) === -1;
      }).slice(0, 6);
      chips.innerHTML = suggestions.map(function (tag) {
        return '<button type="button" class="chip" data-action="suggest" data-term="' + esc(tag) + '" data-fkey="sug:' + esc(tag) + '">' + esc(tag) + '</button>';
      }).join('');
    }
  };

  /* ---------- 5. 对比篮与对比面板 ---------- */
  views.renderCompareBar = function () {
    var S = LC.state;
    var bar = byId('compareBar');
    var chips = byId('compareChips');
    var count = byId('compareCount');
    var actions = byId('compareBarActions');
    var total = S.compare.length;
    document.documentElement.setAttribute('data-compare', total > 0 ? 'on' : 'off');
    if (!bar) return;
    bar.hidden = total === 0;
    if (count) count.textContent = String(total);
    if (actions) {
      /* 面板打开时由面板内的「清空对比」承担该锚点，保证同一时刻只有一个可见入口。 */
      setHtml(
        actions,
        (S.compareOpen ? '' : '<button type="button" class="btn ghost sm" data-testid="compare-clear" data-action="clear-compare" data-fkey="cmp-clear">清空</button>') +
        '<button type="button" class="btn primary sm" data-testid="compare-open" data-action="open-compare" data-fkey="cmp-open">打开对比</button>'
      );
    }
    if (!chips) return;
    chips.innerHTML = S.compare.map(function (id, index) {
      var project = S.projectIndex[id];
      var title = project ? project.title : id;
      return (
        '<li class="compare-chip" style="--c:' + LC.SERIES_COLORS[index] + '"><i></i><span>' + esc(title) + '</span>' +
        '<button type="button" data-action="remove-compare" data-id="' + esc(id) + '" data-fkey="rmcmp:' + esc(id) +
        '" aria-label="从对比篮移除 ' + esc(title) + '">×</button></li>'
      );
    }).join('');
  };

  function compareRows(items) {
    var rows = [
      { label: '业务方向', render: function (p) { return esc(p.categoryLabel); } },
      { label: '更新时间', render: function (p) { return esc(p.date); } },
      {
        label: '工程复杂度',
        numeric: true,
        value: function (p) { return Number(p.depthScore) || 0; },
        render: function (p) {
          var score = Number(p.depthScore) || 0;
          return '<div class="score-cell"><b>' + score + '</b><div class="bar"><i style="width:' + util.clamp(score, 0, 100) + '%"></i></div></div>';
        }
      },
      { label: '工期参考', render: function (p) { return esc(p.durationHint); } },
      { label: '适用场景', render: function (p) { return esc(p.scenario); } },
      {
        label: '核心交付物',
        render: function (p) {
          return '<ul>' + (p.deliverables || []).map(function (d) { return '<li>' + esc(d) + '</li>'; }).join('') + '</ul>';
        }
      }
    ];
    var axes = items[0].radarAxes || [];
    axes.forEach(function (axis) {
      rows.push({
        label: axis,
        numeric: true,
        value: function (p) { return Number(p.metrics && p.metrics[axis]) || 0; },
        render: function (p) {
          var score = Number(p.metrics && p.metrics[axis]) || 0;
          return '<div class="score-cell"><b>' + score + '</b><div class="bar"><i style="width:' + util.clamp(score, 0, 100) + '%"></i></div></div>';
        }
      });
    });
    return rows;
  }

  views.renderComparePanel = function () {
    var S = LC.state;
    var body = byId('compareBody');
    var sub = byId('compareSub');
    var headActions = byId('compareHeadActions');
    if (!body) return;

    if (headActions) {
      setHtml(
        headActions,
        '<button type="button" class="btn ghost sm" data-testid="compare-clear" data-action="clear-compare" data-fkey="cmp-clear-modal">清空对比</button>' +
        '<button type="button" class="btn icon" data-testid="compare-close" data-action="close-compare" data-fkey="cmp-close" aria-label="关闭对比面板">' +
        '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18" /></svg></button>'
      );
    }

    var items = S.compare.map(function (id) { return S.projectIndex[id]; }).filter(Boolean);
    if (!items.length) {
      if (sub) sub.textContent = '对比篮为空';
      setHtml(body, '<div class="inline-empty"><p>对比篮已清空，回到列表重新挑选 2～3 份方案即可并排对照。</p>' +
        '<button type="button" class="btn ghost sm" data-action="close-compare">返回列表</button></div>');
      return;
    }

    if (sub) {
      sub.textContent = '已选 ' + items.length + ' / ' + LC.MAX_COMPARE + ' 份方案' +
        (items.length < 2 ? ' · 再选 1 份即可看出长短板' : ' · 数值最高项已高亮');
    }

    var axes = items[0].radarAxes || [];
    var series = items.map(function (p, index) {
      return {
        name: p.title,
        color: LC.SERIES_COLORS[index],
        values: axes.map(function (axis) { return Number(p.metrics && p.metrics[axis]) || 0; })
      };
    });

    var legend = items.map(function (p, index) {
      return (
        '<button type="button" class="legend-item" data-action="focus-series" data-series="' + index + '" ' +
        'data-fkey="legend:' + index + '" style="--c:' + LC.SERIES_COLORS[index] + '"><i></i><span>' + esc(p.title) + '</span></button>'
      );
    }).join('');

    var bestList = axes.map(function (axis) {
      var best = null;
      items.forEach(function (p, index) {
        var score = Number(p.metrics && p.metrics[axis]) || 0;
        if (!best || score > best.score) best = { score: score, index: index, title: p.title };
      });
      return '<li><span>' + esc(axis) + '</span><b>' + esc(best ? best.title : '—') + ' · ' + (best ? best.score : 0) + '</b></li>';
    }).join('');

    var rows = compareRows(items);
    var head = '<thead><tr><th scope="col">对比维度</th>' + items.map(function (p, index) {
      return '<th scope="col"><span class="col-head" style="--c:' + LC.SERIES_COLORS[index] + '"><i></i><span>' + esc(p.title) + '</span></span></th>';
    }).join('') + '</tr></thead>';

    var bodyRows = rows.map(function (row) {
      var best = null;
      if (row.numeric) {
        items.forEach(function (p) {
          var v = row.value(p);
          if (best === null || v > best) best = v;
        });
      }
      return '<tr><th scope="row">' + esc(row.label) + '</th>' + items.map(function (p) {
        var isBest = row.numeric && items.length > 1 && row.value(p) === best;
        return '<td class="' + (isBest ? 'is-best' : '') + '">' + row.render(p) + '</td>';
      }).join('') + '</tr>';
    }).join('');

    setHtml(
      body,
      '<div class="chart-card"><div class="chart-grid"><div>' +
      radarSvg(series, axes, { testid: 'compare-chart', label: '已选方案的四维能力对比图' }) +
      '</div><div><div class="chart-legend">' + legend + '</div>' +
      '<p class="chart-note">各维度满分 100 分，越靠外表示该能力越强；点击图例可单独高亮某一份方案。</p>' +
      '<ul class="axis-list">' + bestList + '</ul></div></div></div>' +
      '<div class="table-scroll" tabindex="0" role="region" aria-label="方案并排对比表，可横向滚动">' +
      '<table class="compare-table">' + head + '<tbody>' + bodyRows + '</tbody></table></div>'
    );
  };

  /* ---------- 6. 详情视图 ---------- */
  function articleDetailHtml(item, pending) {
    var bodyHtml = item.bodyHtml
      ? sanitizeHtml(item.bodyHtml)
      : '<div class="detail-loading"><span class="spinner"></span><span>正在载入正文…</span></div>' +
        '<div class="skeleton" style="height:18px;width:92%"></div>' +
        '<div class="skeleton" style="height:18px;width:78%"></div>' +
        '<div class="skeleton" style="height:18px;width:85%"></div>';

    var toc = item.toc || [];
    var tocHtml =
      '<nav class="toc" data-testid="article-toc" id="articleToc" data-open="false" aria-label="文章目录">' +
      '<button type="button" class="toc-toggle" data-action="toggle-toc" data-fkey="toc-toggle" aria-expanded="false">' +
      '<span>目录</span><small id="tocActiveTitle">' + (toc.length ? '共 ' + toc.length + ' 节' : '') + '</small></button>' +
      '<p class="toc-title">目录</p>' +
      '<ol class="toc-list">' + toc.map(function (t) {
        return '<li><a href="#' + esc(t.id) + '" data-action="toc-jump" data-target="' + esc(t.id) + '" data-fkey="toc:' + esc(t.id) +
          '" aria-current="false">' + esc(t.title) + '</a></li>';
      }).join('') + '</ol>' +
      '<p class="toc-progress" id="tocProgress">阅读进度 0%</p></nav>';

    var prev = item.prevArticle || null;
    var next = item.nextArticle || null;
    var neighbors =
      '<div class="detail-foot">' +
      '<button type="button" class="nav-card prev" data-testid="article-prev" data-action="article-prev" data-id="' +
      esc(prev ? prev.id : '') + '" data-fkey="prev"' + (prev ? '' : ' disabled') + '><small>上一篇</small><b>' +
      esc(prev ? prev.title : '加载中…') + '</b></button>' +
      '<button type="button" class="nav-card next" data-testid="article-next" data-action="article-next" data-id="' +
      esc(next ? next.id : '') + '" data-fkey="next"' + (next ? '' : ' disabled') + '><small>下一篇</small><b>' +
      esc(next ? next.title : '加载中…') + '</b></button>' +
      '</div>';

    return (
      '<div class="detail-layout"><div class="detail-main">' +
      '<header class="detail-head"><div class="detail-meta"><span class="pill accent">' + esc(item.category) + '</span>' +
      '<span>' + esc(item.date) + '</span><span>' + esc(item.readingMinutes) + ' 分钟读完</span></div>' +
      '<h1 class="detail-title" data-testid="detail-title" id="detailTitle" tabindex="-1">' + esc(item.title) + '</h1>' +
      '<p class="detail-lead">' + esc(item.summary) + '</p>' + tagsHtml(item.tags) + '</header>' +
      '<div class="detail-body" data-testid="detail-body" id="detailBody">' + bodyHtml + '</div>' +
      neighbors +
      '</div>' + tocHtml + '</div>'
    );
  }

  function projectDetailHtml(item, pending) {
    var paragraphs = (item.detailParagraphs || []).map(function (p) {
      return '<p>' + esc(p) + '</p>';
    }).join('');
    var loading = pending && !item.detailParagraphs
      ? '<div class="detail-loading"><span class="spinner"></span><span>正在载入方案细节…</span></div>'
      : '';

    var axes = item.radarAxes || [];
    var series = [{
      name: item.title,
      color: LC.SERIES_COLORS[0],
      values: axes.map(function (axis) { return Number(item.metrics && item.metrics[axis]) || 0; })
    }];
    var axisRows = (item.metricList || []).map(function (m) {
      return '<li><span>' + esc(m.axis) + '</span><b>' + esc(m.score) + ' / 100</b></li>';
    }).join('');

    return (
      '<div class="detail-layout"><div class="detail-main">' +
      '<header class="detail-head"><div class="detail-meta"><span class="pill accent">' + esc(item.categoryLabel) + '</span>' +
      '<span>' + esc(item.date) + '</span><span>复杂度 ' + esc(item.depthScore) + '</span><span>' + esc(item.durationHint) + '</span></div>' +
      '<h1 class="detail-title" data-testid="detail-title" id="detailTitle" tabindex="-1">' + esc(item.title) + '</h1>' +
      '<p class="detail-lead">' + esc(item.summary) + '</p>' + tagsHtml(item.tags) + '</header>' +
      '<div class="detail-body" data-testid="detail-body" id="detailBody">' +
      '<div class="callout"><h3>适用场景</h3><p>' + esc(item.scenario) + '</p></div>' +
      '<h2>核心交付物</h2><ul>' + (item.deliverables || []).map(function (d) { return '<li>' + esc(d) + '</li>'; }).join('') + '</ul>' +
      '<h2>方案细节</h2>' + (paragraphs || loading) +
      (item.architectureNotes ? '<div class="callout"><h3>架构说明</h3><p>' + esc(item.architectureNotes) + '</p></div>' : '') +
      '<h2>能力画像</h2><div class="detail-grid"><div class="chart-card">' +
      radarSvg(series, axes, { testid: 'project-radar', width: 400, height: 320, radius: 96, labelSize: 14, label: item.title + ' 四维能力画像' }) +
      '</div><div class="callout"><h3>四维得分</h3><ul class="axis-list">' + axisRows + '</ul></div></div>' +
      '</div></div></div>'
    );
  }

  views.renderDetail = function () {
    var S = LC.state;
    var host = byId('detailView');
    if (!host) return;

    var detail = S.detail;
    var item = detail ? detail.item : null;
    var isProject = (detail ? detail.type : S.route.name) === 'project';
    host.classList.toggle('is-switching', !!(S.detailPending && item));

    var top =
      '<div class="detail-top"><button type="button" class="btn ghost sm" data-testid="detail-back" data-action="detail-back" data-fkey="detail-back">' +
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 12H5M11 6l-6 6 6 6" /></svg>返回列表</button>' +
      '<div class="detail-top-actions">' +
      (isProject && item
        ? '<button type="button" class="icon-btn fav" data-action="toggle-fav" data-id="' + esc(item.id) + '" data-fkey="dfav:' + esc(item.id) +
          '" aria-pressed="' + (S.favorites.indexOf(item.id) !== -1 ? 'true' : 'false') + '">' +
          '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3.6 2.6 5.5 5.9.8-4.3 4.2 1 5.9-5.2-2.8-5.2 2.8 1-5.9L3.5 9.9l5.9-.8Z" /></svg>' +
          '<span>' + (S.favorites.indexOf(item.id) !== -1 ? '已收藏' : '收藏') + '</span></button>' +
          '<button type="button" class="icon-btn" data-action="toggle-compare" data-id="' + esc(item.id) + '" data-fkey="dcmp:' + esc(item.id) +
          '" aria-pressed="' + (S.compare.indexOf(item.id) !== -1 ? 'true' : 'false') + '">' +
          '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h7v14H4zM13 5h7v14h-7z" /></svg>' +
          '<span>' + (S.compare.indexOf(item.id) !== -1 ? '已加入对比' : '加入对比') + '</span></button>'
        : '') +
      '<button type="button" class="btn ghost sm" data-action="copy-link" data-fkey="share">' +
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1" /></svg>' +
      '<span>复制本篇链接</span></button></div></div>';

    var main;
    if (S.detailError && !item) {
      main =
        '<div class="inline-empty"><p>' + esc(S.detailError.message || '内容加载失败') + '</p>' +
        '<button type="button" class="btn ghost sm" data-action="detail-back">返回列表</button></div>';
    } else if (!item) {
      main =
        '<div class="detail-layout"><div class="detail-main">' +
        '<div class="detail-loading"><span class="spinner"></span><span>正在载入内容…</span></div>' +
        '<div class="skeleton" style="height:34px;width:72%;margin:18px 0"></div>' +
        '<div class="skeleton" style="height:16px;width:92%"></div>' +
        '<div class="skeleton" style="height:16px;width:80%"></div>' +
        '<div class="skeleton" style="height:16px;width:86%"></div>' +
        '<h1 class="sr-only" data-testid="detail-title">内容加载中</h1>' +
        '<div class="detail-body" data-testid="detail-body"><p>正在载入内容…</p></div>' +
        '</div><nav class="toc" data-testid="article-toc" aria-label="文章目录"><p class="toc-title">目录</p></nav></div>';
    } else {
      main = isProject ? projectDetailHtml(item, S.detailPending) : articleDetailHtml(item, S.detailPending);
    }

    setHtml(host, top + main);
    var body = byId('detailBody');
    if (body) enhanceBody(body);
    views.syncToc(S.activeTocId);
  };

  views.syncToc = function (activeId) {
    var S = LC.state;
    var nav = byId('articleToc');
    if (!nav) return;
    var progress = Math.round(util.clamp(S.readingProgress, 0, 1) * 100);
    var label = byId('tocProgress');
    if (label) label.textContent = '阅读进度 ' + progress + '%';
    var activeTitle = '';
    util.qsa('.toc-list a', nav).forEach(function (link) {
      var isCurrent = link.getAttribute('data-target') === activeId;
      link.setAttribute('aria-current', isCurrent ? 'true' : 'false');
      if (isCurrent) activeTitle = link.textContent;
    });
    var small = byId('tocActiveTitle');
    if (small) small.textContent = activeTitle || '共 ' + util.qsa('.toc-list a', nav).length + ' 节';
    var bar = byId('readingProgressBar');
    var wrap = byId('readingProgress');
    if (wrap) wrap.hidden = S.route.name !== 'article';
    if (bar) bar.style.width = progress + '%';
  };

  /* ---------- 7. 排期与预算测算 ---------- */
  views.buildEstimator = function () {
    var S = LC.state;
    if (!S.bootstrap) return;
    var catalog = S.bootstrap.plannerCatalog;

    setHtml(
      byId('modeList'),
      catalog.modes.map(function (m) {
        return (
          '<button type="button" class="mode-card" data-testid="est-type" data-action="set-mode" data-mode="' + esc(m.id) +
          '" data-fkey="mode:' + esc(m.id) + '" aria-pressed="false">' +
          '<span class="mode-top"><span class="mode-name">' + esc(m.label) + '</span>' +
          '<span class="mode-meta">基础 ' + esc(m.baseWeeks) + ' 周 · ' + esc(m.baseMinK) + 'k–' + esc(m.baseMaxK) + 'k</span></span>' +
          '<span class="mode-desc">' + esc(m.description) + '</span></button>'
        );
      }).join('')
    );

    setHtml(
      byId('addonList'),
      catalog.addons.map(function (a) {
        return (
          '<button type="button" class="addon-chip" data-testid="est-addon" data-action="toggle-addon" data-addon="' + esc(a.id) +
          '" data-fkey="addon:' + esc(a.id) + '" aria-pressed="false">' +
          '<span class="addon-check" aria-hidden="true"></span><span class="addon-name">' + esc(a.label) + '</span>' +
          '<span class="addon-meta">+' + esc(a.addWeeks) + ' 周 · +' + esc(a.addMinK) + 'k–' + esc(a.addMaxK) + 'k</span></button>'
        );
      }).join('')
    );

    setHtml(
      byId('scaleSelect'),
      catalog.scales.map(function (s) {
        return '<option value="' + esc(s.id) + '">' + esc(s.label) + '（' + (s.weekDelta > 0 ? '+' : '') + esc(s.weekDelta) +
          ' 周 · ×' + esc(s.priceMultiplier) + '）</option>';
      }).join('')
    );

    setHtml(
      byId('startWeekGrid'),
      catalog.calendarWeeks.map(function (w) {
        var code = String(w.week).split('-')[1] || w.week;
        var inner = '<span class="cal-code">' + esc(code) + '</span><span class="cal-label">' + esc(w.label) +
          '</span><span class="cal-flag"></span>';
        if (w.selectableAsStart) {
          return '<button type="button" class="cal-cell" data-week="' + esc(w.week) + '" data-action="set-week" data-fkey="week:' +
            esc(w.week) + '" aria-pressed="false">' + inner + '</button>';
        }
        return '<div class="cal-cell is-locked" data-cal-week="' + esc(w.week) + '" aria-disabled="true" title="' +
          esc(w.label + '：不作为启动周，仅用于排期跨度核对') + '">' + inner + '</div>';
      }).join('')
    );
  };

  views.syncEstimator = function () {
    var S = LC.state;
    if (!S.bootstrap) return;
    var plan = S.plan;

    util.qsa('#modeList [data-mode]').forEach(function (node) {
      node.setAttribute('aria-pressed', node.getAttribute('data-mode') === plan.modeId ? 'true' : 'false');
    });
    util.qsa('#addonList [data-addon]').forEach(function (node) {
      var id = node.getAttribute('data-addon');
      node.setAttribute('aria-pressed', plan.addonIds.indexOf(id) !== -1 ? 'true' : 'false');
    });
    var scale = byId('scaleSelect');
    if (scale && scale.value !== plan.scaleId) scale.value = plan.scaleId;

    views.syncCalendar();
  };

  views.syncCalendar = function () {
    var S = LC.state;
    var grid = byId('startWeekGrid');
    if (!grid || !S.bootstrap) return;
    var calendar = S.bootstrap.plannerCatalog.calendarWeeks;
    var res = S.planResult;
    var startIndex = res ? calendar.findIndex(function (w) { return w.week === res.startWeek; }) : -1;
    var span = res ? res.totalWeeks : 0;

    util.qsa('.cal-cell', grid).forEach(function (cell) {
      var week = cell.getAttribute('data-week') || cell.getAttribute('data-cal-week');
      var info = null;
      for (var i = 0; i < calendar.length; i++) {
        if (calendar[i].week === week) { info = calendar[i]; break; }
      }
      if (!info) return;
      var inSpan = startIndex >= 0 && info.index >= startIndex && info.index < startIndex + span;
      var isConflict = inSpan && info.busy;
      var isStart = startIndex >= 0 && info.index === startIndex;

      cell.classList.toggle('is-busy', !!info.busy);
      cell.classList.toggle('is-conflict', isConflict);
      cell.classList.toggle('is-span', inSpan && !isConflict);
      cell.classList.toggle('is-start', isStart);
      if (cell.tagName === 'BUTTON') cell.setAttribute('aria-pressed', isStart ? 'true' : 'false');

      var flag = cell.querySelector('.cal-flag');
      if (flag) {
        flag.textContent = isConflict ? '冲突' : isStart ? '起始' : inSpan ? '在排' : info.busy ? '忙' : info.selectableAsStart ? '' : '仅排期';
      }
      var label = info.label + (info.busy ? '，已约满：' + info.busyReason : '，空闲') +
        (info.selectableAsStart ? '，可作为启动周' : '，不作为启动周');
      cell.setAttribute('aria-label', label);
    });

    var note = byId('calendarNote');
    if (!note) return;
    if (!res) {
      note.textContent = '正在核对 14 周忙闲档期…';
      note.classList.remove('is-bad');
      return;
    }
    var head = '已选区间：' + res.startWeekLabel + ' → ' + res.endWeekLabel + '（共 ' + res.totalWeeks + ' 周）';
    if (res.conflict.hasConflict) {
      note.textContent = head + ' · 撞上 ' + res.conflict.busyWeeks.length + ' 处忙碌档期，见右侧冲突说明';
      note.classList.add('is-bad');
    } else {
      note.textContent = head + ' · 期间均为空闲档期';
      note.classList.remove('is-bad');
    }
  };

  views.renderEstResult = function () {
    var S = LC.state;
    var host = byId('estResult');
    if (!host) return;
    var res = S.planResult;
    host.classList.toggle('is-pending', !!S.planPending);

    if (S.planError) {
      setHtml(host, '<div class="result-head"><span class="pill danger">测算失败</span></div>' +
        '<p class="conflict-msg">' + esc(S.planError.message || '排期测算请求失败') + '</p>' +
        '<button type="button" class="btn ghost sm" data-action="retry-plan">重新测算</button>');
      return;
    }

    if (!res) {
      setHtml(host,
        '<div class="result-head"><span class="pill">测算中…</span><span class="result-mode">正在请求排期与预算</span></div>' +
        '<dl class="result-stats"><div><dt>总周期</dt><dd>—</dd></div><div><dt>参考预算</dt><dd>—</dd></div><div><dt>启动 → 结束</dt><dd>—</dd></div></dl>');
      return;
    }

    var suggestion = LC.planner.findFeasibleStart(S.bootstrap.plannerCatalog.calendarWeeks, res.totalWeeks, res.startWeek);
    var head =
      '<div class="result-head"><span class="pill ' + (res.conflict.hasConflict ? 'danger' : 'ok') + '">' +
      (res.conflict.hasConflict ? '存在档期冲突' : '档期可行') + '</span>' +
      '<span class="result-mode">' + esc(res.modeLabel) + ' · ' + esc(res.scaleLabel) +
      (res.addonLabels.length ? ' · 附加模块 ' + res.addonLabels.length + ' 项' : '') + '</span></div>';

    var stats =
      '<dl class="result-stats">' +
      '<div><dt>总周期</dt><dd><b>' + esc(res.totalWeeks) + '</b> 周</dd></div>' +
      '<div><dt>参考预算</dt><dd class="range"><b>' + esc(res.budgetMinK) + 'k–' + esc(res.budgetMaxK) + 'k</b></dd></div>' +
      '<div><dt>启动 → 结束</dt><dd class="range">' + esc(res.startWeekLabel) + ' → ' + esc(res.endWeekLabel) + '</dd></div>' +
      '</dl>';

    var tail;
    if (res.conflict.hasConflict) {
      tail =
        '<div class="conflict-box" data-testid="est-conflict">' +
        '<p class="conflict-msg">' + esc(res.conflict.message) + '</p>' +
        '<ul class="conflict-list">' + res.conflict.busyWeeks.map(function (b) {
          return '<li>' + esc(b.label) + ' · ' + esc(b.reason) + '</li>';
        }).join('') + '</ul>' +
        (suggestion
          ? '<button type="button" class="btn warn sm" data-testid="est-shift" data-action="shift-plan" data-fkey="shift-plan">顺延至 ' +
            esc(suggestion.label) + '（最近可行档期）</button>'
          : '<p class="conflict-msg">14 周窗口内没有能容纳该周期的连续空闲档期，建议减少附加模块或拆成两期交付。</p>') +
        '</div>';
    } else {
      tail = '<p class="ok-box">所选区间内没有已约满的档期，可直接带入合作咨询单。</p>';
    }

    setHtml(host, head + stats + tail);
  };

  views.renderMilestones = function () {
    var S = LC.state;
    var host = byId('estMilestones');
    if (!host) return;
    var res = S.planResult;
    if (!res) {
      setHtml(host, '<li class="milestone"><div class="ms-phase">—</div><div class="ms-main"><p class="ms-title">正在生成分阶段里程碑…</p></div></li>');
      return;
    }
    setHtml(host, res.milestones.map(function (m) {
      return (
        '<li class="milestone"><div class="ms-phase">' + esc(m.phase) + '</div><div class="ms-main">' +
        '<p class="ms-title">' + esc(m.title) + '</p>' +
        '<p class="ms-range">' + esc(m.weekRangeLabel) + ' · ' + esc(m.weeks) + ' 周</p>' +
        '<p class="ms-deliver">交付：' + esc(m.deliverable) + '</p></div></li>'
      );
    }).join(''));
  };

  /* ---------- 8. 合作咨询 ---------- */
  views.renderAttached = function () {
    var S = LC.state;
    var host = byId('attachedCard');
    if (!host) return;
    var attached = S.attached;
    if (!attached) {
      host.hidden = true;
      host.innerHTML = '';
      return;
    }
    host.hidden = false;

    var res = attached.result;
    var titles = attached.comparedProjectIds.map(function (id) {
      var p = S.projectIndex[id];
      return p ? p.title : id;
    });
    var rows = [
      ['合作模式', res ? res.modeLabel : attached.plan.modeId],
      ['启动与周期', res ? res.startWeekLabel + ' 起，共 ' + res.totalWeeks + ' 周' : attached.plan.startWeek],
      ['参考预算', res ? res.budgetMinK + 'k–' + res.budgetMaxK + 'k' : '—'],
      ['附加模块', res && res.addonLabels.length ? res.addonLabels.join('、') : '未选择'],
      ['对比项目', titles.length ? titles.join(' / ') : '未选择']
    ];

    var stale = !util.samePlan(attached.plan, S.plan);
    var conflict = res && res.conflict && res.conflict.hasConflict;

    setHtml(
      host,
      '<div class="attached-head"><h3>已带入的方案</h3>' +
      '<div class="attached-actions">' +
      (stale ? '<button type="button" class="btn ghost sm" data-action="sync-attached" data-fkey="sync-attached">同步工作台最新方案</button>' : '') +
      '<button type="button" class="btn ghost sm" data-action="remove-attached" data-fkey="rm-attached">移除</button></div></div>' +
      '<ul class="attached-list">' + rows.map(function (r) {
        return '<li><b>' + esc(r[0]) + '</b><span>' + esc(r[1]) + '</span></li>';
      }).join('') + '</ul>' +
      (conflict ? '<p class="attached-note">该方案仍撞上忙碌档期，提交会被拦截；请先顺延档期并同步。</p>' : '') +
      (stale ? '<p class="attached-note">工作台方案已变更，当前带入的仍是变更前的快照。</p>' : '')
    );
  };

  views.renderFormState = function () {
    var S = LC.state;
    var errors = S.fieldErrors || {};
    var map = [
      { id: 'errName', input: 'contactName', key: 'name' },
      { id: 'errEmail', input: 'contactEmail', key: 'email' },
      { id: 'errMessage', input: 'contactMessage', key: 'message' }
    ];
    map.forEach(function (row) {
      var node = byId(row.id);
      var input = byId(row.input);
      var message = errors[row.key];
      if (node) {
        node.hidden = !message;
        node.textContent = message || '';
      }
      if (input) {
        input.classList.toggle('is-invalid', !!message);
        input.setAttribute('aria-invalid', message ? 'true' : 'false');
      }
    });

    var counter = byId('msgCounter');
    if (counter) {
      var len = (S.draft.message || '').trim().length;
      counter.textContent = len + ' / 500';
      counter.classList.toggle('is-bad', len > 500);
    }

    var box = byId('contactError');
    if (box) {
      if (!S.formError) {
        box.hidden = true;
        box.innerHTML = '';
        box.classList.remove('is-retry');
      } else {
        box.hidden = false;
        box.classList.toggle('is-retry', !!S.formError.retryable);
        box.innerHTML = '<span>' + esc(S.formError.message) + '</span>' +
          (S.formError.action === 'shift-attached'
            ? '<button type="button" class="btn warn sm" data-action="fix-attached" data-fkey="fix-attached">顺延档期并同步方案</button>'
            : '') +
          (S.formError.action === 'retry'
            ? '<button type="button" class="btn warn sm" data-action="retry-submit" data-fkey="retry-submit">立即重试</button>'
            : '');
      }
    }

    var submit = byId('contactSubmit');
    var status = byId('contactStatus');
    if (submit) {
      var busy = S.submitState === 'submitting' || S.submitState === 'retrying';
      submit.disabled = busy;
      submit.setAttribute('aria-busy', busy ? 'true' : 'false');
      submit.textContent = busy ? (S.submitState === 'retrying' ? '网关繁忙，正在重试…' : '正在提交…') : '提交合作咨询单';
    }
    if (status) {
      status.textContent = S.submitState === 'retrying'
        ? '已保留你填写的内容，稍候自动重试'
        : S.submitState === 'submitting' ? '正在生成回执…' : '';
    }
  };

  views.renderReceipt = function () {
    var S = LC.state;
    var host = byId('contactReceipt');
    if (!host) return;
    var receipt = S.receipt;
    if (!receipt) {
      host.hidden = true;
      host.innerHTML = '';
      return;
    }
    host.hidden = false;
    var copied = S.copyState === 'done';
    setHtml(
      host,
      '<div class="receipt-head"><div><p class="receipt-meta">回执单号</p><p class="receipt-id">' + esc(receipt.inquiryId) + '</p></div>' +
      '<button type="button" class="btn ghost sm" data-testid="contact-copy" data-action="copy-receipt" data-fkey="copy">' +
      (copied ? '已复制' : '复制回执摘要') + '</button></div>' +
      '<p class="receipt-meta">受理时间 ' + esc(receipt.receivedAt) + ' · 收件顾问 ' + esc(receipt.recipientEmail) + '</p>' +
      '<pre class="receipt-pre" id="receiptPre">' + esc(receipt.formattedSummary) + '</pre>' +
      '<div class="receipt-actions">' +
      (copied ? '<span class="copy-state">已复制到剪贴板，可直接粘贴留底。</span>' : '') +
      (S.copyState === 'manual' ? '<span class="copy-state">浏览器限制自动写入剪贴板，已选中摘要，请按 Ctrl+C 复制。</span>' : '') +
      '</div>'
    );
  };

  /* ---------- 9. 头部 ---------- */
  views.renderHeader = function () {
    var S = LC.state;
    var history = LC.history;
    var undo = document.querySelector("[data-testid='workbench-undo']");
    var redo = document.querySelector("[data-testid='workbench-redo']");
    if (undo) {
      undo.disabled = !history.canUndo();
      undo.title = history.canUndo() ? '撤销：' + history.peekUndo() : '没有可撤销的工作台操作';
    }
    if (redo) {
      redo.disabled = !history.canRedo();
      redo.title = history.canRedo() ? '重做：' + history.peekRedo() : '没有可重做的工作台操作';
    }
    var toggle = document.querySelector("[data-testid='theme-toggle']");
    var label = byId('themeLabel');
    var dark = S.theme === 'dark';
    document.documentElement.setAttribute('data-theme', S.theme);
    if (toggle) {
      toggle.setAttribute('aria-pressed', dark ? 'true' : 'false');
      toggle.setAttribute('aria-label', dark ? '切换到浅色主题' : '切换到深色主题');
    }
    if (label) label.textContent = dark ? '浅色' : '深色';
  };

  LC.views = views;
})(window);

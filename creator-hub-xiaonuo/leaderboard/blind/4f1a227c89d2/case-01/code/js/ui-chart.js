/* =====================================================================
   ui-chart.js —— 原生 <svg> 多维能力对比图（零外部图表库依赖）
   设计约束：
     1. 只用 SVG 基础图元（polygon / line / circle / text），不引任何 CDN；
     2. 4 条轴固定在正上 / 正右 / 正下 / 正左，轴标题统一放在极坐标外圈，
        并按象限定 text-anchor，确保任意数量方案叠加都不会出现文字重叠；
     3. 颜色全部走 CSS 变量，深浅色主题切换时图表自动跟随，无需重绘；
     4. 刻度数字沿 45° 对角线排布（数据多边形顶点只落在四条主轴上），
        进一步避开任何标签占位。
   ===================================================================== */
(function (global) {
  'use strict';

  var Linche = global.Linche || (global.Linche = {});
  var SVG_NS = 'htt<REDACTED_PATH>';

  var VIEW_W = 620;
  var VIEW_H = 440;
  var CX = 310;
  var CY = 206;
  var R = 136;          // 外圈半径
  var LR = 174;         // 轴标题外圈半径
  var AXIS_DEG = [-90, 0, 90, 180];
  var RINGS = [0.25, 0.5, 0.75, 1];

  var SERIES = ['var(--chart-1)', 'var(--chart-2)', 'var(--chart-3)'];
  var SERIES_FILL = ['var(--chart-1-fill)', 'var(--chart-2-fill)', 'var(--chart-3-fill)'];

  function el(tag, attrs) {
    var node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        if (k === 'text') node.textContent = attrs[k];
        else node.setAttribute(k, attrs[k]);
      });
    }
    return node;
  }

  function polar(deg, dist) {
    var rad = (deg * Math.PI) / 180;
    return { x: CX + dist * Math.cos(rad), y: CY + dist * Math.sin(rad) };
  }

  function round(n) { return Math.round(n * 100) / 100; }

  /**
   * 渲染多维对比雷达图。
   * @param {SVGElement} svg   目标 <svg>
   * @param {Array} projects    [{ id, title, axes:[string], metricList:[{axis,score}] }]
   */
  function renderRadar(svg, projects) {
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    svg.setAttribute('viewBox', '0 0 ' + VIEW_W + ' ' + VIEW_H);
    svg.setAttribute('preserveAspectRatio', 'xMidYMid meet');
    svg.setAttribute('role', 'img');

    var list = (projects || []).slice(0, 3);
    var axes = list.length && list[0].metricList ? list[0].metricList.map(function (m) { return m.axis; }) : [];
    svg.setAttribute('aria-label', '多维能力对比雷达图：' +
      (list.map(function (p) { return p.title; }).join('、') || '暂无数据') +
      '，共 ' + axes.length + ' 个维度');

    /* --- 背景底板 --- */
    svg.appendChild(el('rect', { x: 0, y: 0, width: VIEW_W, height: VIEW_H, fill: 'none' }));

    /* --- 网格：四层同心四边形 --- */
    RINGS.forEach(function (ratio, idx) {
      var pts = AXIS_DEG.map(function (deg) {
        var p = polar(deg, R * ratio);
        return round(p.x) + ',' + round(p.y);
      }).join(' ');
      svg.appendChild(el('polygon', {
        points: pts,
        fill: idx === 0 ? 'var(--surface-2)' : 'none',
        stroke: 'var(--chart-grid)',
        'stroke-width': idx === RINGS.length - 1 ? 1.4 : 1,
        'stroke-linejoin': 'round'
      }));
    });

    /* --- 轴线 --- */
    AXIS_DEG.forEach(function (deg) {
      var p = polar(deg, R);
      svg.appendChild(el('line', {
        x1: CX, y1: CY, x2: round(p.x), y2: round(p.y),
        stroke: 'var(--chart-grid)', 'stroke-width': 1
      }));
    });

    /* --- 刻度：沿 45° 对角线，避开四条主轴上的数据顶点 --- */
    RINGS.forEach(function (ratio, idx) {
      var d = R * ratio;
      var p = { x: CX + d * Math.SQRT1_2 + 5, y: CY - d * Math.SQRT1_2 + 4 };
      svg.appendChild(el('text', {
        x: round(p.x), y: round(p.y),
        'font-size': 10,
        fill: 'var(--muted-2)',
        stroke: 'var(--surface)',
        'stroke-width': 3,
        'paint-order': 'stroke',
        'stroke-linejoin': 'round',
        'font-family': 'var(--font-sans)',
        text: String(Math.round(ratio * 100))
      }));
    });

    /* --- 数据多边形 --- */
    list.forEach(function (proj, idx) {
      var color = SERIES[idx % SERIES.length];
      var fill = SERIES_FILL[idx % SERIES_FILL.length];
      var pts = [];
      AXIS_DEG.forEach(function (deg, i) {
        var score = 0;
        if (proj.metricList && proj.metricList[i]) score = Number(proj.metricList[i].score) || 0;
        var p = polar(deg, R * Math.max(0, Math.min(100, score)) / 100);
        pts.push({ x: p.x, y: p.y });
      });
      svg.appendChild(el('polygon', {
        points: pts.map(function (p) { return round(p.x) + ',' + round(p.y); }).join(' '),
        fill: fill,
        stroke: color,
        'stroke-width': 2.2,
        'stroke-linejoin': 'round'
      }));
      pts.forEach(function (p) {
        svg.appendChild(el('circle', {
          cx: round(p.x), cy: round(p.y), r: 3.4,
          fill: color, stroke: 'var(--surface)', 'stroke-width': 1.4
        }));
      });
    });

    /* --- 轴标题：按象限定对齐，杜绝相互重叠 --- */
    var anchorMap = { '-90': 'middle', '0': 'start', '90': 'middle', '180': 'end' };
    AXIS_DEG.forEach(function (deg, i) {
      var p = polar(deg, LR);
      svg.appendChild(el('text', {
        x: round(p.x), y: round(p.y),
        'font-size': 13.5,
        'text-anchor': anchorMap[String(deg)],
        'dominant-baseline': 'middle',
        fill: 'var(--muted)',
        'font-family': 'var(--font-sans)',
        text: axes[i] || ''
      }));
    });

    /* --- 中心轴心 --- */
    svg.appendChild(el('circle', { cx: CX, cy: CY, r: 2.4, fill: 'var(--chart-grid)' }));
  }

  Linche.Chart = {
    renderRadar: renderRadar,
    SERIES: SERIES,
    SERIES_FILL: SERIES_FILL
  };
})(window);

/* ===========================================================
   chart.js · 原生 SVG 图表层（零图表库依赖）
   职责：在给定的 <svg> 内绘制多维能力雷达对比图。
   设计要点：
   1. viewBox 固定 560×430，等比缩放自适应容器；
   2. 四个轴分别落在上/右/下/左，标签按角度选用 text-anchor 与
      基线对齐方式，从几何上保证零文字重叠；
   3. 系列颜色通过 CSS 变量（--s0/--s1/--s2）继承深浅主题；
   4. 标尺刻度 25/50/75/100 沿顶轴内侧标注，弱化处理不与数据冲突。
   =========================================================== */
(function (global) {
  "use strict";

  var LH = (global.LH = global.LH || {});
  var SVG_NS = "htt<REDACTED_PATH>";

  var W = 560, H = 430, CX = 280, CY = 208, R = 132;

  function el(name, attrs) {
    var node = document.createElementNS(SVG_NS, name);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        node.setAttribute(k, String(attrs[k]));
      });
    }
    return node;
  }

  /* 四轴固定角度：上 / 右 / 下 / 左 */
  var ANGLES = [-90, 0, 90, 180];

  function polar(angleDeg, radius) {
    var rad = (angleDeg * Math.PI) / 180;
    return { x: CX + Math.cos(rad) * radius, y: CY + Math.sin(rad) * radius };
  }

  /* 依据角度决定标签锚点，保证标签永不越界或互相重叠 */
  function labelAttrs(angleDeg) {
    if (angleDeg === -90) return { x: CX, y: CY - R - 20, anchor: "middle", baseline: "auto" };
    if (angleDeg === 90) return { x: CX, y: CY + R + 26, anchor: "middle", baseline: "auto" };
    if (angleDeg === 0) return { x: CX + R + 14, y: CY + 4, anchor: "start", baseline: "middle" };
    return { x: CX - R - 14, y: CY + 4, anchor: "end", baseline: "middle" };
  }

  /* series: [{ label, values:[n0..n3] }] → 在 svgEl 内整体重绘 */
  function renderRadar(svgEl, axes, series) {
    while (svgEl.firstChild) svgEl.removeChild(svgEl.firstChild);
    svgEl.setAttribute("viewBox", "0 0 " + W + " " + H);

    var title = el("title", {});
    title.textContent = "多维能力雷达对比图：" + axes.join(" / ");
    svgEl.appendChild(title);

    /* 同心刻度环 25/50/75/100 */
    [25, 50, 75, 100].forEach(function (v) {
      var pts = [];
      ANGLES.forEach(function (a) {
        var p = polar(a, (R * v) / 100);
        pts.push(p.x.toFixed(1) + "," + p.y.toFixed(1));
      });
      svgEl.appendChild(el("polygon", {
        points: pts.join(" "),
        "class": "radar-grid-ring",
        "aria-hidden": "true"
      }));
    });

    /* 轴线 + 轴标签 + 顶轴刻度数字 */
    ANGLES.forEach(function (a, i) {
      var p = polar(a, R);
      svgEl.appendChild(el("line", {
        x1: CX, y1: CY, x2: p.x.toFixed(1), y2: p.y.toFixed(1),
        "class": "radar-spoke", "aria-hidden": "true"
      }));

      var lp = labelAttrs(a);
      var label = el("text", {
        x: lp.x, y: lp.y,
        "text-anchor": lp.anchor,
        "dominant-baseline": lp.baseline,
        "class": "radar-axis-label"
      });
      label.textContent = axes[i] || "";
      svgEl.appendChild(label);
    });

    [25, 50, 75, 100].forEach(function (v) {
      var t = el("text", {
        x: CX + 5, y: CY - (R * v) / 100 + 3,
        "class": "radar-tick", "text-anchor": "start", "aria-hidden": "true"
      });
      t.textContent = String(v);
      svgEl.appendChild(t);
    });

    /* 数据多边形 + 顶点 */
    (series || []).forEach(function (s, si) {
      var cls = "radar-poly radar-s" + (si % 3);
      var pts = [];
      (s.values || []).forEach(function (v, i) {
        var val = Math.max(0, Math.min(100, Number(v) || 0));
        var p = polar(ANGLES[i], (R * val) / 100);
        pts.push(p);
      });
      if (pts.length) {
        svgEl.appendChild(el("polygon", {
          points: pts.map(function (p) { return p.x.toFixed(1) + "," + p.y.toFixed(1); }).join(" "),
          "class": cls
        }));
        pts.forEach(function (p) {
          svgEl.appendChild(el("circle", {
            cx: p.x.toFixed(1), cy: p.y.toFixed(1), r: 3,
            "class": "radar-dot " + cls
          }));
        });
      }
    });
  }

  LH.chart = { renderRadar: renderRadar };
})(typeof window !== "undefined" ? window : globalThis);

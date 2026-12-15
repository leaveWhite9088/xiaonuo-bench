/* ==========================================================================
 * charts.js · 零依赖原生 SVG 多维对比图
 * --------------------------------------------------------------------------
 * 只做一件事：把 2–3 个项目的 metricList（各维度 0–100 分）渲染为雷达图。
 * 不依赖任何图表库；所有轴线、网格、多边形均由字符串模板计算生成。
 * 文字锚点按象限分别设置 text-anchor / dominant-baseline，保证不重叠。
 * ========================================================================== */
(function (global) {
  "use strict";

  var SERIES_COLORS = ["#2f8f7a", "#c1703f", "#7477c9"];

  function escapeXml(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&apos;");
  }

  function pointAt(cx, cy, radius, angle) {
    return [cx + Math.cos(angle) * radius, cy + Math.sin(angle) * radius];
  }

  function fixed(value) {
    return Math.round(value * 100) / 100;
  }

  /**
   * @param {Array} projects 项目摘要数组（含 radarAxes 与 metricList）
   * @returns {string} 完整 <svg> 字符串
   */
  function radarChart(projects) {
    var list = Array.isArray(projects) ? projects : [];
    if (list.length === 0) return "";

    var axes = list[0].radarAxes || (list[0].metricList || []).map(function (item) { return item.axis; });
    var axisCount = axes.length || 4;
    var width = 700;
    var height = 430;
    var cx = 350;
    var cy = 215;
    var radius = 155;
    var startAngle = -Math.PI / 2;
    var step = (Math.PI * 2) / axisCount;
    var levels = [0.25, 0.5, 0.75, 1];

    var parts = [];
    parts.push(
      '<svg class="radar-svg" data-testid="compare-chart" viewBox="0 0 ' + width + ' ' + height +
      '" role="img" preserveAspectRatio="xMidYMid meet" aria-label="' +
      escapeXml(list.length + " 个方案在 " + axes.join("、") + " 等 " + axisCount + " 个维度上的雷达对比图") + '">'
    );

    /* —— 网格底盘 —— */
    for (var li = 0; li < levels.length; li++) {
      var levelRadius = radius * levels[li];
      var ringPoints = [];
      for (var ai = 0; ai < axisCount; ai++) {
        var p = pointAt(cx, cy, levelRadius, startAngle + step * ai);
        ringPoints.push(fixed(p[0]) + "," + fixed(p[1]));
      }
      parts.push(
        '<polygon class="' + (li === levels.length - 1 ? "radar-grid-fill" : "radar-grid-line") + '" points="' +
        ringPoints.join(" ") + '"></polygon>'
      );
    }

    /* —— 轴线与刻度 —— */
    for (var a = 0; a < axisCount; a++) {
      var angle = startAngle + step * a;
      var edge = pointAt(cx, cy, radius, angle);
      parts.push('<line class="radar-axis-line" x1="' + cx + '" y1="' + cy + '" x2="' + fixed(edge[0]) + '" y2="' + fixed(edge[1]) + '"></line>');
    }
    for (var lv = 1; lv <= 4; lv++) {
      var tickY = cy - radius * (lv / 4);
      parts.push('<text class="radar-level-label" x="' + (cx + 7) + '" y="' + fixed(tickY + 3) + '">' + (lv * 25) + '</text>');
    }

    /* —— 各项目系列 —— */
    list.forEach(function (project, index) {
      var color = SERIES_COLORS[index % SERIES_COLORS.length];
      var points = [];
      var dots = [];
      for (var i = 0; i < axisCount; i++) {
        var axisName = axes[i];
        var score = 0;
        if (project.metrics && typeof project.metrics[axisName] === "number") {
          score = project.metrics[axisName];
        } else if (Array.isArray(project.metricList)) {
          var found = project.metricList.filter(function (item) { return item.axis === axisName; })[0];
          score = found ? found.score : 0;
        }
        score = Math.max(0, Math.min(100, score));
        var pt = pointAt(cx, cy, radius * (score / 100), startAngle + step * i);
        points.push(fixed(pt[0]) + "," + fixed(pt[1]));
        dots.push('<circle class="radar-dot" cx="' + fixed(pt[0]) + '" cy="' + fixed(pt[1]) + '" r="3.4" fill="' + color + '"></circle>');
      }
      parts.push(
        '<g data-series-id="' + escapeXml(project.id) + '">' +
        '<polygon class="radar-series" points="' + points.join(" ") + '" fill="' + color + '" stroke="' + color + '"></polygon>' +
        dots.join("") +
        "</g>"
      );
    });

    /* —— 维度文字：四象限分别锚定，避免重叠 —— */
    for (var axisIndex = 0; axisIndex < axisCount; axisIndex++) {
      var labelAngle = startAngle + step * axisIndex;
      var lx = cx + Math.cos(labelAngle) * (radius + 28);
      var ly = cy + Math.sin(labelAngle) * (radius + 28);
      var anchor = "middle";
      var baseline = "middle";
      if (Math.cos(labelAngle) > 0.3) anchor = "start";
      else if (Math.cos(labelAngle) < -0.3) anchor = "end";
      if (anchor === "middle") {
        if (Math.sin(labelAngle) < 0) { ly -= 2; baseline = "auto"; }
        else { ly += 2; baseline = "hanging"; }
      }
      parts.push(
        '<text class="radar-axis-label" x="' + fixed(lx) + '" y="' + fixed(ly) + '" text-anchor="' + anchor +
        '" dominant-baseline="' + baseline + '">' + escapeXml(axes[axisIndex]) + "</text>"
      );
    }

    parts.push("</svg>");
    return parts.join("");
  }

  function seriesColor(index) {
    return SERIES_COLORS[index % SERIES_COLORS.length];
  }

  global.LincheCharts = {
    radarChart: radarChart,
    seriesColor: seriesColor,
    escapeXml: escapeXml
  };
})(window);

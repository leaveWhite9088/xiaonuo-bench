(function () {
  "use strict";

  var API = window.LincheMockAPI;
  var STORAGE_KEY = "linche-consultant-workbench-v1";
  var SCROLL_KEY = "linche-catalog-scroll-v1";
  var $ = function (id) { return document.getElementById(id); };
  var saved = readStorage();
  var state = {
    bootstrap: null,
    catalog: null,
    filters: Object.assign({ query: "", category: "all", sortBy: "featured", favoritesOnly: false }, saved.filters || {}),
    favorites: new Set(Array.isArray(saved.favorites) ? saved.favorites : []),
    compareIds: Array.isArray(saved.compareIds) ? saved.compareIds.slice(0, 3) : [],
    plan: saved.plan || null,
    planResult: null,
    theme: saved.theme === "dark" || saved.theme === "light" ? saved.theme : (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"),
    draft: Object.assign({ name: "", email: "", message: "" }, saved.draft || {}),
    intake: saved.intake || null,
    receipt: null,
    route: null,
    canGoBack: false,
    submitting: false,
    composing: false,
    past: [],
    future: []
  };
  var projectDirectory = new Map();
  var toastTimer = null;
  var searchTimer = null;
  var tocFrame = null;

  function readStorage() {
    try { return JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}") || {}; }
    catch (_error) { return {}; }
  }

  function persist() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify({
        filters: state.filters,
        favorites: Array.from(state.favorites),
        compareIds: state.compareIds,
        plan: state.plan,
        theme: state.theme,
        draft: state.draft,
        intake: state.intake
      }));
    } catch (_error) {}
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>'"]/g, function (char) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" }[char];
    });
  }

  function clone(value) { return JSON.parse(JSON.stringify(value)); }
  function sameJson(a, b) { return JSON.stringify(a) === JSON.stringify(b); }
  function isAbort(error) { return error && (error.name === "AbortError" || error.code === "ABORTED"); }

  function createChannel() {
    var seq = 0;
    var controller = null;
    return {
      begin: function () {
        if (controller) controller.abort();
        controller = new AbortController();
        seq += 1;
        return { seq: seq, signal: controller.signal };
      },
      current: function (ticket) { return ticket.seq === seq; }
    };
  }

  var catalogChannel = createChannel();
  var detailChannel = createChannel();
  var planChannel = createChannel();

  function showToast(message, icon) {
    clearTimeout(toastTimer);
    $("toast-message").textContent = message;
    $("toast-icon").textContent = icon || "✓";
    $("toast").hidden = false;
    toastTimer = setTimeout(function () { $("toast").hidden = true; }, 2600);
  }

  function applyTheme() {
    document.documentElement.dataset.theme = state.theme;
    $("theme-label").textContent = state.theme === "dark" ? "浅色" : "深色";
    $("theme-toggle").setAttribute("aria-label", state.theme === "dark" ? "切换到浅色主题" : "切换到深色主题");
    var meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.content = state.theme;
  }

  function renderProfile() {
    var profile = state.bootstrap.profile;
    document.title = profile.name + " · " + profile.title;
    $("hero-title-role").textContent = profile.title;
    $("hero-title").textContent = profile.tagline;
    $("hero-bio").textContent = profile.bio;
    $("hero-metrics").innerHTML = profile.metrics.map(function (metric) {
      return "<div><dt>" + escapeHtml(metric.label) + "</dt><dd>" + escapeHtml(metric.value) + "</dd></div>";
    }).join("");
    $("demo-notice").textContent = profile.demoNotice;
    $("demo-email").textContent = profile.contactEmail + " · " + profile.contactEmailNote;
    $("contact-email-link").textContent = profile.contactEmail;
    $("contact-email-link").href = "mailto:" + profile.contactEmail;
    $("contact-email-note").textContent = profile.contactEmailNote;
  }

  function renderFilterControls() {
    $("category-filter").innerHTML = state.bootstrap.categories.map(function (category) {
      var active = state.filters.category === category.id;
      return '<button type="button" data-testid="category-option" data-category="' + escapeHtml(category.id) + '" aria-pressed="' + active + '">' + escapeHtml(category.label) + "</button>";
    }).join("");
    $("sort-control").innerHTML = state.bootstrap.sortOptions.map(function (option) {
      return '<option value="' + escapeHtml(option.id) + '">' + escapeHtml(option.label) + "</option>";
    }).join("");
    $("sort-control").value = state.filters.sortBy;
    $("search-input").value = state.filters.query;
    $("favorite-filter").setAttribute("aria-pressed", String(state.filters.favoritesOnly));
    updateSearchClear();
    updateFavoriteCount();
  }

  function catalogParams() {
    return {
      query: state.filters.query,
      category: state.filters.category,
      sortBy: state.filters.sortBy,
      favoritesOnly: state.filters.favoritesOnly,
      favoriteIds: Array.from(state.favorites),
      _broadHint: true
    };
  }

  async function loadCatalog() {
    var ticket = catalogChannel.begin();
    $("result-stage").classList.add("is-loading");
    $("project-list").setAttribute("aria-busy", "true");
    $("article-list").setAttribute("aria-busy", "true");
    $("query-status").textContent = "正在检索本地档案…";
    try {
      var data = await API.queryCatalog(catalogParams(), { signal: ticket.signal });
      if (!catalogChannel.current(ticket)) return;
      state.catalog = data;
      data.projects.forEach(function (project) { projectDirectory.set(project.id, project); });
      renderCatalog();
    } catch (error) {
      if (isAbort(error) || !catalogChannel.current(ticket)) return;
      $("query-status").textContent = "检索未完成 · 请重试";
      showToast(error.message || "档案检索失败，请重试。", "!");
    } finally {
      if (catalogChannel.current(ticket)) {
        $("result-stage").classList.remove("is-loading");
        $("project-list").setAttribute("aria-busy", "false");
        $("article-list").setAttribute("aria-busy", "false");
      }
    }
  }

  function projectCard(project) {
    var favorited = state.favorites.has(project.id);
    var compared = state.compareIds.indexOf(project.id) !== -1;
    return '<article class="project-card" data-testid="project-card" data-id="' + escapeHtml(project.id) + '">' +
      '<div class="project-card-top"><span class="project-category">' + escapeHtml(project.categoryLabel) + '</span><span class="project-date">' + escapeHtml(project.date) + '</span>' +
      '<button type="button" class="favorite-btn" data-testid="favorite-btn" data-favorite-id="' + escapeHtml(project.id) + '" aria-pressed="' + favorited + '" data-favorited="' + favorited + '" aria-label="' + (favorited ? "取消收藏" : "收藏") + escapeHtml(project.title) + '"><svg viewBox="0 0 20 20" aria-hidden="true"><path d="m10 2.8 2.2 4.5 5 .7-3.6 3.5.9 5-4.5-2.3-4.5 2.3.9-5L2.8 8l5-.7Z"/></svg></button></div>' +
      '<button type="button" class="project-open" data-testid="project-open" data-open-project="' + escapeHtml(project.id) + '"><h3>' + escapeHtml(project.title) + '</h3></button>' +
      '<p class="project-summary">' + escapeHtml(project.summary) + '</p>' +
      '<div class="tag-list">' + project.tags.map(function (tag) { return "<span>" + escapeHtml(tag) + "</span>"; }).join("") + '</div>' +
      '<div class="project-card-bottom"><span class="depth-indicator">复杂度 ' + escapeHtml(project.depthScore) + '<i style="--depth:' + Number(project.depthScore) + '%"></i></span>' +
      '<button type="button" class="compare-toggle" data-testid="compare-toggle" data-compare-id="' + escapeHtml(project.id) + '" aria-pressed="' + compared + '" data-compared="' + compared + '">' + (compared ? "已加入" : "对比") + '</button></div></article>';
  }

  function articleCard(article, index) {
    return '<article class="article-card" data-testid="article-card" data-id="' + escapeHtml(article.id) + '">' +
      '<div class="article-index">' + String(index + 1).padStart(2, "0") + '<span>FIELD NOTE</span></div>' +
      '<button type="button" class="article-open" data-testid="article-open" data-open-article="' + escapeHtml(article.id) + '"><h3>' + escapeHtml(article.title) + '</h3><p>' + escapeHtml(article.summary) + '</p></button>' +
      '<div class="article-meta"><span>' + escapeHtml(article.date) + '</span><span>' + escapeHtml(article.readingMinutes) + ' MIN READ</span><span>' + escapeHtml(article.tocCount) + ' 个章节</span></div>' +
      '<span class="article-arrow" aria-hidden="true">→</span></article>';
  }

  function renderCatalog() {
    if (!state.catalog) return;
    var projects = state.catalog.projects;
    var articles = state.catalog.articles;
    $("project-list").innerHTML = projects.map(projectCard).join("");
    $("article-list").innerHTML = articles.length ? articles.map(articleCard).join("") : '<p class="notes-empty">当前条件下没有匹配的手记；项目结果仍保留在上方。</p>';
    var empty = projects.length + articles.length === 0;
    $("empty-state").hidden = !empty;
    $("project-list").hidden = empty;
    $("article-list").hidden = empty;
    if (empty) {
      $("empty-copy").textContent = state.filters.favoritesOnly && state.favorites.size === 0
        ? "你还没有收藏项目。关闭“只看收藏”，或先收藏一份感兴趣的方案。"
        : "可以删掉一个关键词，或回到全部方向继续浏览。";
    }
    $("query-status").textContent = "匹配 " + projects.length + " 份方案 / " + articles.length + " 篇手记";
    updateFavoriteCount();
    renderCompareBar();
  }

  function updateFavoriteCount() { $("favorite-count").textContent = state.favorites.size; }
  function updateSearchClear() { $("search-clear").hidden = !state.filters.query; }

  function queueSearch() {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(loadCatalog, 170);
  }

  function resetFilters() {
    state.filters = { query: "", category: "all", sortBy: "featured", favoritesOnly: false };
    $("search-input").value = "";
    $("sort-control").value = "featured";
    $("favorite-filter").setAttribute("aria-pressed", "false");
    renderFilterControls();
    persist();
    loadCatalog();
  }

  function workSnapshot() { return { compareIds: clone(state.compareIds), plan: clone(state.plan) }; }

  function commitWork(label, nextWork) {
    if (!state.plan || sameJson(workSnapshot(), nextWork)) return;
    state.past.push({ work: workSnapshot(), label: label });
    if (state.past.length > 50) state.past.shift();
    state.future = [];
    applyWork(nextWork);
    persist();
    renderWork();
    evaluatePlan();
  }

  function applyWork(work) {
    state.compareIds = clone(work.compareIds);
    state.plan = clone(work.plan);
  }

  function renderWork() {
    $("undo-btn").disabled = state.past.length === 0;
    $("redo-btn").disabled = state.future.length === 0;
    renderCompareBar();
    syncPlannerControls();
    if (state.catalog) {
      var cards = $("project-list").querySelectorAll("[data-testid='project-card']");
      cards.forEach(function (card) {
        var button = card.querySelector("[data-compare-id]");
        var selected = state.compareIds.indexOf(button.dataset.compareId) !== -1;
        button.setAttribute("aria-pressed", String(selected));
        button.dataset.compared = String(selected);
        button.textContent = selected ? "已加入" : "对比";
      });
    }
    if ($("compare-dialog").open) renderComparePanel();
  }

  function undoWork() {
    if (!state.past.length) return;
    var entry = state.past.pop();
    state.future.push({ work: workSnapshot(), label: entry.label });
    applyWork(entry.work);
    persist();
    renderWork();
    evaluatePlan();
    showToast("已撤销：" + entry.label, "↶");
  }

  function redoWork() {
    if (!state.future.length) return;
    var entry = state.future.pop();
    state.past.push({ work: workSnapshot(), label: entry.label });
    applyWork(entry.work);
    persist();
    renderWork();
    evaluatePlan();
    showToast("已重做：" + entry.label, "↷");
  }

  function toggleCompare(id) {
    var next = workSnapshot();
    var index = next.compareIds.indexOf(id);
    if (index === -1) {
      if (next.compareIds.length >= 3) {
        showToast("最多同时对比 3 份方案，请先移除一份。", "!");
        return;
      }
      next.compareIds.push(id);
      commitWork("加入对比项目", next);
      showToast("已加入对比篮");
    } else {
      next.compareIds.splice(index, 1);
      commitWork("移除对比项目", next);
    }
  }

  function comparedProjects() {
    return state.compareIds.map(function (id) { return projectDirectory.get(id); }).filter(Boolean);
  }

  function renderCompareBar() {
    var hasItems = state.compareIds.length > 0;
    $("compare-bar").hidden = !hasItems;
    document.body.classList.toggle("has-compare-bar", hasItems && !state.route);
    $("compare-count").textContent = state.compareIds.length + " / 3";
    $("compare-open").disabled = !hasItems;
    $("compare-chips").innerHTML = state.compareIds.map(function (id) {
      var project = projectDirectory.get(id);
      return '<span class="compare-chip" title="' + escapeHtml(project ? project.title : id) + '"><span>' + escapeHtml(project ? project.title : "已选项目") + '</span><button type="button" data-remove-compare="' + escapeHtml(id) + '" aria-label="移除 ' + escapeHtml(project ? project.title : id) + '">×</button></span>';
    }).join("");
  }

  function svgPoint(cx, cy, radius, index, total) {
    var angle = -Math.PI / 2 + index * Math.PI * 2 / total;
    return [cx + Math.cos(angle) * radius, cy + Math.sin(angle) * radius];
  }

  function pointsString(points) { return points.map(function (point) { return point[0].toFixed(1) + "," + point[1].toFixed(1); }).join(" "); }

  function renderRadar(projects) {
    if (!projects.length) {
      $("compare-chart").innerHTML = '<text x="400" y="210" text-anchor="middle" fill="currentColor">请先加入至少一份项目</text>';
      return;
    }
    var axes = projects[0].radarAxes;
    var cx = 275;
    var cy = 211;
    var radius = 126;
    var styles = getComputedStyle(document.documentElement);
    var gridColor = styles.getPropertyValue("--line").trim();
    var textColor = styles.getPropertyValue("--muted").trim();
    var colors = document.documentElement.dataset.theme === "dark" ? ["#96b2ff", "#77c7ad", "#f0aa88"] : ["#2456d8", "#13806a", "#b95835"];
    var html = "";
    [25, 50, 75, 100].forEach(function (level) {
      var points = axes.map(function (_axis, index) { return svgPoint(cx, cy, radius * level / 100, index, axes.length); });
      html += '<polygon points="' + pointsString(points) + '" fill="none" stroke="' + gridColor + '" stroke-width="1"/>';
    });
    axes.forEach(function (axis, index) {
      var end = svgPoint(cx, cy, radius, index, axes.length);
      var label = svgPoint(cx, cy, radius + 39, index, axes.length);
      var anchor = index === 1 ? "start" : (index === 3 ? "end" : "middle");
      html += '<line x1="' + cx + '" y1="' + cy + '" x2="' + end[0] + '" y2="' + end[1] + '" stroke="' + gridColor + '"/>';
      html += '<text x="' + label[0] + '" y="' + (label[1] + 4) + '" text-anchor="' + anchor + '" fill="' + textColor + '" font-size="13" font-family="sans-serif">' + escapeHtml(axis) + '</text>';
    });
    projects.forEach(function (project, projectIndex) {
      var points = axes.map(function (axis, index) {
        var score = Number(project.metrics[axis]) || 0;
        return svgPoint(cx, cy, radius * score / 100, index, axes.length);
      });
      html += '<polygon points="' + pointsString(points) + '" fill="' + colors[projectIndex] + '" fill-opacity=".12" stroke="' + colors[projectIndex] + '" stroke-width="2.4" stroke-linejoin="round"/>';
      points.forEach(function (point) { html += '<circle cx="' + point[0] + '" cy="' + point[1] + '" r="3.3" fill="' + colors[projectIndex] + '"/>'; });
      var legendY = 135 + projectIndex * 72;
      var shortTitle = project.title.length > 12 ? project.title.slice(0, 12) + "…" : project.title;
      html += '<circle cx="520" cy="' + (legendY - 4) + '" r="5" fill="' + colors[projectIndex] + '"/>';
      html += '<text x="536" y="' + legendY + '" fill="' + textColor + '" font-size="11" font-family="sans-serif">方案 ' + (projectIndex + 1) + '</text>';
      html += '<text x="520" y="' + (legendY + 23) + '" fill="' + styles.getPropertyValue("--ink").trim() + '" font-size="12" font-family="sans-serif">' + escapeHtml(shortTitle) + '</text>';
    });
    html += '<text x="520" y="370" fill="' + textColor + '" font-size="10" font-family="monospace">SCORE / 0—100</text>';
    $("compare-chart").innerHTML = html;
  }

  function renderComparePanel() {
    var projects = comparedProjects();
    renderRadar(projects);
    var rows = [
      { label: "业务方向", value: function (p) { return escapeHtml(p.categoryLabel); } },
      { label: "适用现场", value: function (p) { return escapeHtml(p.scenario); } },
      { label: "核心交付", value: function (p) { return "<ul>" + p.deliverables.map(function (item) { return "<li>" + escapeHtml(item) + "</li>"; }).join("") + "</ul>"; } },
      { label: "工程复杂度", value: function (p) { return "<strong>" + escapeHtml(p.depthScore) + " / 100</strong>"; } },
      { label: "典型周期", value: function (p) { return escapeHtml(p.durationHint); } }
    ];
    var colors = document.documentElement.dataset.theme === "dark" ? ["#96b2ff", "#77c7ad", "#f0aa88"] : ["#2456d8", "#13806a", "#b95835"];
    var html = '<table class="compare-table"><thead><tr><th scope="col">对比字段</th>' + projects.map(function (project, index) {
      return '<th scope="col"><span class="compare-project-dot" style="background:' + colors[index] + '"></span>' + escapeHtml(project.title) + "</th>";
    }).join("") + "</tr></thead><tbody>";
    rows.forEach(function (row) {
      html += "<tr><th scope=\"row\">" + row.label + "</th>" + projects.map(function (project) { return "<td>" + row.value(project) + "</td>"; }).join("") + "</tr>";
    });
    $("compare-table-scroll").innerHTML = html + "</tbody></table>";
  }

  function openCompare() {
    if (!state.compareIds.length) return;
    renderComparePanel();
    $("compare-dialog").showModal();
    document.body.classList.add("modal-open");
  }

  function closeCompare() {
    if ($("compare-dialog").open) $("compare-dialog").close();
    document.body.classList.remove("modal-open");
    $("compare-open").focus({ preventScroll: true });
  }

  function renderPlannerControls() {
    var catalog = state.bootstrap.plannerCatalog;
    $("est-types").innerHTML = catalog.modes.map(function (mode) {
      return '<button type="button" class="mode-option" data-testid="est-type" data-mode="' + escapeHtml(mode.id) + '" aria-pressed="false"><span><strong>' + escapeHtml(mode.label) + '</strong><small>' + escapeHtml(mode.description) + '</small></span><span class="mode-baseline">BASE / ' + escapeHtml(mode.baseWeeks) + ' 周</span></button>';
    }).join("");
    $("est-addons").innerHTML = catalog.addons.map(function (addon) {
      return '<button type="button" class="addon-option" data-testid="est-addon" data-addon="' + escapeHtml(addon.id) + '" aria-pressed="false"><span>' + escapeHtml(addon.label) + '<small>+' + escapeHtml(addon.addWeeks) + ' 周 · +' + escapeHtml(addon.addMinK) + '–' + escapeHtml(addon.addMaxK) + 'k</small></span></button>';
    }).join("");
    $("est-scale").innerHTML = catalog.scales.map(function (scale) { return '<option value="' + escapeHtml(scale.id) + '">' + escapeHtml(scale.label) + "</option>"; }).join("");
    $("week-select").innerHTML = catalog.calendarWeeks.filter(function (week) { return week.selectableAsStart; }).map(function (week) {
      return '<option value="' + escapeHtml(week.week) + '">' + escapeHtml(week.label) + (week.busy ? " · 已有占用" : "") + "</option>";
    }).join("");
    $("week-calendar").innerHTML = catalog.calendarWeeks.map(function (week) {
      return '<button type="button" class="week-slot' + (week.busy ? " is-busy" : "") + '" data-week="' + escapeHtml(week.week) + '" aria-pressed="false" title="' + escapeHtml(week.busy ? week.busyReason : "可选择为启动周") + '"' + (week.selectableAsStart ? "" : " disabled") + '>' + escapeHtml(week.label) + '<span>' + (week.busy ? "BUSY" : (week.selectableAsStart ? "OPEN" : "后续周")) + '</span></button>';
    }).join("");
    syncPlannerControls();
  }

  function syncPlannerControls() {
    if (!state.plan || !state.bootstrap) return;
    document.querySelectorAll("[data-mode]").forEach(function (button) { button.setAttribute("aria-pressed", String(button.dataset.mode === state.plan.modeId)); });
    document.querySelectorAll("[data-addon]").forEach(function (button) { button.setAttribute("aria-pressed", String(state.plan.addonIds.indexOf(button.dataset.addon) !== -1)); });
    $("est-scale").value = state.plan.scaleId;
    $("week-select").value = state.plan.startWeek;
    document.querySelectorAll("[data-week]").forEach(function (button) {
      var selected = button.dataset.week === state.plan.startWeek;
      button.classList.toggle("is-selected", selected);
      button.setAttribute("aria-pressed", String(selected));
    });
    var week = state.bootstrap.plannerCatalog.calendarWeeks.find(function (item) { return item.week === state.plan.startWeek; });
    $("selected-week-state").textContent = week ? (week.busy ? "含占用" : "可启动") : "";
    $("selected-week-state").style.color = week && week.busy ? "var(--warning)" : "var(--success)";
  }

  function changePlan(key, value, label) {
    var next = workSnapshot();
    next.plan[key] = value;
    commitWork(label, next);
  }

  async function evaluatePlan() {
    if (!state.plan) return;
    var ticket = planChannel.begin();
    var result = $("est-result");
    result.classList.add("is-calculating");
    result.setAttribute("aria-busy", "true");
    $("calculation-state").innerHTML = "<i></i> 正在测算";
    $("apply-to-contact").disabled = true;
    try {
      var data = await API.evaluatePlan(clone(state.plan), { signal: ticket.signal });
      if (!planChannel.current(ticket)) return;
      state.planResult = data;
      renderPlanResult();
    } catch (error) {
      if (isAbort(error) || !planChannel.current(ticket)) return;
      $("calculation-state").innerHTML = "<i></i> 测算失败";
      $("conflict-box").hidden = false;
      $("conflict-message").textContent = (error.message || "测算暂时未完成") + " 请调整任一选项重试。";
      $("resolve-conflict").hidden = true;
      $("available-box").hidden = true;
    } finally {
      if (planChannel.current(ticket)) {
        result.classList.remove("is-calculating");
        result.setAttribute("aria-busy", "false");
      }
    }
  }

  function renderPlanResult() {
    var plan = state.planResult;
    $("plan-budget").innerHTML = escapeHtml(plan.budgetMinK) + '<small> — ' + escapeHtml(plan.budgetMaxK) + " k</small>";
    $("plan-weeks").textContent = plan.totalWeeks + " 周";
    $("plan-range").textContent = plan.startWeekLabel + " — " + plan.endWeekLabel;
    $("calculation-state").innerHTML = "<i></i> 已同步";
    $("conflict-box").hidden = !plan.conflict.hasConflict;
    $("available-box").hidden = plan.conflict.hasConflict;
    $("resolve-conflict").hidden = false;
    if (plan.conflict.hasConflict) {
      $("conflict-message").textContent = plan.conflict.message;
    } else {
      $("available-copy").textContent = plan.startWeekLabel + "启动，" + plan.endWeekLabel + "完成全部 " + plan.totalWeeks + " 周交付。";
    }
    $("est-milestones").innerHTML = plan.milestones.map(function (milestone) {
      return '<li class="milestone"><div><strong>' + escapeHtml(milestone.phase) + " · " + escapeHtml(milestone.title) + '</strong><span>' + escapeHtml(milestone.weeks) + ' 周</span></div><p>' + escapeHtml(milestone.weekRangeLabel) + '<br />' + escapeHtml(milestone.deliverable) + '</p></li>';
    }).join("");
    $("apply-to-contact").disabled = plan.conflict.hasConflict;
    $("apply-to-contact").innerHTML = plan.conflict.hasConflict ? '请先消解档期冲突' : '带入合作咨询单 <span aria-hidden="true">↓</span>';
  }

  function resolveConflict() {
    if (!state.planResult) return;
    var weeks = state.bootstrap.plannerCatalog.calendarWeeks;
    var currentIndex = weeks.findIndex(function (week) { return week.week === state.plan.startWeek; });
    var duration = state.planResult.totalWeeks;
    var candidate = null;
    for (var index = Math.max(0, currentIndex + 1); index < weeks.length; index += 1) {
      if (!weeks[index].selectableAsStart) continue;
      var span = weeks.slice(index, index + duration);
      if (span.length === duration && span.every(function (week) { return !week.busy; })) {
        candidate = weeks[index];
        break;
      }
    }
    if (!candidate) {
      showToast("近期没有更晚的连续空档，请缩短周期或选择其他启动周。", "!");
      return;
    }
    changePlan("startWeek", candidate.week, "顺延至连续空档");
    showToast("已顺延至 " + candidate.label + "，正在复核完整周期");
  }

  function intakeText() {
    if (!state.intake || !state.planResult) return "";
    var titles = state.intake.compareIds.map(function (id) {
      var project = projectDirectory.get(id);
      return project ? project.title : id;
    });
    var lines = [];
    if (titles.length) lines.push("【参考对比项目】" + titles.join(" / "));
    lines.push("【意向排期方案】" + state.planResult.modeLabel + "｜" + state.planResult.startWeekLabel + "启动｜共" + state.planResult.totalWeeks + "周｜参考预算 " + state.planResult.budgetMinK + "k–" + state.planResult.budgetMaxK + "k");
    return lines.join("\n");
  }

  function applyToContact() {
    if (!state.planResult || state.planResult.conflict.hasConflict) {
      showToast("请先选择一段无冲突的完整档期。", "!");
      return;
    }
    var firstApply = !state.intake;
    state.intake = { compareIds: clone(state.compareIds), planSnapshot: clone(state.plan) };
    state.intake.summary = intakeText();
    if (firstApply) {
      var block = intakeText();
      var existing = $("contact-message").value;
      $("contact-message").value = existing.trim() ? existing.replace(/\s+$/, "") + "\n\n" + block : block + "\n";
      state.draft.message = $("contact-message").value;
    }
    updateMessageCount();
    renderIntake();
    persist();
    closeCompare();
    $("contact").scrollIntoView({ behavior: "smooth", block: "start" });
    showToast(firstApply ? "方案已带入，原有留言已保留" : "咨询单中的工作台方案已更新");
  }

  function renderIntake() {
    $("intake-summary").hidden = !state.intake;
    if (!state.intake) return;
    var titles = state.intake.compareIds.map(function (id) {
      var project = projectDirectory.get(id);
      return project ? project.title : id;
    });
    $("intake-projects").textContent = titles.length ? "对比项目：" + titles.join(" / ") : "未选择对比项目";
    $("intake-plan").textContent = state.intake.summary ? state.intake.summary.split("\n").filter(function (line) { return line.indexOf("【意向排期方案】") === 0; }).join("") : "已保存随单排期方案";
  }

  function updateMessageCount() { $("message-count").textContent = $("contact-message").value.length; }

  function validateField(name, serverMessage) {
    var input = $("contact-" + name);
    var value = input.value.trim();
    var message = serverMessage || "";
    if (!message && name === "name" && (!value || value.length > 60)) message = "请填写 1～60 字的姓名或团队称呼。";
    if (!message && name === "email" && !/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(value)) message = "请填写格式正确的回复邮箱。";
    if (!message && name === "message" && (value.length < 10 || value.length > 500)) message = "合作留言需在 10～500 字之间，当前 " + value.length + " 字。";
    $(name + "-error").textContent = message;
    input.setAttribute("aria-invalid", String(Boolean(message)));
    return !message;
  }

  function clearFormErrors() {
    ["name", "email", "message"].forEach(function (name) {
      $(name + "-error").textContent = "";
      $("contact-" + name).setAttribute("aria-invalid", "false");
    });
    $("contact-error").hidden = true;
  }

  async function submitInquiry() {
    if (state.submitting) return;
    var valid = ["name", "email", "message"].map(function (name) { return validateField(name); }).every(Boolean);
    if (!valid) {
      $("contact-error").textContent = "还有字段需要修正。你填写的内容已保留。";
      $("contact-error").hidden = false;
      var firstInvalid = document.querySelector("#contact-form [aria-invalid='true']");
      if (firstInvalid) firstInvalid.focus();
      return;
    }
    state.submitting = true;
    $("contact-submit").disabled = true;
    $("submit-label").textContent = "正在提交，请勿重复点击…";
    $("contact-error").hidden = true;
    var payload = { name: state.draft.name, email: state.draft.email, message: state.draft.message };
    if (state.intake) {
      payload.comparedProjectIds = clone(state.intake.compareIds);
      payload.planSnapshot = clone(state.intake.planSnapshot);
    }
    try {
      var receipt = await API.submitInquiry(payload);
      state.receipt = receipt;
      $("receipt-summary").textContent = receipt.formattedSummary;
      $("contact-form").hidden = true;
      $("intake-summary").hidden = true;
      $("contact-receipt").hidden = false;
      state.draft = { name: "", email: "", message: "" };
      state.intake = null;
      persist();
      $("contact-receipt").scrollIntoView({ behavior: "smooth", block: "center" });
    } catch (error) {
      var errorBox = $("contact-error");
      if (error.code === "VALIDATION_ERROR" && error.field) {
        validateField(error.field, error.message);
        errorBox.textContent = "请修正标记字段后再次提交，已填写内容不会丢失。";
        var target = $("contact-" + error.field);
        if (target) target.focus();
      } else if (error.code === "SCHEDULE_CONFLICT") {
        errorBox.textContent = error.message;
      } else {
        errorBox.innerHTML = escapeHtml(error.message || "提交未完成，请稍后重试。") + ' <button type="button" id="contact-retry">保留内容并重试</button>';
      }
      errorBox.hidden = false;
    } finally {
      state.submitting = false;
      $("contact-submit").disabled = false;
      $("submit-label").textContent = "提交合作咨询";
    }
  }

  function copyText(text, feedbackElement, successLabel) {
    var original = feedbackElement.textContent;
    feedbackElement.textContent = successLabel;
    function legacyCopy() {
      return new Promise(function (resolve, reject) {
        var helper = document.createElement("textarea");
        helper.value = text;
        helper.setAttribute("readonly", "");
        helper.style.position = "fixed";
        helper.style.left = "-9999px";
        document.body.appendChild(helper);
        helper.focus();
        helper.select();
        try {
          if (document.execCommand("copy")) resolve(); else reject(new Error("copy failed"));
        } catch (error) { reject(error); }
        helper.remove();
      });
    }
    var promise;
    if (navigator.clipboard && window.isSecureContext) {
      promise = navigator.clipboard.writeText(text).catch(legacyCopy);
    } else {
      promise = legacyCopy();
    }
    return promise.then(function () {
      showToast("已复制到剪贴板");
      setTimeout(function () { feedbackElement.textContent = original; }, 1800);
    }).catch(function () {
      feedbackElement.textContent = original;
      showToast("浏览器未允许复制，请手动选择摘要复制。", "!");
    });
  }

  function saveListContext(origin) {
    try { sessionStorage.setItem(SCROLL_KEY, String(window.scrollY)); } catch (_error) {}
    state.originSelector = origin;
  }

  function openDetail(type, id, fromList) {
    if (fromList) {
      saveListContext('[data-open-' + type + '="' + id + '"]');
      state.canGoBack = true;
    }
    var nextHash = "#" + type + "/" + encodeURIComponent(id);
    if (location.hash === nextHash) loadDetail(type, id); else location.hash = nextHash;
  }

  function parseRoute() {
    var match = location.hash.match(/^#(article|project)\/(.+)$/);
    if (!match) return null;
    try { return { type: match[1], id: decodeURIComponent(match[2]) }; }
    catch (_error) { return null; }
  }

  function handleRoute() {
    var nextRoute = parseRoute();
    var previousRoute = state.route;
    state.route = nextRoute;
    if (nextRoute) {
      loadDetail(nextRoute.type, nextRoute.id);
    } else {
      detailChannel.begin();
      $("detail-view").hidden = true;
      $("catalog-view").hidden = false;
      document.body.classList.toggle("has-compare-bar", state.compareIds.length > 0);
      if (previousRoute) restoreListPosition();
    }
  }

  function restoreListPosition() {
    var y = 0;
    try { y = Number(sessionStorage.getItem(SCROLL_KEY) || 0); } catch (_error) {}
    requestAnimationFrame(function () {
      requestAnimationFrame(function () {
        var root = document.documentElement;
        var previousBehavior = root.style.scrollBehavior;
        root.style.scrollBehavior = "auto";
        if (state.originSelector) {
          var origin = document.querySelector(state.originSelector);
          if (origin) origin.focus({ preventScroll: true });
        }
        window.scrollTo(0, y);
        setTimeout(function () {
          window.scrollTo(0, y);
          root.style.scrollBehavior = previousBehavior;
        }, 80);
      });
    });
  }

  async function loadDetail(type, id) {
    var ticket = detailChannel.begin();
    $("catalog-view").hidden = true;
    $("detail-view").hidden = false;
    $("detail-loading").hidden = false;
    $("detail-content").hidden = true;
    $("detail-error").hidden = true;
    document.body.classList.remove("has-compare-bar");
    window.scrollTo(0, 0);
    try {
      var data = await API.getDetail({ type: type, id: id }, { signal: ticket.signal });
      if (!detailChannel.current(ticket) || !state.route) return;
      renderDetail(data.item, type);
    } catch (error) {
      if (isAbort(error) || !detailChannel.current(ticket)) return;
      $("detail-loading").hidden = true;
      $("detail-error").hidden = false;
      $("detail-error").querySelector("p").textContent = error.message || "请稍后重试。";
    }
  }

  function renderDetail(item, type) {
    $("detail-loading").hidden = true;
    $("detail-content").hidden = false;
    $("detail-title").textContent = item.title;
    $("detail-summary").textContent = item.summary;
    $("detail-kicker").textContent = type === "article" ? "FIELD NOTE / " + item.category : "PROJECT FILE / " + item.categoryLabel;
    $("detail-meta").innerHTML = type === "article"
      ? '<span>' + escapeHtml(item.date) + '</span><span>' + escapeHtml(item.readingMinutes) + ' 分钟阅读</span><span>林澈 / 实测手记</span>'
      : '<span>' + escapeHtml(item.date) + '</span><span>' + escapeHtml(item.durationHint) + '</span><span>工程复杂度 ' + escapeHtml(item.depthScore) + ' / 100</span>';
    if (type === "article") {
      $("detail-body").innerHTML = item.bodyHtml;
      wrapDetailTables();
      $("article-toc").innerHTML = item.toc.map(function (entry) { return '<a href="#' + escapeHtml(entry.id) + '" data-section="' + escapeHtml(entry.id) + '">' + escapeHtml(entry.title) + '</a>'; }).join("");
      document.querySelector(".toc-aside").hidden = false;
      document.querySelector(".article-pagination").hidden = false;
      $("article-prev").dataset.target = item.prevArticle.id;
      $("article-prev").querySelector("strong").textContent = item.prevArticle.title;
      $("article-next").dataset.target = item.nextArticle.id;
      $("article-next").querySelector("strong").textContent = item.nextArticle.title;
      updateTocActive();
    } else {
      $("detail-body").innerHTML = item.detailParagraphs.map(function (paragraph) { return "<p>" + escapeHtml(paragraph) + "</p>"; }).join("") +
        '<section class="project-detail-list"><h2>核心交付清单</h2><ul>' + item.deliverables.map(function (deliverable) { return "<li>" + escapeHtml(deliverable) + "</li>"; }).join("") + '</ul></section>' +
        '<aside class="architecture-note"><strong>ARCHITECTURE / 架构说明</strong><p>' + escapeHtml(item.architectureNotes) + '</p></aside>';
      $("article-toc").innerHTML = "";
      document.querySelector(".toc-aside").hidden = true;
      document.querySelector(".article-pagination").hidden = true;
    }
    document.title = item.title + " · 林澈";
  }

  function wrapDetailTables() {
    $("detail-body").querySelectorAll("table").forEach(function (table) {
      var wrapper = document.createElement("div");
      wrapper.className = "table-scroll";
      wrapper.setAttribute("role", "region");
      wrapper.setAttribute("aria-label", "可横向滚动的数据表格");
      table.parentNode.insertBefore(wrapper, table);
      wrapper.appendChild(table);
    });
  }

  function updateTocActive() {
    if (tocFrame) return;
    tocFrame = requestAnimationFrame(function () {
      tocFrame = null;
      if (state.route && state.route.type === "article" && !$("detail-content").hidden) {
        var headings = $("detail-body").querySelectorAll("h2[id]");
        var active = headings[0];
        var readingLine = Math.min(320, window.innerHeight * 0.42);
        headings.forEach(function (heading) { if (heading.getBoundingClientRect().top <= readingLine) active = heading; });
        $("article-toc").querySelectorAll("a").forEach(function (link) {
          var selected = active && link.dataset.section === active.id;
          link.classList.toggle("is-active", selected);
          if (selected) link.setAttribute("aria-current", "location"); else link.removeAttribute("aria-current");
        });
      }
    });
  }

  function bindEvents() {
    $("theme-toggle").addEventListener("click", function () {
      state.theme = state.theme === "dark" ? "light" : "dark";
      applyTheme();
      persist();
      if ($("compare-dialog").open) renderComparePanel();
    });
    $("undo-btn").addEventListener("click", undoWork);
    $("redo-btn").addEventListener("click", redoWork);

    $("search-input").addEventListener("compositionstart", function () { state.composing = true; });
    $("search-input").addEventListener("compositionend", function () { state.composing = false; queueSearch(); });
    $("search-input").addEventListener("input", function (event) {
      state.filters.query = event.target.value;
      updateSearchClear();
      persist();
      if (!state.composing) queueSearch();
    });
    $("search-clear").addEventListener("click", function () {
      state.filters.query = "";
      $("search-input").value = "";
      updateSearchClear();
      persist();
      loadCatalog();
      $("search-input").focus();
    });
    $("category-filter").addEventListener("click", function (event) {
      var button = event.target.closest("[data-category]");
      if (!button) return;
      state.filters.category = button.dataset.category;
      renderFilterControls();
      persist();
      loadCatalog();
    });
    $("favorite-filter").addEventListener("click", function () {
      state.filters.favoritesOnly = !state.filters.favoritesOnly;
      $("favorite-filter").setAttribute("aria-pressed", String(state.filters.favoritesOnly));
      persist();
      loadCatalog();
    });
    $("sort-control").addEventListener("change", function (event) {
      state.filters.sortBy = event.target.value;
      persist();
      loadCatalog();
    });
    $("empty-reset").addEventListener("click", resetFilters);
    $("search-suggestions").addEventListener("click", function (event) {
      if (!event.target.dataset.query) return;
      state.filters.query = event.target.dataset.query;
      $("search-input").value = state.filters.query;
      updateSearchClear();
      persist();
      loadCatalog();
    });
    $("project-list").addEventListener("click", function (event) {
      var favorite = event.target.closest("[data-favorite-id]");
      var compare = event.target.closest("[data-compare-id]");
      var open = event.target.closest("[data-open-project]");
      if (favorite) {
        var id = favorite.dataset.favoriteId;
        if (state.favorites.has(id)) state.favorites.delete(id); else state.favorites.add(id);
        persist();
        if (state.filters.favoritesOnly) loadCatalog(); else renderCatalog();
      } else if (compare) {
        toggleCompare(compare.dataset.compareId);
      } else if (open) {
        openDetail("project", open.dataset.openProject, true);
      }
    });
    $("article-list").addEventListener("click", function (event) {
      var open = event.target.closest("[data-open-article]");
      if (open) openDetail("article", open.dataset.openArticle, true);
    });

    $("compare-chips").addEventListener("click", function (event) {
      var button = event.target.closest("[data-remove-compare]");
      if (button) toggleCompare(button.dataset.removeCompare);
    });
    $("compare-clear").addEventListener("click", function () {
      var next = workSnapshot();
      next.compareIds = [];
      commitWork("清空对比篮", next);
    });
    $("compare-open").addEventListener("click", openCompare);
    $("compare-close").addEventListener("click", closeCompare);
    $("compare-dialog").addEventListener("close", function () { document.body.classList.remove("modal-open"); });
    $("compare-dialog").addEventListener("click", function (event) { if (event.target === $("compare-dialog")) closeCompare(); });
    $("compare-to-contact").addEventListener("click", applyToContact);

    $("est-types").addEventListener("click", function (event) {
      var button = event.target.closest("[data-mode]");
      if (button) changePlan("modeId", button.dataset.mode, "切换合作模式");
    });
    $("est-addons").addEventListener("click", function (event) {
      var button = event.target.closest("[data-addon]");
      if (!button) return;
      var next = workSnapshot();
      var index = next.plan.addonIds.indexOf(button.dataset.addon);
      if (index === -1) next.plan.addonIds.push(button.dataset.addon); else next.plan.addonIds.splice(index, 1);
      commitWork(index === -1 ? "增加交付模块" : "移除交付模块", next);
    });
    $("est-scale").addEventListener("change", function (event) { changePlan("scaleId", event.target.value, "调整业务规模"); });
    function selectWeek(value) { changePlan("startWeek", value, "调整启动周"); }
    $("week-select").addEventListener("change", function (event) { selectWeek(event.target.value); });
    $("week-calendar").addEventListener("click", function (event) {
      var button = event.target.closest("[data-week]");
      if (button && !button.disabled) selectWeek(button.dataset.week);
    });
    $("est-reset").addEventListener("click", function () {
      var next = workSnapshot();
      next.plan = clone(state.bootstrap.defaultPlan);
      commitWork("重置默认方案", next);
      showToast("已恢复默认测算配置");
    });
    $("resolve-conflict").addEventListener("click", resolveConflict);
    $("apply-to-contact").addEventListener("click", applyToContact);
    $("intake-remove").addEventListener("click", function () {
      state.intake = null;
      renderIntake();
      persist();
      showToast("已移除随单方案，留言文字未改动");
    });

    ["name", "email", "message"].forEach(function (name) {
      var input = $("contact-" + name);
      input.addEventListener("input", function () {
        state.draft[name] = input.value;
        if (name === "message") updateMessageCount();
        if (input.getAttribute("aria-invalid") === "true") validateField(name);
        $("contact-error").hidden = true;
        persist();
      });
      input.addEventListener("blur", function () { if (input.value) validateField(name); });
    });
    $("contact-form").addEventListener("submit", function (event) { event.preventDefault(); submitInquiry(); });
    $("contact-error").addEventListener("click", function (event) { if (event.target.id === "contact-retry") submitInquiry(); });
    $("contact-copy").addEventListener("click", function () {
      if (state.receipt) copyText(state.receipt.formattedSummary, $("copy-label"), "已复制 ✓");
    });
    $("new-inquiry").addEventListener("click", function () {
      $("contact-receipt").hidden = true;
      $("contact-form").hidden = false;
      clearFormErrors();
      $("contact-name").focus();
    });

    $("detail-back").addEventListener("click", function () {
      document.title = state.bootstrap.profile.name + " · " + state.bootstrap.profile.title;
      if (state.canGoBack) history.back(); else location.hash = "";
    });
    $("share-detail").addEventListener("click", function () {
      copyText(location.href, $("share-detail").querySelector("span"), "链接已复制 ✓");
    });
    $("article-prev").addEventListener("click", function () { openDetail("article", this.dataset.target, false); });
    $("article-next").addEventListener("click", function () { openDetail("article", this.dataset.target, false); });
    $("article-toc").addEventListener("click", function (event) {
      var link = event.target.closest("[data-section]");
      if (!link) return;
      event.preventDefault();
      var target = document.getElementById(link.dataset.section);
      if (target) {
        target.scrollIntoView({ behavior: "smooth", block: "start" });
        target.setAttribute("tabindex", "-1");
        target.focus({ preventScroll: true });
      }
    });
    $("detail-retry").addEventListener("click", function () { if (state.route) loadDetail(state.route.type, state.route.id); });

    document.addEventListener("keydown", function (event) {
      var target = event.target;
      var editing = target && (target.matches("input, textarea, select") || target.isContentEditable);
      if ((event.ctrlKey || event.metaKey) && !editing && !$("compare-dialog").open) {
        if (event.key.toLowerCase() === "z") {
          event.preventDefault();
          if (event.shiftKey) redoWork(); else undoWork();
        } else if (event.key.toLowerCase() === "y") {
          event.preventDefault();
          redoWork();
        }
      }
      if (event.key === "/" && !editing && !state.route && !$("compare-dialog").open) {
        event.preventDefault();
        $("search-input").focus();
      }
    });
    window.addEventListener("scroll", updateTocActive, { passive: true });
    window.addEventListener("hashchange", handleRoute);
  }

  function restoreDraft() {
    $("contact-name").value = state.draft.name || "";
    $("contact-email").value = state.draft.email || "";
    $("contact-message").value = state.draft.message || "";
    updateMessageCount();
  }

  function sanitizeState() {
    var defaults = state.bootstrap.defaultPlan;
    var catalog = state.bootstrap.plannerCatalog;
    var candidate = state.plan || defaults;
    var mode = catalog.modes.some(function (item) { return item.id === candidate.modeId; }) ? candidate.modeId : defaults.modeId;
    var scale = catalog.scales.some(function (item) { return item.id === candidate.scaleId; }) ? candidate.scaleId : defaults.scaleId;
    var start = catalog.calendarWeeks.some(function (item) { return item.week === candidate.startWeek && item.selectableAsStart; }) ? candidate.startWeek : defaults.startWeek;
    var addons = Array.isArray(candidate.addonIds) ? candidate.addonIds.filter(function (id) { return catalog.addons.some(function (item) { return item.id === id; }); }) : [];
    state.plan = { modeId: mode, addonIds: addons, scaleId: scale, startWeek: start };
    if (!catalog.modes.some(function (item) { return item.id === state.filters.category; }) && !state.bootstrap.categories.some(function (item) { return item.id === state.filters.category; })) state.filters.category = "all";
    if (!state.bootstrap.sortOptions.some(function (item) { return item.id === state.filters.sortBy; })) state.filters.sortBy = "featured";
  }

  async function init() {
    applyTheme();
    restoreDraft();
    bindEvents();
    if ("scrollRestoration" in history) history.scrollRestoration = "manual";
    if (!API) {
      $("query-status").textContent = "本地模拟服务未加载";
      $("hero-bio").textContent = "请确认 mock_backend.js 与 index.html 位于同一目录后重新打开。";
      return;
    }
    try {
      state.bootstrap = await API.getBootstrap();
      sanitizeState();
      renderProfile();
      renderFilterControls();
      renderPlannerControls();
      renderWork();
      renderIntake();
      await Promise.all([loadCatalog(), evaluatePlan()]);
      var missingComparedProjects = state.compareIds.some(function (id) { return !projectDirectory.has(id); });
      if (missingComparedProjects) {
        var allProjects = await API.queryCatalog({ category: "all", sortBy: "featured", favoriteIds: [] });
        allProjects.projects.forEach(function (project) { projectDirectory.set(project.id, project); });
        renderCompareBar();
        renderIntake();
      }
      handleRoute();
      persist();
    } catch (error) {
      $("query-status").textContent = "本地档案初始化失败";
      $("hero-bio").textContent = error.message || "本地模拟服务暂时不可用，请刷新重试。";
      showToast("初始化失败，请刷新页面重试。", "!");
    }
  }

  init();
})();

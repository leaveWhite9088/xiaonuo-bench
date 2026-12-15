(function () {
  "use strict";

  const API = window.LincheMockAPI;
  const STORAGE_PREFIX = "linche-workbench:v1:";
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const clone = (value) => JSON.parse(JSON.stringify(value));
  const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[char]));
  const categoryColors = { eval: "var(--accent)", agent: "var(--warm)", tool: "var(--tool)" };
  const compareColors = ["var(--accent)", "var(--warm)", "var(--tool)"];

  function readStored(key, fallback) {
    try {
      const raw = localStorage.getItem(STORAGE_PREFIX + key);
      return raw ? JSON.parse(raw) : fallback;
    } catch (_) { return fallback; }
  }
  function store(key, value) {
    try { localStorage.setItem(STORAGE_PREFIX + key, JSON.stringify(value)); } catch (_) {}
  }
  function removeStored(key) {
    try { localStorage.removeItem(STORAGE_PREFIX + key); } catch (_) {}
  }
  function toast(message) {
    const el = $("#toast");
    el.textContent = message;
    el.hidden = false;
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { el.hidden = true; }, 2300);
  }

  const savedFilters = readStored("filters", {}) || {};
  const savedPlan = readStored("plan", null);
  const savedFavorites = readStored("favorites", []);
  const savedCompare = readStored("compare", []);
  const state = {
    bootstrap: null,
    profile: null,
    categories: [],
    sortOptions: [],
    defaultPlan: null,
    plannerCatalog: null,
    filters: {
      query: typeof savedFilters.query === "string" ? savedFilters.query : "",
      category: typeof savedFilters.category === "string" ? savedFilters.category : "all",
      sortBy: typeof savedFilters.sortBy === "string" ? savedFilters.sortBy : "featured",
      favoritesOnly: Boolean(savedFilters.favoritesOnly)
    },
    favorites: new Set(Array.isArray(savedFavorites) ? savedFavorites : []),
    compareIds: (Array.isArray(savedCompare) ? savedCompare : []).slice(0, 3),
    plan: savedPlan,
    planResult: null,
    catalog: { projects: [], articles: [] },
    projectMap: new Map(),
    articleMap: new Map(),
    route: null,
    listSnapshot: null,
    listHash: "#/",
    submitting: false,
    receipt: null,
    touched: {},
    past: [],
    future: []
  };

  const channels = {
    query: { controller: null, seq: 0 },
    detail: { controller: null, seq: 0 },
    plan: { controller: null, seq: 0 }
  };
  let searchTimer = null;
  let planTimer = null;
  let modalOrigin = null;
  let readingFrame = 0;

  function workbenchSnapshot() {
    return { compareIds: [...state.compareIds], plan: clone(state.plan) };
  }
  function commitWorkbench(mutator) {
    const before = workbenchSnapshot();
    mutator();
    const after = workbenchSnapshot();
    if (JSON.stringify(before) === JSON.stringify(after)) return false;
    state.past.push(before);
    if (state.past.length > 60) state.past.shift();
    state.future = [];
    persistWorkbench();
    renderCompareBar();
    updateHistoryButtons();
    if (JSON.stringify(before.plan) !== JSON.stringify(after.plan)) {
      syncPlannerControls();
      schedulePlan();
    }
    return true;
  }
  function persistWorkbench() {
    store("compare", state.compareIds);
    store("plan", state.plan);
  }
  function updateHistoryButtons() {
    $("#workbench-undo").disabled = state.past.length === 0;
    $("#workbench-redo").disabled = state.future.length === 0;
  }
  function undoWorkbench() {
    if (!state.past.length) return;
    state.future.push(workbenchSnapshot());
    const previous = state.past.pop();
    state.compareIds = [...previous.compareIds];
    state.plan = clone(previous.plan);
    persistWorkbench();
    renderCompareBar();
    syncPlannerControls();
    updateHistoryButtons();
    schedulePlan();
    toast("已撤销上一步工作台操作");
  }
  function redoWorkbench() {
    if (!state.future.length) return;
    state.past.push(workbenchSnapshot());
    const next = state.future.pop();
    state.compareIds = [...next.compareIds];
    state.plan = clone(next.plan);
    persistWorkbench();
    renderCompareBar();
    syncPlannerControls();
    updateHistoryButtons();
    schedulePlan();
    toast("已重做工作台操作");
  }

  function applyTheme(theme) {
    const next = theme === "dark" ? "dark" : "light";
    document.documentElement.dataset.theme = next;
    store("theme", next);
    const button = $("#theme-toggle");
    button.setAttribute("aria-label", next === "dark" ? "切换浅色模式" : "切换深色模式");
    button.title = next === "dark" ? "切换浅色模式" : "切换深色模式";
    button.innerHTML = next === "dark"
      ? '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/></svg>'
      : '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20.2 15.3A8.5 8.5 0 0 1 8.7 3.8 8.5 8.5 0 1 0 20.2 15.3Z"/></svg>';
  }

  async function loadBootstrap() {
    try {
      const data = await API.getBootstrap();
      state.bootstrap = data;
      state.profile = data.profile;
      state.categories = data.categories;
      state.sortOptions = data.sortOptions;
      state.defaultPlan = data.defaultPlan;
      state.plannerCatalog = data.plannerCatalog;
      if (!state.categories.some((category) => category.id === state.filters.category)) state.filters.category = "all";
      if (!state.sortOptions.some((option) => option.id === state.filters.sortBy)) state.filters.sortBy = "featured";
      const validPlan = state.plan && data.plannerCatalog.modes.some((mode) => mode.id === state.plan.modeId)
        && data.plannerCatalog.scales.some((scale) => scale.id === state.plan.scaleId)
        && data.plannerCatalog.calendarWeeks.some((week) => week.week === state.plan.startWeek);
      state.plan = validPlan ? state.plan : clone(data.defaultPlan);
      const validAddonIds = new Set(data.plannerCatalog.addons.map((addon) => addon.id));
      state.plan.addonIds = Array.isArray(state.plan.addonIds) ? state.plan.addonIds.filter((id) => validAddonIds.has(id)) : [];
      persistWorkbench();
      store("filters", state.filters);
      renderProfile();
      renderFilters();
      renderPlannerControls();
      syncPlannerControls();
      updateHistoryButtons();
      await runQuery();
      if (state.compareIds.some((id) => !state.projectMap.has(id))) {
        const allProjects = await API.queryCatalog({ query: "", category: "all", sortBy: "featured", favoritesOnly: false, favoriteIds: [] });
        allProjects.projects.forEach((project) => state.projectMap.set(project.id, project));
        renderCompareBar();
      }
      schedulePlan(0);
      handleRoute();
    } catch (error) {
      if (error.code === "ABORTED") return;
      $("#search-status").textContent = "本地服务连接失败，请刷新重试";
      $("#project-list").innerHTML = '<div class="detail-error"><h3>首屏载入失败</h3><p>请确认 mock_backend.js 与页面位于同一目录。</p><button class="button button-primary" type="button" onclick="location.reload()">重新载入</button></div>';
    }
  }

  function renderProfile() {
    const profile = state.profile;
    $("#hero-tagline").textContent = profile.tagline;
    $("#profile-location").textContent = profile.location;
    $("#demo-notice-text").textContent = profile.demoNotice;
    $("#demo-email").textContent = profile.contactEmailNote;
    $("#contact-email-link").textContent = profile.contactEmail;
    $("#contact-email-link").href = "mailto:" + profile.contactEmail;
    $("#contact-email-note").textContent = profile.contactEmailNote;
    $("#hero-metrics").innerHTML = profile.metrics.map((metric) => `<div><dt>${escapeHtml(metric.label)}</dt><dd>${escapeHtml(metric.value)}</dd></div>`).join("");
    document.title = profile.name + " · 应用研究与工程顾问";
  }

  function renderFilters() {
    $("#category-filter").innerHTML = state.categories.map((category) => `<button class="category-option" data-testid="category-option" data-category="${escapeHtml(category.id)}" type="button" aria-pressed="${state.filters.category === category.id}">${escapeHtml(category.label)}</button>`).join("");
    $("#sort-control").innerHTML = state.sortOptions.map((option) => `<option value="${escapeHtml(option.id)}" ${state.filters.sortBy === option.id ? "selected" : ""}>${escapeHtml(option.label)}</option>`).join("");
    $("#search-input").value = state.filters.query;
    $("#favorite-filter").setAttribute("aria-pressed", String(state.filters.favoritesOnly));
  }

  async function runQuery() {
    const channel = channels.query;
    if (channel.controller) channel.controller.abort();
    const controller = new AbortController();
    channel.controller = controller;
    const seq = ++channel.seq;
    $("#catalog-results").classList.add("is-loading");
    $("#project-list").setAttribute("aria-busy", "true");
    $("#article-list").setAttribute("aria-busy", "true");
    $("#search-status").textContent = state.filters.query ? "正在检索项目与正文…" : "正在同步本地档案…";
    try {
      const data = await API.queryCatalog({
        query: state.filters.query,
        category: state.filters.category,
        sortBy: state.filters.sortBy,
        favoritesOnly: state.filters.favoritesOnly,
        favoriteIds: [...state.favorites]
      }, { signal: controller.signal });
      if (seq !== channel.seq) return;
      state.catalog = data;
      data.projects.forEach((item) => state.projectMap.set(item.id, item));
      state.articleMap = new Map(data.articles.map((item) => [item.id, item]));
      renderCatalog(data);
      renderCompareBar();
      $("#search-status").textContent = `找到 ${data.projects.length} 份项目 · ${data.articles.length} 篇手记${state.filters.query ? ` · 关键词「${state.filters.query}」` : ""}`;
    } catch (error) {
      if (error.code === "ABORTED" || seq !== channel.seq) return;
      $("#search-status").textContent = "检索暂时失败，请稍后重试";
      toast(error.message || "检索失败");
    } finally {
      if (seq === channel.seq) {
        $("#catalog-results").classList.remove("is-loading");
        $("#project-list").setAttribute("aria-busy", "false");
        $("#article-list").setAttribute("aria-busy", "false");
      }
    }
  }

  function renderCatalog(data) {
    const empty = data.projects.length === 0 && data.articles.length === 0;
    $("#empty-state").hidden = !empty;
    $("#catalog-results").hidden = empty;
    $("#project-count").textContent = String(data.projects.length).padStart(2, "0") + " PROJECTS";
    $("#article-count").textContent = String(data.articles.length).padStart(2, "0") + " NOTES";
    $("#project-list").innerHTML = data.projects.map(projectCard).join("");
    $("#article-list").innerHTML = data.articles.map(articleCard).join("");
    $("#projects").hidden = data.projects.length === 0;
    $("#notes").hidden = data.articles.length === 0;
  }

  function projectCard(project) {
    const favorite = state.favorites.has(project.id);
    const compared = state.compareIds.includes(project.id);
    const color = categoryColors[project.category] || "#146653";
    return `<article class="project-card ${compared ? "is-compared" : ""}" data-testid="project-card" data-id="${escapeHtml(project.id)}" style="--card-accent:${color}">
      <div class="project-card-top"><span class="category-tag">${escapeHtml(project.categoryLabel)}</span><span class="project-date">${escapeHtml(project.date)}</span></div>
      <h4><button class="project-open" data-testid="project-open" data-id="${escapeHtml(project.id)}" type="button" aria-label="打开项目：${escapeHtml(project.title)}">${escapeHtml(project.title)}</button></h4>
      <p class="project-summary">${escapeHtml(project.summary)}</p>
      <div class="tag-list">${project.tags.map((tag) => `<span class="tag">${escapeHtml(tag)}</span>`).join("")}</div>
      <div class="project-card-bottom"><span class="depth-score">工程复杂度 <strong>${escapeHtml(project.depthScore)}</strong></span><div class="card-actions">
        <button class="card-action ${favorite ? "favorite-on" : ""}" data-testid="favorite-btn" data-favorite="${escapeHtml(project.id)}" type="button" aria-pressed="${favorite}" aria-label="${favorite ? "取消收藏" : "收藏"}：${escapeHtml(project.title)}" title="${favorite ? "取消收藏" : "收藏项目"}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2-5.6-3-5.6 3 1.1-6.2L3 9.6l6.2-.9Z"/></svg></button>
        <button class="card-action" data-testid="compare-toggle" data-compare="${escapeHtml(project.id)}" type="button" aria-pressed="${compared}" aria-label="${compared ? "移出" : "加入"}对比：${escapeHtml(project.title)}" title="${compared ? "移出对比" : "加入对比"}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 4v16M16 4v16M4 8h8M12 16h8"/></svg></button>
      </div></div>
    </article>`;
  }

  function articleCard(article, index) {
    return `<article class="article-card" data-testid="article-card" data-id="${escapeHtml(article.id)}">
      <span class="article-index">${String(index + 1).padStart(2, "0")}</span>
      <div><div class="article-meta"><span class="category-tag">${escapeHtml(article.category)}</span><span>${escapeHtml(article.date)}</span><span>·</span><span>${escapeHtml(article.readingMinutes)} 分钟</span></div>
      <h4><button class="article-open" data-testid="article-open" data-id="${escapeHtml(article.id)}" type="button" aria-label="阅读文章：${escapeHtml(article.title)}">${escapeHtml(article.title)}</button></h4>
      <p>${escapeHtml(article.summary)}</p></div>
      <div class="article-side"><span>${escapeHtml(article.tocCount)} SECTIONS</span><span class="article-arrow" aria-hidden="true">↗</span></div>
    </article>`;
  }

  function toggleFavorite(id) {
    if (state.favorites.has(id)) state.favorites.delete(id);
    else state.favorites.add(id);
    store("favorites", [...state.favorites]);
    const card = $(`[data-testid="project-card"][data-id="${id}"]`);
    if (card) {
      const button = $("[data-favorite]", card);
      const active = state.favorites.has(id);
      button.setAttribute("aria-pressed", String(active));
      button.classList.toggle("favorite-on", active);
      button.setAttribute("aria-label", `${active ? "取消收藏" : "收藏"}：${button.getAttribute("aria-label").split("：").pop()}`);
    }
    if (state.filters.favoritesOnly) runQuery();
  }

  function toggleCompare(id) {
    if (state.compareIds.includes(id)) {
      commitWorkbench(() => { state.compareIds = state.compareIds.filter((item) => item !== id); });
      toast("已移出对比");
      return;
    }
    if (state.compareIds.length >= 3) {
      toast("最多同时对比 3 份项目，请先移出一份");
      return;
    }
    commitWorkbench(() => { state.compareIds.push(id); });
    toast(`已加入对比（${state.compareIds.length}/3）`);
  }

  function renderCompareBar() {
    const bar = $("#compare-bar");
    bar.hidden = state.compareIds.length === 0;
    document.body.classList.toggle("has-compare", state.compareIds.length > 0);
    $("#compare-count").textContent = `${state.compareIds.length} / 3`;
    const names = state.compareIds.map((id) => state.projectMap.get(id)?.title || "已保存项目");
    $("#compare-names").textContent = names.length ? names.join(" · ") : "从项目卡片中选择";
    $("#compare-open").disabled = state.compareIds.length < 2;
    $$('[data-testid="compare-toggle"]').forEach((button) => {
      const active = state.compareIds.includes(button.dataset.compare);
      button.setAttribute("aria-pressed", String(active));
      button.closest(".project-card")?.classList.toggle("is-compared", active);
    });
  }

  function radarPoint(index, value, radius) {
    const angle = -Math.PI / 2 + index * Math.PI / 2;
    return [290 + Math.cos(angle) * radius * value / 100, 207 + Math.sin(angle) * radius * value / 100];
  }
  function renderCompareChart(projects) {
    const axes = projects[0]?.radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    const radius = 126;
    const grids = [25, 50, 75, 100].map((level) => `<polygon class="grid-line" points="${axes.map((_, index) => radarPoint(index, level, radius).join(",")).join(" ")}"/>`).join("");
    const axisLines = axes.map((_, index) => { const point = radarPoint(index, 100, radius); return `<line class="axis-line" x1="290" y1="207" x2="${point[0]}" y2="${point[1]}"/>`; }).join("");
    const labels = axes.map((axis, index) => { const point = radarPoint(index, 100, radius + 30); return `<text x="${point[0]}" y="${point[1] + 4}" text-anchor="${index === 0 ? "middle" : index === 2 ? "middle" : index === 1 ? "start" : "end"}">${escapeHtml(axis)}</text>`; }).join("");
    const shapes = projects.map((project, projectIndex) => {
      const points = axes.map((axis, index) => radarPoint(index, project.metrics[axis] || 0, radius).join(",")).join(" ");
      const dots = axes.map((axis, index) => { const point = radarPoint(index, project.metrics[axis] || 0, radius); return `<circle class="radar-point" cx="${point[0]}" cy="${point[1]}" r="3.5" fill="${compareColors[projectIndex]}"/>`; }).join("");
      return `<polygon class="radar-shape" points="${points}" fill="${compareColors[projectIndex]}" stroke="${compareColors[projectIndex]}"/>${dots}`;
    }).join("");
    return `<svg class="compare-chart" data-testid="compare-chart" viewBox="0 0 580 420" role="img" aria-label="所选项目四维能力雷达对比图">${grids}${axisLines}${labels}${shapes}</svg>`;
  }

  function openCompare() {
    const projects = state.compareIds.map((id) => state.projectMap.get(id)).filter(Boolean);
    if (projects.length < 2) { toast("至少选择两份项目才能横向对比"); return; }
    modalOrigin = document.activeElement;
    const projectLabel = (project, index) => `项目 ${String.fromCharCode(65 + index)} · ${project.categoryLabel}`;
    const axes = projects[0]?.radarAxes || [];
    const rows = [
      ["工程复杂度", (project) => project.depthScore],
      ["标准接入", (project) => project.durationHint],
      ["更新时间", (project) => project.date],
      ...axes.map((axis) => [axis, (project) => project.metrics[axis]])
    ];
    const table = `<div class="compare-table-card"><div class="chart-head"><h3>关键指标并排表</h3><p>同口径快速对照</p></div><div class="compare-table-scroll" tabindex="0" aria-label="可横向滚动的项目指标对比表"><table class="compare-table"><thead><tr><th>指标</th>${projects.map((project, index) => `<th><span style="color:${compareColors[index]}">●</span> ${escapeHtml(projectLabel(project, index))}</th>`).join("")}</tr></thead><tbody>${rows.map(([label, read]) => `<tr><th>${escapeHtml(label)}</th>${projects.map((project) => `<td>${escapeHtml(read(project))}</td>`).join("")}</tr>`).join("")}</tbody></table></div></div>`;
    const overview = `<div class="compare-overview"><div class="chart-card"><div class="chart-head"><h3>四维能力基线</h3><p>${projects.map((project, index) => `<span style="color:${compareColors[index]}">● ${escapeHtml(projectLabel(project, index))}</span>`).join(" &nbsp; ")}</p></div>${renderCompareChart(projects)}</div>${table}</div>`;
    const details = `<div class="compare-grid" style="--compare-count:${projects.length}">${projects.map((project, index) => `<article class="compare-column" style="border-top:3px solid ${compareColors[index]}"><span class="category-tag" style="color:${compareColors[index]}">${escapeHtml(project.categoryLabel)}</span><h3>${escapeHtml(project.title)}</h3><div class="tag-list">${project.tags.map((tag) => `<span class="tag">${escapeHtml(tag)}</span>`).join("")}</div><p class="compare-scenario">${escapeHtml(project.scenario)}</p><ul class="compare-deliverables">${project.deliverables.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}</ul></article>`).join("")}</div>`;
    $("#compare-content").innerHTML = overview + details;
    $("#compare-modal").hidden = false;
    document.body.classList.add("modal-open");
    $("#compare-close").focus();
  }
  function closeCompare() {
    $("#compare-modal").hidden = true;
    document.body.classList.remove("modal-open");
    if (modalOrigin && document.contains(modalOrigin)) modalOrigin.focus({ preventScroll: true });
  }

  function renderPlannerControls() {
    const catalog = state.plannerCatalog;
    $("#est-types").innerHTML = catalog.modes.map((mode) => `<button class="mode-option" data-testid="est-type" data-mode="${escapeHtml(mode.id)}" type="button" aria-pressed="false"><span class="radio-dot" aria-hidden="true"></span><span><strong>${escapeHtml(mode.label)}</strong><small>${escapeHtml(mode.description)}</small></span></button>`).join("");
    $("#est-addons").innerHTML = catalog.addons.map((addon) => `<button class="addon-option" data-testid="est-addon" data-addon="${escapeHtml(addon.id)}" type="button" aria-pressed="false"><span class="check-box" aria-hidden="true"></span><span><strong>${escapeHtml(addon.label)}</strong><small>+${addon.addWeeks} 周 · +${addon.addMinK}–${addon.addMaxK}k</small></span></button>`).join("");
    $("#est-scale").innerHTML = catalog.scales.map((scale) => `<option value="${escapeHtml(scale.id)}">${escapeHtml(scale.label)}</option>`).join("");
    $("#est-start-week").innerHTML = catalog.calendarWeeks.filter((week) => week.selectableAsStart).map((week) => `<option value="${escapeHtml(week.week)}">${escapeHtml(week.label)} · ${escapeHtml(week.week)}</option>`).join("");
    renderCalendar();
  }

  function syncPlannerControls() {
    if (!state.plan || !state.plannerCatalog) return;
    $$('[data-testid="est-type"]').forEach((button) => button.setAttribute("aria-pressed", String(button.dataset.mode === state.plan.modeId)));
    $$('[data-testid="est-addon"]').forEach((button) => button.setAttribute("aria-pressed", String(state.plan.addonIds.includes(button.dataset.addon))));
    $("#est-scale").value = state.plan.scaleId;
    $("#est-start-week").value = state.plan.startWeek;
  }

  function renderCalendar() {
    if (!state.plannerCatalog) return;
    const result = state.planResult;
    const startIndex = result ? state.plannerCatalog.calendarWeeks.findIndex((week) => week.week === result.startWeek) : state.plannerCatalog.calendarWeeks.findIndex((week) => week.week === state.plan.startWeek);
    const busySet = new Set((result?.conflict.busyWeeks || []).map((week) => week.week));
    $("#calendar-grid").innerHTML = state.plannerCatalog.calendarWeeks.map((week) => {
      const inPlan = result ? week.index >= startIndex && week.index < startIndex + result.totalWeeks : false;
      const conflict = inPlan && busySet.has(week.week);
      return `<div class="week-cell ${week.busy ? "is-busy" : ""} ${week.week === state.plan.startWeek ? "is-start" : ""} ${inPlan ? "is-in-plan" : ""} ${conflict ? "is-conflict" : ""}" data-week="${escapeHtml(week.week)}" title="${escapeHtml(week.busyReason || "开放档期")}"><strong>${escapeHtml(week.week.replace("2026-", "W").replace("2027-", "W"))}</strong><small>${escapeHtml(week.label)}</small></div>`;
    }).join("");
  }

  function schedulePlan(delay = 90) {
    clearTimeout(planTimer);
    const channel = channels.plan;
    if (channel.controller) channel.controller.abort();
    channel.seq += 1;
    planTimer = setTimeout(runPlan, delay);
  }
  async function runPlan() {
    if (!state.plan) return;
    const channel = channels.plan;
    if (channel.controller) channel.controller.abort();
    const controller = new AbortController();
    channel.controller = controller;
    const seq = ++channel.seq;
    $("#est-result").setAttribute("aria-busy", "true");
    $("#result-state").textContent = "更新中";
    $("#result-state").className = "result-state";
    try {
      const result = await API.evaluatePlan(clone(state.plan), { signal: controller.signal });
      if (seq !== channel.seq) return;
      state.planResult = result;
      renderPlanResult(result);
    } catch (error) {
      if (error.code === "ABORTED" || seq !== channel.seq) return;
      $("#result-state").textContent = "测算失败";
      toast(error.message || "暂时无法测算，请重试");
    } finally {
      if (seq === channel.seq) $("#est-result").setAttribute("aria-busy", "false");
    }
  }

  function isPlanCurrent() {
    const result = state.planResult;
    const plan = state.plan;
    return Boolean(result && plan
      && result.modeId === plan.modeId
      && result.scaleId === plan.scaleId
      && result.startWeek === plan.startWeek
      && [...result.addonIds].sort().join("|") === [...plan.addonIds].sort().join("|"));
  }

  function renderPlanResult(result) {
    $("#budget-range").textContent = `¥ ${result.budgetMinK}k – ${result.budgetMaxK}k`;
    $("#total-weeks").textContent = `${result.totalWeeks} 周`;
    $("#start-window").textContent = result.startWeekLabel;
    $("#scale-label").textContent = result.scaleLabel;
    const conflictBox = $("#conflict-box");
    conflictBox.hidden = !result.conflict.hasConflict;
    if (result.conflict.hasConflict) {
      conflictBox.innerHTML = `<strong>排期冲突 · 暂不可带入咨询</strong><p>${escapeHtml(result.conflict.message)}</p><button type="button" data-auto-shift>顺延到连续空闲周 →</button>`;
    } else {
      conflictBox.innerHTML = "";
    }
    $("#result-state").textContent = result.conflict.hasConflict ? "需要调整档期" : "档期可行";
    $("#result-state").className = `result-state ${result.conflict.hasConflict ? "is-conflict" : "is-ready"}`;
    $("#est-milestones").innerHTML = result.milestones.map((milestone, index) => `<li><span class="milestone-dot">${index + 1}</span><span class="milestone-copy"><strong>${escapeHtml(milestone.title)}</strong><small>${escapeHtml(milestone.deliverable)}</small></span><span class="milestone-week">${escapeHtml(milestone.weekRangeLabel)}</span></li>`).join("");
    $("#milestone-count").textContent = `${result.milestones.length} PHASES`;
    renderCalendar();
  }

  function findFeasibleStart(totalWeeks) {
    const weeks = state.plannerCatalog.calendarWeeks;
    const currentIndex = weeks.findIndex((week) => week.week === state.plan.startWeek);
    const candidates = weeks.map((_, index) => index).filter((index) => weeks[index].selectableAsStart && index >= currentIndex);
    const fallback = weeks.map((_, index) => index).filter((index) => weeks[index].selectableAsStart && index < currentIndex);
    for (const index of [...candidates, ...fallback]) {
      const span = weeks.slice(index, index + totalWeeks);
      if (span.length === totalWeeks && span.every((week) => !week.busy)) return weeks[index].week;
    }
    return null;
  }
  function shiftToFeasibleWeek() {
    if (!state.planResult) return;
    const target = findFeasibleStart(state.planResult.totalWeeks);
    if (!target) { toast("近期 14 周内没有完整空闲窗口，请缩短周期或线下沟通"); return; }
    commitWorkbench(() => { state.plan.startWeek = target; });
    toast("已顺延到最近连续空闲档期");
  }

  function parseRoute() {
    const article = location.hash.match(/^#\/article\/([^/?#]+)/);
    if (article) return { type: "article", id: decodeURIComponent(article[1]) };
    const project = location.hash.match(/^#\/project\/([^/?#]+)/);
    if (project) return { type: "project", id: decodeURIComponent(project[1]) };
    return { type: "list" };
  }
  function handleRoute() {
    const route = parseRoute();
    if (state.route && JSON.stringify(state.route) === JSON.stringify(route)) return;
    const previousRoute = state.route;
    if (route.type === "list") {
      const returning = state.route && state.route.type !== "list";
      if (!returning && location.hash && !location.hash.startsWith("#/")) state.listHash = location.hash;
      state.route = route;
      $("#detail-view").hidden = true;
      $("#catalog").hidden = false;
      $("#reading-progress").hidden = true;
      document.body.classList.remove("is-detail");
      if (returning) {
        const snapshot = state.listSnapshot;
        requestAnimationFrame(() => {
          if (snapshot) {
            window.scrollTo({ top: snapshot.scrollY, behavior: "instant" });
            const focusTarget = snapshot.focusSelector ? $(snapshot.focusSelector) : null;
            if (focusTarget) focusTarget.focus({ preventScroll: true });
          } else {
            const section = $("#notes");
            if (section) section.scrollIntoView({ block: "start" });
          }
        });
      }
      return;
    }
    if (!state.route || state.route.type === "list") {
      state.listSnapshot = {
        scrollY: window.scrollY,
        focusSelector: route.type === "article" ? `[data-testid="article-open"][data-id="${route.id}"]` : `[data-testid="project-open"][data-id="${route.id}"]`
      };
    }
    state.route = route;
    state.listHash = state.listHash || "#/";
    $("#catalog").hidden = true;
    $("#detail-view").hidden = false;
    $("#reading-progress").hidden = route.type !== "article";
    document.body.classList.add("is-detail");
    window.scrollTo({ top: 0, behavior: "instant" });
    loadDetail(route, Boolean(previousRoute && previousRoute.type === route.type));
  }
  function openDetail(type, id) {
    if (parseRoute().type === type && parseRoute().id === id) return;
    location.hash = `#/${type}/${encodeURIComponent(id)}`;
  }
  function backToList() {
    location.hash = state.listHash || "#/";
  }

  async function loadDetail(route, keepCurrent = false) {
    const channel = channels.detail;
    if (channel.controller) channel.controller.abort();
    const controller = new AbortController();
    channel.controller = controller;
    const seq = ++channel.seq;
    if (keepCurrent && $("[data-testid='detail-title']", $("#detail-view"))) {
      $("#detail-view").setAttribute("aria-busy", "true");
    } else {
      $("#detail-view").innerHTML = '<div class="detail-loading"><span>正在打开本地档案…</span></div>';
    }
    try {
      const data = await API.getDetail({ type: route.type, id: route.id }, { signal: controller.signal });
      if (seq !== channel.seq || JSON.stringify(state.route) !== JSON.stringify(route)) return;
      if (data.type === "article") renderArticleDetail(data.item);
      else renderProjectDetail(data.item);
    } catch (error) {
      if (error.code === "ABORTED" || seq !== channel.seq) return;
      $("#detail-view").innerHTML = `<div class="detail-error"><p class="section-kicker">NOT FOUND</p><h2>这份档案暂时打不开</h2><p>${escapeHtml(error.message || "详情载入失败，请返回列表重试。")}</p><button class="button button-primary" data-testid="detail-back" type="button">返回列表</button></div>`;
    } finally {
      if (seq === channel.seq) $("#detail-view").setAttribute("aria-busy", "false");
    }
  }

  function detailTopbar() {
    return `<div class="detail-topbar"><button class="detail-back" data-testid="detail-back" type="button">← 返回项目与手记</button><button class="detail-share" data-share-link type="button">复制分享链接</button></div>`;
  }
  function renderArticleDetail(article) {
    $("#detail-view").innerHTML = `${detailTopbar()}<div class="detail-layout"><aside class="article-toc" data-testid="article-toc"><h3>IN THIS NOTE</h3><ol>${article.toc.map((item) => `<li><a href="#${escapeHtml(item.id)}" data-toc="${escapeHtml(item.id)}">${escapeHtml(item.title)}</a></li>`).join("")}</ol><div class="toc-progress" id="toc-progress">阅读进度 0%</div></aside><article class="detail-article"><div class="detail-kicker"><span class="category-tag">${escapeHtml(article.category)}</span><span>${escapeHtml(article.date)}</span><span>·</span><span>${escapeHtml(article.readingMinutes)} 分钟阅读</span></div><h1 class="detail-title" data-testid="detail-title">${escapeHtml(article.title)}</h1><p class="detail-deck">${escapeHtml(article.summary)}</p><div class="detail-body" data-testid="detail-body">${article.bodyHtml}</div><div class="detail-nav"><button data-testid="article-prev" data-article="${escapeHtml(article.prevArticle.id)}" type="button"><small>← 上一篇</small><strong>${escapeHtml(article.prevArticle.title)}</strong></button><button data-testid="article-next" data-article="${escapeHtml(article.nextArticle.id)}" type="button"><small>下一篇 →</small><strong>${escapeHtml(article.nextArticle.title)}</strong></button></div></article></div>`;
    $$("table", $("#detail-view")).forEach((table) => {
      const wrapper = document.createElement("div");
      wrapper.className = "table-scroll";
      wrapper.tabIndex = 0;
      wrapper.setAttribute("aria-label", "可横向滚动的数据表格");
      table.parentNode.insertBefore(wrapper, table);
      wrapper.appendChild(table);
    });
    updateReadingProgress();
  }
  function renderProjectDetail(project) {
    const favorite = state.favorites.has(project.id);
    const compared = state.compareIds.includes(project.id);
    $("#detail-view").innerHTML = `${detailTopbar()}<article class="project-detail"><header class="project-detail-head"><div><div class="detail-kicker"><span class="category-tag">${escapeHtml(project.categoryLabel)}</span><span>${escapeHtml(project.date)}</span><span>·</span><span>${escapeHtml(project.durationHint)}</span></div><h1 class="detail-title" data-testid="detail-title">${escapeHtml(project.title)}</h1></div><div class="project-depth-ring" style="--depth:${project.depthScore}"><div><strong>${escapeHtml(project.depthScore)}</strong><span>工程复杂度</span></div></div></header><div class="project-detail-grid"><div data-testid="detail-body"><h2>问题与解决路径</h2>${project.detailParagraphs.map((paragraph) => `<p>${escapeHtml(paragraph)}</p>`).join("")}<h2>量化能力基线</h2><div class="metric-bars">${project.metricList.map((metric) => `<div class="metric-bar"><span>${escapeHtml(metric.axis)}</span><span class="metric-track"><i style="width:${metric.score}%"></i></span><strong>${metric.score}</strong></div>`).join("")}</div><h2>架构备注</h2><p>${escapeHtml(project.architectureNotes)}</p></div><aside class="project-facts"><dl><div><dt>适用场景</dt><dd>${escapeHtml(project.scenario)}</dd></div><div><dt>标准交付物</dt><dd>${project.deliverables.map(escapeHtml).join("<br />")}</dd></div></dl><button class="button button-primary" data-detail-compare="${escapeHtml(project.id)}" type="button">${compared ? "移出对比" : "加入横向对比"}</button><button class="button button-quiet" data-detail-favorite="${escapeHtml(project.id)}" type="button" aria-pressed="${favorite}">${favorite ? "已收藏" : "收藏此项目"}</button></aside></div></article>`;
  }

  function updateReadingProgress() {
    if (readingFrame) return;
    readingFrame = requestAnimationFrame(() => {
      readingFrame = 0;
      if (!state.route || state.route.type !== "article") return;
      const body = $('[data-testid="detail-body"]');
      const progress = $("#reading-progress");
      if (!body || !progress) return;
      const rect = body.getBoundingClientRect();
      const total = Math.max(1, body.offsetHeight - window.innerHeight * 0.45);
      const passed = Math.max(0, -rect.top + window.innerHeight * 0.28);
      const percent = Math.min(100, Math.max(0, Math.round(passed / total * 100)));
      progress.hidden = false;
      progress.innerHTML = `<span style="width:${percent}%"></span>`;
      const label = $("#toc-progress");
      if (label) label.textContent = `阅读进度 ${percent}%`;
      const links = $$("[data-toc]");
      let activeId = "";
      for (const link of links) {
        const heading = document.getElementById(link.dataset.toc);
        if (heading && heading.getBoundingClientRect().top <= window.innerHeight * 0.34) activeId = link.dataset.toc;
      }
      links.forEach((link) => link.classList.toggle("is-active", link.dataset.toc === activeId));
    });
  }

  async function copyText(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (_) {}
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0";
    document.body.appendChild(textarea);
    textarea.select();
    let copied = false;
    try { copied = document.execCommand("copy"); } catch (_) {}
    textarea.remove();
    return copied;
  }

  function formValues() {
    return {
      name: $("#contact-name").value,
      email: $("#contact-email").value,
      message: $("#contact-message").value
    };
  }
  function saveDraft() {
    if (state.receipt) return;
    store("draft", formValues());
    $("#draft-state").textContent = "草稿已保存";
    clearTimeout(saveDraft.timer);
    saveDraft.timer = setTimeout(() => { $("#draft-state").textContent = "草稿自动保存"; }, 1200);
  }
  function restoreDraft() {
    const draft = readStored("draft", null);
    if (!draft || typeof draft !== "object") return;
    for (const key of ["name", "email", "message"]) {
      if (typeof draft[key] === "string") $(`#contact-${key}`).value = draft[key];
    }
    updateMessageCount();
  }
  function updateMessageCount() {
    $("#message-count").textContent = String($("#contact-message").value.length);
  }
  function fieldError(name, message) {
    const input = $(`#contact-${name}`);
    let error = input.parentElement.querySelector(".field-error");
    if (!error) {
      error = document.createElement("small");
      error.className = "field-error";
      input.parentElement.appendChild(error);
    }
    error.textContent = message || "";
    error.hidden = !message;
    input.setAttribute("aria-invalid", message ? "true" : "false");
    if (message) input.setAttribute("aria-describedby", "error-" + name);
    else input.removeAttribute("aria-describedby");
    if (message) error.id = "error-" + name;
  }
  function validateField(name) {
    const value = $(`#contact-${name}`).value.trim();
    let message = "";
    if (name === "name" && (!value || value.length > 60)) message = "请填写 1–60 字的姓名或团队称呼。";
    if (name === "email" && !/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(value)) message = "请填写格式正确的回复邮箱。";
    if (name === "message" && (value.length < 10 || value.length > 500)) message = `合作留言需在 10–500 字之间（当前 ${value.length} 字）。`;
    fieldError(name, message);
    return !message;
  }
  function setFormError(message, retryable = false) {
    const box = $("#contact-error");
    box.hidden = !message;
    box.innerHTML = message ? `${escapeHtml(message)}${retryable ? '<button type="button" data-retry-submit>立即重试</button>' : ""}` : "";
  }
  function applyWorkbenchToContact() {
    if (!state.planResult) { toast("测算结果尚未就绪，请稍候"); return; }
    if (!isPlanCurrent()) { toast("测算正在更新，请稍候再带入"); return; }
    if (state.planResult.conflict.hasConflict) {
      toast("请先顺延冲突档期，再带入咨询单");
      $("#planner").scrollIntoView({ behavior: "smooth", block: "start" });
      $("#conflict-box").scrollIntoView({ behavior: "smooth", block: "center" });
      return;
    }
    const projects = state.compareIds.map((id) => state.projectMap.get(id)?.title).filter(Boolean);
    const result = state.planResult;
    const block = `—— 工作台方案 ——\n参考项目：${projects.length ? projects.join(" / ") : "暂未选择"}\n意向排期：${result.modeLabel}｜${result.startWeekLabel}启动｜共 ${result.totalWeeks} 周｜参考预算 ¥${result.budgetMinK}k–${result.budgetMaxK}k\n—— 方案结束 ——`;
    const textarea = $("#contact-message");
    const current = textarea.value;
    const pattern = /—— 工作台方案 ——[\s\S]*?—— 方案结束 ——/;
    let next;
    if (pattern.test(current)) next = current.replace(pattern, block);
    else next = current.trim() ? `${current.replace(/\s+$/, "")}\n\n${block}` : block;
    if (next.length > 500) { toast("带入后留言会超过 500 字，请先精简原有留言"); return; }
    textarea.value = next;
    updateMessageCount();
    saveDraft();
    fieldError("message", "");
    setFormError("");
    $("#contact").scrollIntoView({ behavior: "smooth", block: "start" });
    setTimeout(() => { textarea.focus({ preventScroll: true }); textarea.setSelectionRange(textarea.value.length, textarea.value.length); }, 350);
    toast("方案已带入，原有留言已保留");
  }

  async function submitInquiry(event) {
    event.preventDefault();
    if (state.submitting || state.receipt) return;
    const valid = ["name", "email", "message"].map((name) => {
      state.touched[name] = true;
      return validateField(name);
    });
    if (!valid.every(Boolean)) {
      setFormError("请先修正标红字段，再提交咨询。");
      const firstInvalid = $('[aria-invalid="true"]');
      firstInvalid?.focus();
      return;
    }
    if (!state.planResult) { setFormError("排期测算尚未完成，请稍候再提交。"); return; }
    if (!isPlanCurrent()) { setFormError("排期测算正在更新，请稍候再提交。"); return; }
    if (state.planResult.conflict.hasConflict) {
      setFormError("当前排期仍有冲突，请先在规划台顺延至空闲档期。");
      $("#planner").scrollIntoView({ behavior: "smooth" });
      return;
    }
    state.submitting = true;
    setFormError("");
    const button = $("#contact-submit");
    button.disabled = true;
    button.textContent = "正在安全提交…";
    $("#contact-form").setAttribute("aria-busy", "true");
    try {
      const receipt = await API.submitInquiry({
        ...formValues(),
        comparedProjectIds: [...state.compareIds],
        planSnapshot: clone(state.plan)
      });
      state.receipt = receipt;
      removeStored("draft");
      $("#receipt-id").textContent = receipt.inquiryId;
      $("#receipt-summary").textContent = receipt.formattedSummary;
      $("#contact-receipt").hidden = false;
      button.textContent = "咨询已提交";
      $("#draft-state").textContent = "已生成回执";
      $("#contact-receipt").focus({ preventScroll: true });
      $("#contact-receipt").scrollIntoView({ behavior: "smooth", block: "center" });
    } catch (error) {
      if (error.code === "VALIDATION_ERROR" && error.field) {
        validateField(error.field);
        setFormError(error.message);
        $(`#contact-${error.field}`)?.focus();
      } else {
        setFormError(error.message || "提交失败，请稍后重试。", Boolean(error.retryable));
      }
      button.textContent = error.retryable ? "重试提交" : "提交合作咨询";
    } finally {
      state.submitting = false;
      button.disabled = Boolean(state.receipt);
      $("#contact-form").setAttribute("aria-busy", "false");
    }
  }

  function bindEvents() {
    $("#theme-toggle").addEventListener("click", () => applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark"));
    $("#workbench-undo").addEventListener("click", undoWorkbench);
    $("#workbench-redo").addEventListener("click", redoWorkbench);
    $("#search-input").addEventListener("input", (event) => {
      state.filters.query = event.target.value;
      store("filters", state.filters);
      clearTimeout(searchTimer);
      if (channels.query.controller) channels.query.controller.abort();
      channels.query.seq += 1;
      searchTimer = setTimeout(runQuery, 160);
    });
    $("#category-filter").addEventListener("click", (event) => {
      const button = event.target.closest("[data-category]");
      if (!button) return;
      state.filters.category = button.dataset.category;
      $$('[data-testid="category-option"]').forEach((item) => item.setAttribute("aria-pressed", String(item === button)));
      store("filters", state.filters);
      runQuery();
    });
    $("#favorite-filter").addEventListener("click", () => {
      state.filters.favoritesOnly = !state.filters.favoritesOnly;
      $("#favorite-filter").setAttribute("aria-pressed", String(state.filters.favoritesOnly));
      store("filters", state.filters);
      runQuery();
    });
    $("#sort-control").addEventListener("change", (event) => {
      state.filters.sortBy = event.target.value;
      store("filters", state.filters);
      runQuery();
    });
    $("#empty-reset").addEventListener("click", resetFilters);
    $("#empty-state").addEventListener("click", (event) => {
      const suggestion = event.target.closest("[data-suggestion]");
      if (!suggestion) return;
      state.filters.query = suggestion.dataset.suggestion;
      $("#search-input").value = state.filters.query;
      store("filters", state.filters);
      runQuery();
    });
    $("#project-list").addEventListener("click", (event) => {
      const favorite = event.target.closest("[data-favorite]");
      const compare = event.target.closest("[data-compare]");
      const open = event.target.closest("[data-testid='project-open']");
      if (favorite) toggleFavorite(favorite.dataset.favorite);
      else if (compare) toggleCompare(compare.dataset.compare);
      else if (open) openDetail("project", open.dataset.id);
    });
    $("#article-list").addEventListener("click", (event) => {
      const open = event.target.closest("[data-testid='article-open']");
      if (open) openDetail("article", open.dataset.id);
    });
    $("#compare-clear").addEventListener("click", () => commitWorkbench(() => { state.compareIds = []; }));
    $("#compare-open").addEventListener("click", openCompare);
    $("#compare-close").addEventListener("click", closeCompare);
    $("#compare-modal").addEventListener("click", (event) => { if (event.target === $("#compare-modal")) closeCompare(); });
    $("#compare-to-contact").addEventListener("click", () => { closeCompare(); applyWorkbenchToContact(); });
    $("#est-types").addEventListener("click", (event) => {
      const button = event.target.closest("[data-mode]");
      if (!button || button.dataset.mode === state.plan.modeId) return;
      commitWorkbench(() => { state.plan.modeId = button.dataset.mode; });
    });
    $("#est-addons").addEventListener("click", (event) => {
      const button = event.target.closest("[data-addon]");
      if (!button) return;
      commitWorkbench(() => {
        const id = button.dataset.addon;
        state.plan.addonIds = state.plan.addonIds.includes(id) ? state.plan.addonIds.filter((item) => item !== id) : [...state.plan.addonIds, id];
      });
    });
    $("#est-scale").addEventListener("change", (event) => {
      if (event.target.value === state.plan.scaleId) return;
      commitWorkbench(() => { state.plan.scaleId = event.target.value; });
    });
    $("#est-start-week").addEventListener("change", (event) => {
      if (event.target.value === state.plan.startWeek) return;
      commitWorkbench(() => { state.plan.startWeek = event.target.value; });
    });
    $("#est-reset").addEventListener("click", () => {
      commitWorkbench(() => { state.plan = clone(state.defaultPlan); });
      toast("已恢复默认测算配置");
    });
    $("#est-result").addEventListener("click", (event) => { if (event.target.closest("[data-auto-shift]")) shiftToFeasibleWeek(); });
    $("#est-apply-to-contact").addEventListener("click", applyWorkbenchToContact);
    $("#contact-form").addEventListener("submit", submitInquiry);
    $("#contact-error").addEventListener("click", (event) => { if (event.target.closest("[data-retry-submit]")) submitInquiry(new Event("submit", { cancelable: true })); });
    for (const name of ["name", "email", "message"]) {
      $(`#contact-${name}`).addEventListener("input", () => {
        updateMessageCount();
        saveDraft();
        if (state.touched[name] || $(`#contact-${name}`).getAttribute("aria-invalid") === "true") validateField(name);
        if (!$("#contact-error").hidden) setFormError("");
      });
      $(`#contact-${name}`).addEventListener("blur", () => { state.touched[name] = true; validateField(name); });
    }
    $("#contact-copy").addEventListener("click", async () => {
      if (!state.receipt) return;
      const button = $("#contact-copy");
      button.textContent = "✓ 已复制";
      const copied = await copyText(state.receipt.formattedSummary);
      if (!copied) {
        button.textContent = "复制回执摘要";
        toast("复制失败，请手动选择摘要");
        return;
      }
      setTimeout(() => { button.textContent = "复制回执摘要"; }, 1400);
    });
    $("#receipt-dismiss").addEventListener("click", () => { $("#contact-receipt").hidden = true; $("#contact-name").focus(); });
    $("#detail-view").addEventListener("click", async (event) => {
      const back = event.target.closest('[data-testid="detail-back"]');
      const toc = event.target.closest("[data-toc]");
      const article = event.target.closest("[data-article]");
      const compare = event.target.closest("[data-detail-compare]");
      const favorite = event.target.closest("[data-detail-favorite]");
      const share = event.target.closest("[data-share-link]");
      if (back) backToList();
      else if (toc) {
        event.preventDefault();
        document.getElementById(toc.dataset.toc)?.scrollIntoView({ behavior: "smooth", block: "start" });
        history.replaceState(null, "", `#/${state.route.type}/${encodeURIComponent(state.route.id)}`);
      } else if (article) openDetail("article", article.dataset.article);
      else if (compare) {
        toggleCompare(compare.dataset.detailCompare);
        compare.textContent = state.compareIds.includes(compare.dataset.detailCompare) ? "移出对比" : "加入横向对比";
      } else if (favorite) {
        toggleFavorite(favorite.dataset.detailFavorite);
        const active = state.favorites.has(favorite.dataset.detailFavorite);
        favorite.textContent = active ? "已收藏" : "收藏此项目";
        favorite.setAttribute("aria-pressed", String(active));
      } else if (share) {
        const copied = await copyText(location.href);
        toast(copied ? "分享链接已复制" : "复制失败，请从地址栏复制链接");
      }
    });
    document.addEventListener("click", (event) => {
      const scrollLink = event.target.closest("[data-scroll]");
      if (!scrollLink) return;
      event.preventDefault();
      const target = document.getElementById(scrollLink.dataset.scroll);
      if (!target) return;
      if (state.route?.type !== "list") {
        state.listHash = "#" + scrollLink.dataset.scroll;
        location.hash = "#/";
        setTimeout(() => target.scrollIntoView({ behavior: "smooth", block: "start" }), 60);
      } else {
        state.listHash = "#" + scrollLink.dataset.scroll;
        target.scrollIntoView({ behavior: "smooth", block: "start" });
        history.replaceState(null, "", state.listHash);
      }
    });
    document.addEventListener("keydown", (event) => {
      const editable = event.target.closest("input, textarea, select, [contenteditable='true']");
      if (event.key === "/" && !editable && $("#compare-modal").hidden) {
        event.preventDefault();
        if (state.route?.type !== "list") backToList();
        setTimeout(() => $("#search-input").focus(), 50);
      }
      if (editable) return;
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "z") {
        event.preventDefault();
        if (event.shiftKey) redoWorkbench(); else undoWorkbench();
      } else if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "y") {
        event.preventDefault();
        redoWorkbench();
      }
      if (!$("#compare-modal").hidden) {
        if (event.key === "Escape") { event.preventDefault(); closeCompare(); }
        if (event.key === "Tab") {
          const focusable = $$('button:not(:disabled), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])', $("#compare-panel")).filter((el) => el.offsetParent !== null);
          if (!focusable.length) return;
          const first = focusable[0];
          const last = focusable[focusable.length - 1];
          if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
          else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
        }
      }
    });
    window.addEventListener("hashchange", handleRoute);
    window.addEventListener("scroll", updateReadingProgress, { passive: true });
    window.addEventListener("resize", updateReadingProgress, { passive: true });
  }

  function resetFilters() {
    state.filters = { query: "", category: "all", sortBy: "featured", favoritesOnly: false };
    store("filters", state.filters);
    renderFilters();
    runQuery();
  }

  function init() {
    applyTheme(readStored("theme", "light"));
    restoreDraft();
    bindEvents();
    renderCompareBar();
    updateHistoryButtons();
    loadBootstrap();
  }
  init();
})();

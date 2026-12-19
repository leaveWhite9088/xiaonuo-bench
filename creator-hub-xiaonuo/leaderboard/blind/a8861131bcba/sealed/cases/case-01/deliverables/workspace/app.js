(function () {
  "use strict";

  const API = window.LincheMockAPI;
  const STORAGE_KEY = "linche_hub_state_v1";

  const state = {
    theme: "light",
    bootstrap: null,
    query: "",
    category: "all",
    sortBy: "featured",
    favoritesOnly: false,
    favoriteIds: [],
    comparedIds: [],
    projectCache: {},
    projects: [],
    articles: [],
    plan: {
      modeId: "",
      addonIds: [],
      scaleId: "",
      startWeek: ""
    },
    evaluation: null,
    draft: {
      name: "",
      email: "",
      message: ""
    },
    lastScrollY: 0,
    isSubmitting: false,
    undoStack: [],
    redoStack: []
  };

  // 独立异步通道控制（防竞态与闪烁）
  const controllers = {
    catalog: { ac: null, seq: 0 },
    detail: { ac: null, seq: 0 },
    plan: { ac: null, seq: 0 }
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function loadPersisted() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return;
      const saved = JSON.parse(raw);
      if (saved.theme === "dark" || saved.theme === "light") state.theme = saved.theme;
      if (Array.isArray(saved.favoriteIds)) state.favoriteIds = saved.favoriteIds;
      if (Array.isArray(saved.comparedIds)) state.comparedIds = saved.comparedIds.slice(0, 3);
      if (saved.plan && typeof saved.plan === "object") {
        state.plan = Object.assign({}, state.plan, saved.plan);
      }
      if (saved.draft && typeof saved.draft === "object") {
        state.draft = Object.assign({}, state.draft, saved.draft);
      }
    } catch (_) {
      // 忽略损坏的本地存储
    }
  }

  function savePersisted() {
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          theme: state.theme,
          favoriteIds: state.favoriteIds,
          comparedIds: state.comparedIds,
          plan: state.plan,
          draft: state.draft
        })
      );
    } catch (_) {
      // 忽略存储配额错误
    }
  }

  function applyTheme(theme) {
    state.theme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", state.theme);
    const btn = $('[data-testid="theme-toggle"]');
    if (btn) btn.textContent = state.theme === "dark" ? "浅色" : "深色";
    savePersisted();
  }

  // 工作台撤销/重做栈（仅记录工作台配置：收藏、对比、排期）
  function takeSnapshot() {
    return JSON.stringify({
      favoriteIds: state.favoriteIds,
      comparedIds: state.comparedIds,
      plan: state.plan
    });
  }

  function pushHistory(beforeSnap) {
    const afterSnap = takeSnapshot();
    if (beforeSnap === afterSnap) return;
    state.undoStack.push(beforeSnap);
    if (state.undoStack.length > 40) state.undoStack.shift();
    state.redoStack = [];
    updateHistoryButtons();
  }

  function restoreSnapshot(snapStr) {
    const snap = JSON.parse(snapStr);
    state.favoriteIds = Array.isArray(snap.favoriteIds) ? snap.favoriteIds : [];
    state.comparedIds = Array.isArray(snap.comparedIds) ? snap.comparedIds.slice(0, 3) : [];
    state.plan = Object.assign({}, state.plan, snap.plan || {});
    savePersisted();
    renderProjects();
    renderCompareBar();
    renderEstimatorControls();
    evaluateCurrentPlan();
    if (state.favoritesOnly) fetchCatalog();
  }

  function undoWorkbench() {
    if (!state.undoStack.length) return;
    const current = takeSnapshot();
    const prev = state.undoStack.pop();
    state.redoStack.push(current);
    restoreSnapshot(prev);
    updateHistoryButtons();
  }

  function redoWorkbench() {
    if (!state.redoStack.length) return;
    const current = takeSnapshot();
    const next = state.redoStack.pop();
    state.undoStack.push(current);
    restoreSnapshot(next);
    updateHistoryButtons();
  }

  function updateHistoryButtons() {
    const undoBtn = $('[data-testid="workbench-undo"]');
    const redoBtn = $('[data-testid="workbench-redo"]');
    if (undoBtn) undoBtn.disabled = state.undoStack.length === 0;
    if (redoBtn) redoBtn.disabled = state.redoStack.length === 0;
  }

  // 首屏初始化
  async function init() {
    loadPersisted();
    applyTheme(state.theme);
    bindGlobalEvents();
    restoreDraftToForm();

    try {
      const boot = await API.getBootstrap();
      state.bootstrap = boot;

      // 若本地无有效排期配置，则使用默认配置
      if (!state.plan.modeId && boot.defaultPlan) {
        state.plan = JSON.parse(JSON.stringify(boot.defaultPlan));
      }

      renderHero(boot.profile);
      renderFilters(boot.categories, boot.sortOptions);
      renderEstimatorControls();

      await Promise.all([fetchCatalog(), evaluateCurrentPlan()]);
      handleRouteChange();
    } catch (err) {
      const empty = $('[data-testid="empty-state"]');
      if (empty) {
        empty.hidden = false;
        $("#empty-reason").textContent = "初始化加载失败：" + (err && err.message ? err.message : "未知错误");
      }
    }
  }

  function renderHero(profile) {
    if (!profile) return;
    $("#header-name").textContent = profile.name || "林澈";
    $("#header-studio").textContent = profile.studio || "独立 AI 工程顾问";
    $("#hero-location").textContent = (profile.location || "杭州") + " · " + (profile.studio || "独立顾问");
    $("#hero-title").textContent = `${profile.name} — ${profile.title}`;
    $("#hero-tagline").textContent = profile.tagline || "";
    $("#hero-bio").textContent = profile.bio || "";
    $('[data-testid="demo-notice"]').textContent = profile.demoNotice || "";
    $("#contact-email-note").textContent = `${profile.contactEmailNote || ""}（当前演示接收邮箱：${profile.contactEmail || ""}）`;

    const metricsEl = $("#hero-metrics");
    metricsEl.innerHTML = (profile.metrics || [])
      .map(
        (m) => `
        <div class="hero-metric-card">
          <span class="hero-metric-value">${escapeHtml(m.value)}</span>
          <span class="hero-metric-label">${escapeHtml(m.label)}</span>
        </div>`
      )
      .join("");
  }

  function renderFilters(categories, sortOptions) {
    const catEl = $('[data-testid="category-filter"]');
    catEl.innerHTML = (categories || [])
      .map(
        (c) => `
        <button
          type="button"
          class="btn btn-chip"
          data-testid="category-option"
          data-category="${escapeHtml(c.id)}"
          aria-pressed="${state.category === c.id ? "true" : "false"}"
          data-active="${state.category === c.id ? "true" : "false"}"
        >${escapeHtml(c.label)}</button>`
      )
      .join("");

    const sortEl = $('[data-testid="sort-control"]');
    sortEl.innerHTML = (sortOptions || [])
      .map((s) => `<option value="${escapeHtml(s.id)}">${escapeHtml(s.label)}</option>`)
      .join("");
    sortEl.value = state.sortBy;
  }

  async function fetchCatalog() {
    const ch = controllers.catalog;
    if (ch.ac) ch.ac.abort();
    ch.ac = new AbortController();
    const mySeq = ++ch.seq;

    const projList = $('[data-testid="project-list"]');
    const artList = $('[data-testid="article-list"]');
    projList.classList.add("is-loading");
    artList.classList.add("is-loading");

    try {
      const res = await API.queryCatalog(
        {
          query: state.query,
          category: state.category,
          sortBy: state.sortBy,
          favoritesOnly: state.favoritesOnly,
          favoriteIds: state.favoriteIds
        },
        { signal: ch.ac.signal }
      );

      if (mySeq !== ch.seq) return;

      state.projects = res.projects || [];
      state.articles = res.articles || [];
      state.projects.forEach((p) => {
        state.projectCache[p.id] = p;
      });

      renderProjects();
      renderArticles();
      renderCompareBar();
      updateEmptyState();
    } catch (err) {
      if (err && err.name === "AbortError") return;
    } finally {
      if (mySeq === ch.seq) {
        projList.classList.remove("is-loading");
        artList.classList.remove("is-loading");
      }
    }
  }

  function updateEmptyState() {
    const emptyEl = $('[data-testid="empty-state"]');
    const hasResults = state.projects.length > 0 || state.articles.length > 0;
    emptyEl.hidden = hasResults;
    if (!hasResults) {
      const parts = [];
      if (state.query.trim()) parts.push(`关键词「${state.query.trim()}」`);
      if (state.category !== "all") parts.push("当前分类");
      if (state.favoritesOnly) parts.push("已收藏筛选");
      $("#empty-reason").textContent = parts.length
        ? `在 ${parts.join(" + ")} 下未找到匹配内容，可一键重置或尝试下方推荐词。`
        : "当前暂无匹配内容。";
    }
  }

  function renderProjects() {
    const listEl = $('[data-testid="project-list"]');
    $("#projects-count").textContent = `共 ${state.projects.length} 项`;
    $("#fav-count").textContent = String(state.favoriteIds.length);

    listEl.innerHTML = state.projects
      .map((p) => {
        const isFav = state.favoriteIds.includes(p.id);
        const isCmp = state.comparedIds.includes(p.id);
        return `
        <article class="item-card" data-testid="project-card" data-id="${escapeHtml(p.id)}">
          <div>
            <div class="card-meta">
              <span class="tag-pill">${escapeHtml(p.categoryLabel || p.category)}</span>
              <span>${escapeHtml(p.durationHint || p.date)}</span>
            </div>
            <button type="button" class="card-title-btn" data-testid="project-open" data-id="${escapeHtml(p.id)}">
              ${escapeHtml(p.title)}
            </button>
            <p class="card-summary">${escapeHtml(p.summary)}</p>
            <div class="card-tags">
              ${(p.tags || []).slice(0, 4).map((t) => `<span class="tag-pill">${escapeHtml(t)}</span>`).join("")}
            </div>
          </div>
          <div class="card-actions">
            <button type="button" class="btn btn-outline btn-sm" data-testid="project-open" data-id="${escapeHtml(p.id)}">
              查看方案
            </button>
            <div class="card-actions-right">
              <button
                type="button"
                class="btn btn-chip btn-xs"
                data-testid="favorite-btn"
                data-id="${escapeHtml(p.id)}"
                aria-pressed="${isFav ? "true" : "false"}"
                data-favorited="${isFav ? "true" : "false"}"
              >${isFav ? "★ 已收藏" : "☆ 收藏"}</button>
              <button
                type="button"
                class="btn btn-chip btn-xs"
                data-testid="compare-toggle"
                data-id="${escapeHtml(p.id)}"
                aria-pressed="${isCmp ? "true" : "false"}"
                data-compared="${isCmp ? "true" : "false"}"
              >${isCmp ? "✓ 已选对比" : "+ 对比"}</button>
            </div>
          </div>
        </article>`;
      })
      .join("");
  }

  function renderArticles() {
    const listEl = $('[data-testid="article-list"]');
    $("#articles-count").textContent = `共 ${state.articles.length} 篇`;

    listEl.innerHTML = state.articles
      .map(
        (a) => `
        <article class="item-card" data-testid="article-card" data-id="${escapeHtml(a.id)}">
          <div>
            <div class="card-meta">
              <span class="tag-pill">${escapeHtml(a.category)}</span>
              <span>${escapeHtml(a.date)} · 约 ${escapeHtml(a.readingMinutes)} 分钟</span>
            </div>
            <button type="button" class="card-title-btn" data-testid="article-open" data-id="${escapeHtml(a.id)}">
              ${escapeHtml(a.title)}
            </button>
            <p class="card-summary">${escapeHtml(a.summary)}</p>
            <div class="card-tags">
              ${(a.tags || []).slice(0, 4).map((t) => `<span class="tag-pill">${escapeHtml(t)}</span>`).join("")}
            </div>
          </div>
          <div class="card-actions">
            <button type="button" class="btn btn-outline btn-sm" data-testid="article-open" data-id="${escapeHtml(a.id)}">
              阅读全文
            </button>
            <span class="section-count">${escapeHtml(a.tocCount || 0)} 个章节</span>
          </div>
        </article>`
      )
      .join("");
  }

  function renderCompareBar() {
    const bar = $('[data-testid="compare-bar"]');
    const countEl = $("#compare-count");
    const chipsEl = $("#compare-chips");
    countEl.textContent = String(state.comparedIds.length);
    bar.hidden = state.comparedIds.length === 0;

    chipsEl.innerHTML = state.comparedIds
      .map((id) => {
        const p = state.projectCache[id];
        const title = p ? p.title : id;
        return `<span class="compare-chip">${escapeHtml(title)}</span>`;
      })
      .join("");
  }

  function openComparePanel() {
    if (state.comparedIds.length === 0) return;
    const items = state.comparedIds.map((id) => state.projectCache[id]).filter(Boolean);
    if (items.length === 0) return;

    renderCompareSvg(items);
    renderCompareTable(items);
    $("#compare-modal").hidden = false;
  }

  function closeComparePanel() {
    $("#compare-modal").hidden = true;
  }

  function renderCompareSvg(items) {
    const svg = $('[data-testid="compare-chart"]');
    const legendEl = $("#compare-legend");
    const colors = ["#1d4e68", "#c2593f", "#2e7d5b"];
    const axes = (items[0] && items[0].radarAxes) || Object.keys(items[0].metrics || {});
    const cx = 230;
    const cy = 170;
    const radius = 110;
    const levels = 4;
    const n = axes.length;

    let gridSvg = "";
    for (let lv = 1; lv <= levels; lv++) {
      const r = (radius * lv) / levels;
      const pts = [];
      for (let i = 0; i < n; i++) {
        const angle = (Math.PI * 2 * i) / n - Math.PI / 2;
        pts.push(`${(cx + r * Math.cos(angle)).toFixed(1)},${(cy + r * Math.sin(angle)).toFixed(1)}`);
      }
      gridSvg += `<polygon points="${pts.join(" ")}" fill="none" stroke="currentColor" stroke-opacity="0.18" stroke-width="1" />`;
    }

    let axisSvg = "";
    for (let i = 0; i < n; i++) {
      const angle = (Math.PI * 2 * i) / n - Math.PI / 2;
      const x2 = cx + radius * Math.cos(angle);
      const y2 = cy + radius * Math.sin(angle);
      const lx = cx + (radius + 24) * Math.cos(angle);
      const ly = cy + (radius + 20) * Math.sin(angle);
      const anchor = Math.cos(angle) > 0.2 ? "start" : Math.cos(angle) < -0.2 ? "end" : "middle";
      axisSvg += `<line x1="${cx}" y1="${cy}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke="currentColor" stroke-opacity="0.22" stroke-width="1" />`;
      axisSvg += `<text x="${lx.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="${anchor}" dominant-baseline="middle" fill="currentColor" font-size="11.5">${escapeHtml(axes[i])}</text>`;
    }

    let polySvg = "";
    items.forEach((item, idx) => {
      const color = colors[idx % colors.length];
      const pts = axes.map((ax, i) => {
        const val = Number((item.metrics && item.metrics[ax]) || 0);
        const r = (Math.max(0, Math.min(100, val)) / 100) * radius;
        const angle = (Math.PI * 2 * i) / n - Math.PI / 2;
        return `${(cx + r * Math.cos(angle)).toFixed(1)},${(cy + r * Math.sin(angle)).toFixed(1)}`;
      });
      polySvg += `<polygon points="${pts.join(" ")}" fill="${color}" fill-opacity="0.22" stroke="${color}" stroke-width="2.2" />`;
    });

    svg.innerHTML = gridSvg + axisSvg + polySvg;
    legendEl.innerHTML = items
      .map(
        (item, idx) => `
        <span class="legend-item">
          <i class="legend-swatch" style="background:${colors[idx % colors.length]}"></i>
          <span>${escapeHtml(item.title)}</span>
        </span>`
      )
      .join("");
  }

  function renderCompareTable(items) {
    const table = $("#compare-table");
    const headers = items.map((p) => `<th>${escapeHtml(p.title)}</th>`).join("");
    const axes = (items[0] && items[0].radarAxes) || [];
    const metricRows = axes
      .map(
        (ax) => `
        <tr>
          <th>${escapeHtml(ax)}</th>
          ${items.map((p) => `<td>${escapeHtml((p.metrics && p.metrics[ax]) ?? "--")} / 100</td>`).join("")}
        </tr>`
      )
      .join("");

    table.innerHTML = `
      <thead>
        <tr>
          <th>对比维度</th>
          ${headers}
        </tr>
      </thead>
      <tbody>
        <tr>
          <th>业务方向</th>
          ${items.map((p) => `<td>${escapeHtml(p.categoryLabel || p.category)}</td>`).join("")}
        </tr>
        <tr>
          <th>建议周期</th>
          ${items.map((p) => `<td>${escapeHtml(p.durationHint || "--")}</td>`).join("")}
        </tr>
        <tr>
          <th>适用场景</th>
          ${items.map((p) => `<td>${escapeHtml(p.scenario || p.summary)}</td>`).join("")}
        </tr>
        <tr>
          <th>核心交付物</th>
          ${items.map((p) => `<td>${escapeHtml((p.deliverables || []).join("、"))}</td>`).join("")}
        </tr>
        ${metricRows}
      </tbody>`;
  }

  // 详情路由与阅读
  function openDetail(type, id) {
    state.lastScrollY = window.scrollY;
    location.hash = `#detail/${encodeURIComponent(type)}/${encodeURIComponent(id)}`;
  }

  function backToList() {
    location.hash = "#/";
  }

  async function handleRouteChange() {
    const hash = location.hash || "#/";
    const match = hash.match(/^#detail\/(project|article)\/(.+)$/);
    if (!match) {
      $("#detail-view").hidden = true;
      $("#list-view").hidden = false;
      window.scrollTo({ top: state.lastScrollY || 0, behavior: "auto" });
      return;
    }

    const type = decodeURIComponent(match[1]);
    const id = decodeURIComponent(match[2]);
    $("#list-view").hidden = true;
    $("#detail-view").hidden = false;
    window.scrollTo({ top: 0, behavior: "auto" });

    await loadDetail(type, id);
  }

  async function loadDetail(type, id) {
    const ch = controllers.detail;
    if (ch.ac) ch.ac.abort();
    ch.ac = new AbortController();
    const mySeq = ++ch.seq;

    const bodyEl = $('[data-testid="detail-body"]');
    bodyEl.classList.add("is-loading");

    try {
      const res = await API.getDetail({ type, id }, { signal: ch.ac.signal });
      if (mySeq !== ch.seq) return;

      const item = res.item;
      $('[data-testid="detail-title"]').textContent = item.title;
      $("#detail-summary").textContent = item.summary || "";

      const layoutEl = $(".detail-layout");
      const tocAside = $("#detail-toc-aside");
      const tocEl = $('[data-testid="article-toc"]');
      const progressWrap = $("#detail-progress-wrap");
      const articleNav = $("#article-nav");

      if (type === "article") {
        $("#detail-meta").innerHTML = `
          <span class="tag-pill">${escapeHtml(item.category)}</span>
          <span>${escapeHtml(item.date)}</span>
          <span>约 ${escapeHtml(item.readingMinutes)} 分钟阅读</span>`;

        bodyEl.innerHTML = item.bodyHtml || "";
        // 包裹宽表格防止小屏横向撑破
        $$("table", bodyEl).forEach((tbl) => {
          if (!tbl.parentElement.classList.contains("table-scroll")) {
            const wrap = document.createElement("div");
            wrap.className = "table-scroll";
            tbl.parentNode.insertBefore(wrap, tbl);
            wrap.appendChild(tbl);
          }
        });

        const toc = item.toc || [];
        if (toc.length > 0) {
          layoutEl.classList.remove("no-toc");
          tocAside.hidden = false;
          tocEl.innerHTML = toc
            .map(
              (t) => `
              <a href="#${escapeHtml(t.id)}" class="toc-link level-${escapeHtml(t.level || 2)}" data-toc-id="${escapeHtml(t.id)}">
                ${escapeHtml(t.title)}
              </a>`
            )
            .join("");
        } else {
          layoutEl.classList.add("no-toc");
          tocAside.hidden = true;
        }

        progressWrap.hidden = false;
        updateReadingProgress();

        articleNav.hidden = false;
        const prevBtn = $('[data-testid="article-prev"]');
        const nextBtn = $('[data-testid="article-next"]');
        prevBtn.disabled = !item.prevArticle;
        prevBtn.dataset.id = item.prevArticle ? item.prevArticle.id : "";
        prevBtn.textContent = item.prevArticle ? `← ${item.prevArticle.title}` : "← 已是第一篇";

        nextBtn.disabled = !item.nextArticle;
        nextBtn.dataset.id = item.nextArticle ? item.nextArticle.id : "";
        nextBtn.textContent = item.nextArticle ? `${item.nextArticle.title} →` : "已是最后一篇 →";
      } else {
        $("#detail-meta").innerHTML = `
          <span class="tag-pill">${escapeHtml(item.categoryLabel || item.category)}</span>
          <span>${escapeHtml(item.durationHint || item.date)}</span>`;

        layoutEl.classList.add("no-toc");
        tocAside.hidden = true;
        progressWrap.hidden = true;
        articleNav.hidden = true;

        const paras = (item.detailParagraphs || []).map((p) => `<p>${escapeHtml(p)}</p>`).join("");
        const deliv = (item.deliverables || []).map((d) => `<li>${escapeHtml(d)}</li>`).join("");
        bodyEl.innerHTML = `
          <h3>方案背景与核心设计</h3>
          ${paras}
          <h3>架构要点</h3>
          <blockquote>${escapeHtml(item.architectureNotes || "")}</blockquote>
          <h3>主要交付物</h3>
          <ul>${deliv}</ul>`;
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      $('[data-testid="detail-title"]').textContent = "内容加载失败";
      bodyEl.innerHTML = `<p>${escapeHtml((err && err.message) || "未找到对应内容")}</p>`;
    } finally {
      if (mySeq === ch.seq) bodyEl.classList.remove("is-loading");
    }
  }

  function updateReadingProgress() {
    if ($("#detail-view").hidden || $("#detail-progress-wrap").hidden) return;
    const doc = document.documentElement;
    const scrollTop = window.scrollY;
    const maxScroll = Math.max(1, doc.scrollHeight - window.innerHeight);
    const pct = Math.min(100, Math.max(0, Math.round((scrollTop / maxScroll) * 100)));
    $("#detail-progress-text").textContent = `阅读进度 ${pct}%`;
    $("#detail-progress-fill").style.width = `${pct}%`;

    // 目录高亮跟随
    const links = $$(".toc-link", $('[data-testid="article-toc"]'));
    let activeId = "";
    for (const link of links) {
      const target = document.getElementById(link.dataset.tocId);
      if (target && target.getBoundingClientRect().top <= 120) {
        activeId = link.dataset.tocId;
      }
    }
    links.forEach((l) => l.classList.toggle("is-active", l.dataset.tocId === activeId));
  }

  // 排期与预算测算
  function renderEstimatorControls() {
    const cat = state.bootstrap && state.bootstrap.plannerCatalog;
    if (!cat) return;

    $("#est-mode-list").innerHTML = (cat.modes || [])
      .map(
        (m) => `
        <button
          type="button"
          class="option-card-btn"
          data-testid="est-type"
          data-mode-id="${escapeHtml(m.id)}"
          aria-pressed="${state.plan.modeId === m.id ? "true" : "false"}"
          data-active="${state.plan.modeId === m.id ? "true" : "false"}"
        >
          <div class="option-card-top">
            <span>${escapeHtml(m.label)}</span>
            <span>${escapeHtml(m.baseWeeks)} 周 · ¥${escapeHtml(m.baseMinK)}–${escapeHtml(m.baseMaxK)}k</span>
          </div>
          <div class="option-card-desc">${escapeHtml(m.description)}</div>
        </button>`
      )
      .join("");

    $("#est-addon-list").innerHTML = (cat.addons || [])
      .map((a) => {
        const active = (state.plan.addonIds || []).includes(a.id);
        return `
        <button
          type="button"
          class="btn btn-chip"
          data-testid="est-addon"
          data-addon-id="${escapeHtml(a.id)}"
          aria-pressed="${active ? "true" : "false"}"
          data-active="${active ? "true" : "false"}"
        >${escapeHtml(a.label)} (+${escapeHtml(a.addWeeks)}周)</button>`;
      })
      .join("");

    const scaleSel = $('[data-testid="est-scale"]');
    scaleSel.innerHTML = (cat.scales || [])
      .map((s) => `<option value="${escapeHtml(s.id)}">${escapeHtml(s.label)}</option>`)
      .join("");
    scaleSel.value = state.plan.scaleId;

    const weekSel = $('[data-testid="est-start-week"]');
    weekSel.innerHTML = (cat.calendarWeeks || [])
      .filter((w) => w.selectableAsStart)
      .map(
        (w) =>
          `<option value="${escapeHtml(w.week)}">${escapeHtml(w.label)}${w.busy ? "（该周已有占用）" : ""}</option>`
      )
      .join("");
    weekSel.value = state.plan.startWeek;
  }

  async function evaluateCurrentPlan() {
    if (!state.plan.modeId) return;
    const ch = controllers.plan;
    if (ch.ac) ch.ac.abort();
    ch.ac = new AbortController();
    const mySeq = ++ch.seq;

    try {
      const res = await API.evaluatePlan(state.plan, { signal: ch.ac.signal });
      if (mySeq !== ch.seq) return;
      state.evaluation = res;
      renderEvaluation(res);
      renderCalendarStrip(res);
    } catch (err) {
      if (err && err.name === "AbortError") return;
    }
  }

  function renderEvaluation(ev) {
    $("#est-total-weeks").textContent = `${ev.totalWeeks} 周`;
    $("#est-budget-range").textContent = `¥${ev.budgetMinK}k – ¥${ev.budgetMaxK}k`;
    $("#est-week-window").textContent = `${ev.startWeekLabel} → ${ev.endWeekLabel}`;

    const banner = $("#est-conflict-banner");
    const hasConflict = Boolean(ev.conflict && ev.conflict.hasConflict);
    banner.hidden = !hasConflict;
    if (hasConflict) {
      $("#est-conflict-msg").textContent = ev.conflict.message || "选定周期内存在已占用档期。";
    }

    $('[data-testid="est-milestones"]').innerHTML = (ev.milestones || [])
      .map(
        (m) => `
        <li class="milestone-item">
          <div class="milestone-head">
            <span>${escapeHtml(m.phase)} · ${escapeHtml(m.title)}</span>
            <span>${escapeHtml(m.weekRangeLabel)} (${escapeHtml(m.weeks)}周)</span>
          </div>
          <div class="milestone-deliverable">交付：${escapeHtml(m.deliverable)}</div>
        </li>`
      )
      .join("");
  }

  function renderCalendarStrip(ev) {
    const weeks = (state.bootstrap && state.bootstrap.plannerCatalog && state.bootstrap.plannerCatalog.calendarWeeks) || [];
    const startIdx = weeks.findIndex((w) => w.week === state.plan.startWeek);
    const total = ev ? ev.totalWeeks : 0;
    const conflictSet = new Set(((ev && ev.conflict && ev.conflict.busyWeeks) || []).map((b) => b.week));

    $("#calendar-strip").innerHTML = weeks
      .map((w, idx) => {
        const inRange = startIdx >= 0 && idx >= startIdx && idx < startIdx + total;
        const isConflict = conflictSet.has(w.week);
        const cls = [
          "cal-cell",
          w.busy ? "is-busy" : "",
          inRange ? "is-in-range" : "",
          isConflict ? "is-conflict" : ""
        ]
          .filter(Boolean)
          .join(" ");
        return `
        <div class="${cls}" title="${escapeHtml(w.busy ? w.busyReason || "已占用" : "空闲")}">
          <strong>${escapeHtml(w.week)}</strong>
          <span>${w.busy ? "忙碌" : "空闲"}</span>
        </div>`;
      })
      .join("");
  }

  function findNextFreeStartWeek() {
    const weeks = (state.bootstrap && state.bootstrap.plannerCatalog && state.bootstrap.plannerCatalog.calendarWeeks) || [];
    const total = (state.evaluation && state.evaluation.totalWeeks) || 2;
    const currentIdx = Math.max(0, weeks.findIndex((w) => w.week === state.plan.startWeek));

    for (let i = currentIdx + 1; i < weeks.length; i++) {
      if (!weeks[i].selectableAsStart) continue;
      if (i + total > weeks.length) break;
      const slice = weeks.slice(i, i + total);
      if (slice.every((w) => !w.busy)) return weeks[i].week;
    }
    for (let i = 0; i < weeks.length; i++) {
      if (!weeks[i].selectableAsStart) continue;
      if (i + total > weeks.length) break;
      const slice = weeks.slice(i, i + total);
      if (slice.every((w) => !w.busy)) return weeks[i].week;
    }
    return null;
  }

  // 非破坏性带入合作咨询表单
  function applyWorkbenchToContact() {
    const ev = state.evaluation;
    if (!ev) return;

    const comparedTitles = state.comparedIds
      .map((id) => (state.projectCache[id] ? state.projectCache[id].title : id))
      .filter(Boolean);

    const lines = [
      "【工作台方案摘要】",
      `合作模式：${ev.modeLabel}（${ev.scaleLabel}）`,
      `交付模块：${(ev.addonLabels || []).length ? ev.addonLabels.join("、") : "基础核心交付"}`,
      `排期预算：${ev.startWeekLabel} → ${ev.endWeekLabel}（共 ${ev.totalWeeks} 周，参考 ¥${ev.budgetMinK}k–${ev.budgetMaxK}k）`,
      `参考项目：${comparedTitles.length ? comparedTitles.join("、") : "暂未指定"}`
    ];
    if (ev.conflict && ev.conflict.hasConflict) {
      lines.push("注：当前所选启动周存在档期冲突，期望进一步协商排期。");
    }
    const block = lines.join("\n");

    const msgEl = $('[data-testid="contact-message"]');
    const existing = msgEl.value.trim();
    const marker = "【工作台方案摘要】";
    if (!existing) {
      msgEl.value = block;
    } else if (existing.includes(marker)) {
      const idx = existing.indexOf(marker);
      const userPrefix = existing.slice(0, idx).trim();
      msgEl.value = userPrefix ? `${userPrefix}\n\n${block}` : block;
    } else {
      msgEl.value = `${existing}\n\n${block}`;
    }

    state.draft.message = msgEl.value;
    savePersisted();
    updateCharCounter();
    clearContactError();

    $("#apply-feedback").textContent = "已合并带入下方合作咨询单";
    setTimeout(() => {
      $("#apply-feedback").textContent = "";
    }, 2500);
    $('[data-testid="contact-section"]').scrollIntoView({ behavior: "smooth", block: "start" });
  }

  // 表单草稿与提交
  function restoreDraftToForm() {
    $('[data-testid="contact-name"]').value = state.draft.name || "";
    $('[data-testid="contact-email"]').value = state.draft.email || "";
    $('[data-testid="contact-message"]').value = state.draft.message || "";
    updateCharCounter();
  }

  function updateCharCounter() {
    const len = ($('[data-testid="contact-message"]').value || "").length;
    $("#contact-char-count").textContent = `${len} / 500`;
  }

  function showContactError(msg) {
    const el = $('[data-testid="contact-error"]');
    el.textContent = msg;
    el.hidden = false;
  }

  function clearContactError() {
    const el = $('[data-testid="contact-error"]');
    el.textContent = "";
    el.hidden = true;
  }

  async function handleContactSubmit(e) {
    e.preventDefault();
    if (state.isSubmitting) return;

    const name = $('[data-testid="contact-name"]').value.trim();
    const email = $('[data-testid="contact-email"]').value.trim();
    const message = $('[data-testid="contact-message"]').value.trim();

    if (!name) {
      showContactError("请填写你的称呼。");
      return;
    }
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      showContactError("请填写有效的回复邮箱地址。");
      return;
    }
    if (message.length < 10 || message.length > 500) {
      showContactError("合作需求留言长度需在 10～500 字之间。");
      return;
    }

    clearContactError();
    state.isSubmitting = true;
    const submitBtn = $('[data-testid="contact-submit"]');
    const origText = submitBtn.textContent;
    submitBtn.disabled = true;
    submitBtn.textContent = "正在提交...";

    try {
      const res = await API.submitInquiry({
        name,
        email,
        message,
        comparedProjectIds: state.comparedIds.slice(),
        planSnapshot: Object.assign({}, state.plan)
      });

      clearContactError();
      const receipt = $('[data-testid="contact-receipt"]');
      receipt.hidden = false;
      $("#receipt-id").textContent = `回执单号：${res.inquiryId}`;
      $("#receipt-summary").textContent = res.formattedSummary || "";
    } catch (err) {
      const msg = (err && err.message) || "提交失败，请稍后重试。";
      showContactError(err && err.retryable ? `${msg}（已保留全部表单内容，可直接点击重试）` : msg);
    } finally {
      state.isSubmitting = false;
      submitBtn.disabled = false;
      submitBtn.textContent = origText;
    }
  }

  function copyReceipt() {
    const text = $("#receipt-summary").textContent || "";
    const btn = $('[data-testid="contact-copy"]');
    const done = () => {
      btn.textContent = "已复制 ✓";
      setTimeout(() => {
        btn.textContent = "复制回执摘要";
      }, 1500);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done).catch(done);
    } else {
      done();
    }
  }

  // 事件绑定
  function bindGlobalEvents() {
    $('[data-testid="theme-toggle"]').addEventListener("click", () => {
      applyTheme(state.theme === "dark" ? "light" : "dark");
    });

    $('[data-testid="workbench-undo"]').addEventListener("click", undoWorkbench);
    $('[data-testid="workbench-redo"]').addEventListener("click", redoWorkbench);

    // 键盘快捷键（绝不劫持输入框）
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !$("#compare-modal").hidden) {
        closeComparePanel();
        return;
      }
      const tag = (e.target && e.target.tagName) || "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (e.target && e.target.isContentEditable)) {
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") {
        e.preventDefault();
        if (e.shiftKey) redoWorkbench();
        else undoWorkbench();
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "y") {
        e.preventDefault();
        redoWorkbench();
      }
    });

    // 搜索与筛选
    const searchInput = $('[data-testid="search-input"]');
    const searchClear = $("#search-clear");
    searchInput.addEventListener("input", () => {
      state.query = searchInput.value;
      searchClear.hidden = !state.query;
      fetchCatalog();
    });
    searchClear.addEventListener("click", () => {
      searchInput.value = "";
      state.query = "";
      searchClear.hidden = true;
      fetchCatalog();
    });

    $('[data-testid="category-filter"]').addEventListener("click", (e) => {
      const btn = e.target.closest('[data-testid="category-option"]');
      if (!btn) return;
      state.category = btn.dataset.category;
      $$('[data-testid="category-option"]').forEach((el) => {
        const active = el.dataset.category === state.category;
        el.setAttribute("aria-pressed", active ? "true" : "false");
        el.setAttribute("data-active", active ? "true" : "false");
      });
      fetchCatalog();
    });

    $('[data-testid="favorite-filter"]').addEventListener("click", (e) => {
      const btn = e.currentTarget;
      state.favoritesOnly = !state.favoritesOnly;
      btn.setAttribute("aria-pressed", state.favoritesOnly ? "true" : "false");
      btn.setAttribute("data-active", state.favoritesOnly ? "true" : "false");
      fetchCatalog();
    });

    $('[data-testid="sort-control"]').addEventListener("change", (e) => {
      state.sortBy = e.target.value;
      fetchCatalog();
    });

    $("#empty-reset-btn").addEventListener("click", () => {
      state.query = "";
      state.category = "all";
      state.favoritesOnly = false;
      searchInput.value = "";
      searchClear.hidden = true;
      $('[data-testid="favorite-filter"]').setAttribute("aria-pressed", "false");
      $('[data-testid="favorite-filter"]').setAttribute("data-active", "false");
      renderFilters(state.bootstrap.categories, state.bootstrap.sortOptions);
      fetchCatalog();
    });

    $$(".suggestion-chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.query = btn.dataset.suggest || "";
        searchInput.value = state.query;
        searchClear.hidden = !state.query;
        fetchCatalog();
      });
    });

    // 项目列表交互
    $('[data-testid="project-list"]').addEventListener("click", (e) => {
      const openBtn = e.target.closest('[data-testid="project-open"]');
      if (openBtn) {
        openDetail("project", openBtn.dataset.id);
        return;
      }
      const favBtn = e.target.closest('[data-testid="favorite-btn"]');
      if (favBtn) {
        const before = takeSnapshot();
        const id = favBtn.dataset.id;
        if (state.favoriteIds.includes(id)) {
          state.favoriteIds = state.favoriteIds.filter((x) => x !== id);
        } else {
          state.favoriteIds = state.favoriteIds.concat(id);
        }
        savePersisted();
        pushHistory(before);
        renderProjects();
        if (state.favoritesOnly) fetchCatalog();
        return;
      }
      const cmpBtn = e.target.closest('[data-testid="compare-toggle"]');
      if (cmpBtn) {
        const before = takeSnapshot();
        const id = cmpBtn.dataset.id;
        if (state.comparedIds.includes(id)) {
          state.comparedIds = state.comparedIds.filter((x) => x !== id);
        } else if (state.comparedIds.length < 3) {
          state.comparedIds = state.comparedIds.concat(id);
        }
        savePersisted();
        pushHistory(before);
        renderProjects();
        renderCompareBar();
      }
    });

    // 文章列表交互
    $('[data-testid="article-list"]').addEventListener("click", (e) => {
      const openBtn = e.target.closest('[data-testid="article-open"]');
      if (openBtn) openDetail("article", openBtn.dataset.id);
    });

    // 对比栏与弹层
    $('[data-testid="compare-open"]').addEventListener("click", openComparePanel);
    $('[data-testid="compare-close"]').addEventListener("click", closeComparePanel);
    $("#compare-modal").addEventListener("click", (e) => {
      if (e.target.id === "compare-modal") closeComparePanel();
    });
    $('[data-testid="compare-clear"]').addEventListener("click", () => {
      const before = takeSnapshot();
      state.comparedIds = [];
      savePersisted();
      pushHistory(before);
      renderProjects();
      renderCompareBar();
      closeComparePanel();
    });

    // 详情页交互
    $('[data-testid="detail-back"]').addEventListener("click", backToList);
    $('[data-testid="article-prev"]').addEventListener("click", (e) => {
      const id = e.currentTarget.dataset.id;
      if (id) openDetail("article", id);
    });
    $('[data-testid="article-next"]').addEventListener("click", (e) => {
      const id = e.currentTarget.dataset.id;
      if (id) openDetail("article", id);
    });
    $('[data-testid="article-toc"]').addEventListener("click", (e) => {
      const link = e.target.closest(".toc-link");
      if (!link) return;
      e.preventDefault();
      const target = document.getElementById(link.dataset.tocId);
      if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
    });
    window.addEventListener("scroll", updateReadingProgress, { passive: true });
    window.addEventListener("hashchange", handleRouteChange);

    // 排期测算交互
    $("#est-mode-list").addEventListener("click", (e) => {
      const btn = e.target.closest('[data-testid="est-type"]');
      if (!btn) return;
      const before = takeSnapshot();
      state.plan.modeId = btn.dataset.modeId;
      savePersisted();
      pushHistory(before);
      renderEstimatorControls();
      evaluateCurrentPlan();
    });

    $("#est-addon-list").addEventListener("click", (e) => {
      const btn = e.target.closest('[data-testid="est-addon"]');
      if (!btn) return;
      const before = takeSnapshot();
      const id = btn.dataset.addonId;
      if (state.plan.addonIds.includes(id)) {
        state.plan.addonIds = state.plan.addonIds.filter((x) => x !== id);
      } else {
        state.plan.addonIds = state.plan.addonIds.concat(id);
      }
      savePersisted();
      pushHistory(before);
      renderEstimatorControls();
      evaluateCurrentPlan();
    });

    $('[data-testid="est-scale"]').addEventListener("change", (e) => {
      const before = takeSnapshot();
      state.plan.scaleId = e.target.value;
      savePersisted();
      pushHistory(before);
      evaluateCurrentPlan();
    });

    $('[data-testid="est-start-week"]').addEventListener("change", (e) => {
      const before = takeSnapshot();
      state.plan.startWeek = e.target.value;
      savePersisted();
      pushHistory(before);
      evaluateCurrentPlan();
    });

    $("#est-resolve-conflict").addEventListener("click", () => {
      const nextWeek = findNextFreeStartWeek();
      if (!nextWeek) return;
      const before = takeSnapshot();
      state.plan.startWeek = nextWeek;
      savePersisted();
      pushHistory(before);
      renderEstimatorControls();
      evaluateCurrentPlan();
    });

    $('[data-testid="est-reset"]').addEventListener("click", () => {
      if (!state.bootstrap || !state.bootstrap.defaultPlan) return;
      const before = takeSnapshot();
      state.plan = JSON.parse(JSON.stringify(state.bootstrap.defaultPlan));
      savePersisted();
      pushHistory(before);
      renderEstimatorControls();
      evaluateCurrentPlan();
    });

    $('[data-testid="est-apply-to-contact"]').addEventListener("click", applyWorkbenchToContact);

    // 表单输入即时消错与草稿保存
    ["contact-name", "contact-email", "contact-message"].forEach((tid) => {
      $(`[data-testid="${tid}"]`).addEventListener("input", (e) => {
        const key = tid.replace("contact-", "");
        state.draft[key] = e.target.value;
        savePersisted();
        clearContactError();
        if (tid === "contact-message") updateCharCounter();
      });
    });

    $("#contact-form").addEventListener("submit", handleContactSubmit);
    $('[data-testid="contact-copy"]').addEventListener("click", copyReceipt);
  }

  init();
})();

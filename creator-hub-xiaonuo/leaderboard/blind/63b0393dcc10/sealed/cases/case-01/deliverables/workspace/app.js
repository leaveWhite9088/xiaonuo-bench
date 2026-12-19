/* 林澈个人顾问主页 · 选型排期工作台
 * 结构：工具函数 → 状态与持久化 → 目录检索 → 详情路由 → 对比 → 排期测算 → 工作台历史 → 咨询表单 → 启动
 * 所有业务数据均来自 window.LincheMockAPI；竞态统一采用「AbortController + 递增序号」双保险。 */
(function () {
  "use strict";

  const API = window.LincheMockAPI;
  const STORE_KEY = "linche-workbench-v1";
  const MAX_COMPARE = 3;
  const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;
  const BLOCK_RE = /【方案带入】[^\n]*(\n|$)/;

  /* ---------------------------------------------------------------- 工具 */
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  const isAbort = (e) => !!e && (e.name === "AbortError" || e.code === "ABORTED");

  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? "" : String(v));
    }
    const add = (kid) => {
      if (kid == null || kid === false) return;
      if (Array.isArray(kid)) kid.forEach(add);
      else el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    };
    kids.forEach(add);
    return el;
  }

  function svgEl(tag, attrs, text) {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, String(v));
    if (text != null) el.textContent = text;
    return el;
  }

  const els = {};
  [
    "topbar", "brandName", "undoBtn", "redoBtn", "themeBtn", "themeIcon", "themeLbl", "demoNotice", "homeView",
    "heroLoc", "heroName", "heroTitle", "heroTagline", "heroBio", "heroMetrics", "searchInput", "sortSelect",
    "favFilter", "categoryFilter", "resultLine", "catalogBody", "emptyState", "projectsBlock", "projectList",
    "projectCount", "articlesBlock", "articleList", "articleCount", "modeList", "addonList", "scaleSelect",
    "startSelect", "planReset", "estResult", "calendar", "milestones", "applyBtn", "applyHint", "emailNote",
    "attachCard", "attachText", "detachBtn", "contactForm", "cName", "cEmail", "cMessage", "msgCount", "cError",
    "cSubmit", "receipt", "receiptId", "receiptText", "copyBtn", "detailView", "detailWrap", "footerText",
    "compareBar", "compareCount", "compareChips", "compareOpen", "compareClear", "comparePanelWrap",
    "comparePanel", "comparePanelBody", "compareClose", "compareBackdrop", "toastRegion", "readProgress",
  ].forEach((id) => { els[id] = document.getElementById(id); });

  function toast(msg) {
    const t = h("div", { class: "toast", text: msg });
    els.toastRegion.append(t);
    setTimeout(() => t.remove(), 2800);
  }

  /* ---------------------------------------------------------------- 状态 */
  const S = {
    favorites: [],
    compare: [],
    plan: null,
    theme: null,
    query: "",
    category: "all",
    sortBy: "featured",
    favOnly: false,
    draft: { name: "", email: "", message: "" },
    attached: false,
  };
  const R = {
    boot: null,
    catalog: { projects: [], articles: [] },
    catalogReady: false,
    cache: new Map(), // 项目摘要缓存（来自接口返回）
    planResult: null,
    planKey: "",
    planError: null,
    planPromise: Promise.resolve(null),
    hist: [],
    histIdx: 0,
    route: { kind: "list" },
    listScrollY: 0,
    lastOrigin: null,
    shownDetail: null,
    submitting: false,
    errorField: null,
  };

  function readStore() {
    try { return JSON.parse(localStorage.getItem(STORE_KEY)) || {}; } catch (_e) { return {}; }
  }
  function persist() {
    try {
      localStorage.setItem(STORE_KEY, JSON.stringify({
        favorites: S.favorites, compare: S.compare, plan: S.plan, theme: S.theme, query: S.query,
        category: S.category, sortBy: S.sortBy, favOnly: S.favOnly, draft: S.draft, attached: S.attached,
      }));
    } catch (_e) { /* 隐私模式下忽略 */ }
  }

  /* ---------------------------------------------------------------- 主题 */
  function applyTheme(theme) {
    S.theme = theme;
    document.documentElement.setAttribute("data-theme", theme);
    els.themeIcon.textContent = theme === "dark" ? "☀" : "☾";
    els.themeLbl.textContent = theme === "dark" ? "浅色" : "深色";
    els.themeBtn.setAttribute("aria-pressed", theme === "dark" ? "true" : "false");
  }

  /* ---------------------------------------------------------------- 目录检索 */
  let qTimer = 0, qCtl = null, qSeq = 0;

  function requestCatalog(immediate) {
    clearTimeout(qTimer);
    qTimer = setTimeout(runCatalog, immediate ? 0 : 90);
  }

  async function runCatalog() {
    if (qCtl) qCtl.abort();
    const ctl = (qCtl = new AbortController());
    const seq = ++qSeq;
    els.catalogBody.setAttribute("aria-busy", "true");
    try {
      const res = await API.queryCatalog({
        query: S.query.replace(/\u3000/g, " ").trim(),
        category: S.category,
        sortBy: S.sortBy,
        favoritesOnly: S.favOnly,
        favoriteIds: S.favorites,
      }, { signal: ctl.signal });
      if (seq !== qSeq) return;
      res.projects.forEach((p) => R.cache.set(p.id, p));
      R.catalog = res;
      R.catalogReady = true;
      els.catalogBody.setAttribute("aria-busy", "false");
      renderCatalog();
      renderCompare();
      if (!R.restoredScroll) { R.restoredScroll = true; if (R.route.kind === "list" && R.listScrollY) window.scrollTo(0, R.listScrollY); }
    } catch (e) {
      if (isAbort(e) || seq !== qSeq) return;
      els.catalogBody.setAttribute("aria-busy", "false");
      els.resultLine.textContent = "";
      els.resultLine.append("检索暂时失败：" + (e.message || "未知错误") + " ", h("button", { class: "link-btn", type: "button", onclick: () => requestCatalog(true) }, "重试"));
    }
  }

  function visibleArticles() {
    if (S.favOnly) return [];
    const cat = (R.boot.categories.find((c) => c.id === S.category) || {}).label;
    return R.catalog.articles.filter((a) => S.category === "all" || a.category === cat);
  }

  function renderCatalog() {
    const projects = R.catalog.projects;
    const articles = visibleArticles();
    const q = R.catalog.query;
    const empty = projects.length + articles.length === 0;

    els.projectList.replaceChildren(...projects.map(projectCard));
    els.articleList.replaceChildren(...articles.map(articleCard));
    els.projectsBlock.hidden = projects.length === 0;
    els.articlesBlock.hidden = articles.length === 0;
    els.projectCount.textContent = projects.length ? `${projects.length} 个` : "";
    els.articleCount.textContent = articles.length ? `${articles.length} 篇` : "";
    els.emptyState.hidden = !empty;
    els.resultLine.textContent = empty ? "" : (q ? `「${q}」共找到 ${projects.length} 个项目、${articles.length} 篇手记` : `共 ${projects.length} 个项目、${articles.length} 篇手记`);
    if (empty) renderEmpty(q);
    syncCardStates();
  }

  function renderEmpty(q) {
    const tags = [];
    R.cache.forEach((p) => p.tags.forEach((t) => { if (!tags.includes(t)) tags.push(t); }));
    const reasons = [];
    if (q) reasons.push(`关键词「${q}」`);
    if (S.category !== "all") reasons.push("当前方向筛选");
    if (S.favOnly) reasons.push(S.favorites.length ? "只看已收藏" : "尚未收藏任何项目（只看已收藏已开启）");
    els.emptyState.replaceChildren(
      h("h3", { text: "没有找到匹配的内容" }),
      h("p", { class: "muted", text: reasons.length ? `可能是被这些条件挡住了：${reasons.join("、")}。` : "暂无可展示的内容。" }),
      tags.length ? h("div", { class: "suggest", "aria-label": "试试这些词" }, tags.slice(0, 6).map((t) => h("button", { type: "button", class: "chip", onclick: () => setQuery(t, true) }, t))) : null,
      h("div", {},
        q ? h("button", { type: "button", class: "btn", onclick: () => setQuery("", true) }, "清除搜索词") : null,
        h("button", { type: "button", class: "btn primary", onclick: resetFilters }, "重置全部筛选"),
      ),
    );
  }

  function setQuery(q, focus) {
    S.query = q;
    els.searchInput.value = q;
    persist();
    requestCatalog(true);
    if (focus) els.searchInput.focus({ preventScroll: true });
  }

  function resetFilters() {
    S.query = ""; S.category = "all"; S.favOnly = false;
    els.searchInput.value = "";
    renderFilters();
    persist();
    requestCatalog(true);
  }

  function renderFilters() {
    els.categoryFilter.replaceChildren(...R.boot.categories.map((c) => h("button", {
      type: "button", class: "chip", "data-testid": "category-option", "data-category": c.id,
      "aria-pressed": String(S.category === c.id), "data-active": String(S.category === c.id),
      onclick: () => { S.category = c.id; renderFilters(); persist(); requestCatalog(true); },
    }, c.label)));
    els.favFilter.setAttribute("aria-pressed", String(S.favOnly));
    els.favFilter.dataset.active = String(S.favOnly);
    els.favFilter.textContent = `${S.favOnly ? "★" : "☆"} 只看已收藏${S.favorites.length ? `（${S.favorites.length}）` : ""}`;
  }

  function projectCard(p) {
    const open = () => openDetail("project", p.id, p.id);
    return h("article", { class: "card", "data-testid": "project-card", "data-id": p.id },
      h("div", { class: "card-meta" }, h("span", { class: "badge", text: p.categoryLabel }), h("span", { text: p.date }), h("span", { text: p.durationHint })),
      h("h4", {}, h("button", { type: "button", onclick: open }, p.title)),
      h("p", { text: p.summary }),
      h("div", { class: "mini-meter", "aria-hidden": "true" }, p.metricList.map((m) =>
        h("div", {}, h("span", { text: m.axis }), h("i", {}, h("b", { style: `width:${Math.max(4, Math.min(100, m.score))}%` }))))),
      h("ul", { class: "tags" }, p.tags.map((t) => h("li", { text: t }))),
      h("div", { class: "card-actions" },
        h("button", { type: "button", class: "btn small", "data-testid": "project-open", onclick: open }, "查看方案"),
        h("button", { type: "button", class: "btn small fav-btn", "data-testid": "favorite-btn", onclick: () => toggleFavorite(p.id) }),
        h("button", { type: "button", class: "btn small cmp-btn", "data-testid": "compare-toggle", onclick: () => toggleCompare(p.id) }),
      ),
    );
  }

  function articleCard(a) {
    const open = () => openDetail("article", a.id, a.id);
    return h("article", { class: "article-card", "data-testid": "article-card", "data-id": a.id },
      h("div", { class: "card-meta" }, h("span", { class: "badge", text: a.category }), h("span", { text: a.date }), h("span", { text: `${a.readingMinutes} 分钟阅读` })),
      h("h4", {}, h("button", { type: "button", onclick: open }, a.title)),
      h("p", { text: a.summary }),
      h("ul", { class: "tags" }, a.tags.map((t) => h("li", { text: t }))),
      h("button", { type: "button", class: "btn small", "data-testid": "article-open", onclick: open }, "阅读全文 →"),
    );
  }

  function syncCardStates() {
    $$('[data-testid="project-card"]').forEach((card) => {
      const id = card.dataset.id;
      const fav = S.favorites.includes(id), cmp = S.compare.includes(id);
      const fb = $('[data-testid="favorite-btn"]', card), cb = $('[data-testid="compare-toggle"]', card);
      fb.setAttribute("aria-pressed", String(fav)); fb.dataset.favorited = String(fav);
      fb.textContent = fav ? "★ 已收藏" : "☆ 收藏";
      cb.setAttribute("aria-pressed", String(cmp)); cb.dataset.compared = String(cmp);
      cb.textContent = cmp ? "✓ 已加入对比" : "＋ 加入对比";
      card.dataset.compared = String(cmp);
    });
    syncDetailActions();
  }

  function toggleFavorite(id) {
    const i = S.favorites.indexOf(id);
    if (i >= 0) S.favorites.splice(i, 1); else S.favorites.push(id);
    persist();
    renderFilters();
    if (S.favOnly) requestCatalog(true); else syncCardStates();
  }

  /* ---------------------------------------------------------------- 路由与详情 */
  let dCtl = null, dSeq = 0;

  function parseRoute() {
    const m = /^#\/(article|project)\/([\w-]+)/.exec(location.hash);
    return m ? { kind: "detail", type: m[1], id: m[2], key: `${m[1]}:${m[2]}` } : { kind: "list", key: "list" };
  }

  function openDetail(type, id, originId) {
    if (R.route.kind === "list") {
      R.lastOrigin = { type, id: originId };
      persistScroll();
    }
    const fromList = R.route.kind === "list";
    history.pushState({ fromList }, "", `#/${type}/${id}`);
    syncRoute(true);
  }

  function goList() {
    // 仅当上一条历史就是列表（从列表一步进入）时才原路返回，否则显式导航到列表，避免误跳出站点
    if (history.state && history.state.fromList) { history.back(); return; }
    history.pushState({ fromList: false }, "", "#/");
    syncRoute(true);
  }

  function persistScroll() {
    R.listScrollY = window.scrollY;
    try { history.replaceState({ ...(history.state || {}), scrollY: R.listScrollY }, ""); } catch (_e) { /* ignore */ }
  }

  function syncRoute(force) {
    const next = parseRoute();
    if (!force && next.key === R.route.key) return;
    const prev = R.route;
    R.route = next;
    if (next.kind === "list") {
      els.detailView.hidden = true;
      els.homeView.hidden = false;
      R.shownDetail = null;
      els.readProgress.hidden = true;
      dCtl && dCtl.abort();
      window.scrollTo(0, R.listScrollY || 0);
      if (prev.kind === "detail" && R.lastOrigin) {
        const sel = `[data-id="${R.lastOrigin.id}"] button`;
        const target = $(sel, R.lastOrigin.type === "project" ? els.projectList : els.articleList);
        if (target) target.focus({ preventScroll: true });
      }
    } else {
      els.homeView.hidden = true;
      els.detailView.hidden = false;
      window.scrollTo(0, 0);
      loadDetail(next.type, next.id);
    }
  }

  async function loadDetail(type, id) {
    if (dCtl) dCtl.abort();
    const ctl = (dCtl = new AbortController());
    const seq = ++dSeq;
    const key = `${type}:${id}`;
    els.detailView.setAttribute("aria-busy", "true");
    if (!R.shownDetail) {
      els.detailWrap.replaceChildren(h("div", { class: "detail-content" },
        h("div", { class: "detail-top" }, h("button", { type: "button", class: "btn small", "data-testid": "detail-back", onclick: goList }, "← 返回列表")),
        h("h1", { "data-testid": "detail-title", text: "正在加载…" }),
        h("div", { class: "skeleton", "data-testid": "detail-body" }, h("i"), h("i"), h("i"), h("i"), h("i"), h("i"))));
    }
    try {
      const res = await API.getDetail({ type, id }, { signal: ctl.signal });
      if (seq !== dSeq) return;
      R.shownDetail = key;
      if (type === "article") renderArticle(res.item); else renderProject(res.item);
      els.detailView.setAttribute("aria-busy", "false");
      document.title = `${res.item.title} · 林澈`;
    } catch (e) {
      if (isAbort(e) || seq !== dSeq) return;
      els.detailView.setAttribute("aria-busy", "false");
      R.shownDetail = null;
      els.detailWrap.replaceChildren(h("div", { class: "detail-content" },
        h("div", { class: "detail-top" }, h("button", { type: "button", class: "btn small", "data-testid": "detail-back", onclick: goList }, "← 返回列表")),
        h("h1", { "data-testid": "detail-title", text: e.code === "NOT_FOUND" ? "内容不存在" : "加载失败" }),
        h("div", { class: "notice-box", "data-testid": "detail-body" },
          h("p", { text: e.message || "请求失败" }),
          e.retryable !== false || e.code !== "NOT_FOUND" ? h("button", { type: "button", class: "btn", onclick: () => loadDetail(type, id) }, "重试") : null,
          h("button", { type: "button", class: "btn primary", onclick: goList }, "返回列表"))));
    }
  }

  /* 长文 */
  let tocWatch = null;

  function renderArticle(a) {
    const body = h("div", { class: "prose", "data-testid": "detail-body" });
    body.innerHTML = a.bodyHtml;
    $$("table", body).forEach((t) => t.replaceWith(h("div", { class: "scroll-x", tabindex: "0", role: "region", "aria-label": "数据表格，可横向滚动" }, t.cloneNode(true))));
    $$("pre", body).forEach((p) => { p.tabIndex = 0; });

    const tocBtns = a.toc.map((t) => h("li", {}, h("button", { type: "button", "data-toc": t.id, onclick: () => jumpTo(t.id, body) }, t.title)));
    const toc = h("nav", { class: "toc", "data-testid": "article-toc", "aria-label": "文章目录" }, h("h2", { text: "目录" }), h("ol", {}, tocBtns));

    const pager = h("div", { class: "detail-pager" },
      h("button", { type: "button", class: "pager-btn prev", "data-testid": "article-prev", onclick: () => openDetail("article", a.prevArticle.id) },
        h("small", { text: "← 上一篇" }), h("strong", { text: a.prevArticle.title })),
      h("button", { type: "button", class: "pager-btn next", "data-testid": "article-next", onclick: () => openDetail("article", a.nextArticle.id) },
        h("small", { text: "下一篇 →" }), h("strong", { text: a.nextArticle.title })));

    els.detailWrap.replaceChildren(h("div", { class: "detail-content" },
      h("div", { class: "detail-top" }, h("button", { type: "button", class: "btn small", "data-testid": "detail-back", onclick: goList }, "← 返回列表")),
      h("div", { class: "detail-meta" }, h("span", { class: "badge", text: a.category }), h("span", { text: a.date }), h("span", { text: `${a.readingMinutes} 分钟阅读` })),
      h("h1", { "data-testid": "detail-title", text: a.title }),
      h("p", { class: "lede", text: a.summary }),
      h("ul", { class: "tags" }, a.tags.map((t) => h("li", { text: t }))),
      h("div", { class: "detail-layout" }, toc, h("div", {}, body, pager))));

    els.readProgress.hidden = false;
    tocWatch = { body, ids: a.toc.map((t) => t.id) };
    updateReading();
  }

  function jumpTo(id, body) {
    const target = body.querySelector(`[id="${CSS.escape(id)}"]`);
    if (!target) return;
    const smooth = !matchMedia("(prefers-reduced-motion: reduce)").matches;
    target.scrollIntoView({ behavior: smooth ? "smooth" : "auto", block: "start" });
    target.setAttribute("tabindex", "-1");
    target.focus({ preventScroll: true });
  }

  let readTick = false;
  function updateReading() {
    readTick = false;
    if (R.route.kind !== "detail" || !tocWatch || els.readProgress.hidden) return;
    const doc = document.documentElement;
    const max = doc.scrollHeight - window.innerHeight;
    const ratio = max > 0 ? Math.min(1, Math.max(0, window.scrollY / max)) : 0;
    els.readProgress.firstElementChild.style.width = `${(ratio * 100).toFixed(1)}%`;
    const line = els.topbar.offsetHeight + 32;
    let active = tocWatch.ids[0];
    tocWatch.ids.forEach((id) => {
      const el = tocWatch.body.querySelector(`[id="${CSS.escape(id)}"]`);
      if (el && el.getBoundingClientRect().top <= line) active = id;
    });
    $$("[data-toc]", els.detailWrap).forEach((b) => {
      if (b.dataset.toc === active) b.setAttribute("aria-current", "true"); else b.removeAttribute("aria-current");
    });
  }

  /* 项目详情 */
  function renderProject(p) {
    const metrics = p.metricList.map((m) => h("div", {}, h("span", { text: m.axis }), h("i", {}, h("b", { style: `width:${Math.max(4, Math.min(100, m.score))}%` })), h("span", { text: String(m.score) })));
    els.detailWrap.replaceChildren(h("div", { class: "detail-content proj-detail" },
      h("div", { class: "detail-top" }, h("button", { type: "button", class: "btn small", "data-testid": "detail-back", onclick: goList }, "← 返回列表")),
      h("div", { class: "detail-meta" }, h("span", { class: "badge", text: p.categoryLabel }), h("span", { text: p.date }), h("span", { text: p.durationHint }), h("span", { text: `工程复杂度 ${p.depthScore}` })),
      h("h1", { "data-testid": "detail-title", text: p.title }),
      h("p", { class: "lede", text: p.summary }),
      h("div", { class: "card-actions", style: "max-width:420px" },
        h("button", { type: "button", class: "btn small fav-btn", "data-detail-fav": p.id, onclick: () => toggleFavorite(p.id) }),
        h("button", { type: "button", class: "btn small cmp-btn", "data-detail-cmp": p.id, onclick: () => toggleCompare(p.id) })),
      h("div", { class: "detail-layout proj-layout" },
        h("div", { class: "prose", "data-testid": "detail-body" },
          h("h2", { text: "适用场景" }), h("p", { text: p.scenario }),
          h("h2", { text: "方案详述" }), p.detailParagraphs.map((t) => h("p", { text: t })),
          h("h2", { text: "架构要点" }), h("blockquote", { text: p.architectureNotes })),
        h("aside", { class: "proj-aside" },
          h("div", { class: "side-card" }, h("h3", { text: "能力维度" }), h("div", { class: "mini-meter" }, metrics)),
          h("div", { class: "side-card" }, h("h3", { text: "交付物" }), h("ul", {}, p.deliverables.map((d) => h("li", { text: d })))),
          h("div", { class: "side-card" }, h("h3", { text: "标签" }), h("ul", { class: "tags" }, p.tags.map((t) => h("li", { text: t }))))))));
    syncDetailActions();
  }

  function syncDetailActions() {
    $$("[data-detail-fav]").forEach((b) => {
      const on = S.favorites.includes(b.dataset.detailFav);
      b.setAttribute("aria-pressed", String(on)); b.textContent = on ? "★ 已收藏" : "☆ 收藏";
    });
    $$("[data-detail-cmp]").forEach((b) => {
      const on = S.compare.includes(b.dataset.detailCmp);
      b.setAttribute("aria-pressed", String(on)); b.textContent = on ? "✓ 已加入对比" : "＋ 加入对比";
    });
  }

  /* ---------------------------------------------------------------- 对比 */
  async function ensureProjects(ids) {
    const missing = ids.filter((id) => !R.cache.has(id));
    await Promise.all(missing.map((id) => API.getDetail({ type: "project", id }).then((r) => R.cache.set(id, r.item)).catch(() => {})));
    return ids.filter((id) => R.cache.has(id));
  }

  function toggleCompare(id) {
    if (S.compare.includes(id)) {
      S.compare = S.compare.filter((x) => x !== id);
      commit("移出对比");
    } else {
      if (S.compare.length >= MAX_COMPARE) { toast(`最多同时对比 ${MAX_COMPARE} 份项目，请先移除一份`); return; }
      S.compare = [...S.compare, id];
      commit("加入对比");
    }
    afterWorkbenchChange();
  }

  function clearCompare() {
    if (!S.compare.length) return;
    S.compare = [];
    commit("清空对比");
    afterWorkbenchChange();
  }

  function afterWorkbenchChange() {
    persist();
    syncCardStates();
    renderCompare();
    renderAttach();
  }

  function renderCompare() {
    const n = S.compare.length;
    els.compareBar.hidden = n === 0;
    document.body.classList.toggle("has-bar", n > 0);
    els.compareCount.textContent = `对比篮 ${n}/${MAX_COMPARE}`;
    els.compareChips.replaceChildren(...S.compare.map((id) => {
      const p = R.cache.get(id);
      return h("li", {}, h("span", { text: p ? p.title : id }), h("button", { type: "button", "aria-label": `移出对比：${p ? p.title : id}`, onclick: () => toggleCompare(id) }, "×"));
    }));
    if (n === 0 && !els.comparePanelWrap.hidden) closeCompare();
    else if (!els.comparePanelWrap.hidden) renderComparePanel();
  }

  let cmpOrigin = null;
  async function openCompare() {
    if (!S.compare.length) return;
    cmpOrigin = document.activeElement;
    await ensureProjects(S.compare);
    els.comparePanelWrap.hidden = false;
    renderComparePanel();
    els.comparePanel.focus({ preventScroll: true });
  }
  function closeCompare() {
    els.comparePanelWrap.hidden = true;
    if (cmpOrigin && document.contains(cmpOrigin) && cmpOrigin.focus) cmpOrigin.focus({ preventScroll: true });
    else els.compareOpen.focus({ preventScroll: true });
  }

  function renderComparePanel() {
    const items = S.compare.map((id) => R.cache.get(id)).filter(Boolean);
    if (items.length < 2) {
      els.comparePanelBody.replaceChildren(h("p", { class: "muted", text: "目前只选了 1 份项目，再加入至少 1 份即可并排比较各维度的长短板。" }));
    } else els.comparePanelBody.replaceChildren();
    els.comparePanelBody.append(
      h("ul", { class: "cmp-legend" }, items.map((p, i) => h("li", {}, h("i", { class: `lg${i}` }), p.title))),
      h("div", { class: "chart-box" }, buildChart(items)),
      buildCompareTable(items));
  }

  function buildChart(items) {
    const axes = items[0].metricList.map((m) => m.axis);
    const vals = items.flatMap((p) => p.metricList.map((m) => m.score));
    const top = Math.max(...vals) > 10 ? 100 : 10;
    const W = 360, left = 8, trackW = 290, bar = 14, gap = 5;
    const groupH = 26 + items.length * (bar + gap) + 8;
    const H = axes.length * groupH + 6;
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "data-testid": "compare-chart", "aria-label": `项目能力维度对比：${items.map((p) => p.title).join("、")}` });
    svg.append(svgEl("title", {}, "项目能力维度对比图"));
    axes.forEach((axis, ai) => {
      const y0 = ai * groupH + 4;
      svg.append(svgEl("text", { x: left, y: y0 + 14, "font-size": 13, "font-weight": 700 }, axis));
      items.forEach((p, i) => {
        const score = (p.metricList.find((m) => m.axis === axis) || { score: 0 }).score;
        const y = y0 + 22 + i * (bar + gap);
        svg.append(
          svgEl("rect", { class: "track", x: left, y, width: trackW, height: bar, rx: 4 }),
          svgEl("rect", { class: `s${i}`, x: left, y, width: Math.max(3, (score / top) * trackW), height: bar, rx: 4 }),
          svgEl("text", { class: "val", x: left + trackW + 8, y: y + bar - 2, "font-size": 12 }, String(score)));
      });
    });
    return svg;
  }

  function buildCompareTable(items) {
    const row = (label, fn) => h("tr", {}, h("th", { scope: "row", text: label }), items.map((p) => h("td", {}, fn(p))));
    return h("div", { class: "scroll-x", tabindex: "0", role: "region", "aria-label": "对比明细表，可横向滚动" },
      h("table", { class: "cmp-table" },
        h("thead", {}, h("tr", {}, h("th", { text: "维度" }), items.map((p) => h("th", { scope: "col" }, p.title,
          h("button", { type: "button", class: "rm", onclick: () => toggleCompare(p.id) }, "移出对比"))))),
        h("tbody", {},
          row("业务方向", (p) => p.categoryLabel),
          row("更新时间", (p) => p.date),
          row("工程复杂度", (p) => String(p.depthScore)),
          row("典型周期", (p) => p.durationHint),
          row("适用场景", (p) => p.scenario),
          row("交付物", (p) => h("ul", {}, p.deliverables.map((d) => h("li", { text: d })))),
          row("标签", (p) => p.tags.join(" / ")))));
  }

  /* ---------------------------------------------------------------- 工作台历史（撤销 / 重做） */
  const snap = (label) => ({ label, compare: [...S.compare], plan: { ...S.plan, addonIds: [...S.plan.addonIds] } });

  function commit(label) {
    R.hist = R.hist.slice(0, R.histIdx + 1);
    R.hist.push(snap(label));
    if (R.hist.length > 100) R.hist.shift();
    R.histIdx = R.hist.length - 1;
    renderHistoryButtons();
  }

  function renderHistoryButtons() {
    els.undoBtn.disabled = R.histIdx <= 0;
    els.redoBtn.disabled = R.histIdx >= R.hist.length - 1;
    els.undoBtn.title = R.histIdx > 0 ? `撤销：${R.hist[R.histIdx].label}（Ctrl+Z）` : "没有可撤销的操作";
    els.redoBtn.title = R.histIdx < R.hist.length - 1 ? `重做：${R.hist[R.histIdx + 1].label}（Ctrl+Shift+Z）` : "没有可重做的操作";
  }

  function stepHistory(dir) {
    const target = R.histIdx + dir;
    if (target < 0 || target >= R.hist.length) return;
    const label = dir < 0 ? R.hist[R.histIdx].label : R.hist[target].label;
    R.histIdx = target;
    const s = R.hist[target];
    S.compare = [...s.compare];
    S.plan = { ...s.plan, addonIds: [...s.plan.addonIds] };
    renderHistoryButtons();
    renderPlanControls();
    evalPlan();
    afterWorkbenchChange();
    toast(`${dir < 0 ? "已撤销" : "已重做"}：${label}`);
  }

  function onKeydown(e) {
    if (e.key === "Escape" && !els.comparePanelWrap.hidden) { closeCompare(); return; }
    if (e.key === "Tab" && !els.comparePanelWrap.hidden) { trapFocus(e); return; }
    if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
    const t = e.target;
    const typing = t && (t.tagName === "TEXTAREA" || t.isContentEditable || (t.tagName === "INPUT" && !["checkbox", "radio", "button"].includes(t.type)));
    if (typing) return; // 保留输入框自身的文字撤销
    const k = e.key.toLowerCase();
    if (k === "z" && !e.shiftKey) { e.preventDefault(); stepHistory(-1); }
    else if ((k === "z" && e.shiftKey) || k === "y") { e.preventDefault(); stepHistory(1); }
  }

  function trapFocus(e) {
    const f = $$("button, [href], input, select, textarea, [tabindex]:not([tabindex='-1'])", els.comparePanel).filter((x) => !x.disabled && x.offsetParent !== null);
    if (!f.length) return;
    const first = f[0], last = f[f.length - 1];
    if (e.shiftKey && (document.activeElement === first || document.activeElement === els.comparePanel)) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }

  /* ---------------------------------------------------------------- 排期测算 */
  let pCtl = null, pSeq = 0;
  const planKey = (p) => JSON.stringify([p.modeId, [...p.addonIds].sort(), p.scaleId, p.startWeek]);
  const cat = () => R.boot.plannerCatalog;

  function validPlan(p) {
    const c = cat(), d = R.boot.defaultPlan;
    if (!p || typeof p !== "object") return { ...d, addonIds: [...d.addonIds] };
    return {
      modeId: c.modes.some((m) => m.id === p.modeId) ? p.modeId : d.modeId,
      addonIds: (Array.isArray(p.addonIds) ? p.addonIds : []).filter((id) => c.addons.some((a) => a.id === id)),
      scaleId: c.scales.some((s) => s.id === p.scaleId) ? p.scaleId : d.scaleId,
      startWeek: c.calendarWeeks.some((w) => w.week === p.startWeek && w.selectableAsStart) ? p.startWeek : d.startWeek,
    };
  }

  function changePlan(patch, label) {
    const next = { ...S.plan, ...patch };
    if (planKey(next) === planKey(S.plan)) return;
    S.plan = next;
    commit(label);
    renderPlanControls();
    evalPlan();
    persist();
    renderAttach();
  }

  function resetPlan() {
    const d = R.boot.defaultPlan;
    changePlan({ modeId: d.modeId, addonIds: [...d.addonIds], scaleId: d.scaleId, startWeek: d.startWeek }, "重置排期配置");
    toast("已重置为默认测算配置");
  }

  function buildPlannerStatic() {
    els.scaleSelect.replaceChildren(...cat().scales.map((s) => h("option", { value: s.id }, `${s.label}（周期 ${s.weekDelta >= 0 ? "+" : ""}${s.weekDelta} 周 · ×${s.priceMultiplier}）`)));
    els.startSelect.replaceChildren(...cat().calendarWeeks.filter((w) => w.selectableAsStart).map((w) => h("option", { value: w.week }, `${w.label}（${w.week}）${w.busy ? " · 已约满" : ""}`)));
  }

  function renderPlanControls() {
    els.modeList.replaceChildren(...cat().modes.map((m) => h("button", {
      type: "button", class: "option", "data-testid": "est-type", "data-id": m.id, "data-active": String(S.plan.modeId === m.id),
      "aria-pressed": String(S.plan.modeId === m.id),
      onclick: () => changePlan({ modeId: m.id }, `切换合作模式「${m.label}」`),
    }, h("strong", { text: m.label }), h("span", { text: `${m.baseWeeks} 周 · ${m.baseMinK}–${m.baseMaxK}k · ${m.description}` }))));
    els.addonList.replaceChildren(...cat().addons.map((a) => {
      const on = S.plan.addonIds.includes(a.id);
      return h("button", {
        type: "button", class: "option", "data-testid": "est-addon", "data-id": a.id, "data-active": String(on), "aria-pressed": String(on),
        onclick: () => changePlan({ addonIds: on ? S.plan.addonIds.filter((x) => x !== a.id) : [...S.plan.addonIds, a.id] }, `${on ? "取消" : "添加"}模块「${a.label}」`),
      }, h("strong", { text: `${on ? "✓ " : ""}${a.label}` }), h("span", { text: `+${a.addWeeks} 周 · +${a.addMinK}–${a.addMaxK}k` }));
    }));
    els.scaleSelect.value = S.plan.scaleId;
    els.startSelect.value = S.plan.startWeek;
  }

  function evalPlan() {
    if (pCtl) pCtl.abort();
    const ctl = (pCtl = new AbortController());
    const seq = ++pSeq;
    const params = { ...S.plan, addonIds: [...S.plan.addonIds] };
    els.estResult.setAttribute("aria-busy", "true");
    R.planPromise = API.evaluatePlan(params, { signal: ctl.signal }).then((r) => {
      if (seq !== pSeq) return null;
      R.planResult = r; R.planKey = planKey(params); R.planError = null;
      els.estResult.setAttribute("aria-busy", "false");
      renderPlanResult();
      return r;
    }).catch((e) => {
      if (isAbort(e) || seq !== pSeq) return null;
      R.planError = e;
      els.estResult.setAttribute("aria-busy", "false");
      renderPlanResult();
      return null;
    });
    return R.planPromise;
  }

  async function freshPlan() {
    for (let i = 0; i < 4; i++) {
      await R.planPromise;
      if (R.planResult && R.planKey === planKey(S.plan)) return R.planResult;
      if (R.planError) return null;
    }
    return null;
  }

  function findFeasibleStart(r) {
    const weeks = cat().calendarWeeks, n = r.totalWeeks;
    const ok = (i) => i + n <= weeks.length && weeks.slice(i, i + n).every((w) => !w.busy);
    const starts = weeks.filter((w) => w.selectableAsStart).map((w) => w.index);
    const cur = weeks.findIndex((w) => w.week === r.startWeek);
    const idx = starts.find((i) => i >= cur && ok(i));
    const alt = idx != null ? idx : starts.find(ok);
    return alt == null ? null : weeks[alt];
  }

  function renderPlanResult() {
    const r = R.planResult;
    if (R.planError && !r) {
      els.estResult.replaceChildren(h("p", { class: "muted", text: `测算失败：${R.planError.message || "请稍后重试"}` }), h("button", { type: "button", class: "btn small", onclick: evalPlan }, "重试测算"));
      return;
    }
    if (!r) return;
    const stale = R.planKey !== planKey(S.plan);
    const children = [
      h("div", { class: "result-main" },
        h("div", { class: "stat" }, h("span", { text: "总周期" }), h("strong", { text: `${r.totalWeeks} 周` }), h("em", { text: `${r.startWeekLabel} → ${r.endWeekLabel}` })),
        h("div", { class: "stat" }, h("span", { text: "参考预算" }), h("strong", { text: `${r.budgetMinK}–${r.budgetMaxK}k` }), h("em", { text: "人民币 · 区间估算" })),
        h("p", { class: "result-sub", text: `${r.modeLabel}${r.addonLabels.length ? "＋" + r.addonLabels.join("、") : ""} · ${r.scaleLabel}${stale ? " · 正在按最新配置重新测算…" : ""}` })),
    ];
    if (r.conflict.hasConflict) {
      const target = findFeasibleStart(r);
      children.push(h("div", { class: "conflict", role: "alert" },
        h("strong", { text: "档期冲突：" }), ` ${r.conflict.message}`,
        h("ul", {}, r.conflict.busyWeeks.map((b) => h("li", { text: `${b.label}：${b.reason}` }))),
        target
          ? h("button", { type: "button", class: "btn small", "data-testid": "est-resolve", onclick: () => changePlan({ startWeek: target.week }, `顺延至 ${target.label}`) }, `一键顺延至 ${target.label} 启动（连续 ${r.totalWeeks} 周均空闲）`)
          : h("p", { class: "small", text: "近期开放窗口内已没有连续空档，可减少附加模块或降低规模档位后再试。" })));
    } else {
      children.push(h("div", { class: "ok-note", text: `✓ ${r.startWeekLabel}起连续 ${r.totalWeeks} 周档期均空闲，可直接带入咨询单。` }));
    }
    els.estResult.replaceChildren(...children);

    els.milestones.replaceChildren(...r.milestones.map((m) => h("li", {}, h("strong", { text: `${m.title}（${m.weeks} 周）` }), h("small", { text: m.weekRangeLabel }), h("span", { text: m.deliverable }))));
    renderCalendar(r);
    const blocked = r.conflict.hasConflict || stale;
    els.applyBtn.setAttribute("aria-disabled", String(blocked));
    els.applyHint.textContent = r.conflict.hasConflict ? "当前方案存在档期冲突，请先顺延至空闲周再带入咨询表单。" : "将当前对比项目与排期方案写入留言，不会覆盖你已写的内容。";
    renderAttach();
  }

  function renderCalendar(r) {
    const weeks = cat().calendarWeeks;
    const start = weeks.findIndex((w) => w.week === r.startWeek);
    els.calendar.setAttribute("aria-label", `14 周档期：${weeks.filter((w) => w.busy).map((w) => w.label + "已约满").join("；")}；本方案 ${r.startWeekLabel} 至 ${r.endWeekLabel}`);
    els.calendar.replaceChildren(...weeks.map((w) => {
      const inSpan = w.index >= start && w.index < start + r.totalWeeks;
      const cls = ["cal-cell"];
      if (w.busy) cls.push("busy");
      if (inSpan) cls.push(w.busy ? "clash" : "span");
      if (w.index === start) cls.push("start");
      const m = /^(\d+月)(第\d+周)$/.exec(w.label);
      return h("div", { class: cls.join(" "), title: `${w.label}${w.busy ? "：" + w.busyReason : ""}` }, h("b", { text: m ? m[1] : w.label }), m ? m[2] : "");
    }));
  }

  /* ---------------------------------------------------------------- 带入咨询表单 */
  async function applyToContact() {
    const r = await freshPlan();
    if (!r) { toast("排期仍在测算中，请稍后再试"); return; }
    if (r.conflict.hasConflict) {
      toast("当前方案存在档期冲突，请先顺延至空闲周");
      els.estResult.scrollIntoView({ block: "center", behavior: "smooth" });
      return;
    }
    await ensureProjects(S.compare);
    const titles = S.compare.map((id) => (R.cache.get(id) || {}).title).filter(Boolean);
    const block = `【方案带入】${titles.length ? `对比项目：${titles.join("、")}；` : ""}排期：${r.modeLabel}${r.addonLabels.length ? "＋" + r.addonLabels.join("、") : ""}｜${r.startWeekLabel}启动，共${r.totalWeeks}周，参考预算${r.budgetMinK}–${r.budgetMaxK}k\n`;
    let text = els.cMessage.value;
    if (BLOCK_RE.test(text)) text = text.replace(BLOCK_RE, block);
    else text = text ? text.replace(/\s*$/, "") + "\n\n" + block : block;
    els.cMessage.value = text.replace(/\s+$/, "");
    S.draft.message = els.cMessage.value;
    S.attached = true;
    persist();
    updateMsgCount();
    renderAttach();
    $("#contact").scrollIntoView({ behavior: "smooth", block: "start" });
    els.cMessage.focus({ preventScroll: true });
    const end = els.cMessage.value.length;
    els.cMessage.setSelectionRange(end, end);
    toast(els.cMessage.value.length > 500 ? "已带入方案，但留言超过 500 字，请精简" : "已带入方案，你原有的留言内容已保留");
  }

  function renderAttach() {
    if (!R.boot) return;
    els.attachCard.hidden = !S.attached;
    if (!S.attached) return;
    const r = R.planResult;
    const parts = [];
    if (S.compare.length) parts.push(`对比项目 ${S.compare.length} 份`);
    parts.push(r ? `排期 ${r.modeLabel} · ${r.startWeekLabel}起 ${r.totalWeeks} 周` : "排期方案");
    els.attachText.textContent = `提交时将一并附带：${parts.join("；")}。`;
  }

  /* ---------------------------------------------------------------- 咨询表单 */
  function updateMsgCount() {
    const n = els.cMessage.value.trim().length;
    els.msgCount.textContent = `${n} / 500（至少 10 字）`;
    els.msgCount.style.color = n > 500 ? "var(--warn)" : "";
  }

  const fieldEl = { name: () => els.cName, email: () => els.cEmail, message: () => els.cMessage };

  function validate() {
    const name = els.cName.value.trim(), email = els.cEmail.value.trim(), msg = els.cMessage.value.trim();
    if (!name || name.length > 60) return { field: "name", msg: "请填写有效的姓名或团队称呼（1～60 字）。" };
    if (!EMAIL_RE.test(email)) return { field: "email", msg: "请填写格式正确的回复邮箱地址。" };
    if (msg.length < 10 || msg.length > 500) return { field: "message", msg: `合作留言需在 10～500 字之间（当前 ${msg.length} 字）。` };
    return null;
  }

  function showError(msg, field, info) {
    R.errorField = field || null;
    els.cError.textContent = msg;
    els.cError.classList.toggle("info", !!info);
    els.cError.hidden = false;
    Object.values(fieldEl).forEach((f) => f().removeAttribute("aria-invalid"));
    if (field) fieldEl[field]().setAttribute("aria-invalid", "true");
  }
  function clearError() {
    R.errorField = null;
    els.cError.hidden = true;
    els.cError.textContent = "";
    Object.values(fieldEl).forEach((f) => f().removeAttribute("aria-invalid"));
  }

  function onFieldInput(field) {
    S.draft = { name: els.cName.value, email: els.cEmail.value, message: els.cMessage.value };
    persist();
    updateMsgCount();
    if (R.errorField === field) {
      const v = validate();
      if (!v || v.field !== field) {
        // 该字段已改对：立即消错（若其后字段仍有问题，不提前报错，留到提交时提示）
        clearError();
      }
    } else if (!R.errorField && !els.cError.hidden) {
      clearError();
    }
  }

  async function onSubmit(e) {
    e.preventDefault();
    if (R.submitting) return;
    const v = validate();
    if (v) { showError(v.msg, v.field); fieldEl[v.field]().focus(); return; }
    R.submitting = true;
    els.cSubmit.disabled = true;
    els.cSubmit.setAttribute("aria-busy", "true");
    els.cSubmit.textContent = "提交中…";
    clearError();
    try {
      const payload = { name: els.cName.value.trim(), email: els.cEmail.value.trim(), message: els.cMessage.value.trim() };
      if (S.attached) {
        const r = await freshPlan();
        if (r && r.conflict.hasConflict) { showError("所选排期仍存在繁忙周冲突，请先在规划台顺延至空闲周，或点击「不随单附带」。"); return; }
        if (S.compare.length) payload.comparedProjectIds = [...S.compare];
        payload.planSnapshot = { ...S.plan, addonIds: [...S.plan.addonIds] };
      }
      const res = await API.submitInquiry(payload);
      onSubmitted(res);
    } catch (err) {
      if (err && err.code === "VALIDATION_ERROR") showError(err.message, err.field);
      else if (err && err.code === "SERVICE_BUSY") showError(`${err.message} 你填写的内容都还在，点击「重试提交」即可。`, null, true);
      else if (err && err.code === "SCHEDULE_CONFLICT") showError(err.message);
      else if (err && err.code === "DUPLICATE_SUBMIT") showError("上一笔咨询仍在处理中，请稍候。", null, true);
      else showError((err && err.message) || "提交失败，请稍后重试。", null, true);
      if (err && err.retryable) R.retryLabel = true;
    } finally {
      R.submitting = false;
      els.cSubmit.disabled = false;
      els.cSubmit.removeAttribute("aria-busy");
      els.cSubmit.textContent = R.retryLabel ? "重试提交" : "提交合作咨询";
    }
  }

  function onSubmitted(res) {
    R.retryLabel = false;
    clearError();
    els.receiptId.textContent = `回执单号：${res.inquiryId}`;
    els.receiptText.textContent = res.formattedSummary;
    els.receipt.hidden = false;
    S.draft = { name: "", email: "", message: "" };
    S.attached = false;
    els.cName.value = els.cEmail.value = els.cMessage.value = "";
    updateMsgCount();
    renderAttach();
    persist();
    els.receipt.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }

  async function copyReceipt() {
    const text = els.receiptText.textContent;
    els.copyBtn.textContent = "✓ 已复制";
    setTimeout(() => { els.copyBtn.textContent = "复制回执摘要"; }, 1800);
    toast("回执摘要已复制到剪贴板");
    try {
      await navigator.clipboard.writeText(text);
    } catch (_e) {
      const ta = h("textarea", { style: "position:fixed;left:-9999px;top:0", "aria-hidden": "true" });
      ta.value = text;
      document.body.append(ta);
      ta.select();
      try { document.execCommand("copy"); } catch (_e2) { /* ignore */ }
      ta.remove();
    }
  }

  /* ---------------------------------------------------------------- 启动 */
  function navTo(id) {
    const go = () => {
      const el = document.getElementById(id);
      if (el) el.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
    };
    if (R.route.kind === "detail") {
      history.pushState({ fromList: false }, "", "#/");
      R.listScrollY = 0;
      syncRoute(true);
      requestAnimationFrame(go);
    } else go();
  }

  function bindEvents() {
    document.addEventListener("keydown", onKeydown);
    $$("[data-nav]").forEach((b) => b.addEventListener("click", () => navTo(b.dataset.nav)));
    $("#brand").addEventListener("click", () => { if (R.route.kind === "detail") navTo("hero"); else window.scrollTo({ top: 0, behavior: "smooth" }); });
    els.themeBtn.addEventListener("click", () => { applyTheme(S.theme === "dark" ? "light" : "dark"); persist(); });
    els.undoBtn.addEventListener("click", () => stepHistory(-1));
    els.redoBtn.addEventListener("click", () => stepHistory(1));

    els.searchInput.addEventListener("input", () => { S.query = els.searchInput.value; persist(); requestCatalog(false); });
    els.sortSelect.addEventListener("change", () => { S.sortBy = els.sortSelect.value; persist(); requestCatalog(true); });
    els.favFilter.addEventListener("click", () => { S.favOnly = !S.favOnly; renderFilters(); persist(); requestCatalog(true); });

    els.scaleSelect.addEventListener("change", () => {
      const s = cat().scales.find((x) => x.id === els.scaleSelect.value);
      changePlan({ scaleId: els.scaleSelect.value }, `调整业务规模「${s ? s.label : ""}」`);
    });
    els.startSelect.addEventListener("change", () => {
      const w = cat().calendarWeeks.find((x) => x.week === els.startSelect.value);
      changePlan({ startWeek: els.startSelect.value }, `调整启动周「${w ? w.label : ""}」`);
    });
    els.planReset.addEventListener("click", resetPlan);
    els.applyBtn.addEventListener("click", applyToContact);

    els.compareOpen.addEventListener("click", openCompare);
    els.compareClear.addEventListener("click", clearCompare);
    els.compareClose.addEventListener("click", closeCompare);
    els.compareBackdrop.addEventListener("click", closeCompare);

    els.cName.addEventListener("input", () => onFieldInput("name"));
    els.cEmail.addEventListener("input", () => onFieldInput("email"));
    els.cMessage.addEventListener("input", () => onFieldInput("message"));
    els.contactForm.addEventListener("submit", onSubmit);
    els.copyBtn.addEventListener("click", copyReceipt);
    els.detachBtn.addEventListener("click", () => { S.attached = false; persist(); renderAttach(); toast("提交时将不再附带方案与对比项目"); });

    window.addEventListener("popstate", () => syncRoute(false));
    window.addEventListener("hashchange", () => syncRoute(false));
    let scrollTimer = 0;
    window.addEventListener("scroll", () => {
      if (R.route.kind === "list" && !els.homeView.hidden) {
        R.listScrollY = window.scrollY;
        clearTimeout(scrollTimer);
        scrollTimer = setTimeout(persistScroll, 200);
      }
      if (!readTick && R.route.kind === "detail") { readTick = true; requestAnimationFrame(updateReading); }
    }, { passive: true });
    window.addEventListener("resize", () => { if (R.route.kind === "detail" && !readTick) { readTick = true; requestAnimationFrame(updateReading); } });
    window.addEventListener("pagehide", () => { if (R.route.kind === "list") persistScroll(); });
  }

  async function start() {
    if ("scrollRestoration" in history) history.scrollRestoration = "manual";
    const saved = readStore();
    S.favorites = Array.isArray(saved.favorites) ? saved.favorites : [];
    S.compare = Array.isArray(saved.compare) ? saved.compare.slice(0, MAX_COMPARE) : [];
    S.query = typeof saved.query === "string" ? saved.query : "";
    S.category = typeof saved.category === "string" ? saved.category : "all";
    S.sortBy = typeof saved.sortBy === "string" ? saved.sortBy : "featured";
    S.favOnly = !!saved.favOnly;
    S.draft = { name: "", email: "", message: "", ...(saved.draft || {}) };
    S.attached = !!saved.attached;
    applyTheme(saved.theme || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"));
    R.listScrollY = (history.state && history.state.scrollY) || 0;
    bindEvents();

    let boot;
    try { boot = await API.getBootstrap(); } catch (e) {
      els.demoNotice.replaceChildren("页面初始化失败：" + (e.message || "未知错误") + " ", h("button", { type: "button", class: "link-btn", onclick: () => location.reload() }, "重新加载"));
      return;
    }
    R.boot = boot;
    const p = boot.profile;
    els.brandName.textContent = p.name;
    els.heroName.textContent = p.name;
    els.heroLoc.textContent = `${p.location}`;
    els.heroTitle.textContent = p.title;
    els.heroTagline.textContent = p.tagline;
    els.heroBio.textContent = p.bio;
    els.heroMetrics.replaceChildren(...p.metrics.map((m) => h("div", {}, h("dt", { text: m.label }), h("dd", { text: m.value }))));
    els.demoNotice.textContent = `${p.demoNotice} 咨询邮箱：${p.contactEmail}（${p.contactEmailNote}）`;
    els.emailNote.textContent = `咨询将发送至 ${p.contactEmail}（${p.contactEmailNote}）。`;
    els.footerText.textContent = `${p.studio} · ${p.demoNotice}`;
    document.title = `${p.name} · ${p.title}`;

    els.sortSelect.replaceChildren(...boot.sortOptions.map((o) => h("option", { value: o.id }, o.label)));
    if (!boot.sortOptions.some((o) => o.id === S.sortBy)) S.sortBy = "featured";
    if (!boot.categories.some((c) => c.id === S.category)) S.category = "all";
    els.sortSelect.value = S.sortBy;
    els.searchInput.value = S.query;
    renderFilters();

    buildPlannerStatic();
    S.plan = validPlan(saved.plan);
    renderPlanControls();
    R.hist = [snap("初始状态")];
    R.histIdx = 0;
    renderHistoryButtons();

    els.cName.value = S.draft.name;
    els.cEmail.value = S.draft.email;
    els.cMessage.value = S.draft.message;
    updateMsgCount();

    R.route = { kind: "list", key: "list" };
    syncRoute(true);
    runCatalog();
    evalPlan();
    renderAttach();

    // 恢复对比篮：补齐缓存并剔除已失效的项目
    ensureProjects(S.compare).then((ok) => {
      if (ok.length !== S.compare.length) { S.compare = ok; R.hist[0] = snap("初始状态"); persist(); syncCardStates(); }
      renderCompare();
    });
    persist();
  }

  start();
})();

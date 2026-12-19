(() => {
  "use strict";

  const API = window.LincheMockAPI;
  const STORAGE_KEY = "linche_workbench_v1";
  const MAX_COMPARE = 3;
  const MAX_HISTORY = 50;
  const SUMMARY_START = "【工作台方案摘要】";
  const SUMMARY_END = "【/工作台方案摘要】";
  const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;
  const SERIES_COLORS = ["var(--series-0)", "var(--series-1)", "var(--series-2)"];
  const SERIES_DASHES = ["", "6 3", "2.5 2.5"];

  const $ = (sel) => document.querySelector(sel);
  const byId = (id) => document.getElementById(id);

  /* 独立异步请求通道（AbortController + 单调递增序号双重防倒灌） */
  function createAsyncChannel() {
    let latestSeq = 0;
    let activeCtrl = null;
    return {
      async run(taskFn) {
        if (activeCtrl) activeCtrl.abort();
        const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
        activeCtrl = ctrl;
        const seq = ++latestSeq;
        try {
          const data = await taskFn(ctrl ? ctrl.signal : undefined);
          if (seq !== latestSeq || (ctrl && ctrl.signal.aborted)) return { stale: true, data: null };
          return { stale: false, data };
        } catch (err) {
          if (seq !== latestSeq || (ctrl && ctrl.signal.aborted) || err?.name === "AbortError" || err?.code === "ABORTED") {
            return { stale: true, aborted: true, data: null };
          }
          throw err;
        }
      },
      abort() {
        latestSeq += 1;
        if (activeCtrl) {
          activeCtrl.abort();
          activeCtrl = null;
        }
      }
    };
  }

  const catalogChannel = createAsyncChannel();
  const detailChannel = createAsyncChannel();
  const planChannel = createAsyncChannel();

  const state = {
    theme: document.documentElement.dataset.theme === "dark" ? "dark" : "light",
    bootstrap: null,
    filter: { query: "", category: "all", sortBy: "featured", favoritesOnly: false },
    favoriteIds: [],
    comparedIds: [],
    plan: { modeId: "diag", addonIds: [], scaleId: "standard", startWeek: "2026-W49" },
    projectLookup: Object.create(null),
    planEvaluation: null,
    undoStack: [],
    redoStack: [],
    activeRouteKey: "",
    activeDetail: null,
    listScrollY: 0,
    listOriginSelector: null,
    modalOpen: false,
    modalReturnFocusEl: null,
    isSubmitting: false,
    contactErrorField: null,
    lastReceipt: null,
    isComposingSearch: false,
    timers: { copy: null, shift: null, toast: null },
    scrollRafPending: false
  };

  const dom = {
    workbenchView: byId("workbench-view"),
    detailView: $("[data-testid='detail-view']"),
    undoBtn: $("[data-testid='workbench-undo']"),
    redoBtn: $("[data-testid='workbench-redo']"),
    themeToggle: $("[data-testid='theme-toggle']"),
    searchInput: $("[data-testid='search-input']"),
    searchClearBtn: byId("search-clear-btn"),
    categoryFilter: $("[data-testid='category-filter']"),
    favoriteFilter: $("[data-testid='favorite-filter']"),
    sortControl: $("[data-testid='sort-control']"),
    emptyState: $("[data-testid='empty-state']"),
    projectList: $("[data-testid='project-list']"),
    articleList: $("[data-testid='article-list']"),
    estScaleSelect: $("[data-testid='est-scale']"),
    estStartWeekSelect: $("[data-testid='est-start-week']"),
    estResult: $("[data-testid='est-result']"),
    estMilestones: $("[data-testid='est-milestones']"),
    estApplyBtn: $("[data-testid='est-apply-to-contact']"),
    estResetBtn: $("[data-testid='est-reset']"),
    contactSection: $("[data-testid='contact-section']"),
    contactName: $("[data-testid='contact-name']"),
    contactEmail: $("[data-testid='contact-email']"),
    contactMessage: $("[data-testid='contact-message']"),
    contactError: $("[data-testid='contact-error']"),
    contactSubmit: $("[data-testid='contact-submit']"),
    contactReceipt: $("[data-testid='contact-receipt']"),
    contactCopy: $("[data-testid='contact-copy']"),
    detailBack: $("[data-testid='detail-back']"),
    articleToc: $("[data-testid='article-toc']"),
    detailTitle: $("[data-testid='detail-title']"),
    detailBody: $("[data-testid='detail-body']"),
    articlePrev: $("[data-testid='article-prev']"),
    articleNext: $("[data-testid='article-next']"),
    compareBar: $("[data-testid='compare-bar']"),
    compareOpen: $("[data-testid='compare-open']"),
    compareClear: $("[data-testid='compare-clear']"),
    compareBackdrop: byId("compare-modal-backdrop"),
    comparePanel: $("[data-testid='compare-panel']"),
    compareClose: $("[data-testid='compare-close']"),
    compareChart: $("[data-testid='compare-chart']"),
    toastRegion: byId("toast-region")
  };

  /* 通用工具函数 */
  const esc = (s) =>
    String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  const clonePlan = (p) => ({
    modeId: p.modeId,
    addonIds: Array.isArray(p.addonIds) ? [...p.addonIds] : [],
    scaleId: p.scaleId,
    startWeek: p.startWeek
  });

  const snapshotWorkbench = () => ({ comparedIds: [...state.comparedIds], plan: clonePlan(state.plan) });

  function isEditableTarget(el) {
    if (!el || el === document.body || el === document.documentElement) return false;
    const tag = (el.tagName || "").toUpperCase();
    if (tag === "TEXTAREA") return true;
    if (tag === "INPUT") {
      return ["text", "search", "email", "url", "tel", "password", "number"].includes((el.type || "text").toLowerCase());
    }
    return Boolean(el.isContentEditable);
  }

  function clearToast() {
    if (state.timers.toast) clearTimeout(state.timers.toast);
    state.timers.toast = null;
    if (dom.toastRegion) dom.toastRegion.innerHTML = "";
  }

  function showToast(text) {
    if (!dom.toastRegion) return;
    clearToast();
    const item = document.createElement("div");
    item.className = "toast-item";
    item.textContent = text;
    dom.toastRegion.appendChild(item);
    state.timers.toast = setTimeout(clearToast, 1800);
  }

  function loadPersisted() {
    try {
      const parsed = JSON.parse(localStorage.getItem(STORAGE_KEY) || "null");
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_e) {
      return null;
    }
  }

  function savePersisted() {
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          theme: state.theme,
          favoriteIds: [...state.favoriteIds],
          comparedIds: [...state.comparedIds],
          plan: clonePlan(state.plan),
          filter: { ...state.filter },
          contactDraft: {
            name: dom.contactName.value,
            email: dom.contactEmail.value,
            message: dom.contactMessage.value
          }
        })
      );
    } catch (_e) {}
  }

  function findEarliestFreeStartWeek(calendarWeeks, totalWeeks, currentStartWeek) {
    if (!Array.isArray(calendarWeeks) || !calendarWeeks.length) return null;
    const span = Math.max(1, Number(totalWeeks) || 1);
    const curIdx = Math.max(0, calendarWeeks.findIndex((w) => w.week === currentStartWeek));
    const isFeasible = (idx) => {
      const start = calendarWeeks[idx];
      if (!start?.selectableAsStart || idx + span > calendarWeeks.length) return false;
      for (let k = 0; k < span; k++) if (calendarWeeks[idx + k].busy) return false;
      return true;
    };
    for (let i = curIdx + 1; i < calendarWeeks.length; i++) if (isFeasible(i)) return calendarWeeks[i];
    for (let j = 0; j < curIdx; j++) if (isFeasible(j)) return calendarWeeks[j];
    return null;
  }

  function buildSummaryBlock(compact) {
    const lines = [SUMMARY_START];
    const titles = state.comparedIds.map((id) => state.projectLookup[id]?.title || id).filter(Boolean);
    if (titles.length) lines.push(`对比项目：${titles.join(" / ")}`);
    const ev = state.planEvaluation;
    if (ev) {
      if (compact) {
        lines.push(`排期测算：${ev.modeLabel}｜${ev.scaleLabel}｜${ev.startWeekLabel}起共${ev.totalWeeks}周｜预算${ev.budgetMinK}k–${ev.budgetMaxK}k`);
      } else {
        const addons = ev.addonLabels?.length ? ev.addonLabels.join("、") : "无附加模块";
        lines.push(`合作模式：${ev.modeLabel}（${ev.scaleLabel}）`);
        lines.push(`附加模块：${addons}`);
        lines.push(`排期与预算：${ev.startWeekLabel}至${ev.endWeekLabel}（共${ev.totalWeeks}周，参考预算 ${ev.budgetMinK}k–${ev.budgetMaxK}k）`);
      }
    }
    lines.push(SUMMARY_END);
    return lines.join("\n");
  }

  function mergeSummaryIntoMessage(existingText) {
    const raw = String(existingText || "");
    const sIdx = raw.indexOf(SUMMARY_START);
    const eIdx = raw.indexOf(SUMMARY_END);
    const userNotes =
      sIdx !== -1 && eIdx > sIdx
        ? [raw.slice(0, sIdx).trimEnd(), raw.slice(eIdx + SUMMARY_END.length).trimStart()].filter(Boolean).join("\n\n")
        : raw.trim();

    const fullBlock = buildSummaryBlock(false);
    const compactBlock = buildSummaryBlock(true);
    if (!userNotes) return fullBlock.length <= 500 ? fullBlock : compactBlock.slice(0, 500);
    if (userNotes.length + 2 + fullBlock.length <= 500) return `${userNotes}\n\n${fullBlock}`;
    if (userNotes.length + 2 + compactBlock.length <= 500) return `${userNotes}\n\n${compactBlock}`;
    const remain = 500 - userNotes.length - 2;
    return remain >= 24 ? `${userNotes}\n\n${compactBlock.slice(0, remain)}` : userNotes.slice(0, 500);
  }

  function copyToClipboard(text) {
    const fallback = () => {
      try {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.cssText = "position:fixed;top:-9999px;left:-9999px";
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      } catch (_e) {}
    };
    if (navigator.clipboard?.writeText) navigator.clipboard.writeText(text).catch(fallback);
    else fallback();
  }

  /* 主题与工作台跨模块撤销/重做 */
  function applyTheme(nextTheme, persist) {
    state.theme = nextTheme === "dark" ? "dark" : "light";
    document.documentElement.dataset.theme = state.theme;
    dom.themeToggle.setAttribute("aria-pressed", String(state.theme === "dark"));
    byId("theme-icon").textContent = state.theme === "dark" ? "☀" : "☾";
    byId("theme-label").textContent = state.theme === "dark" ? "浅色" : "深色";
    if (persist) savePersisted();
  }

  function updateHistoryButtons() {
    dom.undoBtn.disabled = state.undoStack.length === 0;
    dom.redoBtn.disabled = state.redoStack.length === 0;
  }

  function commitWorkbenchChange(mutator) {
    const before = snapshotWorkbench();
    mutator();
    const after = snapshotWorkbench();
    if (JSON.stringify(before) === JSON.stringify(after)) return false;

    state.undoStack.push(before);
    if (state.undoStack.length > MAX_HISTORY) state.undoStack.shift();
    state.redoStack = [];
    updateHistoryButtons();
    savePersisted();

    if (JSON.stringify(before.comparedIds) !== JSON.stringify(after.comparedIds)) {
      syncCompareIndicators();
      renderCompareBar();
      if (state.modalOpen) renderCompareModalContent();
    }
    if (JSON.stringify(before.plan) !== JSON.stringify(after.plan)) {
      syncEstimatorControls();
      refreshPlan();
    }
    renderAttachedContext();
    return true;
  }

  function applySnapshot(snap) {
    const prevPlan = JSON.stringify(state.plan);
    state.comparedIds = snap.comparedIds.slice(0, MAX_COMPARE);
    state.plan = clonePlan(snap.plan);
    updateHistoryButtons();
    savePersisted();

    syncCompareIndicators();
    renderCompareBar();
    if (state.modalOpen) {
      if (!state.comparedIds.length) closeCompareModal();
      else renderCompareModalContent();
    }
    syncEstimatorControls();
    if (prevPlan !== JSON.stringify(state.plan)) refreshPlan();
    else renderCalendarStrip();
    renderAttachedContext();
  }

  function undoWorkbench() {
    if (!state.undoStack.length) return;
    state.redoStack.push(snapshotWorkbench());
    applySnapshot(state.undoStack.pop());
    showToast("已撤销上一步工作台变更");
  }

  function redoWorkbench() {
    if (!state.redoStack.length) return;
    state.undoStack.push(snapshotWorkbench());
    applySnapshot(state.redoStack.pop());
    showToast("已重做工作台变更");
  }

  /* 首屏与目录渲染 */
  function renderHeroAndMeta({ profile }) {
    byId("header-brand-name").textContent = profile.name;
    byId("demo-notice-text").textContent = profile.demoNotice;
    byId("hero-studio").textContent = profile.studio;
    byId("hero-headline").textContent = profile.tagline;
    byId("hero-role").textContent = profile.title;
    byId("hero-bio").textContent = profile.bio;
    byId("hero-location").textContent = profile.location;
    byId("hero-contact-email").textContent = profile.contactEmail;
    byId("hero-contact-note").textContent = profile.contactEmailNote;
    byId("contact-email-display").textContent = profile.contactEmail;
    byId("contact-email-note").textContent = profile.contactEmailNote;
    byId("footer-studio-line").textContent = `${profile.studio} · ${profile.location}`;
    byId("hero-metrics").innerHTML = (profile.metrics || [])
      .map((m) => `<div class="dossier-metric-row"><dt>${esc(m.label)}</dt><dd>${esc(m.value)}</dd></div>`)
      .join("");
  }

  function renderCatalogControls(boot) {
    dom.categoryFilter.innerHTML = (boot.categories || [])
      .map((c) => {
        const active = state.filter.category === c.id;
        return `<button type="button" class="cat-pill" data-testid="category-option" data-category="${esc(c.id)}" aria-pressed="${active}" data-active="${active}">${esc(c.label)}</button>`;
      })
      .join("");

    dom.sortControl.innerHTML = (boot.sortOptions || [])
      .map((o) => `<option value="${esc(o.id)}">${esc(o.label)}</option>`)
      .join("");
    dom.sortControl.value = state.filter.sortBy;
    dom.searchInput.value = state.filter.query;
    dom.searchClearBtn.hidden = !state.filter.query;
    syncFavoriteFilterBtn();
  }

  function syncCategoryButtons() {
    dom.categoryFilter.querySelectorAll("[data-testid='category-option']").forEach((btn) => {
      const active = btn.dataset.category === state.filter.category;
      btn.setAttribute("aria-pressed", String(active));
      btn.dataset.active = String(active);
    });
  }

  function syncFavoriteFilterBtn() {
    const active = Boolean(state.filter.favoritesOnly);
    dom.favoriteFilter.setAttribute("aria-pressed", String(active));
    dom.favoriteFilter.dataset.active = String(active);
    byId("favorite-count-badge").textContent = String(state.favoriteIds.length);
  }

  function renderProjectCard(p) {
    const isFav = state.favoriteIds.includes(p.id);
    const isCmp = state.comparedIds.includes(p.id);
    const metricsHtml = (p.metricList || [])
      .map(
        (m) => `<div class="mini-metric">
          <div class="mini-metric-head"><span>${esc(m.axis)}</span><span class="mono" style="font-weight:600;color:var(--text-primary)">${esc(m.score)}</span></div>
          <div class="mini-bar-track"><div class="mini-bar-fill" style="width:${Math.min(100, Math.max(0, Number(m.score) || 0))}%"></div></div>
        </div>`
      )
      .join("");

    return `<article class="project-card${isCmp ? " is-compared" : ""}" data-testid="project-card" data-id="${esc(p.id)}">
      <div class="row-between" style="margin-bottom:10px">
        <span class="category-badge">${esc(p.categoryLabel)}</span>
        <span class="muted-xs mono">${esc(p.date)} · 复杂度 ${esc(p.depthScore)}</span>
      </div>
      <button type="button" class="card-title-btn" data-testid="project-open" data-project-id="${esc(p.id)}">${esc(p.title)}</button>
      <p class="card-summary">${esc(p.summary)}</p>
      <div class="card-metrics-mini">${metricsHtml}</div>
      <div class="card-tags">${(p.tags || []).map((t) => `<span class="tag-chip">${esc(t)}</span>`).join("")}</div>
      <div class="card-footer-actions">
        <button type="button" class="btn btn-secondary btn-sm" data-open-project="${esc(p.id)}">查看完整方案</button>
        <div class="card-action-group">
          <button type="button" class="chip-action-btn" data-testid="favorite-btn" data-project-id="${esc(p.id)}" aria-pressed="${isFav}" data-favorited="${isFav}">${isFav ? "★ 已收藏" : "☆ 收藏"}</button>
          <button type="button" class="chip-action-btn" data-testid="compare-toggle" data-project-id="${esc(p.id)}" aria-pressed="${isCmp}" data-compared="${isCmp}">${isCmp ? "✓ 已加入对比" : "+ 加入对比"}</button>
        </div>
      </div>
    </article>`;
  }

  function renderArticleCard(a) {
    return `<article class="article-card" data-testid="article-card" data-id="${esc(a.id)}">
      <div class="article-meta-col">
        <span class="mono" style="font-size:0.84rem;font-weight:600">${esc(a.date)}</span>
        <span class="category-badge">${esc(a.category)}</span>
        <span class="muted-xs">约 ${esc(a.readingMinutes)} 分钟 · ${esc(a.tocCount)} 节</span>
      </div>
      <div class="article-main-col">
        <button type="button" class="article-title-btn" data-testid="article-open" data-article-id="${esc(a.id)}">${esc(a.title)}</button>
        <p class="article-summary">${esc(a.summary)}</p>
        <div class="card-tags" style="margin-bottom:0">${(a.tags || []).map((t) => `<span class="tag-chip">${esc(t)}</span>`).join("")}</div>
      </div>
      <div><button type="button" class="btn btn-secondary btn-sm" data-open-article="${esc(a.id)}">阅读全文</button></div>
    </article>`;
  }

  function renderCatalogResults(data) {
    const projects = data.projects || [];
    const articles = data.articles || [];
    projects.forEach((p) => { state.projectLookup[p.id] = p; });

    const q = state.filter.query.trim();
    byId("catalog-stats").textContent = [
      `共匹配 ${projects.length} 份代表项目`,
      `${articles.length} 篇实测手记`,
      q ? `关键词「${q}」` : ""
    ].filter(Boolean).join(" · ");
    byId("projects-count-label").textContent = `${projects.length} 份方案`;
    byId("articles-count-label").textContent = `${articles.length} 篇长文`;

    const allEmpty = projects.length === 0 && articles.length === 0;
    const projOnlyEmpty = projects.length === 0 && articles.length > 0;
    dom.emptyState.hidden = !(allEmpty || projOnlyEmpty);
    if (allEmpty) {
      byId("empty-state-title").textContent = q ? `未找到与「${q}」匹配的项目或手记` : "当前筛选组合下暂无匹配内容";
      byId("empty-state-desc").textContent = "可以一键恢复全部方案与手记，或直接点击下方常用技术词继续检索。";
      byId("empty-clear-fav-btn").hidden = !state.filter.favoritesOnly;
    } else if (projOnlyEmpty) {
      byId("empty-state-title").textContent = state.filter.favoritesOnly ? "当前条件下暂无已收藏的代表项目" : "该分类或搜索条件下暂无代表项目";
      byId("empty-state-desc").textContent = "下方仍为您保留匹配的实测手记；如需浏览项目方案，可清除筛选或取消「只看已收藏」。";
      byId("empty-clear-fav-btn").hidden = !state.filter.favoritesOnly;
    }

    byId("projects-block").hidden = projects.length === 0;
    byId("articles-block").hidden = articles.length === 0;
    dom.projectList.innerHTML = projects.map(renderProjectCard).join("");
    dom.articleList.innerHTML = articles.map(renderArticleCard).join("");
    renderCompareBar();
    renderAttachedContext();
  }

  function syncCompareIndicators() {
    document.querySelectorAll("[data-testid='project-card']").forEach((card) => {
      const isCmp = state.comparedIds.includes(card.dataset.id);
      card.classList.toggle("is-compared", isCmp);
      const btn = card.querySelector("[data-testid='compare-toggle']");
      if (btn) {
        btn.setAttribute("aria-pressed", String(isCmp));
        btn.dataset.compared = String(isCmp);
        btn.textContent = isCmp ? "✓ 已加入对比" : "+ 加入对比";
      }
    });
    if (state.activeDetail?.type === "project") renderDetailProjectActions(state.activeDetail.item);
  }

  function syncFavoriteIndicators() {
    document.querySelectorAll("[data-testid='favorite-btn']").forEach((btn) => {
      const isFav = state.favoriteIds.includes(btn.dataset.projectId);
      btn.setAttribute("aria-pressed", String(isFav));
      btn.dataset.favorited = String(isFav);
      btn.textContent = isFav ? "★ 已收藏" : "☆ 收藏";
    });
    syncFavoriteFilterBtn();
    if (state.activeDetail?.type === "project") renderDetailProjectActions(state.activeDetail.item);
  }

  async function refreshCatalog() {
    byId("catalog-sync-indicator").hidden = false;
    dom.projectList.classList.add("is-updating");
    dom.articleList.classList.add("is-updating");
    dom.projectList.setAttribute("aria-busy", "true");
    try {
      const res = await catalogChannel.run((signal) =>
        API.queryCatalog({ ...state.filter, favoriteIds: [...state.favoriteIds] }, { signal })
      );
      if (res.stale) return;
      renderCatalogResults(res.data);
    } catch (err) {
      byId("catalog-stats").textContent = `检索服务暂时异常：${err?.message || "请稍后重试"}`;
    } finally {
      byId("catalog-sync-indicator").hidden = true;
      dom.projectList.classList.remove("is-updating");
      dom.articleList.classList.remove("is-updating");
      dom.projectList.removeAttribute("aria-busy");
    }
  }

  /* 悬浮对比栏、原生 SVG 雷达图与焦点闭环弹窗 */
  function renderCompareBar() {
    const count = state.comparedIds.length;
    dom.compareBar.hidden = count === 0;
    document.body.classList.toggle("has-compare-bar", count > 0);
    if (!count) return;
    byId("compare-count-text").textContent = `已选 ${count}/${MAX_COMPARE}`;
    byId("compare-chips").innerHTML = state.comparedIds
      .map((id) => {
        const title = state.projectLookup[id]?.title || id;
        return `<span class="compare-chip"><span>${esc(title)}</span><button type="button" class="compare-chip-remove" data-remove-compare="${esc(id)}" aria-label="移出对比：${esc(title)}">×</button></span>`;
      })
      .join("");
  }

  function buildRadarSvg(svgEl, projects) {
    const NS = "http://www.w3.org/2000/svg";
    svgEl.replaceChildren();
    if (!projects.length) return;

    const axes = projects[0].radarAxes || ["回归覆盖度", "接入轻量度", "排障可解释性", "交付敏捷度"];
    const n = axes.length;
    const cx = 230, cy = 180, maxR = 114;
    const svgNode = (tag, attrs, text) => {
      const node = document.createElementNS(NS, tag);
      Object.entries(attrs || {}).forEach(([k, v]) => node.setAttribute(k, String(v)));
      if (text !== undefined) node.textContent = String(text);
      return node;
    };
    const polar = (i, r) => {
      const angle = -Math.PI / 2 + (i * 2 * Math.PI) / n;
      return { x: +(cx + Math.cos(angle) * maxR * r).toFixed(1), y: +(cy + Math.sin(angle) * maxR * r).toFixed(1), angle };
    };

    [25, 50, 75, 100].forEach((lv) => {
      const ratio = lv / 100;
      const pts = axes.map((_, i) => { const p = polar(i, ratio); return `${p.x},${p.y}`; }).join(" ");
      svgEl.appendChild(svgNode("polygon", {
        points: pts,
        fill: lv === 100 ? "var(--bg-surface)" : "none",
        "fill-opacity": lv === 100 ? "0.6" : "0",
        stroke: "var(--chart-grid)",
        "stroke-width": lv === 100 ? "1.3" : "1",
        "stroke-dasharray": lv === 100 ? "" : "3 3"
      }));
      svgEl.appendChild(svgNode("text", {
        x: +(cx + maxR * ratio * 0.54 + 5).toFixed(1),
        y: +(cy - maxR * ratio * 0.54 - 2).toFixed(1),
        fill: "var(--chart-scale-text)",
        "font-size": "10",
        "font-family": "var(--font-mono)"
      }, lv));
    });

    axes.forEach((axis, i) => {
      const end = polar(i, 1);
      svgEl.appendChild(svgNode("line", { x1: cx, y1: cy, x2: end.x, y2: end.y, stroke: "var(--chart-grid)", "stroke-width": "1" }));
      const lp = polar(i, 1.24);
      const cos = Math.cos(lp.angle);
      const sin = Math.sin(lp.angle);
      const anchor = cos > 0.25 ? "start" : cos < -0.25 ? "end" : "middle";
      const dy = sin < -0.5 ? -2 : sin > 0.5 ? 12 : 4;
      svgEl.appendChild(svgNode("text", {
        x: lp.x, y: lp.y + dy, "text-anchor": anchor,
        fill: "var(--chart-axis-text)", "font-size": "12.5", "font-weight": "600"
      }, axis));
    });

    projects.forEach((proj, pIdx) => {
      const color = SERIES_COLORS[pIdx % SERIES_COLORS.length];
      const dash = SERIES_DASHES[pIdx % SERIES_DASHES.length];
      const pts = axes.map((ax, aIdx) => polar(aIdx, Math.min(100, Math.max(0, Number(proj.metrics?.[ax]) || 0)) / 100));
      const polyAttrs = {
        points: pts.map((p) => `${p.x},${p.y}`).join(" "),
        fill: color, "fill-opacity": "0.16", stroke: color, "stroke-width": "2.4", "stroke-linejoin": "round"
      };
      if (dash) polyAttrs["stroke-dasharray"] = dash;
      svgEl.appendChild(svgNode("polygon", polyAttrs));
      pts.forEach((p) => {
        svgEl.appendChild(svgNode("circle", { cx: p.x, cy: p.y, r: "4.5", fill: color, stroke: "var(--bg-surface)", "stroke-width": "1.6" }));
      });
    });
  }

  function renderCompareModalContent() {
    const projects = state.comparedIds.map((id) => state.projectLookup[id]).filter(Boolean);
    byId("compare-panel-sub").textContent = `已并排加载 ${projects.length} 份代表方案（最多支持同时对比 3 份）`;
    buildRadarSvg(dom.compareChart, projects);

    byId("compare-chart-legend").innerHTML = projects
      .map((p, idx) => {
        const vals = (p.radarAxes || []).map((ax) => Number(p.metrics[ax]) || 0);
        const avg = vals.length ? (vals.reduce((a, b) => a + b, 0) / vals.length).toFixed(1) : "--";
        return `<div class="chart-legend-item">
          <span class="legend-left"><span class="legend-swatch" style="background:${SERIES_COLORS[idx % 3]}"></span><span>${esc(p.title)}</span></span>
          <span class="muted-xs mono" style="flex-shrink:0">均分 ${avg}</span>
        </div>`;
      })
      .join("");

    byId("compare-table-head").innerHTML =
      `<tr><th class="row-head">对比维度</th>${projects
        .map((p, idx) => `<th><div class="row-between"><span style="border-left:3px solid ${SERIES_COLORS[idx % 3]};padding-left:7px">${esc(p.title)}</span><button type="button" class="compare-chip-remove" data-remove-compare="${esc(p.id)}" aria-label="移出对比：${esc(p.title)}">×</button></div></th>`)
        .join("")}</tr>`;

    const axes = projects[0]?.radarAxes || [];
    const rows = [
      `<tr><th class="row-head">业务方向</th>${projects.map((p) => `<td><span class="category-badge">${esc(p.categoryLabel)}</span></td>`).join("")}</tr>`,
      `<tr><th class="row-head">参考周期</th>${projects.map((p) => `<td>${esc(p.durationHint)}</td>`).join("")}</tr>`,
      `<tr><th class="row-head">工程复杂度</th>${projects.map((p) => `<td class="mono"><strong>${esc(p.depthScore)}</strong> / 100</td>`).join("")}</tr>`,
      ...axes.map((ax) => {
        const best = Math.max(...projects.map((p) => Number(p.metrics[ax]) || 0));
        return `<tr><th class="row-head">${esc(ax)}</th>${projects
          .map((p, idx) => {
            const sc = Number(p.metrics[ax]) || 0;
            return `<td><div class="score-cell${projects.length > 1 && sc === best ? " is-best" : ""}"><span class="score-cell-num">${sc}</span><div class="score-cell-bar"><div class="score-cell-fill" style="width:${sc}%;background:${SERIES_COLORS[idx % 3]}"></div></div></div></td>`;
          })
          .join("")}</tr>`;
      }),
      `<tr><th class="row-head">适用场景</th>${projects.map((p) => `<td>${esc(p.scenario)}</td>`).join("")}</tr>`,
      `<tr><th class="row-head">核心交付物</th>${projects
        .map((p) => `<td><ul class="compare-deliverables">${(p.deliverables || []).map((d) => `<li>${esc(d)}</li>`).join("")}</ul></td>`)
        .join("")}</tr>`
    ];
    byId("compare-table-body").innerHTML = rows.join("");
  }

  async function ensureComparedLoaded() {
    const missing = state.comparedIds.filter((id) => !state.projectLookup[id]);
    if (!missing.length) return;
    await Promise.all(
      missing.map((id) =>
        API.getDetail({ type: "project", id })
          .then((res) => { if (res?.item) state.projectLookup[res.item.id] = res.item; })
          .catch(() => {})
      )
    );
  }

  async function openCompareModal(triggerEl) {
    if (!state.comparedIds.length) {
      showToast("请先勾选至少 1 份代表项目再展开对比");
      return;
    }
    clearToast();
    state.modalReturnFocusEl = triggerEl || document.activeElement;
    await ensureComparedLoaded();
    renderCompareModalContent();
    state.modalOpen = true;
    dom.compareBackdrop.hidden = false;
    document.body.classList.add("modal-open");
    dom.compareClose.focus({ preventScroll: true });
  }

  function closeCompareModal() {
    if (!state.modalOpen) return;
    state.modalOpen = false;
    dom.compareBackdrop.hidden = true;
    document.body.classList.remove("modal-open");
    state.modalReturnFocusEl?.focus?.({ preventScroll: true });
    state.modalReturnFocusEl = null;
  }

  function handleModalFocusTrap(e) {
    if (e.key === "Escape") {
      e.preventDefault();
      closeCompareModal();
      return;
    }
    if (e.key !== "Tab") return;
    const focusables = [...dom.comparePanel.querySelectorAll('button:not([disabled]), a[href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')]
      .filter((el) => el.offsetParent !== null);
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (e.shiftKey && (document.activeElement === first || !dom.comparePanel.contains(document.activeElement))) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && (document.activeElement === last || !dom.comparePanel.contains(document.activeElement))) {
      e.preventDefault();
      first.focus();
    }
  }

  /* 排期与预算测算工作台 */
  function renderEstimatorControls({ plannerCatalog: cat }) {
    byId("est-modes-container").innerHTML = (cat.modes || [])
      .map(
        (m) => `<button type="button" class="mode-card" data-testid="est-type" data-mode-id="${esc(m.id)}" aria-pressed="false" data-active="false">
          <span class="mode-card-title">${esc(m.label)}</span>
          <span class="mode-card-meta mono">基础 ${esc(m.baseWeeks)} 周 · ¥${esc(m.baseMinK)}k–${esc(m.baseMaxK)}k</span>
          <span class="mode-card-desc">${esc(m.description)}</span>
        </button>`
      )
      .join("");

    byId("est-addons-container").innerHTML = (cat.addons || [])
      .map(
        (a) => `<button type="button" class="addon-card" data-testid="est-addon" data-addon-id="${esc(a.id)}" aria-pressed="false" data-active="false">
          <span class="addon-left"><span class="addon-check" aria-hidden="true"></span><span class="addon-label">${esc(a.label)}</span></span>
          <span class="addon-cost mono">+${esc(a.addWeeks)}周 / +${esc(a.addMinK)}–${esc(a.addMaxK)}k</span>
        </button>`
      )
      .join("");

    dom.estScaleSelect.innerHTML = (cat.scales || [])
      .map((s) => `<option value="${esc(s.id)}">${esc(s.label + (s.weekDelta > 0 ? `（+${s.weekDelta}周 · ×${s.priceMultiplier}）` : "（标准系数 ×1.0）"))}</option>`)
      .join("");

    dom.estStartWeekSelect.innerHTML = (cat.calendarWeeks || [])
      .filter((w) => w.selectableAsStart)
      .map((w) => `<option value="${esc(w.week)}">${esc(`${w.label} (${w.week})${w.busy ? " · 已约满" : ""}`)}</option>`)
      .join("");

    syncEstimatorControls();
  }

  function syncEstimatorControls() {
    byId("est-modes-container").querySelectorAll("[data-testid='est-type']").forEach((btn) => {
      const on = btn.dataset.modeId === state.plan.modeId;
      btn.setAttribute("aria-pressed", String(on));
      btn.dataset.active = String(on);
    });
    byId("est-addons-container").querySelectorAll("[data-testid='est-addon']").forEach((btn) => {
      const on = state.plan.addonIds.includes(btn.dataset.addonId);
      btn.setAttribute("aria-pressed", String(on));
      btn.dataset.active = String(on);
      const chk = btn.querySelector(".addon-check");
      if (chk) chk.textContent = on ? "✓" : "";
    });
    if (dom.estScaleSelect.value !== state.plan.scaleId) dom.estScaleSelect.value = state.plan.scaleId;
    if (dom.estStartWeekSelect.value !== state.plan.startWeek) dom.estStartWeekSelect.value = state.plan.startWeek;
  }

  function renderCalendarStrip() {
    if (!state.bootstrap) return;
    const weeks = state.bootstrap.plannerCatalog.calendarWeeks || [];
    const ev = state.planEvaluation;
    const startIdx = weeks.findIndex((w) => w.week === state.plan.startWeek);
    const spanLen = ev ? ev.totalWeeks : 2;
    const conflictSet = new Set((ev?.conflict?.busyWeeks || []).map((b) => b.week));

    byId("calendar-strip").innerHTML = weeks
      .map((w, idx) => {
        const inSpan = startIdx >= 0 && idx >= startIdx && idx < startIdx + spanLen;
        const isStart = idx === startIdx;
        const isConflict = inSpan && (w.busy || conflictSet.has(w.week));
        const cls = ["week-cell"];
        if (!w.selectableAsStart) cls.push("is-horizon");
        if (isConflict) cls.push("is-conflict");
        else if (w.busy) cls.push("is-busy");
        else if (isStart) cls.push("is-start");
        else if (inSpan) cls.push("is-in-span");

        const statusLabel = isConflict ? "冲突" : w.busy ? "已约满" : isStart ? "启动周" : inSpan ? "执行中" : w.selectableAsStart ? "空闲" : "延展窗";
        const tip = w.busy ? `${w.label}：${w.busyReason}` : `${w.label}（${statusLabel}）`;
        const code = w.week.replace(/^20\d\d-/, "");
        const inner = `<span class="week-code mono">${esc(code)}</span><span class="week-label">${esc(w.label)}</span><span class="week-state">${esc(statusLabel)}</span>`;
        return w.selectableAsStart
          ? `<button type="button" class="${cls.join(" ")}" role="listitem" data-calendar-week="${esc(w.week)}" aria-pressed="${isStart}" title="${esc(tip)}">${inner}</button>`
          : `<div class="${cls.join(" ")}" role="listitem" title="${esc(tip)}">${inner}</div>`;
      })
      .join("");
  }

  function renderPlanResult(ev) {
    state.planEvaluation = ev;
    byId("est-budget-value").textContent = `¥${ev.budgetMinK}k – ${ev.budgetMaxK}k`;
    byId("est-weeks-value").textContent = `共 ${ev.totalWeeks} 周`;
    byId("est-span-text").textContent = `建议档期：${ev.startWeekLabel} (${ev.startWeek}) 至 ${ev.endWeekLabel}`;
    byId("est-config-tags").innerHTML = [ev.modeLabel, ev.scaleLabel, ...(ev.addonLabels || [])]
      .map((t) => `<span class="tag-chip">${esc(t)}</span>`)
      .join("");

    const hasConflict = Boolean(ev.conflict?.hasConflict);
    const badge = byId("est-status-badge");
    badge.textContent = hasConflict ? "存在档期冲突" : "档期可行";
    badge.className = `status-badge ${hasConflict ? "status-conflict" : "status-ok"}`;

    const conflictBox = byId("est-conflict-box");
    const shiftBtn = byId("est-auto-shift-btn");
    if (hasConflict) {
      conflictBox.hidden = false;
      byId("est-conflict-msg").textContent = ev.conflict.message;
      const sug = findEarliestFreeStartWeek(state.bootstrap.plannerCatalog.calendarWeeks, ev.totalWeeks, ev.startWeek);
      shiftBtn.hidden = !sug;
      if (sug) {
        shiftBtn.dataset.suggestedWeek = sug.week;
        shiftBtn.textContent = `一键顺延至最近空闲档期（${sug.label} · ${sug.week}）`;
      }
    } else {
      conflictBox.hidden = true;
      if (state.contactErrorField === "startWeek") clearContactError();
    }

    dom.estMilestones.innerHTML = (ev.milestones || [])
      .map(
        (ms) => `<li class="milestone-item">
          <div class="row-between"><span class="milestone-phase">${esc(ms.phase)}（${esc(ms.weeks)} 周）</span><span class="muted-xs mono">${esc(ms.weekRangeLabel)}</span></div>
          <p class="milestone-title">${esc(ms.title)}</p>
          <p class="milestone-deliverable">交付产物：${esc(ms.deliverable)}</p>
        </li>`
      )
      .join("");

    renderCalendarStrip();
    renderAttachedContext();
  }

  async function refreshPlan() {
    byId("plan-sync-indicator").hidden = false;
    dom.estResult.classList.add("is-updating");
    dom.estResult.setAttribute("aria-busy", "true");
    try {
      const res = await planChannel.run((signal) => API.evaluatePlan(clonePlan(state.plan), { signal }));
      if (!res.stale) renderPlanResult(res.data);
    } finally {
      byId("plan-sync-indicator").hidden = true;
      dom.estResult.classList.remove("is-updating");
      dom.estResult.removeAttribute("aria-busy");
    }
  }

  function shiftToSuggestedFreeWeek(weekCode) {
    const target = state.bootstrap?.plannerCatalog.calendarWeeks.find((w) => w.week === weekCode);
    if (!target) return;
    commitWorkbenchChange(() => { state.plan.startWeek = weekCode; });
    if (state.timers.shift) clearTimeout(state.timers.shift);
    const toast = byId("est-shift-toast");
    toast.hidden = false;
    toast.textContent = `已顺延至 ${target.label}（${target.week}）启动，已避开忙碌档期。`;
    state.timers.shift = setTimeout(() => { toast.hidden = true; }, 4500);
    showToast(`已调整启动周至 ${target.label}`);
  }

  /* 合作咨询单联动、实时消错、防连点与回执复制 */
  function renderAttachedContext() {
    const ev = state.planEvaluation;
    const titles = state.comparedIds.map((id) => state.projectLookup[id]?.title || id).filter(Boolean);
    const parts = [
      `<div><strong>参考对比项目：</strong>${titles.length ? esc(titles.join(" / ")) : "未勾选（可在上方项目区随时勾选）"}</div>`
    ];

    if (ev) {
      parts.push(`<div><strong>意向排期方案：</strong>${esc(`${ev.modeLabel} · ${ev.scaleLabel} · ${ev.startWeekLabel}起共 ${ev.totalWeeks} 周（¥${ev.budgetMinK}k–${ev.budgetMaxK}k）`)}</div>`);
      const hasConflict = Boolean(ev.conflict?.hasConflict);
      const statusEl = byId("attached-plan-status");
      statusEl.textContent = hasConflict ? "档期冲突" : "档期可行";
      statusEl.className = `status-badge ${hasConflict ? "status-conflict" : "status-ok"}`;

      const fixBox = byId("attached-conflict-fix");
      fixBox.hidden = !hasConflict;
      if (hasConflict) {
        const sug = findEarliestFreeStartWeek(state.bootstrap.plannerCatalog.calendarWeeks, ev.totalWeeks, ev.startWeek);
        byId("attached-conflict-text").textContent = "当前所选启动周存在档期冲突，提交前需调整至空闲周次。";
        const btn = byId("contact-auto-shift-btn");
        btn.hidden = !sug;
        if (sug) {
          btn.dataset.suggestedWeek = sug.week;
          btn.textContent = `一键调整至 ${sug.label} (${sug.week})`;
        }
      }
    }
    byId("attached-context-body").innerHTML = parts.join("");
  }

  function updateCharCounter() {
    const len = dom.contactMessage.value.trim().length;
    const el = byId("contact-char-counter");
    el.textContent = `${len} / 500 字`;
    el.classList.toggle("is-invalid", len > 500 || (len > 0 && len < 10));
  }

  function showContactError(msg, field) {
    state.contactErrorField = field || null;
    dom.contactError.textContent = msg;
    dom.contactError.hidden = false;
    const fields = { name: dom.contactName, email: dom.contactEmail, message: dom.contactMessage };
    Object.entries(fields).forEach(([k, input]) => {
      if (k === field) input.setAttribute("aria-invalid", "true");
      else input.removeAttribute("aria-invalid");
    });
  }

  function clearContactError() {
    state.contactErrorField = null;
    dom.contactError.textContent = "";
    dom.contactError.hidden = true;
    [dom.contactName, dom.contactEmail, dom.contactMessage].forEach((el) => el.removeAttribute("aria-invalid"));
  }

  function validateFieldLive(field) {
    const validators = {
      name: () => { const v = dom.contactName.value.trim(); return v.length >= 1 && v.length <= 60; },
      email: () => EMAIL_RE.test(dom.contactEmail.value.trim()),
      message: () => { const v = dom.contactMessage.value.trim(); return v.length >= 10 && v.length <= 500; }
    };
    const inputs = { name: dom.contactName, email: dom.contactEmail, message: dom.contactMessage };
    if (validators[field]?.()) {
      inputs[field].removeAttribute("aria-invalid");
      if (state.contactErrorField === field || state.contactErrorField === "service") clearContactError();
    }
  }

  async function applyWorkbenchToContact() {
    await ensureComparedLoaded();
    dom.contactMessage.value = mergeSummaryIntoMessage(dom.contactMessage.value);
    updateCharCounter();
    validateFieldLive("message");
    savePersisted();

    if (state.modalOpen) closeCompareModal();
    if (dom.workbenchView.hidden) navigateToRoute("#/");
    dom.contactSection.scrollIntoView({ behavior: "smooth", block: "start" });
    showToast("已带入对比项目与排期测算（原有留言已保留）");
    setTimeout(() => {
      (dom.contactName.value.trim() ? dom.contactMessage : dom.contactName).focus({ preventScroll: true });
    }, 100);
  }

  async function handleContactSubmit(e) {
    e.preventDefault();
    if (state.isSubmitting) return;

    const name = dom.contactName.value.trim();
    const email = dom.contactEmail.value.trim();
    const message = dom.contactMessage.value.trim();
    if (!name || name.length > 60) {
      showContactError("请填写有效的姓名或团队称呼（1～60 字）。", "name");
      dom.contactName.focus();
      return;
    }
    if (!EMAIL_RE.test(email)) {
      showContactError("请填写格式正确的回复邮箱地址。", "email");
      dom.contactEmail.focus();
      return;
    }
    if (message.length < 10 || message.length > 500) {
      showContactError(`合作留言需在 10～500 字之间（当前 ${message.length} 字）。`, "message");
      dom.contactMessage.focus();
      return;
    }

    state.isSubmitting = true;
    dom.contactSubmit.disabled = true;
    dom.contactSubmit.setAttribute("aria-busy", "true");
    dom.contactSubmit.textContent = "正在提交咨询单…";
    byId("contact-submit-hint").textContent = "正在通过本地网关核验并签收回执…";

    let shouldRetry = false;
    try {
      const res = await API.submitInquiry({
        name, email, message,
        comparedProjectIds: [...state.comparedIds],
        planSnapshot: clonePlan(state.plan)
      });
      clearContactError();
      state.lastReceipt = res;
      byId("receipt-id-text").textContent = res.inquiryId;
      byId("receipt-meta-text").textContent = `签收时间：${res.receivedAt} · 演示收件箱：${res.recipientEmail}`;
      byId("receipt-summary-text").textContent = res.formattedSummary;
      byId("copy-feedback").textContent = "";
      dom.contactReceipt.hidden = false;
      byId("contact-submit-hint").textContent = "回执已生成，可随时一键复制留底。";
      showToast(`咨询单已签收：${res.inquiryId}`);
    } catch (err) {
      const msg = err?.message || "提交失败，请稍后重试。";
      if (err?.code === "SERVICE_BUSY" || err?.retryable) {
        shouldRetry = true;
        showContactError(msg, "service");
        byId("contact-submit-hint").textContent = "您填写的表单内容已完整保留，可直接重新提交。";
      } else if (err?.code === "SCHEDULE_CONFLICT") {
        showContactError(msg, "startWeek");
        byId("contact-submit-hint").textContent = "请先点击左侧按钮顺延档期后再提交。";
      } else {
        showContactError(msg, err?.field || null);
        byId("contact-submit-hint").textContent = "请修正标红项后重新提交。";
      }
    } finally {
      state.isSubmitting = false;
      dom.contactSubmit.disabled = false;
      dom.contactSubmit.removeAttribute("aria-busy");
      dom.contactSubmit.textContent = shouldRetry ? "重新提交咨询单" : "提交合作咨询单";
    }
  }

  function handleCopyReceipt() {
    const summary = state.lastReceipt?.formattedSummary;
    if (!summary) return;
    dom.contactCopy.textContent = "已复制回执摘要";
    dom.contactCopy.dataset.copied = "true";
    byId("copy-feedback").textContent = `回执摘要已复制到剪贴板（${state.lastReceipt.inquiryId}）。`;
    copyToClipboard(summary);
    if (state.timers.copy) clearTimeout(state.timers.copy);
    state.timers.copy = setTimeout(() => {
      dom.contactCopy.textContent = "复制回执摘要";
      delete dom.contactCopy.dataset.copied;
    }, 2400);
  }

  /* 详情视图（长文目录高亮、阅读进度、项目详情）与 Hash 路由 */
  function parseRouteHash(rawHash) {
    const h = String(rawHash || "").replace(/^#/, "");
    const art = /^\/?article\/([a-zA-Z0-9_-]+)$/.exec(h);
    if (art) return { view: "article", id: art[1], key: `article:${art[1]}` };
    const proj = /^\/?project\/([a-zA-Z0-9_-]+)$/.exec(h);
    if (proj) return { view: "project", id: proj[1], key: `project:${proj[1]}` };
    return { view: "list", id: null, key: "list" };
  }

  function navigateToRoute(targetHash, originSelector) {
    const parsed = parseRouteHash(targetHash);
    if (parsed.view !== "list" && !dom.workbenchView.hidden) {
      state.listScrollY = window.scrollY || 0;
      if (originSelector) state.listOriginSelector = originSelector;
    }
    const normalized = targetHash || "#/";
    if (window.location.hash !== normalized) window.location.hash = normalized;
    applyRoute(parsed);
  }

  function restoreListView() {
    detailChannel.abort();
    state.activeDetail = null;
    dom.detailView.hidden = true;
    byId("reading-progress-track").hidden = true;
    dom.workbenchView.hidden = false;

    const targetY = state.listScrollY || 0;
    const focusOrigin = () => {
      if (!state.listOriginSelector) return;
      document.querySelector(state.listOriginSelector)?.focus?.({ preventScroll: true });
    };
    window.scrollTo(0, targetY);
    focusOrigin();
    requestAnimationFrame(() => {
      if (!dom.workbenchView.hidden) {
        window.scrollTo(0, targetY);
        focusOrigin();
      }
    });
  }

  function renderDetailProjectActions(item) {
    const isFav = state.favoriteIds.includes(item.id);
    const isCmp = state.comparedIds.includes(item.id);
    byId("detail-project-actions").innerHTML =
      `<button type="button" class="chip-action-btn" data-testid="favorite-btn" data-project-id="${esc(item.id)}" aria-pressed="${isFav}" data-favorited="${isFav}">${isFav ? "★ 已收藏" : "☆ 收藏此方案"}</button>` +
      `<button type="button" class="chip-action-btn" data-testid="compare-toggle" data-project-id="${esc(item.id)}" aria-pressed="${isCmp}" data-compared="${isCmp}">${isCmp ? "✓ 已加入对比" : "+ 加入横向对比"}</button>`;
  }

  function renderArticleDetail(item) {
    state.activeDetail = { type: "article", item };
    byId("detail-layout").classList.remove("no-toc");
    byId("detail-toc-col").hidden = false;
    byId("detail-project-actions").hidden = true;
    byId("article-pager").hidden = false;
    byId("reading-progress-track").hidden = false;

    byId("detail-meta-row").innerHTML = `<span class="category-badge">${esc(item.category)}</span><span class="mono">${esc(item.date)}</span><span>约 ${esc(item.readingMinutes)} 分钟阅读</span>`;
    dom.detailTitle.textContent = item.title;
    byId("detail-summary").textContent = item.summary;
    byId("detail-tags").innerHTML = (item.tags || []).map((t) => `<span class="tag-chip">${esc(t)}</span>`).join("");

    dom.detailBody.innerHTML = item.bodyHtml || "";
    dom.detailBody.querySelectorAll("table").forEach((tbl) => {
      if (tbl.parentElement?.classList.contains("prose-table-wrap")) return;
      const wrap = document.createElement("div");
      wrap.className = "prose-table-wrap";
      tbl.parentNode.insertBefore(wrap, tbl);
      wrap.appendChild(tbl);
    });

    dom.articleToc.innerHTML = (item.toc || [])
      .map((entry, idx) => `<button type="button" class="toc-link${idx === 0 ? " is-active" : ""}" data-toc-target="${esc(entry.id)}"${idx === 0 ? ' aria-current="location"' : ""}>${esc(entry.title)}</button>`)
      .join("");

    if (item.prevArticle) {
      dom.articlePrev.dataset.articleId = item.prevArticle.id;
      byId("article-prev-title").textContent = item.prevArticle.title;
    }
    if (item.nextArticle) {
      dom.articleNext.dataset.articleId = item.nextArticle.id;
      byId("article-next-title").textContent = item.nextArticle.title;
    }
    updateReadingProgressAndToc();
  }

  function renderProjectDetail(item) {
    state.activeDetail = { type: "project", item };
    state.projectLookup[item.id] = item;
    byId("detail-layout").classList.add("no-toc");
    byId("detail-toc-col").hidden = true;
    byId("article-pager").hidden = true;
    byId("reading-progress-track").hidden = true;
    byId("detail-project-actions").hidden = false;

    byId("detail-meta-row").innerHTML = `<span class="category-badge">${esc(item.categoryLabel)}</span><span class="mono">${esc(item.date)}</span><span>${esc(item.durationHint)}</span><span class="mono">工程复杂度 ${esc(item.depthScore)} / 100</span>`;
    dom.detailTitle.textContent = item.title;
    byId("detail-summary").textContent = item.summary;
    byId("detail-tags").innerHTML = (item.tags || []).map((t) => `<span class="tag-chip">${esc(t)}</span>`).join("");
    renderDetailProjectActions(item);

    const metricsHtml = (item.metricList || [])
      .map((m) => `<div class="mini-metric"><div class="mini-metric-head"><span>${esc(m.axis)}</span><span class="mono" style="font-weight:600">${esc(m.score)}</span></div><div class="mini-bar-track"><div class="mini-bar-fill" style="width:${m.score}%"></div></div></div>`)
      .join("");

    dom.detailBody.innerHTML =
      `<div class="project-detail-box"><h3>量化能力指标</h3><div class="card-metrics-mini" style="margin-bottom:0;background:var(--bg-surface)">${metricsHtml}</div></div>` +
      `<h2>适用业务场景</h2><p>${esc(item.scenario)}</p>` +
      `<h2>工程拆解与实施说明</h2>${(item.detailParagraphs || []).map((p) => `<p>${esc(p)}</p>`).join("")}` +
      `<h2>核心交付清单</h2><ul>${(item.deliverables || []).map((d) => `<li>${esc(d)}</li>`).join("")}</ul>` +
      `<blockquote><strong>架构要点：</strong>${esc(item.architectureNotes)}</blockquote>`;
  }

  async function openDetail(type, id) {
    clearToast();
    dom.workbenchView.hidden = true;
    dom.detailView.hidden = false;
    byId("detail-sync-indicator").hidden = false;
    dom.detailBody.classList.add("is-updating");
    window.scrollTo(0, 0);
    try {
      const res = await detailChannel.run((signal) => API.getDetail({ type, id }, { signal }));
      if (res.stale) return;
      if (res.data.type === "article") renderArticleDetail(res.data.item);
      else renderProjectDetail(res.data.item);
    } catch (err) {
      byId("detail-toc-col").hidden = true;
      byId("article-pager").hidden = true;
      byId("reading-progress-track").hidden = true;
      dom.detailTitle.textContent = "内容未找到";
      byId("detail-summary").textContent = "";
      byId("detail-meta-row").innerHTML = "";
      byId("detail-tags").innerHTML = "";
      dom.detailBody.innerHTML = `<p>${esc(err?.message || "找不到请求的内容，可能链接已失效。")}</p>`;
    } finally {
      byId("detail-sync-indicator").hidden = true;
      dom.detailBody.classList.remove("is-updating");
    }
  }

  function applyRoute(parsed) {
    if (parsed.key === state.activeRouteKey) return;
    state.activeRouteKey = parsed.key;
    if (parsed.view === "list") restoreListView();
    else openDetail(parsed.view, parsed.id);
  }

  function updateReadingProgressAndToc() {
    if (state.activeDetail?.type !== "article" || dom.detailView.hidden) return;
    const maxScroll = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
    const pct = Math.min(100, Math.max(0, Math.round(((window.scrollY || 0) / maxScroll) * 100)));
    byId("reading-progress-fill").style.width = `${pct}%`;
    byId("toc-progress-label").textContent = `${pct}%`;

    const headings = dom.detailBody.querySelectorAll("h2[id], h3[id]");
    if (!headings.length) return;
    const threshold = Math.min(340, Math.round(window.innerHeight * 0.38));
    let activeId = headings[0].id;
    headings.forEach((h) => { if (h.getBoundingClientRect().top <= threshold) activeId = h.id; });
    dom.articleToc.querySelectorAll(".toc-link").forEach((link) => {
      const match = link.dataset.tocTarget === activeId;
      link.classList.toggle("is-active", match);
      if (match) link.setAttribute("aria-current", "location");
      else link.removeAttribute("aria-current");
    });
  }

  /* 事件绑定 */
  function wireEvents() {
    byId("brand-home-link").addEventListener("click", (e) => {
      e.preventDefault();
      if (!dom.detailView.hidden) navigateToRoute("#/");
      else window.scrollTo({ top: 0, behavior: "smooth" });
    });

    document.addEventListener("click", (e) => {
      const t = e.target;
      const navBtn = t.closest("[data-nav-target]");
      if (navBtn) {
        if (!dom.detailView.hidden) navigateToRoute("#/");
        byId(navBtn.dataset.navTarget)?.scrollIntoView({ behavior: "smooth", block: "start" });
        return;
      }
      const favBtn = t.closest("[data-testid='favorite-btn']");
      if (favBtn) {
        const id = favBtn.dataset.projectId;
        const idx = state.favoriteIds.indexOf(id);
        if (idx === -1) state.favoriteIds.push(id);
        else state.favoriteIds.splice(idx, 1);
        savePersisted();
        syncFavoriteIndicators();
        if (state.filter.favoritesOnly) refreshCatalog();
        return;
      }
      const cmpBtn = t.closest("[data-testid='compare-toggle']");
      if (cmpBtn) {
        const id = cmpBtn.dataset.projectId;
        if (!state.comparedIds.includes(id) && state.comparedIds.length >= MAX_COMPARE) {
          showToast(`对比篮最多同时对比 ${MAX_COMPARE} 份方案，请先移除一项再添加`);
          return;
        }
        commitWorkbenchChange(() => {
          const i = state.comparedIds.indexOf(id);
          if (i === -1) state.comparedIds.push(id);
          else state.comparedIds.splice(i, 1);
        });
        return;
      }
      const remCmp = t.closest("[data-remove-compare]");
      if (remCmp) {
        const remId = remCmp.dataset.removeCompare;
        commitWorkbenchChange(() => { state.comparedIds = state.comparedIds.filter((id) => id !== remId); });
        if (state.modalOpen && !state.comparedIds.length) closeCompareModal();
        return;
      }
      const openProj = t.closest("[data-testid='project-open'], [data-open-project]");
      if (openProj) {
        const pid = openProj.dataset.projectId || openProj.dataset.openProject;
        navigateToRoute(`#/project/${pid}`, `[data-testid='project-card'][data-id='${pid}'] [data-testid='project-open']`);
        return;
      }
      const openArt = t.closest("[data-testid='article-open'], [data-open-article]");
      if (openArt) {
        const aid = openArt.dataset.articleId || openArt.dataset.openArticle;
        navigateToRoute(`#/article/${aid}`, `[data-testid='article-card'][data-id='${aid}'] [data-testid='article-open']`);
        return;
      }
      const suggestBtn = t.closest("[data-suggest-query]");
      if (suggestBtn) {
        state.filter = { ...state.filter, query: suggestBtn.dataset.suggestQuery || "", category: "all", favoritesOnly: false };
        dom.searchInput.value = state.filter.query;
        dom.searchClearBtn.hidden = !state.filter.query;
        syncCategoryButtons();
        syncFavoriteFilterBtn();
        savePersisted();
        refreshCatalog();
        return;
      }
      const catBtn = t.closest("[data-testid='category-option']");
      if (catBtn && catBtn.dataset.category !== state.filter.category) {
        state.filter.category = catBtn.dataset.category;
        syncCategoryButtons();
        savePersisted();
        refreshCatalog();
        return;
      }
      const modeBtn = t.closest("[data-testid='est-type']");
      if (modeBtn) {
        commitWorkbenchChange(() => { state.plan.modeId = modeBtn.dataset.modeId; });
        return;
      }
      const addonBtn = t.closest("[data-testid='est-addon']");
      if (addonBtn) {
        const aid = addonBtn.dataset.addonId;
        commitWorkbenchChange(() => {
          const i = state.plan.addonIds.indexOf(aid);
          if (i === -1) state.plan.addonIds.push(aid);
          else state.plan.addonIds.splice(i, 1);
        });
        return;
      }
      const calBtn = t.closest("[data-calendar-week]");
      if (calBtn) {
        commitWorkbenchChange(() => { state.plan.startWeek = calBtn.dataset.calendarWeek; });
        return;
      }
      const tocBtn = t.closest("[data-toc-target]");
      if (tocBtn) {
        byId(tocBtn.dataset.tocTarget)?.scrollIntoView({ behavior: "smooth", block: "start" });
        dom.articleToc.querySelectorAll(".toc-link").forEach((link) => {
          const cur = link === tocBtn;
          link.classList.toggle("is-active", cur);
          if (cur) link.setAttribute("aria-current", "location");
          else link.removeAttribute("aria-current");
        });
      }
    });

    dom.themeToggle.addEventListener("click", () => applyTheme(state.theme === "dark" ? "light" : "dark", true));
    dom.undoBtn.addEventListener("click", undoWorkbench);
    dom.redoBtn.addEventListener("click", redoWorkbench);

    const onSearchChange = () => {
      state.filter.query = dom.searchInput.value;
      dom.searchClearBtn.hidden = !state.filter.query;
      savePersisted();
      refreshCatalog();
    };
    dom.searchInput.addEventListener("compositionstart", () => { state.isComposingSearch = true; });
    dom.searchInput.addEventListener("compositionend", () => { state.isComposingSearch = false; onSearchChange(); });
    dom.searchInput.addEventListener("input", () => { if (!state.isComposingSearch) onSearchChange(); });
    dom.searchClearBtn.addEventListener("click", () => { dom.searchInput.value = ""; onSearchChange(); dom.searchInput.focus(); });

    dom.favoriteFilter.addEventListener("click", () => {
      state.filter.favoritesOnly = !state.filter.favoritesOnly;
      syncFavoriteFilterBtn();
      savePersisted();
      refreshCatalog();
    });
    dom.sortControl.addEventListener("change", () => {
      state.filter.sortBy = dom.sortControl.value;
      savePersisted();
      refreshCatalog();
    });
    byId("empty-reset-btn").addEventListener("click", () => {
      state.filter = { ...state.filter, query: "", category: "all", favoritesOnly: false };
      dom.searchInput.value = "";
      dom.searchClearBtn.hidden = true;
      syncCategoryButtons();
      syncFavoriteFilterBtn();
      savePersisted();
      refreshCatalog();
    });
    byId("empty-clear-fav-btn").addEventListener("click", () => {
      state.filter.favoritesOnly = false;
      syncFavoriteFilterBtn();
      savePersisted();
      refreshCatalog();
    });

    const clearBasket = () => {
      if (!state.comparedIds.length) return;
      commitWorkbenchChange(() => { state.comparedIds = []; });
      if (state.modalOpen) closeCompareModal();
    };
    dom.compareOpen.addEventListener("click", () => openCompareModal(dom.compareOpen));
    dom.compareClear.addEventListener("click", clearBasket);
    byId("compare-modal-clear-btn").addEventListener("click", clearBasket);
    dom.compareClose.addEventListener("click", closeCompareModal);
    byId("compare-apply-btn").addEventListener("click", applyWorkbenchToContact);
    dom.compareBackdrop.addEventListener("click", (e) => { if (e.target === dom.compareBackdrop) closeCompareModal(); });

    dom.estScaleSelect.addEventListener("change", () => commitWorkbenchChange(() => { state.plan.scaleId = dom.estScaleSelect.value; }));
    dom.estStartWeekSelect.addEventListener("change", () => commitWorkbenchChange(() => { state.plan.startWeek = dom.estStartWeekSelect.value; }));
    byId("est-auto-shift-btn").addEventListener("click", (e) => shiftToSuggestedFreeWeek(e.currentTarget.dataset.suggestedWeek));
    byId("contact-auto-shift-btn").addEventListener("click", (e) => shiftToSuggestedFreeWeek(e.currentTarget.dataset.suggestedWeek));
    dom.estResetBtn.addEventListener("click", () => {
      if (!state.bootstrap) return;
      commitWorkbenchChange(() => { state.plan = clonePlan(state.bootstrap.defaultPlan); });
      byId("est-shift-toast").hidden = true;
      showToast("已重置为默认测算配置");
    });
    dom.estApplyBtn.addEventListener("click", applyWorkbenchToContact);

    dom.detailBack.addEventListener("click", () => navigateToRoute("#/"));
    dom.articlePrev.addEventListener("click", () => { if (dom.articlePrev.dataset.articleId) navigateToRoute(`#/article/${dom.articlePrev.dataset.articleId}`); });
    dom.articleNext.addEventListener("click", () => { if (dom.articleNext.dataset.articleId) navigateToRoute(`#/article/${dom.articleNext.dataset.articleId}`); });

    dom.contactName.addEventListener("input", () => { validateFieldLive("name"); savePersisted(); });
    dom.contactEmail.addEventListener("input", () => { validateFieldLive("email"); savePersisted(); });
    dom.contactMessage.addEventListener("input", () => { updateCharCounter(); validateFieldLive("message"); savePersisted(); });
    byId("contact-form").addEventListener("submit", handleContactSubmit);
    dom.contactCopy.addEventListener("click", handleCopyReceipt);

    document.addEventListener("keydown", (e) => {
      if (state.modalOpen) { handleModalFocusTrap(e); return; }
      if (isEditableTarget(e.target)) return;
      if ((e.ctrlKey || e.metaKey) && !e.altKey) {
        const k = (e.key || "").toLowerCase();
        if (k === "z") { e.preventDefault(); e.shiftKey ? redoWorkbench() : undoWorkbench(); }
        else if (k === "y") { e.preventDefault(); redoWorkbench(); }
      }
    });

    window.addEventListener("hashchange", () => applyRoute(parseRouteHash(window.location.hash)));
    window.addEventListener("scroll", () => {
      if (state.activeDetail?.type !== "article" || dom.detailView.hidden || state.scrollRafPending) return;
      state.scrollRafPending = true;
      requestAnimationFrame(() => { state.scrollRafPending = false; updateReadingProgressAndToc(); });
    }, { passive: true });
  }

  /* 恢复持久化状态并启动首屏引导 */
  function restoreValidatedState(boot, saved) {
    state.plan = clonePlan(boot.defaultPlan);
    if (!saved) return;
    if (saved.theme === "dark" || saved.theme === "light") applyTheme(saved.theme, false);
    if (Array.isArray(saved.favoriteIds)) state.favoriteIds = saved.favoriteIds.filter((x) => typeof x === "string");
    if (Array.isArray(saved.comparedIds)) state.comparedIds = saved.comparedIds.filter((x) => typeof x === "string").slice(0, MAX_COMPARE);

    if (saved.filter && typeof saved.filter === "object") {
      if (typeof saved.filter.query === "string") state.filter.query = saved.filter.query;
      if ((boot.categories || []).some((c) => c.id === saved.filter.category)) state.filter.category = saved.filter.category;
      if ((boot.sortOptions || []).some((s) => s.id === saved.filter.sortBy)) state.filter.sortBy = saved.filter.sortBy;
      state.filter.favoritesOnly = Boolean(saved.filter.favoritesOnly);
    }

    if (saved.plan && typeof saved.plan === "object") {
      const cat = boot.plannerCatalog;
      if (cat.modes.some((m) => m.id === saved.plan.modeId)) state.plan.modeId = saved.plan.modeId;
      if (Array.isArray(saved.plan.addonIds)) {
        const validAddons = new Set(cat.addons.map((a) => a.id));
        state.plan.addonIds = saved.plan.addonIds.filter((id) => validAddons.has(id));
      }
      if (cat.scales.some((s) => s.id === saved.plan.scaleId)) state.plan.scaleId = saved.plan.scaleId;
      if (cat.calendarWeeks.some((w) => w.selectableAsStart && w.week === saved.plan.startWeek)) state.plan.startWeek = saved.plan.startWeek;
    }

    if (saved.contactDraft && typeof saved.contactDraft === "object") {
      if (typeof saved.contactDraft.name === "string") dom.contactName.value = saved.contactDraft.name;
      if (typeof saved.contactDraft.email === "string") dom.contactEmail.value = saved.contactDraft.email;
      if (typeof saved.contactDraft.message === "string") dom.contactMessage.value = saved.contactDraft.message;
      updateCharCounter();
    }
  }

  async function init() {
    if ("scrollRestoration" in history) {
      try { history.scrollRestoration = "manual"; } catch (_e) {}
    }
    applyTheme(state.theme, false);
    updateHistoryButtons();
    wireEvents();

    if (!API) {
      byId("catalog-stats").textContent = "未能加载本地模拟后端 mock_backend.js。";
      return;
    }

    try {
      const boot = await API.getBootstrap();
      state.bootstrap = boot;
      restoreValidatedState(boot, loadPersisted());
      renderHeroAndMeta(boot);
      renderCatalogControls(boot);
      renderEstimatorControls(boot);

      const initialRoute = parseRouteHash(window.location.hash);
      state.activeRouteKey = initialRoute.key;
      const tasks = [refreshCatalog(), refreshPlan()];
      if (initialRoute.view !== "list") tasks.push(openDetail(initialRoute.view, initialRoute.id));
      await Promise.all(tasks);
    } catch (err) {
      byId("catalog-stats").textContent = `初始化工作台失败：${err?.message || "未知错误"}`;
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();

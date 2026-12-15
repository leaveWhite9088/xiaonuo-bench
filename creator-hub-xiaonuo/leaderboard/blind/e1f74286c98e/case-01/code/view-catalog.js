/* view-catalog.js — 选型对比区：检索/筛选/排序工具条、项目与手记列表、对比篮悬浮条与横向对比弹层 */
(function (LC) {
  'use strict';
  const { $, $$, esc, icon, clamp, debounce, keepFocus, paint, trapFocus, Toast, syncOverflow, flash } = LC.core;
  const store = LC.store;
  const state = store.state;

  const el = {};
  let modalOpen = false;
  let releaseTrap = null;

  /* ---------- 工具条 ---------- */
  function renderToolbar() {
    const { categories, sortOptions } = store.rt.boot;
    el.categories.innerHTML = categories.map((c) =>
      `<button type="button" class="chip" data-testid="category-option" data-category="${esc(c.id)}" data-action="category" aria-pressed="${c.id === state.category}">${esc(c.label)}</button>`
    ).join('');
    el.sort.innerHTML = sortOptions.map((o) => `<option value="${esc(o.id)}">${esc(o.label)}</option>`).join('');
    syncFilters();
  }

  function syncFilters() {
    $$('[data-testid="category-option"]', el.categories).forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.category === state.category)));
    el.sort.value = state.sortBy;
    const n = state.favorites.length;
    el.favOnly.setAttribute('aria-pressed', String(state.favoritesOnly));
    el.favOnly.classList.toggle('is-on', state.favoritesOnly);
    el.favOnly.innerHTML = icon('star') + '只看已收藏' + (n ? `<span class="chip__count">${n}</span>` : '');
  }

  function setLoading(on) {
    el.results.classList.toggle('is-loading', on);
    el.results.setAttribute('aria-busy', String(on));
    $('#search-box').classList.toggle('is-busy', on);
    renderCount();
  }

  function renderCount() {
    if (!store.rt.catalog) return;
    const { projects, articles } = store.rt.catalog;
    el.count.textContent = el.results.classList.contains('is-loading')
      ? '正在更新…'
      : `${projects.length} 个项目 · ${articles.length} 篇手记`;
    $('#count-projects').textContent = projects.length;
    $('#count-articles').textContent = articles.length;
  }

  function syncSearch() {
    el.clear.hidden = !el.search.value;
  }

  /* 命中词高亮：按空格分词，逐个在原文中定位（大小写不敏感） */
  function hl(text) {
    const s = String(text == null ? '' : text);
    const low = s.toLowerCase();
    const tokens = state.query.trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (!tokens.length || low.length !== s.length) return esc(s);
    let out = '';
    let i = 0;
    for (;;) {
      let hit = -1;
      let len = 0;
      for (const t of tokens) {
        const at = low.indexOf(t, i);
        if (at !== -1 && (hit === -1 || at < hit)) { hit = at; len = t.length; }
      }
      if (hit < 0) { out += esc(s.slice(i)); break; }
      out += esc(s.slice(i, hit)) + '<mark>' + esc(s.slice(hit, hit + len)) + '</mark>';
      i = hit + len;
    }
    return out;
  }

  /* ---------- 列表 ---------- */
  function projectCard(p) {
    const fav = state.favorites.includes(p.id);
    const cmp = state.compare.includes(p.id);
    const title = esc(p.title);
    const list = p.metricList || [];
    const top = list.length ? list.reduce((best, m) => (m.score > best.score ? m : best)) : null;
    return `
      <article class="pcard" data-testid="project-card" data-id="${esc(p.id)}" data-action="open" data-href="#/project/${esc(p.id)}">
        <div class="pcard__top">
          <span class="tag">${esc(p.categoryLabel)}</span>
          <span class="pcard__date">${esc(p.date)}</span>
          <div class="pcard__acts">
            <button type="button" class="tbtn tbtn--icon tbtn--star${fav ? ' is-on' : ''}" data-testid="favorite-btn" data-action="fav" data-id="${esc(p.id)}"
                    aria-pressed="${fav}" aria-label="${fav ? '取消收藏' : '收藏'}：${title}" title="${fav ? '取消收藏' : '收藏'}">${icon('star')}</button>
            <button type="button" class="cmpbtn${cmp ? ' is-on' : ''}" data-testid="compare-toggle" data-action="compare" data-id="${esc(p.id)}"
                    aria-pressed="${cmp}" aria-label="${cmp ? '移出对比' : '加入对比'}：${title}" title="${cmp ? '移出对比' : '加入对比'}">${icon('compare')}<span>${cmp ? '已加入' : '对比'}</span></button>
          </div>
        </div>
        <h4 class="pcard__title"><a href="#/project/${esc(p.id)}" data-testid="project-open">${hl(p.title)}</a></h4>
        <p class="pcard__sum">${hl(p.summary)}</p>
        ${top ? `<p class="pcard__edge">${icon('spark')}最突出 <b>${esc(top.axis)}</b><span class="pcard__score">${top.score}</span></p>` : ''}
        <ul class="tags">${p.tags.map((t) => `<li>${hl(t)}</li>`).join('')}</ul>
        <p class="pcard__meta"><span>工程复杂度 <b>${p.depthScore}</b></span><span>${esc(p.durationHint)}</span></p>
      </article>`;
  }

  function articleCard(a, i) {
    return `
      <article class="acard" data-testid="article-card" data-id="${esc(a.id)}" data-action="open" data-href="#/article/${esc(a.id)}">
        <span class="acard__no" aria-hidden="true">${String(i + 1).padStart(2, '0')}</span>
        <div class="acard__main">
          <p class="acard__meta"><span class="tag">${esc(a.category)}</span><span>${esc(a.date)}</span><span>${icon('clock')}约 ${a.readingMinutes} 分钟</span><span>${a.tocCount} 节</span></p>
          <h4 class="acard__title"><a href="#/article/${esc(a.id)}" data-testid="article-open">${hl(a.title)}</a></h4>
          <p class="acard__sum">${hl(a.summary)}</p>
          <ul class="tags">${a.tags.map((t) => `<li>${hl(t)}</li>`).join('')}</ul>
        </div>
        <span class="acard__go" aria-hidden="true">${icon('right')}</span>
      </article>`;
  }

  function renderSkeleton() {
    el.projects.innerHTML = Array.from({ length: 4 }, () =>
      '<div class="pcard pcard--sk"><span class="sk sk--chip"></span><span class="sk sk--title"></span><span class="sk sk--line"></span><span class="sk sk--line"></span><span class="sk sk--line"></span></div>'
    ).join('');
    el.articles.innerHTML = Array.from({ length: 4 }, () =>
      '<div class="acard acard--sk"><span class="sk sk--num"></span><div class="acard__main"><span class="sk sk--chip"></span><span class="sk sk--title"></span><span class="sk sk--line"></span><span class="sk sk--line"></span></div></div>'
    ).join('');
  }

  function renderLists() {
    const { projects, articles } = store.rt.catalog;
    keepFocus(() => {
      el.projects.innerHTML = projects.map(projectCard).join('');
      el.articles.innerHTML = articles.map(articleCard).join('');
    });
    renderCount();
    renderEmpty();
    renderBar(); // 刷新后恢复的对比篮没有变更事件可借力，且要等目录到了才有标题可显示
  }

  /** 收藏 / 对比状态变化时原地同步卡片，不重建列表，避免闪动与焦点丢失 */
  function syncSelection() {
    $$('[data-testid="project-card"]', el.projects).forEach((card) => {
      const id = card.dataset.id;
      const fav = state.favorites.includes(id);
      const cmp = state.compare.includes(id);
      const star = $('[data-testid="favorite-btn"]', card);
      star.setAttribute('aria-pressed', String(fav));
      star.classList.toggle('is-on', fav);
      const cmpBtn = $('[data-testid="compare-toggle"]', card);
      cmpBtn.setAttribute('aria-pressed', String(cmp));
      cmpBtn.classList.toggle('is-on', cmp);
      $('span', cmpBtn).textContent = cmp ? '已加入' : '对比';
    });
    syncFilters();
    renderBar();
    if (modalOpen) { if (state.compare.length) renderPanel(); else closePanel(); }
  }

  function renderEmpty() {
    const { projects, articles } = store.rt.catalog;
    const q = state.query.trim();
    const all = store.rt.boot.categories[0].id;
    el.projectsEmpty.hidden = projects.length > 0;
    el.articlesEmpty.hidden = articles.length > 0;
    el.empty.hidden = projects.length > 0 || articles.length > 0;
    if (!el.empty.hidden) {
      const recover = [];
      if (q) recover.push(`<button type="button" class="btn btn--primary" data-action="clear-search">${icon('close')}清空搜索，查看全部</button>`);
      if (state.category !== all) recover.push(`<button type="button" class="btn btn--ghost" data-action="category" data-category="${esc(all)}">查看全部方向</button>`);
      if (state.favoritesOnly) recover.push('<button type="button" class="btn btn--ghost" data-action="fav-only">关闭「只看已收藏」</button>');
      if (!recover.length) recover.push(`<button type="button" class="btn btn--ghost" data-action="reload-catalog">${icon('reset')}重新加载</button>`);
      const favEmpty = !q && state.favoritesOnly && !state.favorites.length;
      const step = Math.max(1, Math.floor(store.rt.tags.length / 4));
      const tries = store.rt.tags.filter((t, i) => i % step === 0 && t !== q).slice(0, 4);
      el.empty.innerHTML = `
        <div class="empty__art" aria-hidden="true">${icon('search')}<i></i></div>
        <h3 class="empty__title">${q ? '没有找到与「' + esc(q) + '」匹配的内容' : favEmpty ? '收藏夹还是空的' : '当前筛选条件下暂无内容'}</h3>
        <p class="empty__text">${q
          ? '可以清空搜索词回到全部内容，或换个关键词试试——支持用空格分隔多个词，直接在正文里定位技术细节。'
          : favEmpty ? '点击项目卡片右上角的 ☆ 收藏感兴趣的方案后，这里只会显示已收藏的项目。' : '当前的方向筛选没有匹配项，放宽条件即可恢复。'}</p>
        <div class="empty__actions">${recover.join('')}</div>
        ${tries.length ? `<div class="empty__tries"><span>换个词试试：</span>${tries.map((t) =>
          `<button type="button" class="chip" data-action="suggest" data-value="${esc(t)}">${esc(t)}</button>`).join('')}</div>` : ''}`;
    }
  }

  /** 目录接口异常：保留筛选条件与已有内容，在空状态位给出重试入口 */
  function renderError() {
    if (!store.rt.catalog) { el.projects.innerHTML = ''; el.articles.innerHTML = ''; }
    el.empty.hidden = false;
    el.empty.innerHTML = `
      <div class="empty__art" aria-hidden="true">${icon('alert')}</div>
      <h3 class="empty__title">内容加载失败</h3>
      <p class="empty__text">本地模拟服务暂时没有响应，你的筛选条件与收藏都已保留，请重试。</p>
      <div class="empty__actions"><button type="button" class="btn btn--primary" data-action="reload-catalog">${icon('reset')}重新加载</button></div>`;
  }

  /* ---------- 对比篮悬浮条 ---------- */
  function renderBar() {
    const ids = state.compare;
    el.bar.hidden = !ids.length;
    document.body.classList.toggle('has-compare', ids.length > 0);
    if (!ids.length) return;
    paint(el.bar, `
      <span class="cbar__label">${icon('compare')}对比篮<b>${ids.length}</b><span class="cbar__of">/${store.COMPARE_MAX}</span></span>
      <ul class="cbar__chips">${ids.map((id, i) => {
        const p = store.proj(id);
        return `<li class="cbar__chip"><i class="dot dot--${i}"></i>${esc(p ? p.title : id)}<button type="button" data-action="compare" data-id="${esc(id)}" aria-label="移出对比：${esc(p ? p.title : id)}">${icon('close')}</button></li>`;
      }).join('')}</ul>
      <button type="button" class="btn btn--primary btn--sm" data-testid="compare-open" data-action="open-compare">${icon('compare')}打开对比</button>
      <button type="button" class="cbar__clear" data-testid="compare-clear" data-action="clear-compare" aria-label="清空对比篮" title="清空对比篮">${icon('trash')}</button>`);
  }

  /* ---------- 横向对比弹层 ---------- */
  const stageWidth = () => ($('#radar-stage') || {}).clientWidth || 420;

  /** 原生 SVG 多维雷达图：按容器实际像素绘制，保证文字在各宽度下都不缩放变形 */
  function radarSvg(items, w) {
    const h = clamp(Math.round(w * 0.72), 250, 440);
    const cx = w / 2;
    const cy = h / 2;
    const R = Math.min(w, h) * 0.36;
    const axes = items[0].radarAxes;
    const n = axes.length;
    const pt = (i, v) => {
      const a = -Math.PI / 4 + (i * 2 * Math.PI) / n;
      const r = (R * v) / 100;
      return [cx + r * Math.cos(a), cy + r * Math.sin(a)];
    };
    const poly = (vals) => vals.map((v, i) => pt(i, v).map((x) => x.toFixed(1)).join(',')).join(' ');
    const rings = [25, 50, 75, 100].map((v) => `<polygon class="radar__ring" points="${poly(axes.map(() => v))}"/>`).join('');
    const spokes = axes.map((_, i) => { const [x, y] = pt(i, 100); return `<line class="radar__ring" x1="${cx}" y1="${cy}" x2="${x.toFixed(1)}" y2="${y.toFixed(1)}"/>`; }).join('');
    const ticks = [50, 100].map((v) => { const [x, y] = pt(0, v); return `<text class="radar__tick" x="${(x + 4).toFixed(1)}" y="${(y - 4).toFixed(1)}">${v}</text>`; }).join('');
    const labels = axes.map((ax, i) => {
      const [x, y] = pt(i, 126);
      const anchor = x > cx + 1 ? 'start' : x < cx - 1 ? 'end' : 'middle';
      return `<text class="radar__label" x="${x.toFixed(1)}" y="${y.toFixed(1)}" text-anchor="${anchor}" dominant-baseline="middle">${esc(ax)}</text>`;
    }).join('');
    const series = items.map((p, k) => {
      const vals = p.metricList.map((m) => Number(m.score) || 0);
      const dots = vals.map((v, i) => { const [x, y] = pt(i, v); return `<circle class="radar__dot" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="3.5"/>`; }).join('');
      return `<g class="radar__series s${k}"><polygon class="radar__area" points="${poly(vals)}"/>${dots}</g>`;
    }).join('');
    const label = items.map((p) => p.title).join('、') + ' 的量化能力多维对比图';
    return `<svg data-testid="compare-chart" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="${esc(label)}">${rings}${spokes}${ticks}${series}${labels}</svg>`;
  }

  /** 长短板速读：各维度谁领先，以及每份方案自己的最强项与最弱项 */
  function edgeList(items) {
    const axes = items[0].radarAxes;
    const lead = axes.map((ax, i) => {
      const top = items.reduce((best, p) => (p.metricList[i].score > best.metricList[i].score ? p : best));
      return `<li><span>${esc(ax)}</span><b><i class="dot dot--${items.indexOf(top)}"></i>${esc(store.short(top))} <em>${top.metricList[i].score}</em></b></li>`;
    }).join('');
    const own = items.map((p, i) => {
      const sorted = [...p.metricList].sort((a, b) => b.score - a.score);
      const hi = sorted[0];
      const lo = sorted[sorted.length - 1];
      return `<li>
        <p class="edge__who"><i class="dot dot--${i}"></i>${esc(store.short(p))}</p>
        <p class="edge__hilo"><b class="up">▲ ${esc(hi.axis)} <em>${hi.score}</em></b><b class="down">▽ ${esc(lo.axis)} <em>${lo.score}</em></b></p>
      </li>`;
    }).join('');
    return `<div><p class="edge__title">各维度领先</p><ul>${lead}</ul></div>
            <div class="edge__col--own"><p class="edge__title">单项长短板</p><ul>${own}</ul></div>`;
  }

  function compareTable(items) {
    const head = items.map((p, i) => `<th scope="col"><span class="ctable__head"><i class="dot dot--${i}"></i><span class="ctable__name">${esc(p.title)}</span>
      <button type="button" class="ctable__rm" data-action="compare" data-id="${esc(p.id)}" aria-label="移出对比：${esc(p.title)}" title="移出对比">${icon('close')}</button></span></th>`).join('');
    const row = (label, cells) => `<tr><th scope="row">${label}</th>${cells.map((c) => `<td>${c}</td>`).join('')}</tr>`;
    const meter = (v) => `<span class="meter"><i style="width:${clamp(Number(v) || 0, 0, 100)}%"></i></span><b>${v}</b>`;
    const tags = (list) => `<ul class="tags">${list.map((t) => `<li>${esc(t)}</li>`).join('')}</ul>`;
    return `<thead><tr><th scope="col" class="ctable__corner">对比维度</th>${head}</tr></thead><tbody>
      ${row('业务方向', items.map((p) => esc(p.categoryLabel)))}
      ${row('更新', items.map((p) => esc(p.date)))}
      ${row('接入周期', items.map((p) => esc(p.durationHint)))}
      ${row('工程复杂度', items.map((p) => meter(p.depthScore)))}
      ${row('适用场景', items.map((p) => `<span class="ctable__prose">${esc(p.scenario)}</span>`))}
      ${row('核心交付', items.map((p) => `<ul class="ctable__list">${p.deliverables.map((d) => `<li>${esc(d)}</li>`).join('')}</ul>`))}
      ${row('标签', items.map((p) => tags(p.tags)))}
      <tr class="ctable__group"><th colspan="${items.length + 1}">量化能力（满分 100）</th></tr>
      ${items[0].radarAxes.map((ax, i) => row(ax, items.map((p) => meter(p.metricList[i].score)))).join('')}
    </tbody>`;
  }

  function renderPanel() {
    const items = state.compare.map(store.proj).filter(Boolean);
    paint(el.panel, `
      <header class="sheet__head">
        <div>
          <p class="eyebrow">横向对比 · ${items.length} 份方案</p>
          <h2 class="sheet__title" id="compare-title">能力长短板，一图看清</h2>
        </div>
        <button type="button" class="tbtn tbtn--icon" data-testid="compare-close" data-action="close-compare" aria-label="关闭对比面板">${icon('close')}</button>
      </header>
      <div class="sheet__viz">
        <figure class="radar">
          <div class="radar__stage" id="radar-stage"></div>
          <figcaption class="legend">${items.map((p, i) => `<span class="legend__item"><i class="dot dot--${i}"></i>${esc(p.title)}</span>`).join('')}</figcaption>
        </figure>
        <div class="edge">${edgeList(items)}</div>
      </div>
      <div class="table-scroll ctable-wrap" tabindex="0" role="region" aria-label="方案并排对比表，可左右滚动">
        <table class="ctable">${compareTable(items)}</table>
      </div>`);
    $('#radar-stage').innerHTML = radarSvg(items, stageWidth()); // 舞台已布局，此刻才量得到真实宽度
    syncOverflow();
  }

  function openPanel() {
    if (modalOpen || !state.compare.length) return;
    modalOpen = true;
    el.modal.hidden = false;
    document.body.classList.add('is-locked');
    renderPanel();
    releaseTrap = trapFocus(el.panel);
    $('[data-testid="compare-close"]', el.panel).focus();
  }

  function closePanel() {
    if (!modalOpen) return;
    modalOpen = false;
    el.modal.hidden = true;
    document.body.classList.remove('is-locked');
    if (releaseTrap) releaseTrap();
    releaseTrap = null;
    const opener = $('[data-testid="compare-open"]');
    if (opener && (document.activeElement === document.body || !document.activeElement)) opener.focus({ preventScroll: true });
    else if (!opener && !document.activeElement) $('#main').focus({ preventScroll: true }); // 篮子被清空时悬浮条已消失，焦点落到正文
  }

  /* ---------- 动作 ---------- */
  function clearSearch() {
    el.search.value = '';
    syncSearch();
    el.search.focus({ preventScroll: true });
    return store.setQuery('');
  }

  function onCompare(btn) {
    const res = store.toggleCompare(btn.dataset.id);
    if (res !== 'full') return;
    Toast.show(`对比篮最多放 ${store.COMPARE_MAX} 份方案，请先移除一项再添加`, 'warn');
    flash(el.bar);
  }

  function init() {
    el.search = $('#search');
    el.clear = $('.search__clear');
    el.sort = $('#sort-control');
    el.categories = $('#category-filter');
    el.favOnly = $('#favorite-filter');
    el.count = $('#result-count');
    el.results = $('#results');
    el.projects = $('#project-list');
    el.articles = $('#article-list');
    el.projectsEmpty = $('#projects-empty');
    el.articlesEmpty = $('#articles-empty');
    el.empty = $('#empty-state');
    el.bar = $('#compare-bar');
    el.modal = $('#compare-modal');
    el.panel = $('#compare-panel');

    const onInput = debounce(() => store.setQuery(el.search.value), 160);
    el.search.value = state.query;
    el.search.addEventListener('input', () => { syncSearch(); onInput(); });
    el.search.addEventListener('keydown', (e) => { if (e.key === 'Escape' && el.search.value) { e.preventDefault(); clearSearch(); } });
    el.sort.addEventListener('change', () => {
      const opt = store.rt.boot.sortOptions.find((o) => o.id === el.sort.value);
      store.commit(`排序切换为「${opt ? opt.label : el.sort.value}」`, { sortBy: el.sort.value });
    });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && modalOpen) closePanel(); });
    window.addEventListener('resize', debounce(() => { syncOverflow(); if (modalOpen) renderPanel(); }, 120));

    syncSearch();
    renderSkeleton();

    LC.action('clear-search', clearSearch);
    LC.action('suggest', (btn) => { el.search.value = btn.dataset.value; syncSearch(); return store.setQuery(btn.dataset.value); });
    LC.action('reload-catalog', () => store.loadCatalog());
    LC.action('fav-only', () => store.commit(`${state.favoritesOnly ? '关闭' : '开启'}「只看已收藏」`, { favoritesOnly: !state.favoritesOnly }));
    LC.action('category', (btn) => {
      const c = store.rt.boot.categories.find((x) => x.id === btn.dataset.category);
      store.commit(`方向筛选切换为「${c.label}」`, { category: c.id });
    });
    LC.action('fav', (btn) => store.toggleFavorite(btn.dataset.id));
    LC.action('compare', onCompare);
    LC.action('clear-compare', () => store.clearCompare());
    LC.action('open-compare', openPanel);
    LC.action('close-compare', closePanel);
    LC.action('open', (card) => {
      const sel = window.getSelection();
      if (sel && String(sel)) return; // 拖选文字时不误触打开
      LC.router.navigate(card.dataset.href);
    });
  }

  LC.views = LC.views || {};
  LC.views.catalog = { init, renderToolbar, renderLists, renderError, syncSelection, syncFilters, setLoading };
})(window.LC = window.LC || {});

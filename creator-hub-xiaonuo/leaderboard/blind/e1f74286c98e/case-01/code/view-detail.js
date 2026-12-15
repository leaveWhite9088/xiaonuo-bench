/* view-detail.js — 详情阅读：长文/项目详情、章节目录高亮跟随、阅读进度、宽表格与代码块的窄屏自适应 */
(function (LC) {
  'use strict';
  const { $, $$, esc, icon, clamp, rafThrottle, debounce, syncOverflow } = LC.core;
  const store = LC.store;

  const root = () => document.getElementById('view-detail');
  let body = null; // 正文容器
  let heads = [];  // 带锚点的章节标题
  let tocLinks = [];
  let active = -1;
  let homeTitle = document.title;

  /* 正文来自接口：只保留阅读所需的结构标签，属性一律丢弃，标题 id 经白名单校验后保留 */
  const ALLOWED = new Set(['H2', 'H3', 'P', 'UL', 'OL', 'LI', 'BLOCKQUOTE', 'PRE', 'CODE', 'TABLE', 'THEAD', 'TBODY', 'TR', 'TH', 'TD', 'STRONG', 'EM', 'BR']);
  function sanitize(html) {
    const walk = (src, dst) => {
      Array.from(src.childNodes).forEach((n) => {
        if (n.nodeType === Node.TEXT_NODE) { dst.appendChild(document.createTextNode(n.nodeValue)); return; }
        if (n.nodeType !== Node.ELEMENT_NODE) return;
        if (!ALLOWED.has(n.nodeName)) { walk(n, dst); return; } // 容器类标签直接解包
        const clean = document.createElement(n.nodeName.toLowerCase());
        if (/^H[2-6]$/.test(n.nodeName) && /^[\w-]+$/.test(n.id)) clean.id = n.id;
        walk(n, clean);
        dst.appendChild(clean);
      });
    };
    const out = document.createElement('div');
    walk(new DOMParser().parseFromString(String(html || ''), 'text/html').body, out);
    return out.innerHTML;
  }

  const barHtml = (crumb) => `
    <div class="container detail__bar">
      <button type="button" class="btn btn--ghost btn--sm" data-testid="detail-back" data-action="back-list">${icon('left')}返回列表</button>
      <span class="detail__crumb">${crumb}</span>
    </div>`;
  const tagsHtml = (tags) => `<ul class="tags">${tags.map((t) => `<li>${esc(t)}</li>`).join('')}</ul>`;
  const meter = (v) => `<span class="meter"><i style="width:${clamp(Number(v) || 0, 0, 100)}%"></i></span><b>${v}</b>`;
  const siteName = () => (store.rt.boot ? store.rt.boot.profile.name : '');

  function renderArticle(item) {
    root().innerHTML = `
      ${barHtml('实测手记')}
      <header class="container detail__head">
        <p class="detail__meta"><span class="tag">${esc(item.category)}</span><span>${esc(item.date)}</span><span>${icon('clock')}约 ${item.readingMinutes} 分钟</span></p>
        <h1 class="detail__title" id="detail-title" data-testid="detail-title" tabindex="-1">${esc(item.title)}</h1>
        <p class="detail__lead">${esc(item.summary)}</p>
        ${tagsHtml(item.tags)}
      </header>
      <div class="container detail__layout">
        <nav class="toc" data-testid="article-toc" aria-label="章节目录">
          <p class="toc__head">${icon('list')}目录<span class="toc__read" id="toc-read">已读 0%</span></p>
          <ol class="toc__list">${item.toc.map((t) =>
            `<li><a href="#${esc(t.id)}" data-action="toc" data-target="${esc(t.id)}">${esc(t.title)}</a></li>`).join('')}</ol>
        </nav>
        <div class="prose" data-testid="detail-body">${sanitize(item.bodyHtml)}</div>
      </div>
      <nav class="container pager" aria-label="相邻手记">
        <a class="pager__link" data-testid="article-prev" href="#/article/${esc(item.prevArticle.id)}">
          <span class="pager__dir">${icon('left')}上一篇</span><span class="pager__title">${esc(item.prevArticle.title)}</span></a>
        <a class="pager__link pager__link--next" data-testid="article-next" href="#/article/${esc(item.nextArticle.id)}">
          <span class="pager__dir">下一篇${icon('right')}</span><span class="pager__title">${esc(item.nextArticle.title)}</span></a>
      </nav>`;
    document.title = `${item.title} · ${siteName()}`;
  }

  function renderProject(item) {
    const fav = store.state.favorites.includes(item.id);
    const cmp = store.state.compare.includes(item.id);
    root().innerHTML = `
      ${barHtml('代表项目')}
      <header class="container detail__head">
        <p class="detail__meta"><span class="tag">${esc(item.categoryLabel)}</span><span>${esc(item.date)}</span><span>工程复杂度 ${item.depthScore}</span><span>${esc(item.durationHint)}</span></p>
        <h1 class="detail__title" id="detail-title" data-testid="detail-title" tabindex="-1">${esc(item.title)}</h1>
        <p class="detail__lead">${esc(item.summary)}</p>
        ${tagsHtml(item.tags)}
      </header>
      <div class="container detail__layout detail__layout--project">
        <div class="prose" data-testid="detail-body">
          ${item.detailParagraphs.map((p) => `<p>${esc(p)}</p>`).join('')}
          <h2>适用场景</h2>
          <blockquote class="callout">${esc(item.scenario)}</blockquote>
          <h2>核心交付</h2>
          <ol>${item.deliverables.map((d) => `<li>${esc(d)}</li>`).join('')}</ol>
          <h2>架构说明</h2>
          <p class="note">${esc(item.architectureNotes)}</p>
        </div>
        <aside class="detail__side">
          <div class="card">
            <p class="card__title">量化能力<span class="card__sub">满分 100</span></p>
            <dl class="side-facts">${item.metricList.map((m) => `<div><dt>${esc(m.axis)}</dt><dd>${meter(m.score)}</dd></div>`).join('')}</dl>
          </div>
          <div class="detail__acts">
            <button type="button" class="btn btn--ghost${fav ? ' is-on' : ''}" data-action="fav" data-id="${esc(item.id)}" aria-pressed="${fav}">${icon('star')}<span>${fav ? '已收藏' : '收藏方案'}</span></button>
            <button type="button" class="btn btn--ghost${cmp ? ' is-on' : ''}" data-action="compare" data-id="${esc(item.id)}" aria-pressed="${cmp}">${icon('compare')}<span>${cmp ? '移出对比' : '加入对比篮'}</span></button>
          </div>
        </aside>
      </div>`;
    document.title = `${item.title} · ${siteName()}`;
  }

  function paintLoading(type) {
    root().innerHTML = `
      ${barHtml(type === 'article' ? '实测手记' : '代表项目')}
      <header class="container detail__head">
        <span class="sk sk--chip"></span>
        <h1 class="detail__title"><span class="sk sk--title"></span><span class="sk sk--title" style="width: 68%"></span></h1>
        <p class="detail__lead"><span class="sk sk--line"></span><span class="sk sk--line" style="width: 84%"></span></p>
      </header>`;
  }

  function renderError(err) {
    root().innerHTML = `
      ${barHtml('内容')}
      <div class="container detail__head">
        <h1 class="detail__title" id="detail-title" data-testid="detail-title" tabindex="-1">没有找到这份内容</h1>
        <p class="detail__lead">${esc(err && err.code === 'NOT_FOUND' ? err.message : '加载失败，请稍后重试。')}</p>
        <button type="button" class="btn btn--primary" data-action="back-list">${icon('left')}返回列表</button>
      </div>`;
  }

  /* 宽表格包进独立横向滚动容器，窄屏只在表格内部滚动，绝不撑破页面 */
  function postProcess() {
    const r = root();
    body = $('[data-testid="detail-body"]', r);
    heads = $$('h2[id], h3[id]', body);
    heads.forEach((h) => h.setAttribute('tabindex', '-1'));
    $$('table', body).forEach((t) => {
      const box = document.createElement('div');
      box.className = 'table-scroll';
      box.tabIndex = 0;
      box.setAttribute('role', 'region');
      box.setAttribute('aria-label', '数据表格，可左右滚动查看');
      t.before(box);
      box.appendChild(t);
    });
    $$('pre', body).forEach((p) => { p.tabIndex = 0; });
    tocLinks = $$('.toc__list a', r);
    active = -1;
    syncOverflow();
    updateReading();
  }

  /** 项目详情页里的收藏 / 对比按钮随工作台状态原地同步（长文页没有这两个按钮，直接跳过） */
  function syncActs() {
    const r = root();
    if (!r.dataset.id) return;
    [['fav', store.state.favorites, ['收藏方案', '已收藏']], ['compare', store.state.compare, ['加入对比篮', '移出对比']]].forEach(([act, list, labels]) => {
      const btn = $(`[data-action="${act}"]`, r);
      if (!btn) return;
      const on = list.includes(r.dataset.id);
      btn.setAttribute('aria-pressed', String(on));
      btn.classList.toggle('is-on', on);
      $('span', btn).textContent = labels[on ? 1 : 0];
    });
  }

  /** 目录高亮跟随 + 阅读进度：只在滚动事件到来时计算一帧，空闲不空转 */
  function updateReading() {
    if (!body || !body.isConnected) return;
    let idx = 0;
    const line = document.getElementById('topbar').offsetHeight + 72;
    heads.forEach((h, i) => { if (h.getBoundingClientRect().top <= line) idx = i; });
    const rect = body.getBoundingClientRect();
    const atEnd = window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 4;
    if (heads.length && atEnd) idx = heads.length - 1; // 滚到页面最底时兜底点亮最后一节（它未必够得到判定线）
    if (idx !== active) {
      active = idx;
      tocLinks.forEach((a, i) => {
        a.classList.toggle('is-active', i === idx);
        if (i === idx) a.setAttribute('aria-current', 'true'); else a.removeAttribute('aria-current');
      });
      const chips = $('.toc__list');
      if (chips && chips.scrollWidth > chips.clientWidth && tocLinks[idx]) tocLinks[idx].scrollIntoView({ block: 'nearest', inline: 'center' });
    }
    const reachable = rect.bottom + window.scrollY - window.innerHeight;
    const pct = reachable > 0 ? clamp(window.scrollY / reachable, 0, 1) : 1;
    $('#readbar-fill').style.transform = `scaleX(${pct})`;
    const read = $('#toc-read');
    if (read) read.textContent = `已读 ${Math.round(pct * 100)}%`;
  }

  function open(type, id, opts) {
    root().dataset.id = type === 'project' ? id : ''; // 仅项目详情有收藏 / 对比按钮，需要随工作台同步
    $('#readbar').hidden = type !== 'article';
    body = null; heads = []; tocLinks = []; active = -1;
    paintLoading(type);
    store.loadDetail(type, id).then((res) => {
      if (res.stale) return;
      if (!res.ok) { renderError(res.err); return; }
      (type === 'article' ? renderArticle : renderProject)(res.data.item);
      postProcess();
      LC.router.flushScroll();
      if (opts && opts.focus) $('.detail__title', root()).focus({ preventScroll: true });
    });
  }

  function teardown() {
    store.cancelDetail(); // 离开阅读页时作废在途详情请求
    root().dataset.id = '';
    root().innerHTML = '';
    body = null; heads = []; tocLinks = []; active = -1;
    $('#readbar').hidden = true;
    document.title = homeTitle;
  }

  function init() {
    window.addEventListener('scroll', rafThrottle(updateReading), { passive: true });
    window.addEventListener('resize', debounce(() => { syncOverflow(); updateReading(); }, 120));
    store.on('change', syncActs);
    LC.action('toc', (a) => {
      const h = document.getElementById(a.dataset.target);
      if (!h) return;
      h.scrollIntoView({ block: 'start' });
      updateReading();
    });
  }

  LC.views = LC.views || {};
  LC.views.detail = { init, open, teardown };
})(window.LC = window.LC || {});

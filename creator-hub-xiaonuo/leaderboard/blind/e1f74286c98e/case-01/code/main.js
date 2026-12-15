/* main.js — 启动装配：哈希路由（刷新 / 新窗口 / 前进后退一致）、滚动位置与焦点还原、全局动作分发、主题与撤销快捷键 */
(function (LC) {
  'use strict';
  const { $, esc, icon, session, Toast, rafThrottle, debounce, focusKey, refocus } = LC.core;
  const store = LC.store;
  const state = store.state;
  const views = LC.views;

  const HOME = { name: 'home' };
  const KEY_SCROLL = 'linche.homeScroll';
  const actions = new Map();
  LC.action = (name, fn) => actions.set(name, fn);

  /* ---------- 路由：#/article/<id>、#/project/<id>，其余一律视为列表页 ---------- */
  const parse = (hash) => {
    const m = /^#\/(article|project)\/([\w-]+)\/?$/.exec(hash || '');
    return m ? { name: 'detail', type: m[1], id: m[2] } : HOME;
  };
  const keyOf = (r) => (r.name === 'home' ? 'home' : `${r.type}/${r.id}`);
  let route = HOME;
  let pendingScroll = null;       // 目标视图就绪后要回到的滚动位置
  let origin = null;              // 打开详情前焦点所在的卡片链接，返回列表时归还
  let booted = false;
  const detailScroll = new Map(); // 各详情页自己的滚动位置，前进 / 后退时原样回到

  const setView = (home) => {
    $('#view-home').hidden = !home;
    $('#view-detail').hidden = home;
    document.body.classList.toggle('is-reading', !home);
  };

  /** 目标视图渲染完成后回到记下的滚动位置；首屏数据没到齐时先挂起，避免页面高度不足被截断 */
  function flushScroll() {
    if (pendingScroll == null) return;
    if (route.name === 'home' && (!store.rt.catalog || !store.rt.planSig)) return;
    window.scrollTo(0, pendingScroll);
    pendingScroll = null;
  }

  function transition(next, byPop) {
    const prev = route;
    if (keyOf(prev) === keyOf(next)) return;
    route = next;
    if (prev.name === 'home') session.set(KEY_SCROLL, String(Math.round(window.scrollY)));
    else detailScroll.set(keyOf(prev), window.scrollY);
    if (next.name === 'home') {
      views.detail.teardown();
      setView(true);
      pendingScroll = prev.name === 'detail' ? Number(session.get(KEY_SCROLL)) || 0 : null;
      flushScroll();
      refocus(origin);
      origin = null;
    } else {
      setView(false);
      pendingScroll = byPop ? detailScroll.get(keyOf(next)) || 0 : 0; // 新打开从头读，回退则接着上次位置
      views.detail.open(next.type, next.id, { focus: booted });
    }
  }

  function navigate(hash, replace) {
    const to = parse(hash);
    const cur = history.state;
    const behind = route.name === 'home' ? 0 : cur && typeof cur.listDistance === 'number' ? cur.listDistance : null;
    const listDistance = to.name === 'home' ? 0 : behind === null ? null : behind + 1;
    try {
      history[replace ? 'replaceState' : 'pushState']({ app: true, listDistance }, '', hash);
    } catch (e) {
      location[replace ? 'replace' : 'assign'](hash); // 极端环境退回哈希跳转，随后的 hashchange 会被去重
    }
    transition(to, false);
  }

  /** 返回列表：由站内点进来的详情沿原路回退；深链 / 刷新后直接进入的详情则原地换成列表，不把访客带离本站 */
  function backToList() {
    const d = history.state && history.state.listDistance;
    if (typeof d === 'number' && d > 0 && d < history.length) {
      history.go(-d); // 真正的回退事件稍后才到，届时路由已一致会自动去重；这里先同步切回列表
      transition(HOME, true);
    } else navigate('#/', true);
  }

  function gotoSection(id) {
    if (route.name !== 'home') navigate('#/', true);
    requestAnimationFrame(() => {
      const target = document.getElementById(id);
      if (target) target.scrollIntoView({ block: 'start' });
    });
  }

  const syncRoute = () => transition(parse(location.hash), true);
  window.addEventListener('popstate', syncRoute);
  window.addEventListener('hashchange', syncRoute);

  /* ---------- 全局外观：简介、主题、撤销重做 ---------- */
  /* 标语在前半句以逗号收束时，按分句各自成块断行：断点落在语义处，块内再均衡行长 */
  const taglineHtml = (text) => {
    const at = String(text).indexOf('，');
    if (at < 4 || at > 12) return esc(text);
    return [text.slice(0, at + 1), text.slice(at + 1)].map((part) => `<span class="hero__line">${esc(part)}</span>`).join('');
  };

  function renderProfile() {
    const p = store.rt.boot.profile;
    $('#demo-notice').innerHTML = `${icon('info')}<span>${esc(p.demoNotice)}</span>`;
    $('#brand-seal').textContent = p.name;
    $('#brand-name').textContent = p.name;
    $('#brand-sub').textContent = p.studio.replace(p.name, '').replace(/^[\s·]+/, '');
    $('#hero-grid').innerHTML = `
      <div class="hero__main">
        <p class="hero__eyebrow"><b>${esc(p.name)}</b><span>${esc(p.title)}</span></p>
        <h1 class="hero__title" id="hero-title">${taglineHtml(p.tagline)}</h1>
        <p class="hero__bio">${esc(p.bio)}</p>
        <div class="hero__actions">
          <a class="btn btn--primary" href="#/" data-action="goto" data-target="estimator">开始排期测算${icon('right')}</a>
          <a class="btn btn--ghost" href="#/" data-action="goto" data-target="catalog">浏览代表方案</a>
        </div>
      </div>
      <aside class="hero__card card" aria-label="顾问简介">
        <p class="hero__studio">${esc(p.studio)}</p>
        <dl class="hero__metrics">${p.metrics.map((m) => `<div><dt>${esc(m.label)}</dt><dd>${esc(m.value)}</dd></div>`).join('')}</dl>
        <p class="hero__loc">${icon('pin')}${esc(p.location)}</p>
      </aside>`;
    $('#footer-studio').textContent = p.studio;
    $('#footer-note').textContent = p.demoNotice;
  }

  function syncTheme() {
    const dark = state.theme === 'dark';
    const label = dark ? '切换到浅色模式' : '切换到深色模式';
    const btn = $('[data-testid="theme-toggle"]');
    btn.setAttribute('aria-label', label);
    btn.setAttribute('aria-pressed', String(dark));
    btn.title = label;
  }

  function syncHistory() {
    const undo = $('[data-testid="workbench-undo"]');
    const redo = $('[data-testid="workbench-redo"]');
    const u = store.nextUndo();
    const r = store.nextRedo();
    undo.disabled = !u;
    redo.disabled = !r;
    undo.title = u ? `撤销：${u}（Ctrl+Z）` : '没有可撤销的工作台操作';
    redo.title = r ? `重做：${r}（Ctrl+Shift+Z）` : '没有可重做的操作';
  }

  function travel(kind) {
    const label = kind === 'undo' ? store.undo() : store.redo();
    if (label) Toast.show(`${kind === 'undo' ? '已撤销' : '已重做'}：${label}`);
  }

  function renderFatal() {
    const box = $('#demo-notice');
    box.className = 'notice notice--danger';
    box.innerHTML = `${icon('alert')}<span>本地模拟服务初始化失败，请刷新页面重试。</span>`;
  }

  /* ---------- 事件分发 ---------- */
  document.addEventListener('click', (e) => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const target = e.target instanceof Element ? e.target : null;
    const el = target && target.closest('[data-action]');
    /* 点标题链接或整张卡片进入详情时，记下来源链接，返回列表后把焦点还到这里 */
    const viaLink = target && target.closest('a[data-testid="project-open"], a[data-testid="article-open"]');
    if (viaLink || (el && el.dataset.action === 'open')) {
      const link = viaLink || el.querySelector('[data-testid="project-open"], [data-testid="article-open"]');
      origin = link ? focusKey(link) : null;
    }
    if (el) {
      const fn = actions.get(el.dataset.action);
      if (fn) { e.preventDefault(); fn(el, e); }
      return;
    }
    const a = target && target.closest('a[href^="#/"]'); // 普通详情链接（标题、上下篇）统一走路由
    if (a) { e.preventDefault(); navigate(a.getAttribute('href')); }
  });

  document.addEventListener('keydown', (e) => {
    const t = e.target;
    const editing = Boolean(t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)));
    const mod = e.ctrlKey || e.metaKey;
    if (mod && !e.altKey) {
      const k = e.key.toLowerCase();
      if (editing || (k !== 'z' && k !== 'y')) return; // 输入框内保留原生文本撤销，不劫持
      e.preventDefault();
      travel(k === 'y' || e.shiftKey ? 'redo' : 'undo');
    } else if (!editing && !mod && !e.altKey && e.key === '/') {
      e.preventDefault();
      if (route.name !== 'home') gotoSection('catalog');
      $('#search').focus({ preventScroll: route.name !== 'home' });
    }
  });

  /* 列表页滚动时随手记下位置：跨文档的前进 / 后退没有“离开瞬间”可拦，只能靠这里的快照 */
  const rememberHomeScroll = debounce(() => {
    if (route.name === 'home') session.set(KEY_SCROLL, String(Math.round(window.scrollY)));
  }, 120);
  window.addEventListener('scroll', rafThrottle(() => {
    $('#topbar').classList.toggle('is-raised', window.scrollY > 4);
    rememberHomeScroll();
  }), { passive: true });

  function registerGlobalActions() {
    LC.action('home', () => { backToList(); pendingScroll = 0; flushScroll(); });
    LC.action('back-list', backToList);
    LC.action('goto', (el) => gotoSection(el.dataset.target));
    LC.action('undo', () => travel('undo'));
    LC.action('redo', () => travel('redo'));
    LC.action('theme', () => { store.setTheme(state.theme === 'dark' ? 'light' : 'dark'); syncTheme(); });
    LC.action('skip-main', () => $('#main').focus());
  }

  /* ---------- 状态 → 视图 ---------- */
  function wire() {
    store.on('change', (d) => {
      if (d.favorites || d.compare) {
        views.catalog.syncSelection();
        if (d.favorites && state.favoritesOnly) store.loadCatalog();
      }
      if (d.category || d.sortBy || d.favoritesOnly) {
        views.catalog.syncFilters();
        store.loadCatalog();
      }
      if (d.plan) {
        views.planner.syncControls();
        store.evaluate();
      }
      syncHistory();
    });
    store.on('catalog:loading', views.catalog.setLoading);
    store.on('catalog:data', () => { views.catalog.renderLists(); flushScroll(); });
    store.on('catalog:error', views.catalog.renderError);
    store.on('plan:data plan:error', flushScroll);
  }

  /* ---------- 启动 ---------- */
  function boot() {
    if ('scrollRestoration' in history) history.scrollRestoration = 'manual';
    store.hydrate();
    Object.keys(views).forEach((k) => views[k].init());
    registerGlobalActions();
    wire();
    syncTheme();
    syncHistory();
    views.planner.renderResult();
    const initial = parse(location.hash);
    const navType = (performance.getEntriesByType('navigation')[0] || {}).type;
    if (initial.name === 'home') {
      // 浏览器前进 / 后退跨文档回到首页：像原生那样接上离开前的位置；刷新与全新进入都从顶部开始
      if (navType === 'back_forward') pendingScroll = Number(session.get(KEY_SCROLL)) || 0;
    } else if (!(history.state && history.state.app)) {
      session.del(KEY_SCROLL); // 以深链直接进入详情：这个标签页里没有“来时的列表位置”可还原
    }
    transition(initial, true);
    booted = true;
    // 放进 Promise 链再调用：后端脚本若未就绪，同步抛出的异常也能被下面的 catch 接住
    Promise.resolve().then(() => store.api().getBootstrap()).then((data) => {
      store.rt.boot = data;
      store.reconcile(data);
      renderProfile();
      views.catalog.renderToolbar();
      views.planner.renderControls();
      views.planner.renderMilestones();
      views.contact.renderStatic();
      store.loadCatalog();
      store.evaluate();
    }).catch(renderFatal);
  }

  LC.router = { navigate, backToList, flushScroll };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})(window.LC = window.LC || {});

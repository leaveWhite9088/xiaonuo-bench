/* =====================================================================
   app.js —— 应用装配层
   职责：
     1. 启动流程（本地恢复 → bootstrap → 首屏检索 → 首轮测算 → 路由）；
     2. 哈希路由（#/、#/project/:id、#/article/:id、#/planner、#/contact），
        详情页刷新 / 新窗口打开 / 浏览器前进后退都能还原同一份上下文；
     3. 事件装配：检索（含中文输入法 composition 保护）、筛选、收藏、对比、
        排期测算、冲突顺延、方案带入、咨询单提交与网关繁忙重试、复制回执；
     4. 工作台撤销 / 重做（按钮 + 快捷键，且绝不劫持输入框里的 Ctrl+Z）；
     5. 焦点闭环：弹窗焦点锁、详情返回时焦点与滚动高度归位。
   ===================================================================== */
(function (global) {
  'use strict';

  var Linche = global.Linche;
  var Store = Linche.Store;
  var Api = Linche.Api;
  var Render = Linche.Render;
  var $ = Render.$;

  var searchTimer = null;
  var composing = false;
  var lastFocused = null;
  var toastTimer = null;

  /* ================================================================== */
  /* 工具                                                                */
  /* ================================================================== */
  function toast(message, kind) {
    var host = $('toastHost');
    if (!host) return;
    var node = document.createElement('div');
    node.className = 'toast';
    if (kind) node.setAttribute('data-kind', kind);
    node.textContent = message;
    host.appendChild(node);
    global.setTimeout(function () {
      node.style.transition = 'opacity .3s ease';
      node.style.opacity = '0';
      global.setTimeout(function () { if (node.parentNode) node.parentNode.removeChild(node); }, 320);
    }, 2400);
  }

  /** 记录当前焦点元素，重渲染后按 data-testid + data-id 找回，避免键盘焦点断裂 */
  function captureFocus() {
    var el = document.activeElement;
    if (!el || el === document.body) return null;
    return {
      testid: el.getAttribute('data-testid') || null,
      id: el.getAttribute('data-id') || null,
      tag: el.tagName
    };
  }

  function restoreFocus(snapshot) {
    if (!snapshot || !snapshot.testid) return;
    var selector = '[data-testid="' + snapshot.testid + '"]';
    if (snapshot.id) selector += '[data-id="' + snapshot.id + '"]';
    var node = document.querySelector(selector);
    if (node && typeof node.focus === 'function') node.focus({ preventScroll: true });
  }

  function withFocus(fn) {
    var snap = captureFocus();
    fn();
    restoreFocus(snap);
  }

  function scrollToEl(id) {
    var node = document.getElementById(id);
    if (node) node.scrollIntoView({ behavior: 'auto', block: 'start' });
  }

  /* ================================================================== */
  /* 启动                                                                */
  /* ================================================================== */
  function boot() {
    Store.loadPersisted();
    Render.renderTheme();

    Api.bootstrap().then(function (res) {
      if (res.status !== 'ok') {
        toast('初始化失败，请刷新页面重试', 'bad');
        return;
      }
      Store.state.bootstrap = res.data;
      var boot0 = res.data;

      /* 用后端默认配置校正本地恢复的排期配置，避免残留脏值 */
      var plan = Store.state.plan;
      var modes = boot0.plannerCatalog.modes || [];
      var addons = boot0.plannerCatalog.addons || [];
      var scales = boot0.plannerCatalog.scales || [];
      var weeks = boot0.plannerCatalog.calendarWeeks || [];
      if (!modes.some(function (m) { return m.id === plan.modeId; })) plan.modeId = boot0.defaultPlan.modeId;
      if (!scales.some(function (s) { return s.id === plan.scaleId; })) plan.scaleId = boot0.defaultPlan.scaleId;
      plan.addonIds = plan.addonIds.filter(function (id) {
        return addons.some(function (a) { return a.id === id; });
      });
      var selectable = weeks.filter(function (w) { return w.selectableAsStart; });
      if (!selectable.some(function (w) { return w.week === plan.startWeek; })) plan.startWeek = boot0.defaultPlan.startWeek;

      /* 同步筛选控件 */
      var input = $('searchInput');
      if (input) input.value = Store.state.filters.query;
      $('searchClear').hidden = !Store.state.filters.query;

      /* 恢复未提交的表单草稿（刷新后不丢） */
      $('contactName').value = Store.state.contact.name || '';
      $('contactEmail').value = Store.state.contact.email || '';
      $('contactMessage').value = Store.state.contact.message || '';
      updateCounter();

      Store.state.ready = true;
      Render.renderHero();
      Render.renderFilters();
      Render.renderPlanControls();
      Render.renderHistoryButtons();
      Render.renderCatalog();
      Render.renderCompareBar();
      Render.renderApplied();
      Render.renderReceipt();
      Render.renderSubmitState();

      runQuery();
      evaluatePlan('init');

      applyRoute(true);
    });
  }

  /* ================================================================== */
  /* 检索                                                                */
  /* ================================================================== */
  function scheduleQuery(delay) {
    if (searchTimer) global.clearTimeout(searchTimer);
    searchTimer = global.setTimeout(function () {
      searchTimer = null;
      runQuery();
    }, delay == null ? 160 : delay);
  }

  function runQuery() {
    var s = Store.state;
    var params = {
      query: s.filters.query,
      category: s.filters.category,
      sortBy: s.filters.sortBy,
      favoritesOnly: s.filters.favoritesOnly,
      favoriteIds: s.favorites.slice()
    };
    s.catalog.pending = true;
    Render.renderCatalog();

    Api.queryCatalog(params).then(function (res) {
      if (res.status === 'stale') return;   // 慢响应晚到：直接丢弃，绝不覆盖新结果
      s.catalog.pending = false;
      if (res.status === 'ok') {
        s.catalog.projects = res.data.projects || [];
        s.catalog.articles = res.data.articles || [];
        Store.rememberProjects(s.catalog.projects);
        s.catalog.loaded = true;
        s.catalog.error = null;
      } else {
        s.catalog.error = '检索失败，请稍后重试';
        toast('检索失败，请稍后重试', 'bad');
      }
      Render.renderCatalog();
      Render.renderCompareBar();
    });
  }

  /* ================================================================== */
  /* 排期测算                                                            */
  /* ================================================================== */
  function evaluatePlan() {
    var s = Store.state;
    if (!s.bootstrap) return;
    s.planPending = true;
    Render.renderPlanResult();

    var params = {
      modeId: s.plan.modeId,
      addonIds: s.plan.addonIds.slice(),
      scaleId: s.plan.scaleId,
      startWeek: s.plan.startWeek
    };

    Api.evaluatePlan(params).then(function (res) {
      if (res.status === 'stale') return;   // 旧测算结果晚到：丢弃
      s.planPending = false;
      if (res.status === 'ok') {
        s.planResult = res.data;
      } else {
        s.planResult = null;
        toast('排期测算失败，请稍后重试', 'bad');
      }
      Render.renderPlan();
      Render.renderContactSide();
    });
  }

  /** 在 14 周档期里寻找能容纳 totalWeeks 的连续空闲周（优先向后顺延，其次向前） */
  function findFreeStart(totalWeeks, fromIndex) {
    var weeks = (Store.state.bootstrap.plannerCatalog.calendarWeeks) || [];
    function ok(i) {
      if (i < 0 || i >= weeks.length) return false;
      if (!weeks[i].selectableAsStart) return false;
      if (i + totalWeeks > weeks.length) return false;
      for (var j = i; j < i + totalWeeks; j++) if (weeks[j].busy) return false;
      return true;
    }
    for (var i = Math.max(0, fromIndex); i < weeks.length; i++) if (ok(i)) return weeks[i];
    for (var k = Math.min(fromIndex - 1, weeks.length - 1); k >= 0; k--) if (ok(k)) return weeks[k];
    return null;
  }

  function weekLabel(weekId) {
    var weeks = (Store.state.bootstrap.plannerCatalog.calendarWeeks) || [];
    for (var i = 0; i < weeks.length; i++) if (weeks[i].week === weekId) return weeks[i].label;
    return weekId;
  }

  function resolveConflict() {
    var res = Store.state.planResult;
    if (!res || !res.conflict || !res.conflict.hasConflict) return;
    var weeks = (Store.state.bootstrap.plannerCatalog.calendarWeeks) || [];
    var currentIdx = 0;
    weeks.forEach(function (w, i) { if (w.week === res.startWeek) currentIdx = i; });
    var target = findFreeStart(res.totalWeeks, currentIdx + 1);
    if (!target) {
      toast('近期 14 周内没有可容纳 ' + res.totalWeeks + ' 周的空闲窗口，请先缩短交付周期', 'warn');
      return;
    }
    Store.setPlan({ startWeek: target.week }, '顺延档期至空闲周');
    evaluatePlan();
    toast('已顺延至 ' + target.label + '（' + target.week + '），该窗口内无忙碌周次');
  }

  /* ================================================================== */
  /* 路由                                                                */
  /* ================================================================== */
  function parseHash() {
    var h = global.location.hash || '';
    var ART = '#/article/';
    var PRJ = '#/project/';
    if (h.indexOf(ART) === 0) return { name: 'article', id: decodeURIComponent(h.slice(ART.length)) };
    if (h.indexOf(PRJ) === 0) return { name: 'project', id: decodeURIComponent(h.slice(PRJ.length)) };
    if (h === '#/planner') return { name: 'planner' };
    if (h === '#/contact') return { name: 'contact' };
    if (h === '#/articles') return { name: 'articles' };
    return { name: 'catalog', id: null };
  }

  function showCatalogView() {
    document.getElementById('view-catalog').hidden = false;
    document.getElementById('view-detail').hidden = true;
  }

  function showDetailView() {
    document.getElementById('view-catalog').hidden = true;
    document.getElementById('view-detail').hidden = false;
  }

  function applyRoute(first) {
    var route = parseHash();
    var prev = Store.state.route;
    var same = prev.name === route.name && prev.id === route.id;

    Store.state.route = route;

    if (route.name === 'article' || route.name === 'project') {
      if (same && !first) return;
      Store.saveScroll('catalog', global.scrollY || global.pageYOffset || 0);
      openDetail(route.name, route.id);
      return;
    }

    showCatalogView();
    var saved = Store.readScroll('catalog');
    if (route.name === 'catalog') {
      if (saved != null && !first) {
        restoreScroll(saved);
      } else {
        global.scrollTo(0, 0);
      }
    } else if (route.name === 'planner') {
      global.requestAnimationFrame(function () { scrollToEl('planner'); });
    } else if (route.name === 'contact') {
      global.requestAnimationFrame(function () { scrollToEl('contact'); });
    } else if (route.name === 'articles') {
      global.requestAnimationFrame(function () { scrollToEl('articleList'); });
    }
  }

  /**
   * 精确恢复列表滚动高度。
   * 浏览器默认的 history 滚动恢复会与此处互相覆盖（导致列表被弹回顶部），
   * 因此全局关闭 scrollRestoration，并连续两帧写回目标高度，确保最终位置稳定。
   */
  function restoreScroll(y) {
    global.requestAnimationFrame(function () {
      global.scrollTo(0, y);
      global.requestAnimationFrame(function () { global.scrollTo(0, y); });
    });
  }

  function openDetail(type, id) {
    showDetailView();
    var d = Store.state.detail;
    d.type = type;
    d.id = id;
    d.error = null;
    d.pending = true;
    d.item = null;
    Render.renderDetail();
    Render.renderDetailError();
    global.scrollTo(0, 0);

    Api.getDetail(type, id).then(function (res) {
      if (res.status === 'stale') return;   // 快速连点上下篇时，旧详情晚到直接丢弃
      var d2 = Store.state.detail;
      d2.pending = false;
      if (res.status === 'ok') {
        d2.item = res.data.item;
        d2.error = null;
      } else {
        d2.item = null;
        d2.error = (res.error && res.error.message) || '内容加载失败，请重试';
      }
      Render.renderDetail();
      Render.renderDetailError();
      updateTocActive();
    });
  }

  /* ================================================================== */
  /* 目录高亮（长文滚动时同步目录）                                       */
  /* ================================================================== */
  var tocRaf = null;
  function updateTocActive() {
    var toc = $('articleToc');
    if (!toc || toc.hidden) return;
    var links = toc.querySelectorAll('[data-toc]');
    if (!links.length) return;
    var headings = document.querySelectorAll('#detailBody h2[id], #detailBody h3[id]');
    if (!headings.length) return;

    /* 阅读线取视口 35% 处：标题进入上部三分之一即高亮，避免目录与正文「错位」 */
    var offset = Math.max(140, Math.round(global.innerHeight * 0.35));
    var activeIndex = 0;
    for (var i = 0; i < headings.length; i++) {
      if (headings[i].getBoundingClientRect().top - offset <= 0) activeIndex = i;
      else break;
    }
    for (var j = 0; j < links.length; j++) {
      if (j === activeIndex) links[j].setAttribute('aria-current', 'true');
      else links[j].removeAttribute('aria-current');
    }
  }

  function onScroll() {
    if (tocRaf) return;
    tocRaf = global.requestAnimationFrame(function () {
      tocRaf = null;
      updateTocActive();
    });
  }

  /* ================================================================== */
  /* 咨询表单                                                            */
  /* ================================================================== */
  function contactErrors() {
    var s = Store.state;
    var name = (s.contact.name || '').trim();
    var email = (s.contact.email || '').trim();
    var message = (s.contact.message || '').trim();
    var errors = {};
    if (!name) errors.name = '请填写姓名或团队称呼。';
    else if (name.length > 60) errors.name = '姓名或团队称呼请控制在 60 字以内。';
    if (!email) errors.email = '请填写回复邮箱地址。';
    else if (!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(email)) errors.email = '邮箱格式不正确，请检查后重填。';
    if (!message) errors.message = '请填写合作需求留言。';
    else if (message.length < 10) errors.message = '合作留言至少 10 字（当前 ' + message.length + ' 字）。';
    else if (message.length > 500) errors.message = '合作留言最多 500 字（当前 ' + message.length + ' 字）。';
    return errors;
  }

  function paintFieldErrors(errors) {
    ['name', 'email', 'message'].forEach(function (field) {
      var input = field === 'name' ? $('contactName') : (field === 'email' ? $('contactEmail') : $('contactMessage'));
      var err = $('err' + field.charAt(0).toUpperCase() + field.slice(1));
      var msg = errors[field] || '';
      if (err) err.textContent = msg;
      if (input) {
        if (msg) input.setAttribute('aria-invalid', 'true');
        else input.removeAttribute('aria-invalid');
      }
    });
  }

  function setSubmitError(message, retryable, kind) {
    var st = Store.state.submit;
    st.error = message || null;
    st.retryable = !!retryable;
    Render.renderSubmitState();
    if (message) toast(message, kind || 'warn');
  }

  function updateCounter() {
    var len = ($('contactMessage').value || '').trim().length;
    $('messageCounter').textContent = len + ' / 500 字';
  }

  function submitInquiry(e) {
    if (e) e.preventDefault();
    var st = Store.state.submit;
    if (st.busy) {
      toast('咨询单正在提交中，请勿重复点击', 'warn');
      return;
    }
    var s = Store.state;
    var errors = contactErrors();
    paintFieldErrors(errors);
    if (Object.keys(errors).length) {
      setSubmitError('请先补全表单中标红的内容，再提交咨询单。', false, 'bad');
      var firstKey = Object.keys(errors)[0];
      var el = firstKey === 'name' ? $('contactName') : (firstKey === 'email' ? $('contactEmail') : $('contactMessage'));
      if (el) el.focus();
      return;
    }

    /* 排期冲突预检：避免把带冲突的方案带进正式咨询单 */
    var res = s.planResult;
    if (res && res.conflict && res.conflict.hasConflict) {
      setSubmitError('当前排期与忙碌档期冲突（' + res.conflict.message + '），请先在规划台顺延到空闲周次再提交。', false, 'bad');
      scrollToEl('planner');
      return;
    }

    st.busy = true;
    st.error = null;
    Render.renderSubmitState();

    var payload = {
      name: (s.contact.name || '').trim(),
      email: (s.contact.email || '').trim(),
      message: (s.contact.message || '').trim(),
      comparedProjectIds: s.compare.slice(),
      planSnapshot: {
        modeId: s.plan.modeId,
        addonIds: s.plan.addonIds.slice(),
        scaleId: s.plan.scaleId,
        startWeek: s.plan.startWeek
      }
    };

    Api.submitInquiry(payload).then(function (r) {
      st.busy = false;
      if (r.status === 'ok') {
        st.error = null;
        st.retryable = false;
        s.receipt = r.data;
        /* 回执与表单草稿一并留底，刷新后仍可查看回执单号与复制摘要 */
        Store.persistReceipt();
        Store.persistContact();
        Render.renderReceipt();
        Render.renderSubmitState();
        toast('咨询单已提交，回执单号 ' + r.data.inquiryId);
        var receipt = $('contactReceipt');
        if (receipt) receipt.scrollIntoView({ behavior: 'smooth', block: 'center' });
        return;
      }

      var err = r.error || {};
      var code = err.code || '';
      if (code === 'VALIDATION_ERROR') {
        var field = err.field;
        var map = { name: 'errName', email: 'errEmail', message: 'errMessage' };
        if (field && map[field]) {
          $(map[field]).textContent = err.message || '请检查该项内容。';
          var input = field === 'name' ? $('contactName') : (field === 'email' ? $('contactEmail') : $('contactMessage'));
          if (input) {
            input.setAttribute('aria-invalid', 'true');
            input.focus();
          }
        }
        setSubmitError(err.message || '表单校验未通过，请检查后重试。', false, 'bad');
      } else if (code === 'SERVICE_BUSY') {
        /* 网关瞬时繁忙：内容原样保留，按钮解锁，点一下即可重试 */
        setSubmitError(err.message || '咨询网关瞬时繁忙（503），请稍候重试。', true, 'warn');
      } else if (code === 'DUPLICATE_SUBMIT') {
        setSubmitError(err.message || '上一笔咨询请求仍在处理中，请勿重复提交。', true, 'warn');
      } else if (code === 'SCHEDULE_CONFLICT') {
        setSubmitError(err.message || '提交被拦截：排期仍存在冲突，请先调整档期。', false, 'bad');
        scrollToEl('planner');
      } else {
        setSubmitError((err.message || '提交失败，请稍后重试。'), true, 'bad');
      }
      Render.renderSubmitState();
    });
  }

  function copyReceipt() {
    var r = Store.state.receipt;
    if (!r) return;
    var text = r.formattedSummary || '';
    var flag = $('copyFlag');
    function done(ok) {
      flag.textContent = ok ? '已复制 ✓' : '复制失败，请手动选择摘要文本';
      flag.style.color = ok ? 'var(--accent)' : 'var(--danger)';
      global.setTimeout(function () {
        flag.textContent = '';
        flag.style.color = '';
      }, 1400);
    }
    function legacyCopy() {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', 'readonly');
      ta.style.position = 'fixed';
      ta.style.top = '-1000px';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      ta.setSelectionRange(0, text.length);
      var ok = false;
      try { ok = document.execCommand('copy'); } catch (err) { ok = false; }
      document.body.removeChild(ta);
      return ok;
    }
    if (global.navigator && global.navigator.clipboard && global.navigator.clipboard.writeText) {
      global.navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(legacyCopy()); });
    } else {
      done(legacyCopy());
    }
  }

  /* ================================================================== */
  /* 方案带入（不破坏访客已写内容）                                       */
  /* ================================================================== */
  function applyPlanToContact() {
    var s = Store.state;
    var res = s.planResult;
    if (!res) {
      toast('测算尚未完成，请稍候再带入', 'warn');
      return;
    }
    if (res.conflict && res.conflict.hasConflict) {
      setSubmitError('当前方案存在档期冲突，已阻止带入正式咨询单。请先在规划台顺延到空闲周次。', false, 'bad');
      toast('存在档期冲突，已阻止带入咨询单', 'warn');
      scrollToEl('planner');
      return;
    }

    var titles = s.compare.map(function (id) {
      var p = Render.projectById(id);
      return p ? p.title : id;
    });

    var block = '【已带入的合作方案】\n' +
      '合作模式：' + res.modeLabel + '\n' +
      '期望启动：' + res.startWeekLabel + '（' + res.startWeek + '），共 ' + res.totalWeeks + ' 周\n' +
      '参考预算：' + res.budgetMinK + 'k–' + res.budgetMaxK + 'k\n' +
      '参考对比项目：' + (titles.length ? titles.join('、') : '（未选择）');

    var ta = $('contactMessage');
    var current = ta.value || '';
    var prev = s.contact.appliedBlock;
    var base = current;
    if (prev && current.indexOf(prev) !== -1) {
      /* 只替换上一次由本功能写入的片段，访客自己敲的内容一律原样保留 */
      base = current.split(prev).join('').replace(/\n{3,}/g, '\n\n').replace(/^\n+/, '').replace(/\s+$/, '');
    }
    ta.value = base ? base + '\n\n' + block : block;

    s.contact.message = ta.value;
    s.contact.appliedBlock = block;
    s.contact.appliedMeta = {
      modeLabel: res.modeLabel,
      startWeekLabel: res.startWeekLabel,
      totalWeeks: res.totalWeeks,
      budgetMinK: res.budgetMinK,
      budgetMaxK: res.budgetMaxK,
      projectTitles: titles
    };
    Store.persistContact();
    Render.renderApplied();
    updateCounter();
    toast('已带入排期方案' + (titles.length ? ' 与 ' + titles.length + ' 个对比项目' : '') + '，留言内容未覆盖');
  }

  function removeApplied() {
    var s = Store.state;
    var ta = $('contactMessage');
    if (s.contact.appliedBlock && ta.value.indexOf(s.contact.appliedBlock) !== -1) {
      ta.value = ta.value.split(s.contact.appliedBlock).join('').replace(/\n{3,}/g, '\n\n').replace(/^\n+/, '').replace(/\s+$/, '');
      s.contact.message = ta.value;
    }
    s.contact.appliedBlock = null;
    s.contact.appliedMeta = null;
    Store.persistContact();
    Render.renderApplied();
    updateCounter();
  }

  /* ================================================================== */
  /* 对比面板                                                            */
  /* ================================================================== */
  function openCompareModal() {
    var root = $('compareModal');
    lastFocused = document.activeElement;
    root.hidden = false;
    Render.renderComparePanel();
    var panel = $('comparePanel');
    var closeBtn = $('compareClose');
    if (closeBtn) closeBtn.focus();
    else if (panel) panel.focus();
    document.documentElement.classList.add('modal-open');
  }

  function closeCompareModal() {
    var root = $('compareModal');
    if (root.hidden) return;
    root.hidden = true;
    document.documentElement.classList.remove('modal-open');
    if (lastFocused && typeof lastFocused.focus === 'function') lastFocused.focus({ preventScroll: true });
    lastFocused = null;
  }

  function modalFocusables() {
    var panel = $('comparePanel');
    if (!panel) return [];
    return Array.prototype.slice.call(
      panel.querySelectorAll('a[href], button:not([disabled]), input, select, textarea, [tabindex]:not([tabindex="-1"])')
    ).filter(function (node) {
      return node.offsetParent !== null || node.getClientRects().length > 0;
    });
  }

  /* ================================================================== */
  /* 事件装配                                                            */
  /* ================================================================== */
  function bindEvents() {
    /* ---- 主题 ---- */
    $('themeToggle').addEventListener('click', function () {
      var next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', next);
      Store.state.theme = next;
      Store.persistTheme(next);
      Render.renderTheme();
    });

    /* ---- 搜索：中文输入法合成期间不触发检索 ---- */
    var input = $('searchInput');
    input.addEventListener('compositionstart', function () { composing = true; });
    input.addEventListener('compositionend', function () {
      composing = false;
      Store.state.filters.query = input.value;
      Store.persistFilters();
      $('searchClear').hidden = !input.value;
      scheduleQuery(0);
    });
    input.addEventListener('input', function () {
      Store.state.filters.query = input.value;
      Store.persistFilters();
      $('searchClear').hidden = !input.value;
      if (composing) return;            // 合成中：等 compositionend 再检索，避免拼音半截乱搜
      scheduleQuery();
    });
    input.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') {
        e.preventDefault();
        scheduleQuery(0);
      }
    });

    $('searchClear').addEventListener('click', function () {
      input.value = '';
      Store.state.filters.query = '';
      Store.persistFilters();
      $('searchClear').hidden = true;
      scheduleQuery(0);
      input.focus();
    });

    $('emptyClear').addEventListener('click', function () {
      input.value = '';
      Store.state.filters.query = '';
      Store.state.filters.category = 'all';
      Store.state.filters.favoritesOnly = false;
      Store.state.filters.sortBy = 'featured';
      Store.persistFilters();
      $('searchClear').hidden = true;
      Render.renderFilters();
      scheduleQuery(0);
      toast('已清空全部筛选条件');
    });

    $('emptyResetSort').addEventListener('click', function () {
      Store.state.filters.sortBy = 'featured';
      Store.persistFilters();
      Render.renderFilters();
      scheduleQuery(0);
    });

    /* ---- 筛选与排序 ---- */
    $('categoryFilter').addEventListener('click', function (e) {
      var btn = e.target.closest('[data-category]');
      if (!btn) return;
      var focusSnap = captureFocus();
      Store.state.filters.category = btn.getAttribute('data-category');
      Store.persistFilters();
      Render.renderFilters();
      scheduleQuery(0);
      restoreFocus(focusSnap);
    });

    $('favoriteFilter').addEventListener('click', function () {
      Store.state.filters.favoritesOnly = !Store.state.filters.favoritesOnly;
      Store.persistFilters();
      Render.renderFilters();
      scheduleQuery(0);
    });

    $('sortControl').addEventListener('change', function (e) {
      Store.state.filters.sortBy = e.target.value;
      Store.persistFilters();
      scheduleQuery(0);
    });

    /* ---- 目录委托：卡片按钮 ---- */
    document.addEventListener('click', function (e) {
      var t = e.target;

      var openProject = t.closest('[data-testid="project-open"]');
      if (openProject) {
        e.preventDefault();
        location.hash = '#/project/' + encodeURIComponent(openProject.getAttribute('data-id'));
        return;
      }
      var openArticle = t.closest('[data-testid="article-open"]');
      if (openArticle) {
        e.preventDefault();
        location.hash = '#/article/' + encodeURIComponent(openArticle.getAttribute('data-id'));
        return;
      }
      var favBtn = t.closest('[data-testid="favorite-btn"]');
      if (favBtn) {
        e.preventDefault();
        var fid = favBtn.getAttribute('data-id');
        var now = Store.toggleFavorite(fid);
        withFocus(function () {
          Render.renderCatalog();
          Render.renderHistoryButtons();
        });
        if (Store.state.filters.favoritesOnly) scheduleQuery(0);
        toast(now ? '已收藏该方案' : '已取消收藏');
        return;
      }
      var cmpBtn = t.closest('[data-testid="compare-toggle"]');
      if (cmpBtn) {
        e.preventDefault();
        var cid = cmpBtn.getAttribute('data-id');
        var res = Store.toggleCompare(cid);
        if (!res.ok) {
          toast('对比篮最多同时放入 3 份方案，请先移除一份', 'warn');
          return;
        }
        withFocus(function () {
          Render.renderCatalog();
          Render.renderCompareBar();
          Render.renderHistoryButtons();
        });
        /* 勾选对比项不自动弹层：避免遮挡列表，也避免打断连续勾选 */
        return;
      }
      var removeChip = t.closest('[data-remove]');
      if (removeChip) {
        e.preventDefault();
        Store.toggleCompare(removeChip.getAttribute('data-remove'));
        Render.renderCatalog();
        Render.renderCompareBar();
        Render.renderHistoryButtons();
        return;
      }
      if (t.closest('[data-testid="compare-clear"]')) {
        e.preventDefault();
        Store.clearCompare();
        Render.renderCatalog();
        Render.renderCompareBar();
        Render.renderHistoryButtons();
        toast('已清空对比篮');
        return;
      }
      if (t.closest('[data-testid="compare-open"]')) {
        e.preventDefault();
        openCompareModal();
        return;
      }
      if (t.closest('[data-testid="compare-close"]')) {
        e.preventDefault();
        closeCompareModal();
        return;
      }
      var suggest = t.closest('[data-suggest]');
      if (suggest) {
        e.preventDefault();
        input.value = suggest.getAttribute('data-suggest');
        Store.state.filters.query = input.value;
        Store.persistFilters();
        $('searchClear').hidden = false;
        scheduleQuery(0);
        return;
      }
      var tocLink = t.closest('[data-toc]');
      if (tocLink) {
        e.preventDefault();
        var target = document.getElementById(tocLink.getAttribute('data-toc'));
        if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
        return;
      }
      if (t.closest('#detailBack')) {
        e.preventDefault();
        backToList();
        return;
      }
      if (t.closest('#articlePrev') || t.closest('#articleNext')) {
        e.preventDefault();
        var btn = t.closest('#articlePrev') ? $('articlePrev') : $('articleNext');
        var nextId = btn && btn.dataset.id;
        if (nextId) location.hash = '#/article/' + encodeURIComponent(nextId);
        return;
      }
      if (t.closest('#detailRetry')) {
        e.preventDefault();
        var d = Store.state.detail;
        if (d.type && d.id) openDetail(d.type, d.id);
        return;
      }
      if (t.closest('[data-testid="contact-retry"]')) {
        e.preventDefault();
        submitInquiry();
        return;
      }
    });

    /* ---- 目录跳转（hash 路由不能被目录锚点劫持） ---- */
    document.addEventListener('click', function (e) {
      var a = e.target.closest('a[href="#"]');
      if (a && a.hasAttribute('data-toc')) e.preventDefault();
    });

    /* ---- 排期控件 ---- */
    $('modeGroup').addEventListener('click', function (e) {
      var btn = e.target.closest('[data-mode]');
      if (!btn) return;
      Store.setPlan({ modeId: btn.getAttribute('data-mode') }, '切换合作模式');
      Render.renderHistoryButtons();
      evaluatePlan();
    });

    $('addonGroup').addEventListener('click', function (e) {
      var btn = e.target.closest('[data-addon]');
      if (!btn) return;
      var id = btn.getAttribute('data-addon');
      var list = Store.state.plan.addonIds.slice();
      var idx = list.indexOf(id);
      if (idx === -1) list.push(id); else list.splice(idx, 1);
      Store.setPlan({ addonIds: list }, idx === -1 ? '叠加交付模块' : '移除交付模块');
      Render.renderHistoryButtons();
      evaluatePlan();
    });

    $('scaleSelect').addEventListener('change', function (e) {
      Store.setPlan({ scaleId: e.target.value }, '调整业务规模');
      Render.renderHistoryButtons();
      evaluatePlan();
    });

    $('weekPicker').addEventListener('click', function (e) {
      var btn = e.target.closest('[data-week]');
      if (!btn) return;
      Store.setPlan({ startWeek: btn.getAttribute('data-week') }, '调整期望启动周');
      Render.renderHistoryButtons();
      evaluatePlan();
    });

    $('resetBtn').addEventListener('click', function () {
      var d = Store.state.bootstrap.defaultPlan;
      Store.setPlan({
        modeId: d.modeId,
        addonIds: (d.addonIds || []).slice(),
        scaleId: d.scaleId,
        startWeek: d.startWeek
      }, '重置测算配置');
      Render.renderHistoryButtons();
      evaluatePlan();
      toast('已重置为默认测算配置');
    });

    $('resolveConflictBtn').addEventListener('click', function () {
      resolveConflict();
    });

    $('applyBtn').addEventListener('click', function () {
      applyPlanToContact();
    });

    /* ---- 咨询表单 ---- */
    $('contactForm').addEventListener('submit', function (e) { submitInquiry(e); });

    ['contactName', 'contactEmail', 'contactMessage'].forEach(function (id) {
      var node = $(id);
      node.addEventListener('input', function () {
        var field = id === 'contactName' ? 'name' : (id === 'contactEmail' ? 'email' : 'message');
        Store.state.contact[field] = node.value;
        Store.persistContact();
        if (field === 'message') updateCounter();
        /* 单字段改对即刻消错 */
        var errEl = $('err' + field.charAt(0).toUpperCase() + field.slice(1));
        if (errEl && errEl.textContent) {
          var errors = contactErrors();
          paintFieldErrors(errors);
          if (!errors[field]) {
            var st = Store.state.submit;
            if (st.error && st.error.indexOf('请先补全表单中标红的内容') === 0) {
              st.error = null;
              Render.renderSubmitState();
            }
          }
        }
      });
    });

    $('clearAppliedBtn').addEventListener('click', function () { removeApplied(); });
    $('copyBtn').addEventListener('click', function () { copyReceipt(); });

    /* ---- 撤销 / 重做 ---- */
    $('undoBtn').addEventListener('click', function () {
      var entry = Store.undo();
      if (!entry) return;
      afterWorkbenchChange('已撤销：' + entry.label);
    });
    $('redoBtn').addEventListener('click', function () {
      var entry = Store.redo();
      if (!entry) return;
      afterWorkbenchChange('已重做：' + entry.label);
    });

    /* ---- 键盘快捷键（绝不劫持输入框内的原生撤销） ---- */
    document.addEventListener('keydown', function (e) {
      var t = e.target;
      var editable = t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable);
      var mod = e.ctrlKey || e.metaKey;

      if (e.key === 'Escape') {
        if (!$('compareModal').hidden) {
          closeCompareModal();
          return;
        }
      }

      if (mod && (e.key === 'z' || e.key === 'Z')) {
        if (editable) return;                 // 输入框里的 Ctrl+Z 归浏览器原生撤销
        e.preventDefault();
        if (e.shiftKey) {
          var r = Store.redo();
          if (r) afterWorkbenchChange('已重做：' + r.label);
        } else {
          var u = Store.undo();
          if (u) afterWorkbenchChange('已撤销：' + u.label);
        }
        return;
      }
      if (mod && (e.key === 'y' || e.key === 'Y')) {
        if (editable) return;
        e.preventDefault();
        var r2 = Store.redo();
        if (r2) afterWorkbenchChange('已重做：' + r2.label);
      }
    });

    /* ---- 弹窗焦点锁 ---- */
    $('comparePanel').addEventListener('keydown', function (e) {
      if (e.key !== 'Tab') return;
      var items = modalFocusables();
      if (!items.length) return;
      var first = items[0];
      var last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    });

    $('compareBackdrop').addEventListener('click', function () { closeCompareModal(); });

    /* ---- 路由与滚动 ---- */
    global.addEventListener('hashchange', function () { applyRoute(false); });
    global.addEventListener('scroll', onScroll, { passive: true });
    global.addEventListener('beforeunload', function () { Api.abortAll(); });

    /* ---- 品牌链接回到顶部 ---- */
    $('brandLink').addEventListener('click', function () {
      global.setTimeout(function () { global.scrollTo(0, 0); }, 0);
    });
  }

  /** 工作台状态（对比篮 / 排期 / 收藏）变化后的统一刷新 */
  function afterWorkbenchChange(message) {
    Render.renderCatalog();
    Render.renderCompareBar();
    Render.renderPlanControls();
    Render.renderHistoryButtons();
    Render.renderContactSide();
    evaluatePlan();
    if (message) toast(message);
  }

  /**
   * 「返回列表」始终确定地回到目录视图。
   * 用 replaceState 就地改写当前历史条目（不追加新条目，也不受刷新后
   * 历史深度失效的影响），再手动同步视图；replaceState 不触发 hashchange，
   * 故此处显式调用 applyRoute。若运行环境禁用 replaceState，则退化为改写地址栏。
   */
  function backToList() {
    var hash = '#/';
    var replaced = false;
    try {
      global.history.replaceState(null, '', hash);
      replaced = true;
    } catch (e) {
      replaced = false;
    }
    if (replaced) {
      applyRoute(false);
    } else {
      location.hash = hash;
    }
  }

  /* ================================================================== */
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () {
      try { if ('scrollRestoration' in global.history) global.history.scrollRestoration = 'manual'; } catch (e) {}
      bindEvents();
      boot();
    });
  } else {
    try { if ('scrollRestoration' in global.history) global.history.scrollRestoration = 'manual'; } catch (e) {}
    bindEvents();
    boot();
  }
})(window);

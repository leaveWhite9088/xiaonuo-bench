/* view-planner.js — 排期规划台：模式/模块/规模/启动周配置、14 周档期条、测算结果、里程碑与冲突顺延 */
(function (LC) {
  'use strict';
  const { $, $$, esc, icon, money, paint, Toast, flash } = LC.core;
  const store = LC.store;
  const state = store.state;

  const el = {};
  const cat = () => store.rt.boot.plannerCatalog;
  const weekLabel = (week) => { const w = cat().calendarWeeks.find((x) => x.week === week); return w ? w.label : week; };
  let loading = false;
  let failed = false;

  function renderControls() {
    const { modes, addons, scales, calendarWeeks } = cat();
    $('#est-types').innerHTML = modes.map((m) => `
      <label class="opt opt--mode">
        <input type="radio" name="mode" value="${esc(m.id)}" data-testid="est-type" />
        <span class="opt__body">
          <span class="opt__title">${esc(m.label)}</span>
          <span class="opt__meta"><span>基础 ${m.baseWeeks} 周</span><b>${money(m.baseMinK)}–${money(m.baseMaxK)}</b></span>
          <span class="opt__desc">${esc(m.description)}</span>
        </span>
      </label>`).join('');
    $('#est-addons').innerHTML = addons.map((a) => `
      <label class="opt opt--check">
        <input type="checkbox" value="${esc(a.id)}" data-testid="est-addon" />
        <span class="opt__body">
          <span class="opt__title">${esc(a.label)}</span>
          <span class="opt__meta"><span>+${a.addWeeks} 周</span><b>+${money(a.addMinK)}–${money(a.addMaxK)}</b></span>
        </span>
        <span class="opt__tick" aria-hidden="true">${icon('check')}</span>
      </label>`).join('');
    el.scale.innerHTML = scales.map((s) => `<option value="${esc(s.id)}">${esc(s.label)}</option>`).join('');
    el.week.innerHTML = calendarWeeks.filter((w) => w.selectableAsStart).map((w) => `<option value="${esc(w.week)}">${esc(w.label)}</option>`).join('');
    el.scale.disabled = false;
    el.week.disabled = false;
    syncControls();
  }

  function syncControls() {
    $$('input[name="mode"]', el.types).forEach((i) => { i.checked = i.value === state.plan.modeId; });
    $$('input[type="checkbox"]', el.addons).forEach((i) => { i.checked = state.plan.addonIds.includes(i.value); });
    el.scale.value = state.plan.scaleId;
    el.week.value = state.plan.startWeek;
    const s = cat().scales.find((x) => x.id === state.plan.scaleId);
    el.scaleHint.textContent = s ? `${s.label}：周期 ${s.weekDelta ? '+' + s.weekDelta : '不变'} · 预算系数 ×${s.priceMultiplier}` : '';
    renderCalendar();
  }

  /** 14 周忙闲档期条：空闲 / 已约满 / 本方案占用 / 冲突周 / 超出窗口，点击可设为启动周 */
  function renderCalendar() {
    const weeks = cat().calendarWeeks;
    const start = weeks.findIndex((w) => w.week === state.plan.startWeek);
    const total = store.rt.plan ? store.rt.plan.totalWeeks : 0;
    const extra = Math.max(0, start + total - weeks.length);
    const cells = weeks.map((w, i) => {
      const inSpan = i >= start && i < start + total;
      const conflict = inSpan && w.busy;
      const cls = ['cal__cell', w.busy ? 'is-busy' : '', inSpan ? 'is-span' : '', i === start ? 'is-start' : '', conflict ? 'is-conflict' : ''].join(' ');
      const cut = w.label.indexOf('第');
      const inner = `<span class="cal__month">${esc(w.label.slice(0, cut))}</span><span class="cal__week">${esc(w.label.slice(cut))}</span>`
        + (conflict ? `<i class="cal__flag">${icon('alert')}</i>` : '');
      const tip = `${w.label} · ${w.busy ? w.busyReason : '空闲'}${w.selectableAsStart ? '' : ' · 暂不开放启动'}`;
      return w.selectableAsStart
        ? `<button type="button" class="${cls}" data-action="set-week" data-week="${esc(w.week)}" aria-pressed="${i === start}" aria-label="${esc(tip)}" title="${esc(tip)}">${inner}</button>`
        : `<div class="${cls}" title="${esc(tip)}">${inner}</div>`;
    });
    for (let k = 0; k < extra; k++) {
      cells.push(`<div class="cal__cell is-out" title="超出近期开放排期窗口"><span class="cal__month">顺延</span><span class="cal__week">第${weeks.length - start + k + 1}周</span></div>`);
    }
    el.cal.innerHTML = cells.join('');
    el.cal.classList.toggle('is-pending', loading);
    el.hint.textContent = start < 0 ? ''
      : extra > 0 ? `本方案自 ${weekLabel(state.plan.startWeek)} 起共 ${total} 周，已超出近 14 周开放窗口，请改选更早的启动周或缩短周期。`
        : '点击任一周次可直接设为启动周；虚线框的周次暂不开放启动。';
  }

  function conflictHtml(c, feasible) {
    return `<div class="alert alert--warn">
      <p class="alert__title">${icon('alert')}忙碌周冲突</p>
      <ul class="alert__list">${c.busyWeeks.map((b) => `<li><b>${esc(b.label)}</b>${esc(b.reason)}</li>`).join('')}</ul>
      ${feasible
        ? `<button type="button" class="btn btn--warn" data-action="shift-plan">${icon('skip')}${feasible.earlier ? '调整到' : '一键顺延到'} ${esc(feasible.week.label)} 启动</button>
           <p class="alert__note">${feasible.earlier ? '这是离当前选择最近的空闲档期。' : `顺延后自 ${esc(feasible.week.label)} 起连续 ${store.rt.plan.totalWeeks} 周空闲，无需改动合作范围。`}</p>`
        : '<p class="alert__note">近 14 周内没有能完整容纳该周期的连续空闲档期，可减少附加模块、改选更轻的规模，或换个启动周。</p>'}
    </div>`;
  }

  function renderResult() {
    const p = store.rt.plan;
    el.result.classList.toggle('is-loading', loading);
    const failedNote = failed ? `<div class="alert alert--danger"><p class="alert__title">${icon('alert')}本次测算没有返回结果</p>
      <p class="alert__note">已保留上一次的测算数字，配置不会被清空。</p>
      <button type="button" class="btn btn--ghost btn--sm" data-action="retry-plan">${icon('reset')}重试测算</button></div>` : '';
    if (!p) {
      el.result.innerHTML = failedNote || '<span class="sk sk--line"></span><span class="sk sk--budget"></span><span class="sk sk--line"></span><span class="sk sk--line"></span>';
      renderMini();
      return;
    }
    const c = p.conflict;
    const feasible = c.hasConflict ? store.findFeasibleStart() : null;
    paint(el.result, `
      <p class="result__status ${c.hasConflict ? 'is-warn' : 'is-ok'}">${icon(c.hasConflict ? 'alert' : 'check')}${c.hasConflict ? `档期冲突 · 撞上 ${c.busyWeeks.length} 个忙碌周` : '档期可行，无冲突'}</p>
      <p class="result__budget"><b>${money(p.budgetMinK)}</b><span>–</span><b>${money(p.budgetMaxK)}</b></p>
      <p class="result__cap">参考预算区间 · 演示测算</p>
      <dl class="result__facts">
        <div><dt>总周期</dt><dd>${p.totalWeeks} 周</dd></div>
        <div><dt>启动</dt><dd>${esc(p.startWeekLabel)}</dd></div>
        <div><dt>收尾</dt><dd>${esc(p.endWeekLabel)}</dd></div>
      </dl>
      <p class="result__plan">${esc(p.modeLabel)}${p.addonLabels.length ? ` + ${p.addonLabels.length} 个模块` : ''} · ${esc(p.scaleLabel)}</p>
      ${c.hasConflict ? conflictHtml(c, feasible) : ''}
      <p class="result__pending" role="status">${loading ? '正在重新测算…' : ''}</p>${failedNote}`);
    renderMini();
  }

  /** 单列布局下的吸顶测算速览：调上方控件时也能即时看到预算、周期与档期状态 */
  function renderMini() {
    const p = store.rt.plan;
    if (!p) { el.mini.innerHTML = ''; return; }
    const has = p.conflict.hasConflict;
    el.mini.innerHTML = `<b>${money(p.budgetMinK)}–${money(p.budgetMaxK)}</b><span>共 ${p.totalWeeks} 周 · ${esc(p.startWeekLabel)}起</span>
      <em class="${has ? 'is-warn' : 'is-ok'}">${icon(has ? 'alert' : 'check')}${has ? '档期冲突' : '档期可行'}</em>`;
  }

  function renderMilestones() {
    const p = store.rt.plan;
    if (!p) { el.milestones.innerHTML = '<li class="ms ms--sk"><span class="sk sk--line"></span></li>'; return; }
    const weeks = cat().calendarWeeks;
    const start = weeks.findIndex((w) => w.week === p.startWeek);
    let offset = 0;
    el.milestones.innerHTML = p.milestones.map((m) => {
      const hits = weeks.slice(start + offset, start + offset + m.weeks).filter((w) => w.busy).map((w) => w.label);
      offset += m.weeks;
      return `<li class="ms${hits.length ? ' is-conflict' : ''}">
        <span class="ms__phase">${esc(m.phase)}</span>
        <div class="ms__body">
          <p class="ms__title">${esc(m.title)}</p>
          <p class="ms__when">${icon('clock')}${esc(m.weekRangeLabel)}<i>·</i>${m.weeks} 周</p>
          <p class="ms__deli">${esc(m.deliverable)}</p>
          ${hits.length ? `<p class="ms__warn">${icon('alert')}含忙碌周：${esc(hits.join('、'))}</p>` : ''}
        </div>
      </li>`;
    }).join('');
  }

  /** 排期带冲突时却点了“带入”：把视线引回冲突提示与顺延按钮 */
  function revealConflict() {
    el.result.scrollIntoView({ block: 'center' });
    flash(el.result);
  }

  const defaultPlan = () => ({ ...store.rt.boot.defaultPlan, addonIds: [...store.rt.boot.defaultPlan.addonIds] });

  function init() {
    el.types = $('#est-types');
    el.addons = $('#est-addons');
    el.scale = $('#est-scale');
    el.week = $('#est-start-week');
    el.scaleHint = $('#scale-hint');
    el.cal = $('#cal-grid');
    el.hint = $('#cal-hint');
    el.result = $('#est-result');
    el.milestones = $('#est-milestones');
    el.mini = $('#est-mini');

    el.types.addEventListener('change', (e) => {
      const m = cat().modes.find((x) => x.id === e.target.value);
      if (m) store.setPlan(`合作模式改为「${m.label}」`, { modeId: m.id });
    });
    el.addons.addEventListener('change', (e) => {
      const a = cat().addons.find((x) => x.id === e.target.value);
      if (!a) return;
      const has = state.plan.addonIds.includes(a.id);
      store.setPlan(`${has ? '取消' : '勾选'}交付模块「${a.label}」`, { addonIds: has ? state.plan.addonIds.filter((id) => id !== a.id) : [...state.plan.addonIds, a.id] });
    });
    el.scale.addEventListener('change', () => {
      const s = cat().scales.find((x) => x.id === el.scale.value);
      if (s) store.setPlan(`业务规模改为「${s.label}」`, { scaleId: s.id });
    });
    el.week.addEventListener('change', () => {
      if (cat().calendarWeeks.some((w) => w.week === el.week.value)) store.setPlan(`期望启动周改为「${weekLabel(el.week.value)}」`, { startWeek: el.week.value });
    });

    LC.action('set-week', (btn) => store.setPlan(`期望启动周改为「${weekLabel(btn.dataset.week)}」`, { startWeek: btn.dataset.week }));
    LC.action('shift-plan', () => {
      const f = store.findFeasibleStart();
      if (!f) return;
      store.setPlan(`${f.earlier ? '排期提前至' : '排期顺延至'}「${f.week.label}」`, { startWeek: f.week.week });
      Toast.show(`已${f.earlier ? '调整' : '顺延'}到 ${f.week.label} 启动，共 ${store.rt.plan.totalWeeks} 周，档期无冲突`, 'ok');
    });
    LC.action('reset-plan', () => {
      if (store.commit('重置测算配置', { plan: defaultPlan() })) Toast.show('已重置为默认测算配置', 'ok');
      else Toast.show('当前已是默认测算配置');
    });

    store.on('plan:loading', () => { loading = true; failed = false; renderCalendar(); renderResult(); });
    store.on('plan:data', () => { loading = false; renderResult(); renderMilestones(); renderCalendar(); });
    store.on('plan:error', () => { loading = false; failed = true; renderResult(); });
    LC.action('retry-plan', () => store.evaluate());
    LC.action('show-result', () => { el.result.scrollIntoView({ block: 'start' }); el.result.focus({ preventScroll: true }); });
  }

  LC.views = LC.views || {};
  LC.views.planner = { init, renderControls, syncControls, renderResult, renderMilestones, revealConflict };
})(window.LC = window.LC || {});

/* view-contact.js — 合作咨询：字段即时校验、方案非破坏合并进留言、提交防连点与瞬时繁忙恢复、回执复制 */
(function (LC) {
  'use strict';
  const { $, esc, icon, money, paint, Toast, copyText, flash } = LC.core;
  const store = LC.store;
  const state = store.state;

  const FIELDS = ['name', 'email', 'message'];
  const MIN = 10;
  const LIMIT = 500;
  const MARK = '【意向方案】'; // 带入留言的方案摘要行的固定开头，重复带入时只替换这一行
  const el = {};
  const errors = {};
  const touched = {};
  let errorField = null; // 表单级红条所针对的字段；该字段一改对就撤掉红条
  let retrying = false;
  let copyTimer = 0;

  /* 与接口契约保持一致的本地预校验规则 */
  const RULES = {
    name: (v) => { const s = v.trim(); return !s ? '请填写姓名或团队称呼。' : s.length > 60 ? '姓名请控制在 60 字以内。' : ''; },
    email: (v) => (/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(v.trim()) ? '' : '请填写格式正确的回复邮箱，例如 name@example.com。'),
    message: (v) => {
      const n = v.trim().length;
      return n < MIN ? `留言至少 ${MIN} 字，还需补充 ${MIN - n} 字。` : n > LIMIT ? `留言不能超过 ${LIMIT} 字，当前超出 ${n - LIMIT} 字。` : '';
    },
  };

  function renderStatic() {
    const { profile } = store.rt.boot;
    const mail = $('#contact-mailto');
    mail.textContent = profile.contactEmail;
    mail.href = 'mailto:' + profile.contactEmail;
    $('#contact-mail-note').textContent = profile.contactEmailNote;
    $('#contact-location').textContent = profile.location;
    FIELDS.forEach((f) => { el[f].value = state.form[f]; });
    syncCount();
    renderAttached();
  }

  /* ---------- 校验：提交后才亮出字段错误，一旦改对立即消掉 ---------- */
  function paintField(f) {
    const msg = touched[f] ? errors[f] || '' : '';
    const box = $(`#err-${f}`);
    box.textContent = msg;
    box.hidden = !msg;
    el[f].setAttribute('aria-invalid', String(Boolean(msg)));
  }
  function revalidate(f) {
    const msg = RULES[f](el[f].value);
    if (msg) errors[f] = msg; else delete errors[f];
    paintField(f);
    if (errorField === f && !msg) hideFormError();
  }
  function hideFormError() {
    errorField = null;
    el.error.hidden = true;
  }
  function showFormError(tone, message, field, action) {
    errorField = field;
    el.error.className = `alert alert--inline alert--${tone}`;
    el.error.innerHTML = `${icon('alert')}<span>${esc(message)}</span>${action || ''}`;
    el.error.hidden = false;
  }
  const syncCount = () => {
    const n = state.form.message.trim().length;
    el.count.textContent = `${n} / ${LIMIT}`;
    el.count.classList.toggle('is-over', n > LIMIT);
  };

  /* ---------- 带入：只追加/替换「意向方案」一行，绝不覆盖访客写下的内容 ---------- */
  function mergeLine(msg, line) {
    const at = msg.indexOf(MARK);
    if (at < 0) return { text: msg.trim() ? `${msg.replace(/\s+$/, '')}\n\n${line}` : line, replaced: false };
    const end = msg.indexOf('\n', at);
    return { text: msg.slice(0, at) + line + (end < 0 ? '' : msg.slice(end)), replaced: true };
  }

  function renderAttached() {
    const a = state.applied;
    el.attached.hidden = !a;
    if (!a) return;
    const titles = a.comparedIds.map((id) => { const p = store.proj(id); return p ? p.title : id; });
    paint(el.attached, `
      <p class="attached__head">${icon('compare')}<b>将随咨询单一并提交</b><button type="button" class="linkbtn" data-action="detach">移除</button></p>
      <ul class="attached__list">
        <li><span>对比项目</span>${titles.length ? `共 ${titles.length} 份：${esc(titles.join(' / '))}` : '<em>对比篮为空，仅带入排期方案</em>'}</li>
        <li><span>排期方案</span>${esc(a.summary)}</li>
      </ul>
      ${a.signature !== store.signature() ? `<p class="attached__stale">${icon('alert')}工作台里的方案已有调整<button type="button" class="linkbtn" data-action="apply-plan">更新带入</button></p>` : ''}`);
  }

  async function applyPlan() {
    const plan = await store.settledPlan(); // 等最新一次测算落定，避免带入过期报价
    if (!plan) return;
    if (plan.conflict.hasConflict) {
      Toast.show('当前排期撞上忙碌周，请先顺延到空闲档期再带入', 'warn');
      LC.views.planner.revealConflict();
      return;
    }
    const comparedIds = [...state.compare];
    const summary = `${plan.modeLabel} · ${plan.startWeekLabel}启动，共 ${plan.totalWeeks} 周，参考预算 ${money(plan.budgetMinK)}–${money(plan.budgetMaxK)}`;
    const names = comparedIds.map((id) => { const p = store.proj(id); return p ? p.title : id; });
    const line = MARK + (names.length ? `参考对比：${names.join(' / ')}；` : '') + summary;
    store.setApplied({ signature: store.signature(), comparedIds, planSnapshot: { ...state.plan }, summary, line });
    const merged = mergeLine(state.form.message, line);
    const fits = merged.text.trim().length <= LIMIT;
    if (fits) {
      store.setField('message', merged.text);
      el.message.value = merged.text;
      revalidate('message');
      syncCount();
    }
    renderAttached();
    el.form.scrollIntoView({ block: 'start' });
    flash(el.message);
    Toast.show(fits
      ? (merged.replaced ? '已更新留言中的意向方案，你写的内容保持不变' : '已把对比项目与排期方案追加到留言末尾')
      : '方案已作为附件带入；留言接近字数上限，未再追加摘要', fits ? 'ok' : 'warn');
  }

  function detach() {
    const a = state.applied;
    const at = a ? state.form.message.indexOf(a.line) : -1;
    if (at > -1) { // 那一行原样未动才一并撤掉；访客改写过的文字不碰
      const next = (state.form.message.slice(0, at) + state.form.message.slice(at + a.line.length)).replace(/\n{3,}/g, '\n\n').replace(/^\n+/, '');
      store.setField('message', next);
      el.message.value = next;
      revalidate('message');
      syncCount();
    }
    store.setApplied(null);
    renderAttached();
  }

  /* ---------- 提交 ---------- */
  /** 提交按钮的三态文案：仅在途锁定；503 之后变为“重试提交”，成功后恢复 */
  function syncSubmit() {
    const on = store.rt.submitting;
    el.submit.disabled = on;
    el.submit.setAttribute('aria-busy', String(on));
    $('span', el.submit).textContent = on ? '提交中…' : retrying ? '重试提交' : '提交合作咨询单';
  }

  async function onSubmit(e) {
    e.preventDefault();
    if (store.rt.submitting) return;
    FIELDS.forEach((f) => { touched[f] = true; revalidate(f); });
    const first = FIELDS.find((f) => errors[f]);
    if (first) {
      showFormError('danger', errors[first], first);
      el[first].focus();
      return;
    }
    hideFormError();
    const a = state.applied;
    const payload = { name: state.form.name.trim(), email: state.form.email.trim(), message: state.form.message.trim() };
    if (a) {
      if (a.comparedIds.length) payload.comparedProjectIds = a.comparedIds;
      payload.planSnapshot = a.planSnapshot;
    }
    const sentEmail = payload.email;
    const res = await store.submit(payload);
    if (res.ok) return onSuccess(res.data, sentEmail);
    const err = res.err || {};
    const code = err.code;
    retrying = code === 'SERVICE_BUSY';
    syncSubmit(); // 在途态的收尾先于这里触发过一次，此刻按最新结果重定文案
    if (code === 'VALIDATION_ERROR' && RULES[err.field]) {
      touched[err.field] = true;
      errors[err.field] = err.message;
      paintField(err.field);
      showFormError('danger', err.message, err.field);
      el[err.field].focus();
    } else if (code === 'SCHEDULE_CONFLICT') {
      showFormError('danger', '排期仍有档期冲突，咨询单未提交。请先顺延到空闲档期，再重新带入方案。', null,
        '<button type="button" class="linkbtn" data-action="goto" data-target="estimator">前往规划台</button>');
    } else if (code === 'SERVICE_BUSY') {
      showFormError('warn', '咨询网关瞬时繁忙（503）。您填写的姓名、邮箱与留言都已完整保留，请稍候点击「重试提交」。');
    } else if (code !== 'DUPLICATE_SUBMIT') { // 在途锁兜底命中时静默忽略即可
      showFormError('danger', err.message || '提交没有成功，填写内容已保留，请稍后重试。');
    }
    el.submit.focus({ preventScroll: true });
  }

  function onSuccess(receipt, email) {
    hideFormError();
    retrying = false;
    syncSubmit();
    store.resetForm(); // 先确认服务端回执落盘，再归档本地草稿
    FIELDS.forEach((f) => { el[f].value = ''; touched[f] = false; delete errors[f]; paintField(f); });
    syncCount();
    renderAttached();
    const when = String(receipt.receivedAt || '').replace('T', ' ').slice(0, 16);
    paint(el.receipt, `
      <header class="receipt__head">
        <div>
          <p class="eyebrow">${icon('check')}合作咨询回执</p>
          <p class="receipt__id">${esc(receipt.inquiryId)}</p>
          <p class="receipt__meta">已于 ${esc(when)} 收到 · 回执将发送至 ${esc(email)}</p>
        </div>
        <button type="button" class="btn btn--ghost" data-testid="contact-copy" data-action="copy-receipt">${icon('copy')}<span>复制回执摘要</span></button>
      </header>
      <pre class="receipt__body">${esc(receipt.formattedSummary)}</pre>
      <p class="receipt__note">收件邮箱 ${esc(receipt.recipientEmail)} 为演示占位邮箱（正式上线前待替换），演示环境不会真实发送邮件。</p>
      <button type="button" class="linkbtn" data-action="new-inquiry">再提交一份咨询</button>`);
    el.receipt.hidden = false;
    flash(el.receipt);
    el.receipt.scrollIntoView({ block: 'center' });
    el.receipt.focus({ preventScroll: true }); // 焦点落到回执，读屏即播报单号，无需再叠加轻提示
  }

  function copyReceipt(btn) {
    const label = $('span', btn);
    copyText(store.rt.receipt.formattedSummary).then((ok) => {
      label.textContent = ok ? '已复制到剪贴板' : '复制失败，请手动选中摘要复制';
      btn.classList.toggle('is-ok', ok);
      clearTimeout(copyTimer);
      copyTimer = setTimeout(() => { label.textContent = '复制回执摘要'; btn.classList.remove('is-ok'); }, 2000);
    });
  }

  function init() {
    el.form = $('#contact-form');
    el.attached = $('#attached');
    el.error = $('#contact-error');
    el.submit = $('#contact-submit');
    el.receipt = $('#contact-receipt');
    el.count = $('#msg-count');
    FIELDS.forEach((f) => { el[f] = $(`[data-testid="contact-${f}"]`); });

    /* 只在提交后才亮出字段错误，出错后随输入即时更新。刻意不做“失焦即报错”：
       失焦瞬间插入的错误行会把下方按钮顶走，导致同一下点击落空。 */
    el.form.addEventListener('input', (e) => {
      const f = e.target.name;
      if (!FIELDS.includes(f)) return;
      store.setField(f, e.target.value);
      revalidate(f);
      if (f === 'message') syncCount();
    });
    el.form.addEventListener('submit', onSubmit);
    el.form.addEventListener('focusin', Toast.clear); // 开始填表即清掉提示条，不让它压住提交按钮
    store.on('submit:loading', syncSubmit);
    store.on('change catalog:data plan:data', renderAttached);

    LC.action('apply-plan', applyPlan);
    LC.action('detach', detach);
    LC.action('copy-receipt', copyReceipt);
    LC.action('new-inquiry', () => { el.receipt.hidden = true; el.name.focus(); });
  }

  LC.views = LC.views || {};
  LC.views.contact = { init, renderStatic };
})(window.LC = window.LC || {});

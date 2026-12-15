"use strict";
const api=window.LincheMockAPI;
const $=(q,root=document)=>root.querySelector(q);
const $$=(q,root=document)=>Array.from(root.querySelectorAll(q));
const test=id=>$(`[data-testid="${id}"]`);
const attr=id=>`data-testid="${id}"`;
const esc=value=>String(value).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const pad=n=>String(n).padStart(2,'0');
const toggle=(arr,id)=>arr.includes(id)?arr.filter(x=>x!==id):[...arr,id];
const options=(list,key='id')=>list.map(x=>`<option value="${x[key]}">${x.label}</option>`).join('');
const same=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
const pressed=(el,on)=>el.setAttribute('aria-pressed',String(on));
const byId=(items,id)=>items.find(item=>item.id===id);
const setFocus=el=>el?.focus({preventScroll:true});
const goTo=el=>{setFocus(el);el.scrollIntoView({block:'start'})};
const theme=()=>document.documentElement.dataset.theme;
const form=$('#inquiry'), dialog=$('dialog');
const fields=['name','email','message'];
const channel={};
let meta,master,catalog,plan,result,filters,favorites,compared,attachment;
let current=null,latestItem=null,sending=false,isReady=false,savedOK=true;
let before=[],after=[],toastTimer,dialogOrigin;
history.scrollRestoration='manual';

function notify(message) {
  const el=$('#toast');
  clearTimeout(toastTimer);
  el.textContent=message;
  el.hidden=false;
  toastTimer=setTimeout(()=>el.hidden=true,2400);
}
function load(key) {
  try{return JSON.parse(localStorage.getItem('lc.'+key))} catch{return null}
}
function save(key,value) {
  try{localStorage.setItem('lc.'+key,JSON.stringify(value))}
  catch{savedOK=false}
}
function showTheme() {
  const dark=theme()==='dark', btn=test('theme-toggle');
  btn.innerHTML=icon(dark?'sun':'moon');
  btn.title=`切换到${dark?'浅':'深'}色模式`;
  btn.setAttribute('aria-label',btn.title);
  pressed(btn,dark);
}

// Independent cancellable channels retain the last complete view during updates.
function cancel(key) {channel[key]?.abort(); delete channel[key]}
async function update(key,request,accept,reject) {
  cancel(key);
  const ctrl=channel[key]=new AbortController();
  try {
    const data=await request({signal:ctrl.signal});
    if(channel[key]===ctrl) accept(data);
  } catch(error) {
    if(channel[key]===ctrl && error.name!=='AbortError') reject(error);
  } finally {if(channel[key]===ctrl) delete channel[key]}
}
const retry=(task,message)=>`<p role="alert">${esc(message)} <button class="subtle" data-action="${task}">重新加载</button></p>`;

function renderProfile() {
  const p=meta.profile;
  $('#identity').textContent=p.name;
  $('#studio').textContent=p.studio;
  $('#hero').innerHTML=`<div>
    <div class="row location">${icon('pin')}${p.location}</div>
    <h1>${p.name}</h1>
    <h2>${p.title.replace(" · ",'<span class="title-split"> · </span>')}</h2>
    <p>${p.bio}</p>
    <div class="row actions">
      <button class="primary row" data-jump="planner">测算排期与预算${icon('diagonal')}</button>
      <button class="secondary row" data-jump="notes">阅读实测手记${icon('down')}</button>
    </div>
  </div>${terrain()}`;
  $('#demo').innerHTML=`${icon('info')}<span>${p.demoNotice}</span>`;
  $('#contact-info').innerHTML=`<strong>${p.contactEmail}</strong><p>${p.contactEmailNote}</p>
    <small>本页仅作本地演示，提交不会发送邮件。</small>`;
}
function validPlan(p) {
  return p && byId(catalog.modes,p.modeId) && byId(catalog.scales,p.scaleId)
    && Array.isArray(p.addonIds) && p.addonIds.every(id=>byId(catalog.addons,id))
    && catalog.calendarWeeks.some(w=>w.selectableAsStart && w.week===p.startWeek);
}
function validIds(ids) {
  return Array.isArray(ids)?[...new Set(ids)].filter(id=>byId(master.projects,id)):[];
}
function project(id) {return byId(master.projects,id)}
function tags(item){return `<div class="tags">${item.tags.map(t=>`<span>${t}</span>`).join('')}</div>`}
function actions(item) {
  return `<button ${attr('favorite-btn')} class="square bookmark" data-action="favorite" data-id="${item.id}">${icon('bookmark')}</button>
    <button ${attr('compare-toggle')} class="row secondary" data-action="toggle" data-id="${item.id}"></button>`;
}
function renderCards(data) {
  const {projects,articles}=data;
  const active=document.activeElement, origin=active.dataset?.action, id=active.dataset?.id;
  $('#project-count').textContent=pad(projects.length);
  $('#note-count').textContent=pad(articles.length);
  const noMatches=(!projects.length&&!articles.length);
  $('#results').innerHTML=filters.query.trim() && !noMatches?
    `<div class="row hits">匹配 ${projects.length} 个项目 · ${articles.length} 篇手记
       ${articles.length?'<button class="subtle" data-jump="notes">查看手记 ↓</button>':''}
       <button class="subtle" data-action="reset-search">清除筛选</button></div>`:'';
  test('project-list').innerHTML=projects.map(p=>`<article class="project paper" ${attr('project-card')} data-id="${p.id}">
    <div class="row meta">${projectMark(p.featuredRank)}<b>${p.categoryLabel}</b><span>${p.date}</span></div>
    <h3><button ${attr('project-open')} data-action="project" data-id="${p.id}" id="open-${p.id}">${p.title}${icon('diagonal')}</button></h3>
    <p>${p.summary}</p>
    <div class="row card-bottom">${tags(p)}${actions(p)}</div>
  </article>`).join('') || `<div class="empty" ${attr('empty-state')}>
    ${icon('search')}<h3>${noMatches?'没有匹配的项目或手记':filters.favoritesOnly?'当前条件下没有收藏项目':'没有匹配的项目'}</h3>
    <p>${filters.favoritesOnly?'关闭「只看收藏」，点项目右上角的书签即可收藏。':'试试减少关键词，或切换到全部方向。'}</p>
    <button class="secondary" data-action="reset-search">清空搜索和筛选</button>
    ${articles.length?`<button class="subtle" data-jump="notes">阅读 ${articles.length} 篇手记 ↓</button>`:''}
  </div>`;
  test('article-list').innerHTML=articles.map(a=>`<article class="note" ${attr('article-card')} data-id="${a.id}">
      <div><time>${a.date}</time><span class="row">${icon('clock')}${a.readingMinutes} 分钟</span></div>
      <div><h3><button ${attr('article-open')} data-action="article" data-id="${a.id}" id="open-${a.id}">${a.title}${icon('diagonal')}</button></h3>
        <p>${a.summary}</p><div class="row"><b>${a.category}</b>${tags(a)}</div>
      </div>
    </article>`).join('')||`<div class="empty"><p>暂无匹配的手记，试试用更短的词检索正文。</p><button class="secondary" data-action="reset-notes">显示全部手记</button></div>`;
  updateButtons();
  if(origin && id && !active.isConnected) setFocus($(`[data-action="${origin}"][data-id="${id}"]`)||test('favorite-filter'));
}
function setupFilters() {
  test('category-filter').innerHTML=meta.categories.map(c=>`<button ${attr('category-option')} data-action="category" data-category="${c.id}">${c.label}</button>`).join('');
  test('sort-control').innerHTML=options(meta.sortOptions);
  test('sort-control').onchange=e=>filter({sortBy:e.target.value});
  test('search-input').oninput=e=>filter({query:e.target.value});
}
function syncFilters() {
  const {category,sortBy,query,favoritesOnly}=filters;
  if(test('search-input').value!==query) test('search-input').value=query;
  test('sort-control').value=sortBy;
  for(const el of $$('[data-category]')) pressed(el,el.dataset.category===category);
  const btn=test('favorite-filter');
  pressed(btn,favoritesOnly);
  btn.innerHTML=icon('bookmark')+`只看收藏${favorites.length?' '+favorites.length:''}`;
}
function filter(patch) {
  filters={...filters,...patch};
  history.replaceState(history.state,'',urlFor(null));
  syncFilters();
  return query();
}
function query() {
  const list=test('project-list');
  list.setAttribute('aria-busy','true');
  $('#projects').classList.add('busy');
  function done(){
    list.setAttribute('aria-busy','false');
    $('#projects').classList.remove('busy');
  }
  return update('catalog',opts=>api.queryCatalog({...filters,favoriteIds:favorites},opts),
    data=>{done();renderCards(data)},
    err=>{done();$('#results').innerHTML=retry('retry-search',err.message)});
}
function updateButtons() {
  for (const btn of $$('[data-action="favorite"]')) {
    const id=btn.dataset.id, on=favorites.includes(id);
    pressed(btn,on);
    btn.title=on?'取消收藏':'收藏项目';
    btn.setAttribute('aria-label',btn.title+' · '+project(id).title);
  }
  for (const btn of $$('[data-action="toggle"]')) {
    const on=compared.includes(btn.dataset.id);
    pressed(btn,on);
    btn.innerHTML=icon(on?'check':'plus')+(on?'已对比':'加入对比');
    btn.title=on?'移出对比':'加入对比';
  }
}
function showBasket() {
  updateButtons();
  test('compare-bar').hidden=!compared.length;
  $('#basket-count').textContent=`已选 ${compared.length} / 3`;
  $('#basket-items').innerHTML=compared.map(id=>`<button data-action="toggle" data-id="${id}" title="移除 ${project(id).title}">${project(id).title}${icon('close')}</button>`).join('');
  test('compare-open').innerHTML='查看对比 '+icon('arrow');
  $('#attached-count').textContent=compared.length?`将同时附上 ${compared.length} 份对比项目`:'可以先在代表项目中选取对比方案';
  if(attachment) renderAttachment();
}
const snapshot=()=>({plan,compared});
function historyButtons() {
  for(const btn of $$('[data-action="undo"]')) btn.disabled=!before.length;
  for(const btn of $$('[data-action="redo"]')) btn.disabled=!after.length;
}
function commit(change) {
  const next={...snapshot(),...change};
  if(same(next,snapshot())) return;
  before.push(snapshot());
  if(before.length>100) before.shift();
  after=[];
  restore(next);
}
function restore(next) {
  const recalc=!same(next.plan,plan), reselect=!same(next.compared,compared);
  ({compared,plan}=next);
  save('work',snapshot());
  historyButtons();
  if(reselect) showBasket();
  if(recalc) evaluate();
  if(dialog.open) {
    if(!compared.length) dialog.close();
    else renderCompare();
  }
}
function travel(undo) {
  const from=undo?before:after, to=undo?after:before;
  if(!from.length)return;
  const prev=from.pop(), label=same(prev.plan,plan)?'对比选择':'排期调整';
  to.push(snapshot());
  restore(prev);
  notify((undo?'已撤销':'已重做')+label);
}

function drawChart() {
  const el=$('#chart');
  if(dialog.open && el) el.innerHTML=comparisonChart(compared.map(project), el.clientWidth);
}
function renderCompare() {
  const items=compared.map(project);
  const swatch=i=>`<i style="background:var(--series${i})">${i+1}</i>`;
  const cols=[
    ['方向',p=>p.categoryLabel],['参考周期',p=>p.durationHint],['工程复杂度',p=>p.depthScore+' / 100'],
    ['最高分维度',p=>p.metricList.filter(m=>m.score===Math.max(...p.metricList.map(v=>v.score))).map(m=>m.axis+' · '+m.score).join('、')],
    ['适用场景',p=>p.scenario],['交付清单',p=>`<ul>${p.deliverables.map(d=>`<li>${d}</li>`).join('')}</ul>`],
    ['更新时间',p=>p.date]
  ];
  $('.dialog-content').innerHTML=`<div class="legend" style="--n:${items.length}">
       ${items.map((p,i)=>`<div>${swatch(i)} ${p.title}</div>`).join('')}
     </div>
     <div class="chart-title row"><b>能力维度</b><small>各项满分 100 分 · 数值越高表现越好</small></div>
     <div id="chart"></div>
     <small class="matrix-note">左右滑动查看各项目的完整明细 →</small><div class="matrix" tabindex="0" role="region" aria-label="横向项目明细">
        <table><thead><tr><th>方案明细</th>${items.map((p,i)=>`<th>${swatch(i)} ${p.title}</th>`).join('')}</tr></thead>
        <tbody>${cols.map(([label,get])=>`<tr><th scope="row">${label}</th>${items.map(p=>`<td>${get(p)}</td>`).join('')}</tr>`).join('')}</tbody></table>
     </div>`;
  drawChart();
}
dialog.addEventListener('close',()=>{
  document.documentElement.classList.remove('modal');
  setFocus(dialogOrigin?.offsetWidth?dialogOrigin:test('project-open'));
});
dialog.addEventListener('click',event=>{
  if(event.target!==dialog)return;
  const r=dialog.getBoundingClientRect();
  if(event.clientX<r.left || event.clientX>r.right || event.clientY<r.top || event.clientY>r.bottom)dialog.close();
});
dialog.addEventListener('keydown',event=>{
  if(event.key!=='Tab') return;
  const stops=$$('button:not(:disabled), [tabindex="0"]',dialog);
  const first=stops[0],last=stops.at(-1);
  if(event.shiftKey && document.activeElement===first) {event.preventDefault();last.focus()}
  else if(!event.shiftKey && document.activeElement===last) {event.preventDefault();first.focus()}
});
window.addEventListener('resize',drawChart);
function setupPlanner(){
  $('#modes').innerHTML=catalog.modes.map(m=>`<button ${attr('est-type')} data-mode="${m.id}" data-action="mode" value="${m.id}">
     <i></i><span><b>${m.label}</b><small>${m.description}</small></span>
     <strong>${m.baseWeeks} 周</strong></button>`).join('');
  $('#addons').innerHTML=catalog.addons.map(a=>`<button ${attr('est-addon')} data-addon="${a.id}" data-action="addon" value="${a.id}">
    <i>${icon('check')}</i>${a.label}<small>+${a.addWeeks} 周 · ${a.addMinK}–${a.addMaxK}k</small></button>`).join('');
  test('est-scale').innerHTML=options(catalog.scales);
  test('est-start-week').innerHTML=options(catalog.calendarWeeks.filter(w=>w.selectableAsStart).map(w=>({...w,label:w.label+(w.busy?' · 忙碌':'')})),'week');
  test('est-scale').onchange=e=>changePlan({scaleId:e.target.value});
  test('est-start-week').onchange=e=>changePlan({startWeek:e.target.value});
}
function changePlan(patch){commit({plan:{...plan,...patch}})}
function evaluate(){
  result=null;
  for(const el of $$('[data-mode]')) pressed(el,el.dataset.mode===plan.modeId);
  for(const el of $$('[data-addon]')) pressed(el,plan.addonIds.includes(el.dataset.addon));
  test('est-scale').value=plan.scaleId;
  test('est-start-week').value=plan.startWeek;
  test('est-apply-to-contact').disabled=true;
  test('est-result').setAttribute('aria-busy','true');
  $('.estimate').classList.add('busy');
  const old=$('[data-action="reschedule"]');
  if(old)old.disabled=true;
  if(attachment) renderAttachment();
  function done(){
    $('.estimate').classList.remove('busy');
    test('est-result').setAttribute('aria-busy','false');
  }
  return update('plan',opts=>api.evaluatePlan(plan,opts),data=>{
    result=data;
    done();
    renderPlan(data);
  },err=>{done();$('#availability').innerHTML=retry('retry-plan',err.message)});
}
function renderPlan(data){
  const {budgetMinK:min,budgetMaxK:max,startWeekLabel:start,endWeekLabel:end,totalWeeks:length,milestones,conflict}=data;
  const weeks=catalog.calendarWeeks, index=weeks.findIndex(w=>w.week===data.startWeek);
  const available=weeks.filter((w,i)=>w.selectableAsStart && i+length<=weeks.length && !weeks.slice(i,i+length).some(v=>v.busy));
  const alternative=available.find(w=>w.index>index)||available.at(-1);
  const problem=conflict.hasConflict;
  test('est-result').innerHTML=`<div class="totals"><div>参考预算 · 人民币<br><strong>${min}k–${max}k</strong></div>
      <div>总周期<br><strong>${length} 周</strong></div></div>
    <div class="row time">${icon('calendar')}${start} 至 ${end}</div>
    <small>${data.modeLabel} · ${data.scaleLabel}</small>`;
  $('#calendar').innerHTML=`<div class="row"><b>近期档期</b><small><i></i> 试排 <i></i> 忙碌</small></div>
    <div class="weeks">${weeks.map((w,i)=>{
      const selected=i>=index&&i<index+length;
      const title=w.label+' '+(w.busy?w.busyReason:'空闲')+(selected?' · 当前试排':'');
      return `<span class="${w.busy?'taken':''} ${selected?'selected':''}" title="${title}" aria-label="${title}">${w.week.slice(-2)}</span>`;
    }).join('')}</div><small>${weeks[0].label} 至 ${weeks.at(-1).label} · 按年度周数排列</small>`;
  $('#availability').innerHTML=problem?`<div class="warning" role="alert">
      <b class="row">${icon('warning')}档期冲突，请调整后再带入</b>
      ${conflict.busyWeeks.map(w=>`<p>${w.label} · ${w.reason}</p>`).join('')}
      ${alternative?`<button class="row secondary" data-action="reschedule" data-week="${alternative.week}">调整至空闲档期 · ${alternative.label}${icon('arrow')}</button>`:
       '<p>窗口内没有连续空闲档期，请减少交付模块或缩小业务规模。</p>'}</div>`:
     `<div class="row free">${icon('check')}连续 ${length} 周空闲，可按期启动</div>`;
  test('est-milestones').innerHTML=milestones.map((m,i)=>`<li><span>${pad(i+1)}</span><div>
       <small>${m.phase} · ${m.weekRangeLabel} · ${m.weeks} 周</small>
       <b>${m.title}</b><p>${m.deliverable}</p></div></li>`).join('');
  test('est-apply-to-contact').disabled=problem||sending;
}

function formValues(){return Object.fromEntries(fields.map(k=>[k,form.elements[k].value]))}
function saveDraft(){
  save('draft',{...formValues(),attachment});
  $('#saved').textContent=savedOK?'草稿已保存在本机':'本机存储不可用，请保留此页';
}
function clearError(){
  $('#error').hidden=true;
  $('#error').textContent='';
  fields.forEach(k=>form.elements[k].removeAttribute('aria-invalid'));
}
function setSubmit(text){
  test('contact-submit').innerHTML=text+icon('arrow');
}
function countChars(){
  $('#chars').textContent=form.elements.message.value.trim().length+' / 500 字';
}
function renderAttachment(){
  if(!attachment){$('#attachment').innerHTML='';return}
  const {compared:ids,label,plan:config}=attachment;
  const changed=!same(config,plan)||!same(compared,ids);
  $('#attachment').innerHTML=`<div class="attached">
    <div class="row"><b>${icon('layers')} 已带入的方案</b><button type="button" class="subtle" data-action="detach" ${sending?'disabled':''}>移除方案</button></div>
    <p>${esc(label)}</p>
    ${ids.length?'<b>对比项目</b><ol>'+ids.map(id=>`<li>${project(id).title}</li>`).join('')+'</ol>':''}
    ${changed?'<small>工作台已调整。提交将使用上方方案，也可 <button type="button" class="subtle" data-jump="planner">回到排期台重新带入</button></small>':''}</div>`;
}
function applyPlan(){
  if(!result || result.conflict.hasConflict || sending)return;
  const r=result;
  attachment={...snapshot(),label:`${r.modeLabel} · ${r.scaleLabel} · ${r.startWeekLabel} 至 ${r.endWeekLabel}（${r.totalWeeks} 周） · 预算 ${r.budgetMinK}k–${r.budgetMaxK}k${r.addonLabels.length?' · '+r.addonLabels.join('、'):''}`};
  showForm();
  renderAttachment();
  saveDraft();
  goTo($('#contact'));
  setFocus(form.elements[fields.find(k=>!form.elements[k].value)||'message']);
}
function showForm(){
  test('contact-receipt').hidden=true;
  form.hidden=false;
  clearError();
  setSubmit('提交咨询');
}
function setupForm(){
  const draft=load('draft')||{};
  for(const k of fields) form.elements[k].value=typeof draft[k]==='string'?draft[k]:'';
  if(validPlan(draft.attachment?.plan) && typeof draft.attachment.label==='string'){
    attachment={...draft.attachment,compared:validIds(draft.attachment.compared).slice(0,3)};
  }
  if(attachment||fields.some(k=>form.elements[k].value)) $('#saved').textContent='已恢复本机草稿';
  renderAttachment();
  showForm();
  countChars();
  form.oninput=()=>{clearError();countChars();saveDraft();setSubmit('提交咨询')};
  form.onsubmit=submit;
}
function formError(message,field){
  $('#error').textContent=message;
  $('#error').hidden=false;
  const el=form.elements[field];
  if(el){
    el.setAttribute('aria-invalid','true');
    el.setAttribute('aria-describedby','error');
    el.focus();
  }
}
function lock(flag) {
  sending=flag;
  fields.forEach(k=>form.elements[k].readOnly=flag);
  test('contact-submit').disabled=flag;
  test('est-apply-to-contact').disabled=flag||!result||result.conflict.hasConflict;
  const remove=$('[data-action="detach"]');
  if(remove) remove.disabled=flag;
}
async function submit(event){
  event.preventDefault();
  if(sending||form.hidden) return;
  clearError();
  const payload=formValues(), n=payload.name.trim().length, len=payload.message.trim().length;
  if(!n||n>60)return formError('请填写有效的姓名或团队称呼（1～60 字）。','name');
  if(!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(payload.email.trim()))return formError('请填写格式正确的回复邮箱地址。','email');
  if(len<10||len>500)return formError(`合作留言需在 10～500 字之间（当前 ${len} 字）。`,'message');
  if(attachment) Object.assign(payload,{planSnapshot:attachment.plan,comparedProjectIds:attachment.compared});
  lock(true);
  saveDraft();
  setSubmit('提交中…');
  try {
    const response=await api.submitInquiry(payload);
    form.hidden=true;
    $('#receipt').textContent=response.formattedSummary;
    test('contact-copy').innerHTML=icon('copy')+'复制回执';
    test('contact-receipt').hidden=false;
    attachment=null;
    renderAttachment();
    form.reset();
    countChars();
    save('draft',null);
    $('#saved').textContent='';
    if(!current)goTo(test('contact-receipt'));
  } catch(error) {
    formError(error.message||'提交失败，请重试。草稿已保留。',error.field);
    setSubmit(error.retryable?'重新提交':'提交咨询');
    if(!current&&!error.field) {
      test('contact-submit').scrollIntoView({block:'nearest'});
      setFocus(test('contact-submit'));
    }
  } finally {lock(false)}
}
async function copyText(text,btn) {
  try {await navigator.clipboard.writeText(text)}
  catch {
    const proxy=document.createElement('textarea');
    proxy.className='copy-buffer';
    document.body.append(proxy);
    proxy.value=text;
    proxy.select();
    let copied=false;
    try{copied=document.execCommand('copy')}catch{}
    proxy.remove();
    setFocus(btn);
    if(!copied) {notify('复制受限，请手动选中并复制');return}
  }
  const old=btn.dataset.original||btn.innerHTML;
  btn.dataset.original=old;
  btn.innerHTML=icon('check')+'已复制';
  setTimeout(()=>{btn.innerHTML=old},1800);
}
// The address carries the entry point even when pasted into a new window.
// Each history entry owns its own scroll position, independent of the live DOM.
function route(){
  const [path,params]=location.hash.slice(1).split('?'),q=new URLSearchParams(params);
  const [type,id]=path.split('/');
  const filtering={
    query:q.get('q')||'',
    category:byId(meta.categories,q.get('category'))?.id||meta.categories[0].id,
    sortBy:byId(meta.sortOptions,q.get('sort'))?.id||meta.sortOptions[0].id,
    favoritesOnly:q.get('favorites')==='1'
  };
  const detail=(type==='article'||type==='project')&&id?
    {type,id,origin:q.get('from')||id,y:Number(q.get('y'))||0}:null;
  return {filtering,detail};
}
function urlFor(detail){
  const q=new URLSearchParams();
  if(filters.query)q.set('q',filters.query);
  if(filters.category!==meta.categories[0].id) q.set('category',filters.category);
  if(filters.sortBy!==meta.sortOptions[0].id) q.set('sort',filters.sortBy);
  if(filters.favoritesOnly) q.set('favorites','1');
  if(detail) {
    q.set('from',detail.origin);
    q.set('y',String(detail.y));
  }
  return '#'+(detail?detail.type+'/'+detail.id:'list')+(q.toString()?'?'+q:'');
}
function savePosition(){
  if(!isReady||channel.detail)return;
  history.replaceState({...history.state,scroll:scrollY},'');
}
window.addEventListener('scroll',savePosition,{passive:true});
window.addEventListener('pagehide',savePosition);

function openDetail(type,id) {
  savePosition();
  const detail={type,id,origin:current?.origin||id,y:current?.y??scrollY};
  const entry={depth:current&&!history.state?.depth?0:(history.state?.depth||0)+1,scroll:0};
  if(!current)history.replaceState({scroll:scrollY,origin:id},'');
  history.pushState(entry,'',urlFor(detail));
  viewDetail(detail,0);
}
function viewDetail(detail,scroll){
  current=detail;
  const reader=$('#reader'), area=$('#details');
  if(area.hidden) {
    reader.innerHTML='<p role="status">正在载入详情…</p>';
    $('#home').hidden=true;
    area.hidden=false;
    goTo(area);
  }
  area.classList.add('busy');
  area.setAttribute('aria-busy','true');
  function done(){
    area.classList.remove('busy');
    area.setAttribute('aria-busy','false');
    setFocus(test('detail-title')||area);
    window.scrollTo(0,scroll||0);
  }
  return update('detail',opts=>api.getDetail({type:detail.type,id:detail.id},opts),({item,type})=>{
    latestItem=item;
    const isNote=type==='article';
    document.title=item.title+' · '+meta.profile.name;
    const nav=isNote?`<aside><nav ${attr('article-toc')} aria-label="文章目录">
        <h3>文章目录</h3>
        ${item.toc.map(ch=>`<a href="#${ch.id}" data-action="chapter" data-id="${ch.id}">${ch.title}</a>`).join('')}
      </nav></aside>`:`<aside><div><h3>项目选型</h3><div class="row project-buttons">${actions(item)}</div>
          <p>${item.durationHint}</p><p>工程复杂度 ${item.depthScore} / 100</p>
          <button class="subtle" data-jump="planner">测算合作预算 →</button></div></aside>`;
    const body=isNote?item.bodyHtml:`<h2>适用场景</h2><p>${item.scenario}</p><h2>方案设计</h2>
        ${item.detailParagraphs.map(t=>`<p>${t}</p>`).join('')}<blockquote>${item.architectureNotes}</blockquote>
        <h2>交付清单</h2><ul>${item.deliverables.map(d=>`<li>${d}</li>`).join('')}</ul>
        <h2>能力维度</h2>${item.metricList.map(m=>`<div class="metric"><b>${m.axis}</b>
          <meter min="0" max="100" value="${m.score}"></meter>${m.score}</div>`).join('')}`;
    const adjacent=isNote?`<div class="adjacent grid">
      <button ${attr('article-prev')} data-action="prev"><small>← 上一篇</small>${item.prevArticle.title}</button>
      <button ${attr('article-next')} data-action="next"><small>下一篇 →</small>${item.nextArticle.title}</button>
    </div>`:'';
    reader.innerHTML=`<header>
        <div class="row meta"><b>${item.categoryLabel||item.category}</b> ${item.date} ${isNote?' · '+item.readingMinutes+' 分钟阅读':''}</div>
        <h1 tabindex="-1" ${attr('detail-title')}>${item.title}</h1>
        <p>${item.summary}</p>${tags(item)}
      </header>
      <div class="reading">${nav}<article>
        <div class="prose" ${attr('detail-body')}>${body}</div>
        ${adjacent}
        <button data-action="back" class="row subtle">${icon('left')}返回列表</button>
      </article></div>`;
    for(const el of $$('.prose table')) {
      const box=document.createElement('div');
      box.className='table-box';
      box.tabIndex=0;
      box.setAttribute('role','region');
      box.setAttribute('aria-label','数据对照表，可横向滚动');
      el.replaceWith(box);box.append(el);
      const hint=document.createElement('small');
      hint.className='matrix-note';
      hint.textContent='左右滑动查看完整表格 →';
      box.before(hint);
    }
    for(const el of $$('.prose pre'))el.tabIndex=0;
    updateButtons();
    done();
  },err=>{reader.innerHTML=retry('retry-detail',err.message);done()});
}
function adjacent(step) {
  const list=master.articles;
  const index=list.findIndex(a=>a.id===current.id);
  const id=latestItem?.id===current.id?latestItem[step===1?'nextArticle':'prevArticle'].id:
    list[(index+step+list.length)%list.length].id;
  openDetail('article',id);
}
function viewList(state) {
  cancel('detail');
  current=null;
  latestItem=null;
  $('#details').hidden=true;
  $('#reader').innerHTML='';
  $('#home').hidden=false;
  document.title=meta.profile.studio;
  const origin=document.getElementById('open-'+state?.origin);
  window.scrollTo(0,state?.scroll||0);
  if(origin) setFocus(origin);
  else if(state?.origin) setFocus(test('search-input'));
}
function goBack() {
  if(history.state?.depth>0) history.go(-history.state.depth);
  else {
    const state={scroll:current.y,origin:current.origin};
    history.pushState(state,'',urlFor(null));
    viewList(state);
  }
}
window.addEventListener('popstate',async e=>{
  if(!isReady)return;
  if(dialog.open)dialog.close();
  const {filtering,detail}=route(), url=location.href;
  if(!same(filters,filtering)) {
    filters=filtering;
    syncFilters();
    await query();
    if(url!==location.href)return;
  }
  if(detail)viewDetail(detail,e.state?.scroll);
  else viewList(e.state);
});
function jump(id){
  if(current) {
    savePosition();
    history.pushState({},'',urlFor(null));
    viewList({});
  }
  if(id==='home') {window.scrollTo(0,0);setFocus($('#main'))}
  else goTo(document.getElementById(id));
  if(id==='projects')setFocus(test('search-input'));
}

document.addEventListener('click',async event=>{
  const el=event.target.closest('[data-action],[data-jump]');
  if(!el||el.disabled)return;
  const {action,id,jump:area,category,mode,addon,week}=el.dataset;
  if(action!=='menu') {
    $('.mast').classList.remove('expanded');
    $('.menu').setAttribute('aria-expanded','false');
  }
  if(area)return jump(area);
  switch(action){
    case 'menu':el.setAttribute('aria-expanded',$('.mast').classList.toggle('expanded'));break;
    case 'theme':
      document.documentElement.dataset.theme=theme()==='dark'?'light':'dark';
      try{localStorage.setItem('lc.theme',theme())}catch{}
      showTheme();break;
    case 'undo':travel(true);break;
    case 'redo':travel(false);break;
    case 'category':filter({category});break;
    case 'favorite-filter':filter({favoritesOnly:!filters.favoritesOnly});break;
    case 'favorite':
      favorites=toggle(favorites,id);
      save('favorites',favorites);
      updateButtons();syncFilters();
      if(filters.favoritesOnly) query();
      break;
    case 'reset-search':
    case 'reset-notes':
      await filter({query:'',category:meta.categories[0].id,favoritesOnly:false,sortBy:meta.sortOptions[0].id});
      jump(action==='reset-notes'?'notes':'projects');break;
    case 'toggle':
      if(!compared.includes(id)&&compared.length>=3){notify('最多同时对比 3 个项目，请先移除一个。');break}
      commit({compared:toggle(compared,id)});
      if(!el.isConnected)setFocus(test('compare-open').offsetWidth?test('compare-open'):test('compare-toggle'));
      else notify(compared.includes(id)?`已加入对比 · ${compared.length} / 3`:'已移出对比');
      break;
    case 'clear':commit({compared:[]});setFocus(test('compare-toggle'));break;
    case 'compare':
      dialogOrigin=el;
      $('#toast').hidden=true;
      document.documentElement.classList.add('modal');
      dialog.showModal();
      renderCompare();
      $('.dialog-content').scrollTop=0;
      test('compare-close').focus();break;
    case 'close':dialog.close();break;
    case 'project':case 'article':openDetail(action,id);break;
    case 'back':goBack();break;
    case 'prev':adjacent(-1);break;
    case 'next':adjacent(1);break;
    case 'chapter':{
      event.preventDefault();
      const chapter=document.getElementById(id);
      chapter.tabIndex=-1;
      goTo(chapter);
      for(const a of $$('[data-action="chapter"]'))a.setAttribute('aria-current',a===el?'location':'false');
      break;
    }
    case 'top':window.scrollTo(0,0);setFocus($('#main'));break;
    case 'link':copyText(location.href,el);break;
    case 'mode':changePlan({modeId:mode});break;
    case 'addon':changePlan({addonIds:toggle(plan.addonIds,addon)});break;
    case 'reschedule':changePlan({startWeek:week});setFocus(test('est-start-week'));break;
    case 'reset':commit({plan:meta.defaultPlan});break;
    case 'apply':applyPlan();break;
    case 'detach':attachment=null;renderAttachment();saveDraft();setFocus(form.elements.name);break;
    case 'receipt':copyText($('#receipt').textContent,el);break;
    case 'new':showForm();form.elements.name.focus();break;
    case 'retry-search':query();break;
    case 'retry-plan':evaluate();break;
    case 'retry-detail':viewDetail(current,0);break;
    case 'retry-load':location.reload();break;
  }
});
document.addEventListener('keydown',event=>{
  if(!isReady||event.isComposing||event.target.closest('input,textarea,[contenteditable="true"]')) return;
  const key=event.key.toLowerCase();
  if(event.ctrlKey||event.metaKey){
    if(!event.altKey&&(key==='z'||key==='y')){
      event.preventDefault();
      travel(key==='z'&&!event.shiftKey);
    }
  } else if(!dialog.open) {
    if(key==='/'){event.preventDefault();jump('projects')}
    if(key==='escape'&&current)goBack();
  }
});
async function init() {
  [meta,master]=await Promise.all([api.getBootstrap(),api.queryCatalog()]);
  catalog=meta.plannerCatalog;
  const work=load('work');
  plan=validPlan(work?.plan)?work.plan:meta.defaultPlan;
  compared=validIds(work?.compared).slice(0,3);
  favorites=validIds(load('favorites'));
  const {filtering,detail}=route();
  filters=filtering;
  for(const el of $$('[data-icon]'))el.innerHTML=icon(el.dataset.icon);
  renderProfile();
  showTheme();
  setupFilters();
  syncFilters();
  setupForm();
  setupPlanner();
  showBasket();
  const filtered=filters.query||filters.favoritesOnly||filters.category!==master.category||filters.sortBy!==master.sortBy;
  const state=history.state;
  if(!filtered)renderCards(master);
  await Promise.all([filtered?query():null,evaluate()]);
  $('#loading').hidden=true;
  $('#app').hidden=false;
  if(detail)await viewDetail(detail,state?.scroll);
  else viewList(state);
  isReady=true;
}
init().catch(error=>{$('#loading').innerHTML=retry('retry-load',error.message)});

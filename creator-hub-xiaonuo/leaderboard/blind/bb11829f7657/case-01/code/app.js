'use strict'
const $=id=>document.getElementById(id)
const api=window.LincheMockAPI
const all=(selector,root=document)=>Array.from(root.querySelectorAll(selector))
const escapeText=str=>String(str).replace(/[&<>"']/g,k=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[k])
const toggle=(ids,id)=>ids.includes(id)?ids.filter(x=>x!==id):ids.concat(id)
const equal=(a,b)=>JSON.stringify(a)===JSON.stringify(b)
const pressed=(button,value)=>button.setAttribute('aria-pressed',String(value))
const paths={
  moon:'M20 14A9 9 0 1 1 10 3a8 8 0 0 0 10 11Z',
  sun:'M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0M12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2',
  star:'m12 2 3 6.3 7 1-5 5 1.2 7-6.2-3.4-6.2 3.4 1.2-7-5-5 7-1Z',
  arrow:'M5 19 19 5M6 5h13v13',next:'M3 12h18m-7-7 7 7-7 7',back:'M21 12H3m7-7-7 7 7 7',
  info:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 11v6m0-10v.5',
  search:'M17.5 10.5a7 7 0 1 1-14 0 7 7 0 0 1 14 0Zm-2 5 5.5 5.5',
  sort:'M3 6h12M3 11h9M3 16h6m7 0 3 3 3-3M19 4v15',
  compare:'M3 5h7v14H3Zm11 0h7v14h-7Z',
  undo:'M9 4 3 10l6 6M3 10h11q7 0 7 9',redo:'m15 4 6 6-6 6m6-6H10q-7 0-7 9',
  reset:'M3 4v6h6m-6 0a9 9 0 1 1 1 7',close:'M5 5l14 14M19 5 5 19',
  pin:'M12 22Q4 14 4 10a8 8 0 1 1 16 0q0 4-8 12Zm3-12a3 3 0 1 1-6 0 3 3 0 1 1 6 0',
  link:'m8 16 8-8m-6-1 3-3a5 5 0 0 1 7 7l-3 3m-3 3-3 3a5 5 0 0 1-7-7l3-3',
  down:'M12 3v18m-7-7 7 7 7-7',check:'m4 13 5 5L20 6'
}
function icon(name) {
  return '<svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" fill="none"><path d="'+paths[name]+'"/></svg>'
}
all('i[data-icon]').forEach(i=>i.outerHTML=icon(i.dataset.icon))
let timer
function toast(message) {
  $('toast').textContent=message
  $('toast').hidden=false
  clearTimeout(timer)
  timer=setTimeout(()=>$('toast').hidden=true,2400)
}
function read(key,fallback){
  try {return JSON.parse(localStorage.getItem('lc.'+key))??fallback} catch{return fallback}
}
function store(key,value){
  try{localStorage.setItem('lc.'+key,JSON.stringify(value))}catch{toast('浏览器未开放存储，刷新前请自行留存')}
}
function theme(){
  const dark=document.documentElement.dataset.theme==='dark'
  $('theme').innerHTML=icon(dark?'sun':'moon')
  $('theme').title=dark?'切换浅色模式':'切换深色模式'
  $('theme').setAttribute('aria-label',$('theme').title)
  landscape(dark)
}
$('theme').onclick=()=>{
  const html=document.documentElement
  html.dataset.theme=html.dataset.theme==='dark'?'light':'dark'
  try{localStorage.setItem('lc.theme',html.dataset.theme)}catch{}
  theme()
}
theme()

// A separate cancellation scope per resource, plus a commit guard for late responses.
const jobs={}
async function fresh(slot,request,commit,fail){
  jobs[slot]?.abort()
  const job=jobs[slot]=new AbortController()
  try{
    const value=await request({signal:job.signal})
    if(jobs[slot]===job&&!job.signal.aborted)commit(value)
  }catch(e){
    if(jobs[slot]===job&&!job.signal.aborted)fail(e)
  }
}
let config, catalog, full, state, favorites, result, attached, busy=false, ready=false
const past=[], future=[]
const project=id=>full.projects.find(p=>p.id===id)
const defaultFilters={query:'',category:'all',sortBy:'featured',favoritesOnly:false}
let filters={...defaultFilters}
const options=(items,fn=x=>x.label)=>items.map(item=>`<option value="${item.id||item.week}">${fn(item)}</option>`).join('')
const tags=list=>list.map(x=>`<span>${x}</span>`).join('')
const studies=new Map()

async function start(){
  try{
    const [data,initial]=await Promise.all([api.getBootstrap(),api.queryCatalog({})])
    config=data;full=initial;catalog=data.plannerCatalog
    const profile=data.profile
    favorites=read('favorites',[]).filter(project)
    state=read('desk',{ids:[],plan:config.defaultPlan})
    state.ids=state.ids.filter(project).slice(0,3)
    $('studio').textContent=profile.studio
    $('logo').innerHTML=profile.name+' <b>LIN CHE</b>'
    $('intro').innerHTML=`<div class="micro place">${icon('pin')} ${profile.location}</div>
      <h1>${profile.name}<span>研究<br>手记</span></h1>
      <h3>${profile.title}</h3><p>${profile.bio}</p>`
    $('notice').textContent=profile.demoNotice
    $('email').textContent=profile.contactEmail+' · 待替换'
    $('about').innerHTML=`<h3>${profile.tagline}</h3><p>${profile.contactEmail}<br>${profile.contactEmailNote}</p>
      ${profile.metrics.map(m=>`<p><small>${m.label}</small><br>${m.value}</p>`).join('')}`
    $('categories').innerHTML=data.categories.map(c=>`<button data-testid="category-option" data-category="${c.id}">${c.label}</button>`).join('')
    $('sort').innerHTML=options(data.sortOptions)
    full.projects.forEach((p,i)=>studies.set(p.id,study(i)))
    $('cards').before($('bar'))
    setupPlanner()
    setupDraft()
    updateDesk(true)
    $('boot').hidden=true
    ready=true
    route()
  }catch(e){
    $('boot').innerHTML='工作室加载失败。<button id="reload">重新打开</button>'
    $('reload').onclick=()=>location.reload()
    console.error(e)
  }
}

function projectHTML(p){
  return `<article class="card" data-testid="project-card" data-id="${p.id}">
    ${studies.get(p.id)}
    <div class="text">
      <div class="meta row"><b>${p.categoryLabel}</b><time>${p.date}</time></div>
      <h3><button data-testid="project-open" data-open="project">${p.title}</button></h3>
      <p>${p.summary}</p>
    </div>
    <button data-testid="favorite-btn" title="收藏此项目" aria-label="收藏${p.title}" class="icon star">${icon('star')}</button>
    <div class="row cardEnd"><span>${p.durationHint}</span><button data-testid="compare-toggle" class="toggle"></button></div>
  </article>`
}
function articleHTML(a,i){
  return `<article data-testid="article-card" data-id="${a.id}" class="note">
    <span class="number">0${i+1}</span>
    <div><div class="meta row"><b>${a.category}</b><time>${a.date}</time><span>${a.readingMinutes} 分钟阅读</span></div>
    <h3><button data-testid="article-open" data-open="article">${a.title}</button></h3>
    <p>${a.summary}</p></div>${icon('arrow')}</article>`
}
function updateCards(){
  pressed($('only'),filters.favoritesOnly)
  all('.card').forEach(card=>{
    const id=card.dataset.id,selected=state.ids.includes(id)
    const star=card.querySelector('.star'),button=card.querySelector('.toggle')
    pressed(star,favorites.includes(id))
    star.title=favorites.includes(id)?'取消收藏':'收藏此项目'
    pressed(button,selected)
    button.innerHTML=icon(selected?'check':'compare')+(selected?'已加入对比':'加入对比')
  })
}
function empty(type){
  return `<div class="empty" data-testid="empty-state">没有匹配的${type}。<button data-action="all">清空条件，查看全部</button></div>`
}
function renderCatalog(data){
  $('cards').innerHTML=data.projects.map(projectHTML).join('')||empty('项目')
  $('articles').innerHTML=data.articles.map(articleHTML).join('')||empty('手记')
  $('projectCount').textContent=String(data.projects.length).padStart(2,'0')
  $('articleCount').textContent=String(data.articles.length).padStart(2,'0')
  $('searchInfo').innerHTML=filters.query.trim()?`找到 ${data.projects.length} 个项目、${data.articles.length} 篇手记 <button data-go="notes">跳到手记 ↓</button><button data-action="all">清空条件</button>`:''
  updateCards()
}
function search(restore){
  $('search').value=filters.query
  $('sort').value=filters.sortBy
  all('[data-category]').forEach(b=>pressed(b,b.dataset.category===filters.category))
  pressed($('only'),filters.favoritesOnly)
  $('searchInfo').textContent='检索中…'
  $('projects').setAttribute('aria-busy','true')
  return fresh('catalog',opts=>api.queryCatalog({...filters,favoriteIds:favorites},opts),data=>{
    renderCatalog(data)
    $('projects').setAttribute('aria-busy','false')
    restore?.()
  },()=>{
    $('projects').setAttribute('aria-busy','false')
    $('searchInfo').innerHTML='检索失败，请稍后<button data-action="retry">重试</button>'
  })
}
function changeFilters(change){
  filters={...filters,...change}
  history.replaceState(history.state,'',urlFor())
  search()
}
$('search').oninput=e=>changeFilters({query:e.target.value})
$('sort').onchange=e=>changeFilters({sortBy:e.target.value})
$('only').onclick=()=>changeFilters({favoritesOnly:!filters.favoritesOnly})
$('categories').onclick=e=>{
  if(e.target.dataset.category)changeFilters({category:e.target.dataset.category})
}
$('cards').onclick=e=>{
  const card=e.target.closest('.card')
  if(!card)return
  const id=card.dataset.id
  if(e.target.closest('.star')){
    favorites=toggle(favorites,id)
    store('favorites',favorites)
    updateCards()
    if(filters.favoritesOnly)search(()=>$('only').focus({preventScroll:true}))
  }
  if(e.target.closest('.toggle')){
    if(!state.ids.includes(id)&&state.ids.length===3)return toast('最多对比 3 个项目，请先移除一项')
    transact({ids:toggle(state.ids,id)})
  }
}

// Workbench history contains only immutable comparison and planner snapshots.
function transact(change){
  const next={...state,...change}
  if(equal(next,state))return
  past.push(state);future.length=0
  replaceDesk(next)
}
function replaceDesk(next){
  const changed=!equal(next.plan,state.plan)
  state=next;store('desk',state);updateDesk(changed)
}
function move(from,to){
  if(!from.length)return
  to.push(state);replaceDesk(from.pop())
  toast(from===past?'已撤销工作台操作':'已重做工作台操作')
}
$('undo').onclick=()=>move(past,future)
$('redo').onclick=()=>move(future,past)
function updateDesk(changed){
  $('undo').disabled=!past.length
  $('redo').disabled=!future.length
  updateCards()
  $('bar').hidden=!state.ids.length
  $('selection').innerHTML=`<strong>已选 ${state.ids.length} / 3</strong> <span>${state.ids.map(id=>`<button data-remove="${id}" title="移除 ${project(id).title}">${project(id).title.slice(0,8)}… ×</button>`).join('')}</span>`
  if($('panel').open){
    if(!state.ids.length)$('panel').close()
    else renderCompare()
  }
  if(changed)evaluate()
  renderAttachment()
}
$('selection').onclick=e=>{
  const id=e.target.dataset.remove
  if(id)transact({ids:state.ids.filter(x=>x!==id)})
}
$('clear').onclick=()=>{
  transact({ids:[]})
  document.querySelector('.toggle')?.focus({preventScroll:true})
}
const code=i=>String.fromCharCode(65+i)
function graph(items){
  const axes=items[0].radarAxes
  const rows=axes.map((axis,j)=>{
    const y=20+j*74
    return `<text x="0" y="${y}" fill="currentColor" font-size="13">${axis}</text>`+items.map((p,i)=>{
      const v=p.metrics[axis]
      return `<g class="set${i}" transform="translate(0 ${y+8+i*15})">
      <text x="1" y="8" font-size="11">${code(i)}</text>
      <rect x="18" width="222" height="7" rx="2" opacity=".13"/>
      <rect x="18" width="${2.22*v}" height="7" rx="2"/>
      <text x="249" y="8" font-size="11">${v}</text></g>`
    }).join('')
  }).join('')
  return `<svg role="img" data-testid="compare-chart" aria-label="各项目能力维度对比，满分100分，详见数据表" viewBox="0 0 270 300">${rows}</svg>`
}
function renderCompare(){
  const items=state.ids.map(project)
  const row=(title,f)=>`<tr><th scope="row">${title}</th>${items.map(p=>`<td>${f(p)}</td>`).join('')}</tr>`
  $('comparison').innerHTML=`<div class="summary">
    <div><small>能力分布 · 满分 100</small>
    ${items.map((p,i)=>`<h3><b class="set${i}">${code(i)}</b>${p.title}</h3>`).join('')}
    <p>各项分值越高，对应能力越突出。</p></div>${graph(items)}</div>
    <small class="scrollTip">左右滑动查看完整对比 ↔</small><div class="overflow" tabindex="0" aria-label="横向滚动查看项目对比">
    <table><thead><tr><th>项目</th>${items.map((p,i)=>`<th><b class="set${i}">${code(i)}</b> ${p.title}</th>`).join('')}</tr></thead>
    <tbody>${row('业务方向',p=>p.categoryLabel)}${row('接入周期',p=>p.durationHint)}${row('工程复杂度',p=>p.depthScore)}
    ${items[0].radarAxes.map(a=>row(a,p=>p.metrics[a])).join('')}
    ${row('适用场景',p=>p.scenario)}${row('交付内容',p=>'<ul>'+p.deliverables.map(d=>'<li>'+d+'</li>').join('')+'</ul>')}
    </tbody></table></div>`
}
let origin,originY
$('compare').onclick=()=>{
  if(!state.ids.length)return
  origin=$('compare');originY=scrollY
  renderCompare()
  $('panel').showModal()
  $('panel').scrollTop=0
  document.body.classList.add('locked')
}
$('close').onclick=()=>$('panel').close()
$('panel').onclick=e=>{
  if(e.target===$('panel')){
    const r=e.target.getBoundingClientRect()
    if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)e.target.close()
  }
}
$('panel').onclose=()=>{
  document.body.classList.remove('locked')
  $('comparison').replaceChildren()
  if(!$('home').hidden){
    scrollTo(0,originY)
    ;(state.ids.length?origin:document.querySelector('.toggle'))?.focus({preventScroll:true})
  }
}
$('panel').onkeydown=e=>{
  if(e.key!=='Tab')return
  const items=all('button,[tabindex="0"]',$('panel'))
  if(e.shiftKey&&document.activeElement===items[0]||!e.shiftKey&&document.activeElement===items.at(-1)){
    e.preventDefault();items[e.shiftKey?items.length-1:0].focus()
  }
}

function setupPlanner(){
  $('modes').innerHTML=catalog.modes.map(m=>`<button data-testid="est-type" data-mode="${m.id}" value="${m.id}">
    <span>${m.label} <small>${m.baseWeeks} 周 · ${m.baseMinK}–${m.baseMaxK}k</small></span>
    <small>${m.description}</small></button>`).join('')
  $('extras').innerHTML=catalog.addons.map(a=>`<button data-testid="est-addon" data-addon="${a.id}" value="${a.id}"><span>${a.label}</span>
    <small>+${a.addWeeks} 周 · +${a.addMinK}–${a.addMaxK}k</small></button>`).join('')
  $('scale').innerHTML=options(catalog.scales)
  $('week').innerHTML=options(catalog.calendarWeeks.filter(w=>w.selectableAsStart),w=>w.label+(w.busy?' · 已约满':''))
}
function pick(change){transact({plan:{...state.plan,...change}})}
$('modes').onclick=e=>{
  const option=e.target.closest('[data-mode]')
  if(option)pick({modeId:option.dataset.mode})
}
$('extras').onclick=e=>{
  const option=e.target.closest('[data-addon]')
  if(option)pick({addonIds:toggle(state.plan.addonIds,option.dataset.addon)})
}
$('reset').onclick=()=>transact({plan:config.defaultPlan})
$('scale').onchange=e=>pick({scaleId:e.target.value})
$('week').onchange=e=>pick({startWeek:e.target.value})
function drawCalendar(r){
  const start=catalog.calendarWeeks.findIndex(w=>w.week===r.startWeek)
  $('calendar').innerHTML=catalog.calendarWeeks.map((w,i)=>{
    const label=w.label+(w.busy?' · '+w.busyReason:' · 空闲')
    return `<button data-start="${w.week}" class="${w.busy?'busy':''} ${i>=start&&i<start+r.totalWeeks?'selected':''}"
      ${w.selectableAsStart?'':'disabled'} aria-label="${label}" title="${label}">${w.week.slice(-2)}</button>`
  }).join('')
}
function evaluate(){
  const p=state.plan
  all('[data-mode]').forEach(b=>pressed(b,p.modeId===b.dataset.mode))
  all('[data-addon]').forEach(b=>pressed(b,p.addonIds.includes(b.dataset.addon)))
  $('scale').value=p.scaleId
  $('week').value=p.startWeek
  result=null
  $('apply').disabled=true
  $('pending').textContent='正在核对完整周期…'
  $('result').setAttribute('aria-busy','true')
  fresh('plan',opts=>api.evaluatePlan(p,opts),r=>{
    result=r
    drawCalendar(r)
    const weeks=catalog.calendarWeeks
    const index=weeks.findIndex(w=>w.week===r.startWeek)
    const free=weeks.filter((w,i)=>w.selectableAsStart&&i+r.totalWeeks<=weeks.length&&
      weeks.slice(i,i+r.totalWeeks).every(x=>!x.busy))
    const next=free.find(w=>w.index>index)||free.at(-1)
    const conflict=r.conflict.hasConflict
    $('result').innerHTML=`<small>参考预算 · 人民币</small>
      <div class="price">¥${r.budgetMinK}k–${r.budgetMaxK}k <span>${r.totalWeeks} 周</span></div>
      <p>${r.modeLabel} · ${r.scaleLabel}</p>
      <p>${r.startWeekLabel} 至 ${r.endWeekLabel} ${conflict?'':' · 档期可用'}</p>
      ${conflict?`<div class="warning">${r.conflict.message}
      ${next?`<button data-start="${next.week}">调整至空闲档期 · ${next.label} →</button>`:'暂无连续空档，请减少交付模块或调整规模。'}</div>`:''}`
    $('milestones').innerHTML=r.milestones.map(m=>`<li><small>${m.phase} · ${m.weekRangeLabel} · ${m.weeks} 周</small><strong>${m.title}</strong><p>交付 · ${m.deliverable}</p></li>`).join('')
    $('pending').textContent=''
    $('result').setAttribute('aria-busy','false')
    $('apply').disabled=conflict||busy
  },()=>{
    $('pending').innerHTML='暂时无法测算 <button id="retryPlan">重试</button>'
    $('retryPlan').onclick=evaluate
  })
}
$('plan').addEventListener('click',e=>{
  if(e.target.dataset.start && (result||e.target.closest('#calendar')))pick({startWeek:e.target.dataset.start})
})

const fields=Object.fromEntries(all('input,textarea',$('form')).map(el=>[el.name,el]))
function values(){return Object.fromEntries(Object.entries(fields).map(([name,input])=>[name,input.value]))}
function setupDraft(){
  const draft=read('draft',{})
  attached=draft.attached||null
  Object.entries(fields).forEach(([key,el])=>el.value=draft[key]||'')
  count()
  $('draftStatus').textContent=Object.keys(draft).length?'已恢复本地草稿':'草稿仅保存在此浏览器'
}
function count(){
  $('count').textContent=fields.message.value.trim().length+' / 500 字 · 至少 10 字'
}
function saveDraft(){
  count()
  $('draftStatus').textContent='草稿已保存到本机'
  store('draft',{...values(),attached})
}
function renderAttachment(){
  $('attachment').hidden=!attached
  if(!attached)return
  const {ids,plan,label}=attached
  $('attachment').innerHTML=`<button type="button" id="detach" ${busy?'disabled':''}>移除方案</button><strong>已带入合作方案</strong>
   <p>${escapeText(label)}</p>${ids.map(id=>`<div>· ${escapeText(project(id)?.title||id)}</div>`).join('')}
   ${equal(plan,state.plan)&&equal(ids,state.ids)?'':'<p>工作台已变动，本单沿用带入时的快照。<button type="button" data-go="plan">返回测算更新</button></p>'}`
  $('detach').onclick=()=>{attached=null;renderAttachment();saveDraft();fields.name.focus()}
}
function showForm(){
  $('receipt').hidden=true
  $('form').hidden=false
  clearError()
}
$('apply').onclick=()=>{
  if(!result||result.conflict.hasConflict||busy)return
  const r=result
  attached={...state,label:[r.modeLabel,r.scaleLabel,...r.addonLabels,r.startWeekLabel+'启动',r.totalWeeks+' 周',r.budgetMinK+'k–'+r.budgetMaxK+'k'].join(' · ')}
  showForm();renderAttachment();saveDraft()
  $('contact').scrollIntoView()
  fields.name.focus({preventScroll:true})
}
function clearError(){
  $('error').hidden=true
  Object.values(fields).forEach(el=>el.removeAttribute('aria-invalid'))
  if(!busy)$('submit').innerHTML='提交合作咨询 '+icon('arrow')
}
$('form').oninput=()=>{clearError();saveDraft()}
function issue(msg,key){
  $('error').textContent=msg
  $('error').hidden=false
  if(fields[key]){
    fields[key].setAttribute('aria-invalid','true')
    fields[key].focus()
  }
}
$('form').onsubmit=async e=>{
  e.preventDefault()
  if(busy||$('form').hidden)return
  clearError()
  const data=values()
  Object.keys(data).forEach(k=>data[k]=data[k].trim())
  if(!data.name||data.name.length>60)return issue('请填写姓名或团队称呼（1～60 字）。','name')
  if(!/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(data.email))return issue('请填写有效的回复邮箱。','email')
  if(data.message.length<10||data.message.length>500)return issue('合作留言需在 10～500 字之间。','message')
  if(attached)Object.assign(data,{comparedProjectIds:attached.ids,planSnapshot:attached.plan})
  busy=true
  $('submit').disabled=$('apply').disabled=true
  $('submit').textContent='提交中…'
  Object.values(fields).forEach(el=>el.readOnly=true)
  renderAttachment()
  let failed
  try{
    const receipt=await api.submitInquiry(data)
    $('receipt').innerHTML=`<h3>咨询已提交 · ${escapeText(receipt.inquiryId)}</h3><pre></pre>
      <button class="primary" id="copy" data-testid="contact-copy">复制回执摘要</button>
      <button id="again">新建咨询</button>`
    $('receipt').querySelector('pre').textContent=receipt.formattedSummary
    $('copy').onclick=()=>copy(receipt.formattedSummary,$('copy'))
    $('again').onclick=()=>{showForm();fields.name.focus()}
    $('receipt').hidden=false
    $('form').hidden=true
    $('form').reset()
    attached=null;store('draft',null);count()
    $('draftStatus').textContent='草稿仅保存在此浏览器'
    if(!$('home').hidden)$('receipt').focus()
  }catch(err){
    failed=err
  }finally{
    busy=false
    $('submit').disabled=false
    $('apply').disabled=!result||result.conflict.hasConflict
    Object.values(fields).forEach(el=>el.readOnly=false)
    renderAttachment()
    $('submit').innerHTML=failed?.retryable?'重试提交':'提交合作咨询 '+icon('arrow')
    if(failed)issue(failed.message||'提交失败，草稿已保留，请重试。',failed.field)
  }
}
async function copy(text,button){
  try{await navigator.clipboard.writeText(text)}
  catch{
    const area=document.createElement('textarea')
    area.style.cssText='position:fixed;left:0;top:0;opacity:0'
    area.value=text
    document.body.append(area);area.select()
    const done=document.execCommand('copy')
    area.remove()
    button.focus({preventScroll:true})
    if(!done)return toast('未能复制，请手动选择并复制')
  }
  toast('已复制到剪贴板')
  if(!button.dataset.original)button.dataset.original=button.innerHTML
  button.textContent='已复制'
  setTimeout(()=>button.innerHTML=button.dataset.original,2000)
}

// Hash URLs retain the list filters in shared links. Per-entry navigation state
// remembers the source element and scroll offset without persisting them in links.
history.scrollRestoration='manual'
function urlFor(type,id){
  const params=new URLSearchParams()
  for(const [key,v] of Object.entries(filters))if(v!==defaultFilters[key])params.set(key,v)
  return '#'+(type?type+'/'+encodeURIComponent(id):'list')+(params.size?'?'+params:'')
}
function openDetail(type,id){
  const record=history.state||{}
  const fromList=!$('home').hidden
  const context=fromList?{y:scrollY,focus:id}:record.context
  history.replaceState({...record,y:scrollY,focus:fromList?id:undefined},'',location.href)
  history.pushState({context,depth:fromList?1:(record.depth||0)+1,y:0},'',urlFor(type,id))
  route()
}
function detailHTML(type,p){
  const article=type==='article'
  const text=article?p.bodyHtml:`<h2>适用场景</h2><p>${p.scenario}</p><h2>方案设计</h2>
    ${p.detailParagraphs.map(s=>'<p>'+s+'</p>').join('')}
    <blockquote>${p.architectureNotes}</blockquote><h2>交付清单</h2>
    <ul>${p.deliverables.map(d=>'<li>'+d+'</li>').join('')}</ul>
    <h2>能力分布</h2>${graph([p])}`
  return `<article class="prose">
    <div class="meta row"><b>${p.categoryLabel||p.category}</b>${p.date} · ${article?p.readingMinutes+' 分钟阅读':p.durationHint}</div>
    <h1 tabindex="-1" data-testid="detail-title" id="title">${p.title}</h1>
    <div class="tags">${tags(p.tags)}</div>
    <p class="lead">${p.summary}</p>
    <div data-testid="detail-body" class="body">${text}</div>
    ${article?`<div class="pager"><button data-testid="article-prev" data-article="${p.prevArticle.id}"><small>← 上一篇</small>${p.prevArticle.title}</button>
    <button data-testid="article-next" data-article="${p.nextArticle.id}"><small>下一篇 →</small>${p.nextArticle.title}</button></div>`:'<button class="primary" data-go="plan">查看档期与预算</button>'}
  </article>
  ${article?`<aside data-testid="article-toc" id="toc"><h3>文章目录</h3>
      ${p.toc.map(t=>`<a href="#${t.id}" data-section="${t.id}">${t.title}</a>`).join('')}
    </aside>`:''}`
}
let pendingGo
function route(){
  if(!ready)return
  $('toast').hidden=true
  if($('panel').open)$('panel').close()
  const [hash,qs]=location.hash.slice(1).split('?')
  const [type,identifier]=hash.split('/')
  const params=new URLSearchParams(qs)
  filters={query:params.get('query')||'',category:params.get('category')||'all',sortBy:params.get('sortBy')||'featured',favoritesOnly:params.get('favoritesOnly')==='true'}
  const saved=history.state||{}
  if(['article','project'].includes(type)&&identifier){
    let id=identifier
    try{id=decodeURIComponent(identifier)}catch{}
    $('home').hidden=true
    $('detail').hidden=false
    $('load').textContent='阅读内容载入中…'
    fresh('detail',opts=>api.getDetail({type,id},opts),({item})=>{
      $('load').textContent=''
      $('reader').innerHTML=detailHTML(type,item)
      all('.body table').forEach(table=>{
        const wrap=document.createElement('div')
        wrap.className='overflow';wrap.tabIndex=0;wrap.setAttribute('aria-label','横向滚动查看数据表')
        table.before(wrap);wrap.append(table)
        wrap.insertAdjacentHTML("beforebegin",'<small class="scrollTip">左右滑动查看完整表格 ↔</small>')
      })
      all('.body pre').forEach(pre=>pre.tabIndex=0)
      document.title=item.title+' · '+config.profile.name
      $('title').focus({preventScroll:true})
      scrollTo(0,saved.y||0)
    },e=>{
      $('load').textContent=''
      $('reader').innerHTML='<p>未能打开详情。请返回列表，或<button data-action="detail">重新加载</button></p>'
      scrollTo(0,0)
    })
  }else{
    jobs.detail?.abort()
    document.title=config.profile.studio
    $('detail').hidden=true
    $('home').hidden=false
    $('reader').replaceChildren()
    const restore=()=>{
      if($('home').hidden)return
      if(pendingGo){
        $(pendingGo)?.scrollIntoView()
        pendingGo=null
      }else{
        scrollTo(0,saved.y||0)
        if(saved.focus)all('[data-id]').find(el=>el.dataset.id===saved.focus)?.querySelector('[data-open]').focus({preventScroll:true})
      }
    }
    if(equal(filters,defaultFilters)){
      jobs.catalog?.abort()
      $('search').value=''
      $('sort').value=filters.sortBy
      all('[data-category]').forEach(b=>pressed(b,b.dataset.category===filters.category))
      renderCatalog(full);restore()
    }else search(restore)
  }
}
window.addEventListener('popstate',route)
$('back').onclick=()=>{
  const saved=history.state||{}
  if(saved.depth&&saved.context)history.go(-saved.depth)
  else{
    pendingGo=location.hash.startsWith('#article')?'notes':'projects'
    history.replaceState({y:0},'',urlFor())
    route()
  }
}
$('share').onclick=()=>copy(location.href,$('share'))
document.addEventListener('click',e=>{
  const b=e.target.closest('button,a')
  if(!ready||!b)return
  const {go,open,article,action,section}=b.dataset
  if(go){
    if($('home').hidden){pendingGo=go;history.pushState({},'',urlFor());route()}
    else $(go).scrollIntoView()
    if(go==='home')scrollTo(0,0)
  }
  if(open)openDetail(open,b.closest('[data-id]').dataset.id)
  if(article){
    // Keep rapid navigation relative to the requested article while its content loads.
    const order=full.articles.map(item=>item.id)
    const index=order.indexOf(article)
    if(index>=0){
      const links=all('[data-article]')
      links[0].dataset.article=order[(index+order.length-1)%order.length]
      links[1].dataset.article=order[(index+1)%order.length]
    }
    openDetail('article',article)
  }
  if(section){
    e.preventDefault()
    const heading=$(section)
    heading.tabIndex=-1;heading.focus({preventScroll:true});heading.scrollIntoView()
    all('#toc a').forEach(a=>a.setAttribute('aria-current',a===b?'location':'false'))
  }
  if(action==='all')changeFilters(defaultFilters)
  if(action==='retry')search()
  if(action==='detail')route()
})
document.addEventListener('keydown',e=>{
  if(!ready||e.isComposing||e.target.isContentEditable||e.target.closest('input,textarea,select,[role=textbox]'))return
  if(!$('home').hidden){
    const key=e.key.toLowerCase()
    if((e.ctrlKey||e.metaKey)&&!e.altKey&&['z','y'].includes(key)){
      e.preventDefault()
      if(key==='y'||e.shiftKey)move(future,past);else move(past,future)
    }else if(key==='/'&&!$('panel').open){
      e.preventDefault();$('search').focus()
    }
  }else if(e.key==='Escape')$('back').click()
})
start()

'use strict';
const api = window.LincheMockAPI;
const $ = id => document.getElementById(id);
const all = selector => Array.from(document.querySelectorAll(selector));
for (const el of all('[id]')) el.dataset.testid = el.id;
const join = (items, fn) => items.map(fn).join('');
const options = items => join(items,x => `<option value="${x.id ?? x.week}">${x.label}</option>`);
const toggle = (ids,id) => ids.includes(id) ? ids.filter(x=>x!==id) : [...ids,id];
const storeKey = 'linche-v1';
let saved = {};
try { saved = JSON.parse(localStorage.getItem(storeKey)) || {}; } catch {}
let {theme='light',favorites=[],draft={},attachment=null,work} = saved;
let config, weeks, estimate, submitting=false, timer;
const projects = new Map();
const past=[],future=[];
function save(){
  try { localStorage.setItem(storeKey,JSON.stringify({theme,favorites,draft,attachment,work})); }
  catch { notify('本地存储不可用，请保留此页面'); }
}
function notify(message){
  $('toast').textContent=message;
  $('toast').hidden=false;
  clearTimeout(timer);
  timer=setTimeout(()=> $('toast').hidden=true,2200);
}
function paintTheme(){
  document.documentElement.dataset.theme=theme;
  $('theme-toggle').textContent=theme==='light'?'◐':'☼';
}
paintTheme();
$('theme-toggle').onclick=()=>{theme=theme==='light'?'dark':'light'; paintTheme();save();};

// Independent request lanes keep the last completed view in place during edits.
function latest(){
  let controller, seq=0;
  return async (load,show,fail=err=>notify(err.message))=>{
    controller?.abort();
    const current=++seq;
    if (!load) return;
    controller=new AbortController();
    try {
      const data=await load({signal:controller.signal});
      if(current===seq) show(data);
    } catch(err){ if(current===seq && err.name!=='AbortError') fail(err); }
  };
}
const queryLane=latest(),detailLane=latest(),planLane=latest();
function setupProfile(p){
  $('bio').innerHTML=`<em>LIN CHE　/　${p.location}</em>
    <h1>${p.tagline.replace('，','，<br>')}</h1><strong>${p.name}　${p.title}</strong>
    <p>${p.bio}</p><button class="primary" data-go="plan">查看档期与预算 ↘</button>`;
  $('art').innerHTML=`<svg viewBox="0 0 360 310" fill="none" stroke="currentColor">
    <defs><pattern id="dots" width="14" height="14" patternUnits="userSpaceOnUse"><circle cx="1" cy="1" r=".75" fill="currentColor" stroke="none"/></pattern></defs>
    <rect width="360" height="310" fill="url(#dots)" opacity=".35"/>
    ${Array.from({length:36},(_,i)=>`<path d="M 24 ${100+i*4} C 130 ${350-i*7}, 205 ${-125+i*7}, 338 ${90+i*4}" stroke-width="1.3"/>`).join('')}
    <circle cx="256" cy="64" r="15" fill="var(--spot)" stroke="none"/></svg>`;
  $('demo-notice').textContent=p.demoNotice;
  $('emailNote').innerHTML=`<strong>${p.contactEmail}</strong><br>${p.contactEmailNote}`;
}
function setupCatalog(){
  $('category-filter').innerHTML=join(config.categories,c=>`<button data-testid="category-option" data-category="${c.id}">${c.label}</button>`);
  $('sort-control').innerHTML=options(config.sortOptions);
  $('search-input').oninput=e=>filter({query:e.target.value});
  $('sort-control').onchange=e=>filter({sortBy:e.target.value});
  $('favorite-filter').onclick=()=>filter({favoritesOnly:!filters.favoritesOnly});
}
const defaults={query:'',category:'all',sortBy:'featured',favoritesOnly:false};
let filters={...defaults};
function filter(patch){
  filters={...filters,...patch};
  remember();
  updateCatalog();
}
function updateCatalog(){
  $('search-input').value=filters.query;
  $('sort-control').value=filters.sortBy;
  $('favorite-filter').ariaPressed=String(filters.favoritesOnly);
  all('[data-category]').forEach(el=>el.ariaPressed=String(el.dataset.category===filters.category));
  $('findStatus').textContent='正在检索…';
  queryLane(o=>api.queryCatalog({...filters,favoriteIds:favorites},o),data=>{
    $('findStatus').textContent=`${data.projects.length} 份项目　/　${data.articles.length} 篇手记`;
    data.projects.forEach(p=>projects.set(p.id,p));
    $('empty-state').hidden=Boolean(data.projects.length+data.articles.length);
    $('project-list').innerHTML=join(data.projects,p=>`<section class="paper card" data-testid="project-card" data-id="${p.id}">
      <div class="row spread"><em>${p.categoryLabel}　/　${p.date}</em>
      <button data-testid="favorite-btn" data-fav="${p.id}"></button></div>
      <h3><button data-testid="project-open" data-project="${p.id}">${p.title} ↗</button></h3>
      <p>${p.summary}</p><div class="row spread"><span>${p.durationHint}</span>
      <button data-testid="compare-toggle" data-compare="${p.id}"></button></div></section>`)
      || (data.articles.length?'仅手记匹配，请往下阅读 ↓':'');
    $('article-list').innerHTML=join(data.articles,a=>`<div data-testid="article-card" data-id="${a.id}">
      <button data-testid="article-open" data-article="${a.id}"><em>${a.date}　·　${a.readingMinutes} min</em>
      <div><h3>${a.title}</h3><p>${a.summary}</p></div><span>↗</span></button></div>`) || '暂无匹配手记';
    markCards();
    restorePosition();
  },()=>{$('findStatus').innerHTML='<button data-retry>检索失败，再试一次</button>';});
}
function markCards(){
  for(const b of all('[data-fav]')){
    const on=favorites.includes(b.dataset.fav);
    b.ariaPressed=String(on);
    b.textContent=on?'★ 已收藏':'☆ 收藏';
  }
  for(const b of all('[data-compare]')){
    const on=work.ids.includes(b.dataset.compare);
    b.ariaPressed=String(on);
    b.textContent=on?'✓ 已对比':'＋ 加入对比';
  }
  $('compare-bar').hidden=!work.ids.length || $('home').hidden;
  $('compare-bar').firstElementChild.textContent=`已选 ${work.ids.length} / 3`;
}
function change(patch){
  const next={...work,...patch};
  if(JSON.stringify(next)===JSON.stringify(work)) return;
  past.push(work);
  future.length=0;
  syncWork(next);
}
function travel(from,to){
  if(!from.length)return;
  to.push(work);
  syncWork(from.pop());
}
function syncWork(next){
  const recalc=!estimate || JSON.stringify(work.plan)!==JSON.stringify(next.plan);
  work=next;
  save();
  $('workbench-undo').disabled=!past.length;
  $('workbench-redo').disabled=!future.length;
  markCards();
  if($('compare-panel').open) compare();
  if(recalc) evaluate();
}
$('workbench-undo').onclick=()=>travel(past,future);
$('workbench-redo').onclick=()=>travel(future,past);
$('compare-clear').onclick=()=>change({ids:[]});
$('compare-open').onclick=compare;
$('compare-close').onclick=()=>$('compare-panel').close();
document.addEventListener('keydown',e=>{
  if(e.isComposing || e.target.closest('input,textarea,select,[contenteditable]'))return;
  if(e.key==='Escape' && !$('compare-panel').open && !$('detail-view').hidden) return goBack();
  if(!e.ctrlKey && !e.metaKey)return;
  const key=e.key.toLowerCase();
  if(key!=='z' && key!=='y')return;
  e.preventDefault();
  $(key==='y'||e.shiftKey?'workbench-redo':'workbench-undo').click();
});
function compare(){
  const dialog=$('compare-panel');
  const group=work.ids.map(id=>projects.get(id)).filter(Boolean);
  if(!group.length)return dialog.close();
  const height=group.length*24+32;
  const tableRows=[
    ['项目',p=>p.title],['接入周期',p=>p.durationHint],['适用团队',p=>p.scenario],
    ['交付内容',p=>p.deliverables.join('<br>')],['复杂度',p=>p.depthScore],
    ...group[0].radarAxes.map(axis=>[axis,p=>p.metrics[axis]])
  ];
  $('comparison').innerHTML=`<div class="legend">${join(group,(p,i)=>`<span><b class="c${i}">${i+1}</b> ${p.title}</span>`)}</div>
    <svg data-testid="compare-chart" role="img" aria-label="各项目能力评分，满分 100" viewBox="0 0 620 ${2*height}">
    ${join(group[0].radarAxes,(axis,i)=>`<g transform="translate(${i%2*315},${Math.floor(i/2)*height+16})">
      <text>${axis}</text>
      ${join(group,(p,j)=>`<g transform="translate(0,${9+j*24})"><rect width="252" height="12" rx="3" fill="var(--line)"/>
      <rect width="${p.metrics[axis]*2.52}" height="12" rx="3" class="c${j}"/>
      <text x="262" y="12">${p.metrics[axis]}</text></g>`)}</g>`)}
    </svg><div class="scroll"><table>${join(tableRows,([label,get])=>`<tr><th>${label}</th>${join(group,p=>`<td>${get(p)}</td>`)}</tr>`)}</table></div>`;
  if(!dialog.open)dialog.showModal();
}

// Preserve a separate scroll position and filter snapshot on each navigation.
history.scrollRestoration='manual';
let pendingPosition=null, listPosition=0, origin=null, route='';
function remember(){
  history.replaceState({filters,listPosition,y:scrollY,origin},'');
}
function openDetail(type,id){
  if(!route){
    listPosition=scrollY;
    origin={type,id};
  }
  remember();
  history.pushState({filters,listPosition,origin,y:0},'',`#${type}/${encodeURIComponent(id)}`);
  navigate();
}
function goBack(section){
  remember();
  history.pushState({filters,listPosition,origin,y:listPosition},'',location.href.split('#')[0]);
  navigate(section);
}
function restorePosition(){
  if(!pendingPosition || route)return;
  const {y,target}=pendingPosition;
  pendingPosition=null;
  if(target) $(target).scrollIntoView();
  else{
    scrollTo(0,y);
    if(origin)all('[data-project],[data-article]').find(b=>b.dataset[origin.type]===origin.id)?.focus({preventScroll:true});
  }
}
function navigate(target){
  const state=history.state || {};
  filters=state.filters || {...defaults};
  listPosition=state.listPosition || 0;
  origin=state.origin;
  route=location.hash.slice(1);
  $('home').hidden=!!route;
  $('detail-view').hidden=!route;
  markCards();
  $('progress').style.width='0';
  pendingPosition=null;
  if(!route){
    detailLane();
    document.title=config.profile.studio;
    pendingPosition={target,y:state.y || 0};
    updateCatalog();
    return;
  }
  const [type,id]=route.split('/');
  $('detail-view').ariaBusy='true';
  detailLane(o=>api.getDetail({type,id},o),({item})=>{
    $('detail-view').ariaBusy='false';
    document.title=item.title+' · 林澈';
    $('detail-title').textContent=item.title;
    $('meta').textContent=[item.date,...item.tags].join('　/　');
    const article=type==='article';
    $('article-toc').innerHTML=article?'<em>本文目录</em>'+join(item.toc,t=>`<button data-section="${t.id}">${t.title}</button>`):'<em>项目档案</em>';
    $('detail-body').innerHTML=article?item.bodyHtml:`<blockquote>${item.scenario}</blockquote>${join(item.detailParagraphs,t=>`<p>${t}</p>`)}
      <h3>工程架构</h3><p>${item.architectureNotes}</p><h3>交付内容</h3><ul>${join(item.deliverables,t=>`<li>${t}</li>`)}</ul>
      <button data-compare="${item.id}"></button>`;
    for(const key of ['prev','next']){
      const button=$('article-'+key), link=item[key+'Article'];
      button.hidden=!article;
      button.disabled=!link;
      button.title=link?.title || '';
      button.onclick=()=>openDetail('article',link.id);
    }
    markCards();
    scrollTo(0,state.y || 0);
    $('detail-title').focus({preventScroll:true});
    trackReading();
  },err=>{
    $('detail-view').ariaBusy='false';
    $('detail-title').textContent=err.message;
    $('detail-body').innerHTML='<button data-reload>重新加载</button>';
    $('article-toc').innerHTML='';
    scrollTo(0,0);
  });
}
function trackReading(){
  if(!route)return;
  const buttons=all('[data-section]');
  const current=buttons.filter(b=>$(b.dataset.section)?.getBoundingClientRect().top<145).pop() || buttons[0];
  buttons.forEach(b=>b.ariaCurrent=b===current?'true':'false');
  $('progress').style.width=Math.min(100,scrollY/Math.max(1,document.documentElement.scrollHeight-innerHeight)*100)+'%';
}
$('detail-back').onclick=()=>goBack();
function setupPlanner(){
  const c=config.plannerCatalog;
  weeks=c.calendarWeeks;
  $('modes').innerHTML=join(c.modes,m=>`<button data-testid="est-type" data-mode="${m.id}"><b>${m.label}</b><br>${m.description}</button>`);
  $('addons').innerHTML=join(c.addons,a=>`<button data-testid="est-addon" data-addon="${a.id}">${a.label}　+${a.addWeeks} 周</button>`);
  $('est-scale').innerHTML=options(c.scales);
  $('est-start-week').innerHTML=options(weeks.filter(w=>w.selectableAsStart));
  $('est-scale').onchange=e=>plan({scaleId:e.target.value});
  $('est-start-week').onchange=e=>plan({startWeek:e.target.value});
  $('est-reset').onclick=()=>change({plan:config.defaultPlan});
  $('est-apply-to-contact').onclick=applyPlan;
}
function plan(patch){change({plan:{...work.plan,...patch}});}
function evaluate(){
  const p=work.plan;
  estimate=null;
  all('[data-mode]').forEach(b=>b.ariaPressed=String(p.modeId===b.dataset.mode));
  all('[data-addon]').forEach(b=>b.ariaPressed=String(p.addonIds.includes(b.dataset.addon)));
  $('est-scale').value=p.scaleId;
  $('est-start-week').value=p.startWeek;
  $('est-apply-to-contact').disabled=true;
  $('est-result').ariaBusy='true';
  $('conflict').textContent='正在核对档期…';
  planLane(o=>api.evaluatePlan(p,o),showPlan,err=>{
    $('est-result').ariaBusy='false';
    $('conflict').innerHTML='<button data-recalculate>测算失败，点击重试</button>';
  });
}
const budget=e=>`¥${e.budgetMinK}k – ${e.budgetMaxK}k`;
function showPlan(e){
  estimate=e;
  const start=weeks.findIndex(w=>w.week===e.startWeek);
  const blocked=e.conflict.hasConflict;
  $('est-result').ariaBusy='false';
  $('est-result').innerHTML=`<em>参考预算　/　人民币</em><h2>${budget(e)}　·　${e.totalWeeks} 周</h2>${e.startWeekLabel} — ${e.endWeekLabel}`;
  $('calendar').innerHTML=join(weeks,(w,i)=>`<span class="${w.busy?'busy':''} ${i>=start && i<start+e.totalWeeks?'selected':''}" title="${w.busyReason || w.label}">${w.week.slice(-2)}<br>${w.busy?'忙':'闲'}</span>`);
  const next=weeks.find((w,i)=>i>start && w.selectableAsStart && i+e.totalWeeks<=weeks.length && weeks.slice(i,i+e.totalWeeks).every(x=>!x.busy));
  $('conflict').innerHTML=blocked?`<div class="warning">${e.conflict.message}</div>`+
    (next?`<button data-shift="${next.week}">一键顺延至 ${next.label} →</button>`:'请减少附加模块或缩小规模。'):'✓ 所选档期连续空闲';
  $('est-milestones').innerHTML=join(e.milestones,m=>`<div><em>${m.phase}　·　${m.weekRangeLabel}　/　${m.weeks} 周</em><h4>${m.title}</h4>${m.deliverable}</div>`);
  $('est-apply-to-contact').disabled=blocked || submitting;
}
function applyPlan(){
  if(!estimate || estimate.conflict.hasConflict || submitting)return;
  const e=estimate;
  const titles=work.ids.map(id=>projects.get(id)?.title).filter(Boolean);
  const summary=`【合作方案】${[e.modeLabel,e.scaleLabel,...e.addonLabels].join(' / ')}，${e.startWeekLabel} 至 ${e.endWeekLabel}，共 ${e.totalWeeks} 周，${budget(e)}`+
    (titles.length?'\n对比项目：'+titles.join('、'):'');
  const field=$('contact-message');
  const notes=attachment?.summary?field.value.replace(attachment.summary,'').trimEnd():field.value;
  attachment={summary,planSnapshot:work.plan,comparedProjectIds:work.ids};
  field.value=[notes,summary].filter(Boolean).join('\n');
  field.dispatchEvent(new Event('input'));
  showAttachment();
  $('contact').scrollIntoView();
  field.focus({preventScroll:true});
}
function showAttachment(){
  $('attachment').innerHTML=attachment?'<button type="button" data-remove>移除已带入的方案 ×</button>':'';
}
const form=document.querySelector('form');
const fields=['name','email','message'];
const errors={
  name:v=>!v || v.length>60?'请填写 1–60 字姓名或团队称呼':'',
  email:v=>/^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(v)?'':'请输入有效的回复邮箱',
  message:v=>v.length<10 || v.length>500?'留言需在 10–500 字之间':''
};
function error(message=''){
  $('contact-error').hidden=!message;
  $('contact-error').textContent=message;
}
function validate(key){
  const field=$('contact-'+key);
  const hint=errors[key](field.value.trim());
  field.ariaInvalid=String(!!hint);
  field.nextElementSibling.textContent=hint;
  return !!hint;
}
function count(){ $('counter').textContent=`${$('contact-message').value.trim().length} / 500`; }
for(const key of fields){
  const field=$('contact-'+key);
  field.value=draft[key] || '';
  field.oninput=()=>{
    draft[key]=field.value;
    save();count();
    if(field.ariaInvalid==='true') validate(key);
    error();
    $('contact-receipt').hidden=true;
  };
}
count();showAttachment();
form.onsubmit=async event=>{
  event.preventDefault();
  if(submitting)return;
  error();
  const invalid=fields.filter(validate);
  if(invalid.length){
    error('请检查标出的字段。');
    $('contact-'+invalid[0]).focus();
    return;
  }
  submitting=true;
  const submit=$('contact-submit');
  form.querySelector('fieldset').disabled=true;
  submit.disabled=true;
  submit.textContent='提交中…';
  $('est-apply-to-contact').disabled=true;
  try{
    const result=await api.submitInquiry({...draft,planSnapshot:attachment?.planSnapshot,comparedProjectIds:attachment?.comparedProjectIds || work.ids});
    const receipt=$('contact-receipt');
    receipt.querySelector('h3').textContent='咨询已收到 · '+result.inquiryId;
    receipt.querySelector('div').textContent=result.formattedSummary;
    receipt.hidden=false;
    draft={};attachment=null;
    form.reset();count();showAttachment();save();
    receipt.focus();
  }catch(err){
    error(err.message);
  }finally{
    submitting=false;
    submit.disabled=false;
    form.querySelector('fieldset').disabled=false;
    submit.textContent='提交咨询 ↗';
    $('est-apply-to-contact').disabled=!estimate || estimate.conflict.hasConflict;
  }
};
$('contact-copy').onclick=async e=>{
  const b=e.currentTarget;
  const source=$('contact-receipt').querySelector('div');
  try{
    await navigator.clipboard.writeText(source.textContent);
    b.textContent='✓ 已复制';
  }catch{
    const range=document.createRange();
    range.selectNodeContents(source);
    getSelection().removeAllRanges();
    getSelection().addRange(range);
    b.textContent=document.execCommand('copy')?'✓ 已复制':'已选中，请手动复制';
  }
  setTimeout(()=>b.textContent='复制回执',2400);
};
document.addEventListener('click',event=>{
  const button=event.target.closest('button');
  if(!button || !config)return;
  const d=button.dataset;
  if(d.go) route?goBack(d.go):$(d.go).scrollIntoView();
  if(d.category)filter({category:d.category});
  if('query' in d)filter({...defaults,query:d.query});
  if('retry' in d)updateCatalog();
  if('reload' in d)navigate();
  if(d.fav){
    favorites=toggle(favorites,d.fav);
    save();markCards();
    if(filters.favoritesOnly)updateCatalog();
  }
  if(d.compare){
    const ids=toggle(work.ids,d.compare);
    if(ids.length>3)return notify('最多同时对比 3 份项目，请先移除一份。');
    change({ids});
  }
  if(d.project)openDetail('project',d.project);
  if(d.article)openDetail('article',d.article);
  if(d.section)$(d.section)?.scrollIntoView();
  if(d.mode)plan({modeId:d.mode});
  if(d.addon)plan({addonIds:toggle(work.plan.addonIds,d.addon)});
  if(d.shift)plan({startWeek:d.shift});
  if('recalculate' in d)evaluate();
  if('remove' in d){
    const field=$('contact-message');
    field.value=field.value.replace(attachment.summary,'').trimEnd();
    attachment=null;showAttachment();
    field.dispatchEvent(new Event('input'));
  }
});
async function start(){
  const [bootstrap,catalog]=await Promise.all([api.getBootstrap(),api.queryCatalog()]);
  config=bootstrap;
  catalog.projects.forEach(p=>projects.set(p.id,p));
  work ||= {ids:[],plan:config.defaultPlan};
  setupProfile(config.profile);
  setupCatalog();setupPlanner();syncWork(work);
  navigate();
  window.onpopstate=()=>navigate();
  window.addEventListener('scroll',()=>{
    if(!pendingPosition && $('detail-view').ariaBusy!=='true')remember();
    trackReading();
  },{passive:true});
}
start().catch(err=>{$('bio').textContent=err.message+' 请刷新重试。';});

"use strict";

const paths = {
  search: "M21 21l-5-5 M18 10.5a7.5 7.5 0 1 1-15 0a7.5 7.5 0 1 1 15 0",
  undo: "M4 9h10a6 6 0 0 1 0 12h-2 M9 3l-6 6 6 6",
  redo: "M20 9H10a6 6 0 0 0 0 12h2 M15 3l6 6-6 6",
  menu:"M3 6h18 M3 12h18 M3 18h18",
  moon:"M20.8 14a9.2 9.2 0 0 1-11-11A9.2 9.2 0 1 0 20.8 14Z",
  sun:"M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0M12 2V0M12 24v-2M2 12H0M24 12h-2M5 5 3 3M21 21l-2-2M5 19l-2 2M21 3l-2 2",
  arrow:"M3 12h18m-7-7 7 7-7 7", left:"M21 12H3m7 7-7-7 7-7", up:"M12 21V3m-7 7 7-7 7 7",
  diagonal:"M5 19 19 5M6 5h13v13", down:"M12 3v18m-7-7 7 7 7-7",
  pin:"M20 10c0 5-8 12-8 12S4 15 4 10a8 8 0 1 1 16 0ZM15 10a3 3 0 1 1-6 0 3 3 0 1 1 6 0Z",
  info:"M21.5 12a9.5 9.5 0 1 1-19 0 9.5 9.5 0 1 1 19 0 M12 11v6 M12 7v.5",
  bookmark:"M5 21V5q0-2 2-2h10q2 0 2 2v16l-7-5Z",
  sort:"M2 6h14M2 12h10M2 18h6 M19 10v11l-3-3m3 3 3-3",
  plus:"M5 12h14M12 5v14", check:"M3 12l6 6L21 6", close:"M5 5l14 14M5 19 19 5",
  clock:"M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0 M12 6v6l4 2",
  reset:"M4 4v6h6M4 10a8.5 8.5 0 1 1 1 7",
  link:"M9 15l6-6M10 7l3-3a5 5 0 0 1 7 7l-3 3M7 10l-3 3a5 5 0 0 0 7 7l3-3",
  copy:"M9 9h12v12H9zM5 15H3V3h12v2",
  layers:"M2 7l10-5 10 5-10 5ZM2 12l10 5 10-5M2 17l10 5 10-5",
  calendar:"M3 5h18v16H3ZM7 3v4M17 3v4M3 10h18M8 14h1M14 14h1M8 17h1",
  warning:"M12 2 1 21h22ZM12 10v4M12 17v.5"
};

function icon(key) {
  return `<svg class="icon" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${paths[key]}"/></svg>`;
}

// Isometric surface sampled along two axes, with three benchmark locations.
function terrain() {
  const z = (x,y) => 102*Math.exp(-((x-.38)**2*19+(y-.51)**2*17))
                    + 56*Math.exp(-((x-.72)**2*24+(y-.23)**2*31))
                    + 30*Math.exp(-((x-.64)**2*22+(y-.85)**2*35));
  const point = (x,y,d=-z(x,y)) => [+(244 + (x-y)*208).toFixed(1), +(77+(x+y)*89+d).toFixed(1)];
  const path = (d,more='') => `<path d="${d}" ${more}/>`;
  const grid = (n,depth) => {
    let mesh='';
    for(let i=0; i<=n; i++) {
      for(const flip of [true,false]){
        let d='';
        for(let j=0; j<=n; j++){
          const u=flip?i:j, v=flip?j:i;
          d+=(j?'L':'M')+point(u/n,v/n,depth);
        }
        mesh+=path(d);
      }
    }
    return mesh;
  };
  const marker=(u,v,id,side)=>{
    const [x,y]=point(u,v);
    const lift = id==='01'?15:30;
    return `<g stroke-width="1">
      ${path(`M${x} ${y}v-${lift}l${side*23} -23h${side*28}`)}
      <circle cx="${x}" cy="${y}" r="4" fill="currentColor" stroke="var(--bg)" stroke-width="1.8"/>
      <text x="${x+side*54}" y="${y-lift-20}" stroke="var(--bg)" stroke-width="5" paint-order="stroke" fill="currentColor" text-anchor="${side===1?'start':'end'}">${id}</text>
    </g>`;
  };
  return `<svg class="terrain" viewBox="0 0 490 315" fill="none" stroke="currentColor" aria-hidden="true">
    <defs><pattern id="dot" width="14" height="14" patternUnits="userSpaceOnUse"><circle cx="1" cy="1" r=".7" fill="currentColor" stroke="none"/></pattern></defs>
    <rect x="22" y="20" width="445" height="270" fill="url(#dot)" opacity=".22" stroke="none"/>
    <path d="M10 23h12M16 17v12M468 23h12M474 17v12M10 290h12M16 284v12M468 290h12M474 284v12"/>
    <g stroke-width=".8" opacity=".36" stroke-dasharray="4 4">${path('M36 166v40 M452 166v40 M244 255v40 M244 77v40')}</g>
    <g opacity=".36" stroke-width=".65">${grid(12,39)}</g>
    <path d="M36 187l208 89 208-89-208-89Z" fill="currentColor" fill-opacity=".075" stroke-width=".65"/>
    <g stroke-width=".85" stroke-linejoin="round">${grid(36)}</g>
    ${marker(.37,.49,'01',-1)}${marker(.72,.23,'02',1)}${marker(.64,.85,'03',-1)}
  </svg>`;
}

function projectMark(index) {
  const forms = [
    '<path d="m4 11 12-6 12 6-12 6Zm0 5 12 6 12-6M4 21l12 6 12-6"/>',
    '<path d="M7 10v12l9 5 9-5V10l-9-5ZM7 10l9 5 9-5M16 15v12"/><circle cx="16" cy="15" r="2.3"/><circle cx="7" cy="10" r="2.3"/><circle cx="25" cy="10" r="2.3"/>',
    '<ellipse cx="14" cy="8" rx="10" ry="4"/><path d="M4 8v13q0 4 10 4M4 14q0 4 10 4M24 8v5M25 24l4 4"/><circle cx="21" cy="20" r="5"/>',
    '<path d="M5 15V6h9m4 0h9v9M5 18v8h9m4 0h9v-8M9 16h14m-7-7v14"/><circle cx="16" cy="16" r="4"/>'
  ];
  return `<svg class="mark mark${index}" viewBox="0 0 32 32" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true">${forms[(index-1)%forms.length]}</svg>`;
}

function comparisonChart(items, width) {
  const mobile = width < 570;
  const left = mobile ? 9 : 121, span = width - left - 42;
  const row = mobile?20:18, title = mobile?24:0;
  const group = title + row*items.length+14;
  const axes=items[0].radarAxes;
  const rects=axes.map((axis,a)=>{
    const y=6+group*a;
    const data=items.map(item=>item.metrics[axis]);
    return `<g transform="translate(0 ${y})">
      <text x="${mobile?left:0}" y="${mobile?15:row*items.length/2+5}" fill="currentColor">${axis}</text>
      ${data.map((value,i)=>{
        const top=title+i*row, w=span*value/100;
        return `<g transform="translate(${left} ${top})">
          <rect y="4" width="${span}" height="9" rx="3" fill="var(--line)"/>
          <rect y="4" width="${w}" height="9" rx="3" fill="var(--series${i})"><title>${items[i].title} · ${axis} ${value}</title></rect>
          <text x="${w+6}" y="13" fill="currentColor" font-weight="${value===Math.max(...data)?750:450}">${value}</text>
        </g>`;
      }).join('')}
    </g>`;
  }).join('');
  return `<svg data-testid="compare-chart" width="100%" viewBox="0 0 ${width} ${axes.length*group+5}" role="img" aria-label="分项目能力对比，满分 100 分" style="font-size:14px">${rects}</svg>`;
}

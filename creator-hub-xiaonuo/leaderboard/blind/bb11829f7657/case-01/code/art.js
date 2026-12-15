// Seeded pen-and-wash panorama. All coordinates are in the original 840 × 330 print.
function landscape(dark) {
  const c = document.getElementById('vista').getContext('2d',{willReadFrequently:true})
  c.setTransform(2,0,0,2,0,0)
  let seed = 18531
  const rand = () => (seed = seed*16807%2147483647)/2147483647
  const paper = dark ? '#192725' : '#f5f4ec'
  const ink = dark ? '#b4d1c4' : '#143f39'
  const scarlet = dark ? '#ed926f' : '#d86142'
  function line(x,y,a,b,w=.5,color=ink) {
    c.strokeStyle=color; c.lineWidth=w; c.beginPath(); c.moveTo(x,y); c.lineTo(a,b); c.stroke()
  }
  function pine(x,y,h) {
    const dx=(rand()-.5)*h*.18
    line(x,y,x+dx,y-h,h*.035)
    for(let i=1;i<20;i++){
      let side=i%2?1:-1, t=(i+rand())/24, w=(.06+.17*t)*h*rand()
      let a=x+dx*(1-t), b=y-h+h*t
      line(a,b,a+side*w,b+w*.43,h*.046)
      line(a,b,a+side*w*.7,b+w*.9,h*.032)
    }
  }
  function ridge(points, bottom,opacity,size) {
    let values=[]
    function split(x,y,X,Y,rough){
      if(X-x<=1){ values[x]=y;return }
      const m=(x+X)>>1,n=(y+Y)*.5+(rand()-.5)*rough
      split(x,y,m,n,rough*.57); split(m,n,X,Y,rough*.57)
    }
    points.slice(1).forEach(([x,y],i)=>split(...points[i],x,y,(x-points[i][0])*.32))
    c.fillStyle=paper
    c.beginPath();c.moveTo(0,bottom)
    values.forEach((y,x)=>c.lineTo(x,y))
    c.lineTo(840,bottom);c.closePath();c.fill()
    const g=c.createLinearGradient(0,Math.min(...values),0,bottom)
    g.addColorStop(0,ink); g.addColorStop(1,ink+'35')
    c.fillStyle=g; c.globalAlpha=opacity; c.fill()
    values.forEach((y,x)=>{
      c.globalAlpha=opacity*(.2+.8*rand())
      if(rand()<.33 && size) pine(x,y+3,3+size*rand()**2)
      const len=(bottom-y)*rand()*.89
      if(rand()<.74) line(x,y,x-len*.47,y+len,rand()*.76)
    })
    c.globalAlpha=1
  }
  c.fillStyle=paper;c.fillRect(0,0,840,330)
  c.fillStyle=scarlet;c.beginPath();c.arc(475,92,45,0,2*Math.PI);c.fill()
  ridge([[0,195],[123,164],[194,185],[282,131],[333,162],[408,123],[450,133],[493,114],[567,155],[697,71],[840,96]],226,.18,0)
  ridge([[0,225],[175,194],[255,170],[329,202],[404,182],[475,159],[503,164],[588,122],[628,128],[680,110],[714,122],[802,83],[840,109]],232,.33,3)
  ridge([[0,236],[207,222],[285,217],[382,203],[462,217],[504,204],[591,174],[635,192],[746,133],[840,152]],239,.56,8)
  ridge([[0,248],[144,228],[265,240],[422,222],[504,241],[561,227],[647,206],[687,212],[743,178],[812,144],[840,144]],249,.81,17)
  for(let i=0;i<1050;i++){
    let x=rand()*840,y=247+rand()*83
    c.globalAlpha=rand()*.26
    line(x,y,x+4+rand()*52,y+rand()*.65,.3+rand()*.7,Math.abs(x-462)<rand()*36?scarlet:ink)
  }
  c.globalAlpha=1
  // Distant skiff and boatman.
  c.fillStyle=ink
  c.beginPath();c.moveTo(400,273);c.quadraticCurveTo(416,277,450,272)
  c.quadraticCurveTo(445,279,407,278);c.fill()
  line(411,273,414,262,2);line(418,274,414,264,1.5);line(403,257,428,278,.9)
  line(414,262,414,260,3);line(411,260,417,260,1)
  for(let i=0;i<23;i++) line(404+rand()*30,279+i*.34,419+rand()*30,279+i*.34,.3,ink+'66')
  for(let i=0;i<7;i++){
    let x=304+rand()*99,y=65+rand()*36,r=2+rand()*4
    line(x-r,y-r*.4,x,y,1);line(x,y,x+r,y-r*.72,1)
  }
  ridge([[0,355],[105,355],[210,355],[315,355],[420,355],[498,330],[588,314],[645,305],[702,282],[764,277],[840,242]],341,.96,35)
  ;[[696,298,62],[720,298,38],[776,287,93],[799,278,75],[830,263,109]].forEach(v=>pine(...v))
  const pixels=c.getImageData(0,0,1680,660)
  for(let i=0;i<pixels.data.length;i+=4) {
    let noise=(rand()-.5)*21
    for(let j=0;j<3;j++)pixels.data[i+j]+=noise
  }
  c.putImageData(pixels,0,0)
}

// Parametric line studies for the project catalogue.
function study(n) {
  let lines=''
  for(let j=0;j<31;j++) {
    let d=''
    for(let i=0;i<=90;i++) {
      const a=i/90*Math.PI*2, b=j/30, r=25+7*Math.sin(3*a+4*b)
      const [x,y]=[
        [49+31*Math.cos(a), 30+b*41+12*Math.sin(a)+7*Math.cos(a*2+b*4)],
        [49+r*Math.cos(a+b*2), 49+r*Math.sin(a+b*2)+16*(b-.5)],
        [49+33*Math.cos(a)*Math.cos(b*3.14)-9*Math.sin(a),49+32*Math.sin(a)+6*Math.cos(a)*Math.sin(b*3.14)],
        [49+30*Math.cos(a+b*2),49+32*Math.sin(a+b*2)*Math.cos(3*b)]
      ][n%4]
      d+=(i?'L':'M')+x.toFixed(1)+' '+y.toFixed(1)
    }
    lines+='<path d="'+d+'"/>'
  }
  return '<svg aria-hidden="true" class="study s'+n+'" viewBox="0 0 98 98" fill="none" stroke="currentColor" stroke-width=".64">'+lines+'</svg>'
}

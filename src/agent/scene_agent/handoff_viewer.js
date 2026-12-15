// World-space bind poses come from the re-imported model. One test drives one
// joint, so the driven body and its entire subtree share one rigid transform.
function makeViewer(stage, invalidate) {
  const surface = stage.querySelector('#model'), grid = stage.querySelector('#grid');
  const gl = surface.getContext('webgl', {alpha:true, antialias:true});
  if (!gl) throw Error('请在支持 WebGL 的浏览器中打开此页，并开启图形加速。');
  const overlay = stage.querySelector('#marks').getContext('2d');
  const add = (a,b) => a.map((v,i)=>v+b[i]);
  const sub = (a,b) => a.map((v,i)=>v-b[i]);
  const mul = (a,s) => a.map(v=>v*s);
  const dot = (a,b) => a[0]*b[0]+a[1]*b[1]+a[2]*b[2];
  const cross = (a,b) => [a[1]*b[2]-a[2]*b[1],a[2]*b[0]-a[0]*b[2],a[0]*b[1]-a[1]*b[0]];
  const norm = a => mul(a,1/(Math.hypot(...a)||1));
  const program = gl.createProgram();
  function attach(type,src) {
    const shader = gl.createShader(type);
    gl.shaderSource(shader,src);
    gl.compileShader(shader);
    if (!gl.getShaderParameter(shader,gl.COMPILE_STATUS)) throw Error('无法初始化三维画面，请更新浏览器。');
    gl.attachShader(program,shader);
  }
  attach(gl.VERTEX_SHADER, [
    'attribute vec3 xyz, normal;',
    'uniform vec3 center, axis, pivot, color, scale, motion;',
    'uniform mat3 view;',
    'varying vec3 rgb;',
    'vec3 turn(vec3 a) {',
    '  return motion.x*a + motion.y*cross(axis,a) + (1.-motion.x)*axis*dot(axis,a);',
    '}',
    'void main() {',
    '  vec3 p = turn(xyz-pivot)+pivot+axis*motion.z;',
    '  gl_Position = vec4(scale*(view*(p-center)),1.);',
    '  vec3 n = view*turn(normal);',
    '  if(n.z<0.) n=-n;',
    '  vec3 light = normalize(vec3(-.45,.82,.56));',
    '  float spec = pow(max(0.,dot(n,normalize(light+vec3(0,0,1)))),28.);',
    '  rgb = color*(.52+.22*n.z+.46*max(0.,dot(n,light)))+vec3(.13*spec+.035);',
    '}'
  ].join('\n'));
  attach(gl.FRAGMENT_SHADER, 'precision mediump float; varying vec3 rgb; uniform vec4 pick; void main(){gl_FragColor=pick.a>0.?pick:vec4(rgb,1.);}');
  gl.linkProgram(program);
  if(!gl.getProgramParameter(program,gl.LINK_STATUS)) throw Error('无法加载三维画面。');
  gl.useProgram(program);
  gl.enable(gl.DEPTH_TEST);
  const u = {};
  for (const k of ['center','axis','pivot','color','scale','view','motion','pick']) u[k]=gl.getUniformLocation(program,k);
  const pos=gl.getAttribLocation(program,'xyz'), normal=gl.getAttribLocation(program,'normal');
  gl.enableVertexAttribArray(pos);
  gl.enableVertexAttribArray(normal);
  const decode = s=>Uint8Array.from(atob(s),c=>c.charCodeAt(0)).buffer;
  function unpack(m) {
    const packed = new Uint16Array(decode(m.vertices));
    const faces = new Uint32Array(decode(m.faces));
    const coords = Float32Array.from(packed,(v,i)=>m.lo[i%3]+(m.hi[i%3]-m.lo[i%3])*v/65535);
    const arr = new Float32Array(faces.length*6);
    for(let i=0;i<faces.length;i+=3) {
      const a=faces[i]*3,b=faces[i+1]*3,c=faces[i+2]*3;
      const x=coords[b]-coords[a], y=coords[b+1]-coords[a+1], z=coords[b+2]-coords[a+2];
      const X=coords[c]-coords[a], Y=coords[c+1]-coords[a+1], Z=coords[c+2]-coords[a+2];
      const nx=y*Z-z*Y, ny=z*X-x*Z, nz=x*Y-y*X, length=Math.hypot(nx,ny,nz)||1;
      for(let j=i;j<i+3;j++) {
        const offset=j*6, v=faces[j]*3;
        arr[offset]=coords[v]; arr[offset+1]=coords[v+1]; arr[offset+2]=coords[v+2];
        arr[offset+3]=nx/length; arr[offset+4]=ny/length; arr[offset+5]=nz/length;
      }
    }
    const buffer=gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER,buffer);
    gl.bufferData(gl.ARRAY_BUFFER,arr,gl.STATIC_DRAW);
    return {buffer, count:faces.length, body:m.body, device:m.device, lo:m.lo, hi:m.hi};
  }
  let raw, meshes=[], visible=[], bound, zoom, az, el, w, h, right, up, back, scale, center, drag, wide;
  let selection, savedView, onPick;
  const project = p => {
    const v=sub(p,center);
    return [w/2+scale*dot(right,v),h/2-scale*dot(up,v)];
  };
  function line(ctx,a,b) {
    ctx.beginPath(); ctx.moveTo(...a); ctx.lineTo(...b); ctx.stroke();
  }
  function layout() {
    if(!bound) return;
    w=stage.clientWidth; h=stage.clientHeight;
    if(!w||!h) return;
    const ratio=Math.min(2,window.devicePixelRatio||1);
    for(const canvas of [grid,surface,overlay.canvas]) {
      if(canvas.width!==Math.round(w*ratio)) canvas.width=Math.round(w*ratio);
      if(canvas.height!==Math.round(h*ratio)) canvas.height=Math.round(h*ratio);
    }
    gl.viewport(0,0,surface.width,surface.height);
    overlay.setTransform(ratio,0,0,ratio,0,0);
    right=[Math.cos(az),Math.sin(az),0];
    back=[Math.sin(az)*Math.cos(el),-Math.cos(az)*Math.cos(el),Math.sin(el)];
    up=cross(back,right);
    const {lo,hi}=selection?.mesh&&selection.mode!=='context'?selection.mesh:bound;
    const size=sub(hi,lo), span=Math.max(...size,.001);
    center=mul(add(hi,lo),.5);
    const projected = v => dot(v.map(Math.abs),size);
    scale=zoom*Math.min(w*.88/(projected(right)||span),h*(w<630 ? .74 : .92)/(projected(up)||span));
    if(selection) {
      if(selection.mode==='context'&&selection.mesh) {
        // Keep the selected body in frame while zooming into the assembly.
        const target=mul(add(selection.mesh.hi,selection.mesh.lo),.5);
        if(zoom>1) center=add(center,mul(sub(target,center),1-1/zoom));
      } else scale*=selection.mode==='near' ? .45 : .86;
    }
    const g=grid.getContext('2d');
    g.setTransform(ratio,0,0,ratio,0,0);
    g.clearRect(0,0,w,h);
    const floor=[center[0],center[1],lo[2]];
    const step=span/9, extent=step*40;
    for(let i=-40;i<=40;i++) {
      g.strokeStyle=i%5?'#9bb6c025':'#93aeba44';
      line(g,project(add(floor,[i*step,-extent,0])),project(add(floor,[i*step,extent,0])));
      line(g,project(add(floor,[-extent,i*step,0])),project(add(floor,[extent,i*step,0])));
    }
    const [x,y]=project(floor);
    g.save(); g.translate(x,y); g.scale(span*scale*.4,span*scale*.09);
    const shadow=g.createRadialGradient(0,0,0,0,0,1);
    shadow.addColorStop(0,'#405e6b35'); shadow.addColorStop(1,'#405e6b00');
    g.fillStyle=shadow; g.fillRect(-1,-1,2,2); g.restore();
    invalidate();
  }
  function reset() {
    az=.46; el=.24; zoom=1;
    layout();
  }
  function locate(part,mode,choose) {
    if(!selection) savedView={az,el,zoom};
    const mesh=visible.find(m=>m.device===part.device && m.body===part.body && m.count);
    selection={mesh,mode:mesh?mode:'context',id:part.id};
    onPick=choose;
    zoom=1;
    layout();
    return !!mesh;
  }
  function endLocate() {
    if(!selection) return;
    selection=onPick=undefined;
    ({az,el,zoom}=savedView);
    layout();
  }
  function markPart() {
    const ctx=overlay,{mesh,id,mode}=selection;
    ctx.clearRect(0,0,w,h);
    if(!mesh||mode==='alone') return;
    const pt=project(mul(add(mesh.hi,mesh.lo),.5));
    const [px,py]=pt;
    ctx.font='bold 13px system-ui';
    const width=Math.min(142,ctx.measureText(id).width+23,w*.39);
    const x=Math.max(8,Math.min(w-width-8,px<w*.45?px+Math.min(100,w*.21):px-Math.min(100,w*.21)-width));
    const y=Math.max(12,Math.min(h-55,py+(py<h*.34?38:-62)));
    const end=[x+width/2,y+13];
    ctx.strokeStyle='white';ctx.lineWidth=4;line(ctx,pt,end);
    ctx.strokeStyle='#96217e';ctx.lineWidth=1.6;line(ctx,pt,end);
    ctx.beginPath();ctx.arc(px,py,4,0,2*Math.PI);ctx.fillStyle='#a31a85';ctx.fill();
    ctx.strokeStyle='white';ctx.lineWidth=2;ctx.stroke();
    ctx.beginPath();ctx.roundRect(x,y,width,26,7);ctx.fillStyle='#86196f';ctx.fill();
    ctx.textAlign='center';ctx.fillStyle='white';ctx.fillText(id,end[0],y+18,width-12);
  }
  function focus(data,axes,full) {
    wide=full;
    if(data!==raw) {
      meshes.forEach(m=>gl.deleteBuffer(m.buffer));
      meshes=data.map(unpack);
      raw=data;
    }
    const bodies=new Set(axes.flatMap(a=>a.moving)), devices=new Set(axes.map(a=>a.device));
    visible=meshes.filter(m=>full||devices.has(m.device)||bodies.has(m.body));
    if(!visible.length) throw Error('该设备没有可显示的几何模型，请检查 DAE 文件。');
    bound={lo:[Infinity,Infinity,Infinity],hi:[-Infinity,-Infinity,-Infinity]};
    for(const m of visible) for(let i=0;i<3;i++) {
      bound.lo[i]=Math.min(bound.lo[i],m.lo[i]);
      bound.hi[i]=Math.max(bound.hi[i],m.hi[i]);
    }
    reset();
  }
  function marker(a) {
    const ctx=overlay, axis=a.axis, pos=a.anchor, pt=project(pos);
    ctx.clearRect(0,0,w,h);
    const v=norm(cross(axis,Math.abs(axis[2])>.9?[0,1,0]:[0,0,1]));
    const t=cross(axis,v), r=Math.min(w,h)*(a.tool==='parallel_gripper' ? .048 : .084)/scale;
    const ends=[project(add(pos,mul(axis,-1.55*r))), project(add(pos,mul(axis,1.55*r)))];
    ctx.strokeStyle='#fff'; ctx.lineWidth=4; line(ctx,...ends);
    ctx.strokeStyle='#d1520b'; ctx.lineWidth=1.8; ctx.setLineDash([5,3]); line(ctx,...ends); ctx.setLineDash([]);
    if(a.kind==='revolute') {
      ctx.beginPath();
      for(let i=0;i<=64;i++) {
        const phi=i*Math.PI/32;
        ctx.lineTo(...project(add(pos,add(mul(v,r*Math.cos(phi)),mul(t,r*Math.sin(phi))))));
      }
      ctx.strokeStyle='#ffffffbb'; ctx.lineWidth=4; ctx.stroke();
      ctx.strokeStyle='#ff8228'; ctx.lineWidth=2; ctx.stroke();
    }
    ctx.fillStyle='#ff832e'; ctx.beginPath(); ctx.arc(...pt,5,0,2*Math.PI); ctx.fill();
    ctx.strokeStyle='#fff'; ctx.lineWidth=2; ctx.stroke();
    const sign=pt[0]<w*.5?-1:1;
    const x=Math.max(30,Math.min(w-30,pt[0]+sign*Math.min(112,w*.23)));
    const y=Math.max(65,Math.min(h-48,pt[1]-37));
    ctx.strokeStyle='#d86011'; ctx.lineWidth=1.5; line(ctx,pt,[x,y]);
    ctx.fillStyle='#ba4904'; ctx.beginPath();
    ctx.roundRect(x-23,y-12,46,24,7); ctx.fill();
    ctx.textAlign='center'; ctx.font='bold 13px system-ui'; ctx.fillStyle='white'; ctx.fillText(a.label,x,y+4.5);
  }
  function camera(r,v,b,c,sx,sy) {
    gl.uniformMatrix3fv(u.view,false,[0,1,2].flatMap(i=>[r[i],v[i],b[i]]));
    gl.uniform3fv(u.center,c);
    gl.uniform3f(u.scale,sx,sy,-.25/Math.max(...sub(bound.hi,bound.lo),.001));
  }
  // An axial view makes small wrist rotations legible even when the main
  // camera looks along the motion. Both views use the same per-body transform.
  function detail(a,moving,render) {
    if(wide||zoom>1.1||w<900||w/h<1.75) return;
    const slide=a.kind==='prismatic';
    const parts=visible.filter(m=>moving.has(m.body)&&(!slide||m.device===a.device));
    if(!parts.length) return;
    const gripper=a.tool==='parallel_gripper';
    const size=Math.floor(gripper?Math.min(w*.23,h*.68):Math.min(w*.194,h*.58));
    const x=w-size-83,y=Math.floor((h-size)/2)+10;
    let b=slide?norm(cross(a.axis,Math.abs(a.axis[2])>.95?[0,1,0]:[0,0,1])):
      mul(a.axis,a.axis[2]<-.92?-1:1);
    let r=norm(cross(Math.abs(b[2])>.95?[0,1,0]:[0,0,1],b));
    if(gripper) {
      // Look across the gap, with enough tilt to see both jaw tips.
      const z=a.toolAxis, ref=Math.abs(z[2])<.95?[0,0,1]:[1,0,0];
      const across=norm(sub(ref,mul(z,dot(ref,z))));
      b=norm(add(mul(z,.46),add(mul(cross(z,across),.82),mul(across,-.40))));
      r=norm(cross(b,z));
    }
    const v=cross(b,r);
    const min=[Infinity,Infinity], max=[-Infinity,-Infinity];
    for(const m of parts) {
      const middle=mul(add(m.hi,m.lo),.5), extent=mul(sub(m.hi,m.lo),.5);
      [r,v].forEach((basis,k)=>{
        const mid=dot(basis,sub(middle,a.anchor)), half=dot(basis.map(Math.abs),extent);
        min[k]=Math.min(min[k],mid-half); max[k]=Math.max(max[k],mid+half);
      });
    }
    const span=Math.max(...sub(max,min),.001), delta=mul(add(min,max),.5);
    const origin=add(a.anchor,add(mul(r,delta[0]),mul(v,delta[1])));
    const factor=(gripper?1.96:1.65)/span;
    const ratio=surface.width/w, box=[x,h-y-size,size,size].map(n=>Math.round(n*ratio));
    gl.viewport(...box); gl.scissor(...box); gl.enable(gl.SCISSOR_TEST);
    gl.clearColor(.98,.99,1,1); gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT);
    camera(r,v,b,origin,factor,factor);
    render(slide?visible.filter(m=>m.device===a.device):parts);
    gl.disable(gl.SCISSOR_TEST); gl.clearColor(0,0,0,0);
    gl.viewport(0,0,surface.width,surface.height);
    const ctx=overlay;
    ctx.fillStyle='#fafcff'; ctx.strokeStyle='#cddde4'; ctx.lineWidth=1;
    ctx.fillRect(x,y-30,size,31);
    ctx.strokeRect(x+.5,y-30.5,size,size+31);
    ctx.textAlign='left'; ctx.fillStyle='#435d6c'; ctx.font='bold 13px system-ui';
    ctx.fillText(slide?'滑台局部放大':a.label+(gripper?'  ·  夹爪随动特写':'  ·  沿轴看随动部件'),x+12,y-9);
    if(slide||gripper) return;
    const cx=x+size*(.5-factor*delta[0]/2), cy=y+size*(.5+factor*delta[1]/2);
    if(cx>x+7&&cx<x+size-7&&cy>y+7&&cy<y+size-7) {
      ctx.beginPath();ctx.arc(cx,cy,4,0,2*Math.PI);
      ctx.fillStyle='#ff8022';ctx.fill();ctx.lineWidth=2;ctx.strokeStyle='white';ctx.stroke();
    }
  }
  function geometry(m) {
    gl.bindBuffer(gl.ARRAY_BUFFER,m.buffer);
    gl.vertexAttribPointer(pos,3,gl.FLOAT,false,24,0);
    gl.vertexAttribPointer(normal,3,gl.FLOAT,false,24,12);
    gl.drawArrays(gl.TRIANGLES,0,m.count);
  }
  // Only read one pixel on a click. Use the same depth order and camera
  // as the location view, including its foreground pass for internal parts.
  function locatePass(picking=false) {
    gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT);
    camera(right,up,back,center,2*scale/w,2*scale/h);
    gl.uniform3fv(u.motion,[1,0,0]);
    const {mesh,mode}=selection;
    const paint=m=>{
      if(picking) {
        const i=m.body+1;
        gl.uniform4f(u.pick,(i&255)/255,((i>>8)&255)/255,((i>>16)&255)/255,1);
      } else gl.uniform3fv(u.color,m===mesh?[.84,.14,.63]:[.68,.76,.81]);
      geometry(m);
    };
    if(mode!=='alone') for(const m of visible) if(m!==mesh) paint(m);
    if(mesh) {
      gl.clear(gl.DEPTH_BUFFER_BIT);
      paint(mesh);
    }
    if(!picking) markPart();
  }
  function pick(e) {
    const rect=surface.getBoundingClientRect(), pixel=new Uint8Array(4);
    const x=Math.floor((e.clientX-rect.left)*surface.width/rect.width);
    const y=surface.height-1-Math.floor((e.clientY-rect.top)*surface.height/rect.height);
    if(x<0||x>=surface.width||y<0||y>=surface.height) return;
    gl.disable(gl.DITHER);
    locatePass(true);
    gl.readPixels(x,y,1,1,gl.RGBA,gl.UNSIGNED_BYTE,pixel);
    gl.uniform4f(u.pick,0,0,0,0);
    gl.enable(gl.DITHER);
    locatePass();
    const body=(pixel[0]|(pixel[1]<<8)|(pixel[2]<<16))-1;
    if(body>=0) onPick(body);
  }
  function draw(a,delta) {
    if(selection) {locatePass();return;}
    const active=new Set(a.active), moving=new Set(a.moving);
    const radians=a.unit==='deg'?delta*Math.PI/180:0;
    const transform=[Math.cos(radians),Math.sin(radians),a.unit==='mm'?delta/1000:0];
    gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT);
    gl.uniform3fv(u.axis,a.axis); gl.uniform3fv(u.pivot,a.anchor);
    function render(parts) {
      for(const m of parts) {
        const moves=moving.has(m.body);
        gl.uniform3fv(u.motion,moves?transform:[1,0,0]);
        gl.uniform3fv(u.color,a.highlight===m.body?[.82,.23,.67]:active.has(m.body)?[1,.46,.095]:moves?[.025,.66,.63]:[.58,.65,.71]);
        geometry(m);
      }
    }
    camera(right,up,back,center,2*scale/w,2*scale/h);
    render(visible);
    if(!a.static) {
      marker(a);
      detail(a,moving,render);
    }
  }
  function magnify(factor) { zoom=Math.max(.45,Math.min(4,zoom*factor)); layout(); }
  surface.onpointerdown=e=>{surface.setPointerCapture(e.pointerId);drag=[e.clientX,e.clientY,az,el];};
  surface.onpointermove=e=>{
    if(!drag) return;
    if(Math.hypot(e.clientX-drag[0],e.clientY-drag[1])<4&&!drag.moved) return;
    drag.moved=true;
    az=drag[2]-(e.clientX-drag[0])*.01;
    el=Math.max(-1.48,Math.min(1.48,drag[3]+(e.clientY-drag[1])*.008));
    layout();
  };
  surface.onpointerup=e=>{if(drag&&!drag.moved&&selection&&onPick&&e.button===0) pick(e);};
  surface.onlostpointercapture=()=>{drag=null;};
  surface.onwheel=e=>{e.preventDefault();magnify(Math.exp(-e.deltaY*.001));};
  new ResizeObserver(layout).observe(stage);
  return {focus,draw,reset,magnify,locate,endLocate};
}

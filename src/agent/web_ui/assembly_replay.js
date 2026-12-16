'use strict';
(() => {
  const el = id => document.getElementById('ar-'+id);
  const endpoint='/api/assembly-plc/';
  const link=new URLSearchParams(location.search);
  const make=(tag, text)=>{const node=document.createElement(tag);node.textContent=text;return node;};
  let generation=0, timer, raf, viewer, info, tasks=[], playing=false, frame=-1, currentTime=0, lastTick=0;
  let playback, poses, stops=[], camera='arm', cells=[], bits=[], preferClassic=false;
  const notice=(text, bad=false)=>{el('notice').textContent=text;el('notice').classList.toggle('problem',bad);};
  const visible=()=>!el('studio').hidden&&!$('workflow-panel-2').hidden;
  function switchPanel(classic){
    el('classic').hidden=!classic;el('studio').hidden=classic;
    el('other').setAttribute('aria-pressed',String(classic));
    el('show').setAttribute('aria-pressed',String(!classic));
  }
  function changeURL(task){
    const url=new URL(location.href);
    url.searchParams.delete('motion_dae');url.searchParams.delete('scene_task');url.searchParams.delete('aml');
    url.searchParams.set('view','simulation');
    if(task)url.searchParams.set('task',task);else url.searchParams.delete('task');
    history.replaceState(null,'',url);
  }
  function stop(){
    cancelAnimationFrame(raf);playing=false;el('play').textContent='播放';
  }
  function leave(){
    stop();clearTimeout(timer);generation++;
    if(viewer)viewer.loadController?.abort();
  }
  function classic(){
    leave();switchPanel(true);
    if(new URLSearchParams(location.search).get('view')==='simulation'){
      history.replaceState(null,'',location.pathname);
    }
    showWorkflow(2,{classic:true});
  }
  function activeJob(){
    const id=window.AssemblyPlc?.selected();
    return tasks.some(j=>j.task===id) ? id : null;
  }
  async function open(wanted){
    if(preferClassic&&!wanted)return classic();
    leave();preferClassic=false;
    const epoch=generation;
    switchPanel(false);el('modes').hidden=false;el('content').hidden=true;
    el('run').disabled=true;el('task').disabled=true;
    notice('正在读取已生成的装配程序…');
    try{
      const result=await api(endpoint+'simulations');
      if(epoch!==generation)return;
      tasks=result.tasks;
      if(!tasks.length&&!wanted){el('modes').hidden=true;return classic();}
      const id=wanted||activeJob()||tasks.find(j=>j.scene===deviceSceneRecord?.source_sha256)?.task||tasks[0]?.task;
      el('task').replaceChildren(...tasks.map((j,i)=>new Option(
        (i===0?'最新 · ':'')+j.created+' · '+j.task.slice(9,17)+(j.take?' · 已运行':''),j.task)));
      el('task').value=id||'';el('task').disabled=false;
      if(!tasks.some(j=>j.task===id))return notice('找不到指定的程序版本，请重新选择。',true);
      await select(id);
    }catch(error){if(epoch===generation)notice(error.message,true);}
  }
  function refreshStatus(){
    const checked=info.take&&!info.busy;
    el('version').textContent='AML '+info.scene.slice(0,8);
    el('run').disabled=info.occupied;
    el('run').textContent=info.busy?'正在仿真…':checked?'重新运行仿真':'运行本机仿真';
    notice(info.message ? info.message+(info.take?'。下方为上一次记录。':'') :
      info.take?'回放已采集的仿真结果。拖动进度条查看任意时刻，拖动画面旋转，滚轮缩放。':
      '使用本机临时 OpenPLC 容器与 MuJoCo，不连接外部 PLC，不调用模型。',!!info.message&&!info.busy);
  }
  function follow(epoch){
    if(epoch!==generation||!info.occupied)return;
    timer=setTimeout(async()=>{
      try{
        const status=await api(endpoint+'simulations?task='+info.task);
        if(epoch!==generation)return;
        if(status.take!==info.take)return select(status.task);
        info=status;refreshStatus();follow(epoch);
      }catch(error){if(epoch===generation)notice(error.message,true);}
    },1600);
  }
  async function select(task){
    leave();const epoch=generation;
    playback=null;poses=null;el('play').disabled=true;el('run').disabled=true;
    el('content').hidden=true;changeURL(task);notice('读取任务…');
    try{
      const row=await api(endpoint+'simulations?task='+task);
      if(epoch!==generation)return;
      info=row;refreshStatus();follow(epoch);
      if(!info.take)return;
      const base=endpoint+'playback?task='+task+'&take='+info.take+'&file=';
      const data=await api(base+'playback.json');
      if(epoch!==generation)return;
      if(data.verdict.task!==task||data.verdict.scene!==info.scene)throw Error('回放任务与当前装配不一致');
      playback=data;
      el('content').hidden=false;
      el('overlay').textContent='载入三维装配…';
      buildPanel(base);
      if(!viewer){
        viewer=new SceneViewer(el('viewer'));
        viewer.appearance=new SceneAppearance(viewer);
        viewer.appearance.setComponents([{id:'robot',type:'robot'},{id:'gripper',type:'gripper'},{id:'rail',type:'machine'}],true);
        viewer.background=[.915,.941,.95,1];
        viewer.frameRate=30;
      }
      const [response]=await Promise.all([fetch(base+'poses.bin'),viewer.load(base+'geometry.json',null)]);
      if(epoch!==generation)return;
      if(!response.ok||!viewer.source||viewer.meshes.length!==data.geoms)throw Error(viewer.status.textContent||'三维模型加载失败');
      const binary=new Float32Array(await response.arrayBuffer());
      if(epoch!==generation)return;
      if(binary.length!==data.geoms*data.times.length*12)throw Error('位姿采样与场景不匹配');
      poses=binary;frame=-1;
      el('time').max=data.duration;el('play').disabled=false;
      setTime(0);setCamera('arm');
      if(!matchMedia('(prefers-reduced-motion: reduce)').matches)play();
    }catch(error){
      if(epoch!==generation)return;
      notice(error.message,true);el('overlay').textContent='回放加载失败';
    }
  }
  function setCamera(mode){
    if(!poses)return;
    camera=mode;
    for(const name of ['arm','hand','all'])el(name).setAttribute('aria-pressed',String(mode===name));
    if(mode==='all'){viewer.setVisibleComponents(null);viewer.fitVisible({top:40,bottom:30});return;}
    if(mode==='hand'){
      viewer.setVisibleComponents(new Set(['robot','gripper']));
      viewer.center=playback.tip[frame];viewer.span=.55;viewer.camera=[-65,-22,1.4,0,0];
      return;
    }
    viewer.setVisibleComponents(new Set(['robot','rail','gripper']));
    viewer.center=playback.center.slice();viewer.center[2]-=playback.span*.14;
    viewer.span=playback.span;viewer.camera=[-67,-24,1.39,0,0];
  }
  function pointLabels(plan){
    const {axes,gripper}=playback;
    let pose=0;
    return plan.points.map((p,i)=>{
      const prev=plan.points[i-1];
      const changed=axes.filter(a=>prev&&prev.values[a.fb]!==p.values[a.fb]);
      if(changed.length){
        const slides=changed.every(a=>a.unit==='mm');
        if(changed.every(a=>p.values[a.fb]===a.initial))return slides?'导轨复位':'机械臂复位';
        if(slides)return '导轨移动';
        return '姿态 '+(++pose);
      }
      if(p.states[gripper.closed])return '夹指闭合';
      if(p.states[gripper.opened])return '夹指打开';
      return i?'节点 '+(i+1):'初始位置';
    });
  }
  function buildPanel(base){
    const {verdict:v,plan,cycle,axes}=playback;
    el('station').textContent=v.station+' · 仿真回放';
    el('pass').textContent=v.passed?'验收通过':'验收未通过';
    el('pass').classList.toggle('problem',!v.passed);
    const main=Math.max(0,plan.findIndex(p=>p.terminal));
    const names=pointLabels(plan[main]);
    const reached=v.paths[main]?.reached||[];
    stops=names.map((name,i)=>{
      const point=reached.find(r=>r.step===i+1);
      const button=make('button','');
      const t=point&&point.t+playback.trace_offset;
      button.append(make('small',point?point.t.toFixed(2)+' s':'未到达'),make('span',name));
      button.disabled=!point;
      button.onclick=()=>{stop();setTime(t+.001);};
      return {name,t,button};
    });
    el('stops').replaceChildren(...stops.map(s=>s.button));
    const passed=v.criteria.filter(c=>c.pass).length;
    el('numbers').replaceChildren(...[['启动至完成',cycle===null?'—':cycle.toFixed(2)+' s'],
       ['到位节点',reached.length+'/'+names.length],['验收条件',passed+'/'+v.criteria.length]].map(([k,val])=>{
        const box=make('div','');box.append(make('small',k),make('b',val));return box;
    }));
    cells=[];let rotations=0;
    el('axes').replaceChildren(...axes.map(a=>{
      const tr=make('tr',''),a1=make('td',''),a2=make('td','');
      tr.title=a.cmd+' / '+a.fb;
      tr.append(make('td',a.unit==='degree'?'关节 '+(++rotations):'导轨'),a1,a2);
      cells.push([a1,a2]);return tr;
    }));
    bits=Object.entries({open:'打开指令',opened:'打开到位',close:'闭合指令',closed:'闭合到位'}).map(([key,label])=>{
      const n=make('span',label);n.title=playback.gripper[key];return n;
    });
    el('switches').replaceChildren(...bits);
    el('summary').textContent=info.request+'　共 '+v.samples+' 次 PLC 采样，'+v.frame_count+' 帧关节记录。'+v.errors.join(' ');
    el('checks').replaceChildren(...[...v.paths,...v.criteria].map(r=>{
      const d=make('details',''),title=make('summary','');
      title.append(make('b',r.pass?'通过':'未通过'),document.createTextNode(r.desc||r.id));
      d.classList.toggle('problem',!r.pass);
      d.append(title,make('p',r.evidence));return d;
    }));
    el('links').replaceChildren(...[['verdict','验收报告'],['trace','信号记录'],['frames','关节记录']].map(([key,name])=>{
      const a=make('a',name);a.href=base+key+'.json';a.download=key+'.json';return a;
    }));
  }
  function find(times, t, get){
    let low=0,high=times.length;
    while(low<high){const m=(low+high)>>1;if(get(times[m])<=t)low=m+1;else high=m;}
    return Math.max(0,low-1);
  }
  function setTime(value){
    if(!poses)return;
    const p=playback;
    currentTime=Math.max(0,Math.min(p.duration,value));
    el('time').value=currentTime;
    el('timecode').textContent=currentTime.toFixed(2)+' / '+p.duration.toFixed(2)+' s';
    const i=find(p.times,currentTime,t=>t);
    if(frame!==i){
      frame=i;viewer.previous=null;
      const transforms=[];
      for(let k=0;k<p.geoms;k++){
        const offset=(i*p.geoms+k)*12;transforms.push(poses.subarray(offset,offset+12));
      }
      viewer.current={transforms,time:performance.now()};
      if(camera==='hand')viewer.center=p.tip[frame];
    }
    const row=p.trace[find(p.trace,currentTime-p.trace_offset,r=>r.t)];
    p.axes.forEach((a,k)=>{
      const fmt=x=>(x*a.per_count).toFixed(a.unit==='mm'?1:2)+(a.unit==='mm'?' mm':'°');
      cells[k][0].textContent=fmt(row[a.cmd]);cells[k][1].textContent=fmt(row[a.fb]);
    });
    for(const [k,role] of ['open','opened','close','closed'].entries())bits[k].classList.toggle('on',!!row[p.gripper[role]]);
    el('grip').textContent=p.angles[i].toFixed(1)+'°';
    const last=stops.filter(s=>s.t!=null&&s.t<=currentTime).at(-1);
    stops.forEach(s=>s.button.classList.toggle('active',s===last));
    el('overlay').textContent=(row.cycle_done?'循环完成':row.cycle_busy?'执行中':'等待启动')+' · '+(last?.name||'初始位置');
  }
  function tick(now){
    if(!playing||!visible())return;
    const dt=(now-lastTick)/1000;lastTick=now;
    if(!document.hidden)setTime(currentTime>=playback.duration?0:currentTime+dt*Number(el('speed').value));
    raf=requestAnimationFrame(tick);
  }
  function play(){
    if(!poses||playing)return;
    playing=true;lastTick=performance.now();el('play').textContent='暂停';raf=requestAnimationFrame(tick);
  }
  el('play').onclick=()=>playing?stop():play();
  el('time').oninput=()=>{stop();setTime(Number(el('time').value));};
  el('task').onchange=()=>select(el('task').value);
  for(const mode of ['arm','hand','all'])el(mode).onclick=()=>setCamera(mode);
  el('run').onclick=async()=>{
    if(!info||info.occupied||!confirm('使用所选程序在本机临时 OpenPLC 容器内运行 MuJoCo 仿真？不会连接现场 PLC 或调用大模型。'))return;
    const epoch=generation;el('run').disabled=true;
    try{
      const result=await api(endpoint+'simulate',{task:info.task,scene:info.scene,confirm:true});
      if(generation!==epoch)return;
      info=result;refreshStatus();follow(epoch);
    }catch(error){if(generation===epoch){notice(error.message,true);el('run').disabled=false;}}
  };
  el('show').onclick=()=>{preferClassic=false;showWorkflow(2);};
  el('other').onclick=()=>{preferClassic=true;classic();};
  window.AssemblyReplay={open,leave};
  if(link.get('view')==='simulation')showWorkflow(2,{task:link.get('task')});
})();

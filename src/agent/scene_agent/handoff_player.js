const $=id=>document.getElementById(id);
const data=JSON.parse($('payload').textContent), {variants,meshes,totalVariants}=data.preview;
const device=id=>data.devices.find(d=>d.id===id);
const defaultLead=$('lead').textContent;
const ready=v=>v.passed && v.axes.length>0 && !v.missingMotion && !v.missingRobotAxes;
const mode=document.body.dataset.workbench, embedded=!!mode&&window.parent!==window;
const activeReview=embedded&&mode!=='history', cad=data.preview.cad;
const inferred=data.preview.proposal?.kind==='static_dae'?data.preview.proposal:null;
let highlight, startFocus=data.focus, resumeAfterEdit=false, resumeAfterComment=false;
// Also fix saved exercise pages served in the workbench. The comparison
// buttons are visible only on the device with the proposed mounting change.
if(!startFocus?.device && data.alternatives.length===1) {
  const alt=data.alternatives[0];
  if(device(alt.device)?.role==='rail') startFocus=alt;
}
const sec=4;
let viewer, variant, deviceId, axes=[], solo=null, current=null, elapsed=0, delta=0;
let playing=false, lastFrame, pending=false, full=false, usable=false;
let parameterTrial=null;
const clipCount=()=>solo===null?axes.length:1;
const axesFor=id=>variant.axes.filter(a=>a.device===id);
const roleNames={robot:'机械臂',rail:'导轨',controller:'控制柜',gripper:'夹爪',clamp:'夹具'};
function isArm(a) {
  if(a.role!=='robot'||inferred) return false;
  const chain=axesFor(a.device);
  return (chain.length===6||cad?.reference) && chain.every(x=>x.kind==='revolute');
}
function roleOf(a,id) {
  if(!inferred||inferred.edited) return;
  return inferred.devices.find(d=>d.device===a.device)?.roles?.find(r=>r.id===id);
}
function action(a) {
  if(inferred) {
    const part=variant.parts?.find(p=>p.device===a.device&&p.id===a.child);
    const name=roleOf(a,a.child)?.role||part?.name?.replace(/^J\d+[ _-]+/i,'');
    if(/^J\d+基座$/i.test(name)) return '带动 '+name;
    if(name&&name.length<=10) return name+(a.kind==='prismatic'?'平移':'旋转');
  }
  if (isArm(a)) {
    const names={J1:'底座回转',J2:'大臂俯仰',J3:'肘部转动',J4:'小臂旋转',J5:'手腕摆动',J6:'末端旋转'};
    if(names[a.label]) return names[a.label];
  }
  if(a.role==='gripper'||a.role==='clamp') return a.kind==='prismatic'?'平移':'旋转';
  return a.kind==='prismatic'?'直线移动':'旋转';
}
function explain(a) {
  const role=roleOf(a,a.child);
  if(role) {
    const roles=inferred.devices.find(d=>d.device===a.device).roles;
    const members=roles.filter(p=>p.owner===a.child).map(p=>p.role+' '+p.id);
    return a.child+' · '+(members.length?'观察'+members.join('、')+'是否一起动。':role.evidence);
  }
  if(a.tool==='parallel_gripper') return '观察两根夹指是否随法兰一起转动。腕部保持原位，夹指间距不变。';
  if(cad?.simulated&&a.label==='J6') return '只有补入的指针转动。它只表示轴线和方向，不能证明实物法兰结构。';
  const follow=new Set(a.moving), active=new Set(a.active);
  const attached=(variant.meshes||meshes).filter(m=>follow.has(m.body)&&!active.has(m.body));
  const tool=attached.some(m=>device(m.device)?.role==='gripper');
  if(a.role==='rail') return '看滑台移动时，安装在上面的设备是否一起平移。';
  if(a.role==='gripper') return '观察橙色零件相对夹爪本体的运动。这里逐轴演示，尚未验证夹持效果。';
  if(a.role==='clamp') return '观察夹具的活动件是否沿预期方向运动，固定座应保持原位。';
  if(isArm(a)) {
    if(a.label==='J1') return '底座下半部应固定。观察上方整条手臂'+(tool?'和夹爪':'')+'是否一起转动。';
    if(a.label==='J2') return '看大臂抬起或落下时，肘部和手腕有没有跟上。';
    if(a.label==='J3') return '看小臂是否绕肘部运动，大臂应保持原位。';
    if(a.label==='J4') return '看小臂绕自身轴线转动时，手腕是否一起转。';
    if(a.label==='J5') return '看手腕能否带动末端摆动，小臂应保持原位。';
    if(a.label==='J6') return tool?'看夹爪是否随法兰一起旋转，手腕位置应保持不变。':'看末端法兰是否绕自身轴线旋转。';
  }
  return attached.length?'看连接在关节上的部件是否同步运动。':'看轴心位置和运动方向是否符合预期。';
}
function button(label,onClick,pressed) {
  const b=document.createElement('button');
  b.textContent=label;
  b.onclick=onClick;
  if(pressed!==undefined) b.setAttribute('aria-pressed',String(pressed));
  return b;
}
function download(name,value) {
  const url=URL.createObjectURL(new Blob([JSON.stringify(value,null,2)],{type:'application/json'}));
  const link=document.createElement('a');
  link.href=url; link.download=name; link.click();
  setTimeout(()=>URL.revokeObjectURL(url),30000);
}
function start(value) {
  playing=value;
  lastFrame=null;
  $('playIcon').setAttribute('d',value?'M6 5h3v14H6zM15 5h3v14h-3z':'M6 4l14 8-14 8z');
  $('play').title=value?'暂停':'播放';
  $('play').setAttribute('aria-label',$('play').title);
  invalidate();
}
function invalidate() {
  if(!pending) {pending=true; requestAnimationFrame(paint);}
}
function clock(t) {return Math.floor(t/60)+':'+String(Math.floor(t%60)).padStart(2,'0');}
// Both players render a displacement from the imported pose. Round the two
// displayed operands together so the readout adds up even during interpolation.
function showReadings(axis,offset,draft) {
  const trial=draft!==undefined;
  const q=draft?.q_init??axis.q, step=draft?.delta??axis.delta;
  const [base,change,position]=trial?['paramInitial','paramChange','paramPosition']:
    ['initialReading','change','currentReading'];
  const linear=axis.unit==='mm';
  const digits=linear||Math.round(q*1000)%100||Math.round(step*1000)%100 ? 3 : 1;
  const scale=10**digits;
  const initial=Math.round(q*scale), movement=Math.round(offset*scale);
  const format=n=>Number.isFinite(n)?(n/scale).toFixed(digits)+(linear?' mm':'°'):'—';
  $(base).textContent=format(initial);
  $(change).textContent=(movement>=0?'+':'')+format(movement);
  $(position).textContent=format(initial+movement);
}
function paint(now) {
  pending=false;
  if(!usable) return;
  if(parameterTrial) {
    try {parameterTrial(now);} catch(error) {fail(error.message);}
    return;
  }
  if(current?.static) {
    viewer.draw({...current,highlight},0);
    $('loading').hidden=true;
    return;
  }
  const duration=clipCount()*sec;
  if(playing) {
    if(lastFrame!=null) elapsed=(elapsed+Math.min(.16,(now-lastFrame)/1000)*Number($('speed').value))%duration;
    lastFrame=now;
  }
  const i=Math.min(clipCount()-1,Math.floor(elapsed/sec)), index=solo??i;
  const a=axes[index];
  if(a!==current) {
    if(deviceId===null && a.device!==current?.device) {
      // Follow the active device through the station tour unless the user
      // selected the fixed, full-station view. No camera jump between its axes.
      if(!full) {
        try {focus(a.device);} catch(error) {fail(error.message);return;}
      }
      for(const item of $('groups').children) {
        item.setAttribute('aria-current',String(item.dataset.device===a.device));
      }
    }
    current=a;
    $('axis').textContent=a.label;
    $('label').textContent=action(a);
    $('hint').textContent=explain(a);
    describe(a);
    $('phase').textContent=solo===null && axes.length>1?
      (deviceId===null?'全工位':'连续演示')+'　'+(i+1)+' / '+axes.length:'单轴循环';
    Array.from($('clips').children).forEach((b,n)=>b.setAttribute('aria-current',String(n===index+1)));
  }
  const t=elapsed/sec-i, progress=Math.max(0,Math.min(1,(Math.min(t,1-t)-.04)/.36));
  delta=a.delta*(1-Math.cos(Math.PI*progress))/2;
  showReadings(a,delta);
  $('motionState').textContent=!playing?'已暂停':progress===0?'初始位置':progress===1?'短暂停留':
    t>.5?'正在回位':a.kind==='revolute'?'正在转动':'正在平移';
  $('seek').value=1000*elapsed/duration;
  $('time').textContent=clock(elapsed)+' / '+clock(duration);
  try {viewer.draw({...a,highlight},delta);} catch(error) {fail(error.message);return;}
  $('loading').hidden=true;
  $('approve').disabled=!canAccept();
  if(playing) invalidate();
}
function clip(index) {
  solo=index; current=null; elapsed=0;
  Array.from($('clips').children).forEach((b,n)=>b.setAttribute('aria-pressed',String(n===(index===null?0:index+1))));
  start(true);
}
function focus(id=current?.device??axes[0].device) {
  viewer.focus(variant.meshes||meshes,axesFor(id),full);
  $('wide').setAttribute('aria-pressed',String(full));
  $('viewLabel').textContent=full?'聚焦设备':'整站全景';
}
function group(id) {
  deviceId=id; full=false; current=null;
  const ids=[...new Set(variant.axes.map(a=>a.device))];
  const alt=data.alternatives[0];
  const scoped=data.alternatives.length===1 && ids.includes(alt.device);
  const tour=id===null;
  axes=tour?variant.axes:axesFor(id);
  $('groups').replaceChildren(...ids.map(key=>{
    const d=device(key), count=axesFor(key).length;
    const name=ids.filter(k=>device(k).role===d.role).length>1?d.name:roleNames[d.role]||d.name;
    let tag=count>1?' · '+count+(d.role==='robot'?' 轴':' 段'):'';
    if(scoped&&alt.device===key) tag+=' · '+alt.labels[variant.choices[alt.index]-1];
    const tab=button(name+tag,()=>showDevice(key),id===key);
    tab.title=d.name;
    tab.dataset.device=key;
    return tab;
  }));
  $('title').textContent=tour?'全工位连播':'确认'+(roleNames[axes[0].role]||'设备')+'运动';
  $('viewLabel').hidden=data.devices.length<2;
  $('lead').textContent=defaultLead;
  if(ids.length>1) {
    $('groups').append(button('全工位连播',()=>showDevice(null),tour));
    $('lead').textContent=data.devices.length+' 台设备 · '+variant.axes.length+' 段演示。'+
      (tour?'可在自动聚焦和整站全景间切换。':'选择设备单独查看，或连播整个工位。');
  }
  if(inferred&&!tour) {
    const parts=variant.parts?.filter(p=>p.device===id)||[];
    const source=inferred.edited?'修改后已复验':inferred.method!=='agent'?'本地几何提案':
      inferred.attempt===2?'Agent 已修正并复核':'Agent 提案并复核';
    const evidence=inferred.devices.find(d=>d.device===id);
    $('title').textContent=parts.length+' 个零件 · '+axes.length+' 个运动副';
    const note=evidence?.dismissed?.[0]?.evidence;
    $('lead').textContent=source+' · '+(inferred.edited?inferred.assumption:evidence?.basis||inferred.assumption)+
      (note&&!inferred.edited?' '+note:'');
  } else if(cad) {
    $('title').textContent='检测到 '+cad.count+' 个零件 · '+(cad.reference?'推测有 '+cad.lines+' 个转动副':cad.lines+' 组候选轴线');
    $('lead').textContent=cad.reference&&cad.simulated?'J2 有两种零件归属。J6 缺少独立末端，暂用仿真指针演示。':
      cad.needsTip?'J6 缺少独立末端。没有更多资料也可用候选轴线预览第六轴。':
      data.preview.proposal?.assumption||'当前可演示 '+axes.length+' 根轴。观察每根轴带动的零件。';
  }
  $('groups').hidden=ids.length<2;
  $('clips').replaceChildren(button('全部连播',()=>clip(null)));
  if(!tour) axes.forEach((a,i)=>{
    const b=button(action(a),()=>clip(i)), name=document.createElement('b');
    name.textContent=a.label; b.prepend(name);
    b.title='循环播放 '+a.label+' '+action(a);
    $('clips').append(b);
  });
  $('clips').hidden=tour||axes.length<2;
  $('variants').hidden=variants.length<2 || (scoped && alt.device!==id);
  $('variants').replaceChildren('动作对比',...variants.map((v,i)=>{
    const label=data.alternatives.length===1?alt.labels[v.choices[alt.index]-1]:'方案 '+(i+1);
    return button(label,()=>show(v),v===variant);
  }));
  if(!tour) focus();
  else $('wide').setAttribute('aria-pressed','false');
  usable=true;
  startFocus=null;
  // A revision can pick the device to review, never lock its animation to
  // the edited axis. Only the user's explicit axis click enters solo mode.
  clip(null);
}
function showDevice(id) {
  try {group(id);} catch(error) {fail(error.message);}
}
function canAccept() {
  return usable&&current&&!current.static&&(!mode||embedded&&mode==='active')&&ready(variant)&&Array.from($('questions').querySelectorAll('textarea')).every(t=>t.value.trim());
}
function resetDecision() {
  $('confirmText').textContent='确认整体运动';
  $('decisionTitle').textContent='只需确认一次整体运动';
  $('scope').textContent='安装关系和连接端口由系统检查。这里演示模型运动，不连接 PLC。';
  if(mode) {
    $('confirmText').textContent=cad?.needsTip?'确认当前 '+variant.axes.length+' 轴':'确认整体运动';
    $('decisionTitle').textContent=mode==='history'?'历史版本 · 仅供回看':mode==='confirmed'?'该版本已确认':
      cad?.simulated||data.preview.proposal?'仿真提案 · 待确认':'整机演示 · 待确认';
    $('scope').textContent=mode==='history'?'回到最新版修改或确认。':mode==='confirmed'?'可下载交接包，继续调整将生成新版本。':
      '确认后复验并打包。发现问题可改归属，或描述给 Agent。';
    $('approve').hidden=mode!=='active'||!embedded;
    $('issue').hidden=!activeReview;
    $('issue').textContent='交给 Agent 调整';
    $('report').textContent='提交给 Agent';
    $('commentHelp').textContent='提交后，反馈和相关节点、运动信息可发送给已配置模型。新方案会重新验证并整机连播，等你确认。';
  }
}
function fail(reason) {
  usable=false; playing=false;
  $('approve').disabled=true;
  $('health').classList.add('bad'); $('health').textContent='预览不可用';
  $('loading').textContent=reason; $('loading').hidden=false;
}
function show(v) {
  variant=v; usable=false; current=null;
  $('approve').disabled=true;
  resetDecision();
  $('health').textContent=ready(v)?'✓  运动学检查通过':'运动检查待处理';
  $('health').classList.toggle('bad',!ready(v));
  const alert=$('problem');
  alert.replaceChildren(); alert.hidden=ready(v)&&totalVariants===variants.length;
  if(!ready(v)) {
    const cable=/kabel|cable|电缆/i.test(v.error);
    alert.textContent=cable?'电缆没有跟随滑台，当前方案无法确认。':
      '装配或随动检查未通过，当前方案无法确认。可以反馈问题，或更换方案。';
    if(v.passed&&v.missingMotion) alert.textContent='部分关节没有可见的随动模型，请先核对几何和挂接关系。';
    if(v.passed&&v.missingRobotAxes) alert.textContent='还有 '+v.missingRobotAxes+' 个机械臂关节缺少运动演示，请先补充运动检查。';
    const valid=variants.find(ready);
    if(valid) alert.append(button('换回通过的方案',()=>show(valid)));
  } else if(totalVariants>variants.length) alert.textContent='本页只提供已生成预览的 '+variants.length+' 种组合。';
  if(!v.axes.length||!(v.meshes||meshes).length) {
    fail('没有可播放的关节。请检查模型几何与运动测试设置。');
    return;
  }
  if(startFocus?.device) deviceId=startFocus.device;
  const tour=deviceId===null&&v.axes.some(a=>a.device!==v.axes[0].device);
  showDevice(tour||v.axes.some(a=>a.device===deviceId)?deviceId:v.axes[0].device);
}
function revise(feedback,edit,forceAgent=false,target=current) {
  if(!activeReview) return;
  start(false);
  parent.postMessage({type:'dae-revise',feedback,edit,force_agent:forceAgent,proposal_digest:data.proposal_digest,
    device:target?.device,joint:target?.joint,choices:variant?.choices},location.origin);
}
let resumeAfterSupply=false;
function supply() {
  resumeAfterSupply=playing && !current?.static;
  if(resumeAfterSupply) start(false);
  parent.postMessage({type:'dae-supply'},location.origin);
}
if(activeReview) window.addEventListener('message',event=>{
  if(event.source!==parent || event.origin!==location.origin || event.data?.type!=='dae-supply-return') return;
  if(resumeAfterSupply) start(true);
  resumeAfterSupply=false;
});
function suggest() {revise('没有更多资料，按现有模型提出运动仿真方案。',{kind:'suggest'});}
function describe(axis) {
  $('jointParameters').hidden=!axis.parameters;
  const parts=variant.parts?.filter(p=>p.device===axis.device)||[];
  const attach=parts.filter(p=>axis.moving.includes(p.body));
  const count=attach.filter(p=>p.id!=='simulation_tip'&&!p.simulated).length;
  let hint=axis.basis||'';
  if(inferred) {
    const result=variant.measurements?.[axis.check];
    if(result) {
      const rotation=axis.kind==='revolute';
      const change=rotation?result.child_rotation_deg:result.child_change_mm;
      const trial=Number(change.toFixed(3))+(rotation?'°':' mm');
      hint='带动 '+count+' 件（含主动件） · MuJoCo 试动'+(rotation?'转角 ':'位移 ')+trial+
        (result.returned_to_initial?'，已复位。':'，未复位。');
      if(!inferred.edited&&!roleOf(axis,axis.child)) hint+=' '+(axis.basis||'');
    } else hint='带动 '+count+' 个零件（含主动件）。'+hint;
    if(activeReview) {
      const controls=$('evidenceActions');
      controls.hidden=false;
      controls.replaceChildren(button('补充资料',supply));
    }
  } else if(cad) {
    if(axis.tool==='parallel_gripper') hint='仿真双指夹爪 · 固定开度 32 mm';
    else if(axis.label==='J6'&&cad.simulated) hint=data.preview.proposal?.basis||'腕部与驱动件的同轴面支持这条候选轴线。';
    else hint+=' 预计带动 '+count+' 个原始零件（含主动件）。';
  } else if(data.preview.demo) {
    hint='转盘带动'+(attach.filter(p=>!axis.active.includes(p.body)).map(p=>p.name).join('、')||'自身')+'。';
  }
  $('basis').textContent=hint;
  $('assign').hidden=!activeReview||!parts.some(p=>p.editable);
  if(cad) {
    const controls=$('evidenceActions');
    controls.hidden=false;
    controls.replaceChildren();
    const status=document.createElement('span');
    if(cad.gripper) {
      status.textContent='历史仿真件 · J6 夹爪';
      controls.append(status);
    } else if(cad.needsTip) {
      if(activeReview) controls.append(button('用现有资料补全 J6',suggest),button('补充资料',supply));
    } else if(cad.simulated) {
      if(activeReview) controls.append(button('暂用 5 轴',()=>revise('仅保留前五轴，不使用仿真指针。',{kind:'omit_tip'})),button('补充资料',supply));
    } else if(activeReview) {
      controls.append(button('补充资料',supply));
    }
    const motor=parts.find(p=>p.id==='p005');
    if(cad.reference && motor) {
      const move=motor.owner!=='J2';
      const label=move?'对比 J2 · 随大臂':'对比 J2 · 留在基座';
      if(activeReview) controls.append(button(label,()=>revise(label,{kind:'assign',device:axis.device,
        part:motor.id,owner:move?'J2':'J1',focus:'J2'})));
      if(axis.label==='J2') $('hint').textContent=move?'同源方案中，驱动件 p005 留在 J2 基座。可对比让它随大臂运动的提案。':
        '当前为对比提案。观察驱动件 p005 随大臂转动时的效果。';
    }
  }
}
function showStatic() {
  resetDecision();
  const parts=data.preview.parts, first=parts[0]||meshes[0];
  current={static:true,device:first.device,active:[],moving:[],axis:[0,0,1],anchor:[0,0,0]};
  $('title').textContent='已读取静态 DAE · '+(cad?.count||parts.length)+' 个'+(cad?'零件':'几何节点');
  $('lead').textContent=cad?.lines?'检测到 '+cad.lines+' 组候选轴线，尚未确定关节归属。':'尚无可播放的关节。选中零件可在模型中定位。';
  $('player').hidden=true; $('approve').hidden=true; $('wide').hidden=true;
  $('motionReadings').hidden=true;
  $('health').textContent='待提出运动方案';
  $('decisionTitle').textContent='资料只有这些也可以继续';
  $('scope').textContent='可先试仿真提案，也可以自己描述固定件、运动件和轴向。';
  $('issue').textContent=embedded?'交给 Agent 调整':'反馈运动需求';
  const bar=$('partsBar');
  bar.hidden=false;
  const select=document.createElement('select');
  select.setAttribute('aria-label','定位零件');
  select.add(new Option('选择零件定位',''));
  for(const p of parts) select.add(new Option(p.name+' · '+p.id,String(p.body)));
  select.onchange=()=>{highlight=select.value?Number(select.value):undefined;invalidate();};
  bar.append(select);
  if(activeReview) {
    bar.append(button('用现有资料试转',suggest),
      button('补充资料',supply));
  }
  $('hint').textContent='紫色表示选中的零件。';
  document.querySelector('.legend').hidden=true;
  viewer.focus(meshes,[],true); usable=true; invalidate();
}
function closeAssignment(resume=true) {
  if($('assignment').hidden) return;
  $('assignment').hidden=$('locateBar').hidden=true;
  document.body.classList.remove('editing');
  viewer.endLocate();
  if(resume&&resumeAfterEdit) start(true);
  $('assign').focus({preventScroll:true});
}
$('assign').onclick=()=>{
  resumeAfterEdit=playing;
  start(false);
  const deviceParts=variant.parts.filter(p=>p.device===current.device);
  const parts=deviceParts.filter(p=>p.editable);
  if(!parts.length) return;
  $('assignment').hidden=$('locateBar').hidden=false;
  document.body.classList.add('editing');
  const select=$('component'), owner=$('owner');
  select.replaceChildren(...parts.map(p=>new Option(p.name+' · '+p.id,p.id)));
  owner.replaceChildren(new Option('保持固定',''),...axes.filter(a=>a.authored&&a.device===current.device).map(a=>new Option(
    '跟随 '+a.label+' · '+action(a),a.joint)));
  const preferred=data.preview.demo?'workpiece':cad?.reference&&current.label==='J2'?'p005':null;
  const initial=parts.find(p=>p.id===preferred)||parts.find(p=>p.owner===current.joint)||parts[0];
  select.value=initial.id;
  const picked=()=>parts.find(p=>p.id===select.value);
  const views=Array.from($('partViews').children);
  let view='context',hasGeometry=true;
  const chooseBody=body=>{
    const hit=deviceParts.find(p=>p.body===body);
    if(!hit?.editable) {
      $('partStatus').textContent=hit?hit.name+' 是装配结构件，不能单独改挂。':'请从列表选择本设备的可调整零件。';
    } else if(hit.id!==select.value) {
      select.value=hit.id;
      select.onchange();
    }
  };
  const locate=mode=>{
    hasGeometry=viewer.locate(picked(),mode,chooseBody);
    view=hasGeometry?mode:'context';
    for(const b of views) {
      b.setAttribute('aria-pressed',String(b.dataset.view===view));
      b.disabled=!hasGeometry&&b.dataset.view!=='context';
    }
  };
  for(const b of views) b.onclick=()=>locate(b.dataset.view);
  owner.onchange=()=>{
    const changed=owner.selectedIndex>=0&&(picked().owner||'')!==owner.value;
    $('applyEdit').disabled=!changed;
    $('partStatus').textContent=!hasGeometry?'该节点没有独立几何，无法在模型上定位。':
      changed?'生成新版后查看新的随动效果。':'';
  };
  select.onchange=()=>{
    const part=picked();
    owner.value=part.owner||'';
    $('partIndex').textContent=(select.selectedIndex+1)+' / '+parts.length;
    $('partOwner').textContent='当前归属　'+(owner.selectedOptions[0]?.text||part.owner||'保持固定');
    locate(view);
    owner.onchange();
  };
  for(const [id,step] of [['prevPart',-1],['nextPart',1]]) {
    $(id).disabled=parts.length<2;
    $(id).onclick=()=>{
      select.selectedIndex=(select.selectedIndex+step+parts.length)%parts.length;
      select.onchange();
    };
  }
  select.onchange();
  select.focus({preventScroll:true});
  $('locateBar').scrollIntoView({block:'nearest'});
  $('applyEdit').onclick=()=>{
    const label=picked().name+' · '+picked().id+' → '+owner.selectedOptions[0].text;
    const edit={kind:'assign',device:current.device,part:select.value,owner:owner.value};
    closeAssignment(false);
    revise(label,edit);
  };
};
$('cancelEdit').onclick=()=>closeAssignment();
document.addEventListener('keydown',e=>{
  if(e.key==='Escape'&&!$('assignment').hidden) {e.preventDefault(); closeAssignment();}
});


$('station').textContent=data.station;
for(const text of data.questions) {
  const q=document.createElement('label'), answer=document.createElement('textarea');
  q.textContent=text; answer.rows=2;
  answer.oninput=()=>{resetDecision();$('approve').disabled=!canAccept();};
  q.append(answer); $('questions').append(q);
}
$('questions').hidden=!data.questions.length;
$('play').onclick=()=>start(!playing);
$('restart').onclick=()=>clip(solo);
$('seek').oninput=()=>{start(false); elapsed=sec*clipCount()*Number($('seek').value)/1000;};
$('wide').onclick=()=>{if(usable) {full=!full;focus();}};
$('home').onclick=()=>viewer?.reset();
$('in').onclick=()=>viewer?.magnify(1.25);
$('out').onclick=()=>viewer?.magnify(.8);
$('model').addEventListener('webglcontextlost',()=>fail('图形连接已断开，请重新打开预览页。'));
document.addEventListener('visibilitychange',()=>{lastFrame=null;});
$('approve').onclick=()=>{
  if(!canAccept()) return;
  const decisions={proposal_digest:data.proposal_digest,mode:'motion_overview',accepted:true,
    choices:variant.choices,answers:Array.from($('questions').querySelectorAll('textarea'),t=>t.value.trim())};
  if(embedded) {
    start(false);
    parent.postMessage({type:'dae-confirm',decisions},location.origin);
    return;
  }
  download('decisions.json',decisions);
  $('confirmText').textContent='重新下载确认文件';
  $('decisionTitle').textContent='已确认整体运动';
  $('scope').textContent='请保留下载的 decisions.json。生成交接包时会再次检查装配和随动关系。';
};
$('issue').onclick=()=>{
  resumeAfterComment=playing;
  start(false);
  $('context').textContent=current&&!current.static?data.station+' · '+device(current.device).name+' · '+current.label+' '+action(current)+' · '+$('change').textContent:data.station;
  $('agentProposal').hidden=!activeReview||(!current?.static&&!inferred);
  if(activeReview&&(current?.static||inferred)) {
    $('agentProposal').textContent=inferred?'从原始 DAE 重新提案':'按现有资料提案';
    $('commentHelp').textContent=(inferred?'“提交给 Agent”调整当前运动关系。重新提案会从原始装配开始，旧版保留已改参数。':'没有更多资料时，可直接选“按现有资料提案”。')+
      '提案会将你的描述、节点与几何摘要、试动结果发给已配置的模型。新方案仍需你确认。';
  }
  if(mode) $('note').placeholder=current?.static?'例如，底座固定，转盘绕 Z 轴转 30 度，指针跟着转。':
    cad?.reference?'例如，让 p005 跟随 J2 转动。':
    data.preview.demo?'例如，工件也跟着转盘转动。':'例如，反向演示 5 度。';
  $('comment').showModal();
  $('note').focus();
};
$('close').onclick=()=>$('comment').close();
$('agentProposal').onclick=()=>{
  if(!activeReview||(!current?.static&&!inferred)) return;
  resumeAfterComment=false;
  revise($('note').value.trim()||'资料只有这些，请按现有节点提出仿真运动方案。',{kind:inferred?'replan':'suggest'},true);
  $('comment').close();
};
$('comment').onclose=()=>{if(resumeAfterComment) start(true);};
$('note').oninput=()=>{$('report').disabled=!$('note').value.trim();};
$('report').onclick=()=>{
  const note=$('note').value.trim();
  if(!note) return;
  if(activeReview) {
    resumeAfterComment=false;
    revise(note,undefined,true);
    $('comment').close();
    return;
  }
  download('motion-feedback.json',{proposal_digest:data.proposal_digest,station:data.station,mode:'motion_feedback',
    choices:variant?.choices,device:current?.device,joint:current?.joint,label:current?.label,
    position:current?current.q+delta:null,unit:current?.unit,feedback:note});
  $('comment').close(); $('note').value=''; $('report').disabled=true;
};
try {
  viewer=makeViewer($('stage'),invalidate);
  if(!variants.length&&data.preview.parts&&meshes.length) showStatic();
  else if(!variants.length) fail('没有可演示的方案，请先补充设备运动数据。');
  else show(variants.find(ready)||variants.find(x=>x.axes.length)||variants[0]);
} catch(error) {fail(error.message);}

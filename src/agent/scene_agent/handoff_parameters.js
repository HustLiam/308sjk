// Draft one axis at a time. Preview positions are relative to the imported pose.
(()=>{
  const panel=$('parameterPanel'), select=$('parameterAxis'), seek=$('paramSeek');
  const fields=['paramMin','paramMax','paramInit','paramDelta'].map($);
  const [lower,upper,initial,increment]=fields;
  const number=n=>Number(n.toFixed(6)).toString();
  let available, axis, resume, draft, offset, started, unit, original;

  function stopPreview() {
    started=null;
    $('paramPlay').textContent='试动一次';
  }
  function draw(now) {
    if(started!==null) {
      if(started===undefined) started=now;
      const t=Math.min(1,(now-started)/3200);
      const progress=Math.min(1,Math.min(t,1-t)/.43);
      offset=draft.delta*(1-Math.cos(Math.PI*progress))/2;
      if(t===1) stopPreview();
      else invalidate();
    }
    viewer.draw(axis,offset);
    const base=draft?.q_init??axis.q, q=base+offset;
    showReadings(axis,offset,draft);
    seek.value=q;
    seek.setAttribute('aria-valuetext',number(q)+unit);
  }
  function move(amount) {
    stopPreview();
    offset=amount;
    invalidate();
  }
  function readFields(previewTarget) {
    const {limits,editable}=axis.parameters;
    // Display clean input values after the radians → degrees round trip,
    // but keep the original precision for any fields the user hasn't changed.
    const values=fields.map((f,i)=>f.valueAsNumber===original[i].shown?original[i].raw:f.valueAsNumber);
    const [lo,hi,q,step]=values;
    const target=q+step;
    const changed=fields.some((f,i)=>!f.disabled&&values[i]!==original[i].raw);
    let message='', invalid=[];
    const blanks=fields.filter(f=>!f.disabled&&!Number.isFinite(f.valueAsNumber));
    const threshold=axis.unit==='mm' ? .01 : .001;
    if(blanks.length) {
      message='请填写完整的数值。'; invalid=blanks;
    } else if(limits&&lo>=hi) {
      message='下限必须小于上限。'; invalid=[lower,upper];
    } else if(limits&&(q<lo||q>hi)) {
      message='初始读数超出限位。'; invalid=[initial];
    } else if(Math.abs(step)<=threshold) {
      message='演示增量的绝对值须大于 '+threshold+unit+'。'; invalid=[increment];
    } else if(!Number.isFinite(target)||limits&&(target<lo-1e-8||target>hi+1e-8)) {
      message='目标位置 '+number(target)+unit+' 超出限位，请调整增量。'; invalid=[increment];
    }
    for(const field of fields) field.setAttribute('aria-invalid',String(invalid.includes(field)));
    $('paramError').textContent=message;
    $('paramError').hidden=!message;
    select.disabled=changed||available.length===1;
    $('paramReset').hidden=!changed;
    $('paramNotice').textContent=changed?'还原或生成新版后可切换轴':'拖动滑块可临时试动';
    $('paramSave').disabled=!activeReview||!changed||!!message;
    $('paramTrial').hidden=!!message;
    draft=null;
    if(message) {move(0);return;}
    draft={q_init:q,delta:step};
    if(limits&&editable) draft.limits=[lo,hi];
    $('paramRoute').textContent='目标 '+number(target)+unit;
    // A check alone doesn't establish a range for manual scrubbing.
    if(limits) {seek.min=lo;seek.max=hi;}
    seek.hidden=!limits;
    $('paramLo').textContent=limits?number(lo)+unit:'';
    $('paramHi').textContent=limits?number(hi)+unit:'';
    move(previewTarget?step:0);
  }
  function populate() {
    axis=available[Number(select.value)];
    const {limits,editable,source,confidence,continuous}=axis.parameters;
    const rotary=axis.unit==='deg';
    unit=rotary?'°':' mm';
    $('paramEvidence').textContent=confidence;
    $('paramSource').textContent=device(axis.device).name+' · '+source;
    const labels=[continuous?'测试下限':'下限',continuous?'测试上限':'上限',rotary?'初始角度':'初始位置','演示增量'];
    original=[limits?.[0],limits?.[1],axis.q,axis.delta].map(raw=>({
      raw,shown:raw==null?'':Number(raw.toPrecision(15))
    }));
    fields.forEach((f,i)=>{
      $(f.id+'Label').textContent=labels[i]+' ('+unit.trim()+')';
      f.value=original[i].shown;
      f.disabled=i<2&&!limits;
      f.placeholder=f.disabled?'无记录':'';
      f.readOnly=!activeReview||i<3&&(!limits||!editable);
    });
    $('paramHelp').textContent=!activeReview?'当前仅供查看，试动不会改动文件。':
      continuous?'连续轴的范围仅用于本次试动。可调整演示增量。':
      !limits?'缺少限位记录。可修改演示增量，生成时复核范围。':
      !editable?'沿用原始范围和初始读数。可调整演示增量。':
      '初始读数对应导入时的姿态。演示增量可为负数。';
    $('paramSave').hidden=!activeReview;
    $('paramCancel').textContent=activeReview?'取消':'返回预览';
    readFields(false);
  }
  function close() {
    parameterTrial=null;
    panel.hidden=true;
    document.body.classList.remove('editing','tuning');
    start(resume);
    $('jointParameters').focus({preventScroll:true});
  }
  $('jointParameters').onclick=()=>{
    if(!usable||!current?.parameters) return;
    resume=playing;
    start(false);
    available=axesFor(current.device).filter(a=>a.parameters);
    select.replaceChildren(...available.map((a,i)=>{
      const repeated=available.some(b=>b!==a&&b.joint===a.joint);
      return new Option(a.label+' · '+action(a)+(repeated?' · '+a.check:''),String(i));
    }));
    select.value=String(available.indexOf(current));
    panel.hidden=false;
    document.body.classList.add('editing','tuning');
    parameterTrial=draw;
    populate();
    $('parameterTitle').scrollIntoView({block:'nearest'});
    (select.disabled?increment:select).focus({preventScroll:true});
  };
  select.onchange=populate;
  // Editing calibration leaves the arm at the import pose. Only a change to
  // the trial increment shows its endpoint immediately.
  fields.forEach(f=>{f.oninput=()=>readFields(f===increment);});
  seek.oninput=()=>{if(draft) move(seek.valueAsNumber-draft.q_init);};
  $('paramHome').onclick=()=>move(0);
  $('paramPlay').onclick=()=>{
    if(!draft) return;
    if(started!==null) {stopPreview();return;}
    started=undefined;
    $('paramPlay').textContent='停止试动';
    invalidate();
  };
  $('paramReset').onclick=populate;
  $('paramCancel').onclick=close;
  document.addEventListener('keydown',e=>{
    if(e.key==='Escape'&&parameterTrial) {e.preventDefault();close();}
  });
  $('paramSave').onclick=()=>{
    if(!draft||$('paramSave').disabled||!activeReview) return;
    const edit={kind:'parameters',device:axis.device,joint:axis.joint,delta:draft.delta};
    if(axis.check) edit.check=axis.check;
    if(draft.limits) Object.assign(edit,{limits:draft.limits,q_init:draft.q_init});
    const feedback=axis.label+' 参数调整，演示 '+number(draft.q_init)+' → '+number(draft.q_init+draft.delta)+unit;
    revise(feedback,edit,false,axis);
  };
})();

'use strict';
(() => {
  const el = id => document.getElementById('plc-' + id);
  const panel = document.getElementById('workflow-panel-1');
  const endpoint = '/api/assembly-plc';
  const qs = new URLSearchParams(location.search);
  let linkedJob = qs.get('task');
  const names = {'plcopen.xml':'下载 PLCopen XML','test_plan.json':'测试计划',
    'checked_plcopen.xml':'下载 PLCopen XML','checked_plc.st':'下载 ST 源码','offline_report.json':'离线检查报告',
    'requirement_spec.json':'需求规格','scene.spec.json':'场景描述','gate.json':'静态检查','devices.json':'设备初选记录'};
  let scenes = [], settings, busy = false, checking = false, job = null, generation = 0;
  const temporaryKey = () => settings?.assembly_deepseek && el('key').value.trim();
  const accountData = () => temporaryKey() ? {task_api_key:temporaryKey()} : {};
  function clearAccount() {
    el('key').value = '';
    el('account').open = false;
    el('account-result').textContent = '';
  }
  const active = () => scenes.find(s => s.id === el('model').value);
  const key = scene => 'assembly-plc:' + scene.id;
  const node = (tag, text) => {
    const n = document.createElement(tag);
    n.textContent = text;
    return n;
  };
  function report(message, error=false) {
    el('message').textContent = message;
    el('message').classList.toggle('problem',error);
  }
  function controls() {
    const scene = active();
    const locked = busy || checking;
    const configured = settings?.model_ready || temporaryKey();
    el('run').disabled = locked || !scene || !configured || !el('request').value.trim() || !el('accept').checked;
    el('check').disabled = locked || !configured;
    el('stop').hidden = !busy || !job;
    el('example').hidden = !scene || !scene.gripper || scene.axes < 2;
    for (const id of ['refresh','model','request','accept','example','other','key']) el(id).disabled = locked;
  }
  function address(scene) {
    const url = new URL(location.href);
    url.searchParams.delete('motion_dae');
    url.searchParams.delete('task');
    if (scene) {
      url.searchParams.set('view','plc');
      url.searchParams.set('aml',scene.id);
    } else {
      url.searchParams.delete('view');
      url.searchParams.delete('aml');
    }
    history.replaceState(null,'',url);
  }
  async function request(path, data) {
    const response = await fetch(path,data ? {method:'POST',headers:{
      'Content-Type':'application/json','X-Agent-Token':settings.token},body:JSON.stringify(data)} : {});
    const value = await response.json();
    if (!response.ok) throw Error(value.error || '请求失败');
    return value;
  }
  function clear() {
    job = null;
    el('progress').replaceChildren();
    el('files').replaceChildren();
    el('status').textContent = '等待任务';
    report('');
  }
  function show(result, epoch) {
    if (epoch !== generation || result.scene !== active()?.id) return;
    job = result.task;
    const url = new URL(location.href);
    if (url.searchParams.get('task') !== job) {
      url.searchParams.set('task',job);
      history.replaceState(null,'',url);
    }
    localStorage.setItem(key(active()),job);
    busy = result.status === 'running';
    el('status').textContent = ({ready:'静态检查通过',running:'生成中',clarify:'需要补充',cancelled:'已停止',failed:'生成未完成'})[result.status];
    if (result.status==='ready' && result.offline_checked) el('status').textContent = '离线检查通过';
    el('progress').replaceChildren(...result.steps.map((s,i) => node('div',(i+1)+'　'+s)));
    el('progress').scrollTop = el('progress').scrollHeight;
    report(result.message,['failed','clarify'].includes(result.status));
    if (settings.assembly_deepseek && result.status==='failed' && /HTTP 40[12]/.test(result.message)) {
      el('account').open = true;
    }
    el('files').replaceChildren();
    if (result.status==='ready') {
      const simulation = node('button','进入 03 仿真与验证');
      simulation.type = 'button';
      simulation.className = 'primary';
      simulation.onclick = () => showWorkflow(2,{task:result.task});
      el('files').append(simulation);
    }
    for (const name of result.files) {
      const link = node('a',names[name] || name);
      link.href = endpoint + '/file?' + new URLSearchParams({task:job,name});
      link.download = name;
      el('files').append(link);
    }
    if (!busy) el('accept').checked = false;
    controls();
    if (busy) setTimeout(()=>poll(job,epoch),1400);
  }
  async function poll(id,epoch,attempt=0) {
    if (generation !== epoch || !id) return;
    try {
      const data = await request(endpoint+'/state?task='+encodeURIComponent(id));
      if (generation !== epoch) return;
      if (data.scene !== active()?.id) {
        busy=false; job=null; controls();
        return report('任务与所选 AML 不匹配，请检查任务链接。',true);
      }
      if (!el('request').value) el('request').value = data.request;
      show(data,epoch);
    } catch (error) {
      if (generation !== epoch) return;
      if (attempt < 3) return setTimeout(()=>poll(id,epoch,attempt+1),1800);
      busy = false;
      report('未能读取任务进度，点刷新重试。',true); controls();
    }
  }
  function select() {
    const epoch = ++generation, scene = active();
    clear();
    clearAccount();
    el('points').replaceChildren();
    el('accept').checked = false;
    el('request').value = '';
    el('meta').textContent = '';
    if (!scene) {
      controls();
      return report('未找到匹配的装配。请在设备场景生成页加入本地场景，或在这里选择其他已核对的版本。',true);
    }
    address(scene);
    el('meta').textContent = scene.axes + ' 个位置轴 · ' + scene.signals + ' 个设备信号 · ' + scene.gripper + ' 个夹指信号（已计入）';
    el('meta').title = scene.folder + '/AmlDocument.aml';
    for (const point of scene.points) {
      const tr = document.createElement('tr');
      tr.title = point.device;
      tr.append(node('td',point.name),node('td',point.dir==='input'?'输入':'输出'),node('td',point.address));
      el('points').append(tr);
    }
    if (!settings.model_ready) {
      if (settings.assembly_deepseek) el('account').open = true;
      else report('工作台未配置模型密钥，暂时无法生成。',true);
    }
    const id = scene.id === qs.get('aml') && /^assembly_[0-9a-f]{32}$/.test(linkedJob)
      ? linkedJob : localStorage.getItem(key(scene));
    linkedJob = null;
    if (id) {busy=true; job=id; poll(id,epoch);}
    controls();
  }
  async function open(wanted) {
    showWorkflow(1);
    panel.classList.add('with-assembly');
    el('station').hidden = false;
    el('assembly').setAttribute('aria-pressed','true');
    el('other').setAttribute('aria-pressed','false');
    if (busy || checking) {
      if (wanted && active()?.id !== wanted) report('请先等待或停止正在生成的任务。',true);
      return;
    }
    const epoch = ++generation;
    clear();
    el('run').disabled = true;
    try {
      settings = await request('/api/config');
      const data = await request(endpoint);
      if (epoch !== generation) return;
      scenes = data.scenes;
      el('account').hidden = !settings.assembly_deepseek;
      el('model-label').textContent = '模型 · ' + settings.model;
      el('model').replaceChildren(new Option('请选择工位及 AML 版本',''),...scenes.map(scene=>
        new Option(scene.station+' · '+scene.folder+' · '+scene.id.slice(0,8),scene.id)));
      el('model').value = wanted || (scenes.length===1?scenes[0].id:'');
      select();
    } catch (error) {report(error.message,true);}
  }
  el('modes').hidden = false;
  el('other').onclick = () => {
    ++generation;
    panel.classList.remove('with-assembly');
    el('station').hidden = true;
    el('assembly').setAttribute('aria-pressed','false');
    el('other').setAttribute('aria-pressed','true');
    address(null);
  };
  el('assembly').onclick = () => { if (el('station').hidden) open(); };
  el('refresh').onclick = () => open(active()?.id);
  el('model').onchange = select;
  el('key').oninput = () => {
    el('account-result').textContent = '';
    el('accept').checked = false;
    controls();
  };
  el('check').onclick = async () => {
    if (busy || checking) return;
    const label = temporaryKey() ? '临时密钥' : '默认账户';
    const target = el('account-result');
    checking = true;
    controls();
    target.classList.remove('problem');
    target.textContent = '正在查询…';
    try {
      const result = await request(endpoint+'/account',accountData());
      target.textContent = label + ' · ' + result.message;
      target.classList.toggle('problem',!result.available);
    } catch (error) {
      target.textContent = error.message;
      target.classList.add('problem');
    } finally {
      checking = false;
      controls();
    }
  };
  window.addEventListener('pagehide',clearAccount);
  el('accept').onchange = el('request').oninput = controls;
  el('example').onclick = () => {
    el('request').value = active().station + ' 工位执行一次空载协同运动。先打开夹指，导轨带动机器人移动，机械臂六轴协调到达第一姿态，停稳后空合夹指。六轴移动到第二姿态，停稳后打开夹指，机械臂和导轨依次回到初始位置。请根据行程选择合适的点位和节拍，使用实际反馈判定到位。其他设备保持不动，不抓取、不焊接。';
    controls();
  };
  el('run').onclick = async () => {
    if (el('run').disabled) return;
    const epoch = ++generation;
    clear(); busy=true; controls();
    el('status').textContent = '正在提交';
    try {
      const result = await request(endpoint+'/generate',{scene:active().id,request:el('request').value,
        confirm:el('accept').checked,...accountData()});
      clearAccount();
      show(result,epoch);
    } catch (error) {
      busy=false; el('status').textContent='未提交';report(error.message,true);controls();
    }
  };
  el('stop').onclick = async () => {
    if (!job) return;
    try { show(await request(endpoint+'/stop',{task:job}),++generation); }
    catch (error) {report(error.message,true);}
  };
  globalThis.AssemblyPlc = {open, selected:() => el('station').hidden ? null : job};
  if (qs.get('view')==='plc') open(qs.get('aml'));
})();

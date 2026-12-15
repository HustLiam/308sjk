'use strict';

// A and C share the same dialog, job polling, version and checked downloads as B.
// Nothing in the parent page can approve a motion without B's current iframe.
class AssemblyFlow {
  constructor(panel) {
    this.panel = panel;
    const $ = this.$ = name => panel.dialog.querySelector('#abc-' + name);
    $('a').onclick = () => {
      const id = panel.state?.baseline_id;
      if (id) panel.open({id});
      else if (panel.state?.step) this.view('groups');
      else panel.open({stepPath:''});
    };
    $('b').onclick = $('preview').onclick = () => {
      if (panel.version) panel.display(panel.revision,true);
      else panel.open();
    };
    $('c').onclick = $('next').onclick = () => {
      if (!panel.editable() || !panel.version.confirmed) return;
      if (panel.version.io) this.io(panel.version);
      else panel.submit('io',{});
    };
    $('static').onclick = () => panel.open();
    $('replace').onclick = () => panel.open({stepPath:''});
    $('pick').onclick = () => $('file').click();
    $('file').onchange = () => {
      const file = $('file').files[0];
      if (file) this.choose(file);
      $('file').value = '';
    };
    $('picker').ondragover = event => {event.preventDefault(); $('picker').classList.add('dragging');};
    $('picker').ondragleave = () => $('picker').classList.remove('dragging');
    $('picker').ondrop = event => {
      event.preventDefault();
      $('picker').classList.remove('dragging');
      if (event.dataTransfer.files.length === 1) this.choose(event.dataTransfer.files[0]);
      else panel.alert('请选择一份 STEP 总装，引用多份文件时请填本机路径。');
    };
    $('example').onclick = () => this.choose(null,'',true);
    $('path').oninput = () => this.choose(null,$('path').value);
    $('import').onsubmit = event => {event.preventDefault();this.scan();};
    $('approve').onclick = () => this.approve();
    $('restore').onclick = () => {
      for (const row of panel.version.io.points) this.addresses.get(row.name).value = row.address;
      panel.alert('');
    };
    $('change').onclick = () => this.io(panel.version,true);
    $('build').onclick = () => this.publish();
    $('load-io').onclick = () => $('io-file').click();
    $('io-file').onchange = () => this.loadPoints();
    $('filter').onchange = () => {
      const kind = $('filter').value;
      for (const row of $('points').rows) row.hidden = !!kind && kind !== row.dataset.kind;
      $('points').closest('.abc-table').scrollTop = 0;
    };
  }

  lock(busy) {
    const $ = this.$;
    $('panel').inert = busy;
    $('nav').inert = busy;
    if (busy) $('next').hidden = true;
    else this.navigation();
  }

  navigation() {
    const $ = this.$, panel = this.panel, v = panel.version;
    const visible = panel.dialog.dataset.flow || 'b';
    const current = visible === 'b' ? 'b' : visible === 'io' ? 'c' : 'a';
    for (const key of ['a','b','c']) {
      if (key === current) $(key).setAttribute('aria-current','step');
      else $(key).removeAttribute('aria-current');
    }
    $('nav').hidden = !!panel.returnPreview;
    $('c').disabled = !v?.confirmed || !panel.editable();
    $('c').title = $('c').disabled ? '先在最新版中确认整体运动' : '使用已确认的 DAE 包';
    $('next').hidden = $('c').disabled || visible !== 'b';
    $('next').textContent = v?.aml ? '查看 AML 结果 →' : '核对 I/O →';
    $('context').textContent = panel.state?.station || panel.state?.step?.station || '';
    $('b').disabled = visible === 'groups' || visible === 'b';
    $('a').disabled = current === 'a';
  }

  view(name) {
    const $ = this.$, panel = this.panel;
    panel.dialog.dataset.flow = name;
    $('panel').hidden = name === 'b';
    for (const stage of ['import','groups','io']) $(stage).hidden = name !== stage;
    if (!panel.returnPreview) panel.$('title').textContent = name === 'b' ? '运动学 DAE' : '工位装配';
    this.navigation();
    panel.dialog.scrollTop = 0;
  }

  start(path, request='') {
    const $ = this.$;
    this.panel.query('step');
    $('import').reset();
    $('local').open = !!path;
    $('request').value = request;
    $('agent').checked = false;
    $('joints').value = '';
    this.choose(null,path);
    const recent = this.panel.recent().slice(0,3);
    $('recent').replaceChildren();
    if (recent.length) {
      $('recent').append(this.node('span','最近任务'));
      for (const row of recent) {
        const button = this.node('button',row.name);
        button.type = 'button';
        button.onclick = () => this.panel.open({id:row.id});
        $('recent').append(button);
      }
    }
    this.view('import');
  }

  node(tag,text) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    return element;
  }

  choose(file, path='', sample=false) {
    const $ = this.$;
    this.panel.alert('');
    if (file && (!/\.ste?p$/i.test(file.name) || !file.size || file.size > 256*MiB)) {
      this.panel.alert('请选择非空的 STEP 文件。超过 256 MiB 时请填写本机完整路径。');
      return;
    }
    this.file = file;
    this.sample = sample;
    $('path').value = path;
    const name = sample ? 'ST_010.step' : file?.name || path.split(/[/\\]/).pop();
    $('filename').textContent = name ? name + (file ? ' · ' + (file.size/MiB).toFixed(1) + ' MiB' : '') : '或将文件拖到这里';
    const stem = name.replace(/\.ste?p$/i,'');
    $('station').value = /^ST_?010$/i.test(stem) ? 'ST010' : stem.replace(/[^\w.\-\u4e00-\u9fff]/g,'_').slice(0,64);
    if (sample) $('up').value = 'Z';
    if (sample || file) $('local').open = false;
  }

  async scan() {
    const $ = this.$, panel = this.panel, token = panel.generation;
    if (panel.busy) return;
    let path = $('path').value.trim();
    if (!this.file && !this.sample && !path) return panel.alert('请选择 STEP 总装。');
    panel.alert('');
    panel.lock(true);
    try {
      if (this.file) {
        panel.$('status').hidden = false;
        panel.$('status').textContent = '正在上传 STEP…';
        const file = this.file;
        const items = [{category:'geometry',name:file.name,size:file.size}];
        const batch = await panel.api(DESIGN_REGISTER_URL,{items});
        const url = DESIGN_UPLOAD_URL + '?' + new URLSearchParams({batch:batch.id,index:0});
        const result = await panel.api(url,file,'application/octet-stream');
        path = result.items[0].path;
      }
      if (token !== panel.generation) return;
      panel.clear();
      panel.inputs = {station:$('station').value.trim(),up_axis:$('up').value,path,
                      example:this.sample ? 'step_st010' : ''};
      panel.submit('step',panel.inputs);
    } catch (error) {
      if (token === panel.generation) {
        panel.lock(false);
        panel.$('status').hidden = true;
        panel.alert(error.message);
      }
    }
  }

  stepState(state) {
    if (!state.step) {
      if (state.inputs.up_axis && state.phase === 'failed') {
        this.view('import');
        this.choose(null,state.inputs.path,state.inputs.example==='step_st010');
        this.$('station').value = state.inputs.station;
        this.$('up').value = state.inputs.up_axis;
        return true;
      }
      return false;
    }
    const $ = this.$, step = state.step;
    $('source').textContent = step.name + ' · ' + step.report.parts + ' 个零件实例 · ' + step.up_axis + ' 向上。' +
      (step.reference ? '已匹配 ST010 同源分组，预览将核对同源 AML 和 DAE 中的运动资料。' :
                        '当前划分来自装配树。几何推断的运动参数仅供仿真，请核对实际限位与零位。');
    const choices = new Map(step.devices.map(item => [item.id,{...item}]));
    this.rows = new Map(choices);
    $('tree').open = false;
    $('search').value = '';
    const nodes = step.nodes.map(item => {
      const row = this.node('label');
      const box = this.node('input');
      box.type = 'checkbox';
      box.checked = this.rows.has(item.id);
      box.onchange = () => {
        if (!choices.has(item.id)) choices.set(item.id,{id:item.id,name:item.name,role:''});
        if (box.checked) this.rows.set(item.id,choices.get(item.id));
        else this.rows.delete(item.id);
        this.groups(step);
      };
      row.append(box,this.node('span',item.occurrence + '  ' + item.name));
      row.style.paddingLeft = Math.min(8,item.occurrence.split('.').length-1)*12 + 'px';
      return row;
    });
    $('nodes').replaceChildren(...nodes);
    $('search').oninput = () => {
      const text = $('search').value.trim().toLowerCase();
      for (const row of nodes) row.hidden = !row.textContent.toLowerCase().includes(text);
    };
    this.groups(step);
    this.view('groups');
    return true;
  }

  groups(step) {
    const $ = this.$, owners = new Map(), counts = new Map();
    let missing = 0, overlap = '';
    for (const row of step.nodes) {
      let owner = owners.get(row.parent_id);
      if (this.rows.has(row.id)) {
        if (owner) overlap = row.occurrence;
        owner = row.id;
      }
      owners.set(row.id,owner);
      if (row.kind === 'part') {
        if (owner) counts.set(owner,(counts.get(owner)||0)+1);
        else missing++;
      }
    }
    const check = () => {
      const message = overlap ? '设备有重叠，请取消 ' + overlap + ' 或上级节点的勾选。' :
        missing ? missing + ' 个零件还没有分配，请展开上方列表调整。' :
        [...this.rows.values()].some(row => !row.name.trim() || !row.role) ? '请填写所有设备名称并选择设备类型。' : '';
      $('approve').disabled = !!message;
      $('check').textContent = message || '已分配全部零件，共 ' + this.rows.size + ' 台设备。';
      $('check').classList.toggle('warning',!!message);
    };
    $('devices').replaceChildren();
    for (const item of step.nodes) {
      const row = this.rows.get(item.id);
      if (!row) continue;
      const tr = this.node('tr'), name = this.node('input'), select = this.node('select');
      name.type = 'text';
      name.maxLength = 200;
      name.value = row.name;
      name.setAttribute('aria-label',item.occurrence + ' 设备名称');
      name.oninput = () => {row.name = name.value;check();};
      select.setAttribute('aria-label',item.occurrence + ' 设备类型');
      select.append(new Option('选择类型',''));
      for (const [key,label] of Object.entries(step.roles)) select.append(new Option(label,key));
      select.value = row.role;
      select.onchange = () => {row.role = select.value;check();};
      tr.append(this.node('td',item.occurrence),this.node('td'),this.node('td'),this.node('td',counts.get(item.id)||0));
      tr.children[1].append(name);
      tr.children[2].append(select);
      $('devices').append(tr);
    }
    check();
  }

  async approve() {
    const $ = this.$, panel = this.panel, token = panel.generation;
    if (panel.busy || !panel.state?.step || $('approve').disabled) return;
    panel.lock(true);
    try {
      const file = $('joints').files[0];
      const joint_path = file ? await DesignIntake.uploadJoints(panel.api,file) : '';
      if (token !== panel.generation) return;
      const devices = panel.state.step.nodes.filter(n=>this.rows.has(n.id)).map(n=>this.rows.get(n.id));
      const data = {baseline_id:panel.state.id,step_digest:panel.state.step.digest,
                    devices,request:$('request').value.trim(),joint_path};
      panel.$('agent').checked = $('agent').checked;
      this.view('b');
      panel.begin(data);
    } catch (error) {
      if (token === panel.generation) {panel.lock(false);panel.alert(error.message);}
    }
  }

  failed(state) {
    if (state.baseline_id) {
      this.view('b');
      this.panel.alert('可点上方「拆分 STEP」返回，调整设备划分后重试。');
    }
  }

  display(version,latest,forcePreview) {
    if (!forcePreview && latest && version.io && ['io','published','needs_input','install_failed'].includes(this.panel.state.phase)) {
      this.io(version,this.panel.state.phase === 'needs_input');
      return true;
    }
    this.view('b');
    return false;
  }

  io(version,editing=false) {
    const $ = this.$, {io,aml} = version;
    // Release the large WebGL scene while C checks and builds the model.
    this.panel.$('stage').replaceChildren();
    this.panel.frame = null;
    this.view('io');
    const finished = !!aml && !editing;
    $('editor').hidden = $('build').hidden = finished;
    $('result').hidden = $('change').hidden = !finished;
    const axes = io.points.filter(p => p.role==='target').length;
    $('io-summary').textContent = '运动第 ' + version.revision + ' 版 · ' + axes + ' 个位置轴 · ' + io.points.length +
      ' 个信号。地址仅用于仿真，不能直接下发到现场 PLC。';
    if (finished) {
      const report = aml.report;
      const links = [...this.panel.$('downloads').children].filter(link => link.textContent.includes('AML') ||
        link.textContent.includes('I/O') || link.textContent.includes('报告'));
      $('result').replaceChildren(this.node('h4','装配 AML 已生成'),
        this.node('p',report.dae_count + ' 份外部 DAE · ' + report.links + ' 处安装 · ' + report.model_joints +
          ' 个机械关节 · ' + report.position_signals + ' 个位置信号 · ' + report.gripper_signals + ' 个已绑定夹指信号'),
        this.node('p','完整包包含 AML、引用模型、I/O 表及仿真文件。解压后保留目录结构。'));
      if (report.unbound_discrete.length) $('result').append(this.node('p','尚未绑定运动的开关量：' + report.unbound_discrete.join('、')));
      if (report.notes.length) {
        const pending = this.node('details');
        pending.append(this.node('summary','查看未纳入本次控制的设备（' + report.notes.length + ' 项）'));
        for (const note of report.notes) pending.append(this.node('p',note));
        $('result').append(pending);
      }
      const downloads = this.node('div');
      downloads.className = 'abc-tools';
      downloads.append(...links.map(link => link.cloneNode(true)));
      const path = this.node('input');
      path.type = 'text'; path.readOnly = true; path.value = aml.installed?.path || aml.path;
      path.setAttribute('aria-label','本机 AML 路径');
      path.onclick = () => path.select();
      $('result').append(downloads);
      const plc = this.node('button','进入 PLC 代码生成 →');
      plc.type = 'button';
      plc.className = 'primary';
      plc.onclick = async () => {
        if (!globalThis.AssemblyPlc) {
          this.panel.alert('当前服务版本较旧，请启动新版装配工作台。');
          return;
        }
        this.panel.dialog.close();
        await globalThis.AssemblyPlc.open(report.aml_sha256);
      };
      $('result').append(plc);
      if (aml.installed) {
        const checks = aml.installed.axes + ' 轴位置' + (aml.installed.gripper ? '与夹指反馈' : '');
        $('result').append(this.node('p','已加入本地场景 · ' + checks + '检查通过。本次未运行 PLC。'));
      } else {
        const save = this.node('button','加入本地场景并检查接口');
        save.type = 'button';
        save.className = 'primary';
        save.onclick = () => this.panel.submit('install',{aml_sha256:report.aml_sha256});
        $('result').append(save,this.node('p','将完整模型保存到项目 scenes 目录，供代码生成读取。仅检查仿真反馈，不启动 PLC。'));
      }
      $('result').append(this.node('p','本机 AML 路径，点击可全选复制'),path);
      return;
    }
    $('grip-label').hidden = !io.gripper;
    $('grip').checked = aml?.gripper ?? io.gripper;
    $('io-notes').textContent = io.notes.join('。');
    this.addresses = new Map();
    $('filter').value = '';
    $('points').replaceChildren();
    for (const p of io.points) {
      const tr = this.node('tr');
      const axis = p.name.match(/_(\d+)_(target|actual)$/);
      tr.dataset.kind = axis ? p.role : 'other';
      const parts = p.device.split(' ');
      const label = axis ? parts[0] + ' · 轴 ' + axis[1] + ' · ' + parts.at(-1) : p.device;
      const cell = this.node('td',label);
      cell.title = p.device;
      cell.append(this.node('small',p.name));
      const control = this.node('input');
      control.type = 'text'; control.spellcheck = false; control.maxLength = 20;
      control.setAttribute('aria-label',p.name + ' 地址');
      control.value = aml?.addresses[p.name] || p.address;
      this.addresses.set(p.name,control);
      const scale = p.per_count ? p.per_count + (p.unit === 'deg' ? '°' : ' ' + p.unit) : '—';
      tr.append(cell,this.node('td',p.dir==='output'?'输出':'输入'),this.node('td',p.type),this.node('td',scale),this.node('td'));
      tr.lastChild.append(control);
      $('points').append(tr);
    }
  }

  async loadPoints() {
    const $ = this.$, panel = this.panel, token = panel.generation;
    const file = $('io-file').files[0];
    $('io-file').value = '';
    if (!file) return;
    try {
      if (file.size > 1024*1024) throw Error('仿真表最大 1 MiB。');
      const data = JSON.parse(await file.text());
      if (token !== panel.generation) return;
      const list = Array.isArray(data) ? data : data.io_list;
      if (!Array.isArray(list)) throw Error('请选择 io_list.json。');
      const map = new Map(list.map(p=>[p.name,p]));
      if (map.size !== list.length || map.size !== this.addresses.size) throw Error('点表数量不符或存在重名信号。');
      for (const p of panel.version.io.points) {
        const row = map.get(p.name);
        if (!row || (p.unit || '') !== (row.unit || '') ||
            ['device','dir','type','range'].some(k=>JSON.stringify(p[k]??null)!==JSON.stringify(row[k]??null)))
          throw Error('设备、信号或量程不一致：' + p.name);
      }
      for (const [name,control] of this.addresses) control.value = map.get(name).address;
      panel.alert('');
    } catch (error) {panel.alert(error.message);}
  }

  publish() {
    const $ = this.$, panel = this.panel;
    if (!panel.editable() || !panel.version.confirmed) return;
    const used = new Set(['%QW20']), addresses = {};
    for (const p of panel.version.io.points) {
      const control = this.addresses.get(p.name), value = control.value.trim();
      const pattern = p.type === 'BOOL' ? /^%QX(0|[1-9]\d*)\.[0-7]$/ : /^%QW(0|[1-9]\d*)$/;
      if (used.has(value) || !pattern.test(value)) {
        $('filter').value = '';
        $('filter').onchange();
        control.focus();
        panel.alert('地址格式错误、重复或占用保留地址：' + value + '。请核对 ' + p.name);
        return;
      }
      addresses[p.name] = value;
      used.add(value);
    }
    panel.submit('aml',{addresses,gripper:$('grip').checked,io_digest:panel.version.io.digest});
  }
}

globalThis.AssemblyFlow = AssemblyFlow;

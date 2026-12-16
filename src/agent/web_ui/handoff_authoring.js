'use strict';

const isStaticDaeSource = path => /\.dae$|(?:^|[/\\])index\.json$/i.test(path);
const motionExamples = {
  neutral:'匿名机械臂 · 仅有零件编号',
  linkage:'静态机械臂 DAE', static:'静态转盘', st010:'ST010 · A 的完整工位', rail:'ST010 导轨练习'
};

// The parent owns credentials and every write. Only the current preview can
// propose feedback or a confirmation, always for its own immutable revision.
class DaeAuthoring {
  constructor(dialog, api, intake) {
    this.dialog = dialog;
    this.api = api;
    this.$ = name => dialog.querySelector('#ds-dae-' + name);
    this.generation = 0;
    if (globalThis.AssemblyFlow) this.flow = new AssemblyFlow(this);
    const $ = this.$;
    // Keep the clock outside the live region. Only announce actual stage changes.
    this.elapsed = document.createElement('div');
    this.elapsed.id = 'ds-dae-elapsed';
    this.elapsed.hidden = true;
    $('status').after(this.elapsed);
    $('close').onclick = () => this.returnPreview ? this.cancelSupply() : dialog.close();
    $('cancel').onclick = () => this.cancelSupply();
    dialog.oncancel = event => {
      if (!this.returnPreview) return;
      event.preventDefault();
      this.cancelSupply();
    };
    $('reset').onclick = () => this.open();
    $('intake').onclick = () => intake();
    $('path').oninput = () => this.alert('');
    $('joints-select').onclick = () => $('joints-upload').click();
    $('joints-upload').onchange = async () => {
      const file = $('joints-upload').files[0], token = this.generation;
      $('joints-upload').value = '';
      if (!file) return;
      this.lock(true);
      this.alert('');
      try {
        const path = await DesignIntake.uploadJoints(this.api,file);
        if (token === this.generation) $('joints').value = path;
      } catch (error) {
        if (token === this.generation) this.alert(error.message);
      } finally {
        if (token === this.generation) this.lock(false);
      }
    };
    for (const example of Object.keys(motionExamples)) $(example).onclick = () => this.begin({
      example,request:['linkage','neutral'].includes(example) ? $('request').value.trim() : ''
    });
    $('form').onsubmit = event => {
      event.preventDefault();
      if (!this.example && !isStaticDaeSource($('path').value.trim())) {
        this.alert('请选择静态 DAE 或 A 的 index.json。其他设计文件请先交给 A 转为静态 DAE。');
        $('path').focus();
        return;
      }
      if ($('joints').value.trim() && !/\.json$/i.test($('joints').value.trim())) {
        this.alert('关节资料请使用 JSON。没有关节表也可以留空。');
        $('joint-options').open = true;
        $('joints').focus();
        return;
      }
      this.begin({
        example:this.example, path:this.example ? '' : $('path').value.trim(),
        joint_path:$('joints').value.trim(), request:$('request').value.trim()
      });
    };
    $('versions').onchange = () => this.display(Number($('versions').value));
    $('compare').onclick = () => this.display(this.revision === this.state.revision ?
      this.state.versions.at(-2).revision : this.state.revision);
    $('edit-open').onclick = () => this.showEdit($('edit').hidden);
    $('edit').onsubmit = event => {
      event.preventDefault();
      const text = $('feedback').value.trim();
      if (text.startsWith('{')) this.importFeedback(text);
      else if (text) this.revise({feedback:text});
    };
    $('import').onclick = () => $('file').click();
    $('file').onchange = async () => {
      const file = $('file').files[0], token = this.generation;
      $('file').value = '';
      if (!file) return;
      if (file.size > 1024 * 1024) return this.alert('请选择 1 MB 以内的反馈文件。');
      try {
        const content = await file.text();
        if (token === this.generation) this.importFeedback(content);
      } catch {this.alert('无法读取所选文件，请检查后再试。');}
    };
    $('feedback').onpaste = event => {
      const text = event.clipboardData?.getData('text').trim();
      if (text?.startsWith('{')) {event.preventDefault(); this.importFeedback(text);}
    };
    dialog.onclose = () => {this.clear(); this.query('');};
    window.addEventListener('message', event => {
      if (!dialog.open || event.origin !== location.origin || !this.frame ||
          event.source !== this.frame.contentWindow || !this.editable()) return;
      const data = event.data;
      if (data?.type === 'dae-revise') {
        const {feedback, device, joint, choices, proposal_digest, edit} = data;
        this.revise({feedback, device, joint, choices, proposal_digest, edit,
          force_agent:data.force_agent===true});
      } else if (data?.type === 'dae-confirm' && !this.version.confirmed) {
        this.submit('confirm', {decisions:data.decisions});
      } else if (data?.type === 'dae-supply') {
        // Keep the actual WebGL frame mounted. Fetching the task again would
        // reset the selected axis, camera, playback and any unsent feedback.
        this.returnPreview = {
          state:this.state, inputs:this.inputs, revision:this.revision, scroll:this.dialog.scrollTop,
          agent:$('agent').checked, editing:!$('edit').hidden, feedback:$('feedback').value,
          note:$('note').textContent
        };
        this.setup(this.state.inputs || this.inputs, true);
      }
    });
  }

  query(value) {
    const url = new URL(location.href);
    url.searchParams.set('view','scenes');
    if (value) url.searchParams.set('motion_dae',value);
    else url.searchParams.delete('motion_dae');
    history.replaceState(history.state,'',url);
  }

  open({id, path, jointPath, request, stepPath} = {}) {
    if (this.dialog.open && path && !id) {
      const oldPath = this.$('path').value.trim();
      this.setup({path, joint_path:jointPath || (!oldPath || oldPath === path ? this.$('joints').value : ''),
        request:request || this.$('request').value}, !!this.returnPreview);
      return;
    }
    if (!this.dialog.open) this.dialog.showModal();
    this.$('agent').checked = true;
    this.setup({path, joint_path:jointPath, request});
    if (stepPath !== undefined) this.flow.start(stepPath,request);
    else if (id) this.restore(id);
  }

  clear(keepPreview = false) {
    this.generation++;
    this.readRetries = 0;
    clearTimeout(this.timer);
    this.stopClock();
    this.showAgentRun();
    this.state = this.version = null;
    if (keepPreview) return;
    this.returnPreview = this.frame = null;
    this.$('stage').replaceChildren();
  }

  supplyMode(active) {
    this.dialog.classList.toggle('is-supply',active);
    this.$('title').textContent = active ? '补充资料' : '运动学 DAE';
    this.$('close').setAttribute('aria-label',active ? '取消补充资料' : '关闭运动学 DAE');
    this.$('cancel').hidden = !active;
  }

  cancelSupply() {
    const previous = this.returnPreview, $ = this.$;
    if (!previous) return;
    this.clear(true); // Ignore late uploads and polls from the abandoned form.
    this.returnPreview = null;
    this.supplyMode(false);
    this.state = previous.state;
    this.inputs = previous.inputs;
    this.query(this.state.id);
    this.alert('');
    this.lock(false);
    $('agent').checked = previous.agent;
    $('feedback').value = previous.feedback;
    $('note').textContent = previous.note;
    this.display(previous.revision);
    if (previous.editing) this.showEdit(true);
    this.dialog.scrollTop = previous.scroll;
    this.frame.contentWindow.postMessage({type:'dae-supply-return'}, location.origin);
  }

  showClock(seconds = 0) {
    // The server includes queue time and may have started this task in another tab.
    this.started = Math.min(this.started ?? Infinity, performance.now() - 1000 * seconds);
    if (this.clock !== undefined) return;
    const hint = this.recent().some(task => task.id === this.state.id) ?
      '可关闭此窗口，稍后回到「运动学 DAE」继续上次任务。' : '关闭此窗口后任务仍会继续。';
    const update = () => {
      const n = Math.floor((performance.now() - this.started) / 1000);
      const minutes = n >= 60 ? Math.floor(n / 60) + ' 分 ' : '';
      this.elapsed.textContent = '已用时 ' + minutes + n % 60 + ' 秒 · ' + hint;
    };
    update();
    this.elapsed.hidden = false;
    this.clock = setInterval(update, 1000);
  }

  stopClock() {
    clearInterval(this.clock);
    this.clock = this.started = undefined;
    this.elapsed.hidden = true;
  }

  setup(inputs = {}, supply = false) {
    const $ = this.$;
    // An old task can still be played and revised. Its original CAD path and
    // joint table cannot seed a new static-DAE task.
    const legacy = supply && (inputs.example ? !Object.hasOwn(motionExamples,inputs.example) :
      !isStaticDaeSource(inputs.path || ''));
    if (legacy) inputs = {request:inputs.request};
    $('resume').onclick=()=>this.restore($('recent').value);
    this.clear(supply);
    if (!supply) this.query('1');
    this.alert('');
    this.dialog.classList.remove('has-preview');
    for (const name of ['stage','reset','history','change','downloads','status','edit-open','edit']) $(name).hidden = true;
    $('setup').hidden = false;
    $('model').hidden = false;
    $('model').prepend($('agent-label'),$('agent-notice'));
    $('feedback').value = '';
    $('note').textContent = '可以读取 motion-feedback.json';
    this.fill(inputs);
    this.example = supply ? inputs.example || '' : '';
    $('path').readOnly = !!this.example;
    if (this.example) $('path').value = this.name(inputs);
    this.supplyMode(supply);
    this.flow?.view('b');
    $('joint-options').open = supply || !!inputs.joint_path;
    $('guidance').textContent = legacy ?
      '这是旧版设计任务。请先选择 A 提供的静态 DAE 或 index.json，再补充资料。取消可回到原预览。' : supply ?
      '可补充关节表或安装说明。生成时会新建任务，取消可返回刚才的预览。' :
      '装配包请保留 index.json 和 dae_lib 的相对路径。已有运动学的 DAE 请走设备场景装配。';
    $('start').textContent = supply ? '补充资料并生成' : '生成运动预览';
    this.lock(false);
    const recent = this.recent();
    $('recent').replaceChildren(...recent.map(task => new Option(task.name, task.id)));
    $('recent').hidden = supply || recent.length <= 1;
    $('recent').onchange = () => {$('resume').textContent = '继续所选任务';};
    $('resume').textContent = '继续上次任务';
    $('resume').hidden = supply || !recent.length;
    if (supply) $(legacy?'path':'joints').focus();
  }

  fill(inputs) {
    this.inputs = inputs;
    this.$('path').value = inputs.path || '';
    this.$('request').value = inputs.request || '';
    this.$('joints').value = inputs.joint_path || '';
  }

  name(inputs) {
    if (inputs.station) return inputs.station + ' · STEP';
    return motionExamples[inputs.example] || inputs.path?.split(/[\\/]/).pop() || '历史运动任务';
  }

  recent(task) {
    try {
      const key = 'robotcell-dae-recent';
      const list = JSON.parse(localStorage.getItem(key) || '[]');
      if (!task) return list;
      localStorage.setItem(key, JSON.stringify([task,...list.filter(row => row.id !== task.id)].slice(0,12)));
    } catch {return [];}
  }

  alert(message) {
    const box = this.$('alert');
    box.hidden = !message;
    box.textContent = message;
  }

  showAgentRun(run, version) {
    const line = this.$('agent-run');
    line.hidden = !run;
    line.textContent = '';
    if (!run) return;
    // A rejected request can leave the last successful preview on screen.
    // Only the operation record can tell us whether the model was called.
    const current = this.state.last_agent === run;
    const retained = current && version && run.revision == null;
    const local = run.status === 'local';
    const stages = run.stages || [];
    const model = run.model ? '（' + run.model + '）' : '';
    const trace = stages.map(s => s.stage + (s.ok ? '' : '（无有效回复）')).join(' → ');
    const prefix = current ? '本次' : '第 ' + version.revision + ' 版';
    let result;
    if (local) result = '仅本地处理，未调用 Agent';
    else if (run.applied) result = '已采用 Agent 结果' + model;
    else result = stages.length ? '已请求 Agent' + model + '，未采用结果' : '没有模型调用记录';
    if (retained) result += '，仍显示第 ' + version.revision + ' 版';
    line.className = retained || (!local && !run.applied) ? 'unused' : '';
    line.textContent = prefix + result + '。' + trace;
  }

  lock(busy) {
    this.busy = busy;
    this.flow?.lock(busy);
    if (!busy) this.stopClock();
    for (const name of ['agent','start','reset','intake','resume',...Object.keys(motionExamples),'versions','compare','edit-open','revise','joints-select','import'])
      this.$(name).disabled = busy;
    this.$('stage').inert = busy;
    this.dialog.classList.toggle('is-working', busy);
  }

  editable() {
    return !this.returnPreview && !this.busy && this.version && this.revision === this.state.revision;
  }

  begin(inputs) {
    this.clear(!!this.returnPreview);
    this.inputs = inputs;
    this.submit('start', {...inputs, use_agent:this.$('agent').checked});
  }

  revise(data) {
    if (!this.editable()) return;
    this.$('feedback').value = data.feedback || '';
    this.submit('revise', {...data, use_agent:data.force_agent===true||this.$('agent').checked});
  }

  restore(id) {
    if (this.state && this.state.id !== id) this.clear();
    this.submit('state?id=' + encodeURIComponent(id));
  }

  async submit(action, data) {
    const token = ++this.generation;
    const $ = this.$;
    const polling = this.busy && this.state?.phase === 'busy' && data === undefined;
    if (!polling) {
      this.lock(true);
      this.alert('');
      this.showAgentRun();
      $('change').hidden = true;
      $('status').hidden = false;
      $('status').textContent = '正在读取运动任务…';
      $('status').className = '';
    }
    try {
      if (data && !['start','step'].includes(action)) Object.assign(data, {id:this.state.id, revision:this.revision});
      const state = await this.api('/api/device-scene/dae-' + action, data);
      if (token !== this.generation) return;
      this.readRetries = 0;
      if (!this.state) {
        this.query(state.id);
        this.fill(state.inputs || this.inputs);
        if (state.baseline_id) $('agent').checked = state.inputs.use_agent === true;
        this.recent({id:state.id, name:(state.station ? state.station + ' · 运动' : this.name(this.inputs)) + ' · ' + state.id.slice(-6)});
      }
      this.state = state;
      if ($('status').textContent !== state.message) $('status').textContent = state.message;
      $('status').hidden = !state.message;
      if (state.phase === 'busy') {
        this.showClock(state.elapsed_seconds);
        $('setup').hidden = true;
        $('edit').hidden = true;
        $('edit-open').setAttribute('aria-expanded','false');
        if (!this.version) $('model').hidden = true;
        this.timer = setTimeout(() => this.restore(state.id),800);
        return;
      }
      this.lock(false);
      $('model').hidden = false;
      $('status').className = state.phase;
      if (this.flow?.stepState(state)) return;
      if (state.versions.length) {
        if (this.returnPreview) {
          this.returnPreview = null;
          this.supplyMode(false);
        }
        this.display(state.revision);
        if (state.phase === 'needs_input' && !this.version.static) this.showEdit(true);
        else if (state.phase !== 'needs_input') $('feedback').value = '';
      } else {
        this.showAgentRun(state.last_agent);
        $('setup').hidden = false;
        $('reset').hidden = !!this.returnPreview;
        this.flow?.failed(state);
      }
    } catch (error) {
      if (token !== this.generation) return;
      // Retry only the read of an existing job. A write may already have succeeded.
      if (polling && error instanceof TypeError && (this.readRetries || 0) < 4) {
        this.readRetries = (this.readRetries || 0) + 1;
        $('status').textContent = '连接中断，正在重新查询进度…';
        this.timer = setTimeout(() => this.restore(this.state.id), 1200 * this.readRetries);
        return;
      }
      this.lock(false);
      $('status').hidden = true;
      this.alert(error.message);
      $('reset').hidden = !!this.returnPreview;
      if (this.returnPreview) $('setup').hidden = false;
      if (this.state) {
        const retry = document.createElement('button');
        retry.textContent = '刷新任务';
        retry.onclick = () => this.restore(this.state.id);
        $('alert').append(retry);
      }
    }
  }

  display(revision, forcePreview=false) {
    const state = this.state;
    const version = state.versions.find(item => item.revision === revision);
    if (!version || this.busy) return;
    this.version = version;
    this.revision = revision;
    const $ = this.$, latest = revision === state.revision;
    $('setup').hidden = true;
    $('history').hidden = $('reset').hidden = $('change').hidden = false;
    $('versions').replaceChildren(...state.versions.map(item =>
      new Option('第 ' + item.revision + ' 版' + (item.confirmed ? ' · 已确认' : ''), String(item.revision))));
    $('versions').value = String(revision);
    $('versions').disabled = state.versions.length < 2;
    $('compare').textContent = latest ? '看上一版' : '回到最新版';
    $('compare').hidden = state.versions.length < 2;
    $('agent-place').append($('agent-label'),$('agent-notice'));
    $('model').hidden = true;
    $('edit-open').hidden = $('agent-place').hidden = !latest;
    const attempt = latest && state.last_agent;
    this.showAgentRun(attempt || version.agent,version);
    $('change').hidden = !!attempt && attempt.revision == null;
    $('change').textContent = $('change').hidden ? '' : version.summary;
    $('change').title = $('change').textContent;
    $('status').className = latest ? state.phase : '';
    $('status').textContent = latest ? state.message : '正在回看历史版本。请回到最新版再修改或确认。';
    $('status').hidden = !$('status').textContent;
    $('downloads').replaceChildren();
    $('downloads').hidden = !version.downloads.length;
    for (const file of version.downloads) {
      const url = new URL(file.url, location.origin);
      if (url.origin !== location.origin || url.pathname !== '/api/device-scene/dae-file') continue;
      const link = document.createElement('a');
      link.textContent = file.label;
      link.href = url.href;
      link.download = '';
      $('downloads').append(link);
    }
    this.showEdit(latest && !version.preview);
    this.dialog.classList.toggle('has-preview',version.preview);
    $('stage').hidden = !version.preview;
    if (this.flow?.display(version,latest,forcePreview)) return;
    const key = [state.id,revision,latest,version.confirmed].join('/');
    if (this.frame?.dataset.version !== key) {
      this.dialog.scrollTop=0;
      $('stage').replaceChildren();
      this.frame = null;
      if (version.preview) {
        const frame = document.createElement('iframe');
        frame.title = '第 ' + revision + ' 版运动演示';
        frame.src = '/api/device-scene/dae-page?' + new URLSearchParams({id:state.id, revision});
        frame.dataset.version = key;
        $('stage').append(frame);
        this.frame = frame;
      }
    }
  }

  showEdit(open) {
    const $ = this.$;
    $('edit').hidden = !open;
    $('edit-open').setAttribute('aria-expanded',String(open));
    if (!open) return;
    const nodes = this.version?.nodes || [];
    $('nodes').replaceChildren();
    if (this.version?.static && nodes.length && nodes.length <= 12) {
      $('nodes').append('插入零件名');
      for (const name of nodes) {
        const part = document.createElement('button');
        part.type = 'button';
        part.textContent = name;
        part.onclick = () => {
          const field = $('feedback');
          field.setRangeText(name,field.selectionStart,field.selectionEnd,'end');
          field.focus();
        };
        $('nodes').append(part);
      }
    }
    $('feedback').focus();
  }

  importFeedback(text) {
    try {
      const {feedback} = JSON.parse(text.trim());
      if (typeof feedback !== 'string' || !feedback.trim() || feedback.length > 12000) throw Error();
      this.$('feedback').value = feedback;
      this.$('note').textContent = '只带入了反馈文字。请核对零件和关节名称，将用于当前任务的最新版。';
      this.$('feedback').focus();
      this.alert('');
    } catch {
      this.alert('请使用包含 feedback 文本的离线反馈 JSON，或直接输入修改要求。');
    }
  }
}

globalThis.DaeAuthoring = DaeAuthoring;

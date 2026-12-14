'use strict';

// The parent owns credentials and every write. Only the current preview can
// propose feedback or a confirmation, always for its own immutable revision.
class DaeAuthoring {
  constructor(dialog, api, intake) {
    this.dialog = dialog;
    this.api = api;
    this.$ = name => dialog.querySelector('#ds-dae-' + name);
    this.generation = 0;
    const $ = this.$;
    // Keep the clock outside the live region. Only announce actual stage changes.
    this.elapsed = document.createElement('div');
    this.elapsed.id = 'ds-dae-elapsed';
    this.elapsed.hidden = true;
    $('status').after(this.elapsed);
    $('close').onclick = () => dialog.close();
    $('reset').onclick = () => this.setup();
    $('intake').onclick = () => {dialog.close(); intake();};
    $('path').oninput = () => this.hint();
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
    for (const example of ['static','arm','rail','st010']) $(example).onclick = () => this.begin({example});
    $('form').onsubmit = event => {
      event.preventDefault();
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
        const previous=this.state.id;
        this.setup(this.state.inputs || this.inputs, true);
        $('resume').hidden=false;
        $('resume').textContent='返回整机演示';
        $('recent').value=previous;
        $('recent').hidden=true;
        $('resume').onclick=()=>this.restore(previous);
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

  open({id, path, jointPath, request} = {}) {
    if (!this.dialog.open) this.dialog.showModal();
    this.$('agent').checked = false;
    this.setup({path, joint_path:jointPath, request});
    if (id) this.restore(id);
  }

  clear() {
    this.generation++;
    clearTimeout(this.timer);
    this.stopClock();
    this.state = this.version = this.frame = null;
    this.$('stage').replaceChildren();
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
    $('resume').onclick=()=>this.restore($('recent').value);
    this.clear();
    this.query('1');
    this.alert('');
    this.dialog.classList.remove('has-preview');
    for (const name of ['stage','reset','history','change','downloads','status','edit-open','edit']) $(name).hidden = true;
    $('setup').hidden = false;
    $('model').hidden = false;
    $('model').prepend($('agent-label'));
    $('feedback').value = '';
    $('note').textContent = '可以读取 motion-feedback.json';
    this.fill(inputs);
    this.example = supply ? inputs.example || '' : '';
    $('path').readOnly = !!this.example;
    if (this.example) $('path').value = this.name(inputs);
    this.hint();
    this.dialog.classList.toggle('is-supply',supply);
    $('joint-options').open = supply || !!inputs.joint_path;
    $('guidance').textContent = supply ?
      '可以补充关节表或安装说明。没有更多资料时，返回整机演示即可继续当前方案。补充后将新建任务。' :
      'STEP 按 Y 轴向上导入。使用装配索引时，请保留 index.json 和 dae_lib 的相对路径。';
    $('start').textContent = supply ? '补充资料并生成' : '生成运动预览';
    this.lock(false);
    const recent = this.recent();
    $('recent').replaceChildren(...recent.map(task => new Option(task.name, task.id)));
    $('recent').hidden = recent.length <= 1;
    $('recent').onchange = () => {$('resume').textContent = '继续所选任务';};
    $('resume').textContent = '继续上次任务';
    $('resume').hidden = !recent.length;
    if (supply) $('joints').focus();
  }

  fill(inputs) {
    this.inputs = inputs;
    this.$('path').value = inputs.path || '';
    this.$('request').value = inputs.request || '';
    this.$('joints').value = inputs.joint_path || '';
  }

  hint() {
    const step = this.example === 'arm' || /\.(step|stp)$/i.test(this.$('path').value.trim());
    this.$('joints-help').textContent = step ?
      'STEP 关节表需要对应零件编号、轴心（毫米）、轴向和角度范围。新增真实末端零件请改用包含该零件的装配体。' :
      '使用包含 joints 和可选 checks 的设备运动资料。已有运动学的 DAE 直接读取文件声明。';
    this.$('request').placeholder = step ? '例如，让 J3 反向演示 5 度。' :
      '例如，底座固定，转盘绕 Z 轴转动 30 度，指针跟随转盘。';
  }

  name(inputs) {
    return {st010:'ST010 · A 的完整工位', rail:'ST010 导轨练习', static:'静态转盘', arm:'机械臂1 · STEP（Y 向上）'}[inputs.example] ||
      inputs.path?.split(/[\\/]/).pop() || '运动学 DAE';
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

  lock(busy) {
    this.busy = busy;
    if (!busy) this.stopClock();
    for (const name of ['agent','start','reset','intake','resume','static','arm','rail','st010','versions','compare','edit-open','revise','joints-select','import'])
      this.$(name).disabled = busy;
    this.$('stage').inert = busy;
    this.dialog.classList.toggle('is-working', busy);
  }

  editable() {
    return !this.busy && this.version && this.revision === this.state.revision;
  }

  begin(inputs) {
    this.clear();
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
      $('status').hidden = false;
      $('status').textContent = '正在读取运动任务…';
      $('status').className = '';
    }
    try {
      if (data && action !== 'start') Object.assign(data, {id:this.state.id, revision:this.revision});
      const state = await this.api('/api/device-scene/dae-' + action, data);
      if (token !== this.generation) return;
      if (!this.state) {
        this.query(state.id);
        this.fill(state.inputs || this.inputs);
        this.recent({id:state.id, name:this.name(this.inputs) + ' · ' + state.id.slice(-6)});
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
      if (state.versions.length) {
        this.display(state.revision);
        if (state.phase === 'needs_input' && !this.version.static) this.showEdit(true);
        else if (state.phase !== 'needs_input') $('feedback').value = '';
      } else {
        $('setup').hidden = false;
        $('reset').hidden = false;
      }
    } catch (error) {
      if (token !== this.generation) return;
      this.lock(false);
      $('status').hidden = true;
      this.alert(error.message);
      $('reset').hidden = false;
      if (this.state) {
        const retry = document.createElement('button');
        retry.textContent = '刷新任务';
        retry.onclick = () => this.restore(this.state.id);
        $('alert').append(retry);
      }
    }
  }

  display(revision) {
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
    $('agent-place').append($('agent-label'));
    $('model').hidden = true;
    $('edit-open').hidden = $('agent-place').hidden = !latest;
    $('change').textContent = version.summary;
    $('change').title = version.summary;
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

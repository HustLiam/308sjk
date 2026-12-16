'use strict';

const DEVICE_MODEL_EXTENSION = /\.(step|stp|stl|dae|obj|iges|igs|3mf|gltf|glb|ply|fbx)$/i;
const DESIGN_CATEGORIES = {
  kinematics: 'mechanical', layout: 'mechanical', io: 'electrical', process: 'process', acceptance: 'reference'
};
const HANDOFF_LABELS = {
  step: 'STEP 预览', dae: 'DAE 装配', aml: 'AML 装配', joints: '关节参数', io: 'IO 映射', process: '工艺文本'
};
const DESIGN_REGISTER_URL = '/api/device-scene/design-intake';
const DESIGN_UPLOAD_URL = '/api/device-scene/design-intake-file';
const MiB = 1024 * 1024;
const MAX_DESIGN_FILES = 512;
const isAssemblyIndex = name => /(^|[\\/])index\.json$/i.test(name);

class DesignIntake {
  constructor(dialog, request, handoff) {
    this.dialog = dialog;
    this.request = request;
    this.handoff = handoff;
    this.motionOnly = dialog.id === 'ds-motion-intake';
    this.field = id => dialog.querySelector('#' + dialog.id + '-' + id);
    this.form = this.field('form');
    this.groups = [...this.form.querySelectorAll('[data-design-role]')];
    this.paths = this.form.querySelector('#ds-intake-geometry-paths');
    this.processText = this.form.querySelector('#ds-intake-process-text');
    this.uploads = new Map();
    for (const group of this.groups) {
      const files = new Map();
      this.uploads.set(group, files);
      const list = DesignIntake.element('ul');
      list.className = 'design-intake-files';
      list.hidden = true;
      group.querySelector('.design-intake-default').before(list);
      for (const input of group.querySelectorAll('[data-design-file]')) {
        input.onchange = () => {
          let skipped = 0;
          for (const file of input.files) {
            const name = file.webkitRelativePath || file.name;
            if (this.motionOnly) {
              const model = group.dataset.designRole === 'geometry';
              if (model ? !(/\.dae$/i.test(name) || isAssemblyIndex(name)) : !/\.json$/i.test(name)) {
                skipped++;
                continue;
              }
              if (!model) files.clear();
            }
            files.set(name, file);
          }
          input.value = '';
          this.renderSelectionFiles(list, files, input);
          this.selectionChanged();
          if (skipped) this.showError('已略过 ' + skipped + ' 份格式不匹配的文件。模型请选择静态 DAE 或装配目录，关节表请选择 JSON。');
        };
      }
    }
    this.form.onsubmit = event => {event.preventDefault(); void this.submit();};
    if (!this.motionOnly) this.paths.oninput = this.processText.oninput = () => this.selectionChanged();
    this.field('close').onclick = () => dialog.close();
    dialog.addEventListener('close', () => {
      this.restoreToken = null;
      if (this.motionOnly) return;
      const url = new URL(window.location.href);
      url.searchParams.delete('intake');
      url.searchParams.delete('intake_batch');
      if (url.href !== window.location.href) history.replaceState(null, '', url);
    });
    this.updateSelection();
  }

  static category(role, name) {
    if (role !== 'geometry') return DESIGN_CATEGORIES[role];
    if (/\.aml$/i.test(name)) return 'aml';
    return DEVICE_MODEL_EXTENSION.test(name) ? 'geometry' : 'reference';
  }

  static element(tag, text) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    return element;
  }

  static async uploadJoints(request, file) {
    if (!/\.json$/i.test(file.name) || !file.size || file.size > 256 * MiB) {
      throw Error('请提供非空的关节 JSON 文件，最大 256 MB。');
    }
    const item = {category:'mechanical', role:'kinematics', name:file.name, size:file.size};
    const batch = await request(DESIGN_REGISTER_URL, {items:[item], request:''});
    const query = new URLSearchParams({batch:batch.id, index:0});
    const result = await request(DESIGN_UPLOAD_URL + '?' + query, file, 'application/octet-stream');
    if (result.handoff?.joints?.length) throw Error('这份关节表用于 STEP 预览。请改用静态 DAE 的关节表，也可留空自动分析。');
    return result.items[0].path;
  }

  selectionChanged() {
    this.restoreToken = null;
    this.batch = null;
    this.field('result').hidden = true;
    this.showError();
    this.setBatchQuery('');
    this.updateSelection();
  }

  renderSelectionFiles(list, files, input) {
    const {element} = DesignIntake;
    list.replaceChildren();
    list.hidden = !files.size;
    for (const name of files.keys()) {
      const row = element('li');
      const filename = element('span', name);
      filename.title = name;
      const remove = element('button', '移除');
      remove.type = 'button';
      remove.setAttribute('aria-label', `移除 ${name}`);
      remove.onclick = () => {
        files.delete(name);
        this.renderSelectionFiles(list, files, input);
        this.selectionChanged();
        (list.querySelector('button') || input).focus();
      };
      row.append(filename, remove);
      list.append(row);
    }
  }

  selectedPaths() {
    return [...new Set(this.paths.value.split(/\r?\n/).map(path => path.trim()).filter(Boolean))];
  }

  selection() {
    const entries = [];
    const request = this.motionOnly ? '' : this.processText.value.trim();
    const paths = this.motionOnly ? [] : this.selectedPaths();
    for (const group of this.groups) {
      const role = group.dataset.designRole;
      const before = entries.length;
      if (role === 'geometry') {
        for (const path of paths) entries.push({category: DesignIntake.category(role, path), role, path});
      }
      for (const [name, file] of this.uploads.get(group)) {
        entries.push({category: DesignIntake.category(role, name), role, name, size: file.size, file});
      }
      const count = entries.length - before;
      const hasText = role === 'process' && !!request;
      group.dataset.selected = String(count > 0 || hasText);
      const empty = this.motionOnly && role === 'geometry' ? '必填' : '选填';
      group.querySelector('[data-design-status]').textContent = [count ? `${count} 项` : '', hasText ? '已填文字' : ''].filter(Boolean).join(' · ') || empty;
    }
    return {entries, request};
  }

  updateSelection() {
    const {entries, request} = this.selection();
    const button = this.field('submit');
    const missing = this.motionOnly ? !entries.some(item=>item.role==='geometry') : !entries.length && !request;
    button.disabled = !!this.busy || missing || this.batch?.status === 'saved';
    button.textContent = this.busy ? '正在检查与上传' : this.batch?.status === 'saved' ? '资料已登记' : '检查并登记资料';
    const selected = (entries.length ? `${entries.length} 项文件` : '') + (request ? `${entries.length ? ' · ' : ''}已填工艺文字` : '');
    this.field('selection').textContent = this.batch?.status === 'saved'
      ? `本批已登记 ${this.batch.items.length} 项文件${this.batch.request ? '和工艺文字' : ''}`
      : selected || (this.motionOnly ? '请选择静态 DAE 或装配目录' : '选择任一类文件或填写工艺需求');
  }

  async open(batchId) {
    if (!this.dialog.open) this.dialog.showModal();
    if (this.batch?.status === 'saved') this.renderBatch(this.batch);
    if (!batchId || batchId === this.batch?.id) return;
    const token = this.restoreToken = Symbol('intake batch');
    try {
      const batch = await this.request(`${DESIGN_REGISTER_URL}?${new URLSearchParams({batch: batchId})}`);
      if (token !== this.restoreToken) return;
      this.batch = batch;
      this.renderBatch(batch);
      this.updateSelection();
      if (this.dialog.open) this.field('result-title').focus();
    } catch (error) {
      if (token === this.restoreToken) this.showError(error.message);
    }
  }

  setBatchQuery(batchId) {
    if (this.motionOnly) return;
    const url = new URL(window.location.href);
    if (batchId) url.searchParams.set('intake_batch', batchId);
    else url.searchParams.delete('intake_batch');
    if (batchId) url.searchParams.set('intake', '1');
    if (url.href !== window.location.href) history.replaceState(null, '', url);
  }

  showError(message = '') {
    const host = this.field('error');
    host.hidden = !message;
    host.textContent = message;
  }

  async submit() {
    if (this.busy) return;
    const {entries, request} = this.selection();
    if (this.motionOnly && !entries.some(item=>item.role==='geometry')) return;
    if (!entries.length && !request) return;
    this.busy = this.field('fields').disabled = true;
    this.showError();
    this.updateSelection();
    try {
      if (entries.some(entry => entry.file && entry.size > 256 * MiB)) {
        throw Error('请检查所选文件。浏览器上传的单个文件最多 256 MiB。');
      }
      if (entries.length > MAX_DESIGN_FILES || entries.reduce((total, entry) => total + (entry.size || 0), 0) > 1024 * MiB) {
        throw Error(`每批最多登记 ${MAX_DESIGN_FILES} 个文件，浏览器上传总量不超过 1 GiB。`);
      }
      const items = entries.map(({file, ...record}) => record);
      if (!this.batch || this.submittedEntries !== JSON.stringify(items)) {
        this.submittedEntries = JSON.stringify(items);
        this.batch = await this.request(DESIGN_REGISTER_URL, {items, request});
        if (this.dialog.open) this.setBatchQuery(this.batch.id);
      } else if (this.batch.status !== 'saved') {
        const batch = this.batch.id;
        this.batch = await this.request(`${DESIGN_REGISTER_URL}?${new URLSearchParams({batch})}`);
      }
      this.renderBatch(this.batch);
      for (const item of this.batch.items.filter(item => item.state === 'pending')) {
        const file = entries[item.index]?.file;
        if (!file) throw Error('当前批次还有未上传文件，请重新选择相应资料。');
        const query = new URLSearchParams({batch: this.batch.id, index: item.index});
        this.batch = await this.request(`${DESIGN_UPLOAD_URL}?${query}`, file, 'application/octet-stream');
        this.renderBatch(this.batch);
      }
      if (this.dialog.open) this.field('result-title').focus();
    } catch (error) {
      this.showError(error.message);
    } finally {
      this.busy = this.field('fields').disabled = false;
      this.updateSelection();
    }
  }

  coverageText(role, rows, batch) {
    const handoff = batch.handoff || {};
    const models = ['step', 'dae', 'aml'].some(key => handoff[key]?.length);
    const sourceDae = handoff.dae?.length || handoff.aml?.length;
    const mesh = rows.some(item => item.format === 'geometry_reference');
    const stl = rows.some(item => /\.stl$/i.test(item.name));
    const count = rows.length;
    const statements = {
      geometry: models
        ? '已有可带入的模型。按 STEP、DAE 或 AML 入口继续，并核对附件引用是否齐全。'
        : mesh ? `已登记${stl ? ' STL' : '网格'}几何参考。使用前需确认单位、坐标系及分件关系。`
          : `${count ? '已登记关联资料。' : ''}缺少可带入的设备模型。后续可依据图纸和已有资料提出几何草案。`,
      kinematics: sourceDae && !handoff.aml?.length
        ? '分件静态 DAE 可用“运动学 DAE”补全关节和随动关系。已有运动学的 DAE 请走 DAE 装配。'
        : handoff.joints?.length
        ? '可读取结构化关节资料。DAE 审查时通过动画验证运动关系。'
        : `${count ? '现有资料仅供参考，关节字段仍待提取。' : '缺少独立关节资料。'}${sourceDae
          ? '优先回读 DAE 或 AML 声明。' : '可从 CAD 表面提取轴线候选，单有 STL 时需结合分件和外部依据。'}DAE 审查需核对轴线、父子连杆、随动件、零位及限位。`,
      layout: count ? '安装资料已登记为参考。装配时核对坐标系、设备位姿和安装关系。'
        : '缺少布局资料。可沿用源装配，或据设备与工艺要求提出布局草案。',
      io: handoff.io?.length
        ? '可读取结构化 IO。AML 审查时核对名称、地址、方向、单位和与实际关节的映射。'
        : `${count ? 'IO 附件已登记为参考，信号条目待提取。' : '缺少独立 IO 表。'}后续优先回读 AML，或据已确认的关节分配隔离测试 IO。`,
      process: batch.request || handoff.process?.length ? '已取得工艺文字，可带入后续工艺审查。'
        : count ? '工艺文件已登记为参考。执行前需提取并确认目标、参与设备和动作顺序。'
          : '缺少工艺需求。可先准备装配，执行前确认本次动作。',
      acceptance: count ? '验收文件已登记为参考。测试前需确认阈值、工况和通过条件。'
        : '缺少验收要求。可据工艺目标提出检查草案，实际执行后留验收证据。'
    };
    return statements[role];
  }

  renderBatch(batch) {
    const {element} = DesignIntake;
    const items = batch.items || [];
    const saved = items.filter(item => item.state === 'saved').length;
    const ready = batch.status === 'saved';
    this.field('result').hidden = false;
    this.field('receipt').textContent = ready
      ? `已登记 ${saved} 项文件${batch.request ? '和工艺文字' : ''}。批次 ${batch.id}`
      : `已保存 ${saved} / ${items.length} 项文件。`;
    const handoffHost = this.field('handoff');
    handoffHost.replaceChildren();
    if (this.motionOnly) {
      if (ready) this.renderHandoff(batch, handoffHost);
      return;
    }
    const coverage = this.field('coverage');
    const details = this.field('file-details');
    const list = this.field('file-records');
    coverage.replaceChildren();
    details.hidden = true;
    list.replaceChildren();
    if (!ready) return;
    const handoff = batch.handoff || {};
    const byIndex = new Map();
    for (const [type, label] of Object.entries(HANDOFF_LABELS)) {
      for (const item of handoff[type] || []) {
        byIndex.set(item.index, type === 'dae' ? '随批保留 · 可选作 DAE 设备入口' : `可带入 · ${label}`);
      }
    }
    const add = (title, message) => {
      const row = element('li');
      row.append(element('strong', title), element('span', message));
      coverage.append(row);
    };
    for (const group of this.groups) {
      const role = group.dataset.designRole;
      const rows = items.filter(item => item.role === role);
      add(group.querySelector('h3').textContent, this.coverageText(role, rows, batch));
    }
    details.hidden = !items.length;
    for (const item of items) {
      const direct = byIndex.get(item.index);
      const result = element('li');
      const message = isAssemblyIndex(item.name) ? '可带入 · 运动学 DAE 装配索引' :
        [direct || '随批登记 · 供后续阶段参考', item.note].filter(Boolean).join('。');
      result.append(element('strong', item.name), element('span', message));
      list.append(result);
    }
    this.renderHandoff(batch, handoffHost);
  }

  renderHandoff(batch, host) {
    const {element} = DesignIntake;
    const handoff = batch.handoff || {};
    const options = [];
    const candidates = handoff.dae || [];
    const indexes = (handoff.references || []).filter(item =>
      isAssemblyIndex(item.name) && batch.items[item.index]?.role === 'geometry' && batch.items[item.index].size);
    if (this.motionOnly) {
      if (handoff.joints?.length) {
        host.append(element('p','这份关节表用于 STEP 预览。请移除或改用静态 DAE 的关节表。'));
        return;
      }
      const sources = [...indexes, ...candidates];
      if (!sources.length) {
        host.append(element('p', '缺少静态 DAE 或 A 的 index.json。请检查入口文件是否为空。'));
        return;
      }
      const select = element('select');
      select.setAttribute('aria-label','选择静态模型入口');
      sources.forEach((item,i) => select.add(new Option(item.name,String(i))));
      const use = element('button','带入运动学 DAE');
      use.type = 'button';
      use.onclick = () => this.handoff({type:'motion',items:[sources[Number(select.value)]]},batch);
      host.append(select,use,element('p','选择一份入口文件，其余 DAE 将作为关联资源保留。'));
      return;
    }
    for (const item of batch.items || []) {
      if (item.role==='geometry' && item.path && /\.ste?p$/i.test(item.name)) {
        options.push({type:'assembly',label:'整站 STEP → DAE 包 → AML · ' + item.name,items:[item]});
      }
    }
    for (const type of ['aml', 'step']) {
      for (const item of handoff[type] || []) options.push({type, label: `${HANDOFF_LABELS[type]} · ${item.name}`, items: [item]});
    }
    for (const item of indexes) options.push({type: 'motion', label: '运动学 DAE · A 的装配索引 · ' + item.name, items: [item]});
    if (candidates.length === 1) options.push({type: 'motion', label: '运动学 DAE · 静态模型 · ' + candidates[0].name, items: candidates});
    if (candidates.length) options.push({type: 'dae', label: `${HANDOFF_LABELS.dae} · 选择设备入口`});
    if (!options.length) return;
    const select = element('select');
    select.setAttribute('aria-label', '选择要带入的装配入口');
    options.forEach(({label}, i) => select.add(new Option(label, String(i))));
    const button = element('button', '带入所选入口');
    button.type = 'button';
    const selected = new Set();
    const entryCount = element('p');
    entryCount.setAttribute('aria-live', 'polite');
    const refresh = () => {
      const isDae = options[Number(select.value)].type === 'dae';
      choices.hidden = !isDae;
      button.disabled = isDae && !selected.size;
      button.textContent = options[Number(select.value)].type === 'motion' ? '进入运动学 DAE' : '带入所选入口';
      single.hidden = !isDae || selected.size !== 1 || candidates.length === 1;
      entryCount.textContent = `已选 ${selected.size} 个入口，共 ${candidates.length} 份 DAE`;
    };
    const choices = element('fieldset');
    choices.className = 'design-intake-dae-choices';
    const single = element('button', '用所选静态模型生成运动学 DAE');
    single.type = 'button';
    single.onclick = () => {
      if (selected.size === 1) this.handoff({type: 'motion', items: candidates.filter(item => selected.has(item.index))}, batch);
    };
    host.append(select, button, single);
    if (candidates.length) {
      choices.append(element('legend', 'DAE 设备入口'), element('p', '每台设备勾选一份入口 DAE。其余文件保留在资源目录中供引用。'));
      this.renderDaeChoices(choices, candidates, batch.items || [], selected, refresh);
      choices.append(entryCount);
      host.append(choices);
    }
    select.onchange = refresh;
    button.onclick = () => {
      const choice = options[Number(select.value)];
      const items = choice.type === 'dae' ? candidates.filter(item => selected.has(item.index)) : choice.items;
      if (items.length) this.handoff({...choice, items}, batch);
    };
    refresh();
  }

  renderDaeChoices(host, candidates, items, selected, refresh) {
    const {element} = DesignIntake;
    const records = new Map(items.map(item => [item.index, item]));
    const list = element('div');
    list.className = 'design-intake-dae-files';
    const displayOrder = [...candidates].sort((a, b) => a.name.split('/').length - b.name.split('/').length);
    const names = new Map();
    for (const item of displayOrder) {
      const row = element('label');
      const checkbox = element('input');
      checkbox.type = 'checkbox';
      checkbox.checked = candidates.length === 1 || records.get(item.index)?.source === 'path' || !item.name.includes('/');
      if (checkbox.checked) selected.add(item.index);
      checkbox.onchange = () => {
        if (checkbox.checked) selected.add(item.index);
        else selected.delete(item.index);
        refresh();
      };
      row.append(checkbox, element('span', item.name));
      names.set(row, item.name.toLowerCase());
      list.append(row);
    }
    if (candidates.length > 8) {
      const filter = element('input');
      filter.type = 'search';
      filter.placeholder = '按文件名或目录查找';
      filter.setAttribute('aria-label', '查找 DAE 入口');
      filter.oninput = () => {
        const query = filter.value.trim().toLowerCase();
        for (const [row, name] of names) row.hidden = !name.includes(query);
      };
      host.append(filter);
    }
    host.append(list);
  }
}

globalThis.DesignIntake = DesignIntake;

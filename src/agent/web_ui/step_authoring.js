'use strict';

class StepAuthoringPanel {
  constructor(host, post, focusParts, onRun) {
    this.host = host;
    this.post = post;
    this.focusParts = focusParts;
    this.onRun = onRun;
    this.key = '';
  }

  static node(tag, text) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  }

  static field(label, input) {
    const field = StepAuthoringPanel.node('label', label);
    field.append(input);
    return field;
  }

  static button(label, onclick, primary = false) {
    const button = StepAuthoringPanel.node('button', label);
    button.type = 'button';
    if (primary) button.className = 'primary';
    button.onclick = onclick;
    return button;
  }

  setBusy(busy) {
    if (this.fields) this.fields.disabled = busy;
  }

  static motionGroups(joints, parts) {
    const childrenByParent = new Map();
    const moving = new Set();
    for (const joint of joints) {
      if (parts.has(joint.parent)) {
        if (!childrenByParent.has(joint.parent)) childrenByParent.set(joint.parent, []);
        childrenByParent.get(joint.parent).push(joint);
      }
      for (const id of [joint.child, ...joint.followers]) if (parts.has(id)) moving.add(id);
    }
    const base = [...childrenByParent.keys()].filter(id => !moving.has(id));
    const staticParts = [...parts.keys()].filter(id => !moving.has(id) && !childrenByParent.has(id));
    const axes = joints.map(joint => {
      const parent = parts.has(joint.parent) ? [joint.parent] : [];
      const child = parts.has(joint.child) && joint.child !== joint.parent ? [joint.child] : [];
      const assigned = new Set([...parent, ...child]);
      const additionalParts = ids => ids.filter(id => {
        if (!parts.has(id) || assigned.has(id)) return false;
        assigned.add(id);
        return true;
      });
      const direct = additionalParts(joint.followers);
      const downstream = [];
      const queue = child.flatMap(id => childrenByParent.get(id) || []);
      const visited = new Set([joint]);
      for (const link of queue) {
        if (visited.has(link)) continue;
        visited.add(link);
        downstream.push(...additionalParts([link.child, ...link.followers]));
        queue.push(...(childrenByParent.get(link.child) || []));
      }
      return {parent, child, direct, downstream};
    });
    return {axes, base, staticParts};
  }

  render(record) {
    const setup = record?.step_setup;
    if (this.task !== record?.id) {
      this.task = record?.id;
      this.motionRequest = record?.request || '';
      this.autoRun = false;
    }
    this.host.hidden = !setup;
    if (!setup) {
      this.key = '';
      this.fields = null;
      return;
    }
    const key = JSON.stringify([record.id, setup.stage, setup.draft, setup.io_sha256, setup.feedback?.id, setup.followers_evidence]);
    if (this.key === key) return;
    this.key = key;
    this.host.replaceChildren();
    const node = StepAuthoringPanel.node;
    const title = setup.stage === 'dae' ? 'DAE 初态与可动关节' : 'AML 和 IO 确认';
    this.host.append(node('h3', title));
    if (setup.stage === 'assembled') {
      this.host.append(node('p', '已生成带 IO 的标准 AML。可下载源包或查看 OPC UA 运动结果。'));
      this.fields = null;
      return;
    }
    if (!setup.facts || !setup.draft) {
      this.host.append(node('p', 'STEP 零件预览正在准备。'));
      this.fields = null;
      return;
    }
    this.fields = node('fieldset');
    this.fields.className = 'step-fields';
    this.host.append(this.fields);
    for (const note of setup.intake_notes || []) this.fields.append(node('p', note));
    this.message = node('p');
    this.message.className = 'device-help';
    this.message.setAttribute('role', 'status');
    if (setup.stage === 'dae') this.renderDae(setup);
    else this.renderIo(setup);
    this.fields.append(this.message);
  }

  renderDae(setup) {
    const {node, button, field} = StepAuthoringPanel;
    const facts = setup.facts;
    const parts = new Map(facts.parts.map(part => [part.id, part.name]));
    const detail = facts.kinematics_detected ? '发现运动学实体，请核对并录入参与首版预览的轴。' :
      '已保留 CAD 装配姿态。请确认可动关节的限位和初始角。';
    this.fields.append(node('p', `${parts.size} 个零件 · 原模型 ${facts.source_up} · 当前工位 Z 向上`), node('p', detail));
    const partNames = ids => ids.map(id => `${parts.get(id) || id} · ${id}`).join('、');
    const evidence = setup.followers_evidence;
    if (evidence?.source) {
      const label = evidence.source.label || evidence.source.id;
      if (label) this.fields.append(node('p', `随动关系资料 · ${label}`));
    }
    const evidenceNotes = [...(evidence?.questions || [])];
    for (const [name, change] of Object.entries(evidence?.corrected_children || {})) {
      evidenceNotes.push(`${name} 的子连杆已按安装资料从 ${partNames([change.before])} 更新为 ${partNames([change.after])}。`);
    }
    if (evidenceNotes.length) {
      const notes = node('ul');
      notes.className = 'step-follower-questions';
      for (const text of evidenceNotes) notes.append(node('li', text));
      this.fields.append(notes);
    }
    const partGroup = (label, ids) => {
      const group = node('div');
      group.append(node('dt', label), node('dd', ids.length ? partNames(ids) : '无'));
      return group;
    };
    const locate = (ids, jointPart) => {
      const count = this.focusParts(ids, jointPart ? {reveal: true, jointPart} : {reveal: true});
      if (Number.isInteger(count)) {
        this.message.textContent = count === ids.length ? `已在预览中高亮 ${count} 个零件。` :
          `预览已定位 ${count} / ${ids.length} 个零件。可更新 DAE 预览后再试。`;
      }
    };
    const draftState = node('p');
    draftState.className = 'step-draft-status device-help';
    draftState.setAttribute('role', 'status');
    const staticGroup = node('details');
    staticGroup.className = 'step-static-parts';
    const staticTitle = node('summary');
    const staticHint = node('p');
    const staticList = node('dl');
    let stationary = [];
    const locateStatic = button('定位静态零件', () => locate(stationary));
    staticGroup.append(staticTitle, staticHint, staticList, locateStatic);
    this.fields.append(draftState, staticGroup);
    const actions = node('div');
    actions.className = 'device-actions';
    const candidates = node('select');
    candidates.setAttribute('aria-label', '同轴圆柱面候选');
    candidates.append(new Option('选择圆柱面轴线候选', ''));
    for (const [index, axis] of facts.axis_candidates.entries()) {
      candidates.append(new Option(`${parts.get(axis.parent)} ↔ ${parts.get(axis.child)} · R${axis.radius_mm} mm`, String(index)));
    }
    const axisChoice = () => candidates.value === '' ? null : facts.axis_candidates[Number(candidates.value)];
    candidates.onchange = () => {
      const axis = axisChoice();
      if (axis) this.focusParts([axis.parent, axis.child]);
    };
    const editor = node('div');
    editor.className = 'step-joint-list';
    const rows = [];
    const addRow = joint => {
      const inputs = {};
      const box = node('fieldset');
      box.className = 'step-joint';
      const legend = node('legend', joint.name || '转动关节');
      const grid = node('div');
      grid.className = 'step-joint-grid';
      const impact = node('div');
      impact.className = 'step-motion-impact';
      const summary = node('strong');
      const groups = node('dl');
      let related = [];
      let jointPart;
      const locateRelated = button('定位相关零件', () => locate(related, jointPart));
      locateRelated.setAttribute('aria-label', '定位相关零件 · ' + (joint.name || '转动关节'));
      const heading = node('div');
      heading.className = 'step-motion-impact-head';
      heading.append(summary, locateRelated);
      impact.append(heading, groups);
      box.append(legend, impact, grid);
      const addInput = (label, key, type = 'text') => {
        const input = node('input');
        input.type = type;
        if (type === 'number') input.step = 'any';
        const value = joint[key];
        input.value = Array.isArray(value) ? value.join(', ') : value ?? '';
        input.onchange = refreshMotionGroups;
        inputs[key] = input;
        grid.append(field(label, input));
      };
      const addParts = (label, key, multiple = false) => {
        const select = node('select');
        select.multiple = multiple;
        if (!multiple) select.append(new Option('请选择', ''));
        else select.size = 3;
        for (const [id, name] of parts) select.append(new Option(`${name} · ${id}`, id));
        if (multiple) {
          for (const option of select.options) option.selected = (joint.followers || []).includes(option.value);
        } else select.value = joint[key] || '';
        select.onchange = refreshMotionGroups;
        inputs[key] = select;
        grid.append(field(label, select));
      };
      addInput('关节名', 'name');
      addParts('父连杆', 'parent');
      addParts('子连杆', 'child');
      addInput('轴心 XYZ（mm）', 'origin_mm');
      addInput('轴向 XYZ', 'axis');
      addInput('下限（°）', 'lower_deg', 'number');
      addInput('上限（°）', 'upper_deg', 'number');
      addInput('STEP 姿态角（°）', 'reference_deg', 'number');
      addInput('初始角（°）', 'initial_deg', 'number');
      addParts('与子连杆固定随动的零件', 'followers', true);
      const row = {
        read() {
          const vector = key => inputs[key].value.trim().split(/[\s,，]+/).filter(Boolean).map(Number);
          return {name: inputs.name.value.trim(), parent: inputs.parent.value, child: inputs.child.value,
                  followers: Array.from(inputs.followers.selectedOptions, option => option.value),
                  origin_mm: vector('origin_mm'), axis: vector('axis'),
                  lower_deg: inputs.lower_deg.valueAsNumber, upper_deg: inputs.upper_deg.valueAsNumber,
                  initial_deg: inputs.initial_deg.valueAsNumber, reference_deg: inputs.reference_deg.valueAsNumber};
        },
        show(effect, name, edited) {
          const moved = [...effect.child, ...effect.direct, ...effect.downstream];
          related = [...effect.parent, ...moved];
          jointPart = effect.child[0];
          legend.textContent = name || '转动关节';
          locateRelated.setAttribute('aria-label', `定位相关零件 · ${legend.textContent}`);
          locateRelated.disabled = !related.length;
          summary.textContent = `转动此轴时带动 ${moved.length} 个零件`;
          const assigned = evidence?.added_by_joint?.[name] || [];
          const sourceAdded = edited ? 0 : effect.direct.filter(id => assigned.includes(id)).length;
          const directLabel = `本轴固定随动${sourceAdded ? ` · ${sourceAdded} 项来自随动资料` : ''}`;
          groups.replaceChildren(partGroup('父连杆（定位参考）', effect.parent), partGroup('本轴子连杆', effect.child),
            partGroup(directLabel, effect.direct), partGroup('下游连杆及随动件', effect.downstream));
        },
      };
      const tools = node('div');
      tools.className = 'device-actions';
      tools.append(button('移除此关节', () => {
        rows.splice(rows.indexOf(row), 1);
        box.remove();
        refreshMotionGroups();
      }));
      box.append(tools);
      editor.append(box);
      rows.push(row);
    };
    for (const joint of setup.joints || []) addRow(joint);
    const confirmedValues = JSON.stringify(rows.map(row => row.read()));
    function refreshMotionGroups() {
      const draft = rows.map(row => row.read());
      const edited = JSON.stringify(draft) !== confirmedValues;
      const {axes, base, staticParts} = StepAuthoringPanel.motionGroups(draft, parts);
      draftState.textContent = edited ? '关节设置已修改。下方显示当前草案，请更新 DAE 预览后检查实际运动。' :
        '点击「定位相关零件」打开三维关节预览。勾选要核对的轴，输入目标角后执行。';
      draftState.classList.toggle('is-edited', edited);
      stationary = [...base, ...staticParts];
      staticTitle.textContent = `静态分组 · ${stationary.length} 个零件${staticParts.length ? `（${staticParts.length} 个未分配）` : ''}`;
      const verified = !edited && ['completed', 'matched'].includes(evidence?.status);
      staticHint.textContent = verified ? '已按同源装配资料核对。' :
        '未挂接的零件在预览中保持静止，实际安装归属仍需核对。';
      staticList.replaceChildren(partGroup('基座', base), partGroup('未挂接到可动关节', staticParts));
      locateStatic.disabled = !stationary.length;
      rows.forEach((row, index) => row.show(axes[index], draft[index].name, edited));
    }
    refreshMotionGroups();
    this.setDraft = joints => {
      editor.replaceChildren();
      rows.length = 0;
      for (const joint of joints) addRow(joint);
      refreshMotionGroups();
    };
    const nextJoint = () => {
      const names = new Set(rows.map(row => row.read().name));
      let index = 1;
      while (names.has('J'+index)) index++;
      return {name: 'J'+index, reference_deg: 0, initial_deg: 0};
    };
    if (facts.axis_candidates.length) {
      actions.append(candidates, button('添加候选轴', () => {
        const selection = axisChoice();
        if (!selection) return;
        const {radius_mm, ...axis} = selection;
        addRow({...nextJoint(), ...axis});
        refreshMotionGroups();
        this.focusParts([axis.parent, axis.child]);
      }));
    }
    actions.append(button('手动添加关节', () => {
      addRow(nextJoint());
      refreshMotionGroups();
    }));
    const upload = node('input');
    upload.type = 'file';
    upload.accept = '.json,application/json';
    upload.onchange = async () => {
      try {
        const file = upload.files[0];
        if (!file || file.size > 512*1024) return;
        const input = JSON.parse(await file.text());
        if (!Array.isArray(input.joints) || input.joints.some(row => !row || typeof row !== 'object')) {
          throw new Error('关节资料须提供 joints 对象数组。');
        }
        this.setDraft(input.joints);
        this.message.textContent = '关节资料已填入草案，请生成预览后确认。';
      } catch (error) {
        this.message.textContent = error.message;
      }
    };
    const preview = button('更新 DAE 预览', () => this.post('preview-step-joints', {
      joints: rows.map(row => row.read())
    }));
    const confirm = button('确认当前 DAE', () => {
      const current = rows.map(row => row.read());
      if (JSON.stringify(current) !== confirmedValues) {
        this.message.textContent = '关节字段已修改，请更新 DAE 预览后再确认。';
        return;
      }
      this.post('confirm-step-dae', {confirmed: true, draft: setup.draft});
    }, true);
    confirm.disabled = !setup.joints?.length;
    const tools = node('div');
    tools.className = 'device-actions';
    tools.append(preview, confirm);
    const feedback = node('textarea');
    feedback.rows = 2;
    feedback.maxLength = 12000;
    feedback.placeholder = '例如把 J1 的初始角调到 5°，保持限位。';
    const review = node('details');
    review.append(node('summary', '给 Agent 反馈'), field('针对当前预览的修改意见', feedback),
      button('整理反馈', () => this.post('review-step-feedback', {request: feedback.value.trim()})));
    if (setup.feedback) {
      review.open = true;
      const result = setup.feedback;
      for (const question of result.questions) review.append(node('p', question));
      if (result.joints.length) {
        const brief = result.joints.map(joint => `${joint.name} · 初始 ${joint.initial_deg}° · ${joint.lower_deg}° 至 ${joint.upper_deg}°`);
        review.append(node('p', brief.join('、')), button('采用反馈草案', () => {
          this.setDraft(result.joints);
          this.message.textContent = '已填入反馈草案，请更新 DAE 预览后确认。';
        }));
      }
    }
    this.fields.append(actions, field('导入关节资料 JSON（可选）', upload), editor, tools, review);
  }

  renderIo(setup) {
    const {node, button, field} = StepAuthoringPanel;
    const signals = setup.io.mapping.io_list;
    const mode = {manual: '人工地址表', simulation: '隔离测试地址', pending: '导入的 IO 待核对'}[setup.io.mode];
    this.fields.append(node('p', `1 台设备 · ${setup.joints.length} 个关节 · ${signals.length} 个 IO · ${mode}`));
    if (setup.io.question) this.fields.append(node('p', setup.io.question + ' 可选择修订后的 IO 表，或使用隔离测试 IO。'));
    const details = node('details');
    details.append(node('summary', '核对 IO 明细'));
    const table = node('table');
    const header = table.createTHead().insertRow();
    for (const label of ['信号', '类型', '地址', 'PLC 方向', '用途或关节']) {
      header.append(node('th', label));
    }
    const roles = {target: '位置给定', actual: '位置反馈', enable: '使能', feedback_sequence: '反馈序号'};
    const body = table.createTBody();
    for (const point of signals) {
      const row = body.insertRow();
      const purpose = [roles[point.role], point.source_id?.replace(/^joint_/, '')].filter(Boolean).join(' · ');
      for (const value of [point.name, point.type, point.address, point.dir === 'output' ? '输出' : '输入', purpose]) {
        row.insertCell().textContent = value;
      }
    }
    const scroll = node('div');
    scroll.className = 'device-aml-io-table';
    scroll.append(table);
    details.append(scroll);
    const upload = node('input');
    upload.type = 'file';
    upload.accept = '.json,application/json';
    const motion = node('textarea');
    motion.rows = 3;
    motion.maxLength = 12000;
    motion.value = this.motionRequest;
    motion.oninput = () => {this.motionRequest = motion.value;};
    const auto = node('input');
    auto.type = 'checkbox';
    auto.checked = this.autoRun;
    auto.onchange = () => {this.autoRun = auto.checked;};
    const confirm = button('确认并生成标准 AML', () => this.post('assemble-step-aml', {
      confirmed: true, io_sha256: setup.io_sha256, request: motion.value.trim(), run_motion: auto.checked
    }, result => {if (auto.checked) this.onRun(result.id);}), true);
    confirm.disabled = setup.io.mode === 'pending';
    upload.onchange = () => {confirm.disabled = !!upload.files.length || setup.io.mode === 'pending';};
    const tools = node('div');
    tools.className = 'device-actions';
    tools.append(button('检查人工 IO', async () => {
      const file = upload.files[0];
      if (!file || !file.size || file.size > 512*1024) {
        this.message.textContent = '请选择非空且不超过 512 KiB 的 IO JSON。';
        return;
      }
      if (await this.post('check-step-io', {io: {name: file.name, text: await file.text()}})) {
        upload.value = '';
        confirm.disabled = false;
      }
    }), button('使用测试 IO', async () => {
      if (await this.post('check-step-io')) {
        upload.value = '';
        confirm.disabled = false;
      }
    }));
    this.fields.append(details, field('人工 IO 表（可选，关节可按 joint 名称匹配）', upload), tools,
      field('运动要求', motion), field('装配后通过专用 OpenPLC 验收', auto),
      button('返回 DAE 修订', () => this.post('revise-step-dae')), confirm);
  }
}

globalThis.StepAuthoringPanel = StepAuthoringPanel;

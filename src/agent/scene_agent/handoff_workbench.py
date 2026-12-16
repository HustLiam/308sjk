"""Workbench B: snapshot static DAE once, version the proposed motion, confirm a specific replay."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time
import uuid
import zipfile

from . import assembly_flow
from .assembly_handoff import build_handoff
from .common import confined, publish_new, read_json, write_json
from .handoff_motion import joints_of, load_devices, require
from .handoff_preview import _project, build_motion_preview, reviewable
from .handoff_review import apply_decisions, motion_variants, prepare_review
from .handoff_review_page import workbench_page, write_review_page
from .web import IDENT, SceneWebError


def _tracked_client(workbench, record):
    """Record only real calls and short response identifiers. Never store prompts or credentials."""
    from .dae_part_roles import ROLE_PROMPT
    from .dae_motion_agent import _PLAN, _REVIEW
    from .dae_lock_request import LOCK_PROMPT
    phases = {ROLE_PROMPT:'零件分组', _PLAN:'运动规划', LOCK_PROMPT:'锁定判断', _REVIEW:'随动复核'}
    client = workbench._review_client()

    class Client:
        def chat_completions(self, payload):
            trace = record['last_agent']
            trace['model'] = payload['model']
            stage = dict(stage=phases.get(payload['messages'][0]['content'], '反馈调整'), ok=False)
            trace['stages'].append(stage)
            response = client.chat_completions(payload)
            if isinstance(response, dict):
                if isinstance(response.get('id'),str) and re.fullmatch(r'[A-Za-z0-9_-]{6,128}', response['id']):
                    stage['response_id'] = response['id']
                stage['ok'] = bool(response.get('choices'))
            return response
    return Client()


def _finish_trace(record, previous):
    trace = record['last_agent']
    published = record['revision'] > previous
    if published:
        trace['revision'] = record['revision']
    local = trace.pop('_local_result', False)
    if trace['stages']:
        trace['applied'] = (published and not local and record['phase'] == 'pending'
                            and trace['stages'][-1]['ok'])
        trace['status'] = 'completed' if trace['applied'] else 'failed'
    if published:
        record['versions'][-1]['agent'] = deepcopy(trace)


def _folder(workbench, ident):
    if not isinstance(ident, str) or not IDENT.fullmatch(ident):
        raise SceneWebError('运动学 DAE 任务不存在。', 404)
    return confined(workbench.root, 'dae-authoring/' + ident)


def _record(workbench, ident):
    folder = _folder(workbench, ident)
    if not (folder / 'state.json').is_file():
        raise SceneWebError('运动学 DAE 任务不存在。', 404)
    record = read_json(folder / 'state.json')
    if record['phase'] == 'busy' and ident not in getattr(workbench, 'dae_jobs', set()):
        record.pop('last_agent', None)
        record.update(phase='failed', message='上次生成被中断，已保留完成的版本。')
        write_json(folder / 'state.json', record)
    return folder, record


def _public(record):
    result = deepcopy(record)
    started = result.pop('started', None)
    if started is not None and result['phase'] == 'busy':
        result['elapsed_seconds'] = max(0, int(time.time() - started))
    result.pop('root', None)
    result.pop('source_hashes', None)
    result.pop('input_digest', None)
    for version in result['versions']:
        version.pop('assets', None)
        version.pop('variants', None)
    return result


def state(workbench, ident):
    with workbench.lock:
        return _public(_record(workbench, ident)[1])


def _version(record, revision):
    if type(revision) is not int or not 1 <= revision <= len(record['versions']):
        raise SceneWebError('运动版本不存在。', 404)
    return record['versions'][revision-1]


def artifact(workbench, query, *, page):
    ident = query.get('id', [''])[0]
    revision = int(query.get('revision', ['0'])[0])
    with workbench.lock:
        folder, record = _record(workbench, ident)
        version = _version(record, revision)
        if page:
            if not version['preview']:
                raise SceneWebError('预览尚未生成。', 404)
            mode = ('history' if revision != record['revision'] else
                    'confirmed' if version['confirmed'] else 'active')
        else:
            token = query.get('file', [''])[0]
            asset = version['assets'].get(token)
            if not asset:
                raise SceneWebError('这个版本没有该产物。', 404)
    if page:
        directory = confined(folder, str(revision))
        sheet = read_json(directory/'review.json')
        try:
            return workbench_page(directory/'review.html', sheet, mode), None
        except ValueError as error:
            raise SceneWebError(str(error), 409) from error
    path = confined(folder, asset['path'])
    blob = path.read_bytes()
    if sha256(blob).hexdigest() != asset['sha256']:
        raise SceneWebError('产物已被修改，请重新生成。', 409)
    return blob, asset['filename']


def _expose(record, version, folder, path, label, name):
    token = uuid.uuid4().hex
    version['assets'][token] = dict(path=path.relative_to(folder).as_posix(), filename=name,
                                    sha256=sha256(path.read_bytes()).hexdigest())
    url = (f"/api/device-scene/dae-file?id={record['id']}&revision={version['revision']}"
           f"&file={token}")
    version['downloads'].append(dict(label=label, url=url))


def _static_download(folder, record, version):
    if record.get('baseline_id'):
        _expose(record, version, folder, folder / 'static.zip', '下载静态 DAE 包', 'static.zip')


def _checked_root(folder, record):
    root = confined(folder, record['root'])
    for relative, signature in record['source_hashes'].items():
        if sha256(confined(root, relative).read_bytes()).hexdigest() != signature:
            raise SceneWebError('原始 DAE 快照发生变化，请重新导入。', 409)
    return root


def _explain(source, preview):
    details = source['source']
    if details.get('motion_proposal'):
        preview['proposal'] = details['motion_proposal']
    if details.get('motion_proposal', {}).get('kind') == 'static_dae':
        by_joint = {(row['device'], row['id']): row for row in source['joints']}
        for variant in preview['variants']:
            for axis in variant['axes']:
                row = by_joint.get((axis['device'], axis['joint']), {})
                axis['basis'] = row.get('evidence', '')
                axis['child'] = row.get('child')
    if details.get('motion_proposal', {}).get('kind') == 'st010_1a':
        for variant in preview['variants']:
            for axis in variant['axes']:
                axis['basis'] = '按同源公开 DAE 匹配，沿用 A 的装配初态。试动仅验证运动关系。'
    if details.get('kind') == 'step_motion':
        from .step_topology import _same_axis
        groups = details['groups']
        # Older projects may include a simulation tool. Its meshes are not
        # original STEP parts. New geometry must come from the A handoff.
        gripper = bool(details.get('simulated_gripper'))
        names = {part['id']: part['name'] for part in details['parts']}
        preview['cad'] = dict(count=len(details['parts']), lines=len(groups), supplied=details['supplied'],
                              reference=details['reference'], needsTip=bool(details.get('tip')
                              and not details.get('simulated_tip') and not gripper),
                              simulated=bool(details.get('simulated_tip')), gripper=gripper)
        for variant in preview['variants']:
            for part in variant.get('parts', []):
                if part['id'] not in names:
                    part.update(editable=False, simulated=True)
            for axis in variant['axes']:
                if gripper and axis['joint'].upper() == 'J6':
                    axis['tool'] = 'parallel_gripper'
                    axis['toolAxis'] = details['simulated_gripper']['axis']
                line = dict(axis=axis['axis'], origin_mm=[1000*n for n in axis['anchor']])
                matched = next((g for g in groups if _same_axis(line, g[0])), None)
                if matched:
                    pair = matched[0]
                    axis['basis'] = f"{names[pair['parent']]}与{names[pair['child']]}存在同轴圆柱面。"
                else:
                    axis['basis'] = '此轴线来自当前方案，未匹配到同轴圆柱面。'
    elif details.get('kind') == 'static_demo':
        preview['demo'] = True


def _edit(source, root, edit, workbench, data, record=None):
    from .handoff_feedback import _fixed_overrides, _observe, _part_owner, propose_missing, revise_parameters

    require(isinstance(edit, dict), '无效的修订请求。')
    kind = edit.get('kind')
    if kind == 'parameters':
        require(all(data.get(k) == edit.get(k) for k in ('device', 'joint')),
                '关节参数与所选设备或轴不一致，请重新打开预览。')
        return revise_parameters(source, root, edit)
    if kind in ('tip', 'omit_tip') or (kind == 'suggest' and source['source'].get('kind') == 'step_motion'):
        # Existing revisions already contain DAE snapshots. Do not re-import CAD.
        require(source['source'].get('kind') == 'step_motion', '新任务仅可使用 A 交付的现有零件。')
        from .handoff_step import add_tip, complete_motion, omit_tip, propose_axis
    if kind == 'tip':
        return add_tip(source)
    if kind == 'omit_tip':
        design, summary = omit_tip(source)
        edits = design['source'].get('parameter_edits', [])
        edits[:] = [item for item in edits if item['joint'] != 'J6']
        return design, summary
    if kind == 'gripper':
        raise SceneWebError('请由 A 侧提供带夹爪的装配模型，导入后在 B 侧设置夹爪跟随 J6。')
    if kind == 'suggest':
        if source['source'].get('kind') == 'step_motion':
            if 'index' in edit:
                return propose_axis(source, edit['index'])
            if source['source']['groups'] or source.get('joints'):
                return complete_motion(source)
        return propose_missing(source, root, allow_trial=True, client=_tracked_client(workbench, record)
                               if data.get('use_agent') is True else None)
    require(kind == 'assign', '请选择零件归属或补全方式。')
    design = deepcopy(source)
    key, part, target = edit.get('device'), edit.get('part'), edit.get('owner')
    require(isinstance(part, str) and isinstance(target, str), '请选择零件和随动关系。')
    if source['source'].get('kind') == 'step_motion':
        require(any(p['id'] == part for p in source['source']['parts']), '只能调整原始 STEP 中已有零件的归属。')
    rows = [r for r in design['joints'] if r['device'] == key]
    require(rows and (not target or any(r['id'] == target for r in rows)), '请选择本设备的运动轴。')
    require(not any(part in (r['child'], r['parent']) for r in rows), '主动连杆与基座不能作为普通随动件改挂。')
    resources, scenes = load_devices(root, design['devices'])
    scene = scenes[key]
    matches = [node for n, node in scene.items() if n != '0' and node['source_id'] == part
               and node['source_file'] == scene['0']['source_file']]
    require(len(matches) == 1, '零件不存在或无法唯一定位。')
    owner = next((r['id'] for r in rows if part in r.get('followers', [])), '')
    if design.get('format') == 'robotcell.step_baseline/1':
        require(any(r.get('device') == key and r['link'] == part and r['kind'] == 'part'
                    for r in design['instances']), '仅可调整本设备内的零件实例。')
        owner = _part_owner(rows, scene, matches[0])
        _fixed_overrides(rows, rows[0], [part] if target else [], [] if target else [part])
    require(owner != target, '该零件已经属于选定位置。')
    for row in rows:
        if part in row.get('followers', []):
            row['followers'].remove(part)
        if row['id'] == target:
            row.setdefault('followers', []).append(part)
    name = matches[0].get('name') or part
    label = ('随 '+target+' 运动') if target else '保持固定'
    summary = f'仿真归属提案，{name}（{part}）{label}。'
    _observe(design, key, {part}, summary)
    resources.verify()
    return design, summary


def _progress(folder, record, message):
    if record.get('phase') == 'busy':
        record['message'] = message
        write_json(folder / 'state.json', record)


def _write_version(folder, record, source, root, feedback, summary, *, focus=None, notice='', example=None, prepared=None):
    revision = record['revision'] + 1
    target = folder / str(revision)
    if source.get('format') == 'robotcell.step_baseline/1' and source.get('joints'):
        _progress(folder, record, f"正在向 {len(source['devices'])} 台设备的装配中写入 {len(source['joints'])} 个运动副，并回读 DAE…")
    if prepared:
        sheet, preview, drafts = prepared
    else:
        sheet = example['sheet'] if example else prepare_review(source, root, feedback=feedback)
    with TemporaryDirectory(dir=folder, prefix='.preview-') as tmp:
        stage = Path(tmp) / 'review'
        stage.mkdir()
        write_json(stage / 'index.json', source)
        write_json(stage / 'review.json', sheet)
        if prepared:
            publish_new(drafts, stage/'drafts')
        elif example:
            from .rail_exercise import DRAFT
            preview = example['preview']
            draft = stage/'drafts/1'/DRAFT
            draft.parent.mkdir(parents=True)
            draft.write_bytes(example['draft'].encode('utf-8'))
        else:
            preview = build_motion_preview(sheet, source, root, drafts=stage/'drafts',
                                           observe=source['source'].get('motion_proposal', {}).get('kind') == 'static_dae',
                                           progress=lambda message: _progress(folder, record, message))
        variants = preview['variants']
        allowed = [i for i, v in enumerate(variants, 1) if reviewable(v)]
        static = 'parts' in preview
        if not static and not any(v['axes'] for v in variants):
            raise SceneWebError(next((v['error'] for v in variants if v['error']), '没有可用的运动检查。'))
        _explain(source, preview)
        if not prepared and preview.get('proposal', {}).get('kind') == 'static_dae':
            preview['proposal'] = dict(preview['proposal'], edited=True)
        write_review_page(sheet, source, stage / 'review.html', preview=preview, focus=focus)
        version = dict(revision=revision, summary=summary, preview=True, confirmed=False,
                       downloads=[], assets={}, nodes=record['nodes'], static=static,
                       variants=[dict(choices=v['choices'], ready=reviewable(v)) for v in variants])
        publish_new(stage, target)
    if static:
        message = '缺少运动关系。可用现有资料生成试转提案，或补充关节资料。'
    elif not allowed:
        message = '当前方案未通过运动检查，请根据预览继续修正。'
    else:
        message = ('已核对公开样例。请对比两种电缆归属，确认后将重新装配并验证运动。'
                   if example else '已重新读取运动学 DAE 并验证随动，请预览后确认。')
        draft = target/'drafts'/str(allowed[0])
        if (draft/'step_pose.json').is_file():
            result = variants[allowed[0]-1]
            message = (f"已核对 {result['baseline']['parts']} 个几何实例的初始位姿，"
                       f"{result['checks']} 项试动与复位通过。确认整体运动后可下载完整 DAE 包。")
            _expose(record, version, folder, target/'review.html', '离线运动演示', 'motion-preview.html')
            _expose(record, version, folder, draft/'step_pose.json', '初态复核', 'step_pose.json')
            _expose(record, version, folder, draft/'verified_motion.json', '运动复核', 'verified_motion.json')
        else:
            for i, path in enumerate(sorted(draft.rglob('*.dae')), 1):
                _expose(record, version, folder, path, '运动学 DAE 草案 · '+path.name,
                        f'draft-v{revision}-{i}.dae')
    if len(source['devices']) == 1:
        from urllib.parse import unquote
        orig = confined(root, unquote(read_json(folder/'input-index.json')['devices'][0]['uri'].split('#')[0]))
        _expose(record, version, folder, orig, '导入模型 DAE', 'input.dae')
    _static_download(folder, record, version)
    record['versions'].append(version)
    record.update(revision=revision, phase='needs_input' if notice or not allowed else 'pending',
                  message=notice or message)


def _feedback(source, root, text, workbench, data, record):
    from .handoff_feedback import revise_source

    explicit = data.get('force_agent') is True
    require(not explicit or data.get('use_agent') is True, '请先选择提交给 Agent。')
    return revise_source(source, root, text, device=data.get('device') or None,
                         joint=data.get('joint') or None,
                         force_agent=explicit,
                         client=_tracked_client(workbench, record) if data.get('use_agent') is True else None)


def _rail_example(data):
    return data.get('example') == 'rail' and not any(data.get(k) for k in ('path', 'joint_path', 'request'))


def _infer_version(workbench, folder, record, source, root, text, use_agent, *, replan=False, lock_device=None):
    from .dae_lock_request import parse_locks
    """Publish only the verified draft. Failed attempts never become revisions."""
    from .dae_motion_agent import infer_motion

    def progress(message):
        _progress(folder, record, message)

    with TemporaryDirectory(dir=folder, prefix='.planning-') as tmp:
        prepared = None
        applied = notice = ''

        def verify(plan):
            nonlocal prepared, applied, notice
            from .handoff_feedback import revise_source
            applied = notice = ''
            # A model can propose topology. Only the local parser can change quantities.
            local = plan['source']['motion_proposal']['method'] == 'geometry'
            numeric = re.search(r'限位|初始|反向|反转|轴向改|轴心\s*[(（]|\d\s*(?:度|°|毫米|mm|deg)', text, re.I)
            if text and (numeric or (local and not use_agent and not parse_locks(text)[1]
                                     and re.search(r'跟随|跟着|归属|带动|改为固定|不动|一起转|夹爪', text))):
                try:
                    revised, applied = revise_source(plan, root, text)
                    plan.update(revised)
                except ValueError as exc:
                    notice = f'已保留试动提案，文字调整尚未应用。{exc}'
            progress('正在写入候选运动链，回读 DAE 并用 MuJoCo 检查随动与复位…')
            sheet = prepare_review(plan, root, feedback=text)
            drafts = Path(tmp)/uuid.uuid4().hex
            preview = build_motion_preview(sheet, plan, root, drafts=drafts, progress=progress, observe=True)
            variant = next((v for v in preview['variants'] if reviewable(v)), None)
            if not variant:
                detail = next((v['error'] for v in preview['variants'] if v['error']), '')
                raise ValueError(detail or '有运动轴缺少可见的随动零件或独立试动。')
            require(len(variant['axes']) == len(plan['joints']), '未能逐轴回读全部运动副。')
            prepared = sheet, preview, drafts
            return dict(variant, meshes=variant.get('meshes', preview['meshes']))

        design, label = infer_motion(source, root, text, client=_tracked_client(workbench, record) if use_agent else None,
                                     progress=progress, verify=verify, lock_device=lock_device)
        record['last_agent']['_local_result'] = design['source']['motion_proposal']['method'] != 'agent'
        if replan:
            require(design['source']['motion_proposal']['method'] == 'agent', label + ' 已保留原版本。')
        summary = f'{label} · {len(design["joints"])} 个运动副 · {len(design["pairs"])} 处固定安装。仿真参数待确认。' + applied
        _write_version(folder, record, design, root, text, summary, prepared=prepared, notice=notice)


def _start(workbench, folder, record, data):
    from .handoff_input import stage_input
    from .st010_motion import matches, propose

    example, path = data.get('example') or '', data.get('path') or ''
    if _rail_example(data):
        from .rail_exercise import restore
        _progress(folder, record, '正在核对 ST010 导轨练习的公开 AML 和 DAE 文件…')
        restored = restore(folder)
        if restored:
            sample, hashes = restored
            source = sample['source']
            record.update(root='input', source_hashes=hashes, nodes=sample['nodes'])
            write_json(folder/'input-index.json', source)
            _write_version(folder, record, source, folder/'input', '',
                           'ST010 导轨练习 · 滑台移动 100 mm', example=sample)
            return
        _progress(folder, record, '样例预览不可用或资料已变化，正在从公开 AML 重新生成导轨练习…')
    if example in ('linkage', 'neutral'):
        require(not path, '内置样件与外部 DAE 只能选择一种。')
        sample_file = 'neutral.dae' if example == 'neutral' else 'arm.dae'
        path = Path(__file__).resolve().parents[3]/'examples/robotcell/static_linkage'/sample_file
        example = ''
    source, root = stage_input(folder, path=path, example=example, joint_path=data.get('joint_path') or '')
    root = Path(root).resolve()
    record['root'] = root.relative_to(folder.resolve()).as_posix()
    if example == 'rail':
        _progress(folder, record, '正在读取导轨组件和运动关系，准备电缆随动对照…')
    resources, scenes = load_devices(root, source['devices'])
    if not example:
        require(source['source'].get('kind') != 'step_motion', '请使用 A 交付的静态 DAE 或装配索引。')
        require(not joints_of(scenes), '输入已包含运动学。请转至设备场景装配，或向 B 提供静态 DAE。')
    record['source_hashes'] = {name: info['sha256'] for name, info in resources.records.items()}
    record['nodes'] = list(dict.fromkeys(n.get('name') or n['source_id'] for group in scenes.values()
                                       for n in group.values() if n['source_id']))[:80]
    write_json(folder/'input-index.json', source)
    record['input_digest'] = sha256((folder/'input-index.json').read_bytes()).hexdigest()
    text = (data.get('request') or '').strip()
    summary = '原始装配和运动资料'
    if not source.get('checks'):
        summary = '静态 DAE · 尚未指定运动'
    elif source.get('joints'):
        summary = '根据静态模型和运动资料补写关节'
    notice = ''
    if matches(source):
        _progress(folder, record, '已读取 ST010 静态装配，正在核对同源 AML 的安装关系和 DAE 的关节参数…')
        try:
            source = propose(source)
            summary = 'ST010 · 6 台设备 · 17 个运动副 · 2 处固定安装'
        except (OSError, ValueError) as exc:
            notice = f'同源运动资料未通过核对，保留静态装配。{exc}'
    if not notice and not source.get('checks') and not source.get('joints'):
        try:
            _infer_version(workbench, folder, record, source, root, text, data.get('use_agent') is True)
            return
        except ValueError as exc:
            notice = str(exc)
            from .dae_lock_request import parse_locks
            if text and not data.get('use_agent') and not parse_locks(text)[1]:
                notice = ''  # Allow an explicit local one-axis instruction on ambiguous geometry.
    if text and not notice:
        try:
            source, summary = _feedback(_select(source), root, text, workbench, data, record)
        except ValueError as error:
            notice = str(error)
            summary = '保留现有方案，需求尚未应用'
    _write_version(folder, record, source, root, text, summary, notice=notice)


def _select(source):
    design = deepcopy(source)
    for key in ('joints', 'ports', 'pairs', 'checks'):
        for row in design.get(key, []):
            row.pop('alternatives', None)
    return design


def _revise(workbench, folder, record, data):
    version = _version(record, data['revision'])
    path = folder / str(version['revision'])
    root = _checked_root(folder, record)
    source, sheet = read_json(path/'index.json'), read_json(path/'review.json')
    if record.get('inputs', {}).get('example') == 'rail':
        _progress(folder, record, '正在回读导轨练习的原始 DAE 并核对当前版本…')
    require(prepare_review(source, root, feedback=sheet['feedback'])['proposal_digest'] ==
            sheet['proposal_digest'], '原始资料已变化，请重新导入。')
    if data.get('proposal_digest') is not None:
        require(data['proposal_digest'] == sheet['proposal_digest'], '反馈来自其他版本，请重新打开预览。')
    if version['variants']:
        variants = version['variants']
        default = next((v for v in variants if v['ready']), variants[0])
        choices = data.get('choices') or version.get('confirmed_choices') or default['choices']
        require(isinstance(choices, list) and all(type(i) is int for i in choices)
                and tuple(choices) in motion_variants(sheet['candidates']), '反馈中的方案不存在。')
        source = _project(source, sheet['candidates'], choices)
    text = data['feedback'].strip()
    edit = data.get('edit')
    if isinstance(edit, dict) and edit.get('kind') == 'replan':
        require(data.get('use_agent') is True and data.get('force_agent') is True,
                '请明确选择由 Agent 重新提案。')
        require(source['source'].get('motion_proposal', {}).get('kind') == 'static_dae',
                '仅静态 DAE 自动提案可重新规划。')
        snapshot = folder/'input-index.json'
        require(record.get('input_digest') == sha256(snapshot.read_bytes()).hexdigest(),
                '原始资料校验失败，请重新导入。')
        _infer_version(workbench, folder, record, read_json(snapshot), root, text, True, replan=True,
                       lock_device=data.get('device'))
        return
    if (version['static'] and source['source'].get('kind') != 'step_motion'
            and data.get('use_agent') is True and (not edit or isinstance(edit, dict) and edit.get('kind') == 'suggest')):
        _infer_version(workbench, folder, record, source, root, text, True)
        return
    from .dae_lock_request import parse_locks
    if not edit and source['source'].get('motion_proposal',{}).get('kind') == 'static_dae' and parse_locks(text)[1]:
        require(not data.get('force_agent') or data.get('use_agent') is True, '请先选择提交给 Agent。')
        _infer_version(workbench, folder, record, source, root, text, data.get('use_agent') is True,
                       lock_device=data.get('device'))
        return
    if edit:
        proposed, summary = _edit(source, root, edit, workbench, data, record)
    else:
        proposed, summary = _feedback(source, root, text, workbench, data, record)
    focus = dict(device=data.get('device'), joint=data.get('joint'))
    # Prefer the changed axis even when the reviewer typed its name while another was playing.
    for group, key in (('checks', 'joint'), ('joints', 'id')):
        changed = [row for row in proposed.get(group, []) if row not in source.get(group, [])]
        if len(changed) == 1:
            focus = dict(device=changed[0]['device'], joint=changed[0][key])
            break
    if edit and edit.get('kind') == 'assign':
        focus = dict(device=edit['device'], joint=edit.get('focus') or edit.get('owner') or data.get('joint'))
    _write_version(folder, record, proposed, root, text, summary, focus=focus)


def _confirm(folder, record, data):
    version = _version(record, data['revision'])
    path = folder / str(version['revision'])
    decisions = data.get('decisions')
    require(isinstance(decisions, dict) and decisions.get('mode') == 'motion_overview'
            and any(v['ready'] and decisions.get('choices') == v['choices'] for v in version['variants']),
            '请先预览并选择通过检查的运动方案。')
    root = _checked_root(folder, record)
    sheet = apply_decisions(read_json(path/'review.json'), decisions)
    source = read_json(path/'index.json')
    rail = record.get('inputs', {}).get('example') == 'rail'
    if rail:
        _progress(folder, record, '正在从原始 DAE 重建装配，用 MuJoCo 复验随动与复位…')
    with TemporaryDirectory(dir=path, prefix='.accept-') as tmp:
        stage = Path(tmp)
        package = stage/'package'
        result = build_handoff(source, root, package, sheet)
        if rail:
            _progress(folder, record, '运动复验通过，正在打包导轨、机械臂、夹爪和控制柜…')
        with zipfile.ZipFile(stage/'handoff.zip', 'x', compression=zipfile.ZIP_DEFLATED) as z:
            for f in sorted(package.rglob('*')):
                if f.is_file():
                    z.write(f, f.relative_to(package).as_posix())
        destination = path / ('accepted-'+uuid.uuid4().hex)
        destination.mkdir()
        publish_new(package, destination/'package')
        publish_new(stage/'handoff.zip', destination/'handoff.zip')
    version.update(confirmed=True, confirmed_choices=decisions['choices'], downloads=[], assets={})
    _expose(record, version, folder, destination/'handoff.zip', '下载完整 DAE 包', 'handoff.zip')
    _static_download(folder, record, version)
    for i, dae in enumerate(sorted((destination/'package'/'dae_lib').rglob('*.motion_*.dae')), 1):
        _expose(record, version, folder, dae, '运动学 DAE · '+dae.name, f'motion-v{version["revision"]}-{i}.dae')
    write_json(path / 'decisions.json', decisions)
    record.update(phase='confirmed', message=f"已确认整体运动，{result['checks']} 项运动复验通过。")


def submit(workbench, action, data):
    """Use the workbench executor. A stale tab can never publish a newer draft."""
    if action not in ('dae-start', 'dae-revise', 'dae-confirm', 'dae-step', 'dae-io', 'dae-aml', 'dae-install'):
        raise SceneWebError('未知运动学操作。', 404)
    if action == 'dae-start' and (data.get('example') == 'arm' or any(
            str(data.get(k) or '').lower().strip().endswith(('.step', '.stp')) for k in ('path', 'joint_path'))):
        raise SceneWebError('请先由 A 将 CAD 转为分件静态 DAE，B 接收 .dae 或装配 index.json。')
    for key in ('path', 'joint_path', 'feedback', 'request', 'device', 'joint', 'example', 'station'):
        value = data.get(key, '')
        if value is not None and (not isinstance(value, str) or len(value) > 12000):
            raise SceneWebError('输入应为 12000 字以内的文本。')
    if action == 'dae-revise' and not (data.get('feedback') or '').strip():
        raise SceneWebError('请描述要调整的运动。')
    with workbench.lock:
        if not hasattr(workbench, 'dae_jobs'):
            workbench.dae_jobs = set()
        rail = action == 'dae-start' and _rail_example(data)
        baseline = None
        if action == 'dae-start' and data.get('baseline_id'):
            baseline, original = _record(workbench, data['baseline_id'])
            if original['phase'] != 'grouping' or original['step']['digest'] != data.get('step_digest'):
                raise SceneWebError('请先核对当前 STEP 的设备归属。', 409)
            if data.get('example') or data.get('path'):
                raise SceneWebError('请只选择一份静态装配。')
        if action in ('dae-start', 'dae-step'):
            if rail and workbench.rail_job in workbench.dae_jobs:
                return _public(_record(workbench, workbench.rail_job)[1])
            ident = uuid.uuid4().hex
            folder = _folder(workbench, ident)
            folder.mkdir(parents=True)
            record = dict(id=ident, revision=0, versions=[], nodes=[],
                          inputs={k:data.get(k) or '' for k in ('path','example','request','joint_path')})
            if baseline:
                record.update(baseline_id=original['id'], station=original['step']['station'])
                record['inputs']['use_agent'] = data.get('use_agent') is True
            if action == 'dae-step':
                record['inputs'].update(station=data.get('station'), up_axis=data.get('up_axis'))
        else:
            ident = data.get('id')
            folder, record = _record(workbench, ident)
            if (record['phase'] == 'busy' or type(data.get('revision')) is not int or
                    data['revision'] != record['revision'] or not record['versions']):
                raise SceneWebError('当前任务正在处理或版本已变化，请刷新后再试。', 409)
            if action == 'dae-confirm' and record['versions'][-1]['confirmed']:
                raise SceneWebError('这个版本已确认。', 409)
            if action in ('dae-io', 'dae-aml', 'dae-install') and not record['versions'][-1]['confirmed']:
                raise SceneWebError('请先确认最新版本的整体运动。', 409)
        message = {'dae-start':'读取几何、关节和装配资料…', 'dae-revise':'根据反馈重写运动学 DAE 并复验…',
                   'dae-step':'读取 STEP 装配树、拆分零件并核对初始位置…',
                   'dae-io':'回读已确认的 DAE 包，整理关节和信号…',
                   'dae-aml':'生成装配 AML，编译模型并检查安装关系及 I/O…',
                   'dae-install':'逐轴检查仿真反馈并保存到本地场景…',
                   'dae-confirm':'重建并检查 DAE 交接包…'}[action]
        if action == 'dae-revise' and data.get('force_agent') is True:
            message = '正在处理运动反馈，生成后会自动播放新版，等待你确认。'
        previous = record['revision']
        record.pop('last_agent', None)
        # Only motion proposals may replace the trace displayed for a revision.
        proposing = action in ('dae-start', 'dae-revise')
        if proposing:
            record['last_agent'] = dict(status='local', model='', stages=[], applied=False, revision=None)
        record.update(phase='busy', started=time.time(),
                      message='正在打开 ST010 导轨练习…' if rail else message)
        if rail:
            workbench.rail_job = ident
        workbench.dae_jobs.add(ident)
        write_json(folder/'state.json', record)
        initial = _public(record)

        def process():
            try:
                if action == 'dae-step':
                    assembly_flow.scan(folder, record, data)
                elif action == 'dae-start':
                    if baseline:
                        _progress(folder, record, '核对设备划分和 STEP 初态，打包静态 DAE…')
                        path = assembly_flow.approve(baseline, folder, data)
                        data['path'] = record['inputs']['path'] = str(path)
                    _start(workbench, folder, record, data)
                elif action == 'dae-io':
                    assembly_flow.prepare_io(folder, record['versions'][-1])
                    record.update(phase='io', message='请核对仿真地址和控制方向。')
                elif action == 'dae-aml':
                    assembly_flow.publish_aml(folder, record, data, _expose)
                elif action == 'dae-install':
                    assembly_flow.install_scene(folder, record, data)
                elif action == 'dae-revise':
                    _revise(workbench, folder, record, data)
                else:
                    _confirm(folder, record, data)
            except Exception as error:
                phase = 'needs_input' if record['versions'] else 'failed'
                if action == 'dae-install' and record['versions'][-1].get('aml'):
                    phase = 'install_failed'
                record.update(phase=phase,
                              message=str(error)[:800] or '生成失败，请核对输入。')
            finally:
                with workbench.lock:
                    if proposing:
                        _finish_trace(record, previous)
                    workbench.dae_jobs.discard(ident)
                    if rail:
                        workbench.rail_job = None
                    write_json(folder/'state.json', record)

        executor = workbench.rail_executor if rail else workbench.executor
        executor.submit(process)
        return initial

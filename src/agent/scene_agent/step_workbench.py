"""The STEP workbench's DAE and AML confirmation stages."""

import hashlib
from pathlib import Path
import shutil
import time
import uuid
import xml.etree.ElementTree as ET

import numpy as np

from .common import digest, read_json, write_json
from . import design_intake
from .package_import import import_package
from .robotcell_authoring import SCHEMA_NAME
from .robotcell_station import _attribute, draft_station_from_dae
from .robotcell_station_workflow import build_station_task
from .step_authoring import normalize_joints, propose_feedback, step_io, write_dae
from .step_import import UP_AXES, read_step
from .step_topology import complete_followers, edited_followers
from .web import STATION_FILES, SceneWebError


_STEP_LIMIT = 64 * 1024 * 1024
_ASSEMBLY_REQUEST = '按已确认的 STEP 位姿装配，准备隔离仿真的位置 IO。'


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _request(data, *, default=''):
    value = data.get('request', '')
    if not isinstance(value, str) or len(value) > 12000:
        raise SceneWebError('工艺要求须为 12000 字以内的文本。')
    return value.strip() or default


def _step_record(workbench, data, *stages):
    record = workbench._record(data.get('task'))
    revision = data.get('revision')
    if type(revision) is not int or revision != record['revision'] or record['busy'] or workbench.active:
        raise SceneWebError('场景版本已更新或正在处理，请刷新后重试。', 409)
    if not record.get('step_task') or record['step_stage'] not in stages:
        raise SceneWebError('请先完成上一步确认。', 409)
    return record, workbench.directory(record['id'])


def _draft_path(folder, record):
    return folder/'step_drafts'/record['step_draft']


def _read_draft(folder, record):
    if not record.get('step_draft'):
        raise SceneWebError('请先读取 STEP 并生成预览。', 409)
    draft = _draft_path(folder, record)
    review = read_json(draft/'review.json')
    if (review['step_sha256'] != _sha(folder/'step_source.step')
            or any(not (draft/'package'/name).is_file() or _sha(draft/'package'/name) != expected
                   for name, expected in review['package_sha256'].items())):
        raise SceneWebError('STEP 或 DAE 资源快照已经变化，请重新生成预览。', 409)
    return draft, review


def _preview(workbench, ident, folder, facts, meshes, joints, *, manual_followers=()):
    joints, followers_evidence = complete_followers(joints, facts, manual_joints=manual_followers)
    version = uuid.uuid4().hex
    draft = folder/'step_drafts'/version
    draft.mkdir(parents=True)
    dae = draft/'model.dae'
    write_dae(dae, facts, meshes, joints)
    layout = {'name': facts['name']+' 工位', 'placements': [
        {'key': 'device_01', 'parent_key': None, 'position_m': [0, 0, 0], 'rotation_deg': [0, 0, 0],
         'source': 'provided', 'evidence': '保持 STEP 装配基准和已复核的关节初态。'}]}
    aml, evidence = draft_station_from_dae([dae], draft/'package', layout=layout)
    report = import_package(aml, draft/'scene', progress=lambda message: workbench._log(ident, message))
    assembly = report['assembly']
    if not assembly.get('compiled') or not assembly.get('structural_checks_passed'):
        raise SceneWebError('DAE 预览的 MuJoCo 装配检查未通过。', layer='resource_import')
    actual = {row['source_id']: row for row in assembly['joint_records']}
    if set(actual) != {'joint_'+row['name'] for row in joints}:
        raise SceneWebError('DAE 回读的可动关节与本次草案不一致。')
    for row in joints:
        joint = actual['joint_'+row['name']]
        expected = np.deg2rad([row['initial_deg'], row['lower_deg'], row['upper_deg']])
        if not np.allclose([joint['initial'], *joint['range']], expected, rtol=0, atol=1e-9):
            raise SceneWebError(f'{row["name"]} 的初态或限位回读不一致。')
    checksums = {name: _sha(draft/'package'/name)
                 for name in ('model_input.aml', SCHEMA_NAME, *evidence['resource_sha256'])}
    write_json(draft/'review.json', {'joints': joints, 'inventory': evidence['inventory'],
                                     'step_sha256': facts['step_sha256'], 'package_sha256': checksums,
                                     'followers_evidence': followers_evidence})
    workbench.control.check()
    current = workbench._record(ident)
    workbench._update(ident, step_draft=version, scene_kind=(draft/'scene').relative_to(folder).as_posix(),
                      preview_revision=current['preview_revision']+1)
    if followers_evidence['status'] == 'completed':
        workbench._log(ident, '已依据同源安装参考补全固定随动，请在三维预览中确认')
    workbench._log(ident, '请核对三维初始姿态和可动关节' if joints else 'STEP 预览已就绪，请补充或选择可动关节')


def _step_intake(root, batch_id, path, content):
    batch = design_intake.state(root, batch_id)
    entries = batch['handoff']
    selected = next((item for item in entries['step'] if Path(item['path']).resolve() == path), None)
    if not selected or batch['items'][selected['index']]['sha256'] != hashlib.sha256(content).hexdigest():
        raise SceneWebError('所选 STEP 与登记批次中的文件不一致，请重新选择。')
    context = {'batch': batch_id, 'notes': []}
    for kind, label in [('joints', '关节表'), ('io', 'IO 表')]:
        files = entries[kind]
        if not files:
            continue
        if len(files) == 1 and len(entries['step']) == 1:
            context[kind] = files[0]['data']
        else:
            message = f'批次中的{label}与 STEP 需要明确配对，请在对应审查阶段选择这台设备的{label}。'
            context['notes'].append(message)
            if kind == 'io':
                context['io_question'] = message
    return context


def prepare_step(workbench, data):
    source, up = data.get('path'), data.get('up_axis')
    if not isinstance(source, str) or not source.strip() or not isinstance(up, str) or up not in UP_AXES:
        raise SceneWebError('请填写 STEP 文件路径并选择原模型向上轴。')
    try:
        path = Path(source.strip()).expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise SceneWebError('STEP 文件路径无效。') from exc
    if not path.is_file() or path.suffix.casefold() not in ('.stp', '.step'):
        raise SceneWebError('请选择后端主机可读取的 STEP 文件。')
    request = _request(data)
    with workbench.lock:
        if workbench.active:
            raise SceneWebError('另一个设备场景正在处理，请稍后重试。', 409)
        with path.open('rb') as file:
            content = file.read(_STEP_LIMIT+1)
        if not 0 < len(content) <= _STEP_LIMIT:
            raise SceneWebError('请选择非空且不超过 64 MiB 的 STEP 文件。')
        intake = _step_intake(workbench.root, data['intake_batch'], path, content) if data.get('intake_batch') else {}
        ident = uuid.uuid4().hex
        folder = workbench.directory(ident)
        folder.mkdir(parents=True)
        snapshot = folder/'step_source.step'
        snapshot.write_bytes(content)
        if intake:
            write_json(folder/'step_intake.json', intake)
        record = {'id': ident, 'revision': 0, 'name': path.name, 'request': request, 'parent': None,
                  'created_at': time.time(), 'method': 'step_authoring', 'resource_package': True,
                  'step_task': True, 'step_stage': 'dae', 'logs': [], 'scene_kind': 'step_waiting',
                  'preview_revision': 0, 'resource_aliases': {}}

        def run():
            workbench._log(ident, '读取 STEP 装配、零件与圆柱轴线')
            facts, meshes = read_step(snapshot, path.stem, up)
            write_json(folder/'step_facts.json', facts)
            write_json(folder/'step_meshes.json', meshes)
            joints = []
            if 'joints' in intake:
                try:
                    joints = normalize_joints(intake['joints']['joints'], facts)
                except ValueError as error:
                    intake['notes'].append(f'导入关节表需修订：{error}')
                    write_json(folder/'step_intake.json', intake)
            _preview(workbench, ident, folder, facts, meshes, joints)

        workbench._start(record, 'reviewing_step', run)
        return workbench.state(ident)


def preview_step_joints(workbench, data):
    with workbench.lock:
        record, folder = _step_record(workbench, data, 'dae')
        _, previous = _read_draft(folder, record)
        facts = read_json(folder/'step_facts.json')
        plan = normalize_joints(data.get('joints'), facts)
        ident = record['id']
        manual = edited_followers(plan, previous)
        workbench._start(record, 'reviewing_step', lambda: _preview(
            workbench, ident, folder, facts, read_json(folder/'step_meshes.json'), plan, manual_followers=manual))
        return workbench.state(ident)


def review_step_feedback(workbench, data):
    request = _request(data)
    if not request:
        raise SceneWebError('请填写对 DAE 初态或可动关节的修改意见。')
    with workbench.lock:
        record, folder = _step_record(workbench, data, 'dae')
        _, draft = _read_draft(folder, record)
        ident = record['id']

        def run():
            workbench._log(ident, 'Agent 正在整理预览反馈')
            proposal = propose_feedback(read_json(folder/'step_facts.json'), draft['joints'], request,
                                        workbench._review_client())
            write_json(folder/'step_feedback.json', {**proposal, 'request': request,
                        'draft': record['step_draft'], 'id': uuid.uuid4().hex})
            workbench._log(ident, '反馈已整理，请核对关节修改和待确认项')

        workbench._start(record, 'reviewing_step', run)
        return workbench.state(ident)


def _io_review(draft, review, mapping):
    return {'mode': 'simulation' if mapping is None else 'manual',
            'mapping': step_io(draft/'package/model_input.aml', review['inventory'], mapping)}


def confirm_step_dae(workbench, data):
    with workbench.lock:
        record, folder = _step_record(workbench, data, 'dae')
        draft, review = _read_draft(folder, record)
        if data.get('confirmed') is not True or data.get('draft') != record['step_draft']:
            raise SceneWebError('请确认当前这份 DAE 预览。', 409)
        if not review['joints']:
            raise SceneWebError('运动工位需要至少一个已预览并确认的可动关节。')
        intake_path = folder/'step_intake.json'
        intake = read_json(intake_path) if intake_path.exists() else {}
        try:
            if 'io_question' in intake:
                raise SceneWebError(intake['io_question'])
            checked = _io_review(draft, review, intake.get('io'))
        except ValueError as error:
            if not ('io' in intake or 'io_question' in intake):
                raise
            checked = {'mode': 'pending', 'mapping': {'io_list': []}, 'question': str(error)}
        write_json(folder/'step_io_review.json', checked)
        workbench._update(record['id'], step_stage='io', step_approved=record['step_draft'])
        workbench._log(record['id'], 'DAE 已确认，请核对 AML 和 IO')
        return workbench.state(record['id'])


def revise_step_dae(workbench, data):
    with workbench.lock:
        record, _ = _step_record(workbench, data, 'io')
        workbench._update(record['id'], step_stage='dae', step_approved=None)
        return workbench.state(record['id'])


def check_step_io(workbench, data):
    with workbench.lock:
        record, folder = _step_record(workbench, data, 'io')
        draft, review = _read_draft(folder, record)
        checked = _io_review(draft, review, workbench._manual_io(data))
        write_json(folder/'step_io_review.json', checked)
        workbench._log(record['id'], '已核对 IO 名称、地址、方向和源关节')
        return workbench.state(record['id'])


def _aml_input(draft, target, facts, mode):
    shutil.copytree(draft/'package', target)
    source = target/'model_input.aml'
    tree = ET.parse(source)
    device = tree.find('./InstanceHierarchy/InternalElement/InternalElement')
    for name, value in (
        ('StepSource', facts['name']), ('StepSourceSHA256', facts['step_sha256']),
        ('StepSourceUpAxis', facts['source_up']), ('StepKinematicsScope', 'confirmed_isolated_simulation'),
        ('RobotCellIOSource', 'simulation_test' if mode == 'simulation' else 'user_io_table'),
    ):
        _attribute(device, name, value)
        attribute = device[-1]
        device.remove(attribute)
        device.insert(len(device.findall('Attribute')), attribute)
    tree.write(source, encoding='utf-8', xml_declaration=True)
    return source


def assemble_step_aml(workbench, data):
    with workbench.lock:
        record, folder = _step_record(workbench, data, 'io')
        draft, _ = _read_draft(folder, record)
        approved_io = read_json(folder/'step_io_review.json')
        if approved_io['mode'] == 'pending':
            raise SceneWebError('请修订导入的 IO 表或明确选择使用隔离测试 IO。', 409)
        if (data.get('confirmed') is not True or record.get('step_approved') != record['step_draft']
                or digest(approved_io) != data.get('io_sha256')):
            raise SceneWebError('请核对并确认当前的 AML 和 IO 映射。', 409)
        run_motion = data.get('run_motion', False)
        request = _request(data)
        if type(run_motion) is not bool or (run_motion and not request):
            raise SceneWebError('运行 OPC UA 验证前，请填写明确的运动要求。')
        ident = record['id']

        def run():
            progress = lambda message: workbench._log(ident, message)
            progress('生成带 IO 的标准 AML 并重新装配')
            staged = folder/'step_builds'/uuid.uuid4().hex
            facts = read_json(folder/'step_facts.json')
            source = _aml_input(draft, staged/'source', facts, approved_io['mode'])
            result = build_station_task(staged, aml_path=source, mapping=approved_io['mapping'],
                request=request or _ASSEMBLY_REQUEST, client=workbench._review_client(), progress=progress,
                preview=workbench.assembly_publisher(ident))
            assembly = (result.get('report') or {}).get('assembly', {})
            if (not assembly.get('compiled') or not assembly.get('structural_checks_passed')
                    or assembly.get('robotcell_io', {}).get('status') != 'bound'):
                messages = result['review'].get('errors') or result['review'].get('questions')
                raise SceneWebError('；'.join(str(message) for message in messages) if messages else 'AML 装配未通过。',
                                    layer='resource_import')

            workbench.control.check()
            if approved_io['mode'] == 'simulation':
                result['review']['io_origin'] = 'isolated_test_generated'
                for name in ('station_review.json', 'robotcell_review.json'):
                    write_json(staged/name, result['review'])
                write_json(staged/'robotcell.io.generated.json', approved_io['mapping'])
            io_file = 'robotcell.io.generated.json' if approved_io['mode'] == 'simulation' else 'robotcell.io.json'
            for name in (*STATION_FILES, 'input.aml', 'robotcell_review.json', io_file):
                if (staged/name).is_file():
                    shutil.copyfile(staged/name, folder/name)
            if (folder/'imported_scene').exists():
                (folder/'imported_scene').rename(staged/'unpublished_scene')
            (staged/'imported_scene').rename(folder/'imported_scene')
            bump = result['review'].get('status') != 'assembled'
            workbench._update(ident, scene_kind='imported_scene', station_task=True, station_input='aml',
                station_run_motion=run_motion, step_stage='assembled', robotcell=True, robotcell_input='station',
                request=request or _ASSEMBLY_REQUEST, preview_revision=record['preview_revision']+int(bump))
            workbench._finish_station_review(workbench._record(ident), folder, result, progress)

        workbench._start(record, 'assembling_station', run)
        return workbench.state(ident)


def step_state(record, folder, result):
    facts_path = folder/'step_facts.json'
    setup = {'stage': record['step_stage'], 'facts': read_json(facts_path) if facts_path.is_file() else None}
    if (folder/'step_intake.json').exists():
        intake = read_json(folder/'step_intake.json')
        setup.update(intake_batch=intake['batch'], intake_notes=intake['notes'])
    if version := record.get('step_draft'):
        draft = _draft_path(folder, record)
        review = read_json(draft/'review.json')
        setup.update(draft=version, joints=review['joints'])
        if 'followers_evidence' in review:
            setup['followers_evidence'] = review['followers_evidence']
        result['files'].append((draft/'model.dae').relative_to(folder).as_posix())
        result['files'].append('step_facts.json')
        if record['step_stage'] != 'dae':
            checked = read_json(folder/'step_io_review.json')
            setup.update(io=checked, io_sha256=digest(checked))
        feedback_path = folder/'step_feedback.json'
        if feedback_path.is_file() and record['step_stage'] == 'dae':
            feedback = read_json(feedback_path)
            if feedback['draft'] == version:
                setup['feedback'] = feedback
    result['step_setup'] = setup


def step_file(record, relative):
    return bool(record.get('step_task') and record.get('step_draft') and relative in (
        'step_facts.json', f'step_drafts/{record["step_draft"]}/model.dae'))

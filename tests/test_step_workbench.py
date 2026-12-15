"""STEP confirmation gates and DAE/AML round-trip without a live PLC."""

import hashlib
import json
import time

import pytest

from src.agent.scene_agent import design_intake, step_topology
from src.agent.scene_agent import step_workbench as step
from src.agent.scene_agent.common import SceneError, read_json, write_json
from src.agent.scene_agent.robotcell_aml import read_position_io
from src.agent.scene_agent.web import SceneWebError, SceneWorkbench


def _wait(workbench, task):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        state = workbench.state(task)
        if not state['busy']:
            assert state.get('error') is None, state.get('error')
            return state
        time.sleep(.025)
    pytest.fail('STEP stage did not finish')


def _request(state, **fields):
    return dict(task=state['id'], revision=state['revision'], **fields)


class _Author:
    def __init__(self):
        self.client = self

    def chat_completions(self, payload):
        data = json.loads(payload['messages'][-1]['content'])
        if 'axis_candidates' in data:
            joints = data['joints']
            joints[0]['initial_deg'] = 6
            answer = {'joints': joints, 'questions': []}
        else:
            answer = {'status': 'ready', 'summary': '隔离仿真资料齐全。', 'questions': [], 'motion_request': ''}
        return {'choices': [{'message': {'content': json.dumps(answer)}}]}


def _geometry(path, name, up, offsets=(0, 50, 80)):
    parts, meshes = [], {}
    for number, offset in enumerate(offsets, 1):
        part = f'p{number:03d}'
        parts.append({'id': part, 'name': part, 'path': [part], 'bounds_mm': [[offset, 0, 0], [offset+10, 10, 10]]})
        meshes[part] = {'vertices_mm': [[offset, 0, 0], [offset+10, 0, 0], [offset, 10, 0], [offset, 0, 10]],
                        'faces': [[0, 2, 1], [0, 1, 3], [0, 3, 2], [1, 2, 3]]}
    return {'name': name, 'step_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'source_up': up, 'parts': parts, 'axis_candidates': [], 'kinematics_detected': False}, meshes


def _joint():
    return {'name': 'J1', 'parent': 'p001', 'child': 'p002', 'origin_mm': [5., 0., 0.], 'axis': [0., 0., 1.],
            'lower_deg': -15., 'upper_deg': 15., 'reference_deg': 1., 'initial_deg': 4., 'followers': ['p003']}


@pytest.fixture
def installation(tmp_path, monkeypatch):
    monkeypatch.setattr(step_topology, 'REFERENCE_DIR', tmp_path/'reference')
    source = tmp_path/'robot.step'
    source.write_text('ISO-10303-21;', encoding='ascii')
    first = {**_joint(), 'followers': ['p003'], 'initial_deg': 0, 'reference_deg': 0}
    second = {**first, 'name': 'J2', 'parent': 'p002', 'child': 'p004', 'followers': [],
              'axis': [0, 1, 0], 'origin_mm': [75, 0, 0], 'lower_deg': -30, 'upper_deg': 25}
    third = {**second, 'name': 'J3', 'parent': 'p004', 'child': 'p005', 'followers': ['p006'],
             'origin_mm': [140, 0, 0]}
    reference = (first, second, third)
    selected = [{**first, 'followers': []}, {**second, 'child': 'p003'}]

    def geometry(path, name, up):
        facts, meshes = _geometry(path, name, up, (0, 50, 80, 110, 140, 170, 200))
        facts['axis_candidates'] = [{key: row[key] for key in ('parent', 'child', 'axis', 'origin_mm')}
                                    for row in selected]
        return facts, meshes

    facts, _ = geometry(source, 'robot', 'Z_UP')
    checksum = facts['step_sha256']
    fields = ('name', 'parent', 'child', 'followers', 'axis', 'origin_mm')
    write_json(step_topology.REFERENCE_DIR / f'{checksum}-Z_UP.json', {
        'step_sha256': checksum, 'source_up': 'Z_UP', 'parts_sha256': step_topology.part_signature(facts),
        'source': {'id': 'approved-assembly', 'label': '同源已复验工位'},
        'joints': [{field: joint[field] for field in fields} for joint in reference],
    })
    return source, geometry, selected


def test_step_preview_restores_confirmed_followers_and_motor_casing(installation, tmp_path, monkeypatch):
    import mujoco
    import numpy as np

    source, geometry, selected = installation
    monkeypatch.setattr(step, 'read_step', geometry)
    workbench = SceneWorkbench(tmp_path/'bench', author_factory=lambda _: _Author())
    try:
        task = step.prepare_step(workbench, {'path': str(source), 'up_axis': 'Z_UP'})['id']
        static = _wait(workbench, task)
        step.preview_step_joints(workbench, _request(static, joints=selected))
        state = _wait(workbench, task)
        setup = state['step_setup']
        assert [(row['name'], row['child'], row['followers']) for row in setup['joints']] == [
            ('J1', 'p002', ['p003']), ('J2', 'p004', ['p005', 'p006']),
        ]
        assert [(row['lower_deg'], row['upper_deg']) for row in setup['joints']] == [(-15, 15), (-30, 25)]
        evidence = setup['followers_evidence']
        assert evidence['corrected_children'] == {'J2': {'before': 'p003', 'after': 'p004'}}
        assert evidence['static_parts'] == ['p001', 'p007']
        assert evidence['source']['id'] == 'approved-assembly'

        scene = workbench.directory(task)/state['scene_kind']
        model = mujoco.MjModel.from_xml_path(str(scene/'scene.xml'))
        data = mujoco.MjData(model)
        mujoco.mj_forward(model, data)
        body_parts = read_json(scene/'body_mapping.json')['bodies']
        geom_ids = {body_parts[mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_BODY, int(body))]['name']: i
                    for i, body in enumerate(model.geom_bodyid)}
        initial = data.geom_xpos.copy()
        data.qpos[model.jnt_qposadr[1]] = np.deg2rad(10)
        mujoco.mj_forward(model, data)
        moved = {part for part, index in geom_ids.items()
                 if not np.allclose(data.geom_xpos[index], initial[index], atol=1e-6)}
        assert model.njnt == 2 and moved == {'p004', 'p005', 'p006'}

        # A user deselecting a known follower can still preview the edit.
        authored = [setup['joints'][0], {**setup['joints'][1], 'followers': ['p005']}]
        step.preview_step_joints(workbench, _request(state, joints=authored))
        edited = _wait(workbench, task)
        assert edited['step_setup']['joints'][1]['followers'] == ['p005']
        evidence = edited['step_setup']['followers_evidence']
        assert evidence['status'] == 'needs_review' and evidence['manual_joints'] == ['J2']
        assert 'p006' in evidence['static_parts'] and '手动随动选择' in evidence['questions'][0]

        # Repeated updates and edits to other parameters preserve the choice.
        step.preview_step_joints(workbench, _request(edited, joints=[
            authored[0], {**authored[1], 'initial_deg': 3},
        ]))
        refreshed = _wait(workbench, task)
        assert refreshed['step_setup']['joints'][1]['followers'] == ['p005']
        assert refreshed['step_setup']['joints'][1]['initial_deg'] == 3
        assert refreshed['step_setup']['followers_evidence']['manual_joints'] == ['J2']
    finally:
        workbench.close()


def test_installation_reuse_requires_exact_step_frame_and_no_explicit_conflict(installation):
    source, geometry, selected = installation
    facts, _ = geometry(source, 'robot', 'Z_UP')

    def complete(plan, current):
        return step_topology.complete_followers(step.normalize_joints(plan, current), current)

    for change in ({'step_sha256': 'f'*64}, {'source_up': 'Y_UP'},
                   {'parts': [dict(part, name='changed') if part['id'] == 'p003' else part
                              for part in facts['parts']]}):
        result, evidence = complete(selected, {**facts, **change})
        assert result == selected and evidence['status'] == 'unavailable'

    changed = [selected[0], {**selected[1], 'axis': [1, 0, 0]}]
    result, evidence = complete(changed, facts)
    assert result == changed and evidence['status'] == 'needs_review'

    explicit = [{**selected[0], 'followers': ['p005']}, selected[1]]
    result, evidence = complete(explicit, facts)
    assert result == explicit and evidence['status'] == 'needs_review'
    assert 'p005' in evidence['questions'][0]

    # Either orientation and any known point on the same axis preserve the
    # user's angle convention and current preview coordinates.
    reversed_axis = {**selected[1], 'axis': [0, -1, 0], 'origin_mm': [75, 2, 0],
                     'reference_deg': 7, 'initial_deg': 9}
    result, evidence = complete([selected[0], reversed_axis], facts)
    assert evidence['status'] == 'completed'
    assert {k: v for k, v in result[1].items() if k not in ('child', 'followers')} == {
        k: v for k, v in reversed_axis.items() if k not in ('child', 'followers')
    }


def test_registered_inputs_populate_step_review_and_block_conflicting_io(tmp_path, monkeypatch):
    monkeypatch.setattr(step, 'read_step', _geometry)
    workbench = SceneWorkbench(tmp_path/'bench', author_factory=lambda _: _Author())
    try:
        rows = []
        for name, category, content in (
            ('robot.step', 'geometry', 'ISO-10303-21;'),
            ('joints.json', 'mechanical', json.dumps({'joints': [_joint()]})),
            ('io.json', 'electrical', json.dumps({'io_list': [{'name': 'other', 'role': 'target',
                 'dir': 'output', 'type': 'INT', 'address': '%QW0', 'joint': 'J9'}]})),
        ):
            source = tmp_path/name
            source.write_text(content, encoding='utf-8')
            rows.append({'category': category, 'path': str(source)})
        batch = design_intake.inspect(workbench.root, {'items': rows})
        task = step.prepare_step(workbench, {'path': batch['handoff']['step'][0]['path'],
            'up_axis': 'Z_UP', 'intake_batch': batch['id']})['id']
        draft = _wait(workbench, task)
        assert draft['step_setup']['joints'][0]['followers'] == ['p003']
        io = step.confirm_step_dae(workbench, _request(draft, confirmed=True, draft=draft['step_setup']['draft']))
        assert io['step_setup']['io']['mode'] == 'pending'
        with pytest.raises(SceneWebError, match='修订'):
            step.assemble_step_aml(workbench, _request(io, confirmed=True, io_sha256=io['step_setup']['io_sha256']))
        resolved = step.check_step_io(workbench, _request(io))
        assert resolved['step_setup']['io']['mode'] == 'simulation'
    finally:
        workbench.close()


def test_step_dae_and_aml_confirmations_are_bound_to_current_preview(tmp_path, monkeypatch):
    monkeypatch.setattr(step, 'read_step', _geometry)
    source = tmp_path/'robot.STEP'
    source.write_text('ISO-10303-21;', encoding='ascii')
    workbench = SceneWorkbench(tmp_path/'bench', author_factory=lambda _: _Author())
    try:
        task = step.prepare_step(workbench, {'path': str(source), 'up_axis': 'Z_UP'})['id']
        static = _wait(workbench, task)
        assert static['scene_ready'] and not static['step_setup']['joints']
        with pytest.raises(SceneWebError, match='至少一个'):
            step.confirm_step_dae(workbench, _request(static, confirmed=True, draft=static['step_setup']['draft']))
        with pytest.raises(SceneError, match='初始角'):
            step.preview_step_joints(workbench, _request(static, joints=[{**_joint(), 'initial_deg': 20}]))
        step.preview_step_joints(workbench, _request(static, joints=[_joint()]))
        draft = _wait(workbench, task)
        visual = workbench.geometry(task)
        assert {geom.get('step_part') for geom in visual['geoms']} == {'p001', 'p002', 'p003'}
        assert [joint['name'] for joint in visual['mechanism']['joints']] == ['J1']
        with pytest.raises(SceneWebError, match='上一步'):
            step.assemble_step_aml(workbench, _request(draft, confirmed=True))
        step.review_step_feedback(workbench, _request(draft, request='J1 初始角改为 6 度。'))
        suggested = _wait(workbench, task)
        assert suggested['step_setup']['feedback']['joints'][0]['initial_deg'] == 6
        assert suggested['step_setup']['joints'][0]['initial_deg'] == 4
        step.preview_step_joints(workbench, _request(suggested, joints=suggested['step_setup']['feedback']['joints']))
        revised = _wait(workbench, task)
        with pytest.raises(SceneWebError, match='当前这份'):
            step.confirm_step_dae(workbench, _request(revised, confirmed=True, draft=draft['step_setup']['draft']))
        io = step.confirm_step_dae(workbench, _request(revised, confirmed=True, draft=revised['step_setup']['draft']))
        assert io['step_setup']['io']['mode'] == 'simulation'
        mapping = {'io_list': []}
        for original in io['step_setup']['io']['mapping']['io_list']:
            row = {key: value for key, value in original.items() if key not in ('source_file', 'source_id', 'component_id')}
            if row['role'] in ('target', 'actual'):
                row.update(joint='J1')
            mapping['io_list'].append(row)
        manual = step.check_step_io(workbench, _request(io, mapping=mapping))
        with pytest.raises(SceneWebError, match='当前的 AML'):
            step.assemble_step_aml(workbench, _request(manual, confirmed=True, io_sha256=io['step_setup']['io_sha256']))
        step.assemble_step_aml(workbench, _request(manual, confirmed=True, io_sha256=manual['step_setup']['io_sha256']))
        final = _wait(workbench, task)
        assert final['step_setup']['stage'] == 'assembled'
        assert final['robotcell_setup']['can_verify']
        assert final['station_setup']['review']['binding']['joints'] == 1
        assert read_position_io(workbench.file(task, 'standard.aml')) == manual['step_setup']['io']['mapping']
        assert source.read_text(encoding='ascii') == 'ISO-10303-21;'
    finally:
        workbench.close()

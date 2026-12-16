"""Exercise the static STEP bridge without a local STEP asset or an OCCT runtime."""
from copy import deepcopy
import json

import pytest

from src.agent.scene_agent import handoff_step, step_import
from src.agent.scene_agent.assembly_handoff import build_handoff
from src.agent.scene_agent.common import SceneError
from src.agent.scene_agent.handoff_feedback import revise_source
from src.agent.scene_agent.handoff_motion import joints_of, load_devices, verify_motion
from src.agent.scene_agent.handoff_preview import build_motion_preview
from src.agent.scene_agent.handoff_review import prepare_review


@pytest.fixture
def cad(tmp_path, monkeypatch):
    path = tmp_path / 'device.step'
    path.write_text('stub')
    parts = [dict(id=f'p{i:03}', name=f'part_{i}') for i in range(1, 16)]
    meshes = {row['id']: dict(vertices_mm=[[x, 0, 0], [x+2, 0, 0], [x, 3, 0]], faces=[[0, 1, 2]])
              for x, row in enumerate(parts, 1)}
    candidates = [dict(axis=[0, 0, 1], origin_mm=[0, 0, 2], parent='p003', child='p004'),
                  dict(axis=[0, 0, -1], origin_mm=[0, 0, 9], parent='p004', child='p005'),
                  dict(axis=[1, 0, 0], origin_mm=[3, 0, 0], parent='p012', child='p013')]
    facts = dict(name='test', step_sha256='a'*64, parts=parts, axis_candidates=candidates)
    monkeypatch.setattr(step_import, 'read_step', lambda *args: (facts, meshes))
    return path, facts


def _reference():
    chain = [('p003', 'p004', ['p005', 'p015']), ('p004', 'p007', []),
             ('p007', 'p008', ['p006', 'p009']), ('p008', 'p010', ['p011']),
             ('p010', 'p012', ['p013'])]
    return dict(joints=[dict(name=f'J{i}', parent=parent, child=child, followers=followers,
                             origin_mm=[0, 0, i], axis=[0, 0, 1])
                        for i, (parent, child, followers) in enumerate(chain, 1)])


def _visible_counts(source, root):
    projection = build_motion_preview(prepare_review(source, root), source, root)
    visible = {m['body'] for m in projection['meshes'] if m['faces']}
    variant, = projection['variants']
    assert variant['passed'], variant['error']
    return [len(visible.intersection(a['moving'])) for a in variant['axes']]


def test_candidate_lines_are_not_claimed_as_real_joints(cad, tmp_path):
    path, _ = cad
    source, root = handoff_step.stage_step(tmp_path / 'stage', path)
    assert not source['joints'] and not source['checks']
    assert list(map(len, source['source']['groups'])) == [2, 1]
    assert not joints_of(load_devices(root, source['devices'])[1])
    with pytest.raises(SceneError):
        handoff_step.add_tip(source)
    with pytest.raises(SceneError):
        handoff_step.propose_axis(source, index=-1)
    proposal, _ = handoff_step.propose_axis(source)
    assert not source['joints']
    assert proposal['joints'][0]['origin_m'] == [0., 0., .002]
    assert _visible_counts(proposal, root) == [1]


def test_cad_matched_tip_is_explicit_and_p005_can_move_to_j2(tmp_path, cad, monkeypatch):
    path, facts = cad
    monkeypatch.setattr(handoff_step, '_installation', lambda _: _reference())
    source, root = handoff_step.stage_step(tmp_path / 'stage', path)
    prior = deepcopy(source)
    assert _visible_counts(source, root) == [11, 8, 7, 4, 2]
    tip, _ = handoff_step.add_tip(source)
    assert source == prior and len(facts['parts']) == 15
    assert tip['source']['simulated_tip'] and tip['joints'][-1]['child'] == 'simulation_tip'
    assert _visible_counts(tip, root) == [12, 9, 8, 5, 3, 1]
    with pytest.raises(SceneError):
        handoff_step.add_tip(tip)
    revised, _ = revise_source(tip, root, '让 p005 跟着 J2 转动')
    assert _visible_counts(revised, root) == [12, 10, 8, 5, 3, 1]
    assert 'p005' in tip['joints'][0]['followers'] and 'p005' in revised['joints'][1]['followers']
    review = prepare_review(revised, root)
    for row in review['candidates']:
        row['choice'] = 1
    out = tmp_path / 'out'
    assert build_handoff(revised, root, out, review)['checks'] == 6
    results = verify_motion(out)['results']
    assert results[1]['measurements']['device_01#p005']['expected'] == 'follows'
    assert results[5]['measurements']['device_01#simulation_tip']['change']['rotation_deg'] == pytest.approx(10)


def test_supplied_joint_sheet_takes_priority_over_historical_topology(tmp_path, cad, monkeypatch):
    path, _ = cad
    monkeypatch.setattr(handoff_step, '_installation', lambda _: _reference())
    row = dict(_reference()['joints'][0], reference_deg=5, initial_deg=5, lower_deg=0, upper_deg=9)
    supplied = tmp_path / 'joints.json'
    supplied.write_text(json.dumps(dict(joints=[row])))
    source, root = handoff_step.stage_step(tmp_path / 'stage', path, supplied)
    assert source['source']['supplied'] and not source['source']['reference']
    assert _visible_counts(source, root) == [3]
    assert source['checks'][0]['delta'] == -5
    with pytest.raises(SceneError):
        handoff_step.add_tip(source)
    supplied.write_text(json.dumps(dict(joints=[dict(row, initial_deg=3)])))
    with pytest.raises(SceneError, match='初始角'):
        handoff_step.stage_step(tmp_path / 'offset', path, supplied)


def test_locator_resolves_the_same_geometry_after_reassignment(tmp_path, cad, monkeypatch):
    path, _ = cad
    monkeypatch.setattr(handoff_step, '_installation', lambda _: _reference())
    source, root = handoff_step.stage_step(tmp_path / 'stage', path)
    changed, _ = revise_source(source, root, '让 p005 跟着 J2 转动')
    for design, owner in ((source, 'J1'), (changed, 'J2')):
        preview = build_motion_preview(prepare_review(design, root), design, root)
        variant, = preview['variants']
        lookup = {(m['device'], m['body']): m for m in preview['meshes']}
        editable = {p['id']: p for p in variant['parts'] if p['editable']}
        assert len(editable) == 9
        assert editable['p002']['owner'] is None and editable['p005']['owner'] == owner
        # Every triangle in the fixture starts at its own CAD part number in mm.
        for key, part in editable.items():
            mesh = lookup[part['device'], part['body']]
            assert mesh['faces']
            assert mesh['lo'][0] * 1000 == pytest.approx(int(key[1:]))


def test_complete_or_omit_pointer_preserves_manual_edits(tmp_path, cad, monkeypatch):
    path, _ = cad
    monkeypatch.setattr(handoff_step, '_installation', lambda _: _reference())
    five, root = handoff_step.stage_step(tmp_path/'stage', path)
    five, _ = revise_source(five, root, '让 p005 跟着 J2 转动')
    original = deepcopy(five)
    six, _ = handoff_step.complete_motion(five)
    assert five == original
    proposal = six['source']['motion_proposal']
    assert proposal['joint'] == 'J6' and proposal['kind'] == 'tip'
    assert '同轴' in proposal['basis'] and '仿真' in proposal['assumption']
    assert _visible_counts(six, root) == [12, 10, 8, 5, 3, 1]
    with pytest.raises(SceneError, match='已有 J6'):
        handoff_step.complete_motion(six)
    restored, _ = handoff_step.omit_tip(six)
    assert restored == original
    assert six['source']['simulated_tip']
    assert _visible_counts(restored, root) == [11, 9, 7, 4, 2]
    # Earlier snapshots have a pointer flag but no structured explanation.
    del six['source']['motion_proposal']
    revised, _ = revise_source(six, root, '让 J3 反向演示 5 度')
    restored, _ = handoff_step.omit_tip(revised)
    assert restored['checks'][2]['delta'] == -5
    assert restored['joints'][1]['followers'] == ['p005']
    assert _visible_counts(restored, root) == [11, 9, 7, 4, 2]


def test_omit_pointer_rejects_dependencies(tmp_path, cad, monkeypatch):
    path, _ = cad
    monkeypatch.setattr(handoff_step, '_installation', lambda _: _reference())
    five, root = handoff_step.stage_step(tmp_path/'stage', path)
    with pytest.raises(SceneError, match='没有可移除'):
        handoff_step.omit_tip(five)
    six, _ = handoff_step.complete_motion(five)
    attached, _ = revise_source(six, root, '让 p005 跟着 J6 转动')
    with pytest.raises(SceneError, match='绑定其他零件'):
        handoff_step.omit_tip(attached)
    assert 'p005' in attached['joints'][-1]['followers']
    mounted = deepcopy(six)
    mounted['ports'].append(dict(link='simulation_tip'))
    with pytest.raises(SceneError, match='端口'):
        handoff_step.omit_tip(mounted)
    six['checks'][-1]['expectation_source'] = 'independent'
    with pytest.raises(SceneError, match='验收要求'):
        handoff_step.omit_tip(six)


def test_complete_motion_uses_one_candidate_or_requests_minimal_description(cad, tmp_path):
    path, _ = cad
    base, root = handoff_step.stage_step(tmp_path/'stage', path)
    trial, _ = handoff_step.complete_motion(base)
    assert not base['joints'] and 'motion_proposal' not in base['source']
    assert _visible_counts(trial, root) == [1]
    proposal = trial['source']['motion_proposal']
    assert proposal['kind'] == 'axis' and proposal['joint'] == 'J1'
    assert 'p003' in proposal['basis'] and 'p004' in proposal['assumption']
    with pytest.raises(SceneError, match='保留已有运动'):
        handoff_step.complete_motion(trial)
    base['source']['groups'] = []
    with pytest.raises(SceneError, match='哪件固定'):
        handoff_step.complete_motion(base)

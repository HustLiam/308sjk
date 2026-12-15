"""ST010 1A is static. Validate motion rebuilt on that exact assembly in a disposable test."""
from copy import deepcopy

import pytest

pytest.importorskip('mujoco')

from src.agent.scene_agent.assembly_handoff import build_handoff
from src.agent.scene_agent.common import read_json, SceneError
from src.agent.scene_agent.handoff_feedback import revise_source
from src.agent.scene_agent.handoff_input import stage_input
from src.agent.scene_agent.handoff_motion import verify_motion
from src.agent.scene_agent.handoff_review import prepare_review, apply_decisions
from src.agent.scene_agent.handoff_workbench import _edit
from src.agent.scene_agent.st010_motion import SAMPLE, matches, propose


def test_no_motion_copied_by_station_name():
    source = read_json(SAMPLE)
    assert matches(source)
    source['joints'].append({'id': 'own'})
    assert not matches(source)
    source['joints'].clear()
    source['source']['files']['ST_010.step']['sha256'] = '0'*64
    assert not matches(source)
    with pytest.raises(SceneError, match='同源'):
        propose(source)


def test_static_st010_motion_and_packaging(tmp_path):
    source, root = stage_input(tmp_path, example='st010')
    plan = propose(source)
    assert not source['joints'] and not source['pairs']
    assert source['devices'] == plan['devices'] and source['instances'] == plan['instances']
    assert len(plan['joints']) == len(plan['checks']) == 17
    assert len(plan['ports']) == 4 and len(plan['pairs']) == 2
    assert plan['source']['motion_reference']['max_position_mm'] < .001
    roles = {d['role']: d['id'] for d in plan['devices']}
    arm = [j for j in plan['joints'] if j['device'] == roles['robot']]
    assert [j['q_init'] for j in arm] == pytest.approx([17.586, -134.388, 103.596, 77.84, -66.737, 96.681])
    slide = next(c for c in plan['checks'] if c['device'] == roles['rail'])
    assert set(slide['follows']) == {roles['gripper'], roles['robot']}
    wrist = next(c for c in plan['checks'] if c['joint'] == arm[-1]['id'])
    assert wrist['follows'] == [roles['gripper']]
    edited, _ = revise_source(plan, root, 'J6 演示 5 度')
    assert next(c for c in edited['checks'] if c['joint'] == arm[-1]['id'])['delta'] == 5
    assert wrist['delta'] == 10
    # Exercise the reparent path with an occurrence of an external part.
    cable = next(r for r in source['instances'] if r['product_name'].startswith('G055_'))
    data = dict(kind='assign', device=roles['rail'], part=cable['link'], owner='')
    change, _ = _edit(plan, root, data, None, {})
    assert dict(device=roles['rail'], link=cable['link']) in next(
        check for check in change['checks'] if check['id'] == slide['id'])['stationary_links']
    assert slide == next(c for c in plan['checks'] if c['id'] == slide['id'])
    # A test choice exists only inside this temporary test directory.
    sheet = prepare_review(change, root)
    with pytest.raises(SceneError, match='尚未确认'):
        build_handoff(change, root, tmp_path/'pending', deepcopy(sheet))
    mock = dict(mode='motion_overview', accepted=True, answers=[],
                proposal_digest=sheet['proposal_digest'], choices=[1]*len(sheet['candidates']))
    folder = tmp_path/'fixture'
    report = build_handoff(change, root, folder, apply_decisions(sheet, mock))
    assert report['passed'] and report['checks'] == report['joints'] == 17
    assert report['devices'] == 6 and report['dae_files'] == 199
    baseline = read_json(folder/'validation/step_pose.json')
    assert baseline['passed'] and baseline['parts'] == 352
    result = verify_motion(folder)
    assert all(row['returned_to_initial'] for row in result['results'])
    moved = next(r for r in result['results'] if r['id'] == slide['id'])
    assert moved['measurements'][roles['rail']+'#'+cable['link']]['expected'] == 'stationary'

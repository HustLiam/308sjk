"""Synthetic STEP layout and motion decisions for an offline A → B integration test."""
from hashlib import sha256

import numpy as np
import pytest

pytest.importorskip('OCP')

from examples.robotcell.step_fixture import write_fixture
from src.agent.scene_agent.assembly_handoff import build_handoff
from src.agent.scene_agent.common import SceneError, read_json
from src.agent.scene_agent.handoff_motion import verify_motion
from src.agent.scene_agent.handoff_review import apply_decisions, prepare_review
from src.agent.scene_agent.inspect_handoff import check_package
from src.agent.scene_agent.step_baseline import build_baseline


def _add_fixture_motion(design):
    """The fixture author specifies the joints and mounts; STEP supplies only the bind frames."""
    devices = {device['name']: device['id'] for device in design['devices']}
    rail, robot, gripper, copy = (devices[k] for k in ('Rail', 'Robot', 'Gripper', 'RobotCopy'))
    parts = {(r['device'], r['name']): r for r in design['instances'] if r['kind'] == 'part'}
    bed, carriage = parts[rail, 'Bed'], parts[rail, 'Carriage']
    base, arm = parts[robot, 'Base'], parts[robot, 'Arm']
    plate = parts[gripper, 'Plate']
    design['joints'] = [
        dict(device=rail, id='Slide', kind='prismatic', unit='mm', parent=bed['link'],
             child=carriage['link'], axis=[1, 0, 0], origin_m=[0, 0, 0],
             limits=[0, 900], q_init=300, zero=0, evidence='synthetic rail specification'),
        dict(device=robot, id='Wrist', kind='revolute', unit='deg', parent=base['link'],
             child=arm['link'], axis=[0, 0, 1], origin_m=[-.03, -.03, .18],
             limits=[-90, 90], q_init=20, zero=0, evidence='synthetic robot specification'),
    ]

    def port(name, part):
        return dict(id=name, name=name, device=part['device'], link=part['link'], local=np.eye(4).tolist())

    def mount(name, host, guest, host_frame, guest_frame):
        offset = np.linalg.inv(host_frame['world']) @ guest_frame['world']
        return dict(id=name, kind='fixed', host=host, guest=guest, offset=offset.tolist())

    design['ports'] = [port('carriage', carriage), port('base', base), port('arm', arm), port('plate', plate)]
    design['pairs'] = [mount('carriage_base', 'carriage', 'base', carriage, base),
                       mount('arm_gripper', 'arm', 'plate', arm, plate)]
    copy_arm = dict(device=copy, link=parts[copy, 'Arm']['link'])
    design['checks'] = [
        dict(id='translate', device=rail, joint='Slide', unit='mm', delta=100,
             follows=[robot, gripper], stationary=[rail, copy], stationary_links=[copy_arm]),
        dict(id='rotate', device=robot, joint='Wrist', unit='deg', delta=30,
             follows=[gripper], stationary=[rail, robot, copy], stationary_links=[copy_arm]),
    ]
    return devices


def test_synthetic_step_through_review_and_motion(tmp_path):
    step = write_fixture(tmp_path / 'synthetic_ST010.step')
    draft, baseline, package = (tmp_path / s for s in ('draft', 'baseline', 'handoff'))
    build_baseline(step, draft, station_id='ST010')
    provisional = read_json(draft / 'index.json')
    with pytest.raises(SceneError, match='设备边界和角色待核对'):
        build_handoff(provisional, draft, package, prepare_review(provisional, draft))
    assert not package.exists()

    layout = read_json(draft / 'layout.json')
    roles = {'Rail': 'LinearAxis', 'Robot': 'Robot', 'RobotCopy': 'Robot', 'Gripper': 'Gripper'}
    for row in layout['devices']:
        role = roles[row['name']]
        row.update(role=role, role_path='SyntheticRoleClassLib/' + role)
    build_baseline(step, baseline, station_id='ST010', layout=layout)
    design = read_json(baseline / 'index.json')
    devices = _add_fixture_motion(design)
    robot, copy, gripper = (devices[k] for k in ('Robot', 'RobotCopy', 'Gripper'))
    original = {d['id']: d['uri'] for d in design['devices']}
    assert robot != copy and original[robot] == original[copy]

    sheet = prepare_review(design, baseline)
    assert sheet['status'] == 'pending' and all(c['choice'] is None for c in sheet['candidates'])
    # Synthetic test decisions live only under tmp_path.
    decisions = dict(proposal_digest=sheet['proposal_digest'], answers=[],
                     decisions=[dict(choice=1, note='synthetic test fixture') for _ in sheet['candidates']])
    report = build_handoff(design, baseline, package, apply_decisions(sheet, decisions))
    assert report == check_package(package)
    assert report['passed'] and (report['joints'], report['pairs'], report['checks']) == (2, 2, 2)

    validation = package / 'validation'
    poses = read_json(validation / 'step_pose.json')
    assert poses['passed'] and (poses['devices'], poses['parts'], poses['mesh_definitions']) == (4, 8, 6)
    assert set(poses['errors']) == {r['id'] for r in design['instances'] if 'device' in r}
    for error in poses['errors'].values():
        assert error['position_mm'] <= poses['tolerance_mm']
        assert error['rotation_deg'] <= poses['tolerance_deg']
    assert read_json(validation / 'step_instances.json') == design['instances']
    for geometry in design['source']['geometry'].values():
        path, anchor = geometry['uri'].split('#')
        assert anchor == 'part_root'
        assert sha256((package / path).read_bytes()).hexdigest() == geometry['sha256']
    published = {d['id']: d['uri'] for d in read_json(validation / 'initial_pose.json')['devices']}
    assert published[copy] == original[copy] and published[robot] != published[copy]

    replay = verify_motion(package)
    assert replay['passed'] and replay == read_json(validation / 'verified_motion.json')
    slide, wrist = replay['results']
    assert (slide['q_init'], slide['target']) == pytest.approx((300, 400))
    assert (wrist['q_init'], wrist['target']) == pytest.approx((20, 50))
    for moving in (robot, gripper):
        assert slide['measurements'][moving]['change']['position_mm'] == pytest.approx(100)
    assert wrist['measurements'][gripper]['change']['rotation_deg'] == pytest.approx(30)
    for result in replay['results']:
        assert set(result['fixed_pair_errors']) == {'carriage_base', 'arm_gripper'}
        assert result['returned_to_initial']
        assert result['measurements'][copy]['change'] == pytest.approx(dict(position_mm=0, rotation_deg=0))

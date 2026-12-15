"""A static shared DAE, two independently driven instances and a fixed end tool."""
from copy import deepcopy
from hashlib import sha256
import json

import numpy as np
import pytest

from src.agent.scene_agent.assembly_handoff import build_handoff
from src.agent.scene_agent.common import SceneError, read_json
from src.agent.scene_agent.handoff_motion import verify_motion
from src.agent.scene_agent.handoff_review import apply_decisions, prepare_review
from src.agent.scene_agent.handoff_review_page import write_review_page
from src.agent.scene_agent.inspect_handoff import check_package


def _pose(x=0):
    pose = np.eye(4)
    pose[0, 3] = x
    return pose.tolist()


@pytest.fixture
def inputs(tmp_path):
    root = tmp_path / 'input'
    dae = root / 'dae_lib/slide.dae'
    dae.parent.mkdir(parents=True)
    dae.write_text("""<COLLADA xmlns="http://www.collada.org/2008/03/COLLADASchema" version="1.5.0">
<asset><unit meter="0.001"/><up_axis>Z_UP</up_axis></asset>
<library_geometries><geometry id="panel"><mesh>
  <source id="points"><float_array id="p" count="9">0 0 0 100 0 0 0 100 0</float_array>
   <technique_common><accessor source="#p" count="3" stride="3">
    <param name="X" type="float"/><param name="Y" type="float"/><param name="Z" type="float"/>
   </accessor></technique_common></source>
  <vertices id="corners"><input semantic="POSITION" source="#points"/></vertices>
  <triangles count="1"><input semantic="VERTEX" source="#corners" offset="0"/><p>0 1 2</p></triangles>
</mesh></geometry></library_geometries>
<library_visual_scenes><visual_scene id="active"><node id="root">
  <node id="base"><instance_geometry url="#panel"/></node>
  <node id="table"><translate>200 0 0</translate><instance_geometry url="#panel"/></node>
  <node id="cover"><translate>210 0 0</translate><instance_geometry url="#panel"/></node>
</node></visual_scene></library_visual_scenes>
<scene><instance_visual_scene url="#active"/></scene></COLLADA>""", encoding='utf8')
    devices = [dict(id=k, name=k, uri='dae_lib/slide.dae#root', local=_pose(x),
                    role='fixture' if k == 'tool' else 'rail', parent_id='station')
               for k, x in [('A', 0), ('B', 2), ('tool', 0.24)]]
    joints = [dict(device=k, id='J1', kind='prismatic', unit='mm', axis=[1, 0, 0], parent='base',
                   child='table', followers=['cover'], origin_m=[0, 0, 0], limits=[-200, 200],
                   zero=-5, q_init=initial, evidence='simulation fixture')
              for k, initial in [('A', 25), ('B', 150)]]
    joints[0]['alternatives'] = [dict(joints[0], followers=[])]
    ports = [dict(id='P', name='mount', device='A', link='table', local=_pose(.02)),
             dict(id='Q', name='base', device='tool', link='base', local=_pose(.01))]
    pairs = [dict(id='mount1', host='P', guest='Q', offset=_pose(.03), evidence='fixture')]
    checks = [dict(id='moveA', device='A', joint='J1', delta=100, unit='mm', follows=['tool'],
                   stationary=['A', 'B'], follows_links=[dict(device='A', link='cover')]),
              dict(id='moveB', device='B', joint='J1', delta=-80, unit='mm', follows=[],
                   stationary=['A', 'tool'], follows_links=[dict(device='B', link='cover')])]
    design = dict(station=dict(id='station', name='test'), devices=devices, ports=ports, pairs=pairs,
                  joints=joints, checks=checks, source=dict(kind='fixture'))
    return design, root, tmp_path / 'out'


def _approve(design, root):
    sheet = prepare_review(design, root)
    for item in sheet['candidates']:
        item['choice'] = 1
    return sheet


def test_instances_pose_calibration_and_replay(inputs):
    design, root, out = inputs
    before = deepcopy(design)
    review = _approve(design, root)
    review['candidates'][1].update(choice='edit', note='recheck', replacement=dict(design['joints'][1], zero=5))
    report = build_handoff(design, root, out, review)
    assert design == before
    assert report == check_package(out)
    assert report['status'] == 'confirmed' and report['joints'] == 2
    assert report['dae_files'] == 3
    initial = read_json(out / 'validation/initial_pose.json')
    assert [(j['q_init'], j['zero']) for j in initial['joints']] == [(25, -5), (150, 5)]
    replay = verify_motion(out)
    assert replay == read_json(out / 'validation/verified_motion.json')
    assert replay['results'][0]['measurements']['tool']['change']['position_mm'] == pytest.approx(100)
    assert replay['results'][1]['measurements']['tool']['change']['position_mm'] == pytest.approx(0)
    with pytest.raises(SceneError, match='已存在'):
        build_handoff(design, root, out, review)


def test_approval_is_bound_to_source_and_all_candidates(inputs):
    design, root, out = inputs
    sheet = prepare_review(design, root)
    sheet['status'] = 'confirmed'
    with pytest.raises(SceneError, match='尚未确认'):
        build_handoff(design, root, out, sheet)
    sheet = _approve(design, root)
    sheet['candidates'].pop()
    with pytest.raises(SceneError, match='原始候选'):
        build_handoff(design, root, out, sheet)
    sheet = _approve(design, root)
    with (root / 'dae_lib/slide.dae').open('a') as stream:
        stream.write(' ')
    with pytest.raises(SceneError, match='已变更'):
        build_handoff(design, root, out, sheet)
    assert not out.exists()


@pytest.mark.parametrize('problem, error', [
    ('wrong_link', '位姿不符'), ('bad_offset', '位姿不符'), ('unit', '单位'),
    ('out_of_range', '超限'), ('mount_twice', '重复安装'), ('unknown_port', '端口'),
    ('bad_driver', '找不到可动关节'), ('follower', '位姿不符'), ('duplicate', '重复'),
])
def test_mismatch_never_publishes(inputs, problem, error):
    design, root, out = inputs
    if problem == 'wrong_link':
        design['ports'][0].update(link='base', local=_pose(.22))
    elif problem == 'bad_offset':
        design['pairs'][0]['offset'] = _pose()
    elif problem == 'unit':
        design['checks'][0]['unit'] = 'deg'
    elif problem == 'out_of_range':
        design['checks'][0]['delta'] = 200
    elif problem == 'mount_twice':
        design['pairs'].append(dict(design['pairs'][0], id='second'))
    elif problem == 'unknown_port':
        design['pairs'][0]['host'] = 'z'
    elif problem == 'bad_driver':
        design['checks'][0]['joint'] = 'fake'
    elif problem == 'duplicate':
        design['checks'][0]['stationary'].append('tool')
    sheet = _approve(design, root)
    if problem == 'follower':
        sheet['candidates'][0]['choice'] = 2
    with pytest.raises(SceneError, match=error):
        build_handoff(design, root, out, sheet)
    assert not out.exists()


def test_agent_can_only_propose(inputs):
    design, root, out = inputs
    proposal = design.pop('pairs')[0]

    class Client:
        def chat_completions(self, body):
            assert 'review fixture' in body['messages'][1]['content']
            answer = dict(pairs=[proposal], status='confirmed', questions=['check fixture'])
            return dict(choices=[dict(message=dict(content=json.dumps(answer)))])

    sheet = prepare_review(design, root, agent=True, client=Client(), feedback='review fixture')
    assert sheet['status'] == 'pending'
    assert sheet['candidates'][-1]['origin'] == 'agent'
    assert sheet['candidates'][-1]['choice'] is None
    for row in sheet['candidates']:
        row['choice'] = 1
    with pytest.raises(SceneError, match='未答复'):
        build_handoff(design, root, out, sheet)
    with pytest.raises(SceneError, match='问题已变更'):
        build_handoff(design, root, out, dict(sheet, questions=[]))
    sheet['questions'][0]['answer'] = 'checked'
    assert build_handoff(design, root, out, sheet)['pairs'] == 1


def test_full_turn_does_not_hide_an_incorrect_link(inputs):
    design, root, out = inputs
    design['joints'][0].update(kind='revolute', unit='deg', limits=[-500, 500])
    design['checks'][0].update(unit='deg', delta=360)
    design['ports'][0].update(link='base', local=_pose(.22))
    with pytest.raises(SceneError, match='随动层级'):
        build_handoff(design, root, out, _approve(design, root))


def test_html_decisions_roundtrip_is_bound_to_original_sheet(inputs):
    design, root, out = inputs
    name = '</script><script>window.forged=true</script>'
    design['devices'][0]['name'] = name
    sheet = prepare_review(design, root)
    page = root / 'review.html'
    write_review_page(sheet, design, page)
    contents = page.read_text(encoding='utf8')
    assert name not in contents and 'window.forged' in contents
    assert '__REVIEW_DATA__' not in contents and '__SCRIPT_HASH__' not in contents
    with pytest.raises(FileExistsError):
        write_review_page(sheet, design, page)
    answer = dict(proposal_digest=sheet['proposal_digest'], decisions=[dict(choice=1)
                  for _ in sheet['candidates']], answers=[])
    edited = apply_decisions(sheet, answer)
    assert sheet['candidates'][0]['choice'] is None
    assert build_handoff(design, root, out, edited)['status'] == 'confirmed'
    with pytest.raises(SceneError, match='版本不符'):
        apply_decisions(sheet, dict(answer, proposal_digest='old'))
    with pytest.raises(SceneError, match='不完整'):
        apply_decisions(sheet, dict(answer, decisions=[]))


def test_second_import_preserves_multiturn_calibration(inputs):
    design, root, out = inputs
    design['joints'][0].update(kind='revolute', unit='deg', q_init=1110, limits=[990, 1200],
                               continuous=True, turn_convention='unwrapped deg')
    design['checks'][0].update(unit='deg', delta=10)
    build_handoff(design, root, out, _approve(design, root))
    design['joints'] = []
    design['devices'] = read_json(out / 'validation/initial_pose.json')['devices']
    again = out.with_name('reimport')
    build_handoff(design, out, again, _approve(design, out))
    record = read_json(again / 'validation/initial_pose.json')['joints'][0]
    assert record['continuous'] and record['limits_role'] == 'test_window'
    assert record['turn_convention'] == 'unwrapped deg'
    assert record['zero'] == -5 and record['q_init'] == pytest.approx(1110)


@pytest.mark.parametrize('tamper', ['motion', 'hash', 'pending', 'missing', 'endpoint'])
def test_portable_inspector_rejects_broken_evidence(inputs, tamper):
    design, root, out = inputs
    build_handoff(design, root, out, _approve(design, root))
    manifest_path = out / 'validation/source_manifest.json'
    manifest = read_json(manifest_path)
    if tamper == 'missing':
        (out / 'dae_lib/slide.dae').unlink()
    elif tamper == 'hash':
        (out / 'Main.dae').write_text('x')
    else:
        if tamper == 'endpoint':
            path = out / 'Main.dae'
            content = path.read_text('utf8').replace('host_device="A"', 'host_device="B"')
        else:
            path = out / ('validation/review.json' if tamper == 'pending' else 'validation/verified_motion.json')
            doc = read_json(path)
            if tamper == 'pending':
                doc['pending'] = ['unresolved']
            else:
                doc['results'][0]['measurements']['tool']['error']['position_mm'] = 1.0
            content = json.dumps(doc)
        path.write_text(content, encoding='utf8')
        manifest['files'][path.relative_to(out).as_posix()] = sha256(path.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding='utf8')
    with pytest.raises(ValueError):
        check_package(out)

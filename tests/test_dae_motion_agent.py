"""Exercise B's static DAE planning and actual MuJoCo verification without a network."""
from copy import deepcopy
import io
import json
import xml.etree.ElementTree as ET
import zipfile

import pytest

from src.agent.scene_agent.common import read_json, write_json
from src.agent.scene_agent.handoff_input import stage_input
from test_handoff_workbench import bench, _decisions, _get, _path, _run
from test_static_linkage_fixture import ARM


def _chain():
    return dict(joints=[dict(device='device_01', candidate=f'J{i}') for i in range(1, 5)])


def _model(monkeypatch, bench, *answers):
    calls = []

    class Model:
        def chat_completions(self, payload):
            calls.append(json.loads(payload['messages'][-1]['content']))
            answer = answers[len(calls) - 1]
            if isinstance(answer, Exception):
                raise answer
            return {'choices': [{'message': {'content': json.dumps(answer)}}]}

    monkeypatch.setattr(bench, '_review_client', Model)
    return calls


def _draft(bench, job):
    assert job['phase'] == 'pending', job['message']
    assert not job['versions'][-1]['confirmed']
    return read_json(_path(bench, job) / 'index.json')


def _verified(bench, job):
    result = _run(bench, 'confirm', job, decisions=_decisions(bench, job))
    assert result['phase'] == 'confirmed', result['message']
    with zipfile.ZipFile(io.BytesIO(_get(bench, result, 0))) as package:
        assert 'Main.dae' in package.namelist()
        verified = json.loads(package.read('validation/verified_motion.json'))
        assert verified['engine'].startswith('MuJoCo') and verified['passed']
        assert all(row['returned_to_initial'] for row in verified['results'])
        return verified['results']


def test_local_geometry_needs_confirmation_and_preserves_explicit_joint_table(bench, tmp_path, monkeypatch):
    def no_client():
        pytest.fail('No model needed for local inference or a supplied joint table')

    monkeypatch.setattr(bench, '_review_client', no_client)
    job = _run(bench, example='linkage')
    proposal = _draft(bench, job)
    assert proposal['source']['motion_proposal']['method'] == 'geometry'
    assert _get(bench, job, 1) == ARM.read_bytes()
    assert b'library_joints' in _get(bench, job, 0)
    checks = _verified(bench, job)
    assert [row['joint'] for row in checks] == ['J1', 'J2', 'J3', 'J4']
    assert checks[0]['measurements']['device_01#flange']['expected'] == 'follows'
    assert checks[3]['measurements']['device_01#upper_cover']['expected'] == 'stationary'

    table = tmp_path / 'measurements.json'
    proposal['joints'][0].update(q_init=24, limits=[-50, 50])
    write_json(table, dict(joints=proposal['joints']))
    measured = _run(bench, path=str(ARM), joint_path=str(table), use_agent=True)
    supplied = _draft(bench, measured)
    assert supplied['joints'] == proposal['joints']
    assert 'motion_proposal' not in supplied['source']
    assert _verified(bench, measured)[0]['q_init'] == pytest.approx(24)


@pytest.mark.parametrize('wrong', [
    dict(followers=['nonexistent']), dict(followers=['base']), dict(limits=[-20, 20]),
])
def test_invalid_topology_or_forged_limits_are_corrected_before_publication(bench, monkeypatch, wrong):
    initial = _chain()
    initial['joints'][0].update(wrong)
    calls = _model(monkeypatch, bench, initial, _chain(), dict(status='consistent'))
    job = _run(bench, example='linkage', use_agent=True, request='找到所有转动轴')
    design = _draft(bench, job)
    assert len(calls) == 3
    first, corrected, review = calls
    assert 'issue' not in first and corrected['issue'] and corrected['previous'] == initial
    assert 'dae_lib' not in json.dumps(calls) and '<COLLADA' not in json.dumps(calls)
    assert len(first['devices'][0]['candidates']) == 4
    # Reviewer sees materialized ownership. The planner sees candidate and mesh
    # origins in the same frame (J2 local z=.239, device z=.386).
    assert first['devices'][0]['candidates'][1]['origin_m'] == pytest.approx([.057, 0, .386])
    assert review['plan']['joints'][1]['followers'] == ['upper_cover']
    assert all('rings' not in n for n in review['devices'][0]['nodes'])
    assert review['checks_passed'] == 4
    assert [row['joint'] for row in review['observed']] == ['J1', 'J2', 'J3', 'J4']
    assert 'flange' in review['observed'][0]['moving']
    assert 'base' not in review['observed'][0]['moving']
    assert job['revision'] == 1 and len(job['versions']) == 1
    proposal = design['source']['motion_proposal']
    assert proposal['method'] == 'agent' and proposal['attempt'] == 2
    assert design['joints'][0]['limits'] == [-15, 15]
    assert _get(bench, job, 1) == ARM.read_bytes()


def test_negative_review_retries_once_and_preserves_prior_draft_on_failed_replan(bench, monkeypatch):
    reject = dict(status='revise', issue='复核腕部随动')
    calls = _model(monkeypatch, bench, _chain(), reject, _chain(), reject)
    first = _run(bench, example='linkage')
    before = _get(bench, first, 0)
    options = dict(feedback='复核所有轴线', edit=dict(kind='replan'), force_agent=True)
    blocked = _run(bench, 'revise', first, **options)
    assert blocked['phase'] == 'needs_input' and not calls
    failed = _run(bench, 'revise', first, use_agent=True, **options)
    assert len(calls) == 4 and reject['issue'] in calls[2]['issue']
    assert failed['phase'] == 'needs_input' and failed['revision'] == first['revision']
    assert _get(bench, failed, 0) == before
    assert not (_path(bench, first).parent / '2').exists()

    calls = _model(monkeypatch, bench, _chain(), reject, _chain(), dict(status='consistent'))
    changed = _run(bench, 'revise', first, use_agent=True, **options)
    design = _draft(bench, changed)
    assert changed['revision'] == 2 and len(calls) == 4
    assert design['source']['motion_proposal']['attempt'] == 2
    assert _get(bench, first, 0) == before


def test_unavailable_model_falls_back_to_unapproved_local_proposal(bench, monkeypatch):
    calls = _model(monkeypatch, bench, RuntimeError('private-client-information'))
    job = _run(bench, example='linkage', use_agent=True)
    assert _draft(bench, job)['source']['motion_proposal']['method'] == 'geometry'
    assert len(calls) == 1 and 'private-client-information' not in json.dumps(job)
    assert 'Agent' in job['versions'][0]['summary']


def _unnamed_base(tmp_path):
    source, root = stage_input(tmp_path / 'fixture', example='static')
    path = root / 'dae_lib/turntable.dae'
    doc = ET.parse(path)
    doc.find(".//{*}node[@id='base']").attrib.update(id='p001', name='p001')
    doc.write(path, encoding='utf-8', xml_declaration=True)
    return root, source['station'], source['devices'][0]


def _turntable():
    return dict(joints=[dict(device='device_01', parent='p001', child='turntable', followers=['pointer'],
                             kind='revolute', axis=[0, 0, 1], pivot='turntable', evidence='转盘中心')])


def test_missing_evidence_leaves_static_dae_until_model_can_reference_real_nodes(bench, tmp_path, monkeypatch):
    root, _, _ = _unnamed_base(tmp_path)
    question = dict(question='请说明中心轴与指针的关系')
    calls = _model(monkeypatch, bench, question, _turntable(), dict(status='consistent'))
    first = _run(bench, path=str(root / 'dae_lib/turntable.dae'), use_agent=True)
    assert first['phase'] == 'needs_input' and first['versions'][0]['static']
    assert question['question'] in first['message'] and not calls[0]['devices'][0]['candidates']
    revised = _run(bench, 'revise', first, feedback='转盘带动指针', use_agent=True, edit=dict(kind='suggest'))
    joint, = _draft(bench, revised)['joints']
    assert joint['origin_m'] == pytest.approx([0, 0, .12])
    assert len(calls) == 3 and set(calls[-1]['observed'][0]['moving']) == {'turntable', 'pointer'}
    assert _verified(bench, revised)[0]['measurements']['device_01#pointer']['expected'] == 'follows'


def test_agent_mount_preserves_a_assembly_offsets_and_rechecks_ports(bench, tmp_path, monkeypatch):
    root, station, base = _unnamed_base(tmp_path)
    attached = deepcopy(base)
    attached.update(id='fixture', name='附件', uri='dae_lib/attachment.dae#root')
    attached['local'][0][3] = .123
    attached['local'][2][3] = .202
    (root / 'dae_lib/attachment.dae').write_bytes((root / 'dae_lib/turntable.dae').read_bytes())
    index = root / 'index.json'
    write_json(index, dict(station=station, devices=[base, attached]))
    plan = _turntable()
    plan['mounts'] = [dict(host_device='device_01', host_link='turntable', guest_device='fixture',
                           guest_link='p001', evidence='附件底座固定于转盘')]
    calls = _model(monkeypatch, bench, plan, dict(status='consistent'))
    job = _run(bench, path=str(index), request='附件整体跟随转盘', use_agent=True)
    design = _draft(bench, job)
    assert len(calls) == 2 and design['devices'][1]['local'] == attached['local']
    assert 'fixture' in calls[-1]['observed'][0]['moving_devices']
    pair, = design['pairs']
    assert [row[3] for row in pair['offset'][:3]] == pytest.approx([.123, 0, .082])
    check, = _verified(bench, job)
    assert check['fixed_pair_errors'][pair['id']]['position_mm'] < .001

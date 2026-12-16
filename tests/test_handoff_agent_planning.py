"""Anonymous assembly, intent-dependent rigidity and mandatory measured review."""
from copy import deepcopy

import pytest

from src.agent.scene_agent.dae_part_roles import inventory
from test_dae_motion_agent import _chain, _draft, _model, _turntable, _unnamed_base, _verified
from test_handoff_neutral_fixture import NEUTRAL, PART_IDS
from test_handoff_workbench import bench, _get, _run


D = 'device_01'
OK = dict(status='consistent')
CHAIN = ['base', 'J1_turntable', 'J2_upper_arm', 'J3_forearm', 'J4_wrist']


def _roles(lock=False):
    owners = dict(upper_cover='J2_upper_arm', forearm_cover='J3_forearm', flange='J4_wrist')
    if lock:
        owners.update(J4_wrist='J3_forearm', flange='J3_forearm')
    parts = []
    for key, link in PART_IDS.items():
        if key == 'arm':
            continue
        row = dict(device=D, id=link, role=key, mode='fixed' if key == 'base' else 'drive', evidence='按装配层级')
        if key in owners:
            row.update(mode='follow', owner=PART_IDS[owners[key]])
        parts.append(row)
    return dict(parts=parts)


def _pairs(count):
    path = [PART_IDS[k] for k in CHAIN] + [PART_IDS['flange']]
    return dict(joints=[dict(device=D, pair=f'A{i}', parent=path[i-1], child=path[i], evidence='选取同轴配合')
                        for i in range(1,count+1)])


def test_anonymous_parts_are_grouped_then_driven_and_measured(bench, monkeypatch):
    local = _run(bench, example='neutral')
    assert local['phase'] == 'needs_input' and local['versions'][0]['static']
    calls = _model(monkeypatch, bench, _roles(), _pairs(4), OK)
    job = _run(bench, example='neutral', use_agent=True, request='法兰和腕部一起动')
    design = _draft(bench, job)
    assert _get(bench, job, 1) == NEUTRAL.read_bytes()
    group, plan, review = calls
    assert len(group['devices'][0]['nodes']) == 8
    assert plan['devices'][0]['candidates'] == []
    assert len(plan['devices'][0]['axis_pairs']) == 4
    assert len(review['devices'][0]['axis_pairs']) == 5
    info, = design['source']['motion_proposal']['devices']
    assert info['pair_count'] == 5 and info['selected']['J4'] == 'A4'
    assert info['roles'] == _roles()['parts']
    assert design['joints'][1]['origin_m'] == pytest.approx([.057,0,.239], abs=1e-6)
    assert design['joints'][-1]['followers'] == ['Part004']
    measures = [a['measured'] for a in review['observed']]
    assert len(measures[0]['observed_follows']) == 7
    assert all(m['returned_to_initial'] and m['child_rotation_deg'] > 0 for m in measures)
    assert 'device_01#Part004' in measures[-1]['observed_follows']
    assert 'device_01#Part005' in measures[-1]['observed_stationary']
    assert len(_verified(bench,job)) == 4


@pytest.mark.parametrize('error', ['pair', 'extra_axis', 'followers', 'limits'])
def test_bad_choices_never_reach_measured_review(bench, monkeypatch, error):
    invalid = _pairs(5 if error == 'extra_axis' else 4)
    if error == 'pair':
        invalid['joints'][0]['pair'] = 'A3'
    if error == 'limits':
        invalid['joints'][0]['limits'] = [-180,180]
    if error == 'followers':
        invalid['joints'][0]['followers'] = ['Part004']
    calls = _model(monkeypatch, bench, _roles(), invalid, _pairs(4), OK)
    job = _run(bench, example='neutral', use_agent=True)
    assert _draft(bench,job)['source']['motion_proposal']['attempt'] == 2
    assert calls[2]['previous'] == invalid and calls[2]['issue']
    assert len(calls[-1]['observed']) == 4 and len(job['versions']) == 1


def test_negative_review_reopens_grouping_and_preserves_original(bench, monkeypatch):
    refusal = dict(status='revise',issue='用户要求腕部锁住')
    calls = _model(monkeypatch, bench, _roles(), _pairs(4), refusal, _roles(True), _pairs(3), OK)
    job = _run(bench, example='neutral', use_agent=True, request='锁住腕部')
    design = _draft(bench,job)
    assert calls[3]['previous'] == _roles()['parts'] and refusal['issue'] in calls[3]['issue']
    assert len(design['joints']) == 3
    assert set(design['joints'][-1]['followers']) == {'Part001','Part002','Part004'}
    assert _get(bench, job, 1) == NEUTRAL.read_bytes()
    assert len(_verified(bench, job)) == 3


def test_named_hints_can_be_rejected_only_with_an_explicit_disposition(bench, monkeypatch):
    plan = _chain()
    plan['joints'].pop()
    plan['joints'][-1].update(followers=['forearm_cover','J4_wrist','flange'])
    accepted = deepcopy(plan)
    accepted['dismissed'] = [dict(device=D,candidate='J4',evidence='按需求腕部随小臂')]
    calls = _model(monkeypatch, bench, plan, accepted, OK)
    result = _run(bench, example='linkage', use_agent=True,request='不演示第四关节，腕部随小臂运动')
    design = _draft(bench,result)
    assert 'dismissed' in calls[1]['issue']
    assert calls[-1]['plan']['dismissed'] == accepted['dismissed']
    assert len(design['joints']) == 3


def test_free_pivot_cannot_rotate_about_an_incompatible_axis(bench, tmp_path, monkeypatch):
    root, _, _ = _unnamed_base(tmp_path)
    wrong = _turntable()
    wrong['joints'][0]['axis'] = [1,0,0]
    calls = _model(monkeypatch, bench, wrong, _turntable(), OK)
    job = _run(bench, path=str(root/'dae_lib/turntable.dae'), use_agent=True)
    assert _draft(bench,job)['joints'][0]['axis'] == pytest.approx([0,0,1])
    assert '偏离' in calls[1]['issue']


def test_partial_named_chain_still_asks_about_unassigned_parts(bench, monkeypatch):
    calls = _model(monkeypatch, bench, _chain(), OK)
    _draft(bench, _run(bench, example='linkage', use_agent=True))
    devices = calls[0]['devices']
    assert not inventory(devices,'')
    devices[0]['candidates'].pop()
    grouped, = inventory(devices,'')
    assert len(grouped['nodes']) == 8
    assert any(n['id']=='J4_wrist' and len(n['contacts']) == 2 for n in grouped['nodes'])

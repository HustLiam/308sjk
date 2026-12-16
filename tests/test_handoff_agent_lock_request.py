"""A lock changes relative motion, not the numbering, selection or base pose."""
import pytest

from src.agent.scene_agent.dae_lock_request import parse_locks, resolve_locks
from src.agent.scene_agent.dae_part_roles import planning_view
from test_dae_motion_agent import _draft, _model, _verified
from test_handoff_agent_planning import D, OK, _pairs, _roles
from test_handoff_workbench import _path, _run, bench


REQUEST = '底座固定。识别从底座到腕部的独立转动关节，让护盖随各自连杆运动，工具法兰刚性跟随腕部。最后锁定第一个独立转动关节'
LOCK = dict(locks=[dict(device=D, joint='J1')])


def test_lock_order_and_negation():
    for wording in ['底座固定', '不要锁定 J1', '取消锁定第一个独立转动关节', '固定 J1 护盖', 'J1 不固定']:
        assert not parse_locks(wording)[1]
    for wording in ['锁定Ｊ１', 'J1 锁住', '请固定第一轴', '锁定第 1 个独立转动关节']:
        assert parse_locks(wording)[1]
    plan = dict(joints=[dict(device=D, id='J3', parent='b', child='c', kind='revolute'),
                        dict(device=D, id='J2', parent='a', child='b', kind='prismatic')])
    assert resolve_locks(plan, parse_locks(REQUEST)[1]) == [(D,'J3')]
    assert resolve_locks(plan, ['第一轴']) == [(D,'J2')]
    plan['joints'].append(dict(device=D, id='J4', parent='b', child='d', kind='revolute'))
    with pytest.raises(ValueError, match='分支'):
        resolve_locks(plan, ['第一轴'])


def test_group_fixed_to_base_still_carries_the_next_pivot():
    rows = _roles()['parts']
    roles = {(D,r['id']):r for r in rows}
    roles[D,'Part003'].update(mode='follow', owner='Part006')
    pairs = [dict(a=j['parent'], b=j['child'], id=j['pair']) for j in _pairs(5)['joints']]
    packet, = planning_view([dict(device=D, axis_pairs=pairs)], roles)
    assert [p['id'] for p in packet['axis_pairs']] == ['A2','A3','A4']


def test_full_request_preserves_axis_ids_and_measures_base(bench, monkeypatch):
    shuffled = _pairs(4)
    shuffled['joints'].reverse()
    calls = _model(monkeypatch, bench, _roles(), shuffled, LOCK, OK)
    job = _run(bench, example='neutral', use_agent=True, request=REQUEST)
    design = _draft(bench, job)
    assert [r['id'] for r in design['joints']] == ['J2','J3','J4']
    group, plan, lock, review = calls
    assert '锁定' not in group['request'] == plan['request']
    assert lock['request'] == review['request'] == REQUEST
    assert lock['requested'] == LOCK['locks']
    assert review['plan']['locked'][0]['child'] == 'Part003'
    assert [len(r['measured']['observed_follows']) for r in review['observed']] == [6,4,2]
    for row in review['observed']:
        assert {'device_01#Part003','device_01#Part006'} <= set(row['measured']['observed_stationary'])
    trace = job['last_agent']
    assert trace == job['versions'][-1]['agent'] and trace['applied']
    assert trace['model'] and [s['stage'] for s in trace['stages']] == ['零件分组','运动规划','锁定判断','随动复核']
    assert len(_verified(bench, job)) == 3


def test_lock_on_existing_plan_rejects_wrong_reply_and_keeps_old_version(bench, monkeypatch):
    first = _run(bench, example='linkage')
    path = _path(bench, first)/'index.json'
    old = path.read_bytes()
    args = dict(feedback=REQUEST, force_agent=True, use_agent=True, device=D, joint='J3')
    calls = _model(monkeypatch, bench, dict(locks=[dict(device=D, joint='J3')]), LOCK, OK)
    failed = _run(bench, 'revise', first, **args)
    assert failed['phase'] == 'needs_input' and failed['revision'] == 1
    assert failed['last_agent']['status'] == 'failed' and failed['last_agent']['revision'] is None
    assert not failed['last_agent']['applied'] and failed['last_agent']['stages'][0]['ok']
    revised = _run(bench, 'revise', failed, **args)
    assert calls[1]['request'] == REQUEST and calls[1]['requested'] == LOCK['locks']
    assert [j['id'] for j in _draft(bench,revised)['joints']] == ['J2','J3','J4']
    assert path.read_bytes() == old
    repeated = _run(bench, 'revise', revised, **args)
    assert repeated['revision'] == 2 and 'J1 已锁定' in repeated['message'] and len(calls) == 3
    assert not repeated['last_agent']['stages']


def test_replan_on_anonymous_device_uses_original_chain(bench, monkeypatch):
    _model(monkeypatch, bench, _roles(), _pairs(4), OK, _roles(), _pairs(4), LOCK, OK)
    first = _run(bench, example='neutral', use_agent=True)
    job = _run(bench, 'revise', first, edit=dict(kind='replan'), feedback=REQUEST, force_agent=True, use_agent=True)
    assert [j['id'] for j in _draft(bench, job)['joints']] == ['J2','J3','J4']
    assert job['last_agent']['revision'] == 2 and job['last_agent']['applied']


def test_local_lock_and_remote_failure_are_distinguishable(bench, monkeypatch):
    calls = _model(monkeypatch, bench, RuntimeError('offline'))
    first = _run(bench, example='linkage', use_agent=True)
    assert _draft(bench, first)['source']['motion_proposal']['method'] == 'geometry'
    assert first['last_agent']['status'] == 'failed' and not first['last_agent']['applied']
    second = _run(bench, 'revise', first, feedback=REQUEST, use_agent=False)
    assert [j['id'] for j in _draft(bench, second)['joints']] == ['J2','J3','J4']
    assert second['last_agent']['status'] == 'local' and len(calls) == 1

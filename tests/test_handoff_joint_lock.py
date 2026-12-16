"""A locked joint loses its binding, not its visible parts or downstream axes."""
from copy import deepcopy
import xml.etree.ElementTree as ET

import pytest

from src.agent.scene_agent.common import SceneError
from src.agent.scene_agent.dae_joint_lock import lock_joints
from src.agent.scene_agent.handoff_preview import build_motion_preview, reviewable
from src.agent.scene_agent.handoff_review import prepare_review
from test_dae_motion_agent import _draft, _model
from test_handoff_agent_planning import D, OK, _pairs, _roles
from test_handoff_neutral_fixture import NEUTRAL
from test_handoff_workbench import bench, _path, _run


@pytest.fixture
def arm(bench, monkeypatch):
    _model(monkeypatch, bench, _roles(), _pairs(4), OK)
    job = _run(bench, example='neutral', use_agent=True)
    return _draft(bench, job), _path(bench, job).parent / 'input'


def _preview(design, root, drafts=None):
    sheet = prepare_review(design, root)
    variant, = build_motion_preview(sheet, design, root, observe=True, drafts=drafts)['variants']
    assert reviewable(variant), variant['error']
    assert all(m['returned_to_initial'] for m in variant['measurements'].values())
    return variant


def test_lock_first_joint_removes_only_its_binding_and_keeps_the_turntable_stationary(arm, tmp_path):
    source, root = arm
    source['joints'][1].update(q_init=5, zero=2, limits=[-30, 30])
    original = deepcopy(source)
    locked = lock_joints(source, [(D, 'J1')], root=root)
    assert source == original
    assert locked['joints'] == source['joints'][1:]
    assert [test['joint'] for test in locked['checks']] == ['J2', 'J3', 'J4']
    info, = locked['source']['motion_proposal']['devices']
    assert 'J1 已锁定' in info['basis']
    assert info['selected'] == {'J2': 'A2', 'J3': 'A3', 'J4': 'A4'}
    assert next(p for p in info['roles'] if p['id'] == 'Part003')['mode'] == 'fixed'
    drafts = tmp_path / 'drafts'
    variant = _preview(locked, root, drafts)
    assert [a['label'] for a in variant['axes']] == ['J2', 'J3', 'J4']
    j2 = variant['axes'][0]
    assert j2['parent'] == 'Part003' and j2['q'] == pytest.approx(5)
    assert j2['anchor'] == pytest.approx([.057, 0, .386], abs=1e-6)
    for measured in variant['measurements'].values():
        assert {D + '#Part003', D + '#Part006'} <= set(measured['observed_stationary'])
    assert D + '#Part007' in variant['measurements'][j2['check']]['observed_follows']
    dae, = drafts.rglob('*.motion_*.dae')
    assert {e.attrib['target'] for e in ET.parse(dae).findall('.//{*}bind_joint_axis')} == {
        'Part008/motion_J2.ANGLE', 'Part005/motion_J3.ANGLE', 'Part002/motion_J4.ANGLE'}
    assert (root / 'dae_lib/neutral.dae').read_bytes() == NEUTRAL.read_bytes()


@pytest.mark.parametrize('ids', [('J2',), ('J2', 'J3'), ('J4',)])
def test_lock_preserves_all_other_pivots_and_rigid_followers(arm, ids):
    source, root = arm
    before = _preview(source, root)
    locked = lock_joints(source, [(D, joint) for joint in ids], root=root)
    after = _preview(locked, root)
    original = {axis['joint']: axis for axis in before['axes']}
    assert {a['joint'] for a in after['axes']} == original.keys() - set(ids)
    for axis in after['axes']:
        old = original[axis['joint']]
        assert axis['anchor'] == pytest.approx(old['anchor'])
        assert axis['axis'] == pytest.approx(old['axis'])
        for field in ('observed_follows', 'observed_stationary'):
            assert after['measurements'][axis['check']][field] == before['measurements'][old['check']][field]
    owner = 'Part005' if ids == ('J4',) else 'Part003'
    info, = locked['source']['motion_proposal']['devices']
    roles = {part['id']: part for part in info['roles']}
    for row in source['joints']:
        if row['id'] in ids:
            for key in [row['child'], *row['followers']]:
                assert roles[key]['mode'] == 'follow' and roles[key]['owner'] == owner


def test_locked_cover_stays_fixed_even_when_nested_under_an_active_link(arm):
    source, root = arm
    # Mechanical ownership was corrected by a reviewer: the DAE still nests
    # this cover under Part008, but it belongs to the turntable.
    first, second = source['joints'][:2]
    first['followers'].append(second['followers'].pop())
    locked = lock_joints(source, [(D, 'J1')], root=root)
    assert locked['joints'][0]['fixed_parts'] == ['Part007']
    measured = _preview(locked, root)['measurements']
    assert all(D + '#Part007' in m['observed_stationary'] for m in measured.values())
    twice = lock_joints(locked, [(D, 'J2')], root=root)
    assert twice['source']['motion_proposal']['devices'][0]['locked'] == ['J1', 'J2']
    assert [a['joint'] for a in _preview(twice, root)['axes']] == ['J3', 'J4']


def test_reject_unresolvable_locks_without_changing_source(arm):
    source, root = arm
    original = deepcopy(source)
    with pytest.raises(SceneError, match='不存在'):
        lock_joints(source, [(D, 'J1'), (D, 'J8')], root=root)
    with pytest.raises(SceneError, match='保留'):
        lock_joints(source, [(D, j['id']) for j in source['joints']], root=root)
    with pytest.raises(SceneError, match='静态 DAE'):
        lock_joints(dict(source, source={}), [(D, 'J1')], root=root)
    assert source == original

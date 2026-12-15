"""Typed parameter edits must preserve the imported pose and independent evidence."""
from copy import deepcopy

import pytest

from src.agent.scene_agent.assembly_handoff import build_handoff
from src.agent.scene_agent.common import SceneError, read_json
from src.agent.scene_agent.handoff_feedback import revise_parameters, revise_source
from src.agent.scene_agent.handoff_input import stage_input
from src.agent.scene_agent.handoff_motion import joints_of, load_devices
from test_assembly_handoff import _approve, inputs
from test_handoff_workbench import _decisions, _get, _path, _run, bench


def _edit(**values):
    return dict(dict(kind='parameters', device='device_01', joint='J1', limits=[-30, 30],
                     q_init=5, delta=10), **values)


def test_typed_revision_rebuilds_dae_and_preserves_the_old_task(bench, tmp_path):
    initial = _run(bench, example='static')
    before = _get(bench, initial, 0)
    options = dict(device='device_01', joint='J1', feedback='J1 参数调整')
    rejected = _run(bench, 'revise', initial, edit=_edit(device='other'), **options)
    assert rejected['revision'] == 1 and '不一致' in rejected['message']
    rejected = _run(bench, 'revise', initial, edit=_edit(delta=30), **options)
    assert rejected['revision'] == 1 and '超限' in rejected['message']
    updated = _run(bench, 'revise', initial, edit=_edit(), **options)
    assert updated['phase'] == 'pending' and updated['revision'] == 2, updated['message']
    assert not updated['versions'][-1]['confirmed'] and _get(bench, initial, 0) == before
    source = read_json(_path(bench, updated)/'index.json')
    assert source['source']['parameter_edits'] == [
        dict(device='device_01', joint='J1', fields=['limits', 'q_init'])]
    assert source['checks'][0]['delta'] == 10
    assert source['joints'][0]['zero'] == 0
    ok = _run(bench, 'confirm', updated, decisions=_decisions(bench, updated))
    assert ok['phase'] == 'confirmed', ok['message']
    file = tmp_path/'reimport.dae'
    file.write_bytes(_get(bench, ok, 1))
    bound, root = stage_input(tmp_path/'reimport', path=str(file))
    _, scenes = load_devices(root, bound['devices'])
    row, = joints_of(scenes).values()
    assert row['q_init'] == pytest.approx(5) and row['limits'] == pytest.approx([-30, 30])
    assert row['zero'] == 0
    with pytest.raises(SceneError, match='仅可修改演示'):
        revise_parameters(bound, root, _edit(joint=row['id']))
    changed, _ = revise_parameters(bound, root, dict(kind='parameters', device=row['device'],
                                                     joint=row['id'], delta=-7.25))
    assert changed['checks'][0]['delta'] == -7.25 and not changed['joints']
    assert 'parameter_edits' not in changed['source']


def test_select_same_named_axis_on_second_device_keep_all_other_checks(inputs):
    source, root, out = inputs
    source['joints'][0].pop('alternatives')
    before = deepcopy(source)
    proposed, _ = revise_parameters(source, root, _edit(device='B', check='moveB',
                                                        limits=[-25, 125], q_init=0, delta=-25))
    assert source == before
    assert proposed['joints'][0] == source['joints'][0]
    assert proposed['joints'][1]['zero'] == -5
    assert proposed['checks'] == [source['checks'][0], dict(source['checks'][1], delta=-25)]
    assert build_handoff(proposed, root, out, _approve(proposed, root))['passed']
    assert [(j['q_init'], j['zero']) for j in read_json(out/'validation/initial_pose.json')['joints']] == [
        (25, -5), (0, -5)]
    with pytest.raises(SceneError, match='运动检查'):
        revise_parameters(source, root, _edit(device='B', check='moveA'))
    with pytest.raises(SceneError, match='增量'):
        revise_parameters(source, root, _edit(device='B', delta=.01))


@pytest.mark.parametrize('invalid', [
    {'delta': True}, {'q_init': False}, {'q_init': None}, {'limits': [-5, '5']},
    {'limits': [0, 0]}, {'limits': [1]}, {'limits': [5, -5]}, {'limits': [0, float('inf')]},
    {'q_init': 31, 'delta': -10}, {'delta': -36}, {'delta': 0}, {'delta': .001},
    {'delta': float('nan')}, {'delta': 10**400}, {'limits': [-30, float('nan')]},
    {'axis': [0, 0, -1]}, {'unit': 'mm'}, {'joint': 'J2'}, {'device': None},
])
def test_reject_malformed_ranges_and_unauthorized_changes(tmp_path, invalid):
    source, root = stage_input(tmp_path, example='static')
    before = deepcopy(source)
    with pytest.raises(SceneError):
        revise_parameters(source, root, _edit(**invalid))
    assert source == before


def test_limits_apply_to_every_check_and_continuous_axes_are_read_only(tmp_path):
    source, root = stage_input(tmp_path, example='static')
    source['checks'].append(dict(source['checks'][0], id='second', delta=-45))
    with pytest.raises(SceneError, match='运动检查'):
        revise_parameters(source, root, _edit())
    with pytest.raises(SceneError, match='超限'):
        revise_parameters(source, root, _edit(check='demo_rotation'))
    source['joints'][0].update(continuous=True, turn_convention='不折返')
    with pytest.raises(SceneError, match='仅可修改演示'):
        revise_parameters(source, root, _edit(check='second'))
    revised, _ = revise_parameters(source, root, dict(kind='parameters', device='device_01',
                                                       joint='J1', check='second', delta=-3))
    assert revised['joints'] == source['joints']
    assert [c['delta'] for c in revised['checks']] == [45, -3]


def test_origin_tracks_actual_parameter_changes_across_text_and_panel(tmp_path):
    source, root = stage_input(tmp_path, example='static')
    source, _ = revise_source(source, root, 'J1 初始读数 10 度')
    assert source['source']['parameter_edits'][0]['fields'] == ['q_init']
    trial, _ = revise_parameters(source, root, _edit(q_init=10.000000000000002, limits=[-90, 90]))
    assert trial['joints'] == source['joints']
    assert trial['source'] == source['source']
    revised, _ = revise_parameters(trial, root, _edit(q_init=10))
    assert revised['source']['parameter_edits'] == [
        dict(device='device_01', joint='J1', fields=['limits', 'q_init'])]

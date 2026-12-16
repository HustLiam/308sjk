"""B infers a trial chain only from local static visual nodes and their meshes."""
from copy import deepcopy
import json
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from src.agent.scene_agent import dae_joint_evidence
from src.agent.scene_agent.dae_joint_evidence import _axis_pairs, collect_evidence
from src.agent.scene_agent.handoff_input import _turntable, stage_input


def test_nested_chain_uses_parent_frames_and_preserves_followers(tmp_path):
    arm = Path(__file__).resolve().parents[1] / 'examples/robotcell/static_linkage/arm.dae'
    source, root = stage_input(tmp_path, path=str(arm))
    original = deepcopy(source)
    packet, = collect_evidence(source, root)
    assert source == original
    json.dumps(packet, allow_nan=False)
    rows = packet['proposals']
    assert [r['id'] for r in rows] == ['J1', 'J2', 'J3', 'J4']
    assert [r['parent'] for r in rows] == ['base'] + [r['child'] for r in rows[:-1]]
    assert [r['followers'] for r in rows] == [[], ['upper_cover'], ['forearm_cover'], ['flange']]
    np.testing.assert_allclose([r['axis'] for r in rows], [[0, 0, 1]] + [[0, 1, 0]] * 3, atol=1e-6)
    np.testing.assert_allclose([r['origin_m'] for r in rows],
        [[0, 0, .147], [.057, 0, .239], [-.241, 0, .600], [.657, 0, -.099]], atol=1e-6)
    assert all(r['q_init'] == r['zero'] == 0 and r['limits'] == [-15, 15] for r in rows)
    assert '仿真' in packet['basis']
    source['joints'] = rows
    assert collect_evidence(source, root) == []


def test_anonymous_geometry_keeps_four_interfaces_and_flange_without_guessing_motion(tmp_path):
    arm = Path(__file__).resolve().parents[1] / 'examples/robotcell/static_linkage/neutral.dae'
    source, root = stage_input(tmp_path, path=str(arm))
    packet, = collect_evidence(source, root)
    assert not packet['proposals'] and not packet['axis_pairs_truncated']
    encoded = json.dumps(packet, allow_nan=False)
    assert not any(name in encoded for name in ('base', 'turntable', 'forearm', 'wrist', 'flange'))
    pairs = packet['axis_pairs']
    assert [(p['id'], p['line_id']) for p in pairs] == [(f'A{i}', f'L{i}') for i in range(1, 6)]
    assert [(p['a'], p['b']) for p in pairs] == [
        ('Part006', 'Part003'), ('Part003', 'Part008'), ('Part008', 'Part005'),
        ('Part005', 'Part002'), ('Part002', 'Part004')]
    assert all(p['nested'] and p['gap_m'] == 0 and p['radius_m'] > 0 for p in pairs)
    np.testing.assert_allclose([p['axis'] for p in pairs], [[0, 0, 1]] + [[0, 1, 0]] * 3 + [[0, 0, 1]])
    np.testing.assert_allclose([p['origin_m'] for p in pairs],
        [[0, 0, .147], [.057, 0, .386], [-.184, 0, .986], [.473, 0, .887], [.494, -.072, .710]], atol=1e-6)


def test_pairs_merge_opposite_duplicate_rings_but_keep_parallel_axes(monkeypatch):
    def part(ident, z, sign):
        return dict(id=ident, parent=None, has_geometry=True, position_m=[0, 0, z],
                    bounds_m=[[-.1, -.1, z], [.5, .1, z+.1]],
                    rings=[dict(axis=[0, 0, sign], center_m=[x, 0, z], radius_m=.1)
                           for x in (0, 0, .4)])
    nodes = {'p': part('p', 0, -1), 'q': part('q', .12, 1), 'far': part('far', 1, 1)}
    pairs, truncated = _axis_pairs(nodes)
    assert not truncated
    assert [(p['a'], p['b'], p['line_id']) for p in pairs] == [('p', 'q', 'L1'), ('p', 'q', 'L2')]
    assert all(p['axis'] == [0, 0, 1] and p['gap_m'] == pytest.approx(.02) for p in pairs)
    monkeypatch.setattr(dae_joint_evidence, '_MAX_AXIS_PAIRS', 1)
    assert _axis_pairs(nodes) == (pairs[:1], True)


def _assembly(folder, x=0, extra='', nested=''):
    """A device in mm, with a tilted base and parts in a separate static file."""
    lib = folder / 'dae_lib'
    lib.mkdir()
    _turntable(lib / 'shapes.dae')
    # The assembly supplies the placements. The referenced CAD parts are local.
    shapes = ET.parse(lib / 'shapes.dae')
    for offset in shapes.findall('.//{*}translate'):
        offset.text = '0 0 0'
    shapes.write(lib / 'shapes.dae', encoding='utf-8')
    (lib / 'unit.dae').write_text(f'''
    <COLLADA xmlns="http://www.collada.org/2008/03/COLLADASchema" version="1.5.0">
      <asset><unit meter="0.001"/><up_axis>Z_UP</up_axis></asset>
      <library_visual_scenes><visual_scene id="visual">
        <node id="machine"><translate>500 430 40</translate><rotate>1 0 0 30</rotate>
          <node id="ground"><instance_node url="shapes.dae#base"/></node>
          <node id="J1"><translate>{x} 0 120</translate>{nested}<instance_node url="shapes.dae#turntable"/></node>
          <node id="cap"><translate>0 0 169</translate><instance_node url="shapes.dae#pointer"/></node>
          {extra}
        </node>
      </visual_scene></library_visual_scenes>
      <scene><instance_visual_scene url="#visual"/></scene>
    </COLLADA>''', encoding='utf-8')
    return dict(id='D', name='unit', parent_id='station', role='device',
                local=np.eye(4).tolist(), uri='dae_lib/unit.dae#machine')


def test_index_keeps_external_shapes_on_local_links(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    index = dict(station=dict(id='station', name='factory'), devices=[_assembly(tmp_path)])
    Path('index.json').write_text(json.dumps(index), encoding='utf-8')
    source, root = stage_input(tmp_path / 'task', path='index.json')
    packet, = collect_evidence(source, root)
    nodes = {n['id']: n for n in packet['nodes']}
    assert set(nodes) == {'machine', 'ground', 'J1', 'cap'}
    assert nodes['J1']['parent'] == 'machine' and nodes['J1']['has_geometry']
    assert nodes['ground']['position_m'] == pytest.approx([.5, .43, .04])
    assert nodes['J1']['rings'][0]['axis'] == pytest.approx([0, -.5, np.sqrt(.75)])
    pairs = packet['axis_pairs']
    assert [(p['a'], p['b']) for p in pairs] == [('ground', 'J1'), ('ground', 'cap'), ('J1', 'cap')]
    direction = np.array([0, -.5, np.sqrt(.75)])
    assert all(not p['nested'] and p['line_id'] == 'L1' and p['axis'] == pytest.approx(direction) for p in pairs)
    assert pairs[0]['origin_m'] == pytest.approx([.5, .43, .04] + .12 * direction)
    row, = packet['proposals']
    assert '缺少' not in packet['basis']
    assert row['id'] not in nodes and row['device'] == 'D'
    assert (row['parent'], row['child'], row['followers']) == ('ground', 'J1', ['cap'])
    assert row['origin_m'] == pytest.approx([0, 0, .12])
    assert row['axis'] == pytest.approx([0, 0, 1])


def test_neighbour_limit_does_not_truncate_local_chain(tmp_path, monkeypatch):
    monkeypatch.setattr(dae_joint_evidence, '_MAX_NEIGHBOURS', 1)
    packet, = collect_evidence(dict(devices=[_assembly(tmp_path)]), tmp_path)
    assert packet['axis_pairs_truncated'] and len(packet['axis_pairs']) == 1
    row, = packet['proposals']
    assert (row['parent'], row['child'], row['followers']) == ('ground', 'J1', ['cap'])


@pytest.mark.parametrize('offset,extra', [
    (25, ''),
    (0, '<node id="turntable"><translate>0 0 120</translate><instance_node url="shapes.dae#turntable"/></node>'),
])
def test_no_guess_from_names_or_ambiguous_matches(tmp_path, offset, extra):
    device = _assembly(tmp_path, offset, extra)
    packet, = collect_evidence(dict(devices=[device]), tmp_path)
    assert packet['nodes'] and packet['basis'] and not packet['proposals']
    if offset:
        assert all('J1' not in (p['a'], p['b']) for p in packet['axis_pairs'])


@pytest.mark.parametrize('name,x,follows', [
    ('J1J2连接', 0, True), ('axis01-axis02_coupler', 0, True),
    ('J1-J2_connector', 15, False), ('J1J3连接', 0, False),
])
def test_connector_inside_housing_requires_both_name_and_shared_axis(tmp_path, name, x, follows):
    # The shaft overlaps the fixed housing much more than the turning plate.
    shaft = f'''<node id="shaft" name="{name}"><translate>{x} 0 90</translate>
        <instance_node url="shapes.dae#pointer"/></node>'''
    next_link = '<node id="J2"><translate>0 0 49</translate><instance_node url="shapes.dae#pointer"/></node>'
    device = _assembly(tmp_path, extra=shaft, nested=next_link)
    packet, = collect_evidence(dict(devices=[device]), tmp_path)
    first, second = packet['proposals']
    assert ('shaft' in first['followers']) is follows
    assert 'shaft' not in second['followers']
    assert name in packet['basis']

"""A blind static input. The correspondence with the named assembly lives here only."""
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import numpy as np

from src.agent.scene_agent.collada_import import ColladaImporter
from src.agent.scene_agent.dae_motion_writer import write_device_motion
from src.agent.scene_agent.handoff_input import stage_input
from src.agent.scene_agent.handoff_motion import joints_of, load_devices
from src.agent.scene_agent.resources import PackageResources


NEUTRAL = Path(__file__).resolve().parents[1] / 'examples/robotcell/static_linkage/neutral.dae'
PART_IDS = {
    'arm': 'Root',
    'base': 'Part006',
    'J1_turntable': 'Part003',
    'J2_upper_arm': 'Part008',
    'upper_cover': 'Part007',
    'J3_forearm': 'Part005',
    'forearm_cover': 'Part001',
    'J4_wrist': 'Part002',
    'flange': 'Part004',
}


def _read(path):
    reader = ColladaImporter(PackageResources(path.parent))
    nodes = reader.scene(path, path.name)
    assert not reader.issues
    for node in nodes:
        key = node['parent']
        node['parent_source_id'] = None if key is None else nodes[int(key)]['source_id']
    return {node['source_id']: node for node in nodes}, reader.meshes


def test_numbered_fixture_is_standalone_with_no_semantic_or_motion_hints(tmp_path):
    path = tmp_path / 'input.dae'
    path.write_bytes(NEUTRAL.read_bytes())
    raw = path.read_text(encoding='utf-8')
    assert not re.search(r'<!--|robot|arm|base|turntable|cover|wrist|flange|J\d|[\u4e00-\u9fff]', raw, re.I)
    doc = ET.fromstring(raw)
    assert [n.tag.split('}')[-1] for n in doc] == [
        'asset', 'library_effects', 'library_materials', 'library_geometries',
        'library_visual_scenes', 'scene',
    ]
    assert doc.find('.//{*}extra') is None
    assert doc.find('.//{*}contributor') is None
    for element in doc.iter():
        for key, value in element.attrib.items():
            if key in ('id', 'name', 'sid', 'symbol', 'material', 'url', 'source', 'target'):
                assert re.fullmatch(r'#?(?:Root|Scene|Part00[1-8]|[GPAV]00[1-8]|[MES][1-4]|common|meter|[XYZ])', value)
    source, root = stage_input(tmp_path / 'job', path=str(path))
    resources, scenes = load_devices(root, source['devices'])
    assert set(resources.records) == {'dae_lib/input.dae'}
    assert not source['joints'] and not source['checks'] and not joints_of(scenes)
    assert not source['pairs'] and not source['ports']
    assert (root / 'dae_lib/input.dae').read_bytes() == path.read_bytes()


def test_numbered_fixture_preserves_parts_parents_and_bind_poses():
    original, meshes = _read(NEUTRAL.with_name('arm.dae'))
    neutral, anonymous_meshes = _read(NEUTRAL)
    nodes = {'assembly': 'Scene', **PART_IDS}
    assert set(original) == set(nodes)
    assert set(neutral) == set(nodes.values())
    for key, ident in nodes.items():
        a, b = original[key], neutral[ident]
        assert b['name'] == ident
        assert b['parent_source_id'] == nodes.get(a['parent_source_id'])
        np.testing.assert_array_equal(a['world'], b['world'])
        if key in {'assembly', 'arm'}:
            assert not a['meshes'] and not b['meshes']
            continue
        original_mesh, = a['meshes']
        anonymous_mesh, = b['meshes']
        for field in ('vertices', 'faces'):
            np.testing.assert_array_equal(meshes[original_mesh][field], anonymous_meshes[anonymous_mesh][field])


def test_numbered_links_support_the_same_four_joint_bindings(tmp_path):
    before, _ = _read(NEUTRAL)
    chain = ['base', 'J1_turntable', 'J2_upper_arm', 'J3_forearm', 'J4_wrist']
    extras = [[], ['upper_cover'], ['forearm_cover'], ['flange']]
    rows = []
    for n, (parent, child, followers) in enumerate(zip(chain, chain[1:], extras), 1):
        moving = PART_IDS[child]
        rows.append(dict(id=f'J{n}', kind='revolute', unit='deg', parent=PART_IDS[parent],
                         child=moving, followers=[PART_IDS[f] for f in followers],
                         axis=[0, 0, 1] if n == 1 else [0, 1, 0],
                         origin_m=before[moving]['local'][:3, 3].tolist(),
                         limits=[-15, 15], q_init=0, zero=0))
    target = write_device_motion(NEUTRAL, tmp_path / 'bound.dae', rows)
    after, _ = _read(target)
    assert after.keys() == before.keys()
    for key, node in after.items():
        np.testing.assert_allclose(node['world'], before[key]['world'], atol=1e-12)
    for row in rows:
        assert after[row['child']]['joint']['source_id'] == row['id']
        for follower in row['followers']:
            assert after[follower]['parent_source_id'] == row['child']

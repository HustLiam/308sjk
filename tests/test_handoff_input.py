"""B's new input boundary keeps static geometry immutable and portable."""
from copy import deepcopy
import json
import xml.etree.ElementTree as ET

import pytest

from src.agent.scene_agent.assembly_handoff import build_handoff
from src.agent.scene_agent.common import SceneError
from src.agent.scene_agent.handoff_input import stage_input
from src.agent.scene_agent.handoff_motion import joints_of, load_devices, verify_motion
from src.agent.scene_agent.handoff_review import prepare_review


@pytest.fixture
def demo(tmp_path):
    source, root = stage_input(tmp_path / 'demo', example='static')
    return source, root, root / 'dae_lib/turntable.dae'


def _build(source, root, out):
    sheet = prepare_review(source, root)
    for row in sheet['candidates']:
        row['choice'] = 1
    assert build_handoff(source, root, out, sheet)['passed']
    return verify_motion(out)['results']


def test_static_demo_binds_copy_and_can_reimport_joint(tmp_path, demo):
    source, root, dae = demo
    before = dae.read_bytes()
    assert not joints_of(load_devices(root, source['devices'])[1])
    out = tmp_path / 'built'
    result, = _build(source, root, out)
    assert result['measurements']['device_01#pointer']['change']['rotation_deg'] == pytest.approx(45.)
    assert result['measurements']['device_01#workpiece']['change']['rotation_deg'] == pytest.approx(0.)
    assert before == dae.read_bytes()
    generated, = (out / 'dae_lib').glob('*.motion_*.dae')
    back, new_root = stage_input(tmp_path / 'again', path=generated)
    assert not back['joints'] and back['checks'][0]['joint'] == 'J1'
    assert (new_root / 'dae_lib' / generated.name).read_bytes() == generated.read_bytes()
    assert _build(back, new_root, tmp_path / 'replay')[0]['returned_to_initial']


def test_bare_static_then_attach_motion_file(tmp_path, demo):
    source, _, dae = demo
    raw, _ = stage_input(tmp_path / 'bare', path=dae)
    assert raw['joints'] == raw['checks'] == []
    motion = tmp_path / 'motion.json'
    joint = deepcopy(source['joints'][0])
    joint.pop('device')
    joint.update(limits=[-5, 0])
    motion.write_text(json.dumps(dict(joints=[joint])), encoding='utf-8-sig')
    loaded, root = stage_input(tmp_path / 'with_motion', path=str(dae), joint_path=str(motion))
    assert loaded['joints'][0]['device'] == 'device_01'
    assert loaded['checks'][0]['delta'] == -5
    result = _build(loaded, root, tmp_path / 'output')[0]
    assert result['target'] == -5
    assert result['measurements']['device_01#pointer']['expected'] == 'follows'


def test_multiple_roots_and_external_geometry_are_staged_without_other_files(tmp_path, demo):
    _, _, dae = demo
    extra = dae.parent / '外壳 1.dae'
    extra.write_bytes(dae.read_bytes())
    (dae.parent / 'unrelated.dae').write_text('unrelated')
    tree = ET.parse(dae)
    visual = tree.find('./{*}library_visual_scenes/{*}visual_scene')
    node = visual.find('./{*}node')
    node.remove(node.find('./{*}node[@id="base"]'))
    visual.append(ET.Element(node.tag, name='second'))
    prefix = node.tag[:-4]
    ET.SubElement(visual[-1], prefix+'instance_geometry', url='外壳%201.dae#base_mesh')
    tree.write(dae, encoding='utf-8')
    before = dae.read_bytes()
    source, root = stage_input(tmp_path / 'staged', path=dae)
    assert dae.read_bytes() == before
    assert source['source']['normalized_nodes']
    assert {f.name for f in (root / 'dae_lib').iterdir()} == {dae.name, extra.name}
    _, scenes = load_devices(root, source['devices'])
    assert sum(bool(row['meshes']) for row in scenes['device_01'].values()) == 4


def test_index_preserves_independent_expectations_and_relative_references(tmp_path, demo):
    source, folder, dae = demo
    index = folder / 'index.json'
    index.write_text(json.dumps(source), encoding='utf-8')
    staged, root = stage_input(tmp_path / 'batch', path=index)
    assert source['checks'] == staged['checks']
    assert source['devices'] == staged['devices']
    dae.write_text('source changed')
    assert _build(staged, root, tmp_path / 'result')[0]['passed']


@pytest.mark.parametrize('url', ['../parts.dae#node', '%2e%2e/parts.dae#node',
                                 'file:///x.dae#x', 'https://invalid.example/p.dae#a', 'x.txt#node'])
def test_refuse_unsafe_dependency(tmp_path, demo, url):
    _, _, dae = demo
    (dae.parent / 'x.txt').write_text('not DAE')
    dae.write_text(dae.read_text(encoding='utf-8').replace('#base_mesh', url), encoding='utf-8')
    with pytest.raises(SceneError, match='DAE'):
        stage_input(tmp_path / 'bad', path=dae)


def test_invalid_sources_do_not_fall_back_to_example(tmp_path, demo):
    _, _, dae = demo
    with pytest.raises(SceneError):
        stage_input(tmp_path / 'unknown', example='unknown')
    with pytest.raises(SceneError):
        stage_input(tmp_path / 'ambiguous', example='static', path=dae)
    invalid = tmp_path / 'input.json'
    invalid.write_text('{"devices":[],"devices":[]}')
    with pytest.raises(SceneError, match='同名'):
        stage_input(tmp_path / 'dup', path=invalid)
    invalid.write_text('{"devices":[]}')
    with pytest.raises(SceneError, match='index.json'):
        stage_input(tmp_path / 'bad', path=invalid)

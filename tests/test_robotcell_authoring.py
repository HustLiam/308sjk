import hashlib
import io
import json
from pathlib import Path
import zipfile

import pytest

from src.agent.scene_agent.package_import import import_package
from src.agent.scene_agent.package_web import source_bundle
from src.agent.scene_agent.robotcell_aml import read_position_io
from src.agent.scene_agent.robotcell_authoring import AuthoringClarification, propose_test_io
from src.agent.scene_agent.robotcell_workflow import build_robotcell_task


ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / 'AML_RobotCell_en_public' / 'AML_RobotCell_en' / 'AmlDocument.aml'
ARM = 'AF138E59-0000-17AC-556E-B124000031B5'
J1 = 'KR240R2700prime_010RB_100_KR240R2700prime__Joint_1'


class Review:
    called = False

    def chat_completions(self, payload):
        self.called = True
        facts = json.loads(payload['messages'][-1]['content'])
        signals = [point['name'] for point in facts['io_list'] if point['role'] in ('target', 'actual')]
        result = {'status': 'ready', 'summary': '准备所选关节位置 IO。', 'signals': signals, 'questions': []}
        return {'choices': [{'message': {'content': json.dumps(result, ensure_ascii=False)}}]}


@pytest.fixture
def articulated_model(tmp_path):
    model = tmp_path / 'vendor_lib' / 'mechanism.dae'
    model.parent.mkdir()
    model.write_text('''<COLLADA version="1.5.0">
<asset><unit meter="1"/><up_axis>Z_UP</up_axis></asset>
<library_geometries><geometry id="shape"><mesh>
  <source id="positions"><float_array id="data">0 0 0 .1 0 0 0 .1 0 0 0 .1</float_array>
    <technique_common><accessor source="#data" count="4" stride="3"/></technique_common></source>
  <vertices id="vertices"><input semantic="POSITION" source="#positions"/></vertices>
  <triangles count="4"><input semantic="VERTEX" source="#vertices" offset="0"/>
    <p>0 2 1 0 1 3 0 3 2 1 2 3</p></triangles>
</mesh></geometry></library_geometries>
<library_visual_scenes><visual_scene id="visual"><node id="base" name="Fixture Robot">
  <instance_geometry url="#shape"/>
  <node id="moving"><translate>0 0 .2</translate><instance_geometry url="#shape"/></node>
</node></visual_scene></library_visual_scenes>
<library_joints><joint id="joint_1"><revolute><axis>0 0 1</axis>
  <limits><min>-90</min><max>90</max></limits></revolute></joint></library_joints>
<library_kinematics_models><kinematics_model id="kin"><technique_common>
  <instance_joint sid="turn" url="#joint_1"/>
  <link name="base"><attachment_full joint="kin/turn"><link name="moving"/></attachment_full></link>
</technique_common></kinematics_model></library_kinematics_models>
<library_kinematics_scenes><kinematics_scene id="motion">
  <newparam sid="signal"><SIDREF>motion/kin/turn/axis</SIDREF></newparam>
  <newparam sid="initial"><float>12</float></newparam>
</kinematics_scene></library_kinematics_scenes>
<scene><instance_visual_scene url="#visual"/><instance_kinematics_scene url="#motion">
  <bind_kinematics_model node="base"/>
  <bind_joint_axis target="moving/axis"><axis><param>signal</param></axis>
    <value><param>initial</param></value></bind_joint_axis>
</instance_kinematics_scene></scene>
</COLLADA>''', encoding='utf-8')
    return model


def manual_mapping():
    common = {'component_id': 'manual-device', 'type': 'INT'}
    joint = {'source_file': 'vendor_lib/mechanism.dae', 'source_id': 'joint_1', 'deg_per_count': .02}
    return {'io_list': [
        {'name': 'manual_target', 'role': 'target', 'dir': 'output', 'address': '%QW101', **common, **joint},
        {'name': 'manual_actual', 'role': 'actual', 'dir': 'input', 'address': '%QW114', **common, **joint},
        {'name': 'manual_enable', 'role': 'enable', 'dir': 'output', 'address': '%QW109', **common},
        {'name': 'manual_counter', 'role': 'feedback_sequence', 'dir': 'input', 'address': '%QW119', **common},
    ]}


@pytest.mark.parametrize('manual', [False, True])
def test_articulated_dae_builds_native_scene_and_exact_embedded_io(articulated_model, tmp_path, manual):
    folder = tmp_path/'task'
    mapping = manual_mapping() if manual else None
    model_bytes = articulated_model.read_bytes()
    reviewer = Review()

    result = build_robotcell_task(None, mapping, None, folder, model_path=articulated_model, client=reviewer)

    assert result['review']['ok'] and reviewer.called, result['review']
    assert result['review']['io_origin'] == ('manual' if manual else 'isolated_test_generated')
    report = result['report']
    assert report['schema_validation']['status'] == 'passed'
    assert report['assembly']['actual_joints'] == 1 and report['assembly']['actual_geoms'] == 2
    assert report['assembly']['robotcell_io']['status'] == 'bound'
    assert report['simulation_acceptance'] == 'blocked' and report['model_frozen'] is False
    source = 'robotcell.io.json' if manual else 'robotcell.io.generated.json'
    assert read_position_io(folder/'standard.aml') == json.loads((folder/source).read_text(encoding='utf-8'))
    assert [point['source_id'] for point in read_position_io(folder/'standard.aml')['io_list'][:2]] == ['joint_1'] * 2
    assert articulated_model.read_bytes() == model_bytes
    assert (folder / 'imported_scene' / 'source' /
            ('vendor_lib/mechanism.dae' if manual else 'mechanism.dae')).read_bytes() == model_bytes

    extracted = tmp_path/'extracted'
    with zipfile.ZipFile(io.BytesIO(source_bundle(folder, 'imported_scene', report))) as archive:
        inventory = json.loads(archive.read('source_package.json'))
        assert inventory['aml'] == 'source/standard.aml'
        assert archive.read(inventory['aml']) == (folder/'standard.aml').read_bytes()
        assert json.loads(archive.read('io_list.json')) == read_position_io(folder/'standard.aml')
        assert all(hashlib.sha256(archive.read('source/'+name)).hexdigest() == sha
                   for name, sha in inventory['files'].items())
        archive.extractall(extracted)
    reimported = import_package(extracted/inventory['aml'], tmp_path/'reimported')
    assert reimported['schema_validation']['status'] == 'passed'
    assert reimported['source']['sha256'] == report['source']['sha256']
    assert reimported['assembly']['robotcell_io']['status'] == 'bound'


def test_raw_aml_synthesizes_signed_test_addresses_from_exact_source_joint():
    mapping, evidence = propose_test_io(RAW, '核对所选机器人的位置 IO', selected_component=ARM, joint_ids=[J1])

    points = mapping['io_list']
    assert len(points) == 4
    assert [p['role'] for p in points] == ['target', 'actual', 'enable', 'feedback_sequence']
    assert len({p['address'] for p in points}) == 4 and all(p['address'] != '%QW20' for p in points)
    assert points[0]['source_id'] == points[1]['source_id'] == J1
    assert evidence['selected_joints'][0]['initial_deg'] == pytest.approx(17.586)


def test_ambiguous_real_short_name_lists_arm_and_cabinet_instead_of_deciding():
    with pytest.raises(AuthoringClarification, match='多个') as info:
        propose_test_io(RAW, '验证 010RB_100 的位置 IO')
    choices = info.value.candidates
    assert any(item['component_id'] == ARM for item in choices)
    assert any(item['joints'][0]['source_file'].endswith('KRC4_Robotersteuerschrank_Product.dae') for item in choices)


def test_no_declared_joint_initial_never_produces_standard_aml(articulated_model, tmp_path):
    folder = tmp_path/'task'
    source = articulated_model.read_text(encoding='utf-8')
    articulated_model.write_text(source.replace('<value><param>initial</param></value>', ''), encoding='utf-8')
    reviewer = Review()

    result = build_robotcell_task(None, None, None, folder, model_path=articulated_model, client=reviewer)

    assert result['review']['status'] == 'needs_clarification'
    assert result['review']['questions'] and not reviewer.called
    assert not (folder/'standard.aml').exists() and result['report'] is None

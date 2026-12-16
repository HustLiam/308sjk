"""The motion writer must preserve A's static pose and move the right bodies."""

import json
import xml.etree.ElementTree as ET

import mujoco
import numpy as np
import pytest

from src.agent.scene_agent.collada_import import ColladaImporter, transforms
from src.agent.scene_agent.common import SceneError
from src.agent.scene_agent.dae_motion_writer import write_device_motion
from src.agent.scene_agent.package_import import import_package
from src.agent.scene_agent.resources import PackageResources


@pytest.fixture
def device(tmp_path):
    package = tmp_path / 'source'
    package.mkdir()
    source = package / 'device.dae'
    source.write_text('''<COLLADA xmlns="http://www.collada.org/2008/03/COLLADASchema" version="1.5.0">
<asset><unit meter="0.001"/><up_axis>Z_UP</up_axis></asset>
<library_geometries><geometry id="shape"><mesh>
 <source id="pos"><float_array id="arr">0 0 0 30 0 0 0 30 0 0 0 30</float_array>
  <technique_common><accessor source="#arr" count="4" stride="3"/></technique_common></source>
 <vertices id="v"><input semantic="POSITION" source="#pos"/></vertices>
 <triangles count="4"><input semantic="VERTEX" source="#v"/><p>0 2 1 0 1 3 0 3 2 1 2 3</p></triangles>
</mesh></geometry></library_geometries>
<library_nodes><node id="base"><translate>100 200 300</translate><rotate>0 0 1 90</rotate>
 <instance_geometry url="#shape"/></node></library_nodes>
<library_visual_scenes>
 <visual_scene id="inactive"><node id="unused"/></visual_scene>
 <visual_scene id="active"><node id="assembly">
  <instance_node url="#base"/>
  <node id="arm"><translate>100 400 300</translate><rotate>0 0 1 90</rotate><instance_geometry url="#shape"/></node>
  <node id="carriage"><translate sid="cad">-100 400 300</translate><rotate>0 1 0 90</rotate>
   <instance_geometry url="#shape"/></node>
  <node id="grip"><translate>-100 500 300</translate><instance_geometry url="#shape"/></node>
  <node id="fixture"><translate>-100 900 300</translate><instance_geometry url="#shape"/></node>
 </node></visual_scene>
</library_visual_scenes>
<scene><instance_visual_scene url="#active"/></scene></COLLADA>''', encoding='utf-8')
    joints = [
        dict(id='J2', kind='prismatic', parent='arm', child='carriage', followers=['grip'],
             origin_m=[0, 0.2, 0], axis=[3, 4, 0], limits=[-10, 100], q_init=40, zero=-10, unit='mm'),
        dict(id='J1', kind='revolute', parent='base', child='arm', followers=[],
             origin_m=[0.1, 0, 0], axis=[0, 0, 2], limits=[-150, 150], q_init=30, zero=10, unit='deg'),
    ]
    return source, package/'articulated.dae', joints


def _read(path):
    importer = ColladaImporter(PackageResources(path.parent))
    nodes = importer.scene(path, path.name)
    assert not importer.issues and not importer.defaulted_joint_initials
    return {node['source_id']: node for node in nodes}


def test_motion_round_trip_and_mujoco(device, tmp_path):
    source, target, joints = device
    before = source.read_bytes()
    assert write_device_motion(source, target, joints) == target
    assert source.read_bytes() == before
    original, written = _read(source), _read(target)
    assert original.keys() == written.keys()
    for key, node in written.items():
        np.testing.assert_allclose(node['world'], original[key]['world'], atol=1e-12)
    assert written['grip']['parent'] == written['carriage']['id']
    assert written['carriage']['parent'] == written['arm']['id']
    assert written['arm']['parent'] == written['base']['id']
    root = ET.parse(target)
    assert root.find('.//{*}joint[@id="J2"]//{*}calibration').attrib == {
        'unit': 'mm', 'q_init': '40.0', 'zero': '-10.0'}
    assert root.find('.//{*}translate[@sid="cad"]').text == '-100 400 300'
    assert root.find('.//{*}instance_node').get('url') == '#base'

    aml = target.with_suffix('.aml')
    aml.write_text('''<CAEXFile SchemaVersion="2.15"><InstanceHierarchy Name="cell">
<InternalElement ID="part" Name="Part"><ExternalInterface ID="mesh" Name="Representation"
RefBaseClassPath="COLLADAInterface"><Attribute Name="refURI"><Value>articulated.dae</Value></Attribute>
<Attribute Name="refType"><Value>explicit</Value></Attribute></ExternalInterface>
</InternalElement></InstanceHierarchy></CAEXFile>''', encoding='utf-8')
    out = tmp_path/'out'
    report = import_package(aml, out)
    assert report['assembly']['compiled'] and report['assembly']['movable_joints'] == 2
    model = mujoco.MjModel.from_xml_path(str(out/'scene.xml'))
    data = mujoco.MjData(model)
    mujoco.mj_forward(model, data)
    mapping = json.loads((out/'body_mapping.json').read_text(encoding='utf-8'))['bodies']
    positions = {entry['name']: data.body(name).xpos for name, entry in mapping.items()}
    np.testing.assert_allclose(data.qpos, [np.deg2rad(30), 0.04])
    np.testing.assert_allclose(model.jnt_range, [np.deg2rad([-150, 150]), [-0.01, 0.1]])
    np.testing.assert_allclose(positions['grip'], [-0.1, 0.5, 0.3])
    data.qpos[0] += np.pi / 2
    mujoco.mj_forward(model, data)
    np.testing.assert_allclose(positions['grip'], [-0.1, 0.1, 0.3], atol=1e-8)
    data.qpos[1] += 0.05
    mujoco.mj_forward(model, data)
    np.testing.assert_allclose(positions['arm'], [0, 0.3, 0.3], atol=1e-8)
    np.testing.assert_allclose(positions['grip'], [-0.13, 0.06, 0.3], atol=1e-8)
    np.testing.assert_allclose(positions['fixture'], [-0.1, 0.9, 0.3])


def test_slide_in_metres_and_visual_binding(device):
    source, target, joints = device
    text = source.read_text().replace('meter="0.001"', 'meter="1"')
    text = text.replace('<node id="grip">', '<node id="grip"><node id="toe"/>')
    source.write_text(text, encoding='utf-8')
    write_device_motion(source, target, joints)
    nodes = _read(target)
    assert nodes['toe']['parent'] == nodes['grip']['id']
    assert nodes['carriage']['joint']['initial'] == pytest.approx(0.04)
    root = ET.parse(target)
    slide = root.find('.//{*}node[@id="carriage"]')
    before = transforms(slide, 1)
    slide.find('./{*}translate[@sid="motion_J2"]').text = '0.09 0 0'
    np.testing.assert_allclose((transforms(slide, 1)-before)[:3, 3], [0.03, 0.04, 0], atol=1e-10)


def test_existing_links_branch_and_external_instance(device):
    source, target, joints = device
    finger = source.with_name('finger.dae')
    finger.write_text('''<COLLADA xmlns="http://www.collada.org/2008/03/COLLADASchema" version="1.5.0">
<asset><unit meter="0.001"/><up_axis>Z_UP</up_axis></asset>
<library_nodes><node id="tip"><translate>0 0 15</translate></node></library_nodes>
</COLLADA>''', encoding='utf-8')
    tree = ET.parse(source)
    assembly = tree.find('.//{*}node[@id="assembly"]')
    arm = assembly.find('./{*}node[@id="arm"]')
    carriage = assembly.find('./{*}node[@id="carriage"]')
    assembly.remove(carriage)
    arm.append(carriage)
    grip = assembly.find('./{*}node[@id="grip"]')
    ET.SubElement(grip, '{http://www.collada.org/2008/03/COLLADASchema}instance_node', url='finger.dae#tip')
    tree.write(source, encoding='utf-8')
    joints.append(dict(joints[1], id='J3', child='fixture'))
    write_device_motion(source, target, joints)
    original, written = _read(source), _read(target)
    for key, node in written.items():
        np.testing.assert_allclose(node['world'], original[key]['world'], atol=1e-12)
    assert written['fixture']['joint']['source_id'] == 'J3'
    assert written['fixture']['parent'] == written['base']['id']
    assert written['tip']['parent'] == written['grip']['id']
    node = ET.parse(target).find('.//{*}node[@id="grip"]/{*}instance_node')
    assert node.get('url') == 'finger.dae#tip'


@pytest.mark.parametrize(('change', 'reason'), [
    ({'axis': [0, 0, 0]}, '轴向'), ({'axis': [0, True, 1]}, '数值'),
    ({'origin_m': [0, 1, float('inf')]}, '有限'), ({'zero': None}, '数值'),
    ({'unit': 'rad'}, '单位'), ({'limits': [10, 10]}, '限位'), ({'q_init': 151}, '越界'),
    ({'parent': 'carriage'}, '运动树'), ({'followers': ['grip']}, '重复归属'),
    ({'followers': ['assembly']}, '视觉层级存在环'), ({'child': 'unused'}, '活动场景节点'),
    ({'id': 'shape'}, 'ID'), ({'id': 'J2'}, 'ID'),
])
def test_invalid_motion_does_not_replace_output(device, change, reason):
    source, target, joints = device
    target.write_bytes(b'previous result')
    joints[1].update(change)
    with pytest.raises(SceneError, match=reason):
        write_device_motion(source, target, joints)
    assert target.read_bytes() == b'previous result'


def test_reject_overwrite_or_double_bind(device):
    source, target, joints = device
    with pytest.raises(SceneError, match='不同'):
        write_device_motion(source, source, joints)
    write_device_motion(source, target, joints)
    with pytest.raises(SceneError, match='静态'):
        write_device_motion(target, target.with_name('next.dae'), joints)


def test_continuous_turns_require_evidence_and_preserve_unwrapped_reading(device):
    source, target, joints = device
    joint = joints[1]
    joint.update(continuous=True, q_init=1110, limits=[990, 1200])
    with pytest.raises(SceneError, match='turn_convention'):
        write_device_motion(source, target, joints)
    joint.update(turn_convention='相对编码器零位连续计圈，不回绕', evidence='  ')
    with pytest.raises(SceneError, match='evidence'):
        write_device_motion(source, target, joints)
    joint.update(evidence='试验台编码器记录，3 圈 + 30°')
    write_device_motion(source, target, joints)
    info = ET.parse(target).find('.//{*}joint[@id="J1"]//{*}calibration')
    assert info.attrib == dict(unit='deg', q_init='1110.0', zero='10.0', continuous='true',
                               limits_role='test_window', turn_convention=joint['turn_convention'],
                               evidence=joint['evidence'])
    motion = _read(target)
    np.testing.assert_allclose(motion['grip']['world'], _read(source)['grip']['world'], atol=1e-12)
    axis = motion['arm']['joint']
    assert np.rad2deg(axis['initial']) == pytest.approx(1110)
    np.testing.assert_allclose(np.rad2deg(axis['range']), [990, 1200])
    joints[0].update(continuous=True)
    with pytest.raises(SceneError, match='仅转动副'):
        write_device_motion(source, target, joints)

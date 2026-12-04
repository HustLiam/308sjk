"""Station audit guards the source evidence and verifies the compiled tool motion."""
import hashlib
import xml.etree.ElementTree as ET

import mujoco
import numpy as np

from src.agent.scene_agent import robotcell_mounts as mounts
from src.agent.scene_agent.common import write_json
from src.agent.scene_agent.package_import import inspect_package


def test_documented_initial_mount_is_idempotent_and_respects_the_source_revision(tmp_path, monkeypatch):
    source = tmp_path/'original.aml'
    original = b'''<CAEXFile><InstanceHierarchy Name="Cell"><InternalElement ID="group" Name="Group">
    <InternalElement ID="arm" Name="Arm"/><InternalElement ID="plate_a" Name="PlateA"/>
    <InternalElement ID="tool" Name="Tool"/><InternalElement ID="plate_b" Name="PlateB">
    <Attribute Name="Frame"><Attribute Name="x"><Value>-0.025975</Value></Attribute></Attribute>
    </InternalElement></InternalElement></InstanceHierarchy></CAEXFile>'''
    source.write_bytes(original)
    asset = tmp_path/'mount.dae'
    asset.write_bytes(b'verified attachment asset')
    profile = tmp_path/'profile.json'
    write_json(profile, {
        'source_signature':mounts.source_signature(ET.fromstring(original).find('InstanceHierarchy')),
        'reference':{'file':'fixture-guide.pdf'}, 'aliases':{},
        'assets':{asset.name:hashlib.sha256(asset.read_bytes()).hexdigest()},
        'initial_mount':{'carrier':'plate_a', 'tool':'tool', 'tool_adapter':'plate_b',
                         'adapter_offset_m':[-.025975, 0, 0], 'reference_figure':1},
        'wrist_mounts':[{'robot':'arm', 'wrist_joint':'wrist_source', 'mounted':['tool'], 'stationary':[]}],
    })
    monkeypatch.setattr(mounts, 'PUBLIC_PROFILE', profile)

    def prepare(path):
        resources, package = inspect_package(path)
        return mounts.prepare_tool_installations(path, resources, package)

    merged, evidence = prepare(source)
    assert evidence['status'] == 'applied'
    assert len(ET.fromstring(merged).findall('.//InternalLink')) == 1
    assert source.read_bytes() == original
    derived = tmp_path/'standard.aml'
    derived.write_bytes(merged)
    repeated, evidence = prepare(derived)
    assert evidence['status'] == 'already_declared' and repeated == merged

    derived.write_bytes(merged.replace(b'<Value>-0.025975</Value>', b'<Value>-0.125975</Value>'))
    unmodified, evidence = prepare(derived)
    assert evidence['status'] == 'needs_clarification' and unmodified == derived.read_bytes()
    asset.write_bytes(b'different attachment asset')
    unmodified, evidence = prepare(source)
    assert evidence['status'] == 'needs_clarification' and asset.name in evidence['question']
    assert unmodified == original


def test_compiled_probe_distinguishes_a_mounted_tool_from_one_left_in_place():
    model = mujoco.MjModel.from_xml_string('''<mujoco><worldbody>
        <body name="wrist"><joint name="wrist_axis" range="-70 70"/><geom size=".1"/>
          <body name="mounted" pos=".2 0 0"><geom size=".1"/></body></body>
        <body name="parked" pos="1 0 0"><geom size=".1"/></body>
        </worldbody></mujoco>''')
    data = mujoco.MjData(model)
    mujoco.mj_kinematics(model, data)
    original_qpos, original_pose = data.qpos.copy(), data.xpos.copy()
    names = {'wrist':'wrist', 'mounted':'mounted', 'parked':'parked'}
    nodes = {'wrist':{'component_id':'arm', 'joint':{'locked':False, 'source_id':'wrist_source'}},
             'mounted':{}, 'parked':{}}
    manifest = {'components':[{'id':cid, 'name':cid} for cid in ('arm', 'mounted', 'parked')], 'connections':[]}
    expectations = [{'robot':'arm', 'wrist_joint':'wrist_source', 'mounted':['mounted'], 'stationary':['parked']}]
    result = mounts.audit_tool_installations(model, data, nodes, names, manifest, [], expectations)
    assert result['status'] == 'passed'
    assert [(row['component'], row['expected']) for row in result['checks']] == [('mounted','follows'), ('parked','stationary')]

    expectations[0].update(mounted=['parked'], stationary=['mounted'])
    result = mounts.audit_tool_installations(model, data, nodes, names, manifest, [], expectations)
    assert result['status'] == 'failed' and all(not row['passed'] for row in result['checks'])
    assert np.array_equal(data.qpos, original_qpos) and np.allclose(data.xpos, original_pose)


def test_tooling_inventory_lists_hardware_without_position_io(tmp_path, monkeypatch):
    profile = tmp_path/'profile.json'
    write_json(profile, {'tooling':{'dispenser':'涂胶工具', 'dock':'换枪架'}})
    monkeypatch.setattr(mounts, 'PUBLIC_PROFILE', profile)
    components = {'dispenser':{'name':'Tool'}, 'dock':{'name':'Dock'}, 'arm':{'name':'Robot'}}
    audit = {'checks':[{'component_id':'dispenser', 'passed':True, 'expected':'follows'}]}
    inventory = mounts.tooling_inventory(components, {'arm'}, audit, {'status':'applied'})
    assert inventory == [
        {'id':'dispenser','name':'Tool','function':'涂胶工具','installation':'follows','direct_position_io':False},
        {'id':'dock','name':'Dock','function':'换枪架','installation':'','direct_position_io':False},
    ]

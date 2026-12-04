"""Build a task-local handling layout from the published RobotCell AML resources."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import uuid
import xml.etree.ElementTree as ET

import mujoco
import numpy as np
from scipy.optimize import least_squares
from scipy.spatial.transform import Rotation

from .common import SceneError, read_json, write_json
from .package_import import import_package
from .robotcell_transfer import PROXY_ATTR, TRANSFER_ATTR, assembly_nodes, body_pose, owner_body
from .robotcell_workflow import _stage_package


SOURCE_COMPONENTS = {
    'input_arm': '010RB_100_KR240R2700prime_',
    'output_arm': '030RB_300_KR240R2700prime_',
    'input_gripper': '010GRF141',
    'output_gripper': '030GRF341',
    'fixture': '030GST100',
    'rail': '010GES191',
    'stock': '010ABS100',
}
SOURCE_PORTS = {'stock': '010ABS100_Fahrzeug0', 'input_gripper': '010GRF141_Tool2',
                'fixture': '030GST100_Fahrzeug0', 'output_gripper': '030GRF341_FZG0'}
ACTUATORS = {'rail': ('Prismatic.1', 'slide'), 'input_gripper': ('01_41_21_ba_rot', 'hinge'),
             'fixture': ('05_01_53_ba_rot', 'hinge'), 'output_gripper': ('03_41_21_ba_rot', 'hinge')}


def _attribute(element, name, value=None):
    attr = ET.Element('Attribute', Name=name)
    if value is not None:
        ET.SubElement(attr, 'Value').text = str(value)
    index = next((i for i, row in enumerate(element) if row.tag not in ('Description', 'Version',
                 'Revision', 'Copyright', 'AdditionalInformation', 'Attribute')), len(element))
    element.insert(index, attr)
    return attr


def _write_frame(component, pose):
    existing = component.find("./Attribute[@Name='Frame']")
    if existing is not None:
        component.remove(existing)
    attr = _attribute(component, 'Frame')
    values = [*pose[:3, 3], *Rotation.from_matrix(pose[:3, :3]).as_euler('xyz', degrees=True)]
    for name, value in zip(('x', 'y', 'z', 'rx', 'ry', 'rz'), values):
        row = _attribute(attr, name, format(float(value), '.12g'))
        row.set('Unit', 'm' if len(name) == 1 else 'deg')


def _pick_element(parent, name):
    found = [e for e in parent.findall('InternalElement') if e.get('Name') == name]
    if len(found) != 1:
        raise SceneError('演示布局找不到唯一的源 AML 组件：' + name)
    return found[0]


def _joint_chain(model, base, tool):
    joints = []
    while tool != base and tool > 0:
        if model.body_jntnum[tool]:
            joints.append(int(model.body_jntadr[tool]))
        tool = int(model.body_parentid[tool])
    if tool != base or len(joints) != 6 or any(model.jnt_type[j] != mujoco.mjtJoint.mjJNT_HINGE for j in joints):
        raise SceneError('源工具框架需要绑定到实际的六轴机器人运动链。')
    return np.array(joints[::-1])


def _solve_position(model, data, joints, tool, goal):
    adr = model.jnt_qposadr[joints]
    bounds = model.jnt_range[joints].T
    start = np.clip(data.qpos[adr], *bounds)

    def residual(q):
        data.qpos[adr] = q
        mujoco.mj_kinematics(model, data)
        return np.r_[25*(data.xpos[tool]-goal), .04*(q-start)]

    fit = least_squares(residual, start, bounds=bounds, ftol=1e-9, xtol=1e-9, gtol=1e-9, max_nfev=160)
    if np.linalg.norm(residual(fit.x)[:3]) / 25 > .001:
        raise SceneError('演示布局无法在限位内找到工件定位姿态。')
    return fit.x.copy()


def prepare_transfer_demo(aml, output, *, source_scene=None, rail_travel_mm=600., take_away_mm=200., progress=None):
    """Snapshot the source and construct a separate, expressly simulated workpiece layout."""
    source, folder = Path(aml).resolve(), Path(output).resolve()
    if not 0 < rail_travel_mm <= 1000 or not 25 <= take_away_mm <= 300:
        raise ValueError('演示导轨行程限于 0–1000 mm，带件离开高度限于 25–300 mm。')
    folder.mkdir(parents=True, exist_ok=False)
    note = progress or (lambda _msg: None)
    proof = hashlib.sha256(source.read_bytes()).hexdigest()
    reference = Path(source_scene).resolve() if source_scene else folder/'source_scene'
    if source_scene is None:
        note('编译原 AML，读取导轨、安装关系和源 COLLADA 工件参考系')
        import_package(source, reference)
    report = read_json(reference/'package_manifest.json')
    if (not report['assembly']['compiled'] or not report['assembly']['structural_checks_passed']
            or report['source']['sha256'] != proof or report['assembly']['model_xml_sha256'] !=
            hashlib.sha256((reference/'scene.xml').read_bytes()).hexdigest()):
        raise SceneError('校准场景需要与当前源 AML 及结构验收摘要完全对应。')
    staged = _stage_package(source, folder/'package', folder)
    tree = ET.parse(staged)
    hierarchy = tree.getroot().find('InstanceHierarchy')
    station = _pick_element(hierarchy, 'Station')
    stages = {name: _pick_element(station, name) for name in ('ST010', 'ST030')}
    selections = {'ST010': ('010RB_100', '010ABS100'), 'ST030': ('030RB_300', '030GST100')}
    for entry in station.findall('InternalElement'):
        if entry not in stages.values():
            station.remove(entry)
    groups = {}
    for stage, names in selections.items():
        for group in stages[stage].findall('InternalElement'):
            if group.get('Name') not in names:
                stages[stage].remove(group)
            else:
                groups[group.get('Name')] = group
    ids = {entry.get('ID') for entry in station.iter('InternalElement')}
    for parent in station.iter('InternalElement'):
        for link in parent.findall('InternalLink'):
            endpoints = [re.match(r'\[([^\]]+)\]:', link.get(key, '')) for key in ('RefPartnerSideA', 'RefPartnerSideB')]
            if any(endpoint and endpoint[1] not in ids for endpoint in endpoints):
                parent.remove(link)
    by_name = {item['name']: item['id'] for item in report['components']
               if item['name'] in SOURCE_COMPONENTS.values() or item['name'] in SOURCE_PORTS.values()}
    nodes = assembly_nodes(reference)
    model = mujoco.MjModel.from_xml_path(str(reference/'scene.xml'))
    data = mujoco.MjData(model)
    mujoco.mj_kinematics(model, data)
    homes = data.qpos.copy()
    port_wrappers = {name: owner_body(model, nodes, by_name[source_name]) for name, source_name in SOURCE_PORTS.items()}
    ports = {name: int(model.body_parentid[body]) for name, body in port_wrappers.items()}
    input_base = owner_body(model, nodes, by_name[SOURCE_COMPONENTS['input_arm']])
    output_base = owner_body(model, nodes, by_name[SOURCE_COMPONENTS['output_arm']])
    joint_records = {row['body']: row for row in report['assembly']['joint_records'] if not row['locked']}
    actuators = {}
    for device, (name, kind) in ACTUATORS.items():
        cid = by_name[SOURCE_COMPONENTS[device]]
        matches = [model.body_jntadr[model.body(key).id] for key, row in joint_records.items()
                   if nodes[key]['component_id'] == cid and row['name'] == name and row['type'] == kind]
        if len(matches) != 1:
            raise SceneError('演示布局无法唯一绑定源运动副：' + name)
        actuators[device] = int(matches[0])

    in_tool, out_tool = ports['input_gripper'], ports['output_gripper']
    in_chain, out_chain = _joint_chain(model, input_base, in_tool), _joint_chain(model, output_base, out_tool)
    pickup = data.xpos[in_tool].copy()
    pickup[2] = data.xpos[ports['stock'], 2]
    fixture_z = float(data.xpos[ports['fixture'], 2])
    q_pick = _solve_position(model, data, in_chain, in_tool, pickup)
    part_start = body_pose(data, in_tool)
    rail = actuators['rail']
    rail_down = float(homes[model.jnt_qposadr[rail]]-rail_travel_mm/1000)
    if not model.jnt_range[rail, 0] <= rail_down <= model.jnt_range[rail, 1]:
        raise SceneError('演示行程超出了源导轨限位。')
    data.qpos[model.jnt_qposadr[rail]] = rail_down
    mujoco.mj_kinematics(model, data)
    target = data.xpos[in_tool].copy()
    target[2] = fixture_z
    q_dock = _solve_position(model, data, in_chain, in_tool, target)
    part_at_fixture = body_pose(data, in_tool)
    front = part_at_fixture[:2, 3] - data.xpos[input_base, :2]
    front /= np.linalg.norm(front)
    receive = np.r_[data.xpos[output_base, :2] - 2.4*front, fixture_z]
    q_receive = _solve_position(model, data, out_chain, out_tool, receive)
    output_grip = body_pose(data, out_tool)
    q_away = _solve_position(model, data, out_chain, out_tool, receive + [0, 0, take_away_mm/1000])

    moves = {'010ABS100': part_start[:3, 3]-data.xpos[ports['stock']],
             '030GST100': part_at_fixture[:3, 3]-data.xpos[ports['fixture']],
             '030RB_300': part_at_fixture[:3, 3]-output_grip[:3, 3]}
    data.qpos[:] = homes
    mujoco.mj_kinematics(model, data)
    for name, delta in moves.items():
        entry = groups[name]
        body = owner_body(model, nodes, entry.get('ID'))
        pose = body_pose(data, body)
        pose[:3, 3] += delta
        _write_frame(entry, np.linalg.inv(body_pose(data, int(model.body_parentid[body]))) @ pose)
        _attribute(entry, 'PlacementSource', 'approved_simulation_layout')

    def axes(joints, values):
        result = []
        for joint, value in zip(joints, values):
            key = model.body(int(model.jnt_bodyid[joint])).name
            row = joint_records[key]
            result.append([nodes[key]['component_id'], row['source_file'], row['source_id'], float(value)])
        return result

    def act(name, close):
        index = actuators[name]
        value = homes[model.jnt_qposadr[index]]
        if close:
            value += np.deg2rad(25 if value < np.deg2rad(45) else -25)
        return axes([index], [value])

    def phase(name, targets, holder, **condition):
        return {'name': name, 'targets': targets, 'holder': holder, **condition}

    operations = {
        'pick': [phase('approach_stock', axes(in_chain, q_pick), 'stock', align='input_gripper'),
                 phase('grip_input', act('input_gripper', True), 'input_gripper',
                       align='input_gripper', **{'from': 'stock'})],
        'feed': [phase('rail_feed', axes([rail], [rail_down]), 'input_gripper'),
                 phase('dock_fixture', axes(in_chain, q_dock), 'input_gripper', align='fixture')],
        'secure': [phase('clamp_fixture', act('fixture', True), 'fixture',
                         align='fixture', **{'from': 'input_gripper'}),
                   phase('release_input', act('input_gripper', False), 'fixture')],
        'clear': [phase('clear_input', axes(in_chain, homes[model.jnt_qposadr[in_chain]]), 'fixture'),
                  phase('return_rail', act('rail', False), 'fixture')],
        'take': [phase('approach_output', axes(out_chain, q_receive), 'fixture', align='output_gripper'),
                 phase('grip_output', act('output_gripper', True), 'fixture', align='output_gripper'),
                 phase('release_fixture', act('fixture', False), 'output_gripper',
                       align='output_gripper', **{'from': 'fixture'})],
        'carry_away': [phase('lift_output', axes(out_chain, q_away), 'output_gripper',
                            min_lift_mm=take_away_mm-5)],
    }
    port_declarations = {}
    for name, body in ports.items():
        offset = np.eye(4)
        if name == 'stock':
            offset[:3, :3] = body_pose(data, body)[:3, :3].T @ part_start[:3, :3]
        elif name in ('fixture', 'output_gripper'):
            grip = output_grip if name == 'output_gripper' else body_pose(data, body)
            offset[:3, :3] = grip[:3, :3].T @ part_at_fixture[:3, :3]
        port_declarations[name] = {'component_id': by_name[SOURCE_PORTS[name]],
                                   'source_node_id': nodes[model.body(body).name]['source_id'],
                                   'offset': offset.tolist()}

    part_id = str(uuid.uuid5(uuid.NAMESPACE_URL, proof + '/simulation-workpiece'))
    part = ET.SubElement(hierarchy, 'InternalElement', Name='SimulationWorkpiece', ID=part_id)
    _write_frame(part, part_start)
    _attribute(part, PROXY_ATTR, 'approved_for_simulation')
    _attribute(part, 'primitive_shape', 'box')
    _attribute(part, 'geometry_origin', 'center')
    for name, metres in zip(('size_x_m', 'size_y_m', 'size_z_m'), (.24, .16, .035)):
        _attribute(part, name, metres)
    declaration = {'format': '308sjk.robotcell_transfer/1', 'part_id': part_id, 'ports': port_declarations,
                   'rail_travel_mm': rail_travel_mm, 'take_away_mm': take_away_mm, 'operations': operations}
    _attribute(station, TRANSFER_ATTR, json.dumps(declaration, ensure_ascii=False, separators=(',', ':')))
    entry = staged.with_name('RobotCellTransferDemo.aml')
    tree.getroot().set('FileName', entry.name)
    tree.write(entry, encoding='utf-8', xml_declaration=True)
    write_json(folder/'layout_evidence.json', {'source_sha256': proof, 'scope': 'approved_simulation_layout',
              'component_translation_m': {name: vector.tolist() for name, vector in moves.items()},
              'workpiece_size_m': [.24, .16, .035], 'fixture_and_gripper_test_travel_deg': 25,
              'rail_travel_mm': rail_travel_mm, 'take_away_mm': take_away_mm, 'source_ports': port_declarations,
              'aml': str(entry)})
    note('已按源安装关系和关节限位校准隔离送料布局')
    return entry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--aml', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--source-scene', help='Reuse a structurally verified assembly of the exact source AML')
    parser.add_argument('--rail-travel-mm', type=float, default=600.)
    parser.add_argument('--take-away-mm', type=float, default=200.)
    args = parser.parse_args()
    print(prepare_transfer_demo(args.aml, args.out, source_scene=args.source_scene, rail_travel_mm=args.rail_travel_mm,
                                take_away_mm=args.take_away_mm, progress=print))


if __name__ == '__main__':
    main()

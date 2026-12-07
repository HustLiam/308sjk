"""Source-backed initial tool installations and compiled kinematic checks."""
import hashlib
import math
from pathlib import Path
import uuid
import xml.etree.ElementTree as ET

import numpy as np

from .common import digest, read_json
from .package_import import frame
from .resources import attributes
from .robotcell_aml import CLASS_PATH


PUBLIC_PROFILE = Path(__file__).resolve().parents[3] / 'examples/robotcell/public-tool-installations.json'
ATTACHMENT_CLASS = 'AutomationMLInterfaceClassLib/AutomationMLBaseInterface/AttachmentInterface'


def source_signature(hierarchy, additions=()):
    """Hash engineering declarations independently of position IO and XML formatting."""
    def facts(element):
        return [element.tag, element.attrib, (element.text or '').strip(),
                [facts(child) for child in element if isinstance(child.tag, str) and child not in additions
                 and not (child.tag == 'ExternalInterface' and child.get('RefBaseClassPath') == CLASS_PATH)]]
    return digest(facts(hierarchy))


def _frame_elements(port, matrix):
    fields = ET.SubElement(port, 'Attribute', {'Name':'Frame'})
    r = matrix[:3, :3]
    cos_y = math.hypot(r[0, 0], r[1, 0])
    pitch = math.atan2(-r[2, 0], cos_y)
    if cos_y > 1e-10:
        roll, yaw = math.atan2(r[2, 1], r[2, 2]), math.atan2(r[1, 0], r[0, 0])
    else:
        roll, yaw = math.atan2(-r[1, 2], r[1, 1]), 0.
    values = (*matrix[:3, 3], *map(math.degrees, (roll, pitch, yaw)))
    for axis, value in zip(('x', 'y', 'z', 'rx', 'ry', 'rz'), values):
        field = ET.SubElement(fields, 'Attribute', {'Name':axis, 'Unit':'m' if len(axis) == 1 else 'deg'})
        ET.SubElement(field, 'Value').text = f'{value:.12g}'


def prepare_tool_installations(source, resources, package):
    """Recognize the documented fixture and author only its missing initial link."""
    original = resources.blob(source)
    profile = read_json(PUBLIC_PROFILE)
    parts = {row['id']:row for row in package['components']}
    initial = profile['initial_mount']
    if not all(row['robot'] in parts for row in profile['wrist_mounts']):
        return original, {'status':'not_applicable'}

    evidence = {'reference':profile['reference'], 'source_signature':profile['source_signature'],
                'wrist_mounts':profile['wrist_mounts']}
    required = (initial['carrier'], initial['tool'], initial['tool_adapter'])
    if not all(key in parts for key in required):
        return original, {**evidence, 'status':'needs_clarification',
                          'question':'已识别公开 RobotCell，但 030RB_100 缺少焊钳或换枪盘组件，请核对源资源。'}

    carrier, tool, adapter = (parts[key] for key in required)
    parent = parts.get(carrier['parent_id'])
    if parent is None or tool['parent_id'] != carrier['parent_id']:
        return original, {**evidence, 'status':'needs_clarification', 'question':
            '030RB_100 的换枪盘与焊钳已脱离原工位分组，请核对初始挂载。'}
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
    root = ET.fromstring(original, parser=parser)
    hierarchy = root.find('InstanceHierarchy')
    elements = {node.get('ID'):node for node in hierarchy.iter('InternalElement')}
    ports = [(carrier['id'], 'InitialMountedTool'), (tool['id'], 'InitialRobotSide')]
    records = []
    for cid, name in ports:
        ident = str(uuid.uuid5(uuid.NAMESPACE_URL, f'308sjk:robotcell:{cid}:{name}')).upper()
        records.append({'Name':name, 'ID':ident, 'RefBaseClassPath':ATTACHMENT_CLASS})
    link_attrs = {'Name':f"Attachment_{carrier['name']}_{tool['name']}_initial_mount"}
    for side, (cid, name) in zip(('A', 'B'), ports):
        link_attrs['RefPartnerSide'+side] = f'[{cid}]:[{name}]'
    owner = elements[parent['id']]
    authored = [elements[cid].find(f"ExternalInterface[@ID='{attrs['ID']}']")
                for (cid, _), attrs in zip(ports, records)]
    link = owner.find(f"InternalLink[@Name='{link_attrs['Name']}']")
    additions = (*authored, link)
    source_matches = source_signature(hierarchy, additions) == profile['source_signature']
    if not source_matches:
        return original, {**evidence, 'status':'needs_clarification', 'question':
            '030RB_100 的源装配与已核对的公开样例版本不同，请确认焊钳、换枪盘和初始挂载关系。'}
    for relative, sha in profile['assets'].items():
        asset = resources.root / relative
        if not asset.is_file() or hashlib.sha256(resources.blob(asset)).hexdigest() != sha:
            return original, {**evidence, 'status':'needs_clarification', 'question':
                f'030RB_100 的挂载证据资源缺失或已变化，请核对 {relative}。'}

    offset = np.linalg.inv(carrier['world']) @ adapter['world']
    expected = np.eye(4)
    expected[:3, 3] = initial['adapter_offset_m']
    if not np.allclose(offset, expected, atol=2e-6, rtol=0):
        return original, {**evidence, 'status':'needs_clarification', 'question':
            '030RB_100 的腕侧与工具侧换枪盘位姿对不上，请核对初始换枪状态。'}
    frames = (np.eye(4), np.linalg.inv(tool['world']) @ carrier['world'])
    evidence.update(mounted_tool=tool['name'], carrier=carrier['name'], reference_figure=initial['reference_figure'],
                    aliases={ref:actual for ref, actual in profile['aliases'].items()
                             if not (resources.root/ref).is_file() and (resources.root/actual).is_file()})
    if any(node is not None for node in additions):
        valid = (link is not None and link.attrib == link_attrs and
                 all(port is not None and port.attrib == attrs and np.allclose(frame(attributes(port)), matrix,
                     atol=1e-9, rtol=0) for port, attrs, matrix in zip(authored, records, frames)))
        if not valid:
            return original, {**evidence, 'status':'needs_clarification', 'question':
                '030RB_100 已有初始挂载声明，但端口或偏置与原始证据不一致，请核对。'}
        return original, {**evidence, 'status':'already_declared'}

    for (cid, _), attrs, matrix in zip(ports, records, frames):
        element = elements[cid]
        port = ET.Element('ExternalInterface', attrs)
        _frame_elements(port, matrix)
        following = {'InternalElement', 'SupportedRoleClass', 'InternalLink', 'RoleRequirements', 'MappingObject'}
        index = next((i for i, node in enumerate(element) if node.tag in following), len(element))
        element.insert(index, port)
    link = ET.Element('InternalLink', link_attrs)
    ET.SubElement(link, 'Description').text = (
        f"Initial mounted tool for simulation. Source: {profile['reference']['file']}, "
        f"Fig. {initial['reference_figure']}. Original component poses preserved.")
    index = next((i for i, node in enumerate(owner) if node.tag == 'RoleRequirements'), len(owner))
    owner.insert(index, link)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True), {**evidence, 'status':'applied'}


def _parent_chain(model, body):
    while body:
        yield body
        body = int(model.body_parentid[body])


def _probe(model, data, joint, parts):
    """Move only the compiled driver and compare full relative poses."""
    import mujoco

    axis = int(model.jnt_qposadr[joint])
    driver = int(model.jnt_bodyid[joint])
    initial = float(data.qpos[axis])
    lower, upper = model.jnt_range[joint]
    room = upper-initial if upper-initial >= initial-lower else lower-initial
    step = math.radians(3) if model.jnt_type[joint] == mujoco.mjtJoint.mjJNT_HINGE else .005
    delta = math.copysign(min(abs(room)/2, step), room)

    def pose(anchor, body):
        rotation = data.xmat[anchor].reshape(3, 3).T
        return (rotation @ (data.xpos[body]-data.xpos[anchor]),
                rotation @ data.xmat[body].reshape(3, 3))

    baseline = [pose(driver if follows else 0, body) for body, follows in parts]
    world = [(data.xpos[body].copy(), data.xmat[body].copy()) for body, _ in parts]
    results = []
    try:
        data.qpos[axis] = initial + delta
        mujoco.mj_kinematics(model, data)
        for (body, follows), (p0, r0), (world_pos, world_rot) in zip(parts, baseline, world):
            p, r = pose(driver if follows else 0, body)
            position_error = float(np.linalg.norm(p-p0))
            orientation_error = float(np.max(np.abs(r-r0)))
            moved = (np.linalg.norm(world_pos-data.xpos[body]) > 1e-7
                     or np.max(np.abs(world_rot-data.xmat[body])) > 1e-7)
            has_driver = driver in _parent_chain(model, body)
            # An independently parked device may have its own jaw axes, but its root must be stationary.
            stationary = not any(model.body_jntnum[parent] for parent in _parent_chain(model, body))
            passed = bool(abs(delta) > 1e-7 and position_error < 1e-7 and orientation_error < 1e-7 and
                          (has_driver and moved if follows else stationary and not moved))
            results.append({'passed':passed, 'position_error_m':position_error, 'orientation_error':orientation_error})
    finally:
        data.qpos[axis] = initial
        mujoco.mj_kinematics(model, data)
    return results


def audit_tool_installations(model, data, nodes, names, manifest, attachment_checks, expectations):
    """Probe documented wrists and all declared attachments driven by a movable body."""
    labels = {row['id']:row.get('name', row['id']) for row in manifest['components']}
    bodies = {key:model.body(name).id for key, name in names.items()}
    drivers = {}
    for key, n in nodes.items():
        if n.get('joint') and not n['joint']['locked'] and n['joint'].get('source_id'):
            drivers.setdefault(n['joint']['source_id'], []).append(key)

    checks = []
    documented = set()
    for row in expectations:
        robot, source_joint = row['robot'], row['wrist_joint']
        candidates = [key for key in drivers.get(source_joint, ()) if nodes[key]['component_id'] == robot]
        parts = [(key, True) for key in row['mounted']] + [(key, False) for key in row['stationary']]
        documented.update(row['mounted'])
        if len(candidates) == 1 and all(key in bodies for key, _ in parts):
            joint = int(model.body_jntadr[bodies[candidates[0]]])
            measured = _probe(model, data, joint, [(bodies[key], follows) for key, follows in parts])
        else:
            measured = [{'passed':False, 'error':'源腕轴或预期工具无法唯一绑定'} for _ in parts]
        checks.extend({'robot':labels.get(robot, robot), 'component':labels.get(key, key), 'component_id':key,
                       'joint':source_joint, 'expected':'follows' if follows else 'stationary',
                       'basis':'source_package', **proof} for (key, follows), proof in zip(parts, measured))

    offsets = []
    quality = {row['id']:row for row in attachment_checks}
    for link in manifest['connections']:
        if link.get('assembly_status') != 'attached_preserving_source_pose':
            continue
        part, host = link['attached_component'], link['host_frame']
        driver = next((body for body in _parent_chain(model, bodies[host]) if model.body_jntnum[body]), None)
        if driver is None:
            continue
        joint = int(model.body_jntadr[driver])
        offsets_info = quality[link['id']]
        if 'identity_default_no_frame_declared' in offsets_info['frame_sources']:
            offsets.append({'component':labels[part], 'component_id':part, 'connection':link['name'],
                            'position_residual_m':offsets_info['position_residual_m']})
        if part not in documented:
            proof, = _probe(model, data, joint, [(bodies[part], True)])
            checks.append({'component':labels[part], 'component_id':part, 'joint':model.joint(joint).name,
                           'expected':'follows', 'basis':'aml_attachment', **proof})

    return {'status':'failed' if any(not row['passed'] for row in checks) else ('passed' if checks else 'no_mounts'),
            'checks':checks, 'offsets_without_source_frame':offsets}


def tooling_inventory(components, owners, mounts, evidence):
    """Show installed equipment independently of devices with position signals."""
    documented = {}
    if evidence.get('status') in ('applied', 'already_declared'):
        documented = read_json(PUBLIC_PROFILE).get('tooling', {})
    states = {row['component_id']:row['expected'] for row in mounts.get('checks', []) if row['passed']}
    return [{'id':cid, 'name':components[cid]['name'], 'function':documented.get(cid, ''),
             'installation':states.get(cid, ''), 'direct_position_io':cid in owners}
            for cid in dict.fromkeys([*documented, *states]) if cid in components]

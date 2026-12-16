"""Add a reviewed device motion tree to A's static COLLADA file, without remeshing."""

from collections import defaultdict
import math
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import xml.etree.ElementTree as ET

import numpy as np

from .collada_import import ColladaImporter, transforms
from .common import SceneError
from .inspect_handoff import RC
from .resources import PackageResources, child, children, tag


_NS = '{http://www.collada.org/2008/03/COLLADASchema}'
_MODEL, _SCENE = 'device_kinematics', 'device_motion'


def _error(message):
    return SceneError(message, 'dae_motion')


def _numbers(values, size, label):
    if (not isinstance(values, list) or len(values) != size
            or any(type(x) not in (int, float) for x in values)):
        raise _error(f'{label} 需要 {size} 个数值')
    try:
        result = np.asarray(values, dtype=float)
    except OverflowError as exc:
        raise _error(f'{label} 数值越界') from exc
    if not np.isfinite(result).all():
        raise _error(f'{label} 必须是有限数值')
    return result


def _motion_tree(joints, nodes, ids, meter):
    if not isinstance(joints, list) or not joints:
        raise _error('需要至少一个已确认的运动副')
    by_parent = defaultdict(list)
    owners = {}
    used = set(ids)
    for spec in joints:
        if not isinstance(spec, dict):
            raise _error('运动副必须是对象')
        name = spec.get('id')
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9.-]*', name) or name in used:
            raise _error(f'运动副 ID 无效或重复：{name}')
        used.add(name)
        parent, moving = spec.get('parent'), spec.get('child')
        followers = spec.get('followers', [])
        if not isinstance(followers, list):
            raise _error(f'{name} followers 需要节点 ID 列表')
        for key in [parent, moving, *followers]:
            if not isinstance(key, str) or key not in nodes:
                raise _error(f'{name} 找不到本文件活动场景节点：{key}')
        for key in [moving, *followers]:
            if key in owners:
                raise _error(f'运动件或随动件重复归属：{key}')
            owners[key] = parent if key == moving else moving
        kind, unit = spec.get('kind'), spec.get('unit')
        if (kind, unit) not in (('revolute', 'deg'), ('prismatic', 'mm')):
            raise _error(f'{name} 转动副单位应为 deg，移动副单位应为 mm')
        continuous = spec.get('continuous', False)
        if not isinstance(continuous, bool) or (continuous and kind != 'revolute'):
            raise _error(f'{name} continuous 必须是布尔值，且仅转动副可连续旋转')
        if continuous:
            for key in ('turn_convention', 'evidence'):
                value = spec.get(key)
                if not isinstance(value, str) or not value.strip():
                    raise _error(f'{name} 连续旋转必须说明 {key}')
        axis = _numbers(spec.get('axis'), 3, name + ' axis')
        norm = math.hypot(*axis)
        if not math.isfinite(norm) or norm < 1e-12:
            raise _error(f'{name} 轴向无效')
        origin = _numbers(spec.get('origin_m'), 3, name + ' origin_m')
        lower, upper = _numbers(spec.get('limits'), 2, name + ' limits')
        initial, zero = _numbers([spec.get('q_init'), spec.get('zero')], 2, name + ' q_init/zero')
        if lower >= upper or not lower <= initial <= upper:
            raise _error(f'{name} 限位无效或初始读数越界')
        factor = 0.001 / meter if unit == 'mm' else 1.0
        by_parent[parent].append(dict(spec, axis=axis/norm, origin=origin/meter,
                                      bounds=(lower*factor, upper*factor), initial=initial*factor,
                                      q_init=initial, zero=zero))
    roots = set(by_parent) - owners.keys()
    if len(roots) != 1:
        raise _error('每个设备需要一棵运动树，请检查根连杆、环和随动件归属')
    base = roots.pop()
    pending = [base]
    linked = 0
    while pending:
        for spec in by_parent.get(pending.pop(), []):
            linked += 1
            pending.append(spec['child'])
    if linked != len(joints):
        raise _error('运动树存在环或断开的运动副，后续关节的 parent 应为上游 child')
    return base, by_parent, owners


def _visual_tree(scene, ids, meter):
    """The XML edge may be an instance_node rather than the node definition."""
    active = children(scene, 'instance_visual_scene')
    url = active[0].get('url', '') if len(active) == 1 else ''
    visual = ids.get(url[1:]) if url.startswith('#') else None
    if visual is None or tag(visual) != 'visual_scene':
        raise _error('需要唯一的本文件活动 visual_scene')
    nodes, edges, world = {}, {}, {visual: np.eye(4)}
    pending = [visual]
    while pending:
        parent = pending.pop()
        for edge in parent:
            if tag(edge) == 'node':
                node = edge
            elif tag(edge) == 'instance_node' and edge.get('url', '').startswith('#'):
                node = ids.get(edge.get('url')[1:])
                if node is None or tag(node) != 'node':
                    raise _error('本地 instance_node 引用无效')
            else:
                continue
            if node in edges:
                raise _error(f'节点被重复实例化或存在循环引用：{node.get("id")}')
            if node.get('id'):
                nodes[node.get('id')] = node
            edges[node] = (parent, edge)
            world[node] = world[parent] @ transforms(node, meter)
            pending.append(node)
    return nodes, edges, world


def _element(name, values=None, **attrs):
    node = ET.Element(_NS + name, attrs)
    if values is not None:
        values = np.asarray(values, dtype=float).ravel()
        if not np.isfinite(values).all():
            raise _error('DAE 单位换算后数值越界')
        node.text = ' '.join(format(x, '.17g') for x in values)
    return node


def _prepend(node, *items):
    idx = int(child(node, 'asset') is not None)
    node[idx:idx] = items


def _reparent(nodes, edges, world, owners, meter):
    parents = {node: parent for node, (parent, _) in edges.items()}
    parents.update({nodes[key]: nodes[owner] for key, owner in owners.items()})
    for key in set(owners) | set(owners.values()):
        node = nodes[key]
        rot = world[node][:3, :3]
        if not np.allclose(rot.T @ rot, np.eye(3), atol=1e-7) or np.linalg.det(rot) < 0:
            raise _error(f'连杆 {key} 含缩放、镜像或剪切，请先烘焙到几何中')
        seen = set()
        while node in parents:
            if node in seen:
                raise _error(f'重挂后视觉层级存在环：{key}')
            seen.add(node)
            node = parents[node]
    for key, owner in owners.items():
        node, new = nodes[key], nodes[owner]
        old, edge = edges[node]
        if old is new:
            continue
        # Keep original transforms/SIDs intact. Only change their reference frame.
        change = np.linalg.inv(world[new]) @ world[old]
        change[:3, 3] /= meter
        _prepend(node, _element('matrix', change))
        old.remove(edge)
        index = next((i for i, item in enumerate(new) if tag(item) in ('node', 'extra')), len(new))
        new.insert(index, edge)


def _bind_transform(node, joint):
    """The source pose already includes q_init. At bind time the prefix is identity."""
    axis, origin, q = joint['axis'], joint['origin'], joint['initial']
    sid = 'motion_' + joint['id']
    if any(n.get('sid') == sid for n in node):
        raise _error(f'节点 {node.get("id")} 已存在运动变换 {sid}')
    if joint['kind'] == 'revolute':
        _prepend(node, _element('translate', origin), _element('rotate', [*axis, -q]),
                 _element('rotate', [*axis, q], sid=sid), _element('translate', -origin))
        return sid + '.ANGLE'
    # Map the scalar X binding onto any signed 3-D slide axis, even oblique ones.
    y = np.cross(axis, np.eye(3)[np.argmin(abs(axis))])
    y /= np.linalg.norm(y)
    frame = np.eye(4)
    frame[:3, :3] = np.column_stack((axis, y, np.cross(axis, y)))
    _prepend(node, _element('matrix', frame), _element('translate', [-q, 0, 0]),
             _element('translate', [q, 0, 0], sid=sid), _element('matrix', frame.T))
    return sid + '.X'


def _write_kinematics(root, scene, nodes, base, by_parent):
    library = _element('library_joints')
    models = _element('library_kinematics_models')
    scenes = _element('library_kinematics_scenes')
    index = list(root).index(scene)
    root[index:index] = [library, models, scenes]
    model = ET.SubElement(models, _NS+'kinematics_model', id=_MODEL)
    common = ET.SubElement(model, _NS+'technique_common')
    motion = ET.SubElement(scenes, _NS+'kinematics_scene', id=_SCENE)
    instance = ET.SubElement(motion, _NS+'instance_kinematics_model', sid='model', url='#'+_MODEL)
    bindings = _element('instance_kinematics_scene', url='#'+_SCENE)
    scene.insert(list(scene).index(child(scene, 'instance_visual_scene')) + 1, bindings)
    bind = ET.SubElement(bindings, _NS+'bind_kinematics_model', node=base)
    ET.SubElement(bind, _NS+'param').text = 'model'
    for group in by_parent.values():
        for joint in group:
            name = joint['id']
            declared = ET.SubElement(library, _NS+'joint', id=name, name=name)
            axis = ET.SubElement(declared, _NS+joint['kind'], sid='axis')
            axis.append(_element('axis', joint['axis']))
            limits = ET.SubElement(axis, _NS+'limits')
            for key, value in zip(('min', 'max'), joint['bounds']):
                limits.append(_element(key, value))
            # Retain calibration in the original input units. Both q and q_init
            # are readings, so the zero offset cancels in their difference.
            info = ET.SubElement(ET.SubElement(declared, _NS+'extra'), _NS+'technique', profile='RobotCell')
            calibration = ET.SubElement(info, RC+'calibration', unit=joint['unit'],
                                        q_init=str(joint['q_init']), zero=str(joint['zero']))
            if joint.get('continuous'):
                calibration.attrib.update(continuous='true', limits_role='test_window',
                                          turn_convention=joint['turn_convention'], evidence=joint['evidence'])
            ET.SubElement(common, _NS+'instance_joint', url='#'+name, sid=name)
            target = _bind_transform(nodes[joint['child']], joint)
            binding = ET.SubElement(bindings, _NS+'bind_joint_axis', target=joint['child']+'/'+target)
            for key in ('axis', 'value'):
                sid = key + '_' + name
                param = ET.SubElement(instance, _NS+'newparam', sid=sid)
                if key == 'axis':
                    ET.SubElement(param, _NS+'SIDREF').text = _MODEL+'/'+name+'/axis'
                else:
                    param.append(_element('float', joint['initial']))
                ET.SubElement(ET.SubElement(binding, _NS+key), _NS+'param').text = sid
    pending = [(common, base)]
    while pending:
        parent, node = pending.pop()
        link = ET.SubElement(parent, _NS+'link', sid=node)
        for joint in by_parent.get(node, []):
            attachment = ET.SubElement(link, _NS+'attachment_full', joint=_MODEL+'/'+joint['id'])
            attachment.append(_element('translate', joint['origin']))
            pending.append((attachment, joint['child']))


def write_device_motion(source: Path, target: Path, joints: list[dict]) -> Path:
    """Write a new single-device, rigid, Z-up COLLADA 1.5 file.

    Each joint supplies id, kind (revolute/prismatic), parent, child, optional
    followers, parent-local axis and origin_m, unit (deg/mm), limits, q_init
    (reading at the supplied pose) and zero (mechanical zero reading). The
    connected tree may branch. A continuous revolute joint also needs nonempty
    turn_convention and evidence strings. Its limits specify a test window,
    and the reading is never reduced modulo 360. Use local node IDs, not geometry
    IDs. Relative URIs are preserved; copy their dependencies with the device.
    """
    source, target = Path(source), Path(target)
    if source.resolve() == target.resolve() or target.suffix.lower() != '.dae':
        raise _error('输出必须是与源文件不同的 .dae 文件')
    resources = PackageResources(source.parent)
    root, meter, basis = ColladaImporter(resources).settings(source)
    if (root.tag != _NS+'COLLADA' or root.get('version') != '1.5.0'
            or not np.array_equal(basis, np.eye(4))):
        raise _error('仅支持 COLLADA 1.5.0 / Z_UP 设备 DAE')
    scene = child(root, 'scene')
    if scene is None or any(tag(n) in ('library_joints', 'library_kinematics_models',
                                      'library_kinematics_scenes', 'library_animations',
                                      'instance_kinematics_scene', 'instance_controller') for n in root.iter()):
        raise _error('需要含活动场景且未绑定运动的静态设备 DAE')
    ids = resources.document(source)[1]
    nodes, edges, world = _visual_tree(scene, ids, meter)
    reserved = {_MODEL, _SCENE}
    if reserved.intersection(ids):
        raise _error('设备已占用运动学模型 ID')
    base, by_parent, owners = _motion_tree(joints, nodes, set(ids) | reserved, meter)
    # A STEP occurrence can start below a moving link. Removing it from the
    # follower list alone would leave it on that link in the original tree.
    for row in joints:
        fixed = row.get('fixed_parts', [])
        if not isinstance(fixed, list):
            raise _error('固定件应为本设备节点的列表')
        for part in fixed:
            if not isinstance(part, str) or part not in nodes or part == base or part in owners:
                raise _error(f'固定件不存在或已被占用：{part}')
            owners[part] = base
    _reparent(nodes, edges, world, owners, meter)
    _write_kinematics(root, scene, nodes, base, by_parent)
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        ET.ElementTree(root).write(temporary, encoding='utf-8', xml_declaration=True)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target

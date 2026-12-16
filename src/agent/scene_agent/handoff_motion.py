"""Re-import the AB handoff and check rigid following in a geometry-free MuJoCo model."""
import math
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np

from .collada_import import ColladaImporter, rotation, transforms
from .common import SceneError, quaternion, read_json
from .inspect_handoff import RC, _read_dae
from .resource_resolution import rigid_matrix
from .resources import PackageResources, tag

TOL_MM, TOL_DEG = 0.01, 0.001


def require(condition, message):
    if not condition:
        raise SceneError(message, 'assembly_handoff')


def numbers(values):
    return ' '.join(format(float(v), '.17g') for v in np.asarray(values).flat)


def index(rows, label):
    result = {}
    for row in rows:
        key = row['id']
        require(isinstance(key, str) and key.strip() and key not in result,
                f'{label} ID 缺失或重复 {key}')
        result[key] = row
    return result


class _LinkReader(ColladaImporter):
    """Resolve geometry targets, leave vertex buffers to the geometry importer."""

    def mesh(self, path, geometry):
        require(tag(geometry) == 'geometry', 'instance_geometry 未指向几何体')
        return self.resources.relative(path) + '#' + geometry.get('id', '')


def load_devices(folder, devices):
    resources = PackageResources(folder)
    scenes = {}
    for key, device in index(devices, '设备').items():
        uri = device['uri']
        path, target = resources.element(resources.root / 'Main.dae', uri)
        require(resources.relative(path).startswith('dae_lib/') and tag(target) == 'node',
                f'{key} 需要 dae_lib 内的设备根 node 引用')
        reader = _LinkReader(resources)
        nodes = reader.scene(resources.root / 'Main.dae', uri)
        scenes[key] = index(nodes, '视觉节点')
        for node in nodes:
            r = node['local'][:3, :3]
            require(np.allclose(r.T @ r, np.eye(3), atol=1e-5) and np.linalg.det(r) > 0,
                    f'{key} 视觉节点存在缩放或镜像，无法作为刚体 {node["source_id"]}')
            joint = node.get('joint')
            if joint and not joint['locked']:
                require((joint['source_file'], joint['source_id']) not in reader.defaulted_joint_initials,
                        f'{key} 运动副缺少初始值 {joint["source_id"]}')
                require(not joint['source_unsupported'], f'{key} 有未支持的运动副 {joint["source_id"]}')
                declared = resources.document(resources.root / joint['source_file'])[1][joint['source_id']]
                calibration = declared.find("./{*}extra/{*}technique[@profile='RobotCell']/" + RC + 'calibration')
                if calibration is not None:
                    slide = joint['type'] == 'slide'
                    initial = joint['initial'] * (1000 if slide else 180 / math.pi)
                    zero = float(calibration.get('zero', 'nan'))
                    require(math.isfinite(zero) and calibration.get('unit') == ('mm' if slide else 'deg')
                            and math.isclose(float(calibration.get('q_init', 'nan')), initial, abs_tol=1e-8),
                            f'{key} 校准与关节初态不一致')
                    fields = joint['calibration'] = dict(zero=zero)
                    continuous = calibration.get('continuous', 'false')
                    require(continuous in ('true', 'false'), '连续旋转标记无效')
                    if continuous == 'true':
                        require(not slide and calibration.get('limits_role') == 'test_window' and
                                all(calibration.get(k, '').strip() for k in ('turn_convention', 'evidence')),
                                f'{key} 缺少连续旋转和计圈依据')
                        fields.update(continuous=True, limits_role='test_window',
                                      turn_convention=calibration.get('turn_convention'),
                                      evidence=calibration.get('evidence'))
    for name in resources.records:
        require(name.startswith('dae_lib/') and name.lower().endswith('.dae'),
                '设备资源必须为 dae_lib 下的 DAE ' + name)
    return resources, scenes


def joints_of(scenes):
    """The DAE bind pose already includes q_init. Axis and origin below use parent space."""
    result = {}
    for device, nodes in scenes.items():
        for node in nodes.values():
            j = node.get('joint')
            if not j or j['locked']:
                continue
            key = (device, j['source_id'])
            require(key not in result and key[1], f'设备内关节 ID 缺失或重复 {key}')
            slide = j['type'] == 'slide'
            scale = 1000 if slide else 180 / math.pi
            lo, hi = j['range']
            require(lo - 1e-9 <= j['initial'] <= hi + 1e-9, f'初始位置越界 {key}')
            local = node['local']
            result[key] = dict(device=device, id=key[1], source_file=j['source_file'],
                               child=node['source_id'], parent=nodes[node['parent']]['source_id'],
                               kind='prismatic' if slide else 'revolute', unit='mm' if slide else 'deg',
                               q_init=j['initial'] * scale, limits=[lo * scale, hi * scale],
                               axis=(local[:3, :3] @ j['axis']).tolist(),
                               origin_m=(local @ [*j['pos'], 1])[:3].tolist(), **j.get('calibration', {}))
    return result


def fixed_assumptions(scenes):
    """Retain unresolved couplings as fixed at q_init, never silently offer them as drives."""
    groups = []
    for device, nodes in scenes.items():
        rows = []
        for node in nodes.values():
            j = node.get('joint')
            if not j or not j['locked']:
                continue
            reasons = []
            if j['provisional_fixed']:
                reasons.append('缺限位或耦合说明')
            if j['source_unsupported']:
                reasons.append('源关节类型不受支持')
            if reasons:
                rows.append(dict(id=j['source_id'], child=node['source_id'], source_file=j['source_file'],
                                 reason='、'.join(reasons)))
        if rows:
            groups.append(dict(device=device, count=len(rows), joints=rows,
                               evidence='以下记录按文件初始位姿固定，不作为可驱动关节。若应参与运动，请修订源文件。'))
    return groups


def _node(nodes, link):
    hits = [n for n in nodes.values() if link and n['source_id'] == link]
    require(len(hits) == 1, f'安装或观测节点缺失或不唯一 {link}')
    return hits[0]


def _read_main(folder):
    root = _read_dae(folder / 'Main.dae')[0]
    assembly = root.find("./{*}extra/{*}technique[@profile='RobotCell']/" + RC + 'assembly')
    require(assembly is not None and assembly.get('version') == '1', '缺少 RobotCell v1 装配')
    visual = root.find('./{*}library_visual_scenes/{*}visual_scene/{*}node')
    devices = index([dict(el.attrib) for el in assembly.findall(RC + 'device')], '设备')
    for device in devices.values():
        wrapper = next((v for v in visual.findall('./{*}node') if v.get('id') == device['node']), None)
        require(wrapper is not None and wrapper.find('./{*}instance_node').get('url') == device['uri'],
                '设备视觉引用与装配记录不一致')
        device['local'] = rigid_matrix(transforms(wrapper, 1))
    ports = index([dict(el.attrib) for el in assembly.findall(RC + 'port')], '端口')
    pairs = index([dict(el.attrib) for el in assembly.findall(RC + 'pair')], '连接')
    for records, field in ((ports, 'local'), (pairs, 'offset')):
        for row in records.values():
            row[field] = rigid_matrix(np.asarray(row[field].split(), float).reshape(4, 4))
    return devices, ports, pairs


def _error(expected, measured):
    rot = expected[:3, :3].T @ measured[:3, :3]
    return dict(position_mm=float(np.linalg.norm(expected[:3, 3] - measured[:3, 3]) * 1000),
                rotation_deg=math.degrees(math.acos(np.clip((rot.trace() - 1) / 2, -1, 1))))


def _check_pose(expected, measured, label):
    error = _error(expected, measured)
    require(error['position_mm'] <= TOL_MM and error['rotation_deg'] <= TOL_DEG,
            f'{label} 位姿不符 {error}')
    return error


def _kinematics(devices, scenes, ports, pairs):
    import mujoco

    # Each wrapper has its own instance even if its DAE is shared by several devices.
    parents, poses, joints, port_links = {}, {}, {}, {}
    for device, row in devices.items():
        parents[device, None] = None
        poses[device, None] = row['local']
        for n, node in scenes[device].items():
            key = (device, n)
            parents[key] = (device, node['parent'])
            poses[key] = node['local']
            j = node.get('joint')
            if j and not j['locked']:
                joints[key] = j
    for pid, port in ports.items():
        d = port['device']
        require(d in devices, f'端口设备不存在 {d}')
        port_links[pid] = (d, _node(scenes[d], port['link'])['id'])
    for pair in pairs.values():
        h, g = pair['host'], pair['guest']
        require(pair['kind'] == 'fixed' and h in ports and g in ports, '固定安装端口未解析')
        guest, n = port_links[g]
        key = (guest, None)
        require(guest != port_links[h][0] and parents[key] is None, f'重复安装或自连接 {guest}')
        # A moving guest port would require a closed-chain constraint, not a rigid base mount.
        cursor = port_links[g]
        seen = set()
        while cursor != key:
            require(cursor not in seen and cursor not in joints, f'客端必须刚接在设备基座上 {g}')
            seen.add(cursor)
            cursor = parents[cursor]
        guest_frame = scenes[guest][n]['world'] @ ports[g]['local']
        parents[key] = port_links[h]
        poses[key] = ports[h]['local'] @ pair['offset'] @ np.linalg.inv(guest_frame)

    xml = ET.Element('mujoco')
    ET.SubElement(xml, 'compiler', angle='radian', fusestatic='false')
    bodies = {None: ET.SubElement(xml, 'worldbody')}
    names, drivers = {}, {}
    for key in parents:
        chain, cursor = [], key
        while cursor not in bodies:
            require(cursor not in chain, f'运动或安装关系成环 {cursor}')
            chain.append(cursor)
            cursor = parents[cursor]
        for item in reversed(chain):
            local = poses[item]
            name = names[item] = f'b{len(names)}'
            body = ET.SubElement(bodies[parents[item]], 'body', name=name, pos=numbers(local[:3, 3]),
                                 quat=numbers(quaternion(local[:3, :3])))
            bodies[item] = body
            if item in joints:
                j = joints[item]
                jid = 'j' + name
                drivers[item[0], j['source_id']] = (item, jid)
                ET.SubElement(body, 'inertial', pos='0 0 0', mass='1', diaginertia='1 1 1')
                ET.SubElement(body, 'joint', name=jid, type=j['type'], ref=str(j['initial']),
                              axis=numbers(j['axis']), pos=numbers(j['pos']),
                              limited='true', range=numbers(j['range']))
    model = mujoco.MjModel.from_xml_string(ET.tostring(xml, encoding='unicode'))
    return model, {k: model.body(v).id for k, v in names.items()}, drivers, port_links


def verify_motion(folder, *, child_changes=None):
    """Rebuild only from published inputs. Each measured test starts at the same bind pose."""
    import mujoco

    folder = Path(folder).resolve()
    devices, ports, pairs = _read_main(folder)
    resources, scenes = load_devices(folder, list(devices.values()))
    joints = joints_of(scenes)
    model, ids, drivers, links = _kinematics(devices, scenes, ports, pairs)
    data = mujoco.MjData(model)

    def measure():
        mujoco.mj_kinematics(model, data)
        frames = {}
        for key, body_id in ids.items():
            frame = frames[key] = np.eye(4)
            frame[:3, :3] = data.xmat[body_id].reshape(3, 3)
            frame[:3, 3] = data.xpos[body_id]
        return frames

    def check_ports(frames):
        def port(key):
            return frames[links[key]] @ ports[key]['local']
        return {pid: _check_pose(port(p['host']) @ p['offset'], port(p['guest']), pid)
                for pid, p in pairs.items()}

    before = measure()
    initial = {d: _check_pose(v['local'], before[d, None], d) for d, v in devices.items()}
    check_ports(before)
    checks = read_json(folder / 'validation/motion_checks.json')['checks']
    require(checks, '未提供运动验证预期')
    results = []
    for ident, test in index(checks, '运动检查').items():
        device = test['device']
        key = (device, test['joint'])
        require(key in drivers, f'找不到可动关节 {key}')
        j = joints[key]
        item, jid = drivers[key]
        delta = test['delta']
        threshold = TOL_MM if j['kind'] == 'prismatic' else TOL_DEG
        require(type(delta) in (float, int) and math.isfinite(delta) and abs(delta) > threshold and
                test['unit'] == j['unit'], f'{ident} 增量或单位无效')
        target = j['q_init'] + delta
        require(j['limits'][0] - 1e-8 <= target <= j['limits'][1] + 1e-8, f'{ident} 运动超限')
        step = delta / 1000 if j['kind'] == 'prismatic' else math.radians(delta)
        data.joint(jid).qpos[0] += step
        after = measure()
        # Independent parent-space transform for the requested motion, including off-axis pivots.
        parent = before[device, scenes[device][item[1]]['parent']]
        axis = parent[:3, :3] @ j['axis']
        pivot = (parent @ [*j['origin_m'], 1])[:3]
        move = np.eye(4)
        if j['kind'] == 'prismatic':
            move[:3, 3] = step * axis
        else:
            move = rotation(axis, step)
            move[:3, 3] = pivot - move[:3, :3] @ pivot
        _check_pose(move @ before[item], after[item], f'{ident} 主动杆')
        observed = {}
        for group in ('follows', 'stationary'):
            for d in test.get(group, []):
                require((d, None) in ids and d not in observed, f'{ident} 观测设备缺失或重复 {d}')
                observed[d] = ((d, None), group)
            for ref in test.get(group + '_links', []):
                d, link = ref['device'], ref['link']
                label = d + '#' + link
                require(label not in observed, f'{ident} 观测节点重复 {label}')
                observed[label] = ((d, _node(scenes[d], link)['id']), group)
        require(observed, f'{ident} 没有随动或静止观测对象')
        measurements = {}
        for label, (body, group) in observed.items():
            # A full turn may leave the measured transform unchanged. Inspect ancestry as well.
            ancestor = ids[body]
            while ancestor and ancestor != ids[item]:
                ancestor = model.body_parentid[ancestor]
            require((ancestor == ids[item]) == (group == 'follows'),
                    f'{ident} {label} 随动层级与预期位姿不符')
            expected = move @ before[body] if group == 'follows' else before[body]
            measurements[label] = dict(expected=group, change=_error(before[body], after[body]),
                                       error=_check_pose(expected, after[body], f'{ident} {label}'))
        port_errors = check_ports(after)
        data.qpos[:] = model.qpos0
        for body, restored in measure().items():
            _check_pose(before[body], restored, f'{ident} 复位 {body}')
        if child_changes is not None:
            # The active link need not be included in the independent observations.
            # Keep its measured motion separate from the published handoff report.
            child_changes[ident] = _error(before[item], after[item])
        results.append(dict(id=ident, passed=True, device=device, joint=key[1], unit=j['unit'],
                            q_init=j['q_init'], target=target, measurements=measurements,
                            fixed_pair_errors=port_errors, returned_to_initial=True))
    resources.verify()
    return dict(passed=True, engine='MuJoCo ' + mujoco.__version__, mode='kinematics_only',
                tolerance_mm=TOL_MM, tolerance_deg=TOL_DEG, initial_errors=initial, results=results)

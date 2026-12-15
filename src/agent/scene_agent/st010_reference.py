"""Extract A's reference input from the public RobotCell sample, without writing to it.

The sample already has AML InternalLinks and implicit attachment frames. They serve
as evidence for B during integration until an independently authored A package exists.
"""
from pathlib import Path

import numpy as np

from .common import SceneError
from .handoff_motion import joints_of, load_devices
from .package_import import inspect_package
from .resources import children, tag


def _one(items, label):
    items = list(items)
    if len(items) != 1:
        raise SceneError(f'ST010 参考样例需要唯一的{label}，找到 {len(items)} 个', 'resource_import')
    return items[0]


def _pose(matrix):
    """Remove only roundoff from the sample's six-decimal COLLADA rotations."""
    result = matrix.copy()
    u, s, vt = np.linalg.svd(result[:3, :3])
    if max(abs(s - 1)) > 1e-5 or np.linalg.det(u @ vt) < 0:
        raise SceneError('ST010 安装位姿包含缩放或镜像', 'resource_import')
    result[:3, :3] = u @ vt
    return result


def _refs(component, interfaces, kind):
    for ident in component['interfaces']:
        interface = interfaces[ident]
        attrs = interface['attributes']
        if (interface['class'].endswith('/COLLADAInterface') and
                attrs.get('refType', {}).get('value') == kind):
            yield {k: v['value'] for k, v in attrs.items()}


def _root_uri(resources, aml, ref):
    path, root = resources.element(aml, ref['refURI'])
    if tag(root) == 'COLLADA':
        active = _one(root.findall('./{*}scene/{*}instance_visual_scene'), '活动视觉场景')
        path, root = resources.element(path, active.get('url', ''))
    if tag(root) == 'visual_scene':
        root = _one(children(root, 'node'), '设备根节点')
    if tag(root) != 'node' or not root.get('id'):
        raise SceneError('ST010 设备缺少可引用的视觉根节点', 'resource_import')
    return resources.relative(path) + '#' + root.get('id')


def _port(aml, resources, interface, components, interfaces, devices, scenes):
    component = components[interface['component_id']]
    device = component['id']
    while device not in devices:
        if device not in components:
            raise SceneError('安装端口不在设备范围内', 'resource_import')
        device = components[device]['parent_id']
    ref = _one(_refs(component, interfaces, 'implicit'), '安装点 COLLADA 引用')
    path, selected = resources.element(aml, ref['refURI'])
    for segment in ref['target'].removeprefix('./').split('/'):
        selected = _one((n for n in selected if segment in (n.get('sid'), n.get('id'))), segment)
    file = resources.relative(path)
    nodes = scenes[device]
    target = _one((n for n in nodes.values() if n['source_file'] == file and
                   ((selected.get('id') and n['source_id'] == selected.get('id')) or
                    (selected.get('sid') and n['sid'] == selected.get('sid')))), '安装点实例')
    # An implicit frame usually has only a sid. Use the nearest moving ancestor
    # for a host, or the nearest addressable base node for a fixed guest.
    ancestors = []
    cursor = target
    while cursor is not None:
        if cursor['source_id']:
            ancestors.append(cursor)
        cursor = nodes.get(cursor['parent'])
    moving = [n for n in ancestors if n.get('joint') and not n['joint']['locked']]
    if not ancestors:
        raise SceneError('安装点缺少可引用的连杆', 'resource_import')
    link = (moving or ancestors)[0]
    _one((n for n in nodes.values() if n['source_id'] == link['source_id']), '安装连杆')
    local = _pose(np.linalg.inv(link['world']) @ target['world'] @ component['local'])
    pose = devices[device]['local'] @ _pose(link['world']) @ local
    port = dict(id=interface['id'], device=device, name=interface['name'],
                link=link['source_id'], local=local.tolist())
    return port, pose, bool(moving), ref


def _checks(devices, scenes, rail, robot, tool):
    joints = joints_of(scenes)

    def axis(device, name):
        node = _one((n for n in scenes[device].values()
                     if n.get('joint', {}).get('name') == name and not n['joint']['locked']), name)
        return joints[device, node['joint']['source_id']]

    slide = axis(rail, 'Prismatic.1')
    arm = [axis(robot, f'Joint_{i}') for i in range(1, 7)]
    checks = []
    for i, joint in enumerate([slide, *arm]):
        device = joint['device']
        follows = [robot, tool] if i == 0 else [tool]
        delta, unit = (100, 'mm') if i == 0 else (10, 'deg')
        if joint['unit'] != unit or joint['q_init'] + delta > joint['limits'][1]:
            raise SceneError('ST010 测试增量或单位不适用：' + joint['id'], 'resource_import')
        checks.append(dict(id=f'J{i}_10deg' if i else 'rail_100mm', device=device,
                           joint=joint['id'], delta=delta, unit=unit, follows=follows,
                           follows_links=[dict(device=robot, link=j['child']) for j in arm[i:]],
                           stationary=[d for d in devices if d != device and d not in follows]))
    return checks


def _device_index(package, aml, manifest, station, scope):
    """Flatten explicit instances in a public AML subtree, preserving station poses."""
    components = {c['id']: c for c in manifest['components']
                  if c['id'] == scope['id'] or c['source'].startswith(scope['source'] + '/')}
    interfaces = {i['id']: i for i in manifest['interfaces'] if i['component_id'] in components}
    devices = {}
    for cid, c in components.items():
        refs = list(_refs(c, interfaces, 'explicit'))
        if not refs:
            continue
        uri = _root_uri(package, aml, _one(refs, '设备 DAE'))
        role_path = c['role'].get('RefBaseRoleClassPath', '')
        role = role_path.split('/')[-1].lower()
        # The sample labels the KRC4 control cabinet with the same CAEX role as a clamp.
        if 'KRC4_Robotersteuerschrank' in uri:
            role = 'controller'
        local = np.linalg.inv(station['world']) @ c['world']
        devices[cid] = dict(id=cid, name=c['name'], parent_id=station['id'], role=role,
                            role_path=role_path, uri=uri, local=local.tolist())
    return components, interfaces, devices


def reference_input(aml: Path, *, whole_station: bool = False) -> dict:
    """Return a JSON-compatible reference for the robot group or all of ST010.

    Device transforms remain relative to ST010 even for the smaller group.
    Resolve all relative URIs against aml.parent.
    """
    aml = Path(aml).resolve()
    package, manifest = inspect_package(aml)
    station = _one((c for c in manifest['components'] if c['name'] == 'ST010'), 'ST010 工位')
    group = _one((c for c in manifest['components'] if c['name'] == '010RB_100'
                  and c['parent_id'] == station['id']), '010RB_100 设备组')
    scope = station if whole_station else group
    components, interfaces, devices = _device_index(package, aml, manifest, station, scope)

    resources, scenes = load_devices(aml.parent, list(devices.values()))
    ports, pairs, internal, frames, edges = [], [], [], {}, []
    for row in manifest['connections']:
        if row['owner'] not in components:
            continue
        if any(row.get(side) not in interfaces for side in ('a', 'b')):
            raise SceneError('ST010 连接端点无法解析：' + row['name'], 'resource_import')
        endpoints = [_port(aml, resources, interfaces[row[side]], components, interfaces,
                           devices, scenes) for side in ('a', 'b')]
        if endpoints[0][0]['device'] == endpoints[1][0]['device']:
            internal.append(dict(id=row['id'], name=row['name'], device=endpoints[0][0]['device']))
            continue
        host, hp, _, href = _one((e for e in endpoints if e[2]), '主动安装端')
        guest, gp, _, gref = _one((e for e in endpoints if not e[2]), '基座安装端')
        ports.extend([host, guest])
        frames.update({host['id']: href, guest['id']: gref})
        edges.append((host['device'], guest['device']))
        pairs.append(dict(id=row['id'], host=host['id'], guest=guest['id'],
                          offset=_pose(np.linalg.inv(hp) @ gp).tolist(),
                          evidence=f"AML InternalLink {row['name']}，偏移由初态两端安装点推导"))

    robot = _one((d for d in devices if devices[d]['role'] == 'robot'), '机器人')
    rail = _one((h for h, g in edges if g == robot), '机器人导轨')
    tool = _one((g for h, g in edges if h == robot), '末端夹具')
    devices[rail]['role'], devices[tool]['role'] = 'rail', 'gripper'
    checks = _checks(devices, scenes, rail, robot, tool)
    source = dict(kind='public_aml_reference', file=aml.name, sha256=manifest['source']['sha256'],
                  scope=station['name'] + scope['source'][len(station['source']):],
                  device_paths={d: components[d]['source'] for d in devices},
                  port_references=frames, internal_links=internal,
                  resource_sha256={k: v['sha256'] for k, v in sorted(resources.records.items())})
    resources.verify()
    package.verify()
    return dict(station=dict(id=station['id'], name=station['name']), devices=list(devices.values()),
                ports=ports, pairs=pairs, checks=checks, source=source)

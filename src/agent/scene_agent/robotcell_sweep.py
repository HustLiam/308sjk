"""Public RobotCell regression fixture. Exercise every unlocked axis of each instance."""
from collections import defaultdict
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np

from .handoff_motion import TOL_DEG, TOL_MM, joints_of, load_devices, require
from .package_import import frame, inspect_package
from .resources import attributes
from .robotcell_mounts import prepare_tool_installations
from .st010_reference import _device_index, _one, _port, _pose, _refs


def _instances(components, devices, owner):
    if owner in devices:
        return [owner]
    prefix = components[owner]['source'] + '/'
    matches = [d for d in devices if components[d]['source'].startswith(prefix)]
    require(matches, f'缺少装配组下的可视实例 {prefix}')
    return matches


def _mounts(aml, resources, scenes, components, interfaces, devices, station, connections, amended):
    """Resolve physical frames separately from the profile used for expected motion."""
    ports, pairs, provenance, internal, competing = {}, [], {}, [], []
    pending = defaultdict(list)

    def root_ports(owner, fid, name, world):
        # A structure with no DAE of its own can contain several independently
        # referenced geometries. Keep each original instance and the common source port.
        instances = _instances(components, devices, owner)
        for d in instances:
            root = scenes[d]['0']
            pose = np.linalg.inv(station['world']) @ world
            local = np.linalg.inv(devices[d]['local'] @ root['world']) @ pose
            pid = fid if len(instances) == 1 else fid + '_' + d
            port = dict(id=pid, name=name, device=d, link=root['source_id'], local=_pose(local).tolist())
            yield port, pose, False, dict(assembly=owner, source_port=fid)

    def endpoints(fid):
        interface = interfaces[fid]
        src = components[interface['component_id']]
        if list(_refs(src, interfaces, 'implicit')):
            return [_port(aml, resources, interface, components, interfaces, devices, scenes)]
        owner = src['parent_id']
        require(owner in components and src['role']['RefBaseRoleClassPath'].endswith('/Frame'),
                '非几何安装端缺少明确的 AML Frame')
        return list(root_ports(owner, fid, interface['name'], src['world'] @ frame(interface['attributes'])))

    def connect(ident, host, guest, evidence):
        hp, gp = host[0], guest[0]
        require(not guest[2], '固定安装的客端不能是活动连杆')
        for port, _, _, ref in (host, guest):
            require(port['id'] not in ports or ports[port['id']] == port, '同一端口的定位发生冲突')
            ports[port['id']] = port
            provenance[port['id']] = ref
        pairs.append(dict(id=ident, host=hp['id'], guest=gp['id'], evidence=evidence,
                          offset=_pose(np.linalg.inv(host[1]) @ guest[1]).tolist()))

    for row in connections:
        if row['owner'] not in components:
            continue
        require(all(row.get(k) in interfaces for k in ('a', 'b')), '安装端点未解析 ' + row['name'])
        left, right = endpoints(row['a']), endpoints(row['b'])
        require(len(left) == 1, '主端需要唯一的设备实例')
        for b in right:
            a = left[0]
            ad, bd = a[0]['device'], b[0]['device']
            if ad == bd:
                internal.append(dict(id=row['id'], name=row['name'], device=ad))
                continue
            ident = row['id'] if len(right) == 1 else row['id'] + '_' + bd
            # For static pedestal-to-robot mounts the pedestal carries the base.
            support = components[components[bd]['parent_id']]['name']
            if b[2] or (not a[2] and devices[ad]['role'] == 'robot' and
                        support in {'030GES190', '030GES290', '030GES390'}):
                a, b = b, a
            pending[frozenset((ad, bd))].append((ident, a, b, row['name']))

    for alternatives in pending.values():
        if len(alternatives) > 1:
            # The public 030WZD180 has both a base and a wrist reference.
            selected = _one((r for r in alternatives if r[1][2]), '活动安装端')
            for alt in alternatives:
                if alt is not selected:
                    competing.append(dict(id=alt[0], name=alt[3], used=selected[0],
                                          reason='同一设备对另有活动端安装，保留静态引用供复查'))
        else:
            selected = alternatives[0]
        key, host, guest, name = selected
        connect(key, host, guest, 'AML InternalLink ' + name + '，保持源装配初态')

    if amended is not None:
        # prepare_tool_installations has checked the public hierarchy, DAE hashes
        # and adapter offset. Consume its simulated initial link without editing the AML.
        xml = ET.fromstring(amended)
        extra = []
        for name in ('InitialMountedTool', 'InitialRobotSide'):
            node = _one((el for el in xml.findall('.//InternalElement')
                         if el.find(f"./ExternalInterface[@Name='{name}']") is not None), name)
            port = node.find(f"./ExternalInterface[@Name='{name}']")
            owner = node.get('ID')
            world = components[owner]['world'] @ frame(attributes(port))
            extra.append(_one(root_ports(owner, port.get('ID'), name, world), name))
        if not any(p['host'] == extra[0][0]['id'] for p in pairs):
            connect('initial_tool_030', *extra, '公开样例图 26 的初始工具挂接，仅用于隔离仿真')
    return list(ports.values()), pairs, provenance, internal, competing


def _steps(joint, rail=False):
    """Probe both sides independently, never cross a limit or count a zero move."""
    unit = joint['unit']
    low, high = joint['limits']
    q = joint['q_init']
    limit = 100 if rail else 10
    minimum = TOL_DEG if unit == 'deg' else TOL_MM
    steps = [sign * min(limit, room) for sign, room in ((1, high-q), (-1, q-low)) if room > minimum]
    require(steps, '可用行程低于测量分辨率 ' + joint['id'])
    return steps


def _checks(components, devices, scenes, profile):
    # Expected tools come from the independent public installation profile, never
    # inferred by walking the B assembly currently under test.
    active = joints_of(scenes)
    robots = {}
    for wrist in profile['wrist_mounts']:
        d = wrist['robot']
        if d not in devices:
            continue
        arm = [_one((row for (dev, jid), row in active.items() if dev == d and
                     jid.endswith('_Joint_' + str(i))), f'{d} J{i}') for i in range(1, 7)]
        require(arm[-1]['id'] == wrist['wrist_joint'], '腕部关节与公开资料不一致')
        mounted = [k for owner in wrist['mounted'] for k in _instances(components, devices, owner)]
        fixed = [k for owner in wrist['stationary'] for k in _instances(components, devices, owner)]
        require(not set(mounted).intersection(fixed), '公开资料随动和固定设备冲突')
        robots[d] = (arm, mounted)
    require({d for d, row in devices.items() if row['role'] == 'robot'} == set(robots),
            '缺少机器人的独立随动预期')
    checks = []
    for ordinal, ((device, jid), joint) in enumerate(active.items(), 1):
        rail = devices[device]['name'] == '010GES191'
        follows, moving, fixed = [], [], []
        if rail or device in robots:
            robot = _one((d for d in robots if devices[d]['name'].startswith('010RB_')), '上料臂') if rail else device
            arm, tools = robots[robot]
            follows = ([robot] if rail else []) + tools
            position = -1 if rail else arm.index(joint)
            moving = [dict(device=robot, link=row['child']) for row in arm[position + 1:]]
            fixed = [dict(device=robot, link=row['child']) for row in arm[:max(position, 0)]]
        # Include an independent observable on other instances of the same DAE.
        for (other, other_joint), row in active.items():
            if other != device and other_joint == jid and row['source_file'] == joint['source_file']:
                fixed.append(dict(device=other, link=row['child']))
        for delta in _steps(joint, rail):
            sign = 'plus' if delta > 0 else 'minus'
            checks.append(dict(id=f'axis_{ordinal:03}_{sign}', device=device, joint=jid, delta=delta,
                               unit=joint['unit'], follows=follows, follows_links=moving,
                               stationary=[d for d in devices if d not in follows], stationary_links=fixed))
    return checks


def sweep_input(aml: Path, scope='Station'):
    """Return a repeatable full-axis test index only for the known public fixture."""
    aml = Path(aml).resolve()
    package, manifest = inspect_package(aml)
    require(scope in ('Station', 'ST010', 'ST030'), '未知的测试范围')
    amended, evidence = prepare_tool_installations(aml, package, manifest)
    require(evidence['status'] == 'applied', '批量测试需使用未经修改的公开 RobotCell 参考样例')
    station = _one((c for c in manifest['components'] if c['name'] == scope), scope)
    components, interfaces, devices = _device_index(package, aml, manifest, station, station)
    for device in devices.values():
        if device['name'] == '010GES191':
            device['role'] = 'rail'
    resources, scenes = load_devices(aml.parent, list(devices.values()))
    ports, pairs, refs, internal, competing = _mounts(
        aml, resources, scenes, components, interfaces, devices, station, manifest['connections'],
        amended if scope != 'ST010' else None)
    checks = _checks(components, devices, scenes, evidence)
    diagnostics = dict(
        no_visible_geometry=[dict(device=d, path=components[d]['source'], uri=devices[d]['uri'])
                             for d, nodes in scenes.items() if not any(n['meshes'] for n in nodes.values())],
        offset_basis='从源初态反算端口间变换。距离表示坐标原点间距，不能用来证明安装面贴合。',
        port_origin_distance_mm={p['id']: float(np.linalg.norm(np.asarray(p['offset'])[:3, 3]) * 1000)
                                 for p in pairs})
    source = dict(kind='public_aml_reference', scope=scope, file=aml.name, sha256=manifest['source']['sha256'],
                  device_paths={d: components[d]['source'] for d in devices},
                  port_references=refs, internal_links=internal, competing_links=competing,
                  initial_mount='public_figure_26_simulation' if scope != 'ST010' else 'not_applicable',
                  diagnostics=diagnostics, reference=evidence['reference'],
                  resource_sha256={k: v['sha256'] for k, v in resources.records.items()})
    resources.verify()
    package.verify()
    return dict(station=dict(id=station['id'], name=station['name']), devices=list(devices.values()),
                ports=ports, pairs=pairs, checks=checks, source=source)

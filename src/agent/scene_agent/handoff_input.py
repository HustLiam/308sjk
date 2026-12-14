"""Snapshot the A → B handoff or a single COLLADA device for motion authoring."""
from hashlib import sha256
import json
import math
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
import xml.etree.ElementTree as ET

import numpy as np

from .common import canonical
from .handoff_motion import _LinkReader, index, joints_of, load_devices, require
from .resources import PackageResources, child, tag


def _single(name, uri, kind, **details):
    device = dict(id='device_01', name=name, parent_id='station', role='device',
                  uri=uri, local=np.eye(4).tolist())
    return dict(station=dict(id='station', name=name), devices=[device], ports=[], pairs=[],
                joints=[], checks=[], source=dict(kind=kind, **details))


def _turntable(path):
    """Four independently addressable static CAD parts. No bindings or animation."""
    doc = ET.Element('COLLADA', version='1.5.0', xmlns='http://www.collada.org/2008/03/COLLADASchema')
    asset = ET.SubElement(doc, 'asset')
    for field in ('created', 'modified'):
        ET.SubElement(asset, field).text = '2026-12-14T00:00:00Z'
    ET.SubElement(asset, 'unit', name='millimeter', meter='0.001')
    ET.SubElement(asset, 'up_axis').text = 'Z_UP'
    geometries = ET.SubElement(doc, 'library_geometries')
    scene = ET.SubElement(ET.SubElement(doc, 'library_visual_scenes'), 'visual_scene', id='visual')
    root = ET.SubElement(scene, 'node', id='root', name='转盘演示台')

    def disk(radius, x=0, y=0, n=64):
        return [(x + radius * math.cos(t), y + radius * math.sin(t))
                for t in np.arange(n) * (2 * math.pi / n)]

    def box(x, y, w, d):
        return [(x-w, y-d), (x+w, y-d), (x+w, y+d), (x-w, y+d)]

    def part(key, name, solids, offset='0 0 0'):
        # Extrude convex outlines into a single triangle mesh for each part.
        xyz, indices = [], []
        for outline, bottom, top in solids:
            start, n = len(xyz) // 3, len(outline)
            xyz.extend(v for z in (bottom, top) for x, y in outline for v in (x, y, z))
            for i in range(n):
                a, b = start + i, start + (i+1) % n
                indices.extend([a, b, b+n, a, b+n, a+n])
                if 0 < i < n-1:
                    indices.extend([start, b, a, start+n, a+n, b+n])
        mesh = ET.SubElement(ET.SubElement(geometries, 'geometry', id=key+'_mesh'), 'mesh')
        src = ET.SubElement(mesh, 'source', id=key+'_points')
        arr = ET.SubElement(src, 'float_array', id=key+'_xyz', count=str(len(xyz)))
        arr.text = ' '.join(format(v, '.10g') for v in xyz)
        accessor = ET.SubElement(ET.SubElement(src, 'technique_common'), 'accessor',
                                 source='#'+key+'_xyz', count=str(len(xyz)//3), stride='3')
        for axis in 'XYZ':
            ET.SubElement(accessor, 'param', name=axis, type='float')
        verts = ET.SubElement(mesh, 'vertices', id=key+'_verts')
        ET.SubElement(verts, 'input', semantic='POSITION', source='#'+key+'_points')
        faces = ET.SubElement(mesh, 'triangles', count=str(len(indices)//3))
        ET.SubElement(faces, 'input', semantic='VERTEX', source='#'+key+'_verts', offset='0')
        ET.SubElement(faces, 'p').text = ' '.join(map(str, indices))
        node = ET.SubElement(root, 'node', id=key, name=name)
        ET.SubElement(node, 'translate').text = offset
        ET.SubElement(node, 'instance_geometry', url='#'+key+'_mesh')

    bolts = [(x, y) for x in (-192, 192) for y in (-170, 170)]
    part('base', '底座', [(box(0, 0, 225, 205), 0, 32), (disk(155), 32, 108),
                         (disk(166), 108, 120)] + [(disk(13, x, y, 6), 32, 48) for x, y in bolts])
    part('turntable', '转盘', [(disk(195), 0, 38), (disk(187), 38, 49),
                            (box(193, 0, 8, 17), 8, 32)], '0 0 120')
    part('pointer', '指针', [(disk(34), 0, 37), (box(74, 0, 58, 13), 10, 34),
                           ([(130, -35), (184, 0), (130, 35)], 10, 34)], '0 0 169')
    part('workpiece', '工件', [(box(0, 0, 45, 35), 0, 82), (disk(23), 82, 108)], '0 -116 169')
    ET.SubElement(ET.SubElement(doc, 'scene'), 'instance_visual_scene', url='#visual')
    ET.ElementTree(doc).write(path, encoding='utf-8', xml_declaration=True)


def _demo(root):
    path = root / 'dae_lib/turntable.dae'
    path.parent.mkdir()
    _turntable(path)
    source = _single('转盘演示台', 'dae_lib/turntable.dae#root', 'static_demo',
                     note='演示模型包含底座、转盘、指针和工件，输入 DAE 仅含静态几何。')
    device = source['devices'][0]['id']
    source['joints'] = [dict(device=device, id='J1', kind='revolute', unit='deg', parent='base',
                             child='turntable', axis=[0, 0, 1], origin_m=[0, 0, .12], followers=['pointer'],
                             q_init=0, zero=0, limits=[-90, 90],
                             evidence='底座与转盘的圆柱面同轴。采用 Z 轴，零位、±90° 范围和指针随动均为仿真假设。')]
    source['checks'] = [dict(id='demo_rotation', device=device, joint='J1', delta=45, unit='deg',
                             follows_links=[dict(device=device, link='pointer')],
                             stationary_links=[dict(device=device, link=k) for k in ('base', 'workpiece')],
                             evidence='演示假设。转盘带动指针，工件暂时固定。可在预览中调整。')]
    return source


def _copy(resources, target):
    """Copy only the referenced DAE closure. Never mirror arbitrary sibling files."""
    for rel, record in resources.records.items():
        data = (resources.root / rel).read_bytes()
        require(sha256(data).hexdigest() == record['sha256'], '读取过程中源文件已变更，请重新导入。')
        dest = target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open('xb') as stream:
            stream.write(data)


def _rail(root):
    """Derive the exercise from the installed public example, never a previous run."""
    from .st010_reference import reference_input

    public = Path(__file__).resolve().parents[3] / 'AML_RobotCell_en_public/AML_RobotCell_en'
    source = reference_input(public / 'AmlDocument.aml')
    resources, scenes = load_devices(public, source['devices'])
    _copy(resources, root)
    rail = next(d['id'] for d in source['devices'] if d['role'] == 'rail')
    check = next(c for c in source['checks'] if c['device'] == rail)
    slide = joints_of({rail: scenes[rail]})[rail, check['joint']]
    rel = slide.pop('source_file')
    cable = 'KL1500_3.1_Kabel'
    nodes = scenes[rail]
    require(any(n['source_id'] == cable and nodes[n['parent']]['source_id'] == slide['child']
                for n in nodes.values()), '公开样例的滑台与电缆安装关系已变化。')
    doc = resources.document(public / rel)[0]
    for elem in list(doc):
        if tag(elem) in ('library_joints', 'library_kinematics_models', 'library_articulated_systems',
                         'library_kinematics_scenes'):
            doc.remove(elem)
    scene = child(doc, 'scene')
    scene.remove(child(scene, 'instance_kinematics_scene'))
    ET.ElementTree(doc).write(root / rel, encoding='utf-8', xml_declaration=True)

    slide.update(zero=0.0, followers=[cable], evidence='采用 KL1500 原始运动副与电缆随动关系，零位 0 mm 为仿真假设。')
    slide['alternatives'] = [dict(slide, followers=[], evidence='错误对照。将电缆留在底座。')]
    source['joints'] = [slide]
    check['follows_links'].append(dict(device=rail, link=cable))
    source['source'].update(kind='static_rail_exercise', note='已从副本中移除导轨运动学，其他设备保留原始绑定。')
    return source


class _InputFiles(PackageResources):
    """Match the DAE-only URI subset accepted by the independent handoff inspector."""
    def resolve(self, owner, uri):
        ref = urlsplit(uri.replace('\\', '/'))
        raw = unquote(ref.path).replace('\\', '/')
        require(not (ref.scheme or ref.netloc or ref.query or ':' in raw or raw.startswith('/')
                     or '..' in raw.split('/')), 'DAE 仅支持资源目录内的相对引用。')
        path, fragment = super().resolve(owner, uri)
        require(path.suffix.lower() == '.dae', '设备资源必须是 DAE。')
        return path, fragment

    def document(self, path):
        require(path.stat().st_size <= 64 * 1024 * 1024, '单个 DAE 文件不能超过 64 MiB。')
        doc, ids = super().document(path)
        require(tag(doc) == 'COLLADA', '设备文件不是 COLLADA。')
        return doc, ids


def _entry(resources, path):
    """Give the active scene an addressable root without shifting any part."""
    doc, ids = resources.document(path)
    refs = doc.findall('./{*}scene/{*}instance_visual_scene')
    require(len(refs) == 1, 'DAE 缺少唯一的活动视觉场景。')
    ref = refs[0].get('url', '')
    visual = ids.get(unquote(ref[1:])) if ref.startswith('#') else None
    require(visual is not None and tag(visual) == 'visual_scene', '请指定 DAE 文件中的活动视觉场景。')
    roots = [c for c in visual if tag(c) in ('node', 'instance_node')]
    require(roots, 'DAE 的活动视觉场景没有设备节点。')
    changed = False
    if len(roots) != 1 or tag(roots[0]) != 'node':
        wrapper = ET.Element(visual.tag[:-len('visual_scene')] + 'node', name=path.stem)
        visual.insert(list(visual).index(roots[0]), wrapper)
        for node in roots:
            visual.remove(node)
            wrapper.append(node)
        top = wrapper
    else:
        top = roots[0]
    for i, node in enumerate(doc.findall('.//{*}node')):
        if not node.get('id'):
            key = f'part_{i:03d}'
            while key in ids:
                key += '_'
            ids[key] = node
            node.set('id', key)
            changed = True
    return top.get('id'), changed


def _json(path):
    def unique(pairs):
        row = dict(pairs)
        require(len(row) == len(pairs), 'JSON 存在同名字段，请删除重复定义。')
        return row
    require(path.stat().st_size <= 64 * 1024 * 1024, '索引或运动资料过大。')
    data = path.read_bytes()
    payload = json.loads(data.decode('utf-8-sig'), object_pairs_hook=unique)
    canonical(payload)  # Reject NaN and infinity before any calculation.
    require(isinstance(payload, dict), '请提供 JSON 对象。')
    return payload, sha256(data).hexdigest()


def _local(value, suffixes):
    require(isinstance(value, (str, Path)) and str(value).strip()
            and not str(value).replace('\\', '/').startswith('//'), '请选择本机设备资料。')
    path = Path(value).resolve()
    require(path.suffix.lower() in suffixes and path.is_file(), '找不到对应文件，请检查路径和文件类型。')
    return path


def _file_input(root, path, joint_path):
    path = _local(path, ('.dae', '.json'))
    single = path.suffix.lower() == '.dae'
    if single:
        resources = _InputFiles(path.parent)
        name, changed = _entry(resources, path)
        uri = quote(path.name) + '#' + quote(name)
        _LinkReader(resources).scene(path.parent / 'Main.dae', uri)
        _copy(resources, root / 'dae_lib')
        if changed:
            doc, _ = resources.document(path)
            ET.ElementTree(doc).write(root / 'dae_lib' / path.name, encoding='utf-8', xml_declaration=True)
        source = _single(path.stem, 'dae_lib/' + uri, 'single_dae', file=path.name,
                         sha256=resources.records[path.name]['sha256'], normalized_nodes=changed)
    else:
        source, checksum = _json(path)
        station = source.get('station')
        require(isinstance(station, dict) and station.get('id') and station.get('name')
                and isinstance(source.get('devices'), list) and source['devices'],
                '请提供 A 侧包含 station、devices 的 index.json。')
        source.setdefault('source', dict(kind='assembly_index'))
        require(isinstance(source['source'], dict), '索引的 source 必须为对象。')
        source['source']['index_sha256'] = checksum
        resources = _InputFiles(path.parent)
        for device in source['devices']:
            require(isinstance(device, dict) and device.get('parent_id') == station['id']
                    and all(isinstance(device.get(k), str) and device[k].strip()
                            for k in ('id', 'name', 'role')) and 'local' in device,
                    '设备记录需包含 id、name、role、parent_id 和相对工位的 local。')
            require(isinstance(device.get('uri'), str)
                    and device['uri'].startswith('dae_lib/'), '索引应引用同目录下的 dae_lib 设备文件。')
            _LinkReader(resources).scene(path.parent / 'Main.dae', device['uri'])
        require(all(rel.startswith('dae_lib/') for rel in resources.records), '设备资料必须位于 dae_lib 目录。')
        _copy(resources, root)
    if joint_path:
        supplements, checksum = _json(_local(joint_path, ('.json',)))
        require(set(supplements) <= {'joints', 'checks'} and any(supplements.values()),
                '运动资料请提供 joints 和可选 checks。')
        for key, rows in supplements.items():
            require(isinstance(source.get(key, []), list) and isinstance(rows, list)
                    and all(isinstance(r, dict) for r in rows),
                    f'{key} 应为记录数组。')
            source.setdefault(key, []).extend(rows)
        source['source']['motion_sha256'] = checksum
    _complete_checks(source, root, single)
    return source


def _complete_checks(source, root, single):
    from .robotcell_sweep import _steps

    for key in ('joints', 'checks', 'ports', 'pairs'):
        rows = source.setdefault(key, [])
        require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows), f'{key} 应为记录数组。')
        if single:
            for row in rows:
                row.setdefault('device', 'device_01')
    _, scenes = load_devices(root, source['devices'])
    drives = joints_of(scenes)
    existing = set(drives)
    for row in source['joints']:
        require({'device', 'id', 'parent', 'child', 'kind', 'unit', 'axis', 'origin_m',
                 'q_init', 'zero', 'limits'} <= row.keys(), '关节资料缺少轴线、父子连杆、初始值、零位或限位。')
        require(all(isinstance(row[k], str) and row[k].strip() for k in ('id', 'device', 'parent', 'child'))
                and isinstance(row['limits'], list) and len(row['limits']) == 2
                and all(type(x) in (int, float) for x in [*row['limits'], row['q_init'], row['zero']])
                and isinstance(row.get('followers', []), list), '请检查关节标识、读数、限位和随动件列表。')
        key = row['device'], row['id']
        require(key not in drives and row['device'] in scenes, '关节重复定义或设备不存在。')
        drives[key] = row
    if single and len(drives) == 6 and all(row['kind'] == 'revolute' for row in drives.values()):
        source['devices'][0]['role'] = 'robot'
    require(all(all(isinstance(test.get(k), str) and test[k].strip() for k in ('id', 'device', 'joint'))
                for test in source['checks']), '运动检查需要 id、device 和 joint。')
    test_ids = set(index(source['checks'], '运动检查'))
    if not single and source['checks']:
        return  # Preserve A's stated test scope and independent expectations.
    checked = {(r['device'], r['joint']) for r in source['checks']}
    for n, ((device, ident), joint) in enumerate(drives.items(), 1):
        if (device, ident) in checked:
            continue
        key = f'preview_{n}'
        while key in test_ids:
            key += '_'
        test = dict(id=key, device=device, joint=ident, unit=joint['unit'], delta=_steps(joint)[0],
                    stationary=[device], expectation_source='feedback_simulation',
                    evidence='仿真演示，按剩余行程验证主动件和设备基准。')
        if (device, ident) not in existing:
            test['follows_links'] = [dict(device=device, link=k)
                                     for k in [joint['child'], *joint.get('followers', [])]]
            test['stationary_links'] = [dict(device=device, link=joint['parent'])]
        source['checks'].append(test)


def stage_input(folder: Path, *, path: str = '', example: str = '', joint_path: str = ''):
    """Return an editable A index and the private resource directory containing dae_lib."""
    require(example in ('', 'static', 'rail', 'st010') and (not example or not path and not joint_path),
            '请选择内置示例或指定自己的设备文件。')
    root = Path(folder) / 'input'
    root.mkdir(parents=True)
    if example == 'static':
        return _demo(root), root
    if example == 'rail':
        return _rail(root), root
    if example == 'st010':
        from .st010_motion import SAMPLE
        path = SAMPLE
    return _file_input(root, path, joint_path), root

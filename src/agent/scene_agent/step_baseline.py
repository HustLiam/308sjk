"""Build the geometry and occurrence baseline consumed by assembly_handoff."""
import argparse
from collections import defaultdict
from hashlib import sha256
import json
import math
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET

import numpy as np

from .assembly_handoff import write_main
from .collada_import import ColladaImporter, transforms
from .common import digest, publish_new, read_json, write_json
from .handoff_motion import TOL_DEG, TOL_MM, _check_pose, _read_main, index, numbers, require
from .inspect_handoff import RC, _read_dae
from .resources import PackageResources
from .step_geometry import write_part


def _selection(instances, fingerprint, layout):
    if layout is None:
        roots = [row for row in instances if row['parent_id'] is None]
        # Provisional boundaries only. A single assembly commonly wraps a whole station.
        if len(roots) == 1 and roots[0]['kind'] == 'assembly':
            roots = [row for row in instances if row['parent_id'] == roots[0]['id']]
        return {row['id']: dict(id=row['id'], name=row['name'], role='', role_path='') for row in roots}
    require(layout['source_digest'] == fingerprint, '设备归属表与 STEP 或坐标基准不符')
    chosen = index(layout['devices'], '设备归属')
    require(chosen and chosen.keys() <= {row['id'] for row in instances}, '设备归属引用了未知实例或为空')
    for key, row in chosen.items():
        for field in ('role', 'role_path'):
            require(isinstance(row.get(field), str) and row[field].strip() and row[field] != 'unassigned',
                    f'{key} 需填写已核对的 {field}')
    return chosen


def _group(instances, chosen, station):
    """Partition the tree without changing the original STEP parent or pose."""
    groups = defaultdict(list)
    owners = {}
    devices = []
    for row in instances:
        key = row['id']
        owner = owners.get(row['parent_id'])
        if key in chosen:
            if owner is not None:
                raise ValueError(f'设备边界重叠 {key} 和 {owner["id"]}')
            owner = row
            metadata = chosen[key]
            uri = 'dae_lib/device_' + row['definition'].replace(':', '_') + '.dae#device_root'
            devices.append(dict(id=key, name=metadata.get('name') or row['name'],
                                parent_id=station['id'], local=row['world'], uri=uri,
                                role=metadata['role'] or 'unassigned', role_path=metadata['role_path']))
        if owner is None:
            require(row['kind'] == 'assembly', f'零件未分配到设备 {key} {row["source_path"]}')
            continue
        owners[key] = owner
        suffix = row['occurrence'][len(owner['occurrence']):].replace('.', '_')
        row.update(device=owner['id'], link='link' + suffix if suffix else 'device_root')
        groups[owner['id']].append(row)
    return devices, groups


def _write_device(path, rows):
    root = ET.Element('COLLADA', xmlns='http://www.collada.org/2008/03/COLLADASchema', version='1.5.0')
    asset = ET.SubElement(root, 'asset')
    for field in ('created', 'modified'):
        ET.SubElement(asset, field).text = '1970-01-01T00:00:00Z'
    ET.SubElement(asset, 'unit', meter='1', name='meter')
    ET.SubElement(asset, 'up_axis').text = 'Z_UP'
    scene = ET.SubElement(ET.SubElement(root, 'library_visual_scenes'), 'visual_scene', id='active')
    nodes = {}
    for row in rows:
        is_root = row['id'] == rows[0]['id']
        parent = scene if is_root else nodes[row['parent_id']]
        node = ET.SubElement(parent, 'node', id=row['link'], name=row['product_name'] or row['name'])
        nodes[row['id']] = node
        if not is_root:
            ET.SubElement(node, 'matrix').text = numbers(row['local'])
        if row['kind'] == 'part':
            ET.SubElement(node, 'instance_node', url=row['geometry_uri'].removeprefix('dae_lib/'))
    ET.SubElement(ET.SubElement(root, 'scene'), 'instance_visual_scene', url='#active')
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding='utf-8', xml_declaration=True)


def _read_geometry(folder, design, resources):
    # RobotCell v1 defines a single, identity station frame in the active visual scene.
    reader = ColladaImporter(resources)
    # Joint IDs in RobotCell extensions are scoped to each device.
    main, _ = _read_dae(folder / 'Main.dae')
    assembly = main.find("./{*}extra/{*}technique[@profile='RobotCell']/" + RC + 'assembly')
    active, = main.findall('./{*}scene/{*}instance_visual_scene')
    visual, = main.findall('./{*}library_visual_scenes/{*}visual_scene')
    station, = visual.findall('./{*}node')
    unit = main.find('./{*}asset/{*}unit')
    require(unit is not None and float(unit.get('meter', 'nan')) == 1
            and main.findtext('./{*}asset/{*}up_axis') == 'Z_UP'
            and active.get('url') == '#' + visual.get('id', '')
            and assembly is not None and assembly.get('node') == station.get('id')
            and assembly.get('station_id') == design['station']['id']
            and np.array_equal(transforms(station, 1), np.eye(4)), '主 DAE 工位坐标或场景不符')
    devices, _, _ = _read_main(folder)
    expected = index(design['devices'], '设备')
    require(devices.keys() == expected.keys() and len(station.findall('./{*}node')) == len(devices),
            '主 DAE 与 STEP 设备实例不一致')
    links = {}
    meshes = {}
    for device, spec in devices.items():
        require(spec['uri'] == expected[device]['uri'] and spec['parent_id'] == design['station']['id'],
                f'{device} 设备引用或工位不匹配')
        scene = reader.scene(folder / 'Main.dae', spec['uri'])
        for node in scene:
            if node['meshes']:
                require(node['parent'] is not None and len(node['meshes']) == 1, '零件网格缺少唯一所属节点')
                wrapper = scene[int(node['parent'])]
                require((device, wrapper['source_id']) not in meshes, '设备节点重复引用零件')
                meshes[device, wrapper['source_id']] = node
            else:
                require((device, node['source_id']) not in links, '设备节点 ID 重复')
                links[device, node['source_id']] = node
    for geometry in design['source']['geometry'].values():
        name = geometry['uri'].split('#')[0]
        require(resources.records.get(name, {}).get('sha256') == geometry['sha256'],
                f'零件缺失或几何摘要不符 {name}')
    return devices, links, meshes, len(reader.meshes)


def verify_baseline(folder, design):
    """Compare every exported occurrence to the STEP pose, also after B's q_init binding."""
    folder = Path(folder)
    resources = PackageResources(folder)
    devices, links, meshes, definitions = _read_geometry(folder, design, resources)
    rows = design['instances']
    world = {}
    errors = {}
    for row in rows:
        key = row['id']
        parent = row['parent_id']
        world[key] = (world[parent] if parent else np.eye(4)) @ row['local']
        _check_pose(np.asarray(row['world']), world[key], key)
        if 'device' not in row:
            continue
        device = row['device']
        link = (device, row['link'])
        require(link in links, f'{key} 缺少设备节点 {link}')
        placement = devices[device]['local']
        errors[key] = _check_pose(world[key], placement @ links[link]['world'], key)
        if row['kind'] == 'part':
            geometry = meshes.get(link)
            require(geometry and geometry['source_file'] + '#' + geometry['source_id'] == row['geometry_uri'],
                    f'{key} 零件引用与 STEP 实例不符')
            _check_pose(world[key], placement @ geometry['world'], key)
    require(len(errors) == len(links) and len(meshes) == sum(r['kind'] == 'part' for r in rows),
            'DAE 含有多余或缺失的节点')
    resources.verify()
    return dict(passed=True, instances=len(rows), devices=len(devices), parts=len(meshes),
                mesh_definitions=definitions, tolerance_mm=TOL_MM, tolerance_deg=TOL_DEG,
                errors=errors)


def _finish(stage, design, chosen, groups):
    for device in design['devices']:
        path = stage / device['uri'].split('#')[0]
        if not path.exists():
            _write_device(path, groups[device['id']])
    write_main(stage, design, [])
    report = verify_baseline(stage, design)
    write_json(stage / 'index.json', design)
    write_json(stage / 'layout.json', dict(source_digest=design['source']['source_digest'],
                                          devices=list(chosen.values())))
    write_json(stage / 'baseline_check.json', report)
    return report


def regroup_baseline(draft, out, layout):
    """Rebuild only the device wrappers. Keep the parsed CAD mesh and poses unchanged."""
    design = read_json(draft / 'index.json')
    rows = design['instances']
    chosen = _selection(rows, design['source']['source_digest'], layout)
    for row in rows:
        row.pop('device', None)
        row.pop('link', None)
    design['devices'], groups = _group(rows, chosen, design['station'])
    design['source']['grouping'] = 'provided'
    shutil.copytree(draft / 'dae_lib/parts', out / 'dae_lib/parts')
    return _finish(out, design, chosen, groups)


def build_baseline(step, out, *, station_id, up_axis='Z', deflection_mm=0.1, layout=None):
    """Publish into a new directory only after recursive DAE readback and STEP pose checks."""
    from .step_reader import read_step

    step, out = Path(step).resolve(), Path(out).resolve()
    require(not out.exists(), f'输出目录已存在 {out}')
    require(isinstance(station_id, str) and station_id.strip(), '需要稳定工位 ID')
    require(math.isfinite(deflection_mm) and deflection_mm > 0, '网格偏差须为有限正数，单位 mm')
    instances, shapes, files = read_step(step, station_id, up_axis)
    station = dict(id=station_id, name=station_id)
    fingerprint = digest(dict(station=station, files=files, up_axis=up_axis))
    chosen = _selection(instances, fingerprint, layout)
    devices, groups = _group(instances, chosen, station)
    source = dict(kind='step_ap242', entry=step.name, files=files, up_axis=up_axis,
                  source_digest=fingerprint, deflection_mm=deflection_mm,
                  grouping='provided' if layout is not None else 'provisional')
    design = dict(format='robotcell.step_baseline/1', station=station, source=source,
                  devices=devices, instances=instances, joints=[], ports=[], pairs=[], checks=[])
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix='.step-') as tmp:
        stage = Path(tmp) / 'package'
        parts = stage / 'dae_lib/parts'
        parts.mkdir(parents=True)
        geometries = {}
        for definition, shape in shapes.items():
            path = parts / ('part_' + definition.replace(':', '_') + '.dae')
            count = write_part(shape, path, deflection_mm)
            geometries[definition] = dict(uri=path.relative_to(stage).as_posix() + '#part_root',
                                          triangles=count, sha256=sha256(path.read_bytes()).hexdigest())
        for row in instances:
            if row['kind'] == 'part':
                row['geometry_uri'] = geometries[row['definition']]['uri']
        source['geometry'] = geometries
        report = _finish(stage, design, chosen, groups)
        publish_new(stage, out)
    return {k: v for k, v in report.items() if k != 'errors'} | dict(grouping=source['grouping'])


def main():
    parser = argparse.ArgumentParser(description='从 AP242 总装生成 RobotCell 实例索引和三级 DAE')
    parser.add_argument('--step', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--station-id', required=True)
    parser.add_argument('--up-axis', choices=('X', 'Y', 'Z'), default='Z')
    parser.add_argument('--deflection-mm', type=float, default=0.1)
    parser.add_argument('--layout', type=Path, help='已核对设备边界和角色的 layout.json')
    args = parser.parse_args()
    try:
        result = build_baseline(args.step, args.out, station_id=args.station_id, up_axis=args.up_axis,
                                deflection_mm=args.deflection_mm,
                                layout=read_json(args.layout) if args.layout else None)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except ModuleNotFoundError as exc:
        if exc.name != 'OCP':
            raise
        parser.exit(1, '读取 STEP 需要 python -m pip install -r requirements-step.txt\n')
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        parser.exit(1, f'STEP 基线生成失败，{exc}\n')


if __name__ == '__main__':
    main()

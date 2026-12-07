"""Compose a preview station from separate, traceable DAE resource closures."""

import hashlib
import math
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import quote, unquote, urlsplit
import uuid
import xml.etree.ElementTree as ET

import numpy as np

from .collada_import import ColladaImporter
from .common import SceneError, digest
from .package_import import inspect_package
from .resources import PackageResources
from .robotcell_authoring import (
    AuthoringClarification, COLLADA_PATH, SCHEMA, SCHEMA_NAME,
    _check_scoped_coordinates, _source_joint_choices,
)

TOOL_FRAME = 'FrameOfInterest_ToolMountPoint'


def _uuid(*parts):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, '308sjk.robotcell.station/1/' + '/'.join(parts)))


def station_device_ordinals(package):
    """Recover original DAE input numbers from the authored IDs after AML reimport."""
    hashes = {row['path']: row['sha256'] for row in package['resources']}
    ordinals = {}
    for interface in package['interfaces']:
        if interface['class'] != COLLADA_PATH:
            continue
        source = unquote(interface['attributes'].get('refURI', {}).get('value', ''))
        if not source.startswith('models/source_') or source not in hashes:
            continue
        cid = interface['component_id']
        for ordinal in range(1, len(package['components'])):
            if _uuid(f'device_{ordinal:02d}', source, hashes[source]) == cid:
                ordinals[cid] = ordinal
                break
    return ordinals


def _bounds(nodes, meshes):
    mesh_bounds = {}
    for key, mesh in meshes.items():
        vertices = np.asarray(mesh['vertices']).reshape(-1, 3)
        mesh_bounds[key] = vertices.min(axis=0), vertices.max(axis=0)
    lows, highs = [], []
    for node in nodes:
        pose = node['world']
        for key in node['meshes']:
            low, high = mesh_bounds[key]
            center = pose[:3, :3] @ ((low + high) / 2) + pose[:3, 3]
            half = np.abs(pose[:3, :3]) @ ((high - low) / 2)
            lows.append(center - half)
            highs.append(center + half)
    if not lows:
        raise AuthoringClarification('模型没有可用于工位布置的场景几何。')
    corners = np.asarray([np.min(lows, axis=0), np.max(highs, axis=0)])
    if not np.isfinite(corners).all():
        raise AuthoringClarification('模型的场景边界包含非有限坐标。')
    return {'min': corners[0].tolist(), 'max': corners[1].tolist()}


def _inspect(model_paths, aliases):
    if not isinstance(model_paths, (list, tuple)) or len(model_paths) < 2:
        raise AuthoringClarification('工位装配需要至少两份 DAE 入口。')
    groups, devices = {}, []
    for index, source in enumerate(model_paths, 1):
        path = Path(source).resolve()
        if not path.is_file() or path.suffix.casefold() != '.dae':
            raise AuthoringClarification(f'请选择有效的 COLLADA DAE：{path.name}')
        if path.parent not in groups:
            groups[path.parent] = (f'models/source_{len(groups)+1:02d}', PackageResources(path.parent, aliases))
        prefix, resources = groups[path.parent]
        importer = ColladaImporter(resources)
        try:
            uri = quote(path.name)
            resolved, _ = resources.resolve(path, uri)
            if resolved != path:
                raise ValueError('模型入口不得由路径别名替换')
            nodes = importer.scene(path, uri)
            bounds = _bounds(nodes, importer.meshes)
        except (SceneError, ValueError, TypeError, KeyError) as exc:
            raise AuthoringClarification(f'{path.name} 无法读取工位几何：{exc}') from exc
        roots = {node['id'] for node in nodes if node['parent'] is None}
        name = next((node['name'] for node in nodes if node['parent'] in roots and node['name']), path.stem)
        raw = [node['joint'] for node in nodes if node.get('joint')]
        choices = _source_joint_choices(raw, importer.defaulted_joint_initials, allow_linear=True)
        joints = [{**row, 'source_file': f"{prefix}/{row['source_file']}"} for row in choices]
        relative = resources.relative(path)
        source_file = f'{prefix}/{relative}'
        sha = resources.records[relative]['sha256']
        key = f'device_{index:02d}'
        device = {'key': key, 'name': name, 'file': path.name,
                  'component_id': _uuid(key, source_file, sha), 'source_file': source_file,
                  'source_sha256': sha, 'bounds_m': bounds, 'joints': joints,
                  'unavailable_joint_count': len(raw) - len(choices)}
        tools = [node for node in nodes if node['name'] == TOOL_FRAME and (node['source_id'] or node['sid'])]
        if len(tools) == 1:
            tool = tools[0]
            device['tool_frame'] = {'name': TOOL_FRAME, 'source_node_id': tool['source_id'], 'source_sid': tool['sid'],
                                    'source_file': f"{prefix}/{tool['source_file']}",
                                    'initial_position_m': tool['world'][:3, 3].tolist(),
                                    'outward_axis': tool['world'][:3, 2].tolist()}
        devices.append(device)
    for _, resources in groups.values():
        _check_scoped_coordinates(resources, list(resources.documents))
    source_hashes = {f'{prefix}/{name}': record['sha256'] for prefix, resources in groups.values()
                     for name, record in resources.records.items()}
    return {'devices': devices, 'resources_digest': digest(source_hashes)}, list(groups.values())


def inspect_station_dae(model_paths, *, aliases=None):
    """Return geometry and supported joint facts without placing the devices."""
    inventory, _ = _inspect(model_paths, aliases)
    return inventory


def _vector(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 3
            or any(type(v) not in (float, int) for v in value)):
        raise AuthoringClarification('工位位姿须提供三个有限的位置值和三个有限的角度值。')
    try:
        converted = [0. if v == 0 else float(v) for v in value]
    except OverflowError as exc:
        raise AuthoringClarification('工位位姿数值超出范围。') from exc
    if not all(map(math.isfinite, converted)):
        raise AuthoringClarification('工位位姿须使用有限数值。')
    return converted


def _normalize_layout(layout, devices):
    if (not isinstance(layout, dict) or set(layout) != {'name', 'placements'}
            or not isinstance(layout['name'], str) or not 0 < len(layout['name'].strip()) <= 120
            or not isinstance(layout['placements'], list)):
        raise AuthoringClarification('请提供工位名称及各设备的位姿和放置依据。')
    keys = {device['key'] for device in devices}
    by_key = {}
    required = {'key', 'position_m', 'rotation_deg', 'source', 'evidence'}
    for value in layout['placements']:
        if not isinstance(value, dict) or not required <= value.keys() <= required | {'parent_key'}:
            raise AuthoringClarification('设备布局条目缺少必要字段。')
        key, parent_key = value['key'], value.get('parent_key')
        if not isinstance(key, str) or key not in keys or key in by_key:
            raise AuthoringClarification('布局须唯一对应每个 DAE 输入。')
        if parent_key is not None and (not isinstance(parent_key, str) or parent_key not in keys):
            raise AuthoringClarification(f'{key} 的安装父设备不在当前工位。')
        if value['source'] not in ('provided', 'inferred', 'assumed'):
            raise AuthoringClarification(f'{key} 缺少有效放置来源。')
        detail = value['evidence']
        if not isinstance(detail, str) or not 0 < len(detail.strip()) <= 1000:
            raise AuthoringClarification(f'{key} 缺少可追溯的放置依据。')
        by_key[key] = {'key': key, 'parent_key': parent_key, 'position_m': _vector(value['position_m']),
                       'rotation_deg': _vector(value['rotation_deg']), 'source': value['source'],
                       'evidence': detail.strip()}
    if by_key.keys() != keys:
        raise AuthoringClarification('请为所有 DAE 指定放置位姿。')
    for key in keys:
        chain = set()
        while key is not None:
            if key in chain:
                raise AuthoringClarification('设备安装父级形成闭环。')
            chain.add(key)
            key = by_key[key]['parent_key']
    return {'name': layout['name'].strip(), 'placements': [by_key[device['key']] for device in devices]}


def _attribute(owner, name, value, *, kind='xs:string', unit=None):
    node = ET.SubElement(owner, 'Attribute', Name=name, AttributeDataType=kind)
    if unit:
        node.set('Unit', unit)
    ET.SubElement(node, 'Value').text = str(value)


def _document(inventory, layout):
    root = ET.Element('CAEXFile', FileName='model_input.aml', SchemaVersion='2.15',
                      attrib={'xmlns:xsi': 'http://www.w3.org/2001/XMLSchema-instance',
                              'xsi:noNamespaceSchemaLocation': SCHEMA_NAME})
    devices = inventory['devices']
    station_id = _uuid('station', layout['name'], *(device['component_id'] for device in devices))
    station = ET.SubElement(ET.SubElement(root, 'InstanceHierarchy', Name='RobotCell'),
                           'InternalElement', Name=layout['name'], ID=station_id)
    entries = {}
    for device, pose in zip(devices, layout['placements']):
        cid = device['component_id']
        element = ET.Element('InternalElement', Name=device['name'], ID=cid)
        frame = ET.SubElement(element, 'Attribute', Name='Frame')
        coordinates = pose['position_m'] + pose['rotation_deg']
        for name, value, unit in zip(('x', 'y', 'z', 'rx', 'ry', 'rz'), coordinates, ('m',)*3 + ('deg',)*3):
            _attribute(frame, name, value, kind='xs:double', unit=unit)
        _attribute(element, 'PlacementSource', pose['source'])
        _attribute(element, 'PlacementEvidence', pose['evidence'])
        _attribute(element, 'PlacementReference', 'fixed_parent_base' if pose['parent_key'] else 'station_base')
        if tool := device.get('tool_frame'):
            frame = ET.SubElement(element, 'Attribute', Name='RobotCellToolFrame')
            _attribute(frame, 'Name', tool['name'])
            _attribute(frame, 'SourceFile', tool['source_file'], kind='xs:anyURI')
            if tool['source_node_id']:
                _attribute(frame, 'SourceNodeID', tool['source_node_id'])
            else:
                _attribute(frame, 'SourceNodeSID', tool['source_sid'])
        interface = ET.SubElement(element, 'ExternalInterface', Name='Representation',
                                  ID=_uuid(cid, 'representation'), RefBaseClassPath=COLLADA_PATH)
        _attribute(interface, 'refURI', quote(device['source_file']), kind='xs:anyURI')
        _attribute(interface, 'refType', 'explicit')
        entries[device['key']] = element
    for pose in layout['placements']:
        parent = entries[pose['parent_key']] if pose['parent_key'] else station
        parent.append(entries[pose['key']])
    library = ET.SubElement(root, 'InterfaceClassLib', Name='AutomationMLInterfaceClassLib')
    for level in COLLADA_PATH.split('/')[1:]:
        library = ET.SubElement(library, 'InterfaceClass', Name=level)
    return ET.ElementTree(root)


def _package_aliases(groups):
    aliases = {}
    for prefix, resources in groups:
        for ref in resources.references:
            uri = urlsplit(ref['uri'].replace('\\', '/'))
            raw = unquote(uri.path)
            if uri.scheme == 'file':
                requested = resources.relative(resources.root / raw.lstrip('/'))
            elif ref.get('alias'):
                owner = resources.root / ref['owner']
                requested = f'{prefix}/' + resources.relative(owner.parent / raw if raw else owner)
            else:
                continue
            resolved = f"{prefix}/{ref['path']}"
            if aliases.setdefault(requested, resolved) != resolved:
                raise AuthoringClarification(f'不同设备的包绝对引用冲突：{requested}')
    return aliases


def draft_station_from_dae(model_paths, output, *, layout, aliases=None, expected_inventory=None):
    """Stage intact DAE resources and publish a schema-checked station draft."""
    folder = Path(output).resolve()
    if folder.exists():
        raise SceneError('工位资源输出需要新目录。', 'robotcell_authoring')
    inventory, groups = _inspect(model_paths, aliases)
    if expected_inventory is not None and expected_inventory != inventory:
        raise AuthoringClarification('分析布局后设备资源已变化，请重新检查位姿。')
    plan = _normalize_layout(layout, inventory['devices'])
    tree = _document(inventory, plan)
    package_aliases = _package_aliases(groups)
    hashes = {}
    folder.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder.parent, prefix='.robotcell-') as tmp:
        stage = Path(tmp) / 'package'
        stage.mkdir()
        for prefix, resources in groups:
            resources.verify()
            for name, record in resources.records.items():
                relative = f'{prefix}/{name}'
                asset = stage / relative
                asset.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(resources.root / name, asset)
                if hashlib.sha256(asset.read_bytes()).hexdigest() != record['sha256']:
                    raise SceneError(f'建模期间 DAE 或依赖发生变化：{name}', 'robotcell_authoring')
                hashes[relative] = record['sha256']
        shutil.copyfile(SCHEMA, stage / SCHEMA_NAME)
        draft = stage / 'model_input.aml'
        tree.write(draft, encoding='utf-8', xml_declaration=True)
        _, package = inspect_package(draft, package_aliases)
        if package['schema_validation']['status'] != 'passed':
            raise SceneError('工位 AML 未通过 CAEX 2.15 XSD 校验。', 'robotcell_authoring', package['schema_validation'])
        if folder.exists():
            raise SceneError('工位资源输出需要新目录。', 'robotcell_authoring')
        stage.rename(folder)
    evidence = {'inventory': inventory, 'layout': plan, 'resource_sha256': hashes,
                'resource_aliases': package_aliases}
    return folder / 'model_input.aml', evidence

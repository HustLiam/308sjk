"""Derive RobotCell inputs only from supported, explicitly declared model data."""
import hashlib
import math
from pathlib import Path, PurePosixPath
import re
import shutil
from urllib.parse import quote
import uuid
import xml.etree.ElementTree as ET

from .collada_import import ColladaImporter
from .common import SceneError
from .package_import import inspect_package
from .resources import PackageResources, child, tag, text
from .robotcell_aml import collada_joint_records
from .robotcell_io import component_id, harness_ir, position_from_qpos, validate_mapping


SCHEMA_NAME = 'CAEX_ClassModel_V2.15.xsd'
SCHEMA = Path(__file__).resolve().parents[3] / 'AML_RobotCell_en_public' / 'AML_RobotCell_en' / SCHEMA_NAME
DEFAULT_REQUEST = '对所选设备已明确绑定的关节运行隔离位置 IO 检验，核对位置指令和实际角度反馈。'
COLLADA_PATH = 'AutomationMLInterfaceClassLib/AutomationMLBaseInterface/ExternalDataConnector/COLLADAInterface/RepresentationInterface'


class AuthoringClarification(SceneError):
    def __init__(self, question, candidates=()):
        super().__init__(question, 'robotcell_authoring')
        self.candidates = list(candidates)


def _source_joint_choices(joints, defaulted_initials=(), *, allow_linear=False):
    units = {'hinge': 'deg', **({'slide': 'mm'} if allow_linear else {})}
    result = []
    for joint in joints:
        kind = joint.get('type')
        if (joint.get('locked') or joint.get('source_unsupported') or kind not in units
                or not joint.get('source_id') or not joint.get('source_file')
                or not joint.get('initial_declared', True)
                or (joint['source_file'], joint['source_id']) in defaulted_initials):
            continue
        unit = units[kind]
        lower, upper = (position_from_qpos(value, unit) for value in joint['range'])
        initial = position_from_qpos(joint['initial'], unit)
        if all(math.isfinite(value) for value in (lower, upper, initial)) and lower <= initial <= upper and lower < upper:
            result.append({'source_file': joint['source_file'], 'source_id': joint['source_id'],
                           'name': joint['name'], 'type': kind, f'range_{unit}': [lower, upper],
                           f'initial_{unit}': initial})
    return result


def _check_scoped_coordinates(resources, files):
    # The native importer interprets asset coordinates at document scope.
    for relative in files:
        root, _ = resources.document(resources.root / relative)
        if tag(root) != 'COLLADA':
            continue
        declared = child(root, 'asset')
        if declared is None:
            declared = ET.Element('asset')
        unit = child(declared, 'unit')
        meter = float(unit.get('meter', '1')) if unit is not None else 1.
        up = text(declared, 'up_axis', 'Y_UP')
        for asset in root.iter():
            if asset is declared or tag(asset) != 'asset':
                continue
            scoped = child(asset, 'unit')
            if ((scoped is not None and float(scoped.get('meter', '1')) != meter)
                    or text(asset, 'up_axis', up) != up):
                raise AuthoringClarification(f'{relative} 使用不同的局部长度单位或向上轴。请统一坐标约定后重新导出。')


def _is_explicit_geometry(interface):
    fields = interface['attributes']
    return ('COLLADAInterface' in interface['class'] and bool(fields.get('refURI', {}).get('value'))
            and fields.get('refType', {}).get('value', 'explicit') == 'explicit')


def _mentions(component, request):
    name = component['name']
    identifiers = (component['id'], name, name.rstrip('_'), '_'.join(name.split('_')[:2]))
    return any(value and re.search(r'(?<![A-Za-z0-9_])' + re.escape(value) + r'(?![A-Za-z0-9_])', request, re.I)
               for value in identifiers)


def _discover(path, resources, package, request, selected, *, allow_linear=False):
    by_owner = {}
    for interface in package['interfaces']:
        if _is_explicit_geometry(interface):
            by_owner.setdefault(interface['component_id'], []).append(interface)
    available = {model['id']: model for model in package['components'] if model['id'] in by_owner}
    if selected is not None and selected not in available:
        raise AuthoringClarification('所选组件没有明确的 DAE 几何引用，请选择有已绑定运动学的组件。')
    named = [model for model in available.values() if _mentions(model, request)]
    if selected is None and len(named) == 1:
        selected = named[0]['id']
    candidates, gaps = [], []
    entries = [available[selected]] if selected is not None else named or available.values()
    for model in entries:
        cid = model['id']
        try:
            references = set()
            for interface in by_owner[cid]:
                uri = interface['attributes']['refURI']['value']
                asset, _ = resources.resolve(path, uri)
                references.add(resources.relative(asset))
            if selected is None:
                documents = [resources.document(resources.root / name)[0] for name in references]
                if not any(child(root, 'library_kinematics_models') is not None or
                           any(tag(node) == 'instance_node' and not node.get('url', '').startswith('#')
                               for node in root.iter()) for root in documents):
                    continue
            joints = collada_joint_records(path, resources, by_owner[cid])
            references.update(joint['source_file'] for joint in joints)
            _check_scoped_coordinates(resources, references)
        except (AuthoringClarification, ValueError, KeyError, TypeError) as exc:
            gaps.append(str(exc))
            continue
        choices = _source_joint_choices(joints, allow_linear=allow_linear)
        if choices:
            candidates.append({'component_id': cid, 'name': model['name'], 'path': model['source'],
                               'joints': choices, 'unavailable_joint_count': len(joints) - len(choices)})
    if not candidates:
        detail = (' ' + gaps[0]) if gaps else ''
        raise AuthoringClarification('没有找到同时具备场景绑定、有效轴向、限位和初态的可动关节。'
                                     '请补充带运动学的 DAE 及其关联文件，或明确待验证组件。' + detail)
    return candidates


def _scale(joint, unit):
    lower, upper = joint[f'range_{unit}']
    for step in (.01, .02, .05, .1, .2, .5, 1.):
        low = math.ceil(lower / step - 1e-7)
        high = math.floor(upper / step + 1e-7)
        if -32768 <= low < high <= 32767:
            return step
    raise AuthoringClarification(f"{joint['source_id']} 的限位或分辨率需要人工提供可用的 INT 编码比例。")


def propose_test_io(aml, request, *, aliases=None, selected_component=None, joint_ids=None):
    """Build one explicit, provenance-backed mapping for an isolated position test."""
    path = Path(aml).resolve()
    resources, package = inspect_package(path, aliases)
    if package['caex_version'] != '2.15' or package['schema_validation']['status'] != 'passed':
        raise AuthoringClarification('请补齐源 AML 引用的 CAEX 2.15 XSD 后再生成测试 IO。')
    if selected_component is not None and not isinstance(selected_component, str):
        raise ValueError('组件选择必须使用 AML 组件 ID')
    if joint_ids is not None and (not isinstance(joint_ids, list) or not joint_ids
            or any(not isinstance(item, str) or not item.strip() for item in joint_ids)
            or len(set(joint_ids)) != len(joint_ids)):
        raise ValueError('请选择不重复的源关节 ID')
    candidates = _discover(path, resources, package, request, selected_component)
    if joint_ids and selected_component is None:
        matches = [item for item in candidates if set(joint_ids) <= {joint['source_id'] for joint in item['joints']}]
        if not matches:
            raise AuthoringClarification('所选关节不能唯一对应到一个组件，请按候选列表确认。', candidates)
        candidates = matches
    if len(candidates) != 1:
        raise AuthoringClarification('检测到多个有明确运动学的组件，请选择一个进行隔离测试。', candidates)
    selected = candidates[0]
    joints = selected['joints']
    if joint_ids:
        by_id = {joint['source_id']: [other for other in joints if other['source_id'] == joint['source_id']]
                 for joint in joints}
        if any(len(by_id.get(item, [])) != 1 for item in joint_ids):
            raise AuthoringClarification('所选关节缺少限位、源 ID 不唯一或不属于当前组件，请重新选择。', candidates)
        joints = [by_id[item][0] for item in joint_ids]
    elif len({joint['source_id'] for joint in joints}) != len(joints):
        raise AuthoringClarification('不同 DAE 出现相同的关节 ID，请提交能明确对应源文件的人工 IO。', candidates)
    elif selected['unavailable_joint_count'] and re.search(
            r'全行程|全部关节|所有关节|全轴|每个关节|每轴|every joint|all joints|all axes', request, re.I):
        raise AuthoringClarification('设备存在锁定或未定义范围的关节，请确认本次测试的可用关节范围。', candidates)
    keys = {(joint['source_file'], joint['source_id']) for joint in joints}
    if len(keys) != len(joints):
        raise AuthoringClarification('设备的源关节绑定重复，请先修正 DAE 组件引用。', candidates)
    resources.verify()
    root, _ = resources.document(path)
    mapping = allocate_test_io(root, package, [{**selected, 'joints': joints}])
    from .plc_test import harness
    harness(harness_ir(mapping))
    return mapping, {'component': selected, 'selected_joints': joints,
                     'resource_sha256': {name: record['sha256'] for name, record in resources.records.items()}}


def allocate_test_io(root, package, devices):
    """Allocate names and addresses across every admitted device."""
    occupied = {int(match.group(1)) for node in root.iter()
                if (match := re.fullmatch(r'%QW(\d+)', (node.text or '').strip(), re.I))}
    free = (index for index in range(100, 1024) if index not in occupied)
    existing = {(interface['name'] or '').casefold() for interface in package['interfaces']}
    points = []
    for device in devices:
        joints = device['joints']
        prefix = 'test_' + (re.sub(r'[^a-z0-9]+', '_', device['name'].lower()).strip('_')[:24] or 'robot')
        definitions = [(f'{i:02d}_{role}', role, direction, joint)
                       for role, direction in (('target', 'output'), ('actual', 'input'))
                       for i, joint in enumerate(joints, 1)]
        definitions += [('enable', 'enable', 'output', None), ('feedback_seq', 'feedback_sequence', 'input', None)]
        while any(prefix+'_'+suffix in existing for suffix, *_ in definitions):
            prefix = 'x_' + prefix
        for suffix, role, direction, joint in definitions:
            address = next(free, None)
            if address is None:
                raise AuthoringClarification('可用的隔离测试寄存器不足，请减少关节数量。')
            name = prefix+'_'+suffix
            point = {'name': name, 'role': role, 'dir': direction, 'type': 'INT',
                     'address': f'%QW{address}', 'component_id': device['component_id']}
            if joint is not None:
                unit = 'mm' if joint['type'] == 'slide' else 'deg'
                point.update(source_file=joint['source_file'], source_id=joint['source_id'])
                point[f'{unit}_per_count'] = _scale(joint, unit)
            points.append(point)
            existing.add(name)
    return validate_mapping({'io_list': points}, allow_multiple=True)


def _package_root(model, mapping):
    roots = set()
    for item in (mapping or {}).get('io_list', []):
        if not item.get('source_file'):
            continue
        relative = PurePosixPath(item['source_file'])
        parts = relative.parts
        if (parts and len(parts) < len(model.parts) and not relative.is_absolute() and '..' not in parts
                and tuple(part.casefold() for part in model.parts[-len(parts):]) == tuple(part.casefold() for part in parts)):
            roots.add(model.parents[len(parts) - 1])
    if len(roots) > 1:
        raise AuthoringClarification('人工 IO 中同一 DAE 使用了不同的资源根目录，请确认包内相对路径。')
    return next(iter(roots), model.parent)


def draft_from_dae(model, output, *, mapping=None, aliases=None, selected_component=None):
    """Construct a minimal CAEX document around one articulated source and snapshot its dependency closure."""
    path, folder = Path(model).resolve(), Path(output).resolve()
    if path.suffix.lower() != '.dae':
        raise AuthoringClarification('请选择带运动学的 COLLADA DAE。外观网格本身无法定位可动连杆和关节。')
    if mapping is not None:
        if not isinstance(mapping, dict) or set(mapping) != {'io_list'}:
            raise ValueError('人工 IO JSON 顶层必须仅有 io_list')
        validate_mapping(mapping)
    root = _package_root(path, mapping)
    resources = PackageResources(root, aliases)
    importer = ColladaImporter(resources)
    uri = quote(path.name)
    try:
        resolved, _ = resources.resolve(path, uri)
        if resolved != path:
            raise ValueError('模型入口不得由路径别名替换')
        nodes = importer.scene(path, uri)
    except (ValueError, KeyError, TypeError) as exc:
        raise AuthoringClarification('无法装配所选 DAE，请提供锚点、连杆关系及关联资源。 '+str(exc)) from exc
    _check_scoped_coordinates(resources, list(resources.documents))
    raw = [node['joint'] for node in nodes if node.get('joint')]
    joints = _source_joint_choices(raw, importer.defaulted_joint_initials)
    if not joints or not importer.meshes:
        raise AuthoringClarification('模型缺少可用几何或已绑定的限位转动关节，请提供含网格、连杆、轴向、限位及初态的 DAE。')
    if mapping is not None:
        targets = {(item['source_file'], item['source_id']) for item in mapping['io_list'] if item['role'] == 'target'}
        matches = [(joint['source_file'], joint['source_id']) for joint in joints]
        unresolved = [f'{file}#{joint}' for file, joint in sorted(targets) if matches.count((file, joint)) != 1]
        if unresolved:
            raise AuthoringClarification('人工 IO 对应的源关节无法唯一匹配，请核对相对路径与关节 ID：'+'、'.join(unresolved))

    relative = resources.relative(path)
    if mapping is not None and selected_component and selected_component != component_id(mapping):
        raise AuthoringClarification('设备选择与人工 IO 的 component_id 不一致，请确认同一设备。')
    cid = component_id(mapping) if mapping is not None else selected_component or str(uuid.uuid5(
        uuid.NAMESPACE_URL, '308sjk.robotcell.dae/1/' + relative + '/' + resources.records[relative]['sha256']))
    if not isinstance(cid, str) or not cid.strip():
        raise ValueError('组件选择必须使用非空 ID')
    def identifier(kind):
        return str(uuid.uuid5(uuid.NAMESPACE_URL, '308sjk.robotcell.dae/1/' + cid + '/' + kind))

    roots = {node['id'] for node in nodes if node['parent'] is None}
    name = next((node['name'] for node in nodes if node['parent'] in roots and node['name']), path.stem)
    # Use the DAE scene as authored, including its root transforms.
    aml = ET.Element('CAEXFile', {'FileName': 'model_input.aml', 'SchemaVersion': '2.15',
                                'xmlns:xsi': 'http://www.w3.org/2001/XMLSchema-instance',
                                'xsi:noNamespaceSchemaLocation': SCHEMA_NAME})
    station = ET.SubElement(ET.SubElement(aml, 'InstanceHierarchy', Name='RobotCell'),
                            'InternalElement', Name='Station', ID=identifier('station'))
    device = ET.SubElement(station, 'InternalElement', Name=name, ID=cid)
    interface = ET.SubElement(device, 'ExternalInterface', Name='Representation',
                              ID=identifier('representation'), RefBaseClassPath=COLLADA_PATH)
    for field, datatype, value in (('refURI', 'xs:anyURI', quote(relative)), ('refType', 'xs:string', 'explicit')):
        ET.SubElement(ET.SubElement(interface,'Attribute', Name=field, AttributeDataType=datatype), 'Value').text = value
    library = ET.SubElement(aml, 'InterfaceClassLib', Name='AutomationMLInterfaceClassLib')
    for level in COLLADA_PATH.split('/')[1:]:
        library = ET.SubElement(library, 'InterfaceClass', Name=level)
    resources.verify()
    folder.mkdir(parents=True, exist_ok=False)
    for filename, record in resources.records.items():
        asset = folder / filename
        asset.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(resources.root / filename, asset)
        if hashlib.sha256(asset.read_bytes()).hexdigest() != record['sha256']:
            raise SceneError('建模期间源 DAE 或依赖发生变化：'+filename, 'robotcell_authoring')
    shutil.copyfile(SCHEMA, folder / SCHEMA_NAME)
    draft = folder / 'model_input.aml'
    ET.ElementTree(aml).write(draft, encoding='utf-8', xml_declaration=True)
    return draft, {'component_id': cid, 'device_name': name, 'source_file': relative,
                   'source_sha256': resources.records[relative]['sha256'], 'unavailable_joint_count': len(raw) - len(joints),
                   'resource_sha256': {n: rec['sha256'] for n, rec in resources.records.items()}}

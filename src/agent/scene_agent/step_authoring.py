"""Author a verified articulated DAE and position IO from one STEP assembly."""

from collections import defaultdict
import math
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import numpy as np

from .common import SceneError
from .robotcell_authoring import allocate_test_io
from .robotcell_io import validate_mapping
from .robotcell_station_workflow import _agent_json


JOINT_NAME = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,31}\Z')
JOINT_FIELDS = {'name', 'parent', 'child', 'followers', 'origin_mm', 'axis',
                'lower_deg', 'upper_deg', 'reference_deg', 'initial_deg'}
FEEDBACK_PROMPT = """你根据用户对隔离仿真预览的反馈提出关节修改。使用清单中的真实零件 ID。
只返回 JSON，结构为 {"joints": [...], "questions": ["..."]}。
每个关节含 name、parent、child、followers、origin_mm、axis、lower_deg、upper_deg、reference_deg、initial_deg。
origin_mm 和 axis 都以转换后的 Z 向上 STEP 装配坐标表达。reference_deg 是 STEP 导出姿态的角度读数，
initial_deg 是所需初始角。followers 是与 child 固定随动的零件 ID 数组。保留未要求修改的已有轴和数值。
同轴圆柱面只提供轴线候选，无法确定真实限位、正向或零位。只有用户给出数字或明确接受一组隔离仿真参数时才填。
已有完整可校验修改时 questions 为空，证据不足时给出具体缺项并返回空 joints。不能按照文件名假定设备或现场参数。"""


def _error(message):
    return SceneError(message, 'robotcell_authoring')


def _number(value, label):
    if type(value) not in (int, float):
        raise _error(f'{label}需要有限数值。')
    try:
        number = float(value)
    except OverflowError as exc:
        raise _error(f'{label}需要有限数值。') from exc
    if not math.isfinite(number):
        raise _error(f'{label}需要有限数值。')
    return number


def _vector(values, label):
    if not isinstance(values, list) or len(values) != 3:
        raise _error(f'{label}需要三个坐标。')
    return [_number(value, label) for value in values]


def normalize_joints(raw, facts):
    if not isinstance(raw, list) or len(raw) > len(facts['parts']) - 1:
        raise _error('关节数量不符合当前 STEP 零件清单。')
    parts = {part['id'] for part in facts['parts']}
    plan, names, children, fixed = [], set(), set(), set()
    for row in raw:
        if not isinstance(row, dict) or set(row) != JOINT_FIELDS:
            raise _error('请填齐关节名称、连杆、轴线、限位和初始角。')
        name, parent, child = (row[key] for key in ('name', 'parent', 'child'))
        if not isinstance(name, str) or not JOINT_NAME.fullmatch(name) or name.casefold() in names:
            raise _error('关节名称须唯一，使用字母开头的英文、数字或下划线。')
        if not all(isinstance(part, str) and part in parts for part in (parent, child)) or parent == child:
            raise _error(f'{name} 需要两个不同的 STEP 零件作为父子连杆。')
        if child in children:
            raise _error(f'{name} 的子连杆已经由另一条关节驱动。')
        followers = row['followers']
        if (not isinstance(followers, list) or
                any(not isinstance(part, str) or part not in parts for part in followers)):
            raise _error(f'{name} 的固定随动零件须来自当前 STEP。')
        if len(set(followers)) != len(followers) or fixed.intersection(followers):
            raise _error(f'{name} 的随动零件归属重复。')
        direction = np.asarray(_vector(row['axis'], name+' 轴向'))
        norm = np.linalg.norm(direction)
        if not math.isfinite(norm) or norm < 1e-9:
            raise _error(f'{name} 的轴向需要非零方向。')
        lower, upper, reference, initial = (_number(row[key], name+' '+label) for key, label in (
            ('lower_deg', '下限'), ('upper_deg', '上限'), ('reference_deg', 'STEP 姿态角度'), ('initial_deg', '初始角')))
        if lower >= upper or not lower <= initial <= upper:
            raise _error(f'{name} 的初始角须在有效限位内。')
        plan.append({**row, 'followers': sorted(followers),
                     'origin_mm': _vector(row['origin_mm'], name+' 轴心'),
                     'axis': (direction/norm).round(12).tolist(),
                     'lower_deg': lower, 'upper_deg': upper, 'reference_deg': reference, 'initial_deg': initial})
        names.add(name.casefold())
        children.add(child)
        fixed.update(followers)
    if plan:
        parents = {row['parent'] for row in plan}
        roots = parents - children
        if fixed & (parents | children):
            raise _error('随动零件须与主连杆分开选择。后一级关节接到主连杆。')
        if len(roots) != 1:
            raise _error('请把可动关节连成从同一个基座出发的运动树。')
        root = next(iter(roots))
        by_child = {row['child']: row['parent'] for row in plan}
        for child in children:
            seen = set()
            while child != root:
                if child in seen:
                    raise _error('关节父子关系包含循环。')
                seen.add(child)
                child = by_child[child]
    return plan


def _values(values):
    return ' '.join(format(number, '.12g') for number in values)


def _text(parent, tag, value, **attrs):
    node = ET.SubElement(parent, tag, attrs)
    node.text = str(value)
    return node


def _geometries(root, meshes):
    library = ET.SubElement(root, 'library_geometries')
    for key, item in meshes.items():
        mesh = ET.SubElement(ET.SubElement(library, 'geometry', id='mesh_'+key), 'mesh')
        source = ET.SubElement(mesh, 'source', id='positions_'+key)
        vertex_count = len(item['vertices_mm'])
        _text(source, 'float_array', _values(x for p in item['vertices_mm'] for x in p),
              id='data_'+key, count=str(vertex_count*3))
        accessor = ET.SubElement(ET.SubElement(source, 'technique_common'), 'accessor',
                                 source='#data_'+key, count=str(vertex_count), stride='3')
        for axis in 'XYZ':
            ET.SubElement(accessor, 'param', name=axis, type='float')
        vertices = ET.SubElement(mesh, 'vertices', id='verts_'+key)
        ET.SubElement(vertices, 'input', semantic='POSITION', source='#positions_'+key)
        triangles = ET.SubElement(mesh, 'triangles', count=str(len(item['faces'])))
        ET.SubElement(triangles, 'input', semantic='VERTEX', source='#verts_'+key, offset='0')
        _text(triangles, 'p', ' '.join(str(x) for face in item['faces'] for x in face))


def _kinematics(root, joints, descendants, base):
    joints_library = ET.SubElement(root, 'library_joints')
    models = ET.SubElement(root, 'library_kinematics_models')
    common = ET.SubElement(ET.SubElement(models, 'kinematics_model', id='step_kinematics'), 'technique_common')
    scenes = ET.SubElement(root, 'library_kinematics_scenes')
    motion = ET.SubElement(scenes, 'kinematics_scene', id='step_motion')
    instance = ET.SubElement(motion, 'instance_kinematics_model', url='#step_kinematics', sid='model')
    for joint in joints:
        name = joint['name']
        turn = ET.SubElement(ET.SubElement(joints_library, 'joint', id='joint_'+name, name=name),
                             'revolute', sid='rot')
        _text(turn, 'axis', _values(joint['axis']))
        limits = ET.SubElement(turn, 'limits')
        _text(limits, 'min', joint['lower_deg'])
        _text(limits, 'max', joint['upper_deg'])
        ET.SubElement(common, 'instance_joint', url='#joint_'+name, sid=name)
        axis = ET.SubElement(instance, 'newparam', sid='axis_'+name)
        _text(axis, 'SIDREF', 'step_kinematics/'+name+'/rot')
        value = ET.SubElement(instance, 'newparam', sid='value_'+name)
        _text(value, 'float', joint['initial_deg'])

    def link(parent, part):
        entry = ET.SubElement(parent, 'link', sid=part)
        for joint in descendants[part]:
            attachment = ET.SubElement(entry, 'attachment_full', joint='step_kinematics/'+joint['name'])
            _text(attachment, 'translate', _values(joint['origin_mm']))
            link(attachment, joint['child'])
    link(common, base)


def write_dae(path, facts, meshes, plan):
    """Preserve the STEP snapshot at reference_deg and apply each requested initial offset."""
    root = ET.Element('COLLADA', version='1.5.0', xmlns='http://www.collada.org/2008/03/COLLADASchema')
    asset = ET.SubElement(root, 'asset')
    for field in ('created', 'modified'):
        _text(asset, field, facts.get('exported_at', '1970-01-01T00:00:00Z'))
    ET.SubElement(asset, 'unit', name='millimeter', meter='0.001')
    _text(asset, 'up_axis', 'Z_UP')
    _geometries(root, meshes)
    parts = {part['id']: part['name'] for part in facts['parts']}
    moving = {joint['child']: joint for joint in plan}
    followers = {part for joint in plan for part in joint['followers']}
    descendants = defaultdict(list)
    for joint in plan:
        descendants[joint['parent']].append(joint)
    library = ET.SubElement(root, 'library_visual_scenes')
    visual = ET.SubElement(library, 'visual_scene', id='step_visual')
    device = ET.SubElement(visual, 'node', id='step_device', name=facts['name'])

    def add_part(parent, key):
        node = ET.SubElement(parent, 'node', id=key, name=parts[key])
        joint = moving.get(key)
        if joint:
            _text(node, 'translate', _values(joint['origin_mm']))
            if joint['reference_deg']:
                _text(node, 'rotate', _values([*joint['axis'], -joint['reference_deg']]))
            _text(node, 'rotate', _values([*joint['axis'], joint['initial_deg']]), sid='angle')
            _text(node, 'translate', _values(-point for point in joint['origin_mm']))
        ET.SubElement(node, 'instance_geometry', url='#mesh_'+key)
        for follower in joint['followers'] if joint else ():
            add_part(node, follower)
        for child in descendants[key]:
            add_part(node, child['child'])

    for key in parts:
        if key not in moving and key not in followers:
            add_part(device, key)
    if plan:
        base = next(joint['parent'] for joint in plan if joint['parent'] not in moving)
        _kinematics(root, plan, descendants, base)
    scene = ET.SubElement(root, 'scene')
    ET.SubElement(scene, 'instance_visual_scene', url='#step_visual')
    if plan:
        motion = ET.SubElement(scene, 'instance_kinematics_scene', url='#step_motion')
        _text(ET.SubElement(motion, 'bind_kinematics_model', node=base), 'param', 'model')
        for joint in plan:
            name = joint['name']
            binding = ET.SubElement(motion, 'bind_joint_axis', target=joint['child']+'/angle.ANGLE')
            _text(ET.SubElement(binding, 'axis'), 'param', 'axis_'+name)
            _text(ET.SubElement(binding, 'value'), 'param', 'value_'+name)
    Path(path).write_bytes(ET.tostring(root, encoding='utf-8', xml_declaration=True))


def propose_feedback(facts, plan, request, client):
    reply = _agent_json(FEEDBACK_PROMPT, {
        'parts': facts['parts'], 'axis_candidates': facts['axis_candidates'],
        'joints': plan, 'request': request}, client)
    if not isinstance(reply, dict) or set(reply) != {'joints', 'questions'}:
        raise _error('Agent 未返回可复核的关节修改格式。')
    questions = reply['questions']
    if not isinstance(questions, list) or len(questions) > 12 or any(
            not isinstance(question, str) or not 0 < len(question) <= 500 for question in questions):
        raise _error('Agent 返回的待确认项格式无效。')
    return {'questions': questions, 'joints': [] if questions else normalize_joints(reply['joints'], facts)}


def step_io(source, inventory, mapping=None):
    from .package_import import inspect_package

    device, = inventory['devices']
    resources, report = inspect_package(source)
    root, _ = resources.document(source)
    automatic = allocate_test_io(root, report, [device])
    if mapping is None:
        return automatic
    if set(mapping) != {'io_list'}:
        raise _error('人工 IO 表须使用 io_list。')
    by_name = {joint['name'].casefold(): joint for joint in device['joints']}
    by_id = {joint['source_id']: joint for joint in device['joints']}
    points = []
    for supplied in mapping['io_list']:
        if not isinstance(supplied, dict):
            raise _error('人工 IO 清单的每一项须是对象。')
        point = dict(supplied)
        cid = point.setdefault('component_id', device['component_id'])
        if cid != device['component_id']:
            raise _error('人工 IO 的设备 ID 与当前 DAE 确认版本不一致，可用 joint 列匹配关节。')
        label = point.pop('joint', '')
        if point.get('role') in ('target', 'actual'):
            joint = by_name.get(str(label).casefold()) if label else by_id.get(str(point.get('source_id', '')))
            if joint is None or any(point.get(key, joint[key]) != joint[key] for key in ('source_id', 'source_file')):
                raise _error(f'信号 {point.get("name", "")} 缺少当前 DAE 中唯一的关节绑定。')
            point.update(source_file=joint['source_file'], source_id=joint['source_id'])
        elif label:
            raise _error('使能和反馈序号归属于设备，请去掉关节列。')
        points.append(point)
    checked = validate_mapping({'io_list': points})
    mapped = {point.get('source_id') for point in checked['io_list'] if point['role'] == 'target'}
    missing = [joint['name'] for joint in device['joints'] if joint['source_id'] not in mapped]
    if missing:
        raise _error('人工 IO 缺少关节给定与反馈配对：'+'、'.join(missing))
    return checked

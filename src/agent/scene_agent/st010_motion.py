"""Transfer motion evidence to A's static ST010 reconstruction, retaining A's geometry."""
from collections import defaultdict
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import re

import numpy as np

from .common import digest
from .handoff_motion import _check_pose, index, joints_of, load_devices, require
from .st010_reference import _one, _pose, reference_input


REPO = Path(__file__).resolve().parents[3]
SAMPLE = REPO / 'examples/robotcell/ST010/ST010_1A/index.json'
_AML = REPO / 'AML_RobotCell_en_public/AML_RobotCell_en/AmlDocument.aml'
# Only this STEP was reconstructed from this public AML. A station name alone
# must never import another machine's limits or installation relationships.
_STEP = '4847ea4f25307a6e4ba307f3b4b7596dfb457944c7859cda85438825ebd6ecc6'
_AML_HASH = '73b08a1a16a89221c5d997c74fe00c43746c5e13e2899c5eec0825d7dfe4f6d8'
_DAE_HASH = '577aadc8861528bd3f22ef582287fde3e73aefbfb0b15b6aa67f2f168df22f21'


def _source_hash(path, expected):
    # Git can check out XML as LF or CRLF. Retain and verify each raw digest
    # for this run; normalize line endings only for cross-checkout identity.
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == expected, f'参考资料在读取期间发生变化 {path.name}')
    return sha256(raw.replace(b'\r\n', b'\n')).hexdigest()


def load_reference():
    require(_AML.is_file(), '缺少公开 RobotCell 参考资料，保留静态装配。')
    reference = reference_input(_AML, whole_station=True)
    evidence = reference['source']
    require(_source_hash(_AML, evidence['sha256']) == _AML_HASH, '公开 AML 版本与 ST010 重建资料不符')
    resources, scenes = load_devices(_AML.parent, reference['devices'])
    hashes = evidence['resource_sha256']
    require({k: v['sha256'] for k, v in resources.records.items()} == hashes,
            '读取过程中参考 DAE 已改变')
    require(digest({k: _source_hash(_AML.parent / k, h) for k, h in hashes.items()}) == _DAE_HASH,
            '公开 DAE 版本与 ST010 重建资料不符')
    return reference, resources, scenes


def matches(source):
    info = source['source']
    return (source.get('format') == 'robotcell.step_baseline/1'
            and info.get('grouping') == 'provided' and info.get('up_axis') == 'Z'
            and info.get('files', {}).get(info.get('entry'), {}).get('sha256') == _STEP
            and not any(source.get(k) for k in ('joints', 'ports', 'pairs', 'checks')))


def _match(rows, ref, scenes):
    """The reconstruction retained the visual node's ordinal, scoped to its device."""
    numbered = {}
    for row in rows:
        match = re.match(r'^[A-Z]{2}(\d+)_', row['name'])
        if match and row['kind'] == 'assembly':
            key = row['device'], int(match[1])
            require(key not in numbered, f"重建节点编号重复 {row['name']}")
            numbered[key] = row
    targets, frames, errors = {}, {}, []
    for old, device in ref.items():
        ident, transform = device
        for key, node in scenes[old].items():
            row = numbered.get((ident, int(key)))
            if not row:
                continue
            frame = _pose(transform @ node['world'])
            error = _check_pose(frame, np.asarray(row['world']), row['name'])
            targets[old, key] = row
            frames[old, key] = frame
            errors.append(error)
    require(len(errors) == len(numbered) == 191, 'ST010 重建装配的节点与参考资料不符')
    return targets, frames, errors


def _observations(design, parents):
    # Read expectations from the original STEP tree, before the motion writer
    # runs. A correctly moving flange alone does not prove the tool follows it.
    roles = {d['role']: d['id'] for d in design['devices']}
    fixed = {roles['rail']: [roles['robot'], roles['gripper']], roles['robot']: [roles['gripper']]}
    parts = defaultdict(list)
    for row in design['instances']:
        if row['kind'] == 'part':
            parts[row['device']].append(row)
    for i, axis in enumerate(design['joints'], 1):
        key = axis['device']
        follow = fixed.get(key, [])
        delta = 100 if key == roles['rail'] else 30 if axis['unit'] == 'mm' else 10
        if axis['q_init'] + delta > axis['limits'][1]:
            delta = -delta
        check = dict(id=f'st010_{i:02}', device=key, joint=axis['id'], unit=axis['unit'],
                     delta=delta, follows=follow, stationary=[d for d in roles.values() if d not in follow],
                     follows_links=[], stationary_links=[], expectation_source='feedback_simulation',
                     evidence='依据 STEP 子树和 AML 固定安装关系核对随动与静止件。增量仅用于独立试转。')
        for part in parts[key]:
            cursor = part
            seen = set()
            while cursor['link'] != axis['child'] and cursor['id'] != key:
                require(cursor['id'] not in seen and cursor['parent_id'] in parents,
                        'STEP 实例树存在循环或缺失的父节点')
                seen.add(cursor['id'])
                cursor = parents[cursor['parent_id']]
                require(cursor.get('device') == key, 'STEP 零件的实例父级不在本设备中')
            group = 'follows_links' if cursor['link'] == axis['child'] else 'stationary_links'
            check[group].append(dict(device=key, link=part['link']))
        require(check['follows_links'], f"{axis['id']} 缺少可观察的几何")
        design['checks'].append(check)


def propose(source):
    """Constrain a proposed replay to the same source, pose, occurrence and joint name."""
    require(matches(source), '需要未绑定的 ST010 1A 同源 STEP 装配索引')
    reference, resources, scenes = load_reference()
    evidence = reference['source']
    design = deepcopy(source)
    parents = index(design['instances'], 'STEP 实例')
    devices = design['devices']
    require(len(reference['devices']) == len(devices) == len({d['role'] for d in devices}),
            'ST010 设备分组与公开样例不符')
    mapping = {}
    for old in reference['devices']:
        name = old['name']
        target = _one((d for d in devices if d['name'] == name and d['role'] == old['role']), name)
        _check_pose(_pose(np.asarray(old['local'])), np.asarray(target['local']), name)
        mapping[old['id']] = target['id'], np.asarray(old['local'])
    targets, frames, errors = _match(design['instances'], mapping, scenes)
    joints = joints_of(scenes)
    roles = {d['id']: d['role'] for d in devices}
    labels = {'controller': ['柜门'], 'clamp': ['夹具 1', '夹具 2'],
              'gripper': [f'夹指 {i}' for i in range(1, 6)] + ['插销 1', '插销 2']}
    for old, group in scenes.items():
        number = 0
        for key, node in group.items():
            joint = node.get('joint')
            if not joint or joint['locked']:
                continue
            name = joint['name']
            row = targets.get((old, key))
            require(row and f'_{name}_' in row['name'], f'无法唯一匹配 {name} 的 STEP 节点')
            parent = parents[row['parent_id']]
            require(parent.get('device') == row['device'], f'{name} 父级不在同一台设备')
            # DAE stores axis and pivot in child space. The new authoring
            # API uses the parent frame at q_init. Never rotate the STEP twice.
            local = np.linalg.inv(parent['world']) @ frames[old, key]
            axis = local[:3, :3] @ joint['axis']
            origin = (local @ [*joint['pos'], 1])[:3]
            original = joints[old, joint['source_id']]
            spec = {k: original[k] for k in ('id', 'kind', 'unit', 'q_init', 'limits')}
            role = roles[row['device']]
            if role in labels:
                spec['display_name'] = labels[role][number]
            number += 1
            design['joints'].append(dict(spec, device=row['device'], parent=parent['link'],
                child=row['link'], followers=[], axis=(axis / np.linalg.norm(axis)).tolist(),
                origin_m=origin.tolist(), zero=0., reference_file=original['source_file'],
                evidence=f"{row['name']} 与公开 DAE 的 {name} 编号及初态匹配。沿用其读数和行程，0 为仿真坐标零点。"))
    require(len(design['joints']) == 17, 'ST010 参考运动副数量变化，需重新核对')
    for port in reference['ports']:
        old = port['device']
        key = _one((k for k, n in scenes[old].items() if n['source_id'] == port['link']), port['name'])
        row = targets.get((old, key))
        require(row, f"安装点 {port['name']} 缺少对应 STEP 节点")
        local = np.linalg.inv(row['world']) @ frames[old, key] @ port['local']
        design['ports'].append(dict(port, device=row['device'], link=row['link'], local=local.tolist(),
                                    evidence='公开 AML 端口，换算至 STEP 实例的局部坐标系。'))
    design['pairs'] = reference['pairs']
    _observations(design, parents)
    design['source']['motion_reference'] = dict(
        aml=evidence['file'], sha256=evidence['sha256'], resource_sha256=evidence['resource_sha256'],
        device_map={k: v[0] for k, v in mapping.items()}, matched_frames=len(errors),
        max_position_mm=max(e['position_mm'] for e in errors),
        max_rotation_deg=max(e['rotation_deg'] for e in errors))
    design['source']['motion_proposal'] = dict(kind='st010_1a',
        basis='A 的 STEP 重建装配与原始公开 AML 和 DAE 对照。',
        assumption='滑台带动机械臂，J6 带动整个夹具。夹指和插销单独试动，未定义夹紧信号。')
    resources.verify()
    return design

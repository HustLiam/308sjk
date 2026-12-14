"""Use CAD evidence for B's static input, separately tracking simulation-only geometry."""
from copy import deepcopy
from pathlib import Path

import numpy as np

from .common import read_json
from .handoff_motion import require
from .step_authoring import normalize_joints, write_dae
from .step_topology import _installation, _same_axis


def distinct_lines(candidates):
    groups = []
    for row in candidates:
        match = next((g for g in groups if _same_axis(g[0], row)), None)
        if match is None:
            groups.append([row])
        else:
            match.append(row)
    return groups


def _pointer(line):
    # A short asymmetric flag reveals rotation about the axis of the outer cylinder.
    center = np.array(line['origin_mm'])
    axis = np.array(line['axis'])
    side = np.cross(axis, np.eye(3)[np.argmin(abs(axis))])
    side /= np.linalg.norm(side)
    up = np.cross(axis, side)
    corners = [(-5, -5), (38, -5), (50, 0), (38, 5), (-5, 5)]
    points = [(center+axis*z+side*x+up*y).tolist() for z in (3, 10) for x, y in corners]
    faces = [[0, i+1, i] for i in range(1, 4)] + [[5, i+5, i+6] for i in range(1, 4)]
    for i in range(5):
        j = (i+1) % 5
        faces.extend([[i, j, j+5], [i, j+5, i+5]])
    return dict(vertices_mm=points, faces=faces)


def _check(row):
    lo, hi = row['limits']
    pos = row['q_init']
    delta = min(10., hi-pos) if hi-pos >= pos-lo else -min(10., pos-lo)
    return dict(id='test_'+row['id'], device=row['device'], joint=row['id'], delta=delta, unit='deg',
                expectation_source='feedback_simulation',
                follows_links=[dict(device=row['device'], link=row['child'])],
                stationary_links=[dict(device=row['device'], link=row['parent'])])


def _joint(row, evidence):
    require(row['initial_deg'] == row['reference_deg'],
            '本入口保留静态装配姿态。初始角与导出角不同时，请通过 STEP 预览入口设置位姿。')
    return dict(id=row['name'], device='device_01', kind='revolute', unit='deg',
                parent=row['parent'], child=row['child'], followers=row['followers'],
                origin_m=[n/1000 for n in row['origin_mm']], axis=row['axis'],
                limits=[row['lower_deg'], row['upper_deg']], q_init=row['initial_deg'],
                zero=row['reference_deg'], evidence=evidence)


def _assumptions(row):
    return dict(row, lower_deg=-15., upper_deg=15., reference_deg=0., initial_deg=0.)


def stage_step(folder, path, joint_path=''):
    from .step_import import read_step

    path = Path(path)
    require(path.is_file() and path.suffix.lower() in ('.step','.stp') and path.stat().st_size <= 64*1024**2,
            '请提供可读取的 STEP 装配文件，大小不超过 64 MiB。')
    facts, meshes = read_step(path, path.stem, 'Y_UP')
    groups = distinct_lines(facts['axis_candidates'])
    root = folder / 'input'
    lib = root / 'dae_lib'
    lib.mkdir(parents=True)
    write_dae(lib/'step.dae', facts, meshes, [])
    reference = _installation(facts)
    rows = []
    if joint_path:
        info = read_json(joint_path)
        rows = normalize_joints(info['joints'] if isinstance(info, dict) else info, facts)
        evidence = '用户提供的关节资料，保留 CAD 装配姿态。'
    elif reference:
        rows = [_assumptions(row) for row in reference['joints']]
        evidence = '同源装配仿真记录。以输入姿态为 0°，±15° 为仿真测试范围。'
    details = dict(kind='step_motion', step_sha256=facts['step_sha256'], up='Y_UP',
                   parts=[dict(id=p['id'], name=p['name']) for p in facts['parts']],
                   groups=groups, reference=bool(reference and not joint_path), supplied=bool(joint_path))
    if reference and not joint_path:
        # Only the matching historical topology establishes the wrist's role.
        # The independent output flange is absent from this CAD assembly.
        tip = next((g[0] for g in groups if {g[0]['parent'],g[0]['child']} == {'p012','p013'}), None)
        if tip and len(rows)==5 and rows[-1]['child']=='p012' and 'p013' in rows[-1]['followers']:
            details['tip'] = dict(axis=tip['axis'], origin_mm=tip['origin_mm'])
            marked = deepcopy(facts)
            marked['parts'].append(dict(id='simulation_tip', name='J6 仿真指针'))
            write_dae(lib/'step-tip.dae', marked, dict(meshes, simulation_tip=_pointer(tip)), [])
    joints = [_joint(row, evidence) for row in rows]
    source = dict(station=dict(id='station', name=facts['name']),
                  devices=[dict(id='device_01', name=facts['name'], role='robot', parent_id='station',
                                uri='dae_lib/step.dae#step_device', local=np.eye(4).tolist())],
                  ports=[], pairs=[], joints=joints, checks=[_check(r) for r in joints], source=details)
    return source, root


def add_tip(source):
    design = deepcopy(source)
    details = design['source']
    require(details.get('kind') == 'step_motion' and details.get('reference') and details.get('tip')
            and not details.get('supplied') and len(design['devices']) == 1
            and design['devices'][0]['uri'] == 'dae_lib/step.dae#step_device',
            '当前装配没有待补的末端轴线。')
    joints = {j['id']: j for j in design['joints']}
    require(len(design['joints']) == 5 and set(joints) == {'J1', 'J2', 'J3', 'J4', 'J5'}
            and joints['J5']['child'] == 'p012',
            '末端连接已变化，请先核对 J5 的输出件和 J6 应安装的位置。')
    row = _assumptions(dict(details['tip'], name='J6', parent='p012', child='simulation_tip', followers=[]))
    joint = _joint(row, '仿真替代。按腕部与驱动件的同轴圆柱面添加非实物指针，零位和范围未标定。')
    details['simulated_tip'] = True
    details['motion_proposal'] = dict(kind='tip', joint='J6',
        basis='腕部 p012 与驱动件 p013 存在同轴圆柱面，缺少独立末端件。',
        assumption='用仿真指针表示 J6 转向。初始提案采用装配姿态为零位，试转范围 ±15°。')
    design['devices'][0]['uri'] = 'dae_lib/step-tip.dae#step_device'
    design['joints'].append(joint)
    design['checks'].append(_check(joint))
    return design, f"J6 沿候选轴线带动仿真指针，原有 {len(details['parts'])} 个 CAD 零件保持原归属。"


def omit_tip(source):
    """Drop only a self-contained simulated J6, preserving every other edit."""
    design = deepcopy(source)
    details = design['source']
    require(details.get('kind') == 'step_motion' and details.get('simulated_tip')
            and len(design['devices']) == 1 and design['devices'][0]['uri'] == 'dae_lib/step-tip.dae#step_device',
            '当前模型没有可移除的 J6 仿真指针。')
    wrist = next((j for j in design['joints'] if j['id'] == 'J6'), None)
    require(len(design['joints']) == 6 and wrist and wrist['child'] == 'simulation_tip'
            and not wrist.get('followers'), 'J6 已绑定其他零件，请先调整这些零件的归属。')
    design['joints'].remove(wrist)
    require(not any('simulation_tip' in (j['parent'], j['child'], *j.get('followers', []))
                    for j in design['joints'])
            and not any(p['link'] == 'simulation_tip' for p in design['ports']),
            '还有关节或安装端口引用 J6 仿真指针，请先调整连接。')
    for test in list(design['checks']):
        if test['joint'] == 'J6':
            require(test.get('expectation_source') == 'feedback_simulation',
                    'J6 还有独立验收要求，请先核对运动检查。')
            design['checks'].remove(test)
            continue
        for group in ('stationary_links', 'follows_links'):
            refs = test.get(group, [])
            if any(r['link'] == 'simulation_tip' for r in refs):
                require(test.get('expectation_source') == 'feedback_simulation',
                        '运动检查仍引用 J6 仿真指针，请先核对验收要求。')
                test[group] = [r for r in refs if r['link'] != 'simulation_tip']
    design['devices'][0]['uri'] = 'dae_lib/step.dae#step_device'
    details.pop('simulated_tip')
    details.pop('motion_proposal', None)
    return design, '已移除 J6 仿真指针，保留 J1 至 J5 的运动和零件归属。'


def propose_axis(source, index=0):
    design = deepcopy(source)
    groups = design['source'].get('groups', [])
    require(not design['joints'] and type(index) is int and 0 <= index < len(groups),
            '当前没有可直接试验的同轴圆柱面。请指定固定件、运动件和轴线。')
    line = groups[index][0]
    row = _assumptions(dict(line, name='J1', followers=[]))
    joint = _joint(row, '同轴面试转提案。父子关系、初态 0°、±15° 范围仅供仿真。')
    design['joints'] = [joint]
    design['checks'] = [_check(joint)]
    design['source']['motion_proposal'] = dict(kind='axis', joint='J1',
        basis=f"{row['parent']} 与 {row['child']} 存在同轴圆柱面。",
        assumption=f"暂定 {row['parent']} 固定，{row['child']} 绕该轴转动，仅试验这一组关系。")
    return design, f"试转提案，暂定 {row['parent']} 固定，{row['child']} 绕这条轴线转动。"


def complete_motion(source):
    """Propose a bounded replay from the available STEP evidence, without approval."""
    details = source.get('source', {})
    require(details.get('kind') == 'step_motion', '请在 STEP 运动预览中使用此补全方式。')
    if details.get('simulated_tip') or any(j['id'].upper() == 'J6' for j in source['joints']):
        require(False, '已有 J6 运动。请查看整体演示，或说明需要修改的零件和动作。')
    if details.get('tip'):
        return add_tip(source)
    require(not source['joints'] and not source['checks'],
            '当前资料不足以判断下一根轴。可保留已有运动，或说明新增关节的固定件、运动件和轴向。')
    require(details.get('groups'),
            '未找到同轴圆柱面。没有更多文件时，请说明哪件固定、哪件绕哪个方向转动。')
    # STEP candidate pairs are already sorted by decreasing cylinder radius.
    return propose_axis(source)

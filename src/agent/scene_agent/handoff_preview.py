"""Read-only motion previews for the B review page. Never publish an AB package."""
from collections import Counter
from copy import deepcopy
import math
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

from .assembly_handoff import _author_devices, write_main
from .common import write_json
from .handoff_motion import (_kinematics, _read_main, index, joints_of, load_devices, require,
                             verify_motion)
from .handoff_preview_mesh import preview_meshes
from .handoff_review import _KINDS, _fingerprint, _proposal_digest, motion_variants
from .resource_resolution import rigid_matrix


def _project(source, candidates, choices):
    # Project raw alternatives only. A preview neither answers the agent's
    # questions nor creates a human decision record usable by build_handoff.
    design = deepcopy(source)
    for kind in _KINDS:
        design[kind] = []
    for row, choice in zip(candidates, choices):
        if row['kind'] in _KINDS:
            design[row['kind']].append(deepcopy(row['options'][choice - 1]))
    return design


def _body_keys(scenes, ids, data):
    """Reparenting can renumber the whole tree. Match by instance and bind pose."""
    keys, occurrences = {}, Counter()
    for (device, node), body in ids.items():
        n = scenes[device][node] if node is not None else {}
        identity = (device, n.get('source_file'), n.get('source_id'), n.get('sid'), n.get('name'),
                    tuple(n.get('meshes', [])), *data.xpos[body].round(8), *data.xmat[body].round(8))
        # Repeated copies of an identical mesh may even be coincident.
        keys[identity, occurrences[identity]] = body
        occurrences[identity] += 1
    return keys


def _axes(checks, devices, scenes, ids, drivers, model, data, remap, proposals=()):
    joints = joints_of(scenes)
    owners = {body: device for (device, _), body in ids.items()}
    requested = {}
    for test in checks:
        key = test['device'], test['joint']
        if key not in drivers or key in requested:
            continue
        j = joints[key]
        delta = test['delta']
        lo, hi = j['limits']
        if (test['unit'] != j['unit'] or type(delta) not in (int, float) or not math.isfinite(delta)
                or not lo - 1e-8 <= j['q_init'] + delta <= hi + 1e-8 or not delta):
            continue
        requested[key] = test

    # Group by instance and use the actual chain order, independent of the
    # order of the checks (the ST010 index starts with the carriage).
    ordered = sorted(devices, key=lambda d: {'robot': 0, 'rail': 2}.get(devices[d]['role'], 1))
    axes = []
    for device in ordered:
        role = devices[device]['role']
        chain = sorted((k for k in drivers if k[0] == device), key=lambda k: ids[drivers[k][0]])
        for number, key in enumerate(chain, 1):
            if key not in requested:
                continue
            item, jid = drivers[key]
            root = ids[item]
            # MuJoCo orders parents before children. A welded attachment on
            # another device follows the drive but isn't its active link.
            moving = {root}
            for child in range(root + 1, model.nbody):
                if model.body_parentid[child] in moving:
                    moving.add(child)
            row = next((j for j in proposals if (j['device'], j['id']) == key), None)
            # Rigid followers share a weld ID with the active link. Colour
            # them separately so a change of ownership is actually visible.
            followers = set(row.get('followers', ())) if row else set()
            passive = {ids[device, n] for n, node in scenes[device].items() if node['source_id'] in followers}
            for b in sorted(moving):
                if model.body_parentid[b] in passive:
                    passive.add(b)
            active = [b for b in moving if owners[b] == device and model.body_weldid[b] == root and b not in passive]
            match = re.search(r'(?:joint|j|axis|a)[_. -]*(\d+)$', key[1], re.I)
            label = 'J' + (match[1] if match else str(number))
            if role == 'rail':
                label = '导轨' if len(chain) == 1 else f'导轨 {number}'
            j, test = joints[key], requested[key]
            if row and row.get('display_name'):
                label = row['display_name']
            axes.append(dict(device=device, role=role, joint=key[1], label=label, check=test['id'],
                             authored=bool(row), child=j['child'], parent=j['parent'],
                             kind=j['kind'], unit=j['unit'], q=j['q_init'], limits=j['limits'],
                             delta=test['delta'], anchor=data.joint(jid).xanchor.tolist(),
                             axis=data.joint(jid).xaxis.tolist(),
                             moving=sorted(remap[b] for b in moving),
                             active=sorted(remap[b] for b in active)))
    return axes


def _parts(design, scenes, ids, remap):
    result = []
    for device, nodes in scenes.items():
        plan = [j for j in design['joints'] if j['device'] == device]
        if not plan:
            continue
        drivers = {j['child'] for j in plan} | {j['parent'] for j in plan}
        assigned = {part: j['id'] for j in plan for part in j.get('followers', [])}
        # A's occurrence owns the link. The visible mesh lives in an instanced
        # part_root in another DAE and has a different MuJoCo body ID.
        if design.get('format') == 'robotcell.step_baseline/1':
            owners = {j['child']: j['id'] for j in plan}
            for key, row in nodes.items():
                if not row['meshes'] or row['parent'] is None:
                    continue
                link = nodes[row['parent']]
                cursor = link
                while cursor and cursor['source_id'] not in owners:
                    cursor = nodes.get(cursor['parent'])
                part = link['source_id']
                result.append(dict(device=device, id=part, name=link['name'] or part,
                                   body=remap[ids[device, key]], owner=owners[cursor['source_id']] if cursor else None,
                                   editable=part not in drivers))
            continue
        for key, row in nodes.items():
            part = row['source_id']
            if not part or key == '0' or row['source_file'] != nodes['0']['source_file']:
                continue
            if not row['meshes'] and part not in drivers and part not in assigned:
                continue
            result.append(dict(device=device, id=part, name=row.get('name') or part,
                               body=remap[ids[device, key]], owner=assigned.get(part),
                               editable=part not in drivers))
    return result


def reviewable(variant):
    return bool(variant['passed'] and variant['axes'] and not variant.get('missingMotion')
                and not variant.get('missingRobotAxes'))


def _measurements(report, child_changes):
    """Summarize checked poses by test ID. Pose changes are unsigned, unlike joint deltas."""
    summary = {}
    for result in report['results']:
        check = result['id']
        change = child_changes[check]
        measured = result['measurements']
        errors = [m['error'] for m in measured.values()] + list(result['fixed_pair_errors'].values())
        # verify_motion checks both ancestry and poses before returning these groups.
        # A full revolution can return a follower to the same measured pose.
        summary[check] = dict(
            child_change_mm=change['position_mm'], child_rotation_deg=change['rotation_deg'],
            observed_follows=[key for key, m in measured.items() if m['expected'] == 'follows'],
            observed_stationary=[key for key, m in measured.items() if m['expected'] == 'stationary'],
            returned_to_initial=result['returned_to_initial'],
            max_error_mm=max(e['position_mm'] for e in errors),
            max_error_deg=max(e['rotation_deg'] for e in errors))
    return summary


def build_motion_preview(sheet, source, root, *, drafts=None, progress=None, observe=False):
    """Stage and re-import up to eight alternatives. Checks are never approvals."""
    import mujoco

    rail = source.get('source', {}).get('kind') == 'static_rail_exercise'
    if rail and progress:
        progress('正在核对导轨、机械臂、夹爪和控制柜的装配初态…')
    resources, baseline = load_devices(root, source['devices'])
    require(sheet['source_digest'] == _fingerprint(source, resources), '输入或 DAE 已变更，请重新审查')
    require(sheet['proposal_digest'] == _proposal_digest(sheet), '原始候选或问题已变更，请重新审查')
    candidates = sheet['candidates']
    preview = dict(meshes=[], variants=[], totalVariants=math.prod(len(row['options']) for row in candidates))
    if not source.get('checks') and not any(row['kind'] == 'checks' for row in candidates):
        # Give the user the actual unbound geometry, never a fictitious driver.
        devices = index([dict(d, local=rigid_matrix(d['local'])) for d in source['devices']], '设备')
        model, ids, _, _ = _kinematics(devices, baseline, {}, {})
        data = mujoco.MjData(model)
        mujoco.mj_kinematics(model, data)
        preview['meshes'] = preview_meshes(resources, baseline, ids, data)
        preview['parts'] = [dict(device=d, body=ids[d, key], name=n.get('name') or n['source_id'],
                                 id=n['source_id']) for d, nodes in baseline.items()
                            for key, n in nodes.items() if n['source_id'] and n['meshes']]
        resources.verify()
        return preview
    base_keys = None
    for choices in motion_variants(candidates):
        variant = dict(choices=list(choices), passed=False, error='', checks=0, axes=[])
        preview['variants'].append(variant)
        design = _project(source, candidates, choices)
        step = f"方案 {len(preview['variants'])}/{preview['totalVariants']}"
        if rail and progress:
            progress(f'{step} · 正在写入导轨关节并回读电缆挂接关系…')
        try:
            with TemporaryDirectory(prefix='ab-preview-') as tmp:
                folder = Path(tmp)
                joints = _author_devices(folder, design, resources, baseline)
                write_main(folder, design, joints)
                write_json(folder / 'validation/motion_checks.json', {'checks': design['checks']})
                devices, ports, pairs = _read_main(folder)
                written, scenes = load_devices(folder, list(devices.values()))
                model, ids, drivers, _ = _kinematics(devices, scenes, ports, pairs)
                data = mujoco.MjData(model)
                mujoco.mj_kinematics(model, data)
                keys = _body_keys(scenes, ids, data)
                if base_keys is None:
                    if progress and (rail or design.get('format') == 'robotcell.step_baseline/1'):
                        progress('正在读取几何实例并生成三维预览…')
                    preview['meshes'] = preview_meshes(written, scenes, ids, data)
                    base_keys = keys
                if keys.keys() == base_keys.keys():
                    remap = {body: base_keys[k] for k, body in keys.items()}
                else:
                    variant['meshes'] = preview_meshes(written, scenes, ids, data)
                    remap = {body: body for body in ids.values()}
                variant['axes'] = _axes(design['checks'], devices, scenes, ids, drivers, model, data, remap,
                                        design['joints'])
                variant['parts'] = _parts(design, scenes, ids, remap)
                covered = {(a['device'], a['joint']) for a in variant['axes']}
                variant['missingRobotAxes'] = sum(1 for key in drivers
                                                 if devices[key[0]]['role'] == 'robot' and key not in covered)
                visible = {m['body'] for m in variant.get('meshes', preview['meshes']) if m['faces']}
                variant['missingMotion'] = any(visible.isdisjoint(a['moving']) for a in variant['axes'])
                # Populate the proposed motion first so a failing alternative
                # can be watched and compared without allowing its export.
                if rail and progress:
                    progress(f'{step} · 正在用 MuJoCo 检查导轨随动和机械臂复位…')
                elif progress and design.get('format') == 'robotcell.step_baseline/1':
                    progress(f"正在用 MuJoCo 复验 {len(design['checks'])} 项运动、随动和复位，并与 STEP 初态逐件比对…")
                child_changes = {} if observe else None
                report = verify_motion(folder, child_changes=child_changes)
                variant.update(passed=report['passed'], checks=len(report['results']))
                if observe:
                    variant['measurements'] = _measurements(report, child_changes)
                if design.get('format') == 'robotcell.step_baseline/1':
                    from .step_baseline import verify_baseline
                    poses = verify_baseline(folder, design)
                    variant['baseline'] = {k: v for k, v in poses.items() if k != 'errors'}
                if drafts is not None and reviewable(variant):
                    output = Path(drafts) / str(len(preview['variants']))
                    if 'baseline' in variant:
                        write_json(output / 'step_pose.json', poses)
                        write_json(output / 'verified_motion.json', report)
                    for dae in (folder / 'dae_lib').rglob('*.motion_*.dae'):
                        target = output / dae.relative_to(folder)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(dae, target)
        except (KeyError, TypeError, ValueError) as error:
            variant['passed'] = False
            variant['error'] = str(error)
    resources.verify()
    return preview

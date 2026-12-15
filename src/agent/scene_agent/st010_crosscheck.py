"""Compare ST010 1A's exported motion with the original public AML, without approvals.

Replay both DAE trees independently. Neither B's proposed axes nor the package's
declared follower lists are used as the expected motion.
"""
import argparse
import json
import math
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import numpy as np

from .assembly_handoff import _save_new
from .common import read_json
from .handoff_motion import (TOL_DEG, TOL_MM, _kinematics, _read_main, index, joints_of,
                             load_devices, require)
from .st010_motion import SAMPLE, load_reference, matches


def _parts(sample, devices, scenes, original, ref_ids):
    """Pair actual mesh occurrences, including repeated references to one part."""
    expected = index(sample['devices'], '1A 设备')
    require({k: d['name'] for k, d in expected.items()} ==
            {k: d['name'] for k, d in devices.items()}, '交接包设备与 ST010 1A 不符')
    by_link = {}
    for device, group in scenes.items():
        for node in group.values():
            if node['meshes']:
                key = device, group[node['parent']]['source_id']
                require(key not in by_link and len(node['meshes']) == 1, f'零件引用不唯一 {key}')
                by_link[key] = node
    # RB007_03_... refers to the third geometry on visual node 7 in the
    # source robot. Ordinals are scoped to one device, not the station.
    occurrences = {(device, key, i) for device, group in original.items() for key, node in group.items()
                   for i in range(1, len(node['meshes']) + 1)}
    pairs = []
    for part in sample['instances']:
        if part['kind'] != 'part':
            continue
        device = part['device']
        actual = by_link.pop((device, part['link']), None)
        match = re.match(r'^[A-Z]{2}(\d+)_(\d+)_', part['name'])
        require(match and actual and actual['source_file'] + '#' + actual['source_id'] == part['geometry_uri'],
                f"零件引用与 ST010 1A 不符 {part['name']}")
        key = ref_ids[devices[device]['name']], str(int(match[1])), int(match[2])
        require(key in occurrences, f'原始 DAE 零件遗漏或重复 {key}')
        occurrences.remove(key)
        pairs.append((key[:2], (device, actual['id'])))
    require(not occurrences and not by_link and len(pairs) == 352, 'ST010 几何实例不完整')
    return pairs


def _player(devices, scenes, ports, pairs, parts):
    import mujoco

    model, ids, drivers, _ = _kinematics(devices, scenes, ports, pairs)
    data = mujoco.MjData(model)
    bodies = [ids[p] for p in parts]

    def pose(steps):
        data.qpos[:] = model.qpos0
        for key, delta in steps.items():
            data.joint(drivers[key][1]).qpos[0] += delta
        mujoco.mj_kinematics(model, data)
        frames = np.tile(np.eye(4), (len(bodies), 1, 1))
        frames[:, :3, :3] = data.xmat[bodies].reshape(-1, 3, 3)
        frames[:, :3, 3] = data.xpos[bodies]
        return frames

    return pose


def _compare(expected, actual, label):
    diff = np.linalg.inv(expected) @ actual
    mm = float(np.linalg.norm(diff[:, :3, 3], axis=1).max() * 1000)
    trace = np.trace(diff[:, :3, :3], axis1=1, axis2=2)
    deg = float(np.degrees(np.arccos(np.clip((trace - 1) / 2, -1, 1))).max())
    require(mm <= TOL_MM and deg <= TOL_DEG, f'{label} 最大误差 {mm:.6g} mm、{deg:.6g}°')
    return dict(max_position_mm=mm, max_rotation_deg=deg)


def _motion(ref_delta, actual_delta, actual_start, label):
    def moving(diff):
        return np.max(abs(diff - np.eye(4)), axis=(1, 2)) > 1e-8
    moved = moving(ref_delta)
    require(np.array_equal(moved, moving(actual_delta)), f'{label} 随动或静止实例与原始 DAE 不符')
    # Compare both changes on the same bind frames to remove STEP roundoff.
    errors = _compare(ref_delta @ actual_start, actual_delta @ actual_start, label)
    return dict(moving=int(moved.sum()), stationary=int((~moved).sum()), **errors)


def crosscheck(package):
    sample = read_json(SAMPLE)
    require(matches(sample), '需要原始 ST010 1A 索引')
    ref, records, original = load_reference()
    package = Path(package).resolve()
    devices, ports, pairs = _read_main(package)
    resources, scenes = load_devices(package, list(devices.values()))
    for geom in sample['source']['geometry'].values():
        name = geom['uri'].split('#')[0]
        require(resources.records.get(name, {}).get('sha256') == geom['sha256'], f'1A 几何已变化 {name}')
    ref_ids = {d['name']: d['id'] for d in ref['devices']}
    occurrences = _parts(sample, devices, scenes, original, ref_ids)
    for row in ref['devices'] + ref['ports']:
        row['local'] = np.asarray(row['local'])
    old = _player(index(ref['devices'], '设备'), original, index(ref['ports'], '端口'),
                  {p['id']: dict(p, kind='fixed') for p in ref['pairs']},
                  [item for item, _ in occurrences])
    new = _player(devices, scenes, ports, pairs, [item for _, item in occurrences])
    before, start = old({}), new({})
    initial = _compare(before, start, '初始位姿')
    old_joints, new_joints = joints_of(original), joints_of(scenes)
    require(len(old_joints) == len(new_joints) == 17, 'ST010 应有 17 个可动关节')
    results, all_old, all_new = [], {}, {}
    for key, joint in new_joints.items():
        device = devices[key[0]]
        ref_key = ref_ids[device['name']], key[1]
        ref_joint = old_joints[ref_key]
        require(joint['kind'] == ref_joint['kind'] and
                np.allclose([joint['q_init'], *joint['limits']], [ref_joint['q_init'], *ref_joint['limits']],
                            rtol=0, atol=1e-8), f'{key} 关节类型、初态或行程不符')
        delta = 10 if joint['unit'] == 'deg' else 100 if device['role'] == 'rail' else 30
        require(joint['q_init'] + delta <= joint['limits'][1] + 1e-8, f'{key} 试转超限')
        step = math.radians(delta) if joint['unit'] == 'deg' else delta / 1000
        all_old[ref_key] = all_new[key] = step
        errors = _motion(old({ref_key: step}) @ np.linalg.inv(before),
                         new({key: step}) @ np.linalg.inv(start), start, key[1])
        results.append(dict(device=device['name'], joint=key[1], delta=delta, unit=joint['unit'], **errors))
    combined = _motion(old(all_old) @ np.linalg.inv(before), new(all_new) @ np.linalg.inv(start), start, '组合')
    records.verify()
    resources.verify()
    return dict(passed=True, mode='kinematics_only', instances=len(occurrences), initial=initial,
                results=results, simultaneous=combined, comparisons=len(occurrences) * (len(results) + 1))


def main():
    parser = argparse.ArgumentParser(description='对照公开 ST010 逐件复核未经改动的 1A 运动方案')
    parser.add_argument('--package', required=True, type=Path, help='含 Main.dae 的交接包或试转目录')
    parser.add_argument('--out', required=True, type=Path, help='在包外新建复核结果 JSON')
    args = parser.parse_args()
    try:
        require(not args.out.resolve().is_relative_to(args.package.resolve()), '复核结果应放在交接包以外')
        require(not args.out.exists(), '复核结果已存在，请使用新路径')
        result = crosscheck(args.package)
        _save_new(args.out, result)
        print(json.dumps({k: v for k, v in result.items() if k != 'results'}, ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError) as exc:
        parser.exit(1, f'运动复核失败，{exc}\n')


if __name__ == '__main__':
    main()

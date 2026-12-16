"""B's callable device authoring, AB integration harness and offline handoff CLI."""
import argparse
from collections import defaultdict
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import quote
import xml.etree.ElementTree as ET

import numpy as np

from .common import digest, read_json, write_json
from .dae_motion_writer import write_device_motion
from .handoff_motion import (RC, fixed_assumptions, index, joints_of, load_devices, numbers,
                             require, verify_motion)
from .handoff_review import apply_decisions, prepare_review, resolve_review
from .inspect_handoff import check_package
from .resource_resolution import rigid_matrix


def _attrs(row, *keys):
    attrs = {key: row[key] for key in keys}
    require(all(isinstance(v, str) and v.strip() for v in attrs.values()), '装配记录缺少标识或名称')
    return attrs


def write_main(folder, design, joints):
    """A can call this after writing the device library. Device poses are station relative."""
    station = design['station']
    root = ET.Element('COLLADA', xmlns='http://www.collada.org/2008/03/COLLADASchema',
                      version='1.5.0', **{'xmlns:rc': RC[1:-1]})
    asset = ET.SubElement(root, 'asset')
    created = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    for field in ('created', 'modified'):
        ET.SubElement(asset, field).text = created
    ET.SubElement(asset, 'unit', name='meter', meter='1')
    ET.SubElement(asset, 'up_axis').text = 'Z_UP'
    visual = ET.SubElement(ET.SubElement(root, 'library_visual_scenes'), 'visual_scene', id='cell')
    group = ET.SubElement(visual, 'node', id='station_root')
    ET.SubElement(ET.SubElement(root, 'scene'), 'instance_visual_scene', url='#cell')
    technique = ET.SubElement(ET.SubElement(root, 'extra'), 'technique', profile='RobotCell')
    assembly = ET.SubElement(technique, 'rc:assembly', version='1', station_id=station['id'],
                             name=station['name'], node=group.get('id'))
    for i, device in enumerate(design['devices'], 1):
        require(device['parent_id'] == station['id'], '设备须提供相对工位的位姿和工位 ID')
        wrapper = ET.SubElement(group, 'node', id=f'device_{i}')
        ET.SubElement(wrapper, 'matrix').text = numbers(rigid_matrix(device['local']))
        ET.SubElement(wrapper, 'instance_node', url=device['uri'])
        ET.SubElement(assembly, 'rc:device', node=wrapper.get('id'), role_path=device.get('role_path', ''),
                      **_attrs(device, 'id', 'name', 'role', 'parent_id', 'uri'))
    ports = index(design.get('ports', []), '安装端口')
    for port in ports.values():
        ET.SubElement(assembly, 'rc:port', local=numbers(rigid_matrix(port['local'])),
                      **_attrs(port, 'id', 'name', 'device', 'link'))
    for pair in index(design.get('pairs', []), '安装关系').values():
        require(pair.get('kind', 'fixed') == 'fixed', '当前只支持跨设备固定安装')
        require(pair['host'] in ports and pair['guest'] in ports, '安装关系引用了未确认的端口')
        ET.SubElement(assembly, 'rc:pair', kind='fixed', offset=numbers(rigid_matrix(pair['offset'])),
                      host_device=ports[pair['host']]['device'], guest_device=ports[pair['guest']]['device'],
                      **_attrs(pair, 'id', 'host', 'guest'))
    for joint in joints:
        info = _attrs(joint, 'id', 'device', 'source_file', 'kind', 'unit', 'child', 'parent')
        for k in ('axis', 'origin_m', 'limits', 'q_init', 'zero'):
            if k in joint:
                info[k] = numbers(joint[k])
        if joint.get('continuous'):
            info.update(continuous='true', turn_convention=joint['turn_convention'],
                        limits_role='test_window', evidence=joint['evidence'])
        ET.SubElement(assembly, 'rc:joint', info)
    ET.indent(root)
    ET.ElementTree(root).write(Path(folder) / 'Main.dae', encoding='utf-8', xml_declaration=True)


def _author_devices(folder, design, resources, baseline):
    devices = index(design['devices'], '设备')
    by_device = defaultdict(list)
    for joint in design.get('joints', []):
        require(joint['device'] in devices, '运动副指向未知设备')
        by_device[joint['device']].append(joint)
    for name, rec in resources.records.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(resources.root / name, path)
        require(sha256(path.read_bytes()).hexdigest() == rec['sha256'], '复制时源文件已更改')
    for i, (key, rows) in enumerate(by_device.items(), 1):
        device = devices[key]
        path, fragment = resources.resolve(resources.root / 'Main.dae', device['uri'])
        original = folder / resources.relative(path)
        target = original.with_name(f'{original.stem}.motion_{i}.dae')
        require(not target.exists(), f'运动副输出文件名冲突 {target.name}')
        write_device_motion(original, target, rows)
        device['uri'] = quote(target.relative_to(folder).as_posix()) + '#' + quote(fragment)
    written, scenes = load_devices(folder, list(devices.values()))
    # A shared static model can still be needed by another instance or a nested reference.
    for unused in resources.records.keys() - written.records.keys():
        (folder / unused).unlink()
    joints = joints_of(scenes)
    for key, rows in by_device.items():
        # Reparenting may reorder the XML tree. Compare identified source nodes by ID.
        original_file = baseline[key]['0']['source_file']
        output_file = scenes[key]['0']['source_file']
        def poses(group, path):
            return {n['source_id']: n['world'] for n in group.values()
                    if n['source_id'] and n['source_file'] == path}
        before, after = poses(baseline[key], original_file), poses(scenes[key], output_file)
        require(before.keys() == after.keys() and all(np.allclose(before[n], after[n], rtol=0, atol=1e-8)
                                                      for n in before), f'{key} 运动绑定改变了源文件初始位姿')
        for row in rows:
            record = joints.get((key, row['id']))
            require(record and record['child'] == row['child'] and record['parent'] == row['parent'],
                    f'{key} 运动副回读与审查记录不一致')
            require(record.get('zero') == row['zero'] and
                    record.get('continuous', False) == row.get('continuous', False),
                    f'{key} 机械零位或连续旋转约定回读失败')
            record['followers'] = row.get('followers', [])
    return list(joints.values())


def _finish(folder, design, resources, scenes, review):
    validation = folder / 'validation'
    joints = _author_devices(folder, design, resources, scenes)
    write_main(folder, design, joints)
    if design.get('format') == 'robotcell.step_baseline/1':
        from .step_baseline import verify_baseline
        write_json(validation / 'step_pose.json', verify_baseline(folder, design))
        write_json(validation / 'step_instances.json', design['instances'])
    write_json(validation / 'initial_pose.json', dict(station=design['station'], frame='station_m_Z_UP',
                                                      devices=design['devices'], joints=joints))
    write_json(validation / 'motion_checks.json', {'checks': design['checks']})
    write_json(validation / 'verified_motion.json', verify_motion(folder))
    assumptions = fixed_assumptions(scenes)
    if review['status'] == 'reference':
        review['fixed_assumptions'] = assumptions
    review['resolved'] = {field: design.get(field, []) for field in ('joints', 'ports', 'pairs', 'checks')}
    write_json(validation / 'review.json', review)
    shutil.copyfile(Path(__file__).with_name('inspect_handoff.py'), folder / 'inspect_handoff.py')
    label = ('公开资料参考包，未经现场确认。' if review['status'] == 'reference' else
             '已确认整体运动。端口与安装记录由程序校验，未逐项人工签认。'
             if review.get('confirmation_scope') == 'motion_overview' else
             '已按本地审查选择生成。确认范围仅限本次装配和运动预期。')
    diagnostics = design['source'].get('diagnostics')
    scope_note = ''
    if diagnostics and review['status'] == 'reference':
        scope_note = (f"有 {len(diagnostics['no_visible_geometry'])} 个显式实例未检出可见几何。"
                      "详见 source_manifest.json 中的 source.diagnostics。\n"
                      + diagnostics['offset_basis'] + "\n")
        if design['source'].get('initial_mount') == 'public_figure_26_simulation':
            scope_note += '按公开资料图 26 补充 030RB_100 的初始工具连接，备用焊钳保持停放。\n'
    (folder / '先读我.txt').write_text(
        f"{design['station']['name']}   {label}\n"
        f"范围 {design['source'].get('scope', design['station']['name'])}，共 {len(design['devices'])} 台设备。\n"
        f"共 {len(joints)} 个可动关节，实测 {len(design['checks'])} 项。"
        f"另有 {sum(g['count'] for g in assumptions)} 条源记录按初态固定，详见 review.json。\n"
        f"{scope_note}"
        "未声明机械零位时仅沿用初始读数，不能据此推断现场零位。\n"
        "先运行 python inspect_handoff.py 核对文件和记录。此脚本不会重做运动试验。\n"
        "从 Main.dae 读取活动场景和 RobotCell v1 扩展，保留 dae_lib 相对路径。\n"
        "设备矩阵相对工位，安装端口相对 link，行主序，米，Z 向上。\n"
        "validation 中 initial_pose 为初态，motion_checks 为预期，verified_motion 为实测。\n"
        "实测只覆盖列出的 MuJoCo 运动学测试，未验证碰撞、动力学、PLC 或现场可用性。\n",
        encoding='utf-8')
    files = {p.relative_to(folder).as_posix(): sha256(p.read_bytes()).hexdigest()
             for p in sorted(folder.rglob('*')) if p.is_file()}
    write_json(validation / 'source_manifest.json',
               dict(format='robotcell.handoff/1', files=files, source=design['source'],
                    input_files={k: v['sha256'] for k, v in resources.records.items()}))
    resources.verify()
    return check_package(folder)


def _build(source, root, out, review):
    out = Path(out).resolve()
    require(not out.exists(), '输出目录已存在，请使用新目录')
    if source.get('format') == 'robotcell.step_baseline/1':
        require(source['source']['grouping'] == 'provided', 'STEP 设备边界和角色待核对，请先提供 --layout')
    resources, scenes = load_devices(root, source['devices'])
    if review is None:
        require(source['source']['kind'] == 'public_aml_reference' and not source.get('joints'),
                '参考模式只读取公开样例已有运动副')
        design = deepcopy(source)
        record = dict(status='reference', pending=[], source=source['source']['kind'],
                      index_sha256=digest(source), human_confirmed=False)
    else:
        design = resolve_review(source, resources, scenes, review)
        record = dict(review, status='confirmed', pending=[], human_confirmed=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out.parent, prefix='.ab-') as tmp:
        staging = Path(tmp) / 'package'
        staging.mkdir()
        summary = _finish(staging, design, resources, scenes, record)
        staging.rename(out)
    return summary


def build_handoff(source, root, out, review):
    """Build an approved A index. Only the separate reference path can omit a review."""
    require(isinstance(review, dict), '需要人工审查记录')
    return _build(source, root, out, review)


def build_reference(aml, out, *, whole_station=False, save_index=None):
    from .st010_reference import reference_input
    aml = Path(aml).resolve()
    source = reference_input(aml, whole_station=whole_station)
    if save_index:
        _save_new(save_index, source)
    return _build(source, aml.parent, out, None)


def _save_new(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)


def main():
    parser = argparse.ArgumentParser(description='RobotCell 运动和安装交接')
    commands = parser.add_subparsers(dest='action', required=True)
    ref = commands.add_parser('reference', help='从公开 ST010 生成联调参考包')
    ref.add_argument('--aml', type=Path, required=True)
    ref.add_argument('--whole-station', action='store_true')
    ref.add_argument('--save-index', type=Path)
    sweep = commands.add_parser('sweep', help='对公开 RobotCell 的全部可动轴分别测试可用方向')
    sweep.add_argument('--scope', choices=('Station', 'ST010', 'ST030'), default='Station')
    sweep.add_argument('--aml', type=Path, required=True)
    sweep.add_argument('--save-index', type=Path)
    review = commands.add_parser('review', help='生成待人工选择的候选表')
    review.add_argument('--agent', action='store_true', help='调用配置的模型补充候选')
    review.add_argument('--feedback', default='')
    review.add_argument('--page', type=Path, help='同时生成可离线播放并整体确认的三维运动预览')
    build = commands.add_parser('build', help='根据已选择的记录生成并实测')
    build.add_argument('--review', type=Path, required=True)
    build.add_argument('--decisions', type=Path, help='导入离线确认表的选择文件')
    for sub in (review, build):
        sub.add_argument('--index', type=Path, required=True)
        sub.add_argument('--resources', type=Path, required=True)
    for sub in (ref, sweep, review, build):
        sub.add_argument('--out', type=Path, required=True)
    replay = commands.add_parser('replay', help='重做运动验证，不修改交接包')
    replay.add_argument('folder', type=Path)
    args = parser.parse_args()
    try:
        if args.action == 'reference':
            report = build_reference(args.aml, args.out, whole_station=args.whole_station,
                                     save_index=args.save_index)
        elif args.action == 'sweep':
            from .robotcell_sweep import sweep_input
            source = sweep_input(args.aml, args.scope)
            if args.save_index:
                _save_new(args.save_index, source)
            report = _build(source, args.aml.resolve().parent, args.out, None)
        elif args.action == 'review':
            source = read_json(args.index)
            sheet = prepare_review(source, args.resources, agent=args.agent,
                                   feedback=args.feedback)
            _save_new(args.out, sheet)
            if args.page:
                from .handoff_review_page import write_review_page
                write_review_page(sheet, source, args.page, root=args.resources)
            report = dict(status='pending', candidates=len(sheet['candidates']), path=str(args.out))
        elif args.action == 'build':
            sheet = read_json(args.review)
            if args.decisions:
                sheet = apply_decisions(sheet, read_json(args.decisions))
            report = build_handoff(read_json(args.index), args.resources, args.out, sheet)
        else:
            report = check_package(args.folder)
            measured = verify_motion(args.folder)
            report.update(engine=measured['engine'], replayed=len(measured['results']))
        print(json.dumps(report, ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError) as exc:
        parser.exit(1, f'交接失败，{exc}\n')


if __name__ == '__main__':
    main()

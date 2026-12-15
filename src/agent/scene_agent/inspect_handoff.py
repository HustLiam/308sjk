"""Offline RobotCell handoff check. Copy this file unchanged beside Main.dae."""
import argparse
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import sys
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET


RC = '{urn:308sjk:robotcell:assembly:1}'
MANIFEST = 'validation/source_manifest.json'
RECORDS = ('initial_pose', 'motion_checks', 'verified_motion', 'review')


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _index(rows, *keys):
    result = {}
    for row in rows:
        values = tuple(row[k] for k in keys)
        key = values[0] if len(keys) == 1 else values
        _require(all(isinstance(v, str) and v.strip() for v in values) and key not in result,
                 f'标识为空或重复 {key}')
        result[key] = row
    return result


def _inventory(root):
    # Resolve names from the actual package, never open arbitrary paths from its manifest.
    files = {}
    for path in root.rglob('*'):
        _require(not path.is_symlink() and path.resolve() == path, f'禁止链接到其他路径 {path}')
        if path.is_file() and not (path.parent.name == '__pycache__' and path.suffix == '.pyc'):
            files[path.relative_to(root).as_posix()] = path
    required = {'Main.dae', '先读我.txt', 'inspect_handoff.py', MANIFEST}
    required.update(f'validation/{name}.json' for name in RECORDS)
    _require(required <= files.keys(), f'交接包缺文件 {sorted(required - files.keys())}')
    manifest = json.loads(files.pop(MANIFEST).read_text(encoding='utf-8-sig'))
    _require(manifest['format'] == 'robotcell.handoff/1' and isinstance(manifest['source'], dict),
             '来源记录或交接版本错误')
    hashes = manifest['files']
    _require(files.keys() == hashes.keys(), f'清单与包内文件不一致 {sorted(files.keys() ^ hashes.keys())}')
    for name, path in files.items():
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        _require(digest.hexdigest() == hashes[name], f'SHA256 不一致 {name}')
    return files, manifest['source']


class _Tree(ET.TreeBuilder):
    def doctype(self, *args):
        raise ValueError('DAE 不允许 DTD')


def _read_dae(path):
    _require(path.stat().st_size <= 64 * 1024 * 1024, f'DAE 超过 64 MiB {path.name}')
    root = ET.parse(path, parser=ET.XMLParser(target=_Tree())).getroot()
    _require(root.tag.rsplit('}', 1)[-1] == 'COLLADA', f'非 COLLADA 文档 {path.name}')
    ids = {}
    for node in root.iter():
        key = node.get('id')
        if key and not node.tag.startswith(RC):
            _require(key not in ids, f'DAE ID 重复 {path.name}#{key}')
            ids[key] = node
    return root, ids


def _visual_tree(files):
    """Walk the active visual scene only, including nested external node/mesh references."""
    documents = {'Main.dae': _read_dae(files['Main.dae'])}
    main = documents['Main.dae'][0]

    def resolve(owner, uri, kind):
        ref = urlsplit(uri.replace('\\', '/'))
        name = unquote(ref.path).replace('\\', '/')
        _require(not (ref.scheme or ref.netloc or ref.query or ':' in name or name.startswith('/')
                      or '..' in name.split('/')), f'禁止包外资源 {uri}')
        target = (PurePosixPath(owner).parent / name).as_posix() if name else owner
        if target not in documents:
            _require(target.startswith('dae_lib/') and target.lower().endswith('.dae') and target in files,
                     f'缺少 DAE 或不在 dae_lib 目录 {target}')
            documents[target] = _read_dae(files[target])
        node = documents[target][1].get(unquote(ref.fragment))
        _require(node is not None and node.tag.rsplit('}', 1)[-1] == kind,
                 f'{owner} 引用的 {kind} 无效 {uri}')
        return target, node

    active = set()
    visited = {}

    def visit(owner, node):
        _require(node not in active, f'DAE 循环引用 {owner}#{node.get("id")}')
        if node in visited:
            return visited[node]
        active.add(node)
        links = {(owner, node.get('id'))} if node.get('id') else set()
        for child in node:
            kind = child.tag.rsplit('}', 1)[-1]
            if kind == 'node':
                links.update(visit(owner, child))
            elif kind == 'instance_node':
                links.update(visit(*resolve(owner, child.attrib['url'], 'node')))
            elif kind == 'instance_geometry':
                resolve(owner, child.attrib['url'], 'geometry')
        active.remove(node)
        visited[node] = links
        return links

    scene, = main.findall('./{*}scene/{*}instance_visual_scene')
    visit(*resolve('Main.dae', scene.attrib['url'], 'visual_scene'))
    return main, documents, visited, resolve


def _matrix(value):
    if isinstance(value, str):
        value = value.split()
    elif len(value) == 4 and all(isinstance(row, list) and len(row) == 4 for row in value):
        value = [x for row in value for x in row]
    values = [float(x) for x in value]
    _require(len(values) == 16 and all(map(math.isfinite, values)), '矩阵应含 16 个有限数值')
    return values


def _assembly(files, pose):
    main, docs, visited, resolve = _visual_tree(files)
    assembly, = main.findall("./{*}extra/{*}technique[@profile='RobotCell']/" + RC + 'assembly')
    _require(assembly.get('version') == '1' and assembly.get('station_id') and assembly.get('name'),
             'Main.dae 工位属性错误')
    _require(pose['station']['id'] == assembly.get('station_id')
             and pose['station']['name'] == assembly.get('name'), '工位与初态不一致')
    station = docs['Main.dae'][1][assembly.attrib['node']]
    _require(station in visited and station.tag.rsplit('}', 1)[-1] == 'node', '工位未挂载到活动场景')

    def table(kind, *keys):
        return _index((item.attrib for item in assembly.findall(RC + kind)), *keys)

    devices = table('device', 'id')
    ports = table('port', 'id')
    pairs = table('pair', 'id')
    joints = table('joint', 'device', 'id')
    poses = _index(pose['devices'], 'id')
    initials = _index(pose['joints'], 'device', 'id')
    _require(devices and devices.keys() == poses.keys() and joints.keys() == initials.keys(),
             '初始位置清单与 Main.dae 设备或关节不一致')
    visual = _index(devices.values(), 'node')
    _require(visual.keys() == {n.get('id') for n in station.findall('./{*}node')},
             '工位下的可视节点和设备不一致')
    links = {}
    for key, item in devices.items():
        node = docs['Main.dae'][1][item['node']]
        uri = item['uri']
        inst, = node.findall('./{*}instance_node')
        _require(node in visited and uri == inst.get('url') == poses[key]['uri']
                 and uri.startswith('dae_lib/'), f'设备引用不一致 {key}')
        _, source = resolve('Main.dae', uri, 'node')
        links[key] = visited[source]
        matrix, = node.findall('./{*}matrix')
        local = _matrix(poses[key]['local'])
        _require(all(math.isclose(a, b, abs_tol=1e-8) for a, b in zip(_matrix(matrix.text), local)),
                 f'设备初始位置不一致 {key}')
        _require(item['parent_id'] == assembly.get('station_id') and item['name'] and item['role']
                 and all(item[k] == poses[key][k] for k in ('parent_id', 'name', 'role')),
                 f'设备工位、名称或角色缺失 {key}')
    for key, item in ports.items():
        _matrix(item['local'])
        _require(any(link == item['link'] for _, link in links[item['device']]), f'端口节点不存在 {key}')
    parents = {}
    for key, item in pairs.items():
        _matrix(item['offset'])
        host, guest = ports[item['host']], ports[item['guest']]
        _require(item['kind'] == 'fixed' and guest['device'] not in parents
                 and item['host_device'] == host['device'] and item['guest_device'] == guest['device'],
                 f'安装对无效或重复 {key}')
        parents[guest['device']] = host['device']
        cursor = host['device']
        while cursor in parents:
            _require(cursor != guest['device'], f'固定安装成环 {key}')
            cursor = parents[cursor]
    for key, item in joints.items():
        source = item['source_file']
        joint = docs[source][1][item['id']]
        _require(joint.tag.rsplit('}', 1)[-1] == 'joint'
                 and {'revolute': 'deg', 'prismatic': 'mm'}.get(item['kind']) == item['unit']
                 and joint.find('./{*}' + item['kind']) is not None
                 and (source, item['child']) in links[item['device']], f'关节或运动节点无效 {key}')
        initial = float(item['q_init'])
        _require(all(item[k] == initials[key][k] for k in ('kind', 'parent', 'child', 'source_file'))
                 and item['unit'] == initials[key]['unit'] and math.isfinite(initial)
                 and math.isclose(initial, float(initials[key]['q_init']), abs_tol=1e-8),
                 f'关节初始值不一致 {key}')
    summary = dict(station_id=assembly.get('station_id'), devices=len(devices), ports=len(ports),
                   pairs=len(pairs), joints=len(joints), dae_files=len(docs) - 1)
    return summary, joints, links, pairs


def _check_motion(expected, verified, joints, links, pairs):
    checks = _index(expected['checks'], 'id')
    results = _index(verified['results'], 'id')
    _require(checks and verified['passed'] is True and checks.keys() == results.keys(),
             '运动检查未通过或结果不完整')
    mm, deg = verified['tolerance_mm'], verified['tolerance_deg']
    _require(0 < mm <= 0.01 and 0 < deg <= 0.001, '运动实测容差无效')

    def errors(records, targets):
        _require(records.keys() == targets.keys(), '测量对象清单不匹配')
        for label, error in records.items():
            _require(0 <= error['position_mm'] <= mm and 0 <= error['rotation_deg'] <= deg,
                     f'位姿实测误差超限 {label}')

    errors(verified['initial_errors'], links)
    for key, check in checks.items():
        joint = joints[check['device'], check['joint']]
        delta = check['delta']
        sample = results[key]
        _require(sample['passed'] is True and sample['returned_to_initial'] is True
                 and all(check[k] == sample[k] for k in ('device', 'joint', 'unit'))
                 and type(delta) in (float, int) and math.isfinite(delta)
                 and abs(delta) > (mm if joint['unit'] == 'mm' else deg)
                 and check['unit'] == joint['unit']
                 and math.isclose(sample['q_init'], float(joint['q_init']), abs_tol=1e-8)
                 and math.isclose(sample['target'], sample['q_init'] + delta, abs_tol=1e-8),
                 f'运动测试未通过或指令不一致 {key}')
        targets = {}
        for field in ('follows', 'stationary'):
            for device in check.get(field, []):
                _require(device in links and device not in targets, f'测试设备不存在或重复 {device}')
                targets[device] = field
            for target in check.get(field + '_links', []):
                device, link = target['device'], target['link']
                label = device + '#' + link
                _require(any(x == link for _, x in links[device]) and label not in targets,
                         f'测试节点不存在或重复 {label}')
                targets[label] = field
        observed = sample['measurements']
        _require(targets and targets == {k: v['expected'] for k, v in observed.items()},
                 f'观测对象或预期不一致 {key}')
        errors({k: v['error'] for k, v in observed.items()}, targets)
        errors(sample['fixed_pair_errors'], pairs)
    return len(checks)


def check_package(folder):
    """Check integrity and recorded outcomes, without replaying or approving motions."""
    try:
        files, source = _inventory(Path(folder).resolve(strict=True))
        pose, expected, verified, review = (
            json.loads(files[f'validation/{name}.json'].read_text(encoding='utf-8-sig')) for name in RECORDS)
        _require(review['pending'] == [] and all(c['choice'] is not None for c in review.get('candidates', []))
                 and all(q['answer'].strip() for q in review.get('questions', [])),
                 '交接包仍有待确认项')
        if review['status'] == 'reference':
            _require(review['human_confirmed'] is False and source['kind'] == 'public_aml_reference',
                     '参考包来源或确认状态错误')
        else:
            _require(review['status'] == 'confirmed' and review['human_confirmed'] is True
                     and review.get('candidates'), '交接包缺少人工确认记录')
        summary, joints, links, pairs = _assembly(files, pose)
        count = _check_motion(expected, verified, joints, links, pairs)
        return dict(passed=True, status=review['status'], checks=count, **summary)
    except (OSError, ET.ParseError, KeyError, TypeError, AttributeError, RecursionError, OverflowError) as exc:
        raise ValueError(f'交接包文件或字段错误 {exc}') from exc


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='离线核查 DAE 交接包及运动验证记录')
    parser.add_argument('folder', nargs='?', default=Path(__file__).resolve().parent)
    try:
        report = check_package(parser.parse_args().folder)
    except ValueError as error:
        sys.exit(f'交接包检查失败，{error}')
    if report['status'] == 'reference':
        print('参考样例，仅核对包内记录，未经现场确认。', file=sys.stderr)
    print(json.dumps(report, ensure_ascii=False, indent=2))

"""STEP grouping and simulation AML for the versioned motion workbench."""

from hashlib import sha256
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import uuid
from zipfile import ZipFile, ZIP_DEFLATED

from .common import confined, digest, publish_new, read_json, write_json
from .handoff_motion import require
from .step_baseline import build_baseline, regroup_baseline

ROOT = Path(__file__).resolve().parents[3]
SAMPLE = ROOT / 'examples/robotcell/ST010/input/ST_010.step'
XSD = ROOT / 'AML_RobotCell_en/CAEX_ClassModel_V2.15.xsd'
SCENES = ROOT / 'scenes'
RESOURCE = 'AutomationMLBaseRoleClassLib/AutomationMLBaseRole/Resource'
MACHINE = 'AutomationMLDMIRoleClassLib/DiscManufacturingEquipment/Machine'
ROLES = {
    'robot': ('机器人', 'AutomationMLDMIRoleClassLib/DiscManufacturingEquipment/Robot'),
    'rail': ('导轨 / 滑台', MACHINE), 'gripper': ('夹爪', 'AutomationMLExtendedRoleClassLib/Clamp'),
    'clamp': ('夹具', 'AutomationMLExtendedRoleClassLib/Clamp'), 'controller': ('控制柜', RESOURCE),
    'welder': ('焊机', MACHINE), 'resource': ('其他设备', RESOURCE),
}


def scan(folder, record, data):
    station = data.get('station', '').strip()
    axis = data.get('up_axis')
    require(re.fullmatch(r'[\w.-]{1,64}', station) and station not in ('.', '..'),
            '请填写工位编号，只用文字、数字、点、横线或下划线。')
    require(axis in ('X', 'Y', 'Z'), '请核对向上轴。')
    sample = data.get('example') == 'step_st010'
    name = str(data.get('path') or '').strip()
    require(sample or (Path(name).is_absolute() and not name.replace('\\', '/').startswith('//')),
            '请选择 STEP 文件或填写本机完整路径。')
    step = SAMPLE if sample else Path(name).resolve()
    require(step.is_file() and step.suffix.lower() in ('.step', '.stp'), '请选择本机 STEP 总装文件。')
    with step.open('rb') as stream:
        require(not stream.read(64).startswith(b'version https://git-lfs'), '尚未下载 STEP 原件，请先取得 Git LFS 文件。')
    draft = folder / 'draft'
    try:
        report = build_baseline(step, draft, station_id=station, up_axis=axis)
    except ModuleNotFoundError as exc:
        if exc.name == 'OCP':
            raise ValueError('本机缺少 STEP 解析器，请安装 requirements-step.txt 中的依赖。') from exc
        raise
    design = read_json(draft / 'index.json')
    layout = read_json(draft / 'layout.json')
    reference = SAMPLE.with_suffix('.layout.json')
    known = read_json(reference) if reference.is_file() else {}
    matched = known.get('source_digest') == layout['source_digest']
    if matched:
        layout = known
    nodes = [{k: row[k] for k in ('id', 'parent_id', 'occurrence', 'kind', 'name')}
             for row in design['instances']]
    record['step'] = dict(station=station, name=step.name, up_axis=axis, report=report,
                          roles={key: label for key, (label, _) in ROLES.items()}, nodes=nodes,
                          devices=layout['devices'], reference=matched, digest=digest(design))
    record.update(phase='grouping', message='静态装配已回读。请核对设备划分、名称和类型。')


def _archive(source, target):
    with ZipFile(target, 'x', compression=ZIP_DEFLATED, compresslevel=3) as archive:
        for path in sorted(source.rglob('*')):
            if path.is_file():
                require(not path.is_symlink() and path.resolve().is_relative_to(source.resolve()),
                        '文件不在装配目录中。')
                archive.write(path, path.relative_to(source).as_posix())


def approve(source, folder, data):
    """Use only the server's immutable geometry. The UI edits ownership, names and roles."""
    draft = source / 'draft'
    design = read_json(draft / 'index.json')
    require(data.get('step_digest') == digest(design), 'STEP 版本已变化，请重新读取。')
    selected = data.get('devices')
    require(isinstance(selected, list) and selected, '请至少选择一个设备根节点。')
    reference = read_json(SAMPLE.with_suffix('.layout.json')) if SAMPLE.with_suffix('.layout.json').is_file() else {}
    fingerprint = design['source']['source_digest']
    known = {r['id']: r for r in reference['devices']} if reference.get('source_digest') == fingerprint else {}
    devices = []
    for row in selected:
        key, role, name = row['id'], row['role'], row['name'].strip()
        require(role in ROLES and 0 < len(name) <= 200, '请核对每台设备的名称和类型。')
        original = known.get(key, {})
        path = original['role_path'] if role == original.get('role') else ROLES[role][1]
        devices.append(dict(id=key, name=name, role=role, role_path=path))
    dest = folder / 'static'
    regroup_baseline(draft, dest, dict(source_digest=fingerprint, devices=devices))
    _archive(dest, folder / 'static.zip')
    return dest / 'index.json'


def _package(folder, version, name='handoff.zip'):
    require(version['confirmed'], '请先确认最新版本的整体运动。')
    asset = next(a for a in version['assets'].values() if a['filename'] == name)
    archive = confined(folder, asset['path'])
    require(sha256(archive.read_bytes()).hexdigest() == asset['sha256'], '交接包已改变，请重新确认运动。')
    return archive


def _extract(folder, version, destination):
    # Only the archive authored by _confirm and checked against its saved hash is accepted.
    with ZipFile(_package(folder, version)) as archive:
        archive.extractall(destination)
    return destination / 'Main.dae'


def prepare_io(folder, version):
    from ..aml_io import simulation_points
    from ..robotcell_handoff import write_assembly
    with TemporaryDirectory(dir=folder) as tmp:
        root = Path(tmp)
        main = _extract(folder, version, root / 'ab')
        aml = write_assembly(main, XSD, root / 'assembly')
        rows, notes = simulation_points(aml, main)
        grip = read_json(ROOT / 'examples/robotcell/ST010_gripper_test.json')
        source = read_json(folder / str(version['revision']) / 'index.json')
        from .st010_motion import matches
        gripper = matches(dict(source, joints=[], ports=[], pairs=[], checks=[])) and any(
            item['component_id'] == grip['component_id'] and item['role'] == 'open' for item in rows)
        points = [{key: r.get(key) for key in ('name', 'dir', 'device', 'type', 'range', 'unit',
                                                'address', 'role', 'per_count')} for r in rows]
        require(any(p['role'] == 'target' for p in points), '未找到可控位置轴，请检查设备类型和关节绑定。')
        version['io'] = dict(points=points, notes=notes, gripper=gripper,
                             digest=digest([version['revision'], version['confirmed_choices'], points]))


def publish_aml(folder, record, data, expose):
    from tools.build_robotcell_aml import build
    version = record['versions'][-1]
    review = version.get('io')
    require(review and data.get('io_digest') == review['digest'], '请重新核对当前版本的 I/O。')
    addresses = data.get('addresses')
    require(isinstance(addresses, dict) and addresses.keys() == {p['name'] for p in review['points']},
            '信号清单已变化，请重新核对。')
    rows = [dict(p, address=addresses[p['name']]) for p in review['points']]
    require(all(isinstance(p['address'], str) and len(p['address']) <= 20 for p in rows), '地址格式不正确。')
    profile = None
    if data.get('gripper') is True:
        require(review['gripper'], '当前装配不适用 ST010 夹指试验参数。')
        profile = ROOT / 'examples/robotcell/ST010_gripper_test.json'
    revision = folder / str(version['revision'])
    with TemporaryDirectory(dir=folder) as tmp:
        tmp = Path(tmp)
        main = _extract(folder, version, tmp / 'ab')
        write_json(tmp / 'points.json', rows)
        staged = tmp / 'release'
        report = build(main, XSD, staged / 'scene', io_list=tmp / 'points.json', gripper_profile=profile)
        _archive(staged / 'scene', staged / 'scene.zip')
        release = revision / ('aml-' + uuid.uuid4().hex)
        publish_new(staged, release)
    files = {'scene.zip': '下载 AML 完整包', 'AmlDocument.aml': '单独下载 AML',
             'io_list.json': '下载 I/O 表', 'build_report.json': '查看检查报告'}
    updated = dict(version)
    updated['assets'] = {k: v for k, v in version['assets'].items() if v['filename'] not in files}
    updated['downloads'] = [d for d in version['downloads'] if d['url'].split('file=')[-1] in updated['assets']]
    for name, label in files.items():
        path = release / name if name == 'scene.zip' else release / 'scene' / name
        expose(record, updated, folder, path, label, name)
    updated['aml'] = dict(report=report, addresses=addresses, gripper=bool(profile),
                          path=str(release / 'scene' / 'AmlDocument.aml'))
    record.update(phase='published', message='AML 已生成，格式、安装关系、轴和 I/O 回读检查通过。')
    record['versions'][-1] = updated


def install_scene(folder, record, data):
    """Verify the downloadable package in isolation before making it discoverable by lx."""
    from ..device_scene import fixed_scene_binding, sha
    from tools.check_robotcell_axes import verify
    version = record['versions'][-1]
    release = version.get('aml')
    require(release and release['report']['aml_sha256'] == data.get('aml_sha256'),
            'AML 版本已改变，请刷新后重试。')
    key = data['aml_sha256']
    SCENES.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=SCENES, prefix='.verify-') as tmp:
        sandbox = Path(tmp)
        main = _extract(folder, version, sandbox / 'ab')
        scene = sandbox / 'scenes' / 'station'
        with ZipFile(_package(folder, version, 'scene.zip')) as archive:
            archive.extractall(scene)
        aml = scene / 'AmlDocument.aml'
        require(sha(aml) == key, '下载包和确认的 AML 不一致。')
        result = verify(aml, main, position_only=True, gripper=release['gripper'])
        existing = fixed_scene_binding(aml, SCENES.parent)
        if existing:
            destination = existing[0].parent
            require((destination / aml.name).is_file() and sha(destination / aml.name) == key
                    and read_json(existing[0]) == read_json(scene / 'device.binding.json'),
                    '已有同一 AML 的其他模型绑定，请先核对场景版本。')
            verify(destination / aml.name, main, position_only=True, gripper=release['gripper'])
        else:
            destination = SCENES / ('assembly_' + key[:16])
            publish_new(scene, destination)
    release['installed'] = dict(path=str(destination / aml.name), axes=result['axes'],
                                gripper=bool(result['gripper']))
    record.update(phase='published', message='已加入本地场景，位置接口与仿真反馈检查通过。')

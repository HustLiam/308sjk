"""Read-only workbench projection of imported packages; not a DeviceIR contract."""
from collections import Counter
import hashlib
import io
import json
import os
from pathlib import PureWindowsPath
from urllib.parse import unquote, urlsplit
import zipfile

from .common import SceneError, confined, read_json, digest


FILES = ('package_manifest.json', 'assembly_checks.json', 'data_destinations.json',
         'logic_models.json', 'body_mapping.json', 'mesh_manifest.json', 'scene.xml',
         'resource_resolution.json', 'mechanical_definitions.json')
ROBOTCELL_FILES = ('robotcell.io.json', 'robotcell.io.generated.json', 'requirement.txt', 'robotcell_authoring.json',
                   'robotcell_review.json', 'standard.aml')
VERIFICATION_FILES = ('io_test.xml', 'plc_test_contract.json', 'test_report.json',
                      'compilation.log', 'deployment.json', 'resolved_bindings.json')
MOTION_FILES = ('request.json', 'motion_plan.json', 'cartesian_plan.json', 'transfer_plan.json', 'trajectory.json', 'plc.xml', 'plc_mapping.json', 'gates.json',
                'compilation.log', 'deployment.json', 'test_report.json')
MOTION_REPLAY = 'motion_preview.json'


def robotcell_motion_config():
    manifest = os.environ.get('ROBOTCELL_OPCUA_RUNTIME_MANIFEST', '').strip()
    runtime_web = os.environ.get('ROBOTCELL_OPCUA_WEB_URL', '').strip()
    if not manifest or not runtime_web:
        return None
    from .robotcell_opcua import ENDPOINT
    endpoint = os.environ.get('ROBOTCELL_OPCUA_ENDPOINT', '').strip() or ENDPOINT
    return {'manifest': manifest, 'runtime_web': runtime_web, 'endpoint': endpoint}


def motion_sample(event, history=()):
    keys = ('t_s', 'state', 'targets_counts', 'qpos_rad', 'qpos_m', 'feedback', 'feedback_sequence',
            'plc_scan_sequence', 'plc_scan_gap_ms', 'plc_enable', 'plc_echoed_mode', 'plc_echoed_sequence', 'plc_observed_feedback',
            'plc_feedback_reference', 'plc_feedback_match', 'plc_enables', 'plc_echoed_sequences', 'cartesian', 'transfer')
    sample = {key: event[key] for key in keys if key in event}
    # Stop observations can report the PLC scan without advancing MuJoCo.
    if 'qpos_rad' not in sample:
        previous_pose = next((row for row in reversed(history)
                              if row.get('t_s') == event.get('t_s') and 'qpos_rad' in row), None)
        if previous_pose is not None:
            sample.update({key: previous_pose[key] for key in ('qpos_rad', 'qpos_m') if key in previous_pose})
    if 'plc_echoed_sequence' in event and 'plc_feedback_reference' not in event:
        echoed = event['plc_echoed_sequence']
        prior = next((row.get('feedback') for row in reversed(history) if row.get('feedback_sequence') == echoed), None)
        sample.update(plc_feedback_reference=prior,
                      plc_feedback_match=event.get('plc_observed_feedback') == prior if prior is not None else None)
    return sample


def motion_transform_indices(bound):
    model = bound.model
    links = sorted({int(model.jnt_bodyid[channel['joint_id']]) for channel in bound.channels.values()}
                   | {i for i, actuator in enumerate(model.body_mocapid) if actuator >= 0})
    drivers = {body: index for index, body in enumerate(links)}
    body_links = [-1]
    for body, parent in enumerate(model.body_parentid[1:], 1):
        body_links.append(drivers.get(body, body_links[int(parent)]))
    bodies = [body for body, driver in enumerate(body_links) if driver >= 0]
    geoms = [geom for geom, body in enumerate(model.geom_bodyid) if body_links[int(body)] >= 0]
    return {'bodies': bodies, 'geoms': geoms, 'link_bodies': links,
            'body_links': [body_links[body] for body in bodies],
            'geom_links': [body_links[int(model.geom_bodyid[geom])] for geom in geoms]}


def motion_pose(data, indices):
    import numpy as np

    links = indices['link_bodies']
    return {'links': np.concatenate((data.xpos[links], data.xmat[links]), axis=1).round(8).tolist()}


def motion_directory(record):
    if (record.get('robotcell_motion_scene') == record['scene_kind']
            and record.get('robotcell_motion_revision') == record.get('preview_revision')):
        return record.get('robotcell_motion')


def motion_files(folder, directory):
    return [f'{directory}/{name}' for name in MOTION_FILES if (folder/directory/name).is_file()]


def motion_state(record, folder, joint_bindings, digests):
    config = robotcell_motion_config()
    state = {'configured': bool(config), 'status': 'not_run', 'files': []}
    if config:
        from .robotcell_opcua import NAMESPACE
        state.update(endpoint=config['endpoint'], namespace=NAMESPACE)
    directory = motion_directory(record)
    if not directory:
        return state
    state['request'] = record.get('robotcell_motion_request', '')
    state['run'] = directory.rsplit('/', 1)[-1]
    state['files'] = motion_files(folder, directory)
    path = folder/directory/'test_report.json'
    if path.is_file():
        report = read_json(path)
        if (report.get('status') == 'passed' or report.get('events')) and not (
                joint_bindings and all(report.get(key) == value for key, value in digests.items())):
            return {**state, 'status': 'stale'}
        keys = ('status', 'stage', 'error', 'openplc_verified', 'confirmed_feedback_scans', 'enable_cleared',
                'endpoint', 'namespace', 'component_ids', 'bound_component_ids', 'inactive_qpos_unchanged', 'cartesian')
        state.update({key: report[key] for key in keys if key in report})
        if events := report.get('events'):
            state['sample'] = motion_sample(events[-1], events[:-1])
            state['has_replay'] = (folder/directory/MOTION_REPLAY).is_file()
    elif record.get('phase') == 'moving_robotcell':
        state.update(status='running', stage=record['stage'])
    elif record.get('phase') == 'stopping' and record.get('stage') == '正在停止 OPC UA 运动验证':
        state.update(status='stopping')
    elif record.get('phase') in ('interrupted', 'failed', 'cancelled'):
        state.update(status=record['phase'], error=(record.get('error') or {}).get('message'))
    return state


def embedded_record(record,folder,report=None):
    """Project old direct-import records that already have authoritative embedded IO."""
    if record.get('robotcell'):return record
    if report is None:
        path=folder/record['scene_kind']/'package_manifest.json'
        report=read_json(path) if path.is_file() else {}
    if report.get('robotcell_position_io'):
        return {**record,'robotcell':True,'robotcell_input':'embedded'}
    return record


def robotcell_source(record,folder):
    standard=folder/'standard.aml'
    return folder/'input.aml' if record.get('robotcell_input')=='embedded' and not standard.is_file() else standard


def package_files(record):
    files=['input.aml']+[record['scene_kind']+'/'+name for name in FILES]
    if record.get('robotcell'):
        files.extend(ROBOTCELL_FILES)
        files.append(record['scene_kind']+'/robotcell_io_bindings.json')
        if directory:=record.get('robotcell_verification'):
            files.extend(directory+'/'+name for name in VERIFICATION_FILES)
        if directory:=record.get('robotcell_motion'):
            files.extend(directory+'/'+name for name in MOTION_FILES)
    return files


def position_io_file(aml):
    """Read the reusable IO list from the AML shipped with this task."""
    from .robotcell_aml import read_position_io

    mapping = read_position_io(aml) if aml.is_file() else None
    return _json_file(mapping) if mapping and mapping.get('io_list') else None


def _json_file(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf8')


def source_bundle_available(report):
    return bool(report.get('assembly', {}).get('compiled') and report.get('resources'))


def _portable_path(name):
    return all(part and part not in ('.', '..') and not part.endswith((' ', '.'))
               and not PureWindowsPath(part).is_reserved()
               and all(ord(char) >= 32 and char not in '\\:<>"|?*' for char in part)
               for part in name.split('/'))


def source_bundle(folder, scene_kind, report):
    """Archive captured, hash-checked package resources using their original layout."""
    from .resources import PackageResources

    source = confined(folder, f'{scene_kind}/source')
    resolver = PackageResources(source)
    entry = report['source']['file'].replace('\\', '/').rsplit('/', 1)[-1]
    files = {}
    seen = set()
    for row in report['resources']:
        name = row['path']
        if not _portable_path(name) or name.casefold() in seen:
            raise SceneError('源文件名无法安全放入可移植的资源包：' + name, 'resource_import')
        seen.add(name.casefold())
        path = confined(source, name)
        # Prompt/response snapshots for temporary geometry are task evidence, not model dependencies.
        if name.startswith('_resolved/') and path.name in ('request.json', 'response.json', 'proposal.json'):
            continue
        if not path.is_file() or path.stat().st_size != row['bytes']:
            raise SceneError('装配源资源缺失或已变化：' + name, 'resource_import')
        files[name] = (path, row)
    if entry not in files or report['source']['sha256'] != files[entry][1]['sha256']:
        raise SceneError('找不到与当前装配对应的 AML 快照', 'resource_import')
    if sum(row['bytes'] for _, row in files.values()) > 1024 * 1024 * 1024:
        raise SceneError('装配源资源包超过 1024 MiB', 'resource_import')

    aliases = {}
    missing = set()
    for ref in report.get('references', []):
        if ref['status'] == 'missing':
            missing.add(ref['path'])
        if not ref.get('alias') or ref['path'] not in files:
            continue
        owner = confined(source, ref['owner'])
        uri = urlsplit(ref['uri'].replace('\\', '/'))
        raw = unquote(uri.path)
        if uri.scheme == 'file':
            original = source / raw.lstrip('/')
        else:
            original = owner.parent / raw if raw else owner
        aliases[resolver.relative(original)] = ref['path']

    decision_fields = ('action', 'scope', 'asset', 'model_to_component', 'unit', 'up_axis')
    resolutions = {}
    for row in report.get('component_resolution', []):
        decision = row.get('decision') or {}
        if decision and (not decision.get('asset') or decision['asset'] in files):
            resolutions[row['component_id']] = {key: decision[key] for key in decision_fields if key in decision}

    inventory = {'aml': f'source/{entry}', 'aml_sha256': report['source']['sha256'],
                 'assembly_status': report.get('status'), 'missing_references': sorted(missing),
                 'files': {name: row['sha256'] for name, (_, row) in files.items()}}
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, (path, row) in files.items():
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != row['sha256']:
                raise SceneError('装配源资源已变化：' + name, 'resource_import')
            archive.writestr('source/' + name, content)
        archive.writestr('source_package.json', _json_file(inventory))
        if mapping := report.get('robotcell_position_io'):
            archive.writestr('io_list.json', _json_file(mapping))
        if aliases:
            archive.writestr('aliases.json', _json_file(aliases))
        if resolutions:
            archive.writestr('resolutions.json', _json_file(resolutions))
        archive.writestr('README.txt', (
            f'AML 装配源包\n解压后保留 source/ 内的相对目录。\nAML 入口为 source/{entry}。\n'
            '在工作台选择“导入完整 AML 资源包”，填写后端主机上的 AML 完整路径。\n'
            '如有 aliases.json，把其内容填入资源路径修正。\n'
            '如有 resolutions.json，可用 GC 的 import_package(..., resolutions=...) 保留补件决定。\n'
            'io_list.json（如有）从 AML 的内嵌 IO 读取，可用于核对。\n'
            'source_package.json 记录文件哈希、装配状态和缺失的引用。\n'))
    return stream.getvalue()


def robotcell_state(record, folder, model, scene_ready):
    from .robotcell_aml import read_position_io

    review_path=folder/'robotcell_review.json'
    review=read_json(review_path) if review_path.is_file() else {}
    points=[]
    aml=robotcell_source(record,folder)
    if aml.is_file():
        try:points=(read_position_io(aml) or {}).get('io_list',[])
        except (SceneError, OSError, ValueError):pass
    scene=folder/record['scene_kind']
    scene_xml=scene/'scene.xml'
    binding=model.get('robotcell_io',{})
    safe_binding={key:binding[key] for key in ('status','points','error') if key in binding}
    joint_bindings={}
    digests={}
    if binding.get('status')=='bound':
        audit_path=scene/'robotcell_io_bindings.json'
        if audit_path.is_file() and scene_xml.is_file() and aml.is_file():
            audit=read_json(audit_path)
            digests={'scene_sha256':hashlib.sha256(scene_xml.read_bytes()).hexdigest(),
                     'aml_sha256':hashlib.sha256(aml.read_bytes()).hexdigest()}
            if (audit.get('status')=='bound' and audit.get('io_list')==points
                    and all(audit.get(key)==value==binding.get(key) for key,value in digests.items())):
                records={row['body']:row for row in model.get('joint_records',[]) if 'body' in row}
                channels=audit.get('channels',{})
                for point in points:
                    name=point['name'];channel=channels.get(name,{})
                    row=records.get(channel.get('body'),{})
                    if (channel.get('joint_name') and type(channel.get('joint_id')) is int
                            and row.get('source_id')==point.get('source_id')
                            and row.get('source_file')==point.get('source_file')):
                        joint_bindings[name]={'source_joint':row.get('name'),'joint_name':channel['joint_name'],
                                              'joint_id':channel['joint_id']}
        expected={p['name'] for p in points if p['role'] in ('target','actual')}
        if not expected or set(joint_bindings)!=expected:
            safe_binding.update(status='failed',error='当前 AML 与模型的关节绑定证据缺失或已变化。')
            joint_bindings={}
    verification={'status':'not_run','mode':None,'openplc_verified':False}
    directory=record.get('robotcell_verification')
    if (directory and record.get('robotcell_verification_scene')==record['scene_kind']
            and record.get('robotcell_verification_revision')==record.get('preview_revision')):
        path=folder/directory/'test_report.json'
        if path.is_file():
            result=read_json(path)
            if result.get('status')=='passed':
                current=bool(joint_bindings and all(result.get(key)==value for key,value in digests.items()))
            else:current=True
            if current:
                verification={**verification,**{k:result[k] for k in ('status','mode','openplc_verified','error') if k in result},
                              'cycles':len(result.get('events',[]))}
    return {'review':{k:review[k] for k in ('status','stage','errors','questions','review','candidates','io_origin','source_mode') if k in review},
            'signals':points,'binding':safe_binding,'joint_bindings':joint_bindings,'verification':verification,
            'motion':motion_state(record,folder,joint_bindings,digests),
            'can_verify':bool(scene_ready and model.get('structural_checks_passed') and joint_bindings)}


def state(record, folder, occupied, preview=None):
    root = folder/record['scene_kind']
    path = root/'package_manifest.json'
    report = read_json(path) if path.is_file() else {}
    record=embedded_record(record,folder,report)
    assembly = report.get('assembly', {})
    scene_ready = bool(assembly.get('compiled') and assembly.get('actual_geoms', 0) > 0)
    preview_issue = None
    if report and assembly.get('compiled') and not scene_ready:
        preview_issue = {'code':'no_geometry', 'message':
            'AML 已解析，但没有加载到三维几何。单独上传 AML 不会上传它引用的 DAE、XSD 和 LogicXML 文件。'
            '请选择“导入完整 AML 资源包”，填写后端主机上同一份 AML 的完整路径，并保留资源相对目录；'
            '若资源包本身缺少模型，请在检查结果中选择导入或临时生成。'}
    components = report.get('components', [])
    ir = None
    if components:
        ir = {'station':components[0]['name'], 'source':report['source'], 'facts_sha256':digest(report),
              'components':[{'id':c['id'], 'name':c['name'], 'type':c['role'].get('RefBaseRoleClassPath', 'AML').split('/')[-1],
                             'parent_id':c['parent_id'], 'parameters':c['attributes'], 'source_matrix':c['local'],
                             'source':{'locator':c['source']}}
                            for c in components],
              'interfaces':[dict(f, type='MechanicalMount' if 'AttachmentInterface' in f['class'] else f['class'].split('/')[-1]) for f in report['interfaces']],
              'connections':report['connections'], 'assemblies':report['connections'], 'joints':[], 'io':[]}
        for c in components:
            for name, matrix in c.get('mechanical_definition',{}).get('interfaces',{}).items():
                ir['interfaces'].append({'id':'mechanical_'+digest([c['id'],name])[:20], 'name':name,
                    'component_id':c['id'], 'type':'MechanicalMount', 'source_matrix':matrix,
                    'attributes':{'definition_sources':c.get('mechanical_sources',[])}, 'parameters':{}})
    checks = [{'name':'MuJoCo compile', 'passed':assembly.get('compiled', False),
               'details':{k:v for k,v in assembly.items() if k not in ('joint_records','attachment_checks','structural_checks')}}]
    if 'structural_checks_passed' in assembly:
        checks.append({'name':'Imported body / joint mapping', 'passed':assembly['structural_checks_passed'],
                       'details':{'count':len(assembly['structural_checks']), 'scope':'仅核对声明到实际 MuJoCo 的结构映射；不代表设备验收通过'}})
    checks.extend({'name':row['name'], 'passed':False, 'status':'not_evaluated', 'details':row} for row in assembly.get('attachment_checks', []))
    connected={l[k] for l in report.get('connections',[]) for k in ('a','b') if k in l}
    from .package_findings import io_binding, findings
    setup=None
    if record.get('robotcell'):
        setup=robotcell_state(record,folder,assembly,scene_ready)
        points=setup['signals']
        variables=Counter(p['component_id'] for p in points)
        joints=Counter(p['component_id'] for p in points if p['role']=='target')
        binding=setup['binding']
        status={'bound':'bound','failed':'mismatch'}.get(binding.get('status'),'unavailable')
        independent_io={'status':status,'scope':'component','communication':setup['verification']['status'],
                        'scene_acceptance':'not_run','components':[],'message':binding.get('error') or
                        ('信号来自本任务的标准 AML；组件 IO 已定位到实际仿真关节。' if status=='bound' else '等待本任务组件 IO 绑定。')}
        independent_io['components']=[{'id':c['id'],'name':c['name'],'variable_count':variables[c['id']],
                                       'joint_count':joints[c['id']]} for c in components if c['id'] in variables]
    else:
        independent_io=io_binding(report, root, preview)
    mapping = root/'body_mapping.json'
    body_owners = {}
    if scene_ready and mapping.is_file():
        try:
            body_owners = read_json(mapping).get('bodies', {})
        except (OSError, ValueError, AttributeError):
            pass  # Component and connection locations still come from the AML manifest.
    pending = findings(report, independent_io, body_owners)
    missing=Counter(ref['path'] for ref in report.get('references',[])
                    if ref.get('status')=='missing' and ref.get('path'))
    files = [path for path in package_files(record) if (folder/path).is_file()]
    if setup and setup['signals']:
        if 'standard.aml' not in files:
            files.append('standard.aml')  # Older direct imports only retained input.aml.
        files.append('io_list.json')
    result={**record, 'occupied':occupied, 'resource_package':True, 'device_ir':ir,
            'source_sha256':report.get('source',{}).get('sha256'), 'candidates':[],
            'reports':{'assembly':{'checks':checks}}, 'scene_ready':scene_ready,
            'resource_preview_issue':preview_issue,
            'can_build':False, 'all_approved':False, 'model_frozen':False, 'geometry_only':True,
            'has_replay':False, 'has_preview':False, 'test_modules':[], 'test_plan':None,
            'plc_acceptance':'not_run', 'pending':pending, 'independent_io':independent_io,
            'missing_resources':[{'path':path,'references':count} for path,count in sorted(missing.items())],
            'package_counts':report.get('counts',{}), 'package_assembly':assembly,
            'resource_resolution':report.get('component_resolution',[]),
            'mechanical_definitions':report.get('mechanical_definition',{}),
            'files':files, 'source_bundle':not record.get('busy') and source_bundle_available(report),
            'interface_properties':{f['id']:{'connected':f['id'] in connected,'editable':False} for f in (ir['interfaces'] if ir else [])},
            'model_xml_sha256':assembly.get('model_xml_sha256')}
    if setup is not None:result['robotcell_setup']=setup
    return result


def model(folder, scene_kind='imported_scene'):
    import mujoco
    root = folder/scene_kind
    report = read_json(root/'assembly_checks.json')
    if not report.get('compiled'):
        from .common import SceneError
        raise SceneError('资源场景尚未完成编译', 'resource_import')
    if not report.get('actual_geoms', 0):
        from .common import SceneError
        raise SceneError('AML 已解析，但未加载三维几何；请导入包含关联模型的完整资源包', 'resource_import')
    m = mujoco.MjModel.from_xml_path(str(root/'scene.xml'))
    d = mujoco.MjData(m); mujoco.mj_forward(m,d)
    owners = {name:row['component_id'] for name,row in read_json(root/'body_mapping.json')['bodies'].items()}
    return m,d,owners,{'model_xml_sha256':report['model_xml_sha256'], 'candidate':True}

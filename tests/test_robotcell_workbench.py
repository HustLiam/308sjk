import base64
import hashlib
import io
import json
import threading
import time
import zipfile
from types import SimpleNamespace

import mujoco
import pytest

from src.agent.scene_agent import robotcell_aml, robotcell_io, robotcell_opcua_run, robotcell_workflow
from src.agent.scene_agent.common import write_json
from src.agent.scene_agent.package_web import motion_sample
from src.agent.scene_agent.web import SceneWebError, SceneWorkbench


def finished(workbench, task):
    deadline = time.monotonic() + 5
    state = workbench.state(task)
    while state['busy'] and time.monotonic() < deadline:
        time.sleep(.01)
        state = workbench.state(task)
    assert not state['busy'], state
    return state


def write_joint_evidence(scene, assembly, mapping, aml, *, loaded=True):
    xml=scene/'scene.xml'
    xml.write_bytes(b'<mujoco/>')
    hashes={'scene_sha256':hashlib.sha256(xml.read_bytes()).hexdigest(),
            'aml_sha256':hashlib.sha256(aml).hexdigest()}
    point=mapping['io_list'][0]
    record={'body':'b1','name':'J1','source_file':point.get('source_file'),'source_id':point.get('source_id')}
    channels={point['name']:{'body':'b1','joint_name':'jb1','joint_id':4}}
    state='bound' if loaded else 'failed'
    assembly.update(joint_records=[record] if loaded else [], robotcell_io={'status':state,'points':1,**hashes})
    write_json(scene/'robotcell_io_bindings.json',{'status':state,**hashes,'io_list':mapping['io_list'],
                                                 'channels':channels if loaded else {}})


def test_robotcell_task_keeps_review_binding_and_verification_separate(tmp_path, monkeypatch):
    raw = tmp_path / 'robot.aml'
    raw.write_text('source', encoding='utf-8')
    mapping = {'io_list': [{'component_id': 'robot', 'name': 'joint_target', 'role': 'target',
                            'source_file':'robot.dae','source_id':'source_j1'}]}
    scene_digest = hashlib.sha256(b'<mujoco/>').hexdigest()
    aml_digest = hashlib.sha256(b'standard.aml').hexdigest()
    manifest = {'source': {'file': 'standard.aml', 'sha256': 'derived'}, 'components': [],
                'interfaces': [], 'connections': [], 'assembly': {
                    'compiled': True, 'actual_geoms': 1, 'model_xml_sha256': 'model',
                    'structural_checks_passed': True, 'structural_checks': []}}

    def build(source, facts, request, folder, **kwargs):
        assert source == raw and facts == mapping and request == '核对位置反馈'
        for name in ('input.aml', 'standard.aml', 'requirement.txt'):
            (folder / name).write_text(name, encoding='utf-8')
        source_snapshot = folder / 'imported_scene' / 'source' / 'standard.aml'
        source_snapshot.parent.mkdir(parents=True)
        source_snapshot.write_text('derived', encoding='utf-8')
        scene = source_snapshot.parent.parent
        write_joint_evidence(scene,manifest['assembly'],mapping,b'standard.aml')
        write_json(scene / 'package_manifest.json', manifest)
        review = {'ok': True, 'status': 'assembled', 'stage': 'assembly'}
        write_json(folder / 'robotcell_review.json', review)
        write_json(folder / 'robotcell.io.json', mapping)
        return {'review': review, 'report': manifest}

    calls = []
    sample = {'t_s': 0.5, 'state': 1, 'qpos_rad': {'joint_target': 0.2}, 'targets_counts': {'joint_target': 573},
              'plc_scan_sequence': 18, 'feedback_sequence': 15, 'plc_echoed_sequence': 14,
              'plc_observed_feedback': {'joint_actual': 563}, 'plc_feedback_reference': {'joint_actual': 563},
              'plc_feedback_match': True, 'feedback': {'joint_actual': 573}}
    final = {**sample, 't_s': 0.6, 'qpos_rad': {'joint_target': 0.4}}
    capture_ready, allow_capture = threading.Event(), threading.Event()
    sampled, finish_motion = threading.Event(), threading.Event()

    def verify(aml, scene, output, *, adapter, motion, offline, cancelled, progress):
        assert aml.name == 'standard.aml' and scene.name == 'imported_scene'
        assert offline is True
        calls.append((adapter, motion))
        cancelled()
        result = {'status': 'passed', 'mode': 'modbus_scan_substitute', 'openplc_verified': False,
                  'events': [{}], 'scene_sha256': scene_digest, 'aml_sha256': aml_digest}
        write_json(output / 'test_report.json', result)
        return result

    def verify_motion(aml, scene, output, request, *, adapter, motion, author_factory, cancelled,
                      progress, frame, manifest, runtime_web, endpoint):
        assert aml.name == 'standard.aml' and scene.name == 'imported_scene'
        assert request == 'robot 的 J1 移至 10 度'
        assert adapter['cycle_hz'] == motion['max_speed_deg_s'] == 30
        assert manifest == str(tmp_path/'robotcell_opcua.conf')
        assert runtime_web == 'http://127.0.0.1:18080' and endpoint == 'opc.tcp://127.0.0.1:14840/robotcell'
        assert author_factory(None) is workbench.control
        cancelled()
        output.mkdir(parents=True)
        (output/'plc.xml').write_text('<project/>', encoding='utf-8')
        model=mujoco.MjModel.from_xml_string('''<mujoco><worldbody>
          <geom type="plane" size="2 2 .1"/><body name="joint"><joint axis="0 1 0"/>
          <geom type="box" size=".1 .1 .1" pos="0 0 .3"/><body pos="0 0 .2">
          <geom type="sphere" size=".1"/></body></body></worldbody></mujoco>''')
        data=mujoco.MjData(model)
        bound=SimpleNamespace(model=model,data=data,channels={'joint_target': {'joint_id': 0}})
        data.qpos[0]=0.2; mujoco.mj_kinematics(model,data)
        capture_ready.set()
        assert allow_capture.wait(5)
        progress('正在核对扫描反馈')
        frame(sample, bound)
        sampled.set()
        assert finish_motion.wait(5)
        data.qpos[0]=.4; mujoco.mj_kinematics(model,data)
        frame(final, bound)
        result = {'status': 'passed', 'openplc_verified': True, 'confirmed_feedback_scans': 15, 'enable_cleared': True,
                  'events': [sample,final], 'scene_sha256': scene_digest, 'aml_sha256': aml_digest}
        write_json(output/'test_report.json', result)
        return result

    monkeypatch.setattr(robotcell_workflow, 'build_robotcell_task', build)
    monkeypatch.setattr(robotcell_aml, 'read_position_io', lambda _path: mapping)
    monkeypatch.setattr(robotcell_io, 'verify_robotcell', verify)
    monkeypatch.setattr(robotcell_opcua_run, 'verify_opcua_motion', verify_motion)
    monkeypatch.delenv('ROBOTCELL_OPCUA_RUNTIME_MANIFEST', raising=False)
    monkeypatch.delenv('ROBOTCELL_OPCUA_ENDPOINT', raising=False)
    workbench = SceneWorkbench(tmp_path / 'workbench', author_factory=lambda *_: pytest.fail('Unexpected author'))
    try:
        state = workbench.prepare_robotcell({'path': str(raw), 'mapping': mapping, 'request': '核对位置反馈'})
        task = state['id']
        state = finished(workbench, task)
        assert state['robotcell_setup']['signals'] == mapping['io_list']
        assert state['robotcell_setup']['joint_bindings'] == {'joint_target': {
            'source_joint':'J1','joint_name':'jb1','joint_id':4}}
        assert state['robotcell_setup']['binding']['status'] == 'bound'
        assert state['robotcell_setup']['verification']['status'] == 'not_run'
        assert not calls and state['plc_acceptance'] == 'not_run' and state['model_frozen'] is False
        assert workbench.file(task, 'robotcell.io.json').is_file()
        assert workbench.file(task, 'standard.aml').is_file()
        assert (workbench.directory(task) / 'package_source' / 'standard.aml').is_file()
        with pytest.raises(SceneWebError):
            workbench.file(task, 'package_source/standard.aml')

        payload = {'task': task, 'revision': state['revision'], 'settings': {
            'cycle_hz': 30, 'command_timeout_s': 2, 'max_speed_deg_s': 30}}
        with pytest.raises(SceneWebError, match='确认'):
            workbench.verify_robotcell(payload)
        assert not calls
        workbench.verify_robotcell({**payload, 'offline': True})
        state = finished(workbench, task)
        assert state['robotcell_setup']['verification'] == {'status': 'passed', 'mode': 'modbus_scan_substitute',
                                                           'openplc_verified': False, 'cycles': 1}
        assert state['plc_acceptance'] == 'not_run'
        evidence = next(path for path in state['files'] if path.endswith('/test_report.json'))
        assert workbench.file(task, evidence).is_file()
        assert len(calls) == 1 and raw.read_text(encoding='utf-8') == 'source'

        motion = {'task': task, 'revision': state['revision'], 'request': 'robot 的 J1 移至 10 度'}
        assert not state['robotcell_setup']['motion']['configured']
        with pytest.raises(SceneWebError, match='尚未配置'):
            workbench.robotcell_motion(motion)
        monkeypatch.setenv('ROBOTCELL_OPCUA_RUNTIME_MANIFEST', str(tmp_path/'robotcell_opcua.conf'))
        monkeypatch.setenv('ROBOTCELL_OPCUA_WEB_URL', 'http://127.0.0.1:18080')
        workbench.author_factory = lambda control: control
        with pytest.raises(SceneWebError, match='版本'):
            workbench.robotcell_motion({**motion, 'revision': -1})
        assert workbench.robotcell_motion({**motion, 'runtime_web': 'ignored'})['phase']=='moving_robotcell'
        assert capture_ready.wait(5)
        with workbench.lock:
            allow_capture.set()
            assert sampled.wait(2), 'scan frames and progress must not take the Workbench lock'
        running=workbench.state(task)['robotcell_setup']['motion']
        assert running['status']=='running' and running['sample']==sample
        assert running['stage']=='正在核对扫描反馈'
        with monkeypatch.context() as patch:
            patch.setattr(workbench, '_package_state', lambda *_: pytest.fail('Live polling loaded the full assembly'))
            update = workbench.state(task, motion_run=running['run'])
        assert update['busy'] and update['stage'] == running['stage']
        assert update['motion_update'] == {key:running[key] for key in ('run','status','stage','files')}
        latest=workbench.robotcell_motion_view(task,running['run'])
        assert latest['indices']=={'bodies':[1,2],'geoms':[1,2],'link_bodies':[1],
                                  'body_links':[0,0],'geom_links':[0,0]}
        assert latest['frame']['links'][0][3]!=1.0
        assert latest['frame']['sample']==sample
        assert workbench.robotcell_motion_view(task, running['run'], after=latest['frame']['sequence'])['frame'] is None
        finish_motion.set()
        complete=finished(workbench,task)['robotcell_setup']
        assert complete['verification']['status']=='passed'
        assert complete['motion']['status']=='passed' and complete['motion']['openplc_verified'] is True
        assert complete['motion']['confirmed_feedback_scans']==15 and complete['motion']['sample']==final
        assert complete['motion']['has_replay'] is True
        replay=workbench.robotcell_motion_view(task,running['run'],replay=True)
        assert [frame['sample'] for frame in replay['frames']]==[sample,final]
        assert replay['frames'][0]['links']!=replay['frames'][1]['links']
        assert 'motion_update' not in workbench.state(task, motion_run=running['run'])
        assert {workbench.file(task,artifact).name for artifact in complete['motion']['files']}=={'plc.xml','test_report.json'}

        scene_xml = workbench.directory(task) / 'imported_scene' / 'scene.xml'
        scene_xml.write_text('<mujoco model="changed"/>', encoding='utf-8')
        stale=workbench.state(task)['robotcell_setup']
        assert stale['verification']['status']=='not_run' and not stale['joint_bindings'] and not stale['can_verify']
        assert stale['motion']['status']=='stale' and 'openplc_verified' not in stale['motion']
        with pytest.raises(SceneWebError,match='采样已过期'):
            workbench.robotcell_motion_view(task,running['run'],replay=True)
    finally:
        allow_capture.set()
        finish_motion.set()
        workbench.close()


def test_older_motion_feedback_is_aligned_by_plc_echo_not_latest_model_sample():
    history=[{'feedback_sequence':14,'feedback':{'actual':101}},
             {'feedback_sequence':15,'feedback':{'actual':120}}]
    event={'feedback_sequence':16,'feedback':{'actual':145},'plc_echoed_sequence':14,
           'plc_observed_feedback':{'actual':101}}
    aligned=motion_sample(event,history)
    assert aligned['plc_feedback_reference']=={'actual':101}
    assert aligned['plc_feedback_match'] is True and aligned['feedback']=={'actual':145}
    assert motion_sample({**event,'plc_echoed_sequence':12},history)['plc_feedback_match'] is None
    assert motion_sample({**event,'plc_observed_feedback':{'actual':102}},history)['plc_feedback_match'] is False


def test_robotcell_rejects_duplicate_manual_json_fields_before_creating_task(tmp_path):
    raw = tmp_path / 'input.aml'
    raw.write_text('source', encoding='utf-8')
    workbench = SceneWorkbench(tmp_path / 'workbench')
    try:
        with pytest.raises(SceneWebError, match='重复字段'):
            workbench.prepare_robotcell({'path': str(raw), 'request': '核对位置反馈', 'io': {
                'name': 'manual.json', 'text': '{"io_list":[],"io_list":[]}'}})
        assert workbench.listing()['tasks'] == []
    finally:
        workbench.close()


def test_model_only_robotcell_authoring_surfaces_clarifications(tmp_path, monkeypatch):
    model=tmp_path/'robot.dae'
    model.write_text('source model',encoding='utf-8')
    candidate={'component_id':'model_robot','name':'Robot','path':'robot.dae','joints':[
        {'source_id':'source_j1','source_file':'robot.dae','name':'J1','type':'hinge','range_deg':[-45,45]}]}

    def build(source,mapping,request,folder,*,model_path,component_id,joint_ids,**kwargs):
        assert source is None and mapping is None and request=='' and model_path==model
        assert component_id=='model_robot' and joint_ids==['source_j1']
        review={'ok':False,'status':'needs_clarification','stage':'input','questions':['请确认安装关系。'],
                'candidates':[candidate],'source_mode':'articulated_dae'}
        write_json(folder/'robotcell_review.json',review)
        return {'review':review,'report':None}

    monkeypatch.setattr(robotcell_workflow,'build_robotcell_task',build)
    workbench=SceneWorkbench(tmp_path/'workbench',author_factory=lambda *_:pytest.fail('Unexpected author'))
    try:
        started=workbench.prepare_robotcell({'model_path':str(model),'component_id':'model_robot','joint_ids':['source_j1']})
        state=finished(workbench,started['id'])
        assert state['robotcell_input']=='model' and not state['scene_ready']
        assert state['robotcell_setup']['review']['candidates']==[candidate]
        assert state['robotcell_setup']['review']['questions']==['请确认安装关系。']
        assert workbench.file(started['id'],'robotcell_review.json').is_file()
    finally:
        workbench.close()


@pytest.mark.parametrize('uploaded', [False, True])
def test_embedded_aml_import_is_direct_and_terminates_streaming(tmp_path, monkeypatch, uploaded):
    from src.agent.scene_agent import package_import

    source = tmp_path / 'standard.aml'
    original = b'<CAEXFile/>'
    source.write_bytes(original)
    mapping = {'io_list': [{'component_id': 'robot', 'name': 'joint_actual', 'role': 'actual',
                            'source_file':'robot.dae','source_id':'source_j1'}]}
    published = threading.Event()
    release = threading.Event()

    def build(path, output, *, aliases, progress, preview, resolutions=None):
        snapshot = output / 'source' / path.name
        snapshot.parent.mkdir(parents=True)
        snapshot.write_bytes(path.read_bytes())
        asset = snapshot.parent / 'dae' / 'actual.dae'
        asset.parent.mkdir()
        asset.write_bytes(b'<COLLADA/>')
        (snapshot.parent/'local-untracked.json').write_bytes(b'not part of the importer snapshot manifest')
        resources = [{
            'path': resource.relative_to(snapshot.parent).as_posix(), 'bytes': resource.stat().st_size,
            'sha256': hashlib.sha256(resource.read_bytes()).hexdigest(),
        } for resource in (snapshot, asset)]
        manifest = {'source': {'file': str(path), 'sha256': hashlib.sha256(original).hexdigest()},
                    'components': [], 'interfaces': [], 'connections': [], 'robotcell_position_io': mapping,
                    'resources': resources, 'status': 'partial_assembly',
                    'assembly': {'compiled': True, 'actual_geoms': 0 if uploaded else 1,
                                 'structural_checks_passed': True, 'structural_checks': []}}
        manifest['references'] = [{'owner': path.name, 'uri': 'file:///dae/model%20reference.dae#geom',
                                   'path': 'dae/actual.dae', 'alias': 'dae/actual.dae', 'status': 'resolved'}]
        if uploaded:
            manifest['references'].extend({'path':'dae/arm.dae','status':'missing','fragment':fragment}
                                          for fragment in ('base','tool'))
        preview(manifest, {}, {})
        published.set()
        assert release.wait(5)
        write_joint_evidence(output,manifest['assembly'],mapping,original,loaded=not uploaded)
        write_json(output / 'package_manifest.json', manifest)
        return manifest

    monkeypatch.setattr(package_import, 'import_package', build)
    monkeypatch.setattr(robotcell_aml, 'read_position_io', lambda path: mapping if path.read_bytes() == original else None)
    workbench = SceneWorkbench(tmp_path / 'workbench', author_factory=lambda *_: pytest.fail('Unexpected author'))
    try:
        payload = {'aml': {'name': source.name, 'data': base64.b64encode(original).decode()}} if uploaded else {'path': str(source)}
        ident = workbench.import_package(payload)['id']
        assert published.wait(5)
        assert 'assembly_preview' in workbench.state(ident)
        release.set()
        state = finished(workbench, ident)
        assert state['robotcell_input'] == 'embedded' and 'assembly_preview' not in state
        assert state['robotcell_setup']['signals'] == mapping['io_list']
        assert state['robotcell_setup']['can_verify'] is not uploaded
        assert workbench.file(ident, 'standard.aml').read_bytes() == original
        assert state['source_bundle'] and 'io_list.json' in state['files']
        name, content = workbench.download(ident, 'io_list.json')
        assert name == 'io_list.json' and json.loads(content) == mapping
        with zipfile.ZipFile(io.BytesIO(workbench.bundle(ident, 'source'))) as archive:
            assert archive.read('source/standard.aml') == original
            assert archive.read('source/dae/actual.dae') == b'<COLLADA/>'
            assert 'source/local-untracked.json' not in archive.namelist()
            assert json.loads(archive.read('aliases.json')) == {'dae/model reference.dae': 'dae/actual.dae'}
            inventory = json.loads(archive.read('source_package.json'))
            assert inventory['missing_references'] == (['dae/arm.dae'] if uploaded else [])
        snapshot = workbench.directory(ident)/'imported_scene'/'source'/'dae'/'actual.dae'
        snapshot.write_bytes(b'<DIFFOBJ/>')
        with pytest.raises(ValueError, match='装配源资源已变化'):
            workbench.bundle(ident, 'source')
        snapshot.write_bytes(b'<COLLADA/>')
        (workbench.directory(ident)/'standard.aml').unlink()
        assert 'standard.aml' in workbench.state(ident)['files']
        assert workbench.download(ident, 'standard.aml') == ('standard.aml', original)
        if uploaded:
            assert state['resource_preview_issue']['code'] == 'no_geometry'
            assert state['missing_resources']==[{'path':'dae/arm.dae','references':2}]
            assert not state['robotcell_setup']['joint_bindings']
        else:
            assert not state['missing_resources']
            reimported = finished(workbench, workbench.import_package({'source_task': ident})['id'])
            assert reimported['robotcell_input'] == 'embedded' and reimported['robotcell_setup']['can_verify']
    finally:
        release.set()
        workbench.close()

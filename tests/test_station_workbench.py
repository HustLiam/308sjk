"""Station Workbench stages and routing without invoking a PLC or a model API."""
import hashlib
import json
import time

import pytest

from src.agent.scene_agent.common import read_json, write_json
from src.agent.scene_agent import robotcell_aml, robotcell_station_workflow
from src.agent.scene_agent.web import SceneWebError, SceneWorkbench
from test_robotcell_authoring import articulated_model


def wait(workbench, task):
    deadline = time.monotonic()+5
    while time.monotonic() < deadline:
        state = workbench.state(task)
        if not state['busy']:
            return state
        time.sleep(.01)
    pytest.fail('Station operation did not finish')


def test_station_approval_is_bound_to_same_task_revision_and_frozen_proposal(tmp_path, monkeypatch):
    devices = [tmp_path/'Robot.dae', tmp_path/'Table.dae']
    for path in devices:
        path.write_text(path.stem, encoding='utf-8')
    layout = {'name':'工位甲', 'placements':[
        {'key':'device_01','position_m':[0,0,0],'rotation_deg':[0,0,0], 'parent_key':None,
         'source':'provided','evidence':'用户要求机器人在原点'},
        {'key':'device_02','position_m':[1,0,0],'rotation_deg':[0,0,0], 'parent_key':None,
         'source':'inferred','evidence':'参考设备上料方向'}]}
    calls = []

    def builder(folder, *, dae_paths, aml_path, mapping, request, layout=None, client,
                progress, preview, require_layout_approval, layout_approved):
        assert dae_paths == devices and aml_path is None and mapping is None
        assert require_layout_approval and request == '机器人在原点，工作台右侧一米。'
        calls.append(layout_approved)
        progress('已收集两个设备源证据')
        staged = folder/'package_input'/'model_input.aml'
        if not layout_approved:
            assert layout is None
            staged.parent.mkdir()
            staged.write_text('frozen-layout-input', encoding='utf-8')
            write_json(folder/'station_layout.json', proposed)
            write_json(folder/'station_sources.json', {'devices':['Robot','Table']})
            review={'status':'awaiting_layout_approval','summary':'两个设备的布局待确认','evidence':['原点','右侧']}
            write_json(folder/'station_review.json',review)
            return {'review':review,'report':None}
        assert layout == proposed and staged.read_text(encoding='utf-8') == 'frozen-layout-input'
        scene=folder/'imported_scene'
        (scene/'source').mkdir(parents=True)
        (scene/'source'/'standard.aml').write_text('assembled station', encoding='utf-8')
        (folder/'standard.aml').write_text('assembled station', encoding='utf-8')
        report={'assembly':{'compiled':True,'actual_geoms':2},'resources':[]}
        review={'status':'assembled','summary':'工位已装配','motion_request':'Robot 的 J1 转动 1 度。'}
        write_json(scene/'package_manifest.json',report)
        write_json(folder/'station_review.json',review)
        return {'review':review,'report':report}

    proposed = layout
    monkeypatch.setattr(robotcell_station_workflow, 'build_station_task', builder)
    workbench=SceneWorkbench(tmp_path/'workbench',author_factory=lambda *_:pytest.fail('Unexpected author'))
    try:
        payload={'dae_paths':[str(path) for path in devices],'request':'机器人在原点，工作台右侧一米。',
                 'require_layout_approval':True}
        with pytest.raises(SceneWebError, match='重复'):
            workbench.prepare_station({**payload,'dae_paths':[str(devices[0])]*2})
        started=workbench.prepare_station(payload)
        task=started['id'];state=wait(workbench,task);station=state['station_setup']
        assert not state['scene_ready'] and calls==[False]
        assert station['review']['status']=='awaiting_layout_approval' and station['layout']==layout
        assert workbench.file(task,'station_sources.json').is_file()
        with pytest.raises(SceneWebError, match='布局审查'):
            workbench._bound_robotcell(task,state['revision'])
        with pytest.raises(SceneWebError, match='没有等待复核'):
            workbench.recheck_station_motion({'task':task,'revision':state['revision'],'request':'执行运动'})
        approval={'task':task,'revision':state['revision'],'confirmed':True,'layout_sha256':station['layout_sha256']}
        with pytest.raises(SceneWebError, match='重新核对'):
            workbench.confirm_station_layout({**approval,'layout_sha256':'stale'})
        with pytest.raises(SceneWebError, match='版本'):
            workbench.confirm_station_layout({**approval,'revision':0})
        devices[0].unlink()
        assert workbench.confirm_station_layout(approval)['id']==task
        complete=wait(workbench,task)
        assert complete['scene_ready'] and complete['preview_revision']==1 and calls==[False,True]
        assert complete['station_setup']['approved_sha256']==station['layout_sha256']
        assert complete['station_setup']['review']['motion_request']=='Robot 的 J1 转动 1 度。'
        assert workbench.file(task,'standard.aml').is_file()
        with pytest.raises(SceneWebError, match='没有待确认'):
            workbench.confirm_station_layout({**approval,'revision':complete['revision']})
    finally:
        workbench.close()


def test_station_aml_mode_keeps_manual_io_and_clarification_in_task(tmp_path, monkeypatch):
    source=tmp_path/'existing.aml';source.write_text('<CAEXFile/>', encoding='utf-8')

    def builder(folder, **values):
        assert values['aml_path']==source and values['dae_paths'] is None
        assert values['mapping']=={'io_list':[{'name':'axis_position'}]}
        review={'status':'needs_clarification','questions':['请指出要验证的轴。']}
        write_json(folder/'station_review.json',review)
        return {'review':review,'report':None}

    monkeypatch.setattr(robotcell_station_workflow, 'build_station_task', builder)
    workbench=SceneWorkbench(tmp_path/'workbench',author_factory=lambda *_:pytest.fail('Unexpected author'))
    try:
        started=workbench.prepare_station({'aml_path':str(source),'request':'验证位置反馈。',
            'io':{'name':'manual.json','text':'{"io_list":[{"name":"axis_position"}]}'}})
        state=wait(workbench,started['id']);review=state['station_setup']['review']
        assert state['station_setup']['source_mode']=='aml' and review['questions']==['请指出要验证的轴。']
        assert not state['scene_ready'] and state['plc_acceptance']=='not_run'
    finally:
        workbench.close()


@pytest.mark.parametrize('motion_request',['让工作台 J1 转动 2 度。',None])
def test_station_optional_motion_runs_within_same_assembly_job(tmp_path,monkeypatch,motion_request):
    source=tmp_path/'station.aml';source.write_text('<CAEXFile/>',encoding='utf-8')
    points={'io_list':[{'role':'target','name':'target_position','component_id':'table'}]}
    monkeypatch.setattr(robotcell_aml,'read_position_io',lambda _path:points)
    monkeypatch.setenv('ROBOTCELL_OPCUA_WEB_URL','http://127.0.0.1:18080')
    monkeypatch.setenv('ROBOTCELL_OPCUA_RUNTIME_MANIFEST',str(tmp_path/'robotcell_opcua.conf'))
    seen=[]

    def builder(folder,**values):
        assert values['aml_path']==source and values['require_layout_approval'] is False
        scene=folder/'imported_scene';starter=scene/'source'/'standard.aml'
        starter.parent.mkdir(parents=True)
        starter.write_text('station model',encoding='utf-8')
        aml=folder/'standard.aml';aml.write_bytes(starter.read_bytes())
        xml=scene/'scene.xml';xml.write_text('<mujoco/>',encoding='utf-8')
        proof={'status':'bound','aml_sha256':hashlib.sha256(aml.read_bytes()).hexdigest(),
               'scene_sha256':hashlib.sha256(xml.read_bytes()).hexdigest()}
        write_json(scene/'robotcell_io_bindings.json',proof)
        report={'assembly':{'compiled':True,'actual_geoms':2},'resource_references':[],
                'robotcell_position_io':points}
        review={'status':'assembled','motion_request':motion_request}
        write_json(scene/'package_manifest.json',report)
        write_json(folder/'station_review.json',review)
        return {'review':review,'report':report}

    def mock_prepare(record,folder,scene,aml,request,config):
        assert record['station_task'] and record['busy']
        assert request==motion_request and aml==folder/'standard.aml'
        assert workbench.active==record['id']
        assert config['endpoint'].startswith('opc.tcp://')

        def mock_run():
            state=workbench.state(record['id'])
            assert state['busy'] and state['phase']=='moving_robotcell'
            seen.append(state['id'])

        return mock_run

    monkeypatch.setattr(robotcell_station_workflow, 'build_station_task', builder)
    workbench=SceneWorkbench(tmp_path/'workbench',author_factory=lambda *_:pytest.fail('Unexpected author'))
    monkeypatch.setattr(workbench,'_prepare_robotcell_motion',mock_prepare)
    try:
        started=workbench.prepare_station({'aml_path':str(source),'request':'新的工位需求',
                                           'require_layout_approval':False,'run_motion':True})
        state=wait(workbench,started['id'])
        assert state['scene_ready'] and state['phase']=='ready' and state['station_setup']['run_motion']
        if motion_request:
            assert seen==[started['id']] and state['station_setup']['motion_notice'] is None
        else:
            assert not seen and '明确的' in state['station_setup']['motion_notice']
    finally:
        workbench.close()


def test_station_motion_can_be_reviewed_again_without_reassembling(articulated_model, tmp_path, monkeypatch):
    second = articulated_model.with_name('second-arm.dae')
    second.write_bytes(articulated_model.read_bytes())
    layout = {'name': '双臂', 'placements': [
        {'key': f'device_0{index}', 'position_m': [float(index), 0, 0], 'rotation_deg': [0, 0, 0],
         'parent_key': None, 'source': 'provided', 'evidence': '仿真基座'}
        for index in (1, 2)
    ]}
    first = '让机械臂 1 的 J1 运动。'
    revised = '让机械臂 1 的 J1 增加 2 度。'

    class Author:
        def __init__(self):
            self.client = self

        def chat_completions(self, payload):
            facts = json.loads(payload['messages'][-1]['content'])
            if facts['request'] == first:
                answer = {'status': 'needs_clarification', 'summary': '缺少角度',
                          'questions': ['请补充 J1 的目标角度。'], 'motion_request': ''}
            else:
                assert facts['request'] == revised
                arm = next(device for device in facts['components'] if device['ordinal'] == 1)
                normalized = arm['name'] + ' J1 增加 2 度。'
                answer = {'status': 'ready', 'summary': '已补充角度', 'questions': [], 'motion_request': normalized}
            return {'choices': [{'message': {'content': json.dumps(answer)}}]}

    workbench = SceneWorkbench(tmp_path/'review-bench', author_factory=lambda _: Author())
    motions = []
    monkeypatch.setattr(workbench, '_run_station_motion', lambda task, request: motions.append((task, request)))
    try:
        started = workbench.prepare_station({'dae_paths': [str(articulated_model), str(second)],
                                             'layout': layout, 'request': first, 'run_motion': True})
        task = started['id']
        before = wait(workbench, task)
        assert before['scene_ready'] and before['station_setup']['can_recheck_motion']
        assert not before['robotcell_setup']['can_verify'] and not motions
        assert any('工艺待澄清' in row['message'] for row in before['logs'])
        folder = workbench.directory(task)
        evidence_path = folder/'station_evidence.json'
        evidence = read_json(evidence_path)
        for key in ('tooling_inventory', 'tool_installation_source'):
            evidence.pop(key)
        write_json(evidence_path, evidence)
        paths = [folder/'standard.aml', folder/'imported_scene'/'scene.xml']
        assets = [path.read_bytes() for path in paths]
        with pytest.raises(SceneWebError, match='版本'):
            workbench.recheck_station_motion({'task': task, 'revision': -1, 'request': revised})
        workbench.recheck_station_motion({'task': task, 'revision': before['revision'], 'request': revised})
        after = wait(workbench, task)
        assert after['request'] == revised and after['robotcell_setup']['can_verify']
        assert not after['station_setup']['can_recheck_motion']
        assert after['station_setup']['review']['status'] == 'assembled'
        assert motions == [(task, after['station_setup']['review']['motion_request'])]
        assert [path.read_bytes() for path in paths] == assets
    finally:
        workbench.close()

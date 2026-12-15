"""Design attachments retain their bytes and role without starting a scene job."""

import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import threading

import pytest
import requests

from src.agent import web
from src.agent.scene_agent import design_intake as intake


def uploaded(name, content, category, role):
    return {'name': name, 'size': len(content), 'category': category, 'role': role}


def test_motion_import_filters_cad_and_keeps_general_step_preview_separate():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is required for design intake UI checks')
    script = r"""
    const assert=require('node:assert/strict'), vm=require('node:vm'), fs=require('node:fs');
    const element=()=>({
      children:[], setAttribute(){}, before(){}, focus(){},
      append(...items){this.children.push(...items);},
      replaceChildren(){this.children=[];},
      add(item){this.children.push(item);this.value??=item.value;}
    });
    const env={document:{createElement:element},Option:class {
      constructor(text,value){this.text=text;this.value=value;}
    }};
    vm.runInNewContext(fs.readFileSync('src/agent/web_ui/design_intake.js','utf8'),env);
    const geometry={},kinematics={},fields={};
    const groups=[geometry,kinematics].map((input,i)=>({
      dataset:{designRole:i?'kinematics':'geometry'},
      querySelector:element,querySelectorAll:()=>[input]
    }));
    const form={querySelectorAll:()=>groups,querySelector:()=>null};
    const dialog={id:'ds-motion-intake',addEventListener(){},
      querySelector:key=>key.endsWith('-form')?form:fields[key]??=element()};
    const targets=[];
    const intake=new env.DesignIntake(dialog,assert.fail,source=>targets.push(source));
    const select=(input,...names)=>{
      input.files=names.map(name=>({webkitRelativePath:name,name:name.split('/').at(-1),size:20}));
      input.onchange();
    };
    select(geometry,'arm.step','arm.STP','mesh.stl');
    assert.equal(intake.field('submit').disabled,true);
    assert.match(intake.field('error').textContent,/已略过 3/);
    select(kinematics,'old.json');
    select(kinematics,'joints.json');
    assert.equal(intake.field('submit').disabled,true);
    select(geometry,'cell/index.json','cell/dae_lib/A.DAE','cell/main.dae','cell/part.step');
    assert.equal(intake.field('submit').disabled,false);
    const {entries,request}=intake.selection();
    assert.equal(request,'');
    assert.deepEqual(Array.from(entries,e=>e.name),['cell/index.json','cell/dae_lib/A.DAE','cell/main.dae','joints.json']);
    const items=Array.from(entries,(e,index)=>({...e,index,state:'saved'}));
    const step={name:'line.step',index:4};
    intake.renderBatch({status:'saved',items,handoff:{dae:items.slice(1,3),references:[items[0],items[3]],step:[step]}});
    const [sources,use]=intake.field('handoff').children;
    assert.deepEqual(sources.children.map(o=>o.text),items.slice(0,3).map(i=>i.name));
    sources.value='2';use.onclick();
    assert.equal(targets[0].type,'motion');
    assert.equal(targets[0].items[0].name,'cell/main.dae');
    const host=element();
    intake.motionOnly=false;
    intake.renderHandoff({items:[step],handoff:{step:[step]}},host);
    assert.equal(host.children[0].children.length,1);
    host.children[1].onclick();
    assert.equal(targets[1].type,'step');
    """
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            text=True, encoding='utf-8', capture_output=True)
    assert result.returncode == 0, result.stderr


def test_design_intake_keeps_relative_resources_roles_and_originals(tmp_path):
    originals = tmp_path/'original'
    originals.mkdir()
    aml = originals/'device.aml'
    aml.write_bytes(b'<CAEXFile/>')
    xsd = b'original schema'
    dae = b'original model'
    joints = {'joints': [{'name':'J1','parent':'part_001','child':'part_002','followers':[],
                          'origin_mm':[0,0,0],'axis':[0,0,1],'lower_deg':-90,'upper_deg':90,
                          'reference_deg':0,'initial_deg':0}]}
    io_list = {'io_list': [{'name':'target','type':'INT','dir':'output','address':'%QW0','role':'target'}]}
    entries = [
        ('selected/CAEX.xsd', xsd, 'reference', 'geometry'),
        ('selected/models/robot.dae', dae, 'geometry', 'geometry'),
        ('selected/mesh.stl', b'opaque mesh archive', 'geometry', 'geometry'),
        ('joints.json', json.dumps(joints).encode(), 'mechanical', 'kinematics'),
        ('io.json', json.dumps(io_list).encode(), 'electrical', 'io'),
        ('layout.pdf', b'opaque layout archive', 'mechanical', 'layout'),
        ('acceptance.txt', b'attached conditions', 'reference', 'acceptance'),
        ('process.md', '设备动作说明'.encode(), 'process', 'process'),
        ('duplicate.json', b'{"io_list": [], "io_list": []}', 'electrical', 'io'),
    ]
    root = tmp_path/'workbench'
    state = intake.inspect(root, {'request':'说明保持原样\n', 'items':[
        {'category':'aml', 'role':'geometry', 'path':str(aml)}, *(uploaded(*row) for row in entries)]})
    ident = state['id']
    assert state['status'] == 'awaiting_uploads' and not any(state['handoff'].values())
    assert state['items'][0]['state'] == 'saved' and state['items'][1]['state'] == 'pending'
    for index, (_, content, _, _) in enumerate(entries, 1):
        state = intake.upload(root, ident, index, len(content), io.BytesIO(content))
        item = state['items'][index]
        assert item['sha256'] == hashlib.sha256(content).hexdigest()
        assert Path(item['path']).read_bytes() == content

    assert state == intake.state(root, ident)
    assert state['status'] == 'saved' and state['request'] == '说明保持原样\n'
    handoff = state['handoff']
    assert Path(handoff['aml'][0]['path']) == aml
    assert Path(handoff['aml'][0]['archive_path']).read_bytes() == aml.read_bytes()
    assert Path(handoff['dae'][0]['path']).parents[1] == Path(handoff['resources'][0]['path']).parent
    assert handoff['joints'][0]['data'] == joints and handoff['io'][0]['data'] == io_list
    assert handoff['process'][0]['data'] == '设备动作说明'
    assert [item['name'] for item in handoff['references']] == [
        'selected/mesh.stl', 'layout.pdf', 'acceptance.txt', 'duplicate.json']
    assert [state['items'][index]['role'] for index in (4, 6, 7)] == ['kinematics', 'layout', 'acceptance']
    assert not (root/'tasks').exists()


@pytest.mark.parametrize('name', ['../untouched.step','folder/../escape.aml','/a.dae',
                                 'D:/file.dae','a\\file.dae','sub/NUL.txt','sub/file. '])
def test_design_intake_rejects_unconfined_upload_names(tmp_path, name):
    with pytest.raises(intake.IntakeError):
        intake.inspect(tmp_path, {'items':[uploaded(name, b'file', 'geometry', 'geometry')]})
    assert not (tmp_path/'design_intake').exists()


def test_design_intake_tracks_interrupted_upload_and_retry(tmp_path):
    content = b'<CAEXFile/>'
    payload = {'items':[uploaded('reference.aml',content,'aml','geometry')]}
    state = intake.inspect(tmp_path, payload)
    ident = state['id']
    with pytest.raises(intake.IntakeError, match='未完成'):
        intake.upload(tmp_path, ident, 0, len(content), io.BytesIO(content[:-1]))
    assert intake.state(tmp_path, ident) == state
    saved = intake.upload(tmp_path, ident, 0, len(content), io.BytesIO(content))
    assert saved == intake.upload(tmp_path, ident, 0, len(content), io.BytesIO(content))
    with pytest.raises(intake.IntakeError, match='已变化'):
        intake.upload(tmp_path, ident, 0, len(content), io.BytesIO(b'x'*len(content)))
    assert intake.state(tmp_path, ident) == saved

    with pytest.raises(intake.IntakeError,match='重复或冲突'):
        intake.inspect(tmp_path, {'items':[payload['items'][0], uploaded('REFERENCE.AML/escape.dae',
                       content, 'geometry','geometry')]})


def test_design_intake_publishes_mixed_batch_without_renaming_directory(tmp_path, monkeypatch):
    original = tmp_path/'station.aml'
    original.write_bytes(b'<CAEXFile/>')
    root = tmp_path/'workbench'
    save = intake._saved

    def deny_rename(path, target):
        raise PermissionError(5, 'emulate Windows directory rename failure', str(path))

    def check_unpublished(item, path, sha256):
        if item['source'] == 'path':
            batch = path.parents[2]
            assert intake.IDENT.fullmatch(batch.name)
            with pytest.raises(intake.IntakeError) as error:
                intake.state(root, batch.name)
            assert error.value.status == 404
        save(item, path, sha256)

    monkeypatch.setattr(Path, 'rename', deny_rename)
    monkeypatch.setattr(intake, '_saved', check_unpublished)
    mapping = b'{"io_list": []}'
    state = intake.inspect(root, {'items':[
        {'path': str(original), 'category': 'aml', 'role': 'geometry'},
        uploaded('device.io.json', mapping, 'electrical', 'io'),
    ]})
    assert state['status'] == 'awaiting_uploads' and state == intake.state(root, state['id'])
    state = intake.upload(root, state['id'], 1, len(mapping), io.BytesIO(mapping))
    assert state['status'] == 'saved' and Path(state['items'][0]['path']).read_bytes() == original.read_bytes()


def test_design_intake_cleans_up_unpublished_batch_if_snapshot_fails(tmp_path, monkeypatch):
    original = tmp_path/'station.aml'
    content = b'<CAEXFile/>'
    original.write_bytes(content)
    root = tmp_path/'workbench'
    saved = intake.inspect(root, {'items':[], 'request':'已有工艺要求'})

    def interrupted_copy(stream, path, length):
        path.write_bytes(stream.read(1))
        raise PermissionError(5, 'cannot read source', str(original))

    monkeypatch.setattr(intake, '_copy', interrupted_copy)
    with pytest.raises(PermissionError, match='cannot read source'):
        intake.inspect(root, {'items':[{'path': str(original), 'category':'aml'}]})
    assert original.read_bytes() == content and intake.state(root, saved['id']) == saved
    assert [path.name for path in (root/'design_intake').iterdir()] == [saved['id']]


def test_design_intake_accepts_full_project_scale_and_distinguishes_unavailable_step(tmp_path, monkeypatch):
    items = [uploaded(f'pack/file{i:03}.dae', b'file', 'geometry', 'geometry') for i in range(417)]
    assert len(intake.inspect(tmp_path,{'items':items})['items']) == 417
    monkeypatch.setattr(intake,'STEP_LIMIT',3)
    content = b'opaque STEP'
    row = uploaded('source.STEP',content,'geometry','geometry')
    ident = intake.inspect(tmp_path,{'items':[row]})['id']
    result = intake.upload(tmp_path,ident,0,len(content),io.BytesIO(content))
    assert result['status'] == 'saved' and not result['handoff']['step']
    assert '现有工作区入口' in result['items'][0]['note']


def test_design_intake_workbench_http_routes_require_csrf_and_accept_raw_bytes(tmp_path):
    app = web.SVGWorkbench(tmp_path/'app')
    server = web.make_server(app,0)
    thread = threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    client = requests.Session()
    client.trust_env = False
    url = f'http://127.0.0.1:{server.server_port}/api/device-scene/'
    content = b'opaque document'
    request = {'items':[uploaded('reference.pdf',content,'reference','acceptance')]}
    try:
        token = client.get(url.replace('/api/device-scene/','/api/config')).json()['token']
        headers = {'X-Agent-Token':token}
        assert client.post(url+'design-intake',json=request).status_code == 403
        response = client.post(url+'design-intake',json=request,headers=headers)
        response.raise_for_status()
        batch = response.json()
        query = {'batch':batch['id'],'index':0}
        assert client.post(url+'design-intake-file',params=query,data=content,
                           headers={'Content-Type':'application/octet-stream'}).status_code == 403
        assert client.post(url+'design-intake-file',params=query,data=content,headers=headers).status_code == 415
        response = client.post(url+'design-intake-file',params=query,data=content,
                               headers={**headers,'Content-Type':'application/octet-stream'})
        response.raise_for_status()
        assert response.json()['status'] == 'saved'
        assert client.get(url+'design-intake',params={'batch':batch['id']}).json() == response.json()
        assert not app.device_scenes().listing()['tasks']
    finally:
        client.close()
        server.shutdown()
        server.server_close()
        thread.join(2)
        app.close()

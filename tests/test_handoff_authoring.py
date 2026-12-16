"""Exercise motion authoring without a browser or a live service."""
from pathlib import Path
import shutil
import subprocess

import pytest


def _run_authoring(body):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is required for DAE workbench checks')
    script = r"""
    const assert=require('node:assert/strict'), vm=require('node:vm'), fs=require('node:fs');
    const source=fs.readFileSync('src/agent/web_ui/handoff_authoring.js','utf8');
    const elements={}, listeners={}, requests=[], messages=[];
    const get=id=>elements[id]??={after(){},prepend(){},focus(){},setAttribute(){},
      replaceChildren(...items){this.children=items;},append(item){this.children.push(item);},children:[]};
    const dialog={querySelector:get,classList:{toggle(){},remove(){}},open:true,
                  close(){this.open=false;this.onclose();}};
    let now=0, tick, poll, recent;
    const env={
      document:{createElement:()=>({dataset:{},contentWindow:{postMessage:m=>messages.push(m.type)}})},
      window:{addEventListener:(name,fn)=>listeners[name]=fn},Option:class {},URL,URLSearchParams,
      location:new URL('http://localhost/?view=scenes'),history:{replaceState:(_,__,url)=>env.location=url},
      localStorage:{getItem:()=>recent,setItem:(_,value)=>recent=value},
      performance:{now:()=>now},setInterval:fn=>tick=fn,clearInterval:()=>tick=null,
      setTimeout:fn=>poll=fn,clearTimeout:()=>poll=null
    };
    vm.runInNewContext(source,env);
    const busy={id:'rail1',phase:'busy',message:'核对导轨',elapsed_seconds:62,inputs:{example:'rail'}};
    let reply=()=>busy;
    const panel=new env.DaeAuthoring(dialog,(path,data)=>{requests.push({path,data}); return reply();});
    const $=panel.$;
    (async()=>{
    """ + body + """
    })().catch(error=>{console.error(error); process.exitCode=1;});
    """
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            text=True, encoding='utf-8', capture_output=True)
    assert result.returncode == 0, result.stderr


def test_motion_progress_survives_slow_polls_and_stops_on_failure_or_close():
    _run_authoring(r"""
      await panel.submit('start',{example:'rail'});
      assert.equal(panel.$('alert').textContent,'');
      assert.match(panel.elapsed.textContent,/1 分 2 秒.*继续上次任务/);
      const first=tick;
      let finish;
      reply=()=>new Promise(resolve=>finish=resolve);
      poll();
      now=4200; tick();
      assert.equal(panel.$('status').textContent,'核对导轨');
      assert.match(panel.elapsed.textContent,/1 分 6 秒/);
      finish({...busy,message:'验证电缆',elapsed_seconds:66});
      await new Promise(setImmediate);
      assert.equal(panel.$('status').textContent,'验证电缆');
      assert.equal(tick,first);
      reply=()=>({...busy,phase:'failed',message:'预览失败',versions:[]});
      poll();
      await new Promise(setImmediate);
      assert.equal(panel.$('status').textContent,'预览失败');
      assert.equal(tick,null);
      assert.equal(panel.elapsed.hidden,true);
      reply=()=>({...busy,elapsed_seconds:0});
      await panel.submit('start',{example:'rail'});
      assert.match(panel.elapsed.textContent,/用时 0 秒/);
      dialog.onclose();
      assert.equal(tick,null);
      assert.equal(poll,null);
      assert.equal(panel.elapsed.hidden,true);
    """)


def test_motion_start_requires_static_dae_and_defaults_to_assisted_with_local_opt_out():
    _run_authoring(r"""
      panel.open();
      assert.equal($('agent').checked,true);
      const send=()=>$('form').onsubmit({preventDefault(){}});
      for (const path of ['D:/test.STEP','arm.stp','cad.stl','index-copy.json','motion.aml']) {
        $('path').value=path;
        send();
        assert.match($('alert').textContent,/静态 DAE/);
      }
      $('path').value='D:/input.DAE';
      $('joints').value='D:/other.step';
      send();
      assert.match($('alert').textContent,/JSON/);
      assert.equal(requests.length,0);
      $('joints').value='';
      send();
      await new Promise(setImmediate);
      assert.equal(requests[0].data.path,'D:/input.DAE');
      assert.equal(requests[0].data.use_agent,true);
      assert.equal(requests[0].data.request,'');
      panel.open();
      $('request').value='  机械臂底座固定  ';
      $('linkage').onclick();
      await new Promise(setImmediate);
      assert.equal(requests[1].data.example,'linkage');
      assert.equal(requests[1].data.request,'机械臂底座固定');
      assert.equal(requests[1].data.use_agent,true);
      $('agent').checked=false;
      $('reset').onclick();
      assert.equal($('agent').checked,true);
      $('agent').checked=false;
      $('request').value='主轴绕 Z 旋转';
      panel.open({path:'D:\\A\\index.json'});
      send();
      await new Promise(setImmediate);
      assert.equal(requests[2].data.path,'D:\\A\\index.json');
      assert.equal(requests[2].data.request,'主轴绕 Z 旋转');
      assert.equal(requests[2].data.use_agent,false);
      panel.open();
      assert.equal($('agent').checked,true);
      assert.equal(requests.length,3);
    """)


def test_supply_cancel_keeps_the_mounted_preview_until_a_new_task_succeeds():
    _run_authoring(r"""
      const original={id:'arm1',phase:'pending',inputs:{example:'arm',joint_path:'old.json'},revision:2,
                      versions:[1,2].map(revision=>({revision,preview:true,downloads:[]}))};
      reply=()=>original;
      await panel.submit('state?id=arm1');
      const frame=panel.frame, url=env.location.href;
      const supply=()=>listeners.message({origin:env.location.origin,source:frame.contentWindow,
                                          data:{type:'dae-supply'}});
      panel.showEdit(true);
      $('feedback').value='保留手写意见';
      $('agent').checked=true;
      dialog.scrollTop=87;
      let prevented=false;
      for(const cancel of [()=>$('cancel').onclick(),()=>$('close').onclick(),
                           ()=>dialog.oncancel({preventDefault(){prevented=true;}})]) {
        supply();
        assert.equal($('path').value,'');
        assert.equal($('path').readOnly,false);
        assert.equal($('joints').value,'');
        assert.match($('guidance').textContent,/静态 DAE/);
        assert.equal($('cancel').hidden,false);
        assert.equal($('stage').hidden,true);
        assert.equal($('stage').children[0],frame);
        assert.equal(env.location.href,url);
        $('agent').checked=false;
        dialog.scrollTop=0;
        cancel();
        assert.equal(dialog.open,true);
        assert.equal(panel.state,original);
        assert.equal(panel.version,original.versions[1]);
        assert.equal(panel.frame,frame);
        assert.equal($('stage').children[0],frame);
        assert.equal($('stage').hidden,false);
        assert.equal($('edit').hidden,false);
        assert.equal($('feedback').value,'保留手写意见');
        assert.equal($('agent').checked,true);
        assert.equal(dialog.scrollTop,87);
        assert.equal(env.location.href,url);
      }
      assert.ok(prevented);
      assert.deepEqual(messages,Array(3).fill('dae-supply-return'));
      assert.equal(requests.length,1);

      supply();
      let finish;
      env.DesignIntake={uploadJoints:()=>new Promise(resolve=>finish=resolve)};
      $('joints-upload').files=[{}];
      const upload=$('joints-upload').onchange();
      assert.ok(!$('cancel').disabled);
      $('cancel').onclick();
      supply();
      $('joints').value='new.json';
      finish('obsolete.json');
      await upload;
      assert.equal($('joints').value,'new.json');
      panel.open({path:'D:/A/index.json'});
      assert.equal($('cancel').hidden,false);
      reply=()=>({...busy,id:'arm2',inputs:{path:'D:/A/index.json',joint_path:'new.json'}});
      $('form').onsubmit({preventDefault(){}});
      await new Promise(setImmediate);
      assert.equal(requests[1].path,'/api/device-scene/dae-start');
      assert.equal(requests[1].data.example,'');
      assert.equal(requests[1].data.path,'D:/A/index.json');
      assert.equal(requests[1].data.joint_path,'new.json');
      assert.equal($('stage').children[0],frame);
      reply=()=>({...original,id:'arm2',revision:1,versions:original.versions.slice(0,1)});
      poll();
      await new Promise(setImmediate);
      assert.equal(env.location.searchParams.get('motion_dae'),'arm2');
      assert.notEqual(panel.frame,frame);
      assert.equal($('stage').children[0],panel.frame);
      assert.match(panel.frame.src,/id=arm2&revision=1/);
      assert.equal($('cancel').hidden,true);
      $('close').onclick();
      assert.equal(dialog.open,false);
    """)

"""Exercise the real motion player with a clock and a recording renderer."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_station_playlist_preserves_device_sequences_and_view_mode():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is required for motion player checks')
    script = r"""
    const assert=require('node:assert/strict'), vm=require('node:vm'), fs=require('node:fs');
    const source=fs.readFileSync('src/agent/scene_agent/handoff_player.js','utf8');
    function element() {
      return {children:[],dataset:{},classList:{toggle(){},add(){}},
        replaceChildren(...items){this.children=items;},append(item){this.children.push(item);},
        setAttribute(k,v){this[k]=v;},prepend(){},addEventListener(){},querySelectorAll(){return [];}};
    }
    function load(counts,exercise=false,focus=null) {
      const devices=Object.keys(counts).map(role=>({role,id:role,name:role}));
      const axes=devices.flatMap(({role})=>Array.from({length:counts[role]},(_,i)=>({
        role,device:role,label:'J'+(i+1),kind:'revolute',unit:'deg',delta:10,active:[1],moving:[1]})));
      const payload={devices,questions:[],alternatives:[],preview:{totalVariants:1,meshes:[{body:1}],
        variants:[{passed:true,axes,choices:[]}]}};
      if(exercise) {
        payload.focus=focus;
        payload.alternatives=[{index:0,device:'rail',labels:['电缆随滑台移动','电缆留在底座']}];
        payload.preview.totalVariants=2;
        payload.preview.variants[0].choices=[1];
        payload.preview.variants.push({passed:false,axes,choices:[2],error:'Kabel'});
      }
      let redraw;
      const ui={}, get=id=>ui[id]??=element(), camera=[];
      get('payload').textContent=JSON.stringify(payload);
      get('speed').value=1;
      const document={body:element(),createElement:element,getElementById:get,addEventListener(){}};
      vm.runInNewContext(source,{document,requestAnimationFrame:fn=>redraw=fn,
        makeViewer:()=>({draw(){},focus(meshes,axes,full){camera.push(full?'all':axes[0].device);}})});
      const frame=()=>redraw(0);
      const seek=value=>{ui.seek.value=value; ui.seek.oninput(); frame();};
      frame();
      return {ui,camera,frame,seek};
    }
    const {ui,camera,frame,seek}=load({robot:6,controller:1,gripper:7,clamp:2,rail:1,resource:0});
    assert.equal(ui.time.textContent,'0:00 / 0:24');
    assert.equal(ui.groups.children.length,6); // five devices with checks and the station tour
    const tab=name=>ui.groups.children.find(b=>b.textContent.startsWith(name));
    tab('全工位连播').onclick(); frame();
    assert.equal(ui.time.textContent,'0:00 / 1:08');
    assert.equal(ui.label.textContent,'底座回转');
    assert.equal(ui.clips.hidden,true);
    const initial=camera.length;
    seek(320); // J6
    assert.equal(camera.length,initial);
    assert.equal(ui.label.textContent,'末端旋转');
    seek(430);
    assert.equal(camera.at(-1),'gripper');
    assert.equal(tab('夹爪')['aria-current'],'true');
    ui.wide.onclick(); frame(); seek(990);
    assert.equal(camera.at(-1),'all');
    assert.equal(tab('导轨')['aria-current'],'true');
    ui.wide.onclick(); frame();
    assert.equal(camera.at(-1),'rail');
    tab('夹爪').onclick(); frame();
    assert.equal(ui.time.textContent,'0:00 / 0:28');
    ui.clips.children[3].onclick(); frame();
    assert.equal(ui.time.textContent,'0:00 / 0:04');
    assert.equal(ui.axis.textContent,'J3');
    tab('机械臂').onclick(); frame();
    assert.equal(ui.time.textContent,'0:00 / 0:24');
    assert.equal(ui.clips.hidden,false);
    const arm=load({robot:6});
    assert.equal(arm.ui.groups.hidden,true);
    assert.equal(arm.ui.time.textContent,'0:00 / 0:24');
    const rail=load({robot:6,rail:1},true);
    assert.equal(rail.camera.at(-1),'rail');
    assert.equal(rail.ui.variants.hidden,false);
    assert.equal(rail.ui.variants.children[2].textContent,'电缆留在底座');
    rail.ui.variants.children[2].onclick(); rail.frame();
    assert.match(rail.ui.problem.textContent,/电缆没有跟随/);
    assert.equal(rail.ui.approve.disabled,true);
    rail.ui.variants.children[1].onclick(); rail.frame();
    assert.equal(rail.ui.problem.hidden,true);
    rail.ui.groups.children[0].onclick(); rail.frame();
    assert.equal(rail.ui.time.textContent,'0:00 / 0:24');
    assert.equal(load({robot:6,rail:1},true,{device:'robot'}).camera.at(-1),'robot');
    """
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            text=True, encoding='utf-8', capture_output=True)
    assert result.returncode == 0, result.stderr

"""Drive the joint editor and the original playlist against one recording viewer."""
from pathlib import Path
import shutil
import subprocess

import pytest


def _exercise(scenario):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is required for motion player checks')
    script = r"""
    const fs=require('node:fs'), vm=require('node:vm'), assert=require('node:assert/strict');
    const read=name=>fs.readFileSync('src/agent/scene_agent/handoff_'+name,'utf8');
    const script=read('player.js')+'\n'+read('parameters.js');
    const template=read('review_page.html');
    function element(id) {
      return {id,children:[],dataset:{},value:'',classList:{add(){},remove(){},toggle(){}},
        get valueAsNumber(){return this.value===''?NaN:Number(this.value);},
        setAttribute(k,v){this[k]=v;},replaceChildren(...items){this.children=items;},
        append(item){this.children.push(item);},querySelectorAll(){return [];},
        addEventListener(){},focus(){},scrollIntoView(){},prepend(){}};
    }
    const axis=(joint,q,delta)=>({device:'arm',role:'robot',joint,label:joint,q,delta,
      active:[1],moving:[1,2],kind:'revolute',unit:'deg',
      parameters:{limits:[-15,15],editable:true,source:'仿真提案',confidence:'待确认'}});
    function open(axes,mode='active') {
      const ui={}, messages=[], draws=[], keys=[];
      const get=id=>{
        assert.ok(template.includes('id="'+id+'"'), 'missing control '+id);
        return ui[id]??=element(id);
      };
      const payload={devices:[{id:'arm',name:'机械臂',role:'robot'}],proposal_digest:'proposal-1',
        questions:[],alternatives:[],preview:{totalVariants:1,meshes:[{body:1},{body:2}],
          variants:[{passed:true,axes,choices:[1]}]}};
      get('payload').textContent=JSON.stringify(payload);
      get('speed').value=1;
      get('assignment').hidden=true;
      const document={body:element(),createElement:element,getElementById:get,
        addEventListener(name,f){if(name==='keydown') keys.push(f);}};
      document.body.dataset.workbench=mode;
      const location={origin:'http://localhost'};
      const parent={postMessage(message,origin){
        assert.equal(origin,location.origin);
        messages.push(JSON.parse(JSON.stringify(message)));
      }};
      let redraw;
      vm.runInNewContext(script,{document,location,parent,window:{parent,addEventListener(){}},
        Option:class {constructor(text,value){this.text=text;this.value=value;}},
        requestAnimationFrame:fn=>redraw=fn,
        makeViewer:()=>({focus(){},draw(a,d){draws.push([a.joint,d]);}})});
      const frame=(time=0)=>{
        const fn=redraw; redraw=null;
        if(fn) fn(time);
        assert.notEqual(ui.health.textContent,'预览不可用',ui.loading.textContent);
        return draws.at(-1);
      };
      const input=(field,value)=>{field.value=String(value); field.oninput(); return frame();};
      const select=index=>{ui.parameterAxis.value=String(index);ui.parameterAxis.onchange();frame();};
      const escape=()=>keys.forEach(fn=>fn({key:'Escape',preventDefault(){}}));
      frame();
      assert.equal(ui.jointParameters.hidden,false);
      return {ui,frame,input,select,messages,escape};
    }
    """ + scenario
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            text=True, encoding='utf-8', capture_output=True)
    assert result.returncode == 0, result.stderr


def test_scrub_relative_to_imported_pose_and_cancel_to_the_same_paused_frame():
    _exercise(r"""
    const {ui,input,frame,messages,escape}=open([axis('J1',0,4),axis('J2',5,8)]);
    ui.clips.children[2].onclick(); frame();
    const original=input(ui.seek,500);
    assert.deepEqual(original,['J2',8]);
    ui.jointParameters.onclick(); frame();
    assert.equal(ui.parameterAxis.value,'1');
    assert.match(ui.paramSource.textContent,/仿真提案/);
    assert.equal(ui.paramEvidence.textContent,'待确认');
    assert.equal(ui.paramSave.disabled,true);
    assert.deepEqual(input(ui.paramSeek,-2),['J2',-7]);
    assert.equal(ui.paramSave.disabled,true);
    assert.deepEqual(input(ui.paramInit,4),['J2',0]);
    assert.deepEqual(input(ui.paramSeek,4),['J2',0]);
    ui.paramPlay.onclick(); frame(100);
    assert.deepEqual(frame(1700),['J2',8]);
    assert.deepEqual(frame(3300),['J2',0]);
    ui.paramCancel.onclick();
    assert.deepEqual(frame(),original);
    assert.equal(ui.parameterPanel.hidden,true);
    assert.equal(ui.seek.value,500);
    assert.equal(ui.play.title,'播放');
    ui.jointParameters.onclick(); frame();
    assert.equal(ui.paramInit.valueAsNumber,5);
    escape();
    assert.deepEqual(frame(),original);
    assert.equal(ui.parameterPanel.hidden,true);
    assert.equal(messages.length,0);
    """)


def test_readings_follow_selected_joint_and_unsaved_trial_without_changing_the_source():
    _exercise(r"""
    const {ui,input,frame}=open([axis('J1',0,4),axis('J2',5,10)]);
    const main=()=>[ui.initialReading,ui.change,ui.currentReading].map(n=>n.textContent);
    const trial=()=>[ui.paramInitial,ui.paramChange,ui.paramPosition].map(n=>n.textContent);
    assert.deepEqual(main(),['0.0°','+0.0°','0.0°']);
    ui.clips.children[2].onclick(); frame();
    input(ui.seek,500);
    assert.deepEqual(main(),['5.0°','+10.0°','15.0°']);
    ui.jointParameters.onclick(); frame();
    assert.deepEqual(trial(),['5.0°','+0.0°','5.0°']);
    input(ui.paramInit,-2);
    assert.deepEqual(trial(),['-2.0°','+0.0°','-2.0°']);
    input(ui.paramSeek,-5);
    assert.deepEqual(trial(),['-2.0°','-3.0°','-5.0°']);
    ui.paramPlay.onclick(); frame(100); frame(1700);
    assert.deepEqual(trial(),['-2.0°','+10.0°','8.0°']);
    frame(3300);
    assert.deepEqual(trial(),['-2.0°','+0.0°','-2.0°']);
    ui.paramCancel.onclick(); frame();
    assert.deepEqual(main(),['5.0°','+10.0°','15.0°']);
    input(ui.seek,1000);
    assert.deepEqual(main(),['5.0°','+0.0°','5.0°']);
    """)


def test_slide_readings_use_mm_and_keep_the_imported_reference_precision():
    _exercise(r"""
    const slide={...axis('S1',-1725.3520000000005,100),kind:'prismatic',unit:'mm',
      parameters:{limits:[-2555,445],editable:true,source:'DAE',confidence:'同源参考'}};
    const {ui,input,frame}=open([slide]);
    input(ui.seek,500);
    assert.equal(ui.initialReading.textContent,'-1725.352 mm');
    assert.equal(ui.change.textContent,'+100.000 mm');
    assert.equal(ui.currentReading.textContent,'-1625.352 mm');
    ui.jointParameters.onclick(); frame();
    input(ui.paramSeek,-1800);
    assert.equal(ui.paramChange.textContent,'-74.648 mm');
    assert.equal(ui.paramPosition.textContent,'-1800.000 mm');
    """)


def test_edit_selected_axis_reject_invalid_drafts_and_save_structured_values():
    _exercise(r"""
    const {ui,input,frame,select,messages}=open([axis('J1',0,4),axis('J2',5,8)]);
    ui.jointParameters.onclick(); frame();
    select(1);
    for(const [field,value] of [[ui.paramMin,15],[ui.paramInit,-16],[ui.paramDelta,11],
                                [ui.paramDelta,0],[ui.paramInit,'']]) {
      input(field,value);
      assert.equal(field['aria-invalid'],'true');
      assert.ok(!ui.paramError.hidden && ui.paramError.textContent);
      assert.ok(ui.paramSave.disabled);
      ui.paramSave.onclick();
      assert.equal(messages.length,0);
      ui.paramReset.onclick(); frame();
      assert.equal(ui.paramError.hidden,true);
    }
    input(ui.paramMin,-30);
    input(ui.paramMax,30);
    input(ui.paramInit,7.5);
    assert.deepEqual(input(ui.paramDelta,-10),['J2',-10]);
    assert.equal(ui.paramSave.disabled,false);
    ui.paramSave.onclick();
    assert.equal(messages.length,1);
    const [msg]=messages;
    assert.equal(msg.type,'dae-revise');
    assert.equal(msg.device,'arm');
    assert.equal(msg.joint,'J2');
    assert.equal(msg.proposal_digest,'proposal-1');
    assert.deepEqual(msg.choices,[1]);
    assert.deepEqual(msg.edit,{kind:'parameters',device:'arm',joint:'J2',
      limits:[-30,30],q_init:7.5,delta:-10});
    """)


def test_bound_linear_joint_only_sends_test_increment_and_history_is_read_only():
    _exercise(r"""
    const slide={...axis('S1',-500,100),kind:'prismatic',unit:'mm',
      parameters:{limits:[-1200,0],editable:false,source:'DAE',confidence:'原始文件'}};
    const {ui,input,frame,messages}=open([slide]);
    ui.jointParameters.onclick(); frame();
    assert.ok(ui.paramMin.readOnly && ui.paramMax.readOnly && ui.paramInit.readOnly);
    assert.equal(ui.paramDelta.readOnly,false);
    assert.match(ui.paramInitLabel.textContent,/mm/);
    assert.deepEqual(input(ui.paramSeek,-400),['S1',100]);
    input(ui.paramDelta,80);
    ui.paramSave.onclick();
    assert.deepEqual(messages[0].edit,{kind:'parameters',device:'arm',joint:'S1',delta:80});

    const past=open([axis('J1',0,4)],'history');
    past.ui.jointParameters.onclick(); past.frame();
    assert.ok(past.ui.paramInit.readOnly && past.ui.paramDelta.readOnly);
    assert.equal(past.ui.paramSave.hidden,true);
    past.ui.paramSave.onclick();
    assert.equal(past.messages.length,0);
    """)

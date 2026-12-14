"""Exercise the workbench polling loop without a browser or a live service."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_motion_progress_survives_slow_polls_and_stops_on_failure_or_close():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is required for DAE progress checks')
    script = r"""
    const assert=require('node:assert/strict'), vm=require('node:vm'), fs=require('node:fs');
    const source=fs.readFileSync('src/agent/web_ui/handoff_authoring.js','utf8');
    const elements={}, get=id=>elements[id]??={after(){},replaceChildren(){},append(){},setAttribute(){}};
    const dialog={querySelector:get,classList:{toggle(){}}};
    let now=0, tick, poll, recent;
    const env={
      document:{createElement:()=>({})},window:{addEventListener(){}},
      localStorage:{getItem:()=>recent,setItem:(_,value)=>recent=value},
      performance:{now:()=>now},setInterval:fn=>tick=fn,clearInterval:()=>tick=null,
      setTimeout:fn=>poll=fn,clearTimeout:()=>poll=null
    };
    vm.runInNewContext(source,env);
    const busy={id:'rail1',phase:'busy',message:'核对导轨',elapsed_seconds:62,inputs:{example:'rail'}};
    let reply=()=>busy;
    const panel=new env.DaeAuthoring(dialog,()=>reply());
    panel.query=()=>{};
    (async()=>{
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
    })().catch(error=>{console.error(error); process.exitCode=1;});
    """
    result = subprocess.run([node, '-e', script], cwd=Path(__file__).resolve().parents[1],
                            text=True, encoding='utf-8', capture_output=True)
    assert result.returncode == 0, result.stderr

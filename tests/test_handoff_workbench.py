"""The browser submits proposals, not files to trust or implicit approvals."""
from base64 import b64encode
from hashlib import sha256
import io
import json
from urllib.parse import parse_qs, urlsplit
import zipfile

import pytest

from src.agent.scene_agent.common import read_json, write_json
from src.agent.scene_agent.handoff_input import stage_input
from src.agent.scene_agent.handoff_workbench import artifact, state, submit
from src.agent.scene_agent.web import SceneWorkbench, SceneWebError
from test_handoff_step import cad, _reference


@pytest.fixture
def bench(tmp_path):
    scene = SceneWorkbench(tmp_path/'workbench')
    yield scene
    scene.close()


def _run(bench, op='start', old=None, **kw):
    if old:
        kw.update(id=old['id'], revision=old['revision'])
    job = submit(bench, 'dae-'+op, kw)
    assert job['phase'] == 'busy'
    bench.rail_executor.submit(lambda: None).result(timeout=30)
    bench.executor.submit(lambda: None).result(timeout=60)
    return state(bench, job['id'])


def _path(bench, result):
    return bench.root/'dae-authoring'/result['id']/str(result['revision'])


def _decisions(bench, result):
    sheet = read_json(_path(bench, result)/'review.json')
    return dict(mode='motion_overview', accepted=True, proposal_digest=sheet['proposal_digest'],
                choices=[1]*len(sheet['candidates']), answers=[])


def _get(bench, result, n):
    query = parse_qs(urlsplit(result['versions'][-1]['downloads'][n]['url']).query)
    return artifact(bench, query, page=False)[0]


def _page(bench, record):
    query = {'id': [record['id']], 'revision': [str(record['revision'])]}
    return artifact(bench, query, page=True)[0].decode('utf-8')


def test_rail_exercise_reopens_in_flight_and_gives_independent_pending_previews(bench, monkeypatch):
    from threading import Event
    from src.agent.scene_agent import handoff_workbench as jobs

    def unexpected(*args, **kwargs):
        pytest.fail('默认练习不应重新解析整套模型或生成两遍预览')

    monkeypatch.setattr(jobs, 'build_motion_preview', unexpected)
    monkeypatch.setattr(jobs, 'load_devices', unexpected)
    block, station = Event(), Event()
    slow_job = bench.executor.submit(station.wait, 45)
    bench.rail_executor.submit(block.wait, 10)
    try:
        first = submit(bench, 'dae-start', dict(example='rail'))
        again = submit(bench, 'dae-start', dict(example='rail'))
        assert first['id'] == again['id'] and again['elapsed_seconds'] >= 0
        assert '导轨练习' in again['message']
        block.set()
        bench.rail_executor.submit(lambda: None).result(timeout=30)
        result = state(bench, first['id'])
        assert not slow_job.done()
    finally:
        block.set()
        station.set()
    assert result['phase'] == 'pending' and 'elapsed_seconds' not in result
    assert not result['versions'][0]['confirmed']
    payload = json.loads(_page(bench, result).split('id="payload">')[1].split('</script>')[0])
    good, bad = payload['preview']['variants']
    assert good['passed'] and good['checks'] == 7 and len(good['axes']) == 7
    assert not bad['passed'] and 'Kabel' in bad['error']
    assert len(list((_path(bench, result).parent/'input').rglob('*.dae'))) == 76
    forbidden = dict(_decisions(bench, result), choices=bad['choices'])
    rejected = _run(bench, 'confirm', result, decisions=forbidden)
    assert rejected['phase'] == 'needs_input' and '通过检查' in rejected['message']
    second = _run(bench, example='rail')
    assert second['id'] != first['id'] and second['phase'] == 'pending'
    assert _get(bench, second, 0) == _get(bench, result, 0)
    assert second['versions'][0]['downloads'] != result['versions'][0]['downloads']


def test_rail_exercise_changes_fall_back_to_authoring(bench, monkeypatch, tmp_path):
    from src.agent.scene_agent import handoff_input, rail_exercise

    def live(folder, **kwargs):
        raise ValueError('本次需要重建')

    monkeypatch.setattr(handoff_input, 'stage_input', live)
    custom = _run(bench, example='rail', request='导轨移动 60 mm')
    assert custom['message'] == '本次需要重建'
    monkeypatch.setattr(rail_exercise, 'PUBLIC', tmp_path)
    (tmp_path/'AmlDocument.aml').write_text('<changed/>', encoding='utf-8')
    changed = _run(bench, example='rail')
    assert changed['message'] == '本次需要重建' and not changed['versions']
    assert not (_path(bench, changed).parent/'input').exists()
    assert rail_exercise._original(tmp_path/'AmlDocument.aml', sha256(b'<changed/>').hexdigest()) == b'<changed/>'
    path = tmp_path/'example.dae'
    path.write_bytes(b'a\r\nb')
    assert rail_exercise._original(path, sha256(b'a\nb').hexdigest()) == b'a\nb'
    with pytest.raises(ValueError):
        rail_exercise._original(path, sha256(b'a\nc').hexdigest())


def test_progress_does_not_require_input_metadata_in_saved_versions(bench):
    first = _run(bench, example='static')
    path = _path(bench, first).parent/'state.json'
    old = read_json(path)
    old.pop('inputs')
    write_json(path, old)
    revised = _run(bench, 'revise', first, feedback='反向转动30度')
    assert revised['revision'] == 2 and revised['phase'] == 'pending'
    assert _run(bench, 'confirm', revised, decisions=_decisions(bench, revised))['phase'] == 'confirmed'


def test_online_uses_current_player_and_archived_data_without_changing_offline_file(bench):
    first = _run(bench, example='static')
    archive = _path(bench, first)/'review.html'
    original = archive.read_text(encoding='utf-8')
    assert '<body>' in original
    # Stand in for an old template with different scripts and markup.
    marker = '<script type="application/json" id="payload">'
    payload = original.split(marker)[1].split('</script>')[0]
    legacy = '<body>old player' + marker + payload + '</script><script>staleCode()</script></body>'
    archive.write_text(legacy, encoding='utf-8')
    live = _page(bench, first)
    assert 'old player' not in live and 'staleCode()' not in live
    assert '<body data-workbench="active">' in live and 'id="component"' in live
    assert json.loads(live.split(marker)[1].split('</script>')[0]) == json.loads(payload)
    script = live.split('<script>')[1].split('</script>')[0]
    fingerprint = b64encode(sha256(script.encode()).digest()).decode()
    assert f"script-src 'sha256-{fingerprint}'" in live
    ok = _run(bench, 'confirm', first, decisions=_decisions(bench, first))
    assert '<body data-workbench="confirmed">' in _page(bench, ok)
    changed = _run(bench, 'revise', ok, feedback='反向转动30度')
    assert changed['revision'] == 2
    assert '<body data-workbench="history">' in _page(bench, first)
    assert archive.read_text(encoding='utf-8') == legacy
    digest = json.loads(payload)['proposal_digest']
    archive.write_text(legacy.replace(digest, 'different'), encoding='utf-8')
    with pytest.raises(SceneWebError, match='版本不匹配'):
        _page(bench, first)


def test_old_gripper_creation_button_cannot_add_geometry(bench):
    first = _run(bench, example='static')
    before = _get(bench, first, 0)
    result = _run(bench, 'revise', first, feedback='增加夹爪', edit={'kind': 'gripper'})
    assert result['phase'] == 'needs_input' and 'A 侧' in result['message']
    assert result['revision'] == 1 and _get(bench, result, 0) == before


@pytest.mark.parametrize('options', [
    dict(path='arm.STEP'), dict(path='arm.StP '), dict(example='arm'),
    dict(path='arm.dae', joint_path='reference.step'),
])
def test_new_motion_projects_reject_cad_before_creating_a_job(bench, options):
    with pytest.raises(SceneWebError, match='静态 DAE'):
        submit(bench, 'dae-start', options)
    assert not (bench.root/'dae-authoring').exists()


def test_archived_step_preview_and_optional_wrist_keep_manual_edits(bench, cad, monkeypatch):
    from src.agent.scene_agent import handoff_step, handoff_workbench as jobs

    path, _ = cad
    monkeypatch.setattr(handoff_step, '_installation', lambda _: _reference())
    # Seed a historical job directly. The B intake no longer accepts STEP.
    ident = 'b'*32
    folder = bench.root/'dae-authoring'/ident
    raw, root = handoff_step.stage_step(folder, path)
    write_json(folder/'input-index.json', raw)
    source, summary = handoff_step.complete_motion(raw)
    resources, _ = jobs.load_devices(root, source['devices'])
    record = dict(id=ident, root='input', revision=0, versions=[], phase='pending', nodes=[],
                  inputs={'example':'arm'}, source_hashes={k:i['sha256'] for k,i in resources.records.items()})
    jobs._write_version(folder, record, source, root, '', summary)
    write_json(folder/'state.json', record)
    initial = state(bench, ident)
    assert initial['phase'] == 'pending', initial['message']
    assert b'simulation_tip' in _get(bench, initial, 0)
    assert b'simulation_tip' not in _get(bench, initial, 1)
    moved = _run(bench, 'revise', initial, feedback='p005 跟着 J2 转动')
    reduced = _run(bench, 'revise', moved, feedback='仅保留五轴', edit=dict(kind='omit_tip'))
    assert b'simulation_tip' not in _get(bench, reduced, 0)
    six = _run(bench, 'revise', reduced, feedback='资料只有这些', edit=dict(kind='suggest'))
    assert six['revision'] == 4 and six['phase'] == 'pending', six['message']
    assert not any(v['confirmed'] for v in six['versions'])
    assert _get(bench, moved, 0) == _get(bench, six, 0)
    payload = json.loads(_page(bench, six).split('id="payload">')[1].split('</script>')[0])
    preview = payload['preview']
    assert preview['proposal']['joint'] == 'J6'
    assert preview['cad']['count'] == 15 and preview['cad']['simulated']
    variant, = preview['variants']
    assert variant['passed'] and len(variant['axes']) == 6
    assert next(p for p in variant['parts'] if p['id'] == 'p005')['owner'] == 'J2'


def test_explicit_assignment_feedback_uses_model_and_waits_for_confirmation(bench, monkeypatch):
    calls = []

    class Model:
        def chat_completions(self, payload):
            calls.append(payload)
            return {'choices': [{'message': {'content': '{"follow":["workpiece"]}'}}]}

    monkeypatch.setattr(bench, '_review_client', Model)
    initial = _run(bench, example='static')
    options = dict(feedback='工件也跟着转盘转动', force_agent=True)
    blocked = _run(bench, 'revise', initial, **options)
    assert blocked['revision'] == 1 and not calls
    changed = _run(bench, 'revise', initial, **options, use_agent=True)
    assert changed['phase'] == 'pending', changed['message']
    assert changed['revision'] == 2 and len(calls) == 1
    assert not changed['versions'][-1]['confirmed']
    assert 'workpiece' in read_json(_path(bench, changed)/'index.json')['joints'][0]['followers']


def test_static_through_feedback_and_explicit_confirmation(bench, tmp_path, monkeypatch):
    # Exercise the explicit trial path for a source without usable circular profiles.
    from src.agent.scene_agent import dae_joint_evidence
    monkeypatch.setattr(dae_joint_evidence, '_rings', lambda *args: [])
    _, src = stage_input(tmp_path/'fixture', example='static')
    file = src/'dae_lib/turntable.dae'
    static = file.read_bytes()
    first = _run(bench, path=str(file))
    assert first['phase'] == 'needs_input' and first['versions'][0]['static'], first['message']
    assert b'library_joints' not in _get(bench, first, 0)
    draft = _run(bench, 'revise', first, feedback='先提方案', edit={'kind':'suggest'})
    assert draft['phase'] == 'pending', draft['message']
    assert b'library_joints' in _get(bench, draft, 0)
    revised = _run(bench, 'revise', draft, feedback='工件也跟随转盘')
    assert revised['revision'] == 3 and revised['phase'] == 'pending', revised['message']
    assert _get(bench, revised, 0) != _get(bench, draft, 0)
    assert file.read_bytes() == static
    answer = _decisions(bench, revised)
    assert not _run(bench, 'confirm', revised, decisions=_decisions(bench, draft))['versions'][-1]['confirmed']
    ok = _run(bench, 'confirm', revised, decisions=answer)
    assert ok['phase'] == 'confirmed', ok['message']
    with zipfile.ZipFile(io.BytesIO(_get(bench, ok, 0))) as archive:
        assert 'Main.dae' in archive.namelist()
        assert 'validation/verified_motion.json' in archive.namelist()
    again = _run(bench, 'revise', ok, feedback='工件改为固定',
                 edit=dict(kind='assign', device='device_01', part='workpiece', owner=''))
    assert again['phase'] == 'pending' and again['revision'] == 4
    assert again['versions'][-2]['confirmed'] and not again['versions'][-1]['confirmed']
    assert _get(bench, ok, 0)
    assert 'workpiece' not in read_json(_path(bench, again)/'index.json')['joints'][0]['followers']


def test_conflicts_preserve_current_draft_and_reject_old_tabs(bench):
    v1 = _run(bench, example='static')
    v2 = _run(bench, 'revise', v1, feedback='反向转动30度')
    assert v2['revision'] == 2, v2['message']
    with pytest.raises(SceneWebError, match='版本已变化'):
        _run(bench, 'revise', v1, feedback='反向转动15度')
    page, _ = artifact(bench, {'id':[v1['id']], 'revision':['1']}, page=True)
    assert b'data-workbench="history"' in page
    bad = _run(bench, 'revise', v2, feedback='演示1000度')
    assert bad['phase'] == 'needs_input' and bad['revision'] == 2
    assert not bad['versions'][-1]['confirmed']
    assert _get(bench, bad, 0) == _get(bench, v2, 0)
    assert 'assets' not in bad['versions'][-1]
    with pytest.raises(SceneWebError):
        artifact(bench, {'id':[v1['id']], 'revision':['1'], 'file':['../../state.json']}, page=False)
    with pytest.raises(SceneWebError):
        state(bench, '../')


def test_static_numeric_request_and_agent_replan_keep_separate_drafts(bench, monkeypatch, tmp_path):
    old = _run(bench, example='linkage', request='J2 限位 -30 到 30 度，初始角度 5 度，演示 10 度')
    assert old['phase'] == 'pending', old['message']
    first = read_json(_path(bench, old)/'index.json')
    assert first['joints'][1]['limits'] == [-30, 30]
    assert first['joints'][1]['q_init'] == 5 and first['checks'][1]['delta'] == 10
    original = _get(bench, old, 0)
    motion = tmp_path/'kinematic.dae'
    motion.write_bytes(original)
    refused = _run(bench, path=str(motion))
    assert refused['phase'] == 'failed' and '已包含运动学' in refused['message']
    assert not refused['versions']

    args = dict(feedback='复核主动件和随动归属', edit={'kind':'replan'}, force_agent=True)
    calls = []

    class Model:
        def chat_completions(self, payload):
            calls.append(json.loads(payload['messages'][1]['content']))
            reply = {'joints':[dict(device='device_01', candidate=f'J{i}') for i in range(1,5)]}
            if len(calls) > 1:
                reply = {'status':'consistent'}
            return {'choices':[{'message':{'content': json.dumps(reply)}}]}

    monkeypatch.setattr(bench, '_review_client', Model)
    blocked = _run(bench, 'revise', old, **args)
    assert blocked['revision'] == 1 and not calls
    new = _run(bench, 'revise', old, use_agent=True, **args)
    assert new['revision'] == 2 and new['phase'] == 'pending', new['message']
    assert len(calls) == 2 and calls[1]['checks_passed'] == 4
    assert _get(bench, old, 0) == original
    assert read_json(_path(bench, new)/'index.json')['joints'][1]['q_init'] == 0
    assert not any(v['confirmed'] for v in new['versions'])
    write_json(_path(bench, new).parent/'input-index.json', {})
    changed = _run(bench, 'revise', new, use_agent=True, **args)
    assert '原始资料校验失败' in changed['message'] and len(calls) == 2


def test_staged_source_changes_require_a_new_import(bench):
    record = _run(bench, example='static')
    root = _path(bench, record).parent
    f = root/read_json(root/'state.json')['root']/'dae_lib/turntable.dae'
    f.write_bytes(f.read_bytes()+b'\n')
    result = _run(bench, 'confirm', record, decisions=_decisions(bench, record))
    assert result['phase'] == 'needs_input' and '快照' in result['message']
    assert not result['versions'][0]['confirmed']

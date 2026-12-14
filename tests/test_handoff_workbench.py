"""The browser submits proposals, not files to trust or implicit approvals."""
from base64 import b64encode
from hashlib import sha256
import io
import json
from urllib.parse import parse_qs, urlsplit
import zipfile

import pytest

from src.agent.scene_agent.common import read_json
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


def test_step_whole_motion_is_pending_and_optional_wrist_keeps_manual_edits(bench, cad, monkeypatch):
    from src.agent.scene_agent import handoff_step

    path, _ = cad
    monkeypatch.setattr(handoff_step, '_installation', lambda _: _reference())
    initial = _run(bench, path=str(path))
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


def test_static_through_feedback_and_explicit_confirmation(bench, tmp_path):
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


def test_staged_source_changes_require_a_new_import(bench):
    record = _run(bench, example='static')
    root = _path(bench, record).parent
    f = root/read_json(root/'state.json')['root']/'dae_lib/turntable.dae'
    f.write_bytes(f.read_bytes()+b'\n')
    result = _run(bench, 'confirm', record, decisions=_decisions(bench, record))
    assert result['phase'] == 'needs_input' and '快照' in result['message']
    assert not result['versions'][0]['confirmed']

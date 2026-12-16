"""Offline regression for the STEP → confirmed motion → simulation AML workbench."""
from io import BytesIO
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

import pytest

from src.agent.scene_agent.common import publish_new, read_json, write_json
from src.agent.scene_agent.handoff_workbench import artifact, state, submit
from src.agent.scene_agent.web import SceneWebError, SceneWorkbench


def test_preview_rename_retries_a_transient_windows_lock(tmp_path, monkeypatch):
    source, target = tmp_path / 'draft', tmp_path / 'confirmed'
    source.mkdir()
    rename = Path.rename
    attempts = []

    def locked(path, destination):
        attempts.append(path)
        if len(attempts) == 1:
            raise PermissionError('open reader')
        return rename(path, destination)

    monkeypatch.setattr(Path, 'rename', locked)
    publish_new(source, target)
    assert target.is_dir() and len(attempts) == 2
    source.mkdir()
    with pytest.raises(FileExistsError):
        publish_new(source, target)


@pytest.fixture
def bench(tmp_path):
    station = SceneWorkbench(tmp_path / 'web')
    yield station
    station.close()


def run(bench, action, old=None, **values):
    if old:
        values.update(id=old['id'], revision=old['revision'])
    job = submit(bench, 'dae-' + action, values)
    bench.executor.submit(lambda: None).result(timeout=60)
    return state(bench, job['id'])


def test_new_step_to_reviewed_package_and_simulation_io(bench, tmp_path, monkeypatch):
    pytest.importorskip('OCP')
    from examples.robotcell.step_fixture import write_fixture
    from src.agent.scene_agent import assembly_flow
    monkeypatch.setattr(assembly_flow, 'SCENES', tmp_path / 'scenes')

    # A matching name alone must never import real ST010 equipment or motion.
    path = write_fixture(tmp_path / 'ST_010.step')
    scan = run(bench, 'step', station='ST010', up_axis='Z', path=str(path))
    assert scan['phase'] == 'grouping', scan['message']
    assert 'last_agent' not in scan
    step = scan['step']
    assert not step['reference'] and step['report']['parts'] == 8
    root = bench.root / 'dae-authoring'
    draft = read_json(root / scan['id'] / 'draft/index.json')
    devices = step['devices']
    for device in devices:
        device['role'] = 'rail' if device['name'] == 'Rail' else 'resource'
    selection = dict(baseline_id=scan['id'], devices=devices, step_digest=step['digest'])
    with pytest.raises(SceneWebError):
        run(bench, 'start', **dict(selection, step_digest='wrong'))
    incomplete = run(bench, 'start', **dict(selection, devices=devices[:-1]))
    assert incomplete['phase'] == 'failed' and not incomplete['versions']
    parts = {p['name']: p for p in draft['instances'] if p['kind'] == 'part'}
    bed, carriage = parts['Bed'], parts['Carriage']
    sheet = tmp_path / 'rail.json'
    write_json(sheet, {'joints': [
        dict(device=bed['device'], id='Slide', kind='prismatic', unit='mm', parent=bed['link'],
             child=carriage['link'], axis=[1, 0, 0], origin_m=[0, 0, 0], limits=[0, 900],
             q_init=300, zero=0, evidence='synthetic rail specification')
    ]})
    task = run(bench, 'start', **selection, joint_path=str(sheet), use_agent=False)
    assert task['phase'] == 'pending', task['message']
    with pytest.raises(SceneWebError):
        run(bench, 'io', task)
    trace = task['versions'][0]['agent']
    assert trace == task['last_agent'] and trace['revision'] == 1
    directory = root / task['id'] / '1'
    review = read_json(directory / 'review.json')
    decisions = dict(mode='motion_overview', accepted=True, proposal_digest=review['proposal_digest'],
                     choices=[1] * len(review['candidates']), answers=[])
    task = run(bench, 'confirm', task, decisions=decisions)
    assert task['phase'] == 'confirmed', task['message']
    task = run(bench, 'io', task)
    assert task['phase'] == 'io', task['message']
    assert 'last_agent' not in task and task['versions'][0]['agent'] == trace
    io = task['versions'][0]['io']
    assert not io['gripper'] and len(io['points']) == 2
    addresses = {p['name']: p['address'] for p in io['points']}
    for bad in (dict(io_digest='obsolete'), dict(gripper=True), dict(addresses=dict.fromkeys(addresses, '%QW20'))):
        failed = run(bench, 'aml', task, **dict(dict(addresses=addresses, io_digest=io['digest']), **bad))
        assert 'aml' not in failed['versions'][0] and failed['phase'] == 'needs_input'
    addresses[io['points'][0]['name']] = '%QW9'
    done = run(bench, 'aml', task, io_digest=io['digest'], addresses=addresses)
    assert done['phase'] == 'published', done['message']
    assert 'last_agent' not in done and done['versions'][0]['agent'] == trace
    version = done['versions'][0]
    assert version['aml']['report']['axes'] == 1
    for link in version['downloads']:
        if link['label'] != '下载 AML 完整包':
            continue
        blob, filename = artifact(bench, parse_qs(urlsplit(link['url']).query), page=False)
        with ZipFile(BytesIO(blob)) as archive:
            assert 'AmlDocument.aml' in archive.namelist()
            assert json.loads(archive.read('io_list.json'))[0]['address'] == '%QW9'
        break
    else:
        pytest.fail('missing AML bundle')
    stale = run(bench, 'install', done, aml_sha256='obsolete')
    assert stale['phase'] == 'install_failed' and not (tmp_path / 'scenes').exists()
    for _ in range(2):
        installed = run(bench, 'install', done, aml_sha256=version['aml']['report']['aml_sha256'])
        assert installed['phase'] == 'published', installed['message']
        assert 'last_agent' not in installed and installed['versions'][0]['agent'] == trace
        assert Path(installed['versions'][0]['aml']['installed']['path']).is_file()
    assert len(list((tmp_path / 'scenes').glob('*/device.binding.json'))) == 1
    next(directory.glob('accepted-*/handoff.zip')).write_bytes(b'changed')
    changed = run(bench, 'aml', task, io_digest=io['digest'], addresses=addresses)
    assert '交接包已改变' in changed['message']
    assert changed['versions'][0]['aml'] == installed['versions'][0]['aml']

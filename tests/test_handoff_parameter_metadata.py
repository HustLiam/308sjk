"""Parameter values belong to the selected device, candidate and revision."""
from copy import deepcopy
import json

import pytest

from src.agent.scene_agent.common import write_json
from src.agent.scene_agent.handoff_preview import build_motion_preview
from src.agent.scene_agent.handoff_review import prepare_review
from src.agent.scene_agent.handoff_review_page import _with_parameters, workbench_page, write_review_page
from test_assembly_handoff import inputs


def _payload(page):
    return json.loads(page.split('id="payload">')[1].split('</script>')[0])


def test_parameters_follow_selected_instance_and_variant_without_modifying_the_preview(inputs):
    source, root, out = inputs
    source['source'].update(index_sha256='fixture',
                            parameter_edits=[dict(device='B', joint='J1', fields=['q_init'])])
    source['joints'][0]['alternatives'][0]['limits'] = [-100, 150]
    sheet = prepare_review(source, root)
    preview = build_motion_preview(sheet, source, root)
    original = deepcopy(preview)
    path = out / 'review.html'
    write_review_page(sheet, source, path, preview=preview)
    assert preview == original
    page = path.read_text(encoding='utf-8')
    assert '__PARAMETERS_JS__' not in page
    variants = _payload(page)['preview']['variants']
    first, second = variants[0]['axes']
    assert first['joint'] == second['joint'] == 'J1'
    assert first['parameters']['editable'] and first['parameters']['limits'] == [-200, 200]
    assert first['parameters']['source'] == '装配索引'
    assert second['parameters']['source'] == '手动调整初始读数，限位沿用装配索引'
    assert second['parameters']['confidence'] == '仿真设定'
    assert variants[1]['axes'][0]['parameters']['limits'] == [-100, 150]
    assert variants[1]['axes'][1] == second
    # Current archives are self-contained. No index or geometry is needed.
    live = workbench_page(path, sheet, 'active').decode()
    assert _payload(live)['preview']['variants'] == variants


def test_old_preview_restores_parameters_from_saved_choices_only(tmp_path):
    path = tmp_path / 'review.html'
    row = dict(device='arm', id='J2', limits=[-15, 15], q_init=0)
    sheet = dict(proposal_digest='before', candidates=[dict(kind='joints', origin='index', options=[row])])
    axis = dict(device='arm', joint='J2', unit='deg', q=0, delta=5)
    preview = dict(variants=[dict(choices=[1], axes=[axis])])
    payload = json.dumps(dict(proposal_digest='before', preview=preview))
    archive = '<script type="application/json" id="payload">' + payload + '</script><script>stale()</script>'
    path.write_text(archive, encoding='utf-8')
    write_json(path.with_name('index.json'), dict(source=dict(kind='step_motion', reference=True)))
    page = workbench_page(path, sheet, 'history').decode()
    assert 'stale()' not in page and 'data-workbench="history"' in page
    restored = _payload(page)['preview']['variants'][0]['axes'][0]
    assert restored['parameters']['limits'] == [-15, 15]
    assert restored['parameters']['confidence'] == '仿真假设'
    assert path.read_text(encoding='utf-8') == archive
    with pytest.raises(ValueError, match='不匹配'):
        workbench_page(path, dict(sheet, proposal_digest='another'), 'active')


@pytest.mark.parametrize('details, origin, continuous, editable, label', [
    (dict(kind='static_rail_exercise'), 'dae', False, False, '原始运动学 DAE'),
    (dict(kind='static_rail_exercise'), 'index', False, True, '同源公开 DAE'),
    (dict(kind='step_motion', supplied=True), 'index', False, True, '用户关节表'),
    (dict(motion_sha256='fixture'), 'index', True, False, '用户关节表'),
    (dict(motion_proposal=dict(kind='st010_1a')), 'index', False, True, '同源公开 DAE'),
    ({}, 'agent', False, False, 'Agent 提案'),
])
def test_read_only_axes_and_sources(details, origin, continuous, editable, label):
    row = dict(device='arm', id='J1', limits=[-180, 180], continuous=continuous,
               reference_file='private_path.dae')
    kind = 'existing' if origin == 'dae' else 'joints'
    sheet = dict(candidates=[dict(kind=kind, origin=origin, options=[row])])
    preview = dict(variants=[dict(choices=[1], axes=[dict(device='arm', joint='J1')])])
    result = _with_parameters(preview, sheet, details)
    params = result['variants'][0]['axes'][0]['parameters']
    assert params['editable'] is editable and params['continuous'] is continuous
    assert params['source'] == label
    assert 'private_path' not in str(result)

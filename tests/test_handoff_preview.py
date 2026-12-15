"""A preview must have actual kinematic evidence but no approval side effects."""
from copy import deepcopy
import base64
import hashlib
import json

import numpy as np
import pytest

from src.agent.scene_agent.common import SceneError, transform
from src.agent.scene_agent.handoff_preview import build_motion_preview
from src.agent.scene_agent.handoff_review import prepare_review
from src.agent.scene_agent.handoff_review_page import write_review_page
from test_assembly_handoff import inputs


def test_preview_reuses_geometry_and_shows_failing_alternative(inputs):
    source, root, out = inputs
    sheet = prepare_review(source, root)
    before = deepcopy((source, sheet))
    page = build_motion_preview(sheet, source, root)
    assert (source, sheet) == before
    assert not out.exists() and not (root / 'Main.dae').exists()
    assert len(list(root.rglob('*.dae'))) == 1
    assert json.loads(json.dumps(page, allow_nan=False)) == page
    good, broken = page['variants']
    assert page['totalVariants'] == 2 and good['choices'][0] == 1 and broken['choices'][0] == 2
    assert good['passed'] and good['checks'] == 2 and not good['error']
    assert not broken['passed'] and broken['checks'] == 0 and 'cover' in broken['error']
    assert 'meshes' not in broken
    first, second = good['axes']
    assert first['unit'] == 'mm' and first['q'] == 25 and first['delta'] == 100
    assert second['device'] == 'B' and second['delta'] == -80
    meshes = page['meshes']
    tool = {m['body'] for m in meshes if m['device'] == 'tool'}
    cover = next(m['body'] for m in meshes if m['device'] == 'A' and np.isclose(m['lo'][0], .21))
    assert tool and tool.issubset(first['moving']) and tool.isdisjoint(first['active'])
    assert cover in first['moving'] and cover not in broken['axes'][0]['moving']
    assert tool.issubset(broken['axes'][0]['moving']) and second == broken['axes'][1]


def test_robot_joints_use_world_axes_in_chain_order(inputs):
    source, root, _ = inputs
    source['devices'][1].update(role='robot', local=transform([2, 0, 0], [0, 0, np.pi / 2]).tolist())
    source['joints'][1].update(kind='revolute', unit='deg', followers=[], origin_m=[.1, 0, 0])
    source['joints'].append(dict(source['joints'][1], id='RB_Joint_2', parent='table', child='cover',
                                 q_init=0, origin_m=[.01, 0, 0], axis=[0, 0, -1]))
    source['checks'][1].update(unit='deg')
    source['checks'].insert(1, dict(id='wrist', device='B', joint='RB_Joint_2', delta=10, unit='deg',
                                    stationary=['A']))
    variant = build_motion_preview(prepare_review(source, root), source, root)['variants'][0]
    assert variant['passed'], variant['error']
    assert [a['label'] for a in variant['axes']] == ['J1', 'J2', '导轨']
    j1, j2, rail = variant['axes']
    assert j1['q'] == pytest.approx(150) and j1['delta'] == -80
    np.testing.assert_allclose(j1['axis'], [0, 1, 0], atol=1e-9)
    np.testing.assert_allclose(j1['anchor'], [2, .1, 0], atol=1e-9)
    np.testing.assert_allclose(j2['axis'], [0, 0, -1], atol=1e-9)
    np.testing.assert_allclose(j2['anchor'], [2, .21, 0], atol=1e-9)
    assert set(j2['active']) < set(j1['moving'])
    assert set(j1['active']).isdisjoint(j2['moving'])
    assert set(rail['moving']).isdisjoint(j1['moving'])


def test_preview_omits_untested_drives_and_stale_inputs(inputs):
    source, root, _ = inputs
    source['devices'][1]['role'] = 'robot'
    source['checks'].pop()
    sheet = prepare_review(source, root)
    variant = build_motion_preview(sheet, source, root)['variants'][0]
    assert variant['passed'] and [a['device'] for a in variant['axes']] == ['A']
    assert variant['missingRobotAxes'] == 1
    source['checks'][0]['delta'] += 1
    with pytest.raises(SceneError, match='已变更'):
        build_motion_preview(sheet, source, root)


def test_preview_bounded_alternatives_and_invalid_check(inputs):
    source, root, _ = inputs
    move = source['checks'][1]
    move['alternatives'] = [dict(move, delta=x) for x in (1000, -20, -30, -40)]
    preview = build_motion_preview(prepare_review(source, root), source, root)
    assert preview['totalVariants'] == 10
    variants = preview['variants']
    assert len(variants) == len({tuple(v['choices']) for v in variants}) == 8
    assert not variants[1]['passed'] and '超限' in variants[1]['error']
    assert all(a['device'] != 'B' for a in variants[1]['axes'])
    assert variants[2]['passed'] and variants[2]['axes'][1]['delta'] == -20
    assert not variants[5]['passed'] and 'cover' in variants[5]['error']


def test_page_keeps_original_records_out_of_motion_ui(inputs, tmp_path):
    source, root, _ = inputs
    sheet = prepare_review(source, root, feedback='internal-only-text')
    path = tmp_path / 'elsewhere' / 'review.html'
    write_review_page(sheet, source, path, root=root)
    html = path.read_text(encoding='utf-8')
    assert 'internal-only-text' not in html and '查看原始记录' not in html
    script = html.split('<script>', 1)[1].split('</script>', 1)[0]
    expected = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert f"script-src 'sha256-{expected}'" in html
    assert '__PLAYER_JS__' not in html and '__VIEWER_JS__' not in html
    data = json.loads(html.split('id="payload">')[1].split('</script>')[0])
    assert 'candidates' not in data
    assert data['proposal_digest'] == sheet['proposal_digest']
    good, broken = data['preview']['variants']
    assert good['passed'] and not good['missingMotion'] and not broken['passed']
    assert '确认整体运动' in html and 'motion-feedback.json' in script

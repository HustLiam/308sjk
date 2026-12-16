"""B's motion review receives measured poses from the same MuJoCo replay."""
import json
import math

import pytest

from src.agent.scene_agent.handoff_motion import TOL_DEG, TOL_MM
from src.agent.scene_agent.handoff_preview import build_motion_preview
from src.agent.scene_agent.handoff_review import prepare_review
from test_assembly_handoff import inputs


def test_observations_are_opt_in_and_only_for_verified_variants(inputs):
    source, root, _ = inputs
    sheet = prepare_review(source, root)
    original = build_motion_preview(sheet, source, root)
    preview = build_motion_preview(sheet, source, root, observe=True)
    good, bad = preview['variants']
    assert good['passed'] and not bad['passed'] and 'A#cover' in bad['error']
    summary = good.pop('measurements')
    assert preview == original
    assert set(summary) == {a['check'] for a in good['axes']}
    assert '.dae' not in json.dumps(summary, allow_nan=False)
    first, second = summary['moveA'], summary['moveB']
    assert first['child_change_mm'] == pytest.approx(100)
    assert first['child_rotation_deg'] == pytest.approx(0)
    assert first['observed_follows'] == ['tool', 'A#cover']
    assert first['observed_stationary'] == ['A', 'B']
    assert second['child_change_mm'] == pytest.approx(80)
    assert second['observed_follows'] == ['B#cover']
    assert second['observed_stationary'] == ['A', 'tool']
    for measure in summary.values():
        assert measure['returned_to_initial'] is True
        assert 0 <= measure['max_error_mm'] <= TOL_MM
        assert 0 <= measure['max_error_deg'] <= TOL_DEG


@pytest.mark.parametrize('delta,angle', [(-80, 80), (-360, 0)])
def test_child_pose_is_measured_even_if_checks_only_reference_a_follower(inputs, delta, angle):
    source, root, _ = inputs
    # The table is 100 mm from the pivot, its observed cover is 110 mm away.
    source['joints'][1].update(kind='revolute', unit='deg', axis=[0, 0, 1],
                               origin_m=[.1, 0, 0], limits=[-360, 360])
    source['checks'][1].update(delta=delta, unit='deg')
    sheet = prepare_review(source, root)
    variant = build_motion_preview(sheet, source, root, observe=True)['variants'][0]
    assert variant['passed'], variant['error']
    measure = variant['measurements']['moveB']
    assert measure['child_change_mm'] == pytest.approx(200 * math.sin(math.radians(angle / 2)), abs=1e-8)
    assert measure['child_rotation_deg'] == pytest.approx(angle, abs=1e-5)
    assert measure['observed_follows'] == ['B#cover']
    assert measure['returned_to_initial'] is True

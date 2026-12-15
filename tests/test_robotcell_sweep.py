"""Public-line checks have independent physical expectations and instance identity."""
from collections import Counter
from pathlib import Path

import pytest

from src.agent.scene_agent.common import SceneError
from src.agent.scene_agent.robotcell_sweep import _steps, sweep_input


AML = Path(__file__).resolve().parents[1] / 'AML_RobotCell_en_public/AML_RobotCell_en/AmlDocument.aml'


@pytest.fixture(scope='module')
def line():
    return sweep_input(AML)


def test_per_instance_direction_coverage_and_geometry_diagnostics(line):
    checks = line['checks']
    assert len(line['devices']) == 106
    assert len(line['source']['resource_sha256']) == 338
    assert len(line['source']['diagnostics']['no_visible_geometry']) == 5
    assert len(line['source']['competing_links']) == 1
    assert len(line['pairs']) == 12 and len(line['ports']) == 23
    assert len({row['id'] for row in checks}) == 132
    assert Counter(Counter((row['device'], row['joint']) for row in checks).values()) == {2: 63, 1: 6}
    assert all(row['device'] in row['stationary'] for row in checks)
    assert {row['delta'] for row in checks if 'Prismatic.1' in row['joint']} == {-100, 100}


def test_identical_doors_held_independently(line):
    doors = {row['id'] for row in line['devices'] if row['name'].startswith('Schutzgittertuer.')}
    assert len(doors) == 3
    checks = [row for row in line['checks'] if row['device'] in doors]
    assert len(checks) == 6
    for check in checks:
        assert {r['device'] for r in check['stationary_links']} == doors - {check['device']}


def test_wrist_expectations_cover_tool_geometry_and_parked_spare(line):
    paths = line['source']['device_paths']
    wrists = {paths[c['device']].split('/')[-2]: c for c in line['checks']
              if c['joint'].endswith('_Joint_6') and c['delta'] > 0}
    assert set(wrists) == {'010RB_100', '030RB_100', '030RB_200', '030RB_300'}
    for group, tools in (('030RB_100', ['030WZD180', '030FG_111', '030WZD111']),
                         ('030RB_200', ['030DS_251', '030DS_251']), ('030RB_300', ['030GRF341'])):
        row = wrists[group]
        assert [paths[d].split('/')[3] for d in row['follows']] == tools
        assert not set(row['follows']).intersection(row['stationary'])
    assert any(paths[d].endswith('030SWZ121') for d in wrists['030RB_100']['stationary'])
    assert line['source']['initial_mount'] == 'public_figure_26_simulation'


def test_probe_respects_asymmetric_limits_and_resolution():
    joint = dict(id='clamp', q_init=92, limits=[-100, 100], unit='mm')
    assert _steps(joint) == [8, -10]
    assert _steps(dict(joint, q_init=-100)) == [10]
    assert _steps(dict(joint, q_init=100)) == [-10]
    with pytest.raises(SceneError, match='分辨率'):
        _steps(dict(joint, limits=[91.999, 92.001]))

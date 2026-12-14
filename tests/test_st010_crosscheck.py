"""Small negative controls for the opt-in, full ST010 comparison."""
import sys

import numpy as np
import pytest

from src.agent.scene_agent.common import SceneError
from src.agent.scene_agent.st010_crosscheck import _motion, main


def test_equal_moving_counts_do_not_mask_an_exchanged_follower():
    start = np.tile(np.eye(4), (2, 1, 1))
    ref = start.copy()
    ref[0, 0, 3] = 0.1
    result = _motion(ref, ref, start, 'rail')
    assert (result['moving'], result['stationary']) == (1, 1)
    with pytest.raises(SceneError, match='随动或静止'):
        _motion(ref, ref[::-1], start, 'rail')


def test_wrong_wrist_rotation_detected_even_when_center_does_not_move():
    start = np.eye(4)[None]
    ref = start.copy()
    ref[0, :2, :2] = [[0, -1], [1, 0]]
    with pytest.raises(SceneError, match='最大误差'):
        _motion(ref, np.linalg.inv(ref), start, 'J6')


def test_crosscheck_never_writes_into_package(tmp_path, monkeypatch):
    output = tmp_path / 'validation' / 'crosscheck.json'
    monkeypatch.setattr(sys, 'argv', ['check', '--package', str(tmp_path), '--out', str(output)])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1 and not output.exists()

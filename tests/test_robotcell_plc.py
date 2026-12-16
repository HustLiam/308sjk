"""Offline checks for the ST010 PLC sample. No model calls or Docker needed."""

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.check_robotcell_plc import ControlCoils, evaluate, frozen_inputs


def test_gripper_example_checks_real_feedback_order_and_intervals():
    task, plan, spec, timing, st = frozen_inputs()
    assert len(spec["io_list"]) == 9
    assert task["position_axes"] == []
    assert task["expected"] == ["opened"] + ["closed", "opened"] * 3
    assert task["timing_steps"] == [[2, 4], [4, 6]]
    assert (task["min_s"], task["max_s"]) == (0.9, 1.1)
    assert "j076" not in st

    # Synthetic timestamps exercise the verifier only, not the PLC.
    points = plan["path_checks"][0]["points"]
    trace = [dict(t=i * 0.5, **point["states"]) for i, point in enumerate(points)]
    assert evaluate(plan, timing, trace)["pass"]
    assert not evaluate(plan, timing, trace[:3] + trace[4:])["pass"]
    trace[3]["t"] += 0.11
    assert not evaluate(plan, timing, trace)["pass"]


def test_stimulus_cannot_overwrite_the_gripper_or_its_switches():
    writes = []

    def record(**request):
        writes.append(request)
        return SimpleNamespace(isError=lambda: False)

    task, _, _, _, _ = frozen_inputs()
    controls = [p for p in task["io_list"] if p["name"] in ("run", "cycle_start", "cycle_reset")]
    bits = [
        int(byte) * 8 + int(offset) for p in controls for byte, offset in [p["address"][3:].split(".")]
    ]
    cli = ControlCoils(SimpleNamespace(write_coil=record), bits)
    cli.write_coils(0, [True] * 32, 1)
    assert {w["address"] for w in writes} == {16, 17, 18}

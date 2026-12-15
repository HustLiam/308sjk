"""Offline validation tests, deliberately independent of an OpenPLC installation."""

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from agent.test_plan import TestPlanError as PlanError
from agent.test_plan import validate_test_plan
from runtime import joint_runtime
from tools.check_robotcell_motion import frozen_inputs, results
from tools.check_robotcell_plc import ControlCoils


@pytest.fixture
def trial():
    task, plan, spec, _ = frozen_inputs()
    # Synthetic unit-test data only. Check times and readings without claiming a plant run.
    samples = []
    for point in plan["path_checks"][0]["points"]:
        for _ in range(70):
            samples.append(dict(t=round(len(samples) * 0.01, 4), **point["values"], **point["states"]))
    return task, plan, spec, samples


def test_all_motion_channels_and_signed_initial_positions(trial):
    task, plan, spec, trace = trial
    assert len(spec["axes"]) == 7
    feedback = [a["io"]["fb"] for a in spec["axes"]]
    cmds = [a["io"]["cmd"] for a in spec["axes"]]
    assert len({*feedback, *cmds, *task["roles"].values()}) == 18
    assert len({i["address"] for i in spec["io_list"]}) == 23
    assert task["waypoints"][0]["counts"] == task["waypoints"][-1]["counts"]
    assert min(task["waypoints"][0]["counts"]) < 0
    assert all(len({r[name] for r in trace}) > 1 for name in feedback)
    verdict = results(task, plan, trace)
    assert verdict["pass"] and len(verdict["visits"]) == 8
    for name in [*feedback, *task["roles"].values()]:
        plan["actions"][2]["values"][name] = False
        with pytest.raises(PlanError):
            validate_test_plan(plan, spec)
        del plan["actions"][2]["values"][name]


@pytest.mark.parametrize("fault", ["transient", "gap", "wrong_axis", "missing_switch", "shortcut"])
def test_bad_feedback_cannot_pass(trial, fault):
    task, plan, spec, trace = trial
    rail = spec["axes"][-1]["io"]["fb"]
    if fault == "transient":
        trace[100][rail] = trace[0][rail]
    elif fault == "gap":
        del trace[80:130]
    elif fault == "wrong_axis":
        trace[2][spec["axes"][1]["io"]["fb"]] += 100
    elif fault == "missing_switch":
        for row in trace:
            row[task["roles"]["closed"]] = False
    else:
        trace = trace[:70] + trace[-70:]
    assert not results(task, plan, trace)["pass"]


def test_mixed_task_can_read_registers_but_cannot_write_them():
    class Client:
        def read_holding_registers(self, **kwargs):
            return kwargs

    cli = ControlCoils(Client(), [16, 17, 18])
    assert cli.read_holding_registers(address=0, count=14, slave=1)["count"] == 14
    assert not hasattr(cli, "write_register")


@pytest.mark.parametrize(
    "sequence,fail",
    [
        ([(True, 0)], True),
        ([(False, 0), (True, 0)], True),
        ([(False, -120), (True, 0)], True),
        ([(False, 0), (False, -120), (True, -120), (True, -50)], False),
        ([(False, -120), (True, -120), (False, 0), (True, 0)], True),
    ],
)
def test_enable_requires_synchronized_position(monkeypatch, sequence, fail):
    stop = threading.Event()
    applied = []
    frames = iter(sequence)
    reply = SimpleNamespace(isError=lambda: False)

    class Client:
        def connect(self):
            return True

        def read_coils(self, **kwargs):
            enabled, self.target = next(frames)
            return SimpleNamespace(bits=[enabled], isError=lambda: False)

        def read_holding_registers(self, **kwargs):
            return SimpleNamespace(registers=[self.target & 65535], isError=lambda: False)

        def write_registers(self, **kwargs):
            return reply

        def close(self):
            stop.set()

    def step(commands, enabled, dt):
        applied.append((enabled, commands["axis"]))
        if len(applied) == len(sequence):
            stop.set()

    plant = SimpleNamespace(feedback=lambda: {"axis": -120}, step=step, data=None)
    args = SimpleNamespace(plc_host="127.0.0.1", plc_port=0)
    frame = SimpleNamespace(stopped=stop, presentable=threading.Event(), submit=lambda _: None)
    scene = dict(
        joints=[dict(id="axis", cmd_addr=0, fb_addr=1)], enable=dict(bit=0, require_initial_match=True)
    )
    monkeypatch.setattr(joint_runtime, "ModbusTcpClient", lambda *a, **kw: Client())
    if fail:
        with pytest.raises(ValueError, match="拒绝使能"):
            joint_runtime.plc_loop(plant, scene, args, frame, lambda: 0)
        assert applied == sequence[:-1]
    else:
        joint_runtime.plc_loop(plant, scene, args, frame, lambda: 0)
        assert applied == sequence

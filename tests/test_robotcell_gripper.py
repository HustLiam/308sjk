"""Small standalone regression cases for the full ST010 handoff."""

import math
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import mujoco
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from agent.device_scene import FixedJointScene
from agent.gripper import ROLES, resolve_gripper
from agent.test_plan import TestPlanError as PlanError
from agent.test_plan import validate_test_plan
from runtime.joint_runtime import JointPlant
from tools.check_robotcell_axes import position_checks
from tools.import_aml_robotcell import joint_frame


def test_offset_pivot_and_exact_sid_priority():
    frame = np.eye(4)
    frame[0, 3] = 0.5
    frames = {("a", "b", "sid.1"): (frame, ())}
    axis = np.array([1.0, 0, 0])

    def resolve(name, kind="hinge"):
        return joint_frame(frames, "a", "b", name, kind, axis, np.eye(4))

    assert resolve("sid.1.ANGLE")[0] is frame
    assert resolve("sid.1")[0] is frame
    assert resolve("sid.1.Y", "slide")[1].tolist() == [0, 1, 0]
    exact = np.eye(4)
    frames["a", "b", "sid.1.ANGLE"] = exact, ()
    assert resolve("sid.1.ANGLE")[0] is exact
    with pytest.raises(ValueError, match="无法定位"):
        resolve("other.ANGLE")


@pytest.fixture
def source(tmp_path):
    root = ET.Element("CAEXFile")
    owner = ET.SubElement(root, "InternalElement", ID="g", Name="tool")
    ET.SubElement(ET.SubElement(owner, "AdditionalInformation"), "RobotCellGripper")
    for i, (role, direction) in enumerate(ROLES.items()):
        iface = ET.SubElement(
            owner,
            "ExternalInterface",
            Name=role,
            RefBaseClassPath="RobotCellSignalLibrary/Digital" + direction.title(),
        )
        for key, val in dict(
            role=role, component_id="g", signal=role, status="simulation_only", address=f"%QX0.{i}"
        ).items():
            ET.SubElement(ET.SubElement(iface, "Attribute", Name=key), "Value").text = val
    aml = tmp_path / "cell.aml"
    ET.ElementTree(root).write(aml)
    profile = dict(
        mode="simulation_only",
        component_id="g",
        joint_id="full_finger",
        unit="deg",
        source="simulation test",
        open=20,
        close=70,
        tolerance=0.5,
        speed_per_s=360,
    )
    manifest = dict(
        placements=[dict(aml_id="g", body="tool")],
        joints=[
            dict(
                assembly="tool",
                status="active_preview",
                joint="finger",
                source_id="tool.dae#full_finger",
                type="revolute",
                mjcf_joint="finger",
            )
        ],
    )
    return aml, profile, manifest


def test_position_coverage_uses_device_and_source_id(source):
    _, _, manifest = source
    manifest["joints"].append(
        dict(assembly="tool", status="active_preview", joint="drive", source_id="tool.dae#full_drive")
    )
    fixed = SimpleNamespace(
        manifest=manifest, joints={"axis": dict(component_id="g", source_id="tool.dae#full_drive")}
    )

    def check(*labels):
        return position_checks(fixed, [dict(device="g", **label) for label in labels], {"g": "tool"})

    for label in (dict(alias="drive"), dict(joint="full_drive")):
        selected, other = check(label, dict(joint="full_finger"))
        assert len(selected) == 1 and other[0]["joint"] == "full_finger"
    with pytest.raises(ValueError, match="未全部覆盖"):
        check(dict(alias="finger"))
    with pytest.raises(ValueError, match="不存在"):
        check(dict(alias="drive"), dict(joint="bogus"))


@pytest.mark.parametrize(
    "changes",
    [
        dict(unit="mm"),
        dict(mode="confirmed"),
        dict(component_id="other"),
        dict(joint_id="finger"),
        dict(speed_per_s=float("nan")),
        dict(tolerance=25),
        dict(source=""),
    ],
)
def test_reject_inconsistent_profile(source, changes):
    aml, profile, manifest = source
    with pytest.raises(ValueError):
        resolve_gripper(aml, {**profile, **changes}, manifest)


@pytest.mark.parametrize(
    "old,new",
    [("%QX0.1", "%QX0.0"), ("DigitalOutput", "DigitalInput"), ("simulation_only", "confirmed")],
)
def test_reject_bad_channel(source, old, new):
    aml = source[0]
    aml.write_text(aml.read_text().replace(old, new, 1))
    with pytest.raises(ValueError):
        resolve_gripper(*source)


def test_real_joint_switches_interlock_and_hold(source):
    g = resolve_gripper(*source)
    model = mujoco.MjModel.from_xml_string("""<mujoco><worldbody>
      <body><joint name="finger" range="0 90" limited="true" ref="20"/><geom type="sphere" size=".01"/></body>
      <body><joint name="other" range="0 90" limited="true"/><geom type="sphere" size=".01"/></body>
    </worldbody></mujoco>""")
    with pytest.raises(ValueError, match="行程"):
        JointPlant(model, [], {**g, "close": 120})
    with pytest.raises(ValueError, match="同时"):
        JointPlant(
            model, [dict(id="j", joint="finger", native_range=list(model.jnt_range[0]), max_speed=1)], g
        )
    plant = JointPlant(model, [], g)
    close = dict(open=False, close=True)
    start = plant.data.qpos.copy()
    plant.step({}, False, 0.1, gripper_commands=close)
    for bad in (None, dict(open=True, close=True), dict(open=False, close=1)):
        with pytest.raises(ValueError):
            plant.step({}, True, 0.1, gripper_commands=bad)
    np.testing.assert_array_equal(plant.data.qpos, start)
    assert plant.gripper.switches(plant.data) == dict(opened=True, closed=False)
    plant.step({}, True, 0.05, gripper_commands=close)
    assert math.degrees(plant.data.qpos[0]) == pytest.approx(38)
    assert not any(plant.gripper.switches(plant.data).values())
    plant.step({}, True, 0.1, gripper_commands=dict(open=False, close=False))
    assert math.degrees(plant.data.qpos[0]) == pytest.approx(38)
    plant.step({}, True, 0.1, gripper_commands=close)
    assert plant.gripper.switches(plant.data) == dict(opened=False, closed=True)
    assert plant.data.qpos[1] == start[1]


def test_only_physical_feedback_may_pass_a_gripper_plan(source):
    binding = resolve_gripper(*source)
    fixed = FixedJointScene.__new__(FixedJointScene)
    fixed.document = dict(name="cell", reserved_bits=[p["address"] for p in binding["points"].values()])
    fixed.gripper = binding
    device = fixed.select_gripper("g")
    spec = dict(io_list=device["io_points"], acceptance=[], task_id="test")
    assert len({p["address"] for p in spec["io_list"]}) == 9
    inputs = dict(run=False, cycle_reset=False, cycle_start=False)
    plan = dict(
        version="1.0",
        task_id="test",
        intent="check switches",
        runtime=dict(backend="mujoco", startup_timeout_s=5),
        sampling=dict(scope="all_mapped", period_ms=20),
        timeout_s=5,
        initial_inputs=inputs.copy(),
        cleanup_inputs=inputs.copy(),
        actions=[dict(op="start_simulation"), dict(op="set", values=dict(run=True))],
        completion=dict(all=[dict(signal="cycle_done", equals=True)], settle_s=0.2),
        path_checks=[
            dict(
                id="PATH",
                desc="position switches",
                terminal=True,
                points=[
                    dict(values={}, tolerance={}, states=dict(opened=True, closed=False)),
                    dict(values={}, tolerance={}, states=dict(opened=False, closed=True)),
                ],
            )
        ],
    )
    fixed.validate_plan(plan, spec)
    # The separate runner reloads just the serialized spec, without a scene object.
    serialized = {
        **spec,
        "io_list": [
            {**p, "name": "d_tool_" + p["name"]} if p["name"] in ROLES else p for p in spec["io_list"]
        ],
    }
    waypoints = plan["path_checks"][0]["points"]
    for p in waypoints:
        p["states"] = {"d_tool_" + k: v for k, v in p["states"].items()}
    validate_test_plan(plan, serialized)
    plan["initial_inputs"]["d_tool_opened"] = True
    with pytest.raises(PlanError, match="禁止写"):
        validate_test_plan(plan, serialized)
    del plan["initial_inputs"]["d_tool_opened"]
    for p in waypoints:
        p["states"] = {k.removeprefix("d_tool_"): v for k, v in p["states"].items()}
    for name in ("closed", "opened"):
        plan["actions"][1]["values"][name] = True
        with pytest.raises(PlanError, match="禁止写"):
            fixed.validate_plan(plan, spec)
        del plan["actions"][1]["values"][name]
    plan["path_checks"][0]["points"][1]["states"] = dict(cycle_done=True)
    with pytest.raises(PlanError, match="实际到位"):
        fixed.validate_plan(plan, spec)

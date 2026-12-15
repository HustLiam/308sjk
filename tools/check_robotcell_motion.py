"""ST010 空载运动试验。复用已冻结的智能体程序和计划，只在本机临时 OpenPLC 中执行。"""

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "src/pipeline")]
from test_plan_runtime import evaluate_path_checks
from xml2st import convert

from agent.aml_parser import build_axes, build_io_list
from agent.device_scene import FixedJointScene, fixed_scene_binding, sha
from agent.pipeline import PLCGenerator
from agent.robotcell_handoff import require
from agent.test_plan import validate_test_plan
from runtime.joint_runtime import JointPlant
from tools.check_robotcell_plc import capture, load, save

SAMPLE = ROOT / "examples/robotcell/ST010_motion_plc"


def execution_plan(task):
    """Translate the frozen Deep Agent waypoints into the project's execution plan."""
    points = []
    feedback = [a["io"]["fb"] for a in task["axis_spec"]]
    roles = task["roles"]
    for w in task["waypoints"]:
        require(w["grip"] in ("opened", "closed"), "路点缺少夹指状态")
        points.append(
            dict(
                values=dict(zip(feedback, w["counts"], strict=True)),
                tolerance=dict.fromkeys(feedback, task["tolerance_count"]),
                states={roles[s]: w["grip"] == s for s in ("opened", "closed")},
            )
        )
    final = {"cycle_busy": False, "cycle_done": True, roles["open"]: False, roles["close"]: False}
    points[-1]["states"].update(final)
    done = [dict(signal=k, equals=v) for k, v in points[-1]["states"].items()]
    control = dict(run=False, cycle_reset=False, cycle_start=False)
    return dict(
        version="1.0",
        task_id="st010_motion",
        intent=task["task"],
        runtime=dict(backend="mujoco", startup_timeout_s=30),
        sampling=dict(scope="all_mapped", period_ms=10),
        timeout_s=task["timeout_s"],
        initial_inputs=control,
        cleanup_inputs=control.copy(),
        actions=[
            dict(op="start_simulation"),
            dict(op="wait", seconds=0.3),
            dict(op="set", values=dict(run=True)),
            dict(op="wait", seconds=task["enable_wait_ms"] / 1000),
            dict(
                op="pulse", signal="cycle_start", value=True, restore=False, duration_ms=task["pulse_ms"]
            ),
            dict(op="wait_until", timeout_s=task["timeout_s"] - 2, all=done),
        ],
        completion=dict(all=done, settle_s=task["hold_ms"] / 1000),
        path_checks=[dict(id="PATH", desc=task["acceptance"], terminal=True, points=points)],
    )


def frozen_inputs(sample=SAMPLE):
    task = json.loads(load(sample / "plan.json"))
    xml = sample / "plcopen.xml"
    text = load(xml)
    require(hashlib.sha256(text.encode()).hexdigest() == task["xml_sha256"], "XML 与冻结任务不符")
    ok, errors = PLCGenerator(None, no_cards=True).gate(text, task["io_list"])
    require(ok, str(errors))
    ok, st, errors = convert(xml)
    require(ok, str(errors))
    for item in task["io_list"]:
        if item["dir"] == "input":
            require(
                not re.search(r"\b" + re.escape(item["name"]) + r"\s*:=", st, re.I),
                "不允许写反馈或启动输入",
            )
    plan = execution_plan(task)
    spec = dict(task_id=plan["task_id"], io_list=task["io_list"], axes=task["axis_spec"], acceptance=[])
    require(task["axes"] == [a["axis"] for a in spec["axes"]], "轴编号顺序不符")
    require(len(set(task["axes"])) == 7 and len(set(task["roles"].values())) == 4, "设备控制接口不完整")
    require(
        all(
            w["counts"] != v["counts"] or w["grip"] != v["grip"]
            for w, v in zip(task["waypoints"], task["waypoints"][1:])
        ),
        "不能重复同一路点",
    )
    validate_test_plan(plan, spec)
    return task, plan, spec, st


def arrivals(task, plan, samples):
    """Check a continuous dwell, not a passing sample or the PLC target word."""
    cursor = 0
    visits = []
    for w, pt in zip(task["waypoints"], plan["path_checks"][0]["points"], strict=True):
        start = None
        for i in range(cursor, len(samples)):
            row = samples[i]
            at_target = all(abs(row[k] - v) <= pt["tolerance"][k] for k, v in pt["values"].items())
            at_target &= all(row[task["roles"][r]] == (r == w["grip"]) for r in ("opened", "closed"))
            if not at_target:
                start = None
                continue
            # Do not treat a gap between isolated samples as confirmed dwell.
            if i and row["t"] - samples[i - 1]["t"] > 0.1:
                start = None
            if start is None:
                start = i
            if row["t"] - samples[start]["t"] >= task["hold_ms"] / 1000:
                visits.append(
                    dict(
                        label=w["label"],
                        at_s=samples[start]["t"],
                        verified_s=row["t"],
                        index=i,
                        counts=[row[k] for k in pt["values"]],
                        grip=w["grip"],
                    )
                )
                cursor = i + 1
                break
        else:
            break
    return visits


def results(task, plan, samples):
    (result,) = evaluate_path_checks(plan, samples)
    visits = arrivals(task, plan, samples)
    result["visits"] = visits
    if len(visits) != len(task["waypoints"]):
        result["pass"] = False
        result["evidence"] = "未连续保持到位 " + task["waypoints"][len(visits)]["label"]
    else:
        # Audit every sample between consecutive visits, including the axes that must stay still.
        feedback = [a["io"]["fb"] for a in task["axis_spec"]]
        previous = task["waypoints"][0]["counts"]
        margin = task["tolerance_count"]
        start = 0
        for waypoint, visit in zip(task["waypoints"], visits, strict=True):
            target = waypoint["counts"]
            window = samples[start : visit["index"] + 1]
            for name, a, b in zip(feedback, previous, target, strict=True):
                values = [row[name] for row in window]
                if min(values) < min(a, b) - margin or max(values) > max(a, b) + margin:
                    result.update(
                        {"pass": False, "evidence": f"{visit['label']} 段出现超出目标区间的反馈 {name}"}
                    )
                    return result
            start = visit["index"] + 1
            previous = target
    return result


def inspect_motion(task, plan, plant, initial, frames, trace):
    g = plant.gripper
    names = task["roles"]
    joints = task["axes"]
    values = np.array([r["qpos"] for r in frames])
    active = [plant.axes[k][0] for k in joints]
    other = sorted(set(range(len(initial))) - set(active) - {g.address})
    measured = []
    for frame in frames:
        measured.append({**frame, **frame["position_feedback"]})
    plc = results(task, plan, trace)
    motion = results(task, plan, [r for r in measured if r["run"]])
    started = next((r["t"] for r in frames if r["cycle_start"]), None)
    pulses = sum(
        r["cycle_start"] and (not i or not trace[i - 1]["cycle_start"]) for i, r in enumerate(trace)
    )
    ctrl = all(not (r[names["open"]] and r[names["close"]]) for r in frames + trace)
    same = all(r[k] == v for r in frames for k, v in r["position_feedback"].items())
    switches = all(
        r[names[s]] == (abs(r["angle"] - g.config[goal]) <= g.config["tolerance"] + 1e-8)
        for r in frames
        for s, goal in (("opened", "open"), ("closed", "close"))
    )
    checks = dict(
        plc_path=plc["pass"],
        physical_path=motion["pass"],
        single_start=pulses == 1,
        before_start=started is not None
        and all(
            all(r[a["io"]["fb"]] == n for a, n in zip(task["axis_spec"], task["waypoints"][0]["counts"]))
            and not r[names["open"]]
            and not r[names["close"]]
            for r in frames
            if r["t"] < started
        ),
        position_readback=same,
        gripper_readback=switches,
        commands_exclusive=ctrl,
        busy=any(r["cycle_busy"] for r in trace),
        unchanged=bool(np.all(values[:, other] == initial[other])),
    )
    ranges = {}
    for idx, key in enumerate(joints):
        addr = active[idx]
        factor = 180 / math.pi if task["axis_spec"][idx]["type"] == "rotary_finite" else 1000
        data = values[:, addr] * factor
        ranges[key] = dict(
            unit="deg" if factor != 1000 else "mm",
            initial=initial[addr] * factor,
            minimum=float(min(data)),
            maximum=float(max(data)),
            final=float(data[-1]),
        )
    checks["all_axes_moved"] = all(r["maximum"] > r["minimum"] for r in ranges.values())
    checks["at_initial_counts"] = all(
        frames[-1]["position_feedback"][a["io"]["fb"]] == v
        for a, v in zip(task["axis_spec"], task["waypoints"][0]["counts"])
    )
    checks["all_commands_used"] = all(
        len({s[a["io"]["cmd"]] for s in trace if s["run"]}) > 1 for a in task["axis_spec"]
    ) and all(any(s[names[n]] for s in trace) for n in ("open", "close"))
    expected = []
    for w in task["waypoints"]:
        if not expected or expected[-1] != w["grip"]:
            expected.append(w["grip"])
    commands = [
        target
        for i, row in enumerate(frames)
        for role, target in (("open", "opened"), ("close", "closed"))
        if row[names[role]] and (not i or not frames[i - 1][names[role]])
    ]
    checks["gripper_sequence"] = commands == expected
    checks["ready_targets"] = all(
        r[a["io"]["cmd"]] == n
        for r in frames
        if r["run"] and started is not None and r["t"] < started
        for a, n in zip(task["axis_spec"], task["waypoints"][0]["counts"], strict=True)
    )
    checks["done_after_return"] = all(
        not r["cycle_done"]
        or all(r[key] == v for key, v in plan["path_checks"][0]["points"][-1]["states"].items())
        and all(
            r[a["io"]["fb"]] == n
            for a, n in zip(task["axis_spec"], task["waypoints"][-1]["counts"], strict=True)
        )
        for r in trace
    )
    base = np.asarray([row["robot_base_m"] for row in frames])
    (linear,) = [idx for idx, a in enumerate(task["axis_spec"]) if a["type"] == "linear"]
    rail = values[:, active[linear]]
    displacement = np.linalg.norm(base - base[0], axis=1)
    checks["base_follows_rail"] = bool(np.allclose(displacement, abs(rail - rail[0]), atol=1e-8, rtol=0))
    return dict(
        checks=checks,
        plc=plc,
        motion=motion,
        axis_motion=ranges,
        base_travel_mm=round(float(np.max(displacement) * 1000), 4),
        unchanged_joint_count=len(other),
        plc_samples=len(trace),
        plant_samples=len(frames),
        duration_s=next((r["t"] for r in trace if r["cycle_done"]), trace[-1]["t"])
        - next((r["t"] for r in trace if r["cycle_start"]), 0),
    )


def replay(aml, output, sample=SAMPLE):
    task, plan, spec, st = frozen_inputs(sample)
    require(sha(aml) == task["aml_sha256"], "需要与冻结任务匹配的原始 ST010 AML")
    binding = fixed_scene_binding(aml, aml.parent.parent.parent)
    require(binding and binding[0].parent == aml.parent, "场景目录不匹配")
    fixed = FixedJointScene(*binding)
    model = fixed.model
    device = fixed.select_gripper(task["component"], task["axes"])
    items, pending = build_io_list(device)
    require(
        not pending and items == spec["io_list"] and build_axes(device) == spec["axes"],
        "AML 与冻结任务接口不符",
    )
    fixed.validate_plan(plan, spec)
    scene = fixed.generate(spec)["scene"]
    require(
        scene["gripper"]["mode"] == "simulation_only" and len(scene["io_map"]) == 18, "仅供整站18点仿真"
    )
    require(
        task["roles"] == {k: p["name"] for k, p in scene["gripper"]["points"].items()}, "夹指信号不一致"
    )
    plant = JointPlant(model, scene["joints"], scene["gripper"])
    initial = plant.data.qpos.copy()
    require(
        [plant.feedback()[k] for k in task["axes"]]
        == task["waypoints"][0]["counts"]
        == task["waypoints"][-1]["counts"],
        "复位必须回到原始位置计数",
    )
    # Resolve the mounted robot base from AML instance IDs, independent of the MJCF body order.
    arm_ids = {j["component_id"] for j in scene["joints"] if j["unit"] == "degree"}
    (base,) = [p["body"] for p in fixed.manifest["placements"] if p["aml_id"] in arm_ids]

    def observe(data):
        actual = plant.feedback()
        return dict(
            position_feedback={j["fb"]: actual[j["id"]] for j in scene["joints"]},
            robot_base_m=data.body(base).xpos.tolist(),
        )

    trace, frames, execution, errors = capture(plant, scene, spec, plan, st, output, observe=observe)
    save(output / "test_plan.json", plan)
    save(output / "scene.spec.json", scene)
    report = dict(
        aml_sha256=task["aml_sha256"],
        xml_sha256=task["xml_sha256"],
        errors=errors,
        execution=execution["status"],
        passed=False,
    )
    if frames and trace:
        report.update(inspect_motion(task, plan, plant, initial, frames, trace))
        report["passed"] = bool(execution["pass"] and not errors and all(report["checks"].values()))
    save(output / "verdict.json", report)
    require(report["passed"], f"联调未通过，请查看 {output / 'verdict.json'}")
    print(
        "ST010 空载协同通过",
        len(report["plc"]["visits"]),
        "项到位，耗时",
        round(report["duration_s"], 3),
        "秒",
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--run", metavar="AML", type=Path, help="在本机临时 OpenPLC 容器内执行")
    cli.add_argument("-o", type=Path, help="存放采样及验收报告的新目录")
    args = cli.parse_args()
    if args.run:
        if not args.o:
            cli.error("运行时请指定新目录 -o")
        replay(args.run.resolve(), args.o.resolve())
    else:
        frozen_inputs()
        print("XML 与整站试验计划检查通过，未运行 PLC")

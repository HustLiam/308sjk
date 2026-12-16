"""用交付包给出的运动检查逐轴测试 AML、代码生成输入和 MuJoCo 位置反馈，全程离线。"""

import argparse
import json
import math
import sys
from pathlib import Path

import mujoco
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from agent.aml_parser import build_axes, build_io_list, parse_aml
from agent.device_scene import FixedJointScene, fixed_scene_binding, sha
from agent.pipeline import PLCGenerator
from agent.requirement import RequirementUnderstander
from agent.robotcell_handoff import require
from runtime.joint_runtime import JointPlant


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def check_motion(fixed, model, test, bodies):
    """Apply signed counts to the plant. Read feedback and body poses from MuJoCo."""
    choices = [
        j
        for j in fixed.joints.values()
        if j["component_id"] == test["device"]
        and (
            j["source_id"].split("#")[-1] == test["joint"]
            if "joint" in test
            else j["joint_label"] == test["alias"]
        )
    ]
    require(len(choices) == 1, "运动检查无法唯一定位到有位置接口的关节")
    j = choices[0]
    key = j["id"]
    delta = test["delta"] * (1000 if test["unit"] == "m" else 1)
    require(test["unit"] in (("mm", "m") if j["unit"] == "mm" else ("deg",)), "检查单位与关节不一致")
    plant = JointPlant(model, [j])
    joint = model.joint(j["joint"])
    adr = joint.qposadr[0]
    start = plant.data.qpos.copy()
    factor = 1000 if j["unit"] == "mm" else 180 / math.pi
    target = round((start[adr] * factor + delta) / j["per_count"])
    require(j["raw_range"][0] <= target <= j["raw_range"][1], "测试目标超出范围")

    def snapshot():
        return {
            cid: (plant.data.body(body).xpos.copy(), plant.data.body(body).xmat.copy())
            for cid, body in bodies.items()
        }

    before = snapshot()
    plant.step({key: target}, False, 0.01)
    require(np.array_equal(plant.data.qpos, start), "未使能时发生运动")
    for tick in range(1, 1001):
        plant.step({key: target}, True, 0.01)
        if plant.feedback()[key] == target:
            break
    actual = plant.feedback()[key]
    change = (plant.data.qpos[adr] - start[adr]) * factor
    require(actual == target and abs(change - delta) <= j["per_count"] / 2 + 1e-7, "反馈或位移不符")
    require(np.array_equal(np.delete(plant.data.qpos, adr), np.delete(start, adr)), "未选关节发生运动")
    after = snapshot()
    moved = {}
    for cid in test.get("follows", test.get("follow", [])):
        displacement = (after[cid][0] - before[cid][0]) * 1000
        rotation = before[cid][1].reshape(3, 3).T @ after[cid][1].reshape(3, 3)
        angle = math.degrees(math.acos(np.clip((np.trace(rotation) - 1) / 2, -1, 1)))
        if j["unit"] == "mm":
            require(
                abs(np.linalg.norm(displacement) - abs(change)) < 1e-5 and angle < 1e-4, "滑台随动不符"
            )
        else:
            require(abs(angle - abs(change)) < 1e-5, "末端随动不符")
        moved[cid] = {"world_delta_mm": displacement.round(6).tolist(), "angle_deg": round(angle, 6)}
    for cid in test["stationary"]:
        require(
            all(np.allclose(a, b, atol=1e-9, rtol=0) for a, b in zip(before[cid], after[cid])),
            "静止设备发生运动",
        )
    mujoco.mj_resetData(model, plant.data)
    mujoco.mj_forward(model, plant.data)
    require(np.allclose(start, plant.data.qpos, atol=1e-10, rtol=0), "复位不符")
    return {
        "check": test.get("id", test.get("name")),
        "axis": key,
        "cmd": j["cmd"],
        "fb": j["fb"],
        "target_count": target,
        "feedback_count": actual,
        "unit": j["unit"],
        "requested_delta": delta,
        "measured_delta": round(float(change), 7),
        "followed": moved,
        "stationary": test["stationary"],
        "reset": True,
        "steps": tick,
    }


def position_checks(fixed, checks, bodies):
    """Filter only known non-position joints. Never let a misspelled source masquerade as one."""
    by_body = {body: cid for cid, body in bodies.items()}
    known, aliases = set(), {}
    for j in fixed.manifest["joints"]:
        if j["status"] != "active_preview":
            continue
        owner = by_body[j["assembly"]]
        key = owner, j["source_id"].split("#")[-1]
        require(key not in known, "同一设备中的关节来源不唯一")
        known.add(key)
        aliases.setdefault((owner, j["joint"]), []).append(key)
    mapped = {(j["component_id"], j["source_id"].split("#")[-1]) for j in fixed.joints.values()}
    selected, other, covered = [], [], set()
    for test in checks:
        if "joint" in test:
            key = test["device"], test["joint"]
        else:
            choices = aliases.get((test["device"], test.get("alias")), [])
            require(len(choices) == 1, "运动检查的关节别名不存在或不唯一")
            key = choices[0]
        require(key in known, "检查引用了不存在的模型关节")
        if key in mapped:
            selected.append(test)
            covered.add(key)
        else:
            other.append({"id": test.get("id", test.get("name")), "device": key[0], "joint": key[1]})
    require(mapped and covered == mapped, "有位置接口的关节未全部覆盖")
    return selected, other


def check_gripper(fixed, model):
    """Probe each direction and its switch independently, without a PLC or a task program."""
    g = fixed.gripper
    require(g is not None, "请先通过 --gripper-profile 配置夹爪")
    device = fixed.bind_dialogue_selection(
        {
            "gripper": g["component_id"],
            "joints": [],
            "transport": None,
            "reference_only": {},
            "terminal_positions": [],
            "timing_requirements": [],
        },
        "核对夹爪开合接口",
        None,
    )
    result = RequirementUnderstander().understand("核对夹爪开合接口", device, task_id="gripper_io_check")
    spec = result["spec"]
    require(spec and not result["report"]["pending"], str(result["report"]))
    scene = fixed.generate(spec)["scene"]
    prompt = PLCGenerator(None, no_cards=True).build_messages(spec)[-1]["content"]
    require(
        len(scene["io_map"]) == 4
        and all(p["name"] in prompt and p["address"] in prompt for p in g["points"].values()),
        "代码生成输入缺夹爪信号或地址",
    )
    plant = JointPlant(model, scene["joints"], scene["gripper"])
    grip = plant.gripper
    start = plant.data.qpos.copy()
    adr = grip.address
    records = []
    for role, switch in (("open", "opened"), ("close", "closed"), ("open", "opened")):
        cmd = {"open": role == "open", "close": role == "close"}
        before = plant.data.qpos.copy()
        plant.step({}, False, 0.01, gripper_commands=cmd)
        require(np.array_equal(plant.data.qpos, before), "未使能时夹爪发生运动")
        for step in range(1, 10001):
            plant.step({}, True, 0.01, gripper_commands=cmd)
            actual = plant.data.qpos[adr] / grip.factor
            switches = grip.switches(plant.data)
            require(
                all(
                    value == (abs(actual - g[target]) <= g["tolerance"])
                    for target, value in (("open", switches["opened"]), ("close", switches["closed"]))
                ),
                "夹爪反馈与实际位置不符",
            )
            require(
                np.array_equal(np.delete(start, adr), np.delete(plant.data.qpos, adr)),
                "夹爪试验带动了其他关节",
            )
            if switches[switch]:
                break
        require(switches[switch], "夹爪在 100 秒仿真时间内未到位")
        records.append({"command": role, "position": float(actual), "steps": step, **switches})
    return {
        "joint": g["joint"],
        "unit": g["unit"],
        "mode": "simulation_only",
        "plc_executed": False,
        "checks": records,
    }


def verify(aml, main, *, position_only=False, gripper=False):
    pack = aml.parent
    report = load(pack / "build_report.json")
    require(report["main_sha256"] == sha(main) and report["aml_sha256"] == sha(aml), "输入版本不符")
    model, issues = parse_aml(aml)
    signals, pending = build_io_list(model)
    require(not issues and not pending and signals == load(pack / "io_list.json"), "I/O 回读不一致")
    binding = fixed_scene_binding(aml, pack.parent.parent)
    require(
        binding and binding[0].resolve().parent == pack.resolve(), "请将装配包放入项目的 scenes 子目录"
    )
    fixed = FixedJointScene(*binding)
    mj = fixed.model
    device = fixed.bind_dialogue_selection(
        {
            "joints": list(fixed.joints),
            "transport": None,
            "reference_only": {},
            "terminal_positions": [],
            "timing_requirements": [],
        },
        "核对交付包中的逐轴位置接口",
        None,
    )
    result = RequirementUnderstander().understand(
        "核对交付包中的逐轴位置接口", device, task_id="axis_io_check"
    )
    spec = result["spec"]
    require(spec and not result["report"]["pending"], str(result["report"]))
    scene = fixed.generate(spec)["scene"]
    prompts = PLCGenerator(None, no_cards=True).build_messages(spec)
    require("CSP" in prompts[0]["content"], "未选择位置控制程序生成入口")
    original = {p["name"]: p for p in signals}
    for entry in scene["io_map"]:
        name = entry["plc_var"]
        decl = original[name]
        require(
            entry["modbus"]["plc_addr"] == decl["address"]
            and entry["dir"] == decl["dir"]
            and name in prompts[-1]["content"]
            and decl["address"] in prompts[-1]["content"],
            "信号或地址丢失",
        )
    require(len(scene["io_map"]) == 2 * len(build_axes(model)), "轴信号数量不符")
    bodies = {r["aml_id"]: r["body"] for r in fixed.manifest["placements"] if r["body"]}
    checks = load(main.parent / "validation/motion_checks.json")["checks"]
    require(checks, "交付包未提供运动检查")
    unbound = []
    if position_only:
        checks, unbound = position_checks(fixed, checks, bodies)
    records = [check_motion(fixed, mj, t, bodies) for t in checks]
    return {
        "mode": "offline_csp_input_and_kinematics",
        "aml_sha256": sha(aml),
        "main_sha256": sha(main),
        "generator_input": "PLCGenerator.build_messages",
        "plc_executed": False,
        "signals": len(signals),
        "position_channels": len(scene["io_map"]),
        "axes": len(spec["axes"]),
        "checked_axes": sorted({r["axis"] for r in records}),
        "without_position_io": unbound,
        "gripper": check_gripper(fixed, mj) if gripper else None,
        "checks": records,
        "unbound_discrete": report["unbound_discrete"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("aml", type=Path)
    parser.add_argument("main", type=Path)
    parser.add_argument("-o", type=Path, required=True)
    parser.add_argument(
        "--position-only", action="store_true", help="逐轴检查全部位置接口，单列无位置接口的关节"
    )
    parser.add_argument("--gripper", action="store_true", help="另行离线检查夹爪开合指令及到位反馈")
    args = parser.parse_args()
    data = verify(
        args.aml.resolve(), args.main.resolve(), position_only=args.position_only, gripper=args.gripper
    )
    with args.o.open("x", encoding="utf8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2, allow_nan=False)
    print(f"代码生成输入含 {data['axes']} 个轴，{len(data['checks'])} 项运动检查通过")
    if data["gripper"]:
        print("夹爪开合指令与仿真位置反馈核对通过")

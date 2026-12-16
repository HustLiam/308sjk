"""Isolated assembly replay worker. Never connects to a configured PLC or calls an LLM."""
from pathlib import Path
import os
import re
import sys

from .assembly_plc import FILES, read, save, catalog, _JOB
from .config import PROJECT_ROOT
from .device_scene import FixedJointScene, fixed_scene_binding, sha


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sources(folder):
    state = read(folder / "web.json")
    require(_JOB.fullmatch(folder.name) and state["task"] == folder.name and state["status"] == "ready",
            "请选择已通过检查的 PLC 任务")
    xml = "checked_plcopen.xml" if state.get("offline_checked") else "plcopen.xml"
    names = [xml, "test_plan.json", "requirement_spec.json", "scene.spec.json"]
    files = {name: folder / FILES[name] for name in names}
    hashes = {name: sha(path) for name, path in files.items()}
    require(all(name in state["files"] and (not state.get("offline_checked") or
                state["file_hashes"].get(name) == hashes[name]) for name in names), "交付物版本不一致")
    require(sha(folder / "requirements/AmlDocument.aml") == state["scene"], "任务 AML 已变化")
    return state, files, hashes


def export_replay(folder, output, model=None):
    """Reconstruct geometry only from the recorded MuJoCo configurations, never from target points."""
    import mujoco
    import numpy as np
    from runtime.joint_runtime import load_model
    from .scene_agent.package_preview import display_mesh
    from .scene_agent.handoff_preview_mesh import _simplify, _targets
    from collections import Counter

    state, files, hashes = sources(folder)
    verdict = read(output / "verdict.json")
    require(verdict["hashes"] == hashes and verdict["scene"] == state["scene"] and
            verdict["task"] == folder.name, "回放文件不属于当前程序")
    frames = read(output / "frames.json")
    trace = read(output / "trace.json")
    scene = read(files["scene.spec.json"])
    require(frames and trace and read(output / "compile.json")["success"], "没有可回放的仿真采样")
    if model is None:
        model = load_model(scene["model_ref"])
    data = mujoco.MjData(model)
    axes, hand = scene["joints"], scene["gripper"]
    gripper = model.joint(hand["joint"]).id
    joints = [model.joint(j["joint"]).id for j in axes]
    asset_map = {j["component_id"]: "robot" if j["unit"] == "degree" else "rail" for j in axes}
    asset_map[hand["component_id"]] = "gripper"
    manifest = read(Path(scene["model_ref"]["model"]).parent / "import_manifest.json")
    owners = {p["body"]: asset_map[p["aml_id"]] for p in manifest["placements"] if p.get("aml_id") in asset_map}
    geoms, meshes, source_meshes = [], {}, {}
    # Keep the full model for the controller. Only reduce the triangles transferred to WebGL.
    counts = Counter(int(i) for i in model.geom_dataid if i >= 0)
    for mesh in counts:
        va, fa = model.mesh_vertadr[mesh], model.mesh_faceadr[mesh]
        source_meshes[mesh] = (model.mesh_vert[va:va+model.mesh_vertnum[mesh]].astype(float),
                               model.mesh_face[fa:fa+model.mesh_facenum[mesh]])
    targets = _targets(source_meshes, counts)
    url = f"/api/assembly-plc/playback?task={folder.name}&take={output.name}&file="
    for i in range(model.ngeom):
        body = int(model.geom_bodyid[i])
        while body and model.body(body).name not in owners:
            body = int(model.body_parentid[body])
        group = owners.get(model.body(body).name, "other")
        geom = dict(type=int(model.geom_type[i]), size=model.geom_size[i].tolist(),
                    color=model.geom_rgba[i].tolist(), component_id=group)
        if geom["type"] == int(mujoco.mjtGeom.mjGEOM_MESH):
            mesh = int(model.geom_dataid[i])
            key = str(mesh)
            geom["mesh_asset"] = key
            if key not in meshes:
                item = display_mesh(*_simplify(*source_meshes[mesh],targets[mesh]))
                name = "mesh_" + key + ".bin"
                (output / name).write_bytes(item["data"])
                meshes[key] = {"vertices": item["vertices"], "url": url+name}
        geoms.append(geom)
    # The plan clock starts once the loop has synchronised with the PLC.
    events = read(output / "execution.json")["events"]
    start = next(e["t"] for e in events if e["op"] == "start_simulation")
    origin = frames[0]["t"]
    delay = next((e["t"] for e in events if e["action"] == 1), start)
    times, anchors, angles, tip = [], [], [], []
    with (output / "poses.bin").open("wb") as out:
        for frame in frames:
            data.qpos[:] = frame["qpos"]
            mujoco.mj_forward(model, data)
            poses = np.column_stack((data.geom_xpos, data.geom_xmat))
            if not times:
                initial = poses.tolist()
            out.write(poses.astype("<f4").tobytes())
            times.append(round(frame["t"] - origin, 6))
            angles.append(round(frame["angle"], 3))
            tip.append(data.xanchor[gripper].tolist())
            anchors.extend(data.xanchor[k].copy() for k, axis in zip(joints, axes) if axis["unit"] == "degree")
            anchors.append(data.xanchor[gripper].copy())
    low, high = np.min(anchors,axis=0), np.max(anchors,axis=0)
    center = ((low+high)*.5).tolist()
    span = max(1.,float(np.max(high-low)) + 1.)
    save(output/"geometry.json",dict(center=center, span=span, geoms=geoms, mesh_assets=meshes, transforms=initial))
    def rising(name):
        return next((r["t"] for r in trace if r[name]), None)
    start_at, end_at = rising("cycle_start"), rising("cycle_done")
    cycle = round(end_at - start_at, 4) if None not in (start_at, end_at) and end_at >= start_at else None
    plan = read(files["test_plan.json"])
    playback = dict(times=times, angles=angles, tip=tip, center=center, span=span, geoms=len(geoms),
                    trace_offset=round(delay-origin, 6), duration=times[-1], cycle=cycle,
                    gripper={k:p["name"] for k,p in hand["points"].items()},
                    axes=[{k:j[k] for k in ("id","initial","unit","per_count","cmd","fb")} for j in axes],
                    plan=plan["path_checks"],trace=trace,verdict=verdict)
    save(output/"playback.json",playback)
    marker = output / "published.tmp"
    save(marker, dict(take=output.name, task=folder.name, hashes=hashes, passed=verdict["passed"]))
    os.replace(marker, folder/"playback.json")


def run(folder, output, progress=print):
    from tools.check_robotcell_plc import capture, build_channels, evaluate_path_checks, JointPlant
    from mujoco_verdict import evaluate
    from src.pipeline.xml2st import convert
    from .test_plan import validate_test_plan
    from .pipeline import PLCGenerator
    from .consistency_check import consistency_check

    state, files, hashes = sources(folder)
    xml, plan_path, spec_path, scene_path = files.values()
    plan, spec, scene = map(read, (plan_path, spec_path, scene_path))
    require(plan["task_id"] == spec["task_id"] == scene["scene_id"] == folder.name, "程序与测试计划不属于同一任务")
    require(spec.get("prog_id") == 4 and scene.get("backend") == "fixed_joint_mjcf_v1" and
            scene.get("gripper", {}).get("mode") == "simulation_only", "仅支持已绑定夹指的装配仿真")
    progress("核对程序、位置反馈和测试计划")
    ok, errors = PLCGenerator(None, no_cards=True).gate(xml.read_text(encoding="utf-8"), spec["io_list"])
    require(ok, str(errors)[:350])
    ok, st, errors = convert(xml)
    require(ok, str(errors)[:350])
    require(not re.search(r"[{}]|^\s*#|\b(?:EXTERNAL|PYTHON_EVAL|PYTHON_POLL)\b", st, re.I | re.M),
            "程序含不支持的外部调用或编译指令")
    require(re.search(r"\bprog_id\s+AT\s+%QW20\s*:\s*INT\b", st, re.I), "程序标识地址不符合隔离测试接口")
    for p in spec["io_list"]:
        if p["dir"] == "input":
            require(not re.search(r"\b" + re.escape(p["name"]) + r"\s*:=", st, re.I), "程序写入输入信号 " + p["name"])
    match = [s for s in catalog(PROJECT_ROOT) if s["id"] == state["scene"]]
    require(len(match) == 1, "本机缺少对应版本的 AML")
    aml = PROJECT_ROOT / "scenes" / match[0]["folder"] / "AmlDocument.aml"
    binding = fixed_scene_binding(aml, PROJECT_ROOT)
    require(binding and binding[0].parent == aml.parent, "本地场景未绑定")
    progress("载入 MuJoCo 装配模型")
    fixed = FixedJointScene(*binding)
    model = fixed.model
    device = fixed.select_gripper(scene["gripper"]["component_id"], [j["id"] for j in scene["joints"]])
    require(fixed.generate(spec)["scene"] == scene, "装配模型或映射已变化，请核对当前 AML")
    validate_test_plan(plan, spec)
    fixed.validate_plan(plan, spec)
    ok, errors = consistency_check(xml, spec["io_list"], io_map=scene["io_map"],
        device_model={"io_points": device["io_points"], "kinematics": {"axes": []}}, scene=scene)
    require(ok, str(errors)[:350])
    plant = JointPlant(model, scene["joints"], scene["gripper"])
    initial = plant.data.qpos.copy()

    def observe(data):
        feedback = plant.feedback()
        return {"position_feedback": {j["fb"]: feedback[j["id"]] for j in scene["joints"]}}

    progress("在本机临时 OpenPLC 容器编译并运行测试计划")
    trace, frames, execution, errors = capture(plant, scene, spec, plan, st, output, observe=observe)
    progress("核对实际反馈、路径和完成条件")
    require(hashes == sources(folder)[2], "运行中任务文件已改变")
    channels, _, _ = build_channels(spec, scene["io_map"])
    paths = evaluate_path_checks(plan, trace)
    criteria = evaluate(spec["acceptance"], trace, channels)
    if not frames or not trace:
        errors.append("未收到完整的运动或 PLC 采样")
    passed = bool(execution["pass"] and not errors and all(r["pass"] for r in paths + criteria))
    result = dict(task=folder.name, scene=state["scene"], station=match[0]["station"], hashes=hashes,
                  passed=passed, execution=execution["status"], errors=errors, paths=paths, criteria=criteria,
                  samples=len(trace), frame_count=len(frames), initial=initial.tolist())
    save(output / "verdict.json", result)
    if frames and trace:
        progress("根据关节采样生成三维回放")
        export_replay(folder, output, model)
    progress("核对完成" if passed else "测试未全部通过，已保留实际记录")
    return result


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), lambda s: print(s, flush=True))

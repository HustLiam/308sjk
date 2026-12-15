"""Offline ST010 draft: compare B and C at equal unquantized joint deltas.

Run from a gc checkout with the B MuJoCo dependencies. Reads an existing
B package and C scene. Saves an optional report only into a new file.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import sys
from contextlib import chdir

import mujoco as mj
import numpy as np

sys.path.insert(0, str(Path.cwd()))
from src.agent.scene_agent.handoff_motion import _kinematics, _read_main, load_devices


def distance(a, b):
    return float(np.linalg.norm(a - b) * 1000)


def angle(a, b):
    return float(np.degrees(np.arctan2(np.linalg.norm(np.cross(a, b)), a @ b)))


def orientation(a, b):
    relative = a.reshape(3, 3).T @ b.reshape(3, 3)
    return float(np.degrees(np.arccos(np.clip((np.trace(relative) - 1) / 2, -1, 1))))


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def compare(root, scene):
    assembly_hash = hashlib.sha256((root / "Main.dae").read_bytes()).hexdigest()
    if read(scene / "build_report.json")["main_sha256"] != assembly_hash:
        raise ValueError("The B and C assemblies do not match.")
    devices, ports, pairs = _read_main(root)
    _, nodes = load_devices(root, list(devices.values()))
    b_model, ids, drivers, _ = _kinematics(devices, nodes, ports, pairs)
    # MuJoCo on Windows may reject a non-ASCII absolute path even when
    # Python can read it. Resolve everything relative to the model directory.
    with chdir(scene):
        c_model = mj.MjModel.from_xml_path("robot_cell.xml")
    b, c = mj.MjData(b_model), mj.MjData(c_model)
    manifest = read(scene / "import_manifest.json")
    bodies = {r["aml_id"]: r["body"] for r in manifest["placements"]}
    names = {(r["assembly"], r["joint"]): r["mjcf_joint"] for r in manifest["joints"]}
    checks = read(root / "validation/motion_checks.json")["checks"]
    if len(checks) != 17 or len(drivers) != 17 or len(names) != 17:
        raise ValueError("Expected the full ST010 draft with 17 motion checks.")
    results = []
    covered = set()
    for row in checks:
        key = row["device"], row["joint"]
        covered.add(key)
        item, drive = drivers[key]
        name = names[bodies[key[0]], key[1]]
        bj, cj = b_model.joint(drive).id, c_model.joint(name).id
        bb, cb = ids[item], c_model.jnt_bodyid[cj]
        scale = {"mm": 1000, "deg": 180 / math.pi}[row["unit"]]
        for model, data in ((b_model, b), (c_model, c)):
            mj.mj_resetData(model, data)
            mj.mj_kinematics(model, data)
        q0 = float((b.joint(drive).qpos[0] - c.joint(name).qpos[0]) * scale)
        pos0 = distance(b.xpos[bb], c.xpos[cb])
        rot0 = orientation(b.xmat[bb], c.xmat[cb])
        axis = angle(b.xaxis[bj], c.xaxis[cj])
        anchor = None
        if row["unit"] == "deg":
            radial = np.cross(b.xanchor[bj] - c.xanchor[cj], b.xaxis[bj])
            anchor = float(np.linalg.norm(radial) * 1000)
        b.joint(drive).qpos[0] += row["delta"] / scale
        c.joint(name).qpos[0] += row["delta"] / scale
        mj.mj_kinematics(b_model, b)
        mj.mj_kinematics(c_model, c)
        follow = [distance(b.xpos[ids[k, None]], c.body(bodies[k]).xpos) for k in row["follows"]]
        pos = distance(b.xpos[bb], c.xpos[cb])
        rot = orientation(b.xmat[bb], c.xmat[cb])
        passed = (abs(q0) <= (0.01 if row["unit"] == "mm" else 0.001)
                  and max(pos0, pos, anchor or 0, *follow) <= 0.01 and max(rot0, rot, axis) <= 0.001)
        results.append(dict(check=row["id"], joint=key[1], role=devices[key[0]]["role"],
                            delta=row["delta"], unit=row["unit"], initial_delta=q0,
                            initial_position_diff_mm=pos0, initial_rotation_diff_deg=rot0,
                            axis_angle_deg=axis, axis_perp_mm=anchor, position_diff_mm=pos,
                            rotation_diff_deg=rot, max_follow_position_diff_mm=max(follow, default=None),
                            passed=passed))
        print(f"{row['id']} {devices[key[0]]['role']}: {pos:.9f} mm  {'PASS' if passed else 'FAIL'}")
    if covered != set(drivers):
        raise ValueError("Motion checks did not cover every joint exactly once.")
    return dict(mode="offline_unquantized_kinematics_only", main_sha256=assembly_hash,
                plc_executed=False, tolerance_mm=0.01, tolerance_deg=0.001,
                passed=sum(r["passed"] for r in results), results=results)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("package", type=Path)
    cli.add_argument("scene", type=Path)
    cli.add_argument("-o", type=Path)
    args = cli.parse_args()
    report = compare(args.package.resolve(), args.scene.resolve())
    print(f"{report['passed']}/17 passed")
    if args.o:
        with args.o.open("x", encoding="utf8") as stream:
            json.dump(report, stream, indent=2, ensure_ascii=False, allow_nan=False)
    sys.exit(report["passed"] != 17)

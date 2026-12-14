"""从 A、B 交付包和逐轴仿真 I/O 构建可由 lx 读取的装配 AML 与 MuJoCo 场景。"""

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from agent.aml_io import publish
from agent.aml_parser import build_axes, build_io_list, parse_aml
from agent.device_scene import FixedJointScene, fixed_scene_binding, sha
from agent.robotcell_handoff import require, write_assembly
from runtime.joint_runtime import JointPlant, asset_digest
from tools.import_aml_robotcell import Preview


def save(path, payload):
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf8"
    )


def build(main, schema, output, io_list=None, virtual_speed=4000, gripper_profile=None):
    """Stage under a temporary scene root to exercise the real binding lookup before publishing."""
    main = main.resolve()
    output = output.resolve()
    require(not output.exists(), f"输出目录已存在 {output}")
    require(not output.is_relative_to(main.parent), "输出目录不能位于交付包中")
    require(0 < virtual_speed <= 100000, "虚拟速度必须在 0 至 100000 千分位/秒之间")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".build-") as tmp:
        root = Path(tmp)
        assembly = write_assembly(main, schema, root / "assembly")
        folder = root / "scenes" / "robotcell"
        inputs = json.loads(io_list.read_text(encoding="utf-8-sig")) if io_list else None
        grip = json.loads(gripper_profile.read_text(encoding="utf-8-sig")) if gripper_profile else None
        report = publish(
            assembly, main, folder, simulate=True, robot_mode="axis", io_list=inputs, gripper=grip
        )
        aml = folder / assembly.name
        model, problems = parse_aml(aml)
        require(not problems, str(problems))
        axes = build_axes(model)
        require(axes, "没有可用于仿真的成对位置通道")
        save(folder / "device_model.json", model)
        # Release the parsed DAE trees and arrays before MuJoCo compiles the same meshes.
        try:
            Preview(folder, folder).build()
        finally:
            Preview.geometry.cache_clear()
            Preview.color.cache_clear()
            Preview.document.cache_clear()
        manifest = folder / "import_manifest.json"
        preview = json.loads(manifest.read_text(encoding="utf8"))
        mounts = preview["aml_attachment_links"]
        require(
            len(mounts) == report["links"] and all(m["status"] == "mounted" for m in mounts),
            "存在未正确安装的部件，请核对端口和随动关系",
        )
        mjcf = folder / "robot_cell.xml"
        config = {
            "version": 1,
            "name": model["devices"][0]["name"],
            "robotcell_io": True,
            "aml_sha256": sha(aml),
            "mjcf": mjcf.name,
            "model_sha256": sha(mjcf),
            "joint_manifest": manifest.name,
            "manifest_sha256": sha(manifest),
            "assets_sha256": asset_digest(mjcf),
            "virtual_speed_per_s": virtual_speed,
        }
        save(folder / "device.binding.json", config)
        fixed = FixedJointScene(*fixed_scene_binding(aml, root))
        scene_model = fixed.model
        require(len(fixed.joints) == len(axes), "回读轴数不一致")
        names = set()
        for axis in axes:
            device = fixed.select_ids([axis["axis"]])
            active = build_axes(device)[0]
            require(active["io"] == axis["io"], "生成器与 AML 的关节信号不一致")
            items, pending = build_io_list(device)
            require(not pending, str(pending))
            fixed.generate({"task_id": "interface_check", "io_list": items})
            names.update(active["io"].values())
            plant = JointPlant(scene_model, fixed.selected)
            require(
                plant.feedback() == {axis["axis"]: fixed.selected[0]["initial"]}, "初始位置回读不一致"
            )
        position_count = len(names)
        if grip is not None:
            device = fixed.select_gripper(grip["component_id"], list(fixed.joints))
            items, pending = build_io_list(device)
            require(not pending, str(pending))
            selected = fixed.generate({"task_id": "verify_simulated_gripper", "io_list": items})["scene"]
            require(len({p["address"] for p in items}) == len(items), "夹爪与其他变量地址冲突")
            JointPlant(scene_model, selected["joints"], selected["gripper"])
            names.update(p["name"] for p in fixed.gripper["points"].values())
            save(folder / "gripper_binding.json", fixed.gripper)
        summary = {
            "mode": "simulation_only",
            "main_sha256": sha(main),
            "aml_sha256": sha(aml),
            "input_io_sha256": sha(io_list) if io_list else None,
            "dae_count": len(list(folder.rglob("*.dae"))),
            "xsd": report["xsd"],
            "signals": len(report["points"]),
            "links": len(mounts),
            "model_joints": scene_model.njnt,
            "axes": len(axes),
            "position_signals": position_count,
            "gripper_signals": len(names) - position_count,
            "notes": report["notes"],
            "unbound_discrete": [p["name"] for p in report["points"] if p["name"] not in names],
        }
        save(folder / "build_report.json", summary)
        folder.rename(output)
    return summary


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("main", type=Path, help="交付包的 Main.dae")
    cli.add_argument(
        "-o", "--output", type=Path, required=True, help="新目录，放在 scenes 下即可被 lx 自动发现"
    )
    cli.add_argument("--io-list", type=Path, help="复用已有逐轴仿真 io_list.json，省略时按设备类型生成")
    cli.add_argument("--gripper-profile", type=Path, help="可选的单关节夹爪试验配置，仅用于仿真")
    cli.add_argument("--schema", type=Path, default=ROOT / "AML_RobotCell_en/CAEX_ClassModel_V2.15.xsd")
    cli.add_argument("--virtual-speed", type=float, default=4000, help="仿真关节速度上限，行程千分位/秒")
    args = cli.parse_args()
    try:
        result = build(
            args.main, args.schema, args.output, args.io_list, args.virtual_speed, args.gripper_profile
        )
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
        cli.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

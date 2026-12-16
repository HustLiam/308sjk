"""Offline RobotCell v1 -> CAEX/IO -> pinned scene -> signed-count feedback."""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]

from agent.aml_io import publish
from agent.aml_parser import build_axes, build_io_list, parse_aml
from agent.device_scene import FixedJointScene, fixed_scene_binding, sha
from agent.robotcell_handoff import PROFILE, read_assembly, write_assembly
from runtime.joint_runtime import JointPlant, asset_digest


@pytest.fixture
def handoff(tmp_path):
    lib = tmp_path / "dae_lib"
    lib.mkdir()
    (lib / "slide.dae").write_text(
        '<COLLADA><node id="base"/><joint id="move" name="Slide"><prismatic/></joint></COLLADA>'
    )
    main = tmp_path / "Main.dae"
    main.write_text("""<COLLADA xmlns:r="urn:308sjk:robotcell:assembly:1">
      <asset><unit meter="1"/><up_axis>Z_UP</up_axis></asset>
      <library_visual_scenes><visual_scene id="s"><node id="root"><node id="device">
        <matrix>1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1</matrix>
        <instance_node url="dae_lib/slide.dae#base"/>
      </node></node></visual_scene></library_visual_scenes>
      <scene><instance_visual_scene url="#s"/></scene>
      <extra><technique profile="RobotCell"><r:assembly version="1" station_id="st" name="Fixture" node="root">
       <r:device node="device" id="0001" name="Slide" role="rail" parent_id="st" uri="dae_lib/slide.dae#base"/>
       <r:joint device="0001" id="move" source_file="dae_lib/slide.dae" kind="prismatic" unit="mm"
                limits="-120.00000000000001 40" q_init="-25"/>
      </r:assembly></technique></extra></COLLADA>""")
    schema = tmp_path / "test.xsd"
    schema.write_text(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:element name="CAEXFile"/></xs:schema>'
    )
    return main, schema


@pytest.mark.parametrize(
    "role, expected", [("LinearAxis", "track"), ("Robot", "robot"), ("Gripper", "gripper")]
)
def test_step_layout_roles_match_reference_templates(handoff, role, expected):
    main, _ = handoff
    main.write_text(main.read_text().replace('role="rail"', f'role="{role}"'))
    device = read_assembly(main).find(f"{PROFILE}instances/{PROFILE}instance[@instanceId='0001']")
    assert device.get("kind") == expected


def test_manifest_prevents_mixed_versions(tmp_path, handoff):
    main, schema = handoff
    (tmp_path / "validation").mkdir()
    (tmp_path / "validation/source_manifest.json").write_text(
        json.dumps({"files": {"Main.dae": "stale"}})
    )
    with pytest.raises(ValueError, match="清单"):
        write_assembly(main, schema, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_signed_position_channels_end_to_end(tmp_path, handoff):
    main, schema = handoff
    aml = write_assembly(main, schema, tmp_path / "draft")
    scene = tmp_path / "scenes" / "test"
    publish(aml, main, scene, simulate=True, robot_mode="axis")
    final = scene / aml.name
    parsed, errors = parse_aml(final)
    assert not errors
    assert build_axes(parsed)[0]["stroke"] == [-120, 40]
    mjcf = scene / "model.xml"
    mjcf.write_text("""<mujoco><worldbody><body name="base">
      <joint name="guide" type="slide" axis="1 0 0" range="-.12 .04" ref="-.025"/>
      <geom type="sphere" size=".01"/></body></worldbody></mujoco>""")
    manifest = scene / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "source_sha256": sha(final),
                "placements": [{"body": "base", "aml_id": "0001", "aml_path": "Fixture/Slide"}],
                "joints": [
                    {
                        "assembly": "base",
                        "mjcf_joint": "guide",
                        "source_id": "dae_lib/slide.dae#move",
                        "joint": "Slide",
                        "status": "active_preview",
                    }
                ],
            }
        )
    )
    config = {
        "name": "Fixture",
        "robotcell_io": True,
        "aml_sha256": sha(final),
        "mjcf": mjcf.name,
        "model_sha256": sha(mjcf),
        "joint_manifest": manifest.name,
        "manifest_sha256": sha(manifest),
        "assets_sha256": asset_digest(mjcf),
        "virtual_speed_per_s": 4000,
    }
    (scene / "device.binding.json").write_text(json.dumps(config))
    fixed = FixedJointScene(*fixed_scene_binding(final, tmp_path))
    model = fixed.model
    fixed.select_ids(["j001"])
    fixed.bind_terminal_positions(
        [{"joint": "j001", "mode": "relative_initial", "value": -10, "unit": "mm", "tolerance": 0.1}]
    )
    assert fixed.terminal_positions[0]["center"] == pytest.approx(-3500)
    spec = {"task_id": "offline", "io_list": build_io_list(fixed.device_model())[0]}
    result = fixed.generate(spec)["scene"]
    assert [p["modbus"]["plc_addr"] for p in result["io_map"]] == ["%QW1", "%QW0"]
    plant = JointPlant(model, result["joints"])
    assert plant.feedback() == {"j001": -2500}
    plant.step({"j001": -3500}, False, 0.1)
    assert plant.feedback() == {"j001": -2500}
    plant.step({"j001": -3500}, True, 0.1)
    assert plant.data.qpos[0] == pytest.approx(-0.035)
    assert plant.feedback() == {"j001": -3500}
    manifest.write_text(manifest.read_text() + " ")
    with pytest.raises(ValueError, match="关节清单"):
        FixedJointScene(*fixed_scene_binding(final, tmp_path))

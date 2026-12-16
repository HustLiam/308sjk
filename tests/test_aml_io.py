"""Exercise the review boundary and round-trip the lx reader without site hardware."""

import json
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from agent.aml_io import (
    REVIEW_HEADER,
    _apply_sheet,
    _prepare,
    propose,
    publish,
    read_tags,
    suggest_tags,
)
from agent.aml_parser import build_axes, build_io_list, parse_aml


@pytest.fixture
def assembly(tmp_path):
    aml = tmp_path / "AmlDocument.aml"
    main = tmp_path / "Main.dae"
    aml.write_text(
        """<CAEXFile SchemaVersion="2.15" FileName="AmlDocument.aml"
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="test.xsd">
    <InstanceHierarchy Name="Plant"><InternalElement ID="station" Name="Workcell">
      <InternalElement ID="arm" Name="Robot">
        <ExternalInterface Name="Representation" RefBaseClassPath="Lib/COLLADAInterface">
          <Attribute Name="refURI"><Value>r.dae</Value></Attribute>
        </ExternalInterface>
        <ExternalInterface ID="flange" Name="Tool" RefBaseClassPath="Lib/AttachmentInterface"/>
      </InternalElement>
      <InternalElement ID="tool" Name="Gripper">
        <ExternalInterface Name="Representation" RefBaseClassPath="Lib/COLLADAInterface">
          <Attribute Name="refURI"><Value>g.dae</Value></Attribute>
        </ExternalInterface>
        <ExternalInterface ID="base" Name="Mount" RefBaseClassPath="Lib/AttachmentInterface"/>
      </InternalElement>
      <InternalLink Name="Mount" RefPartnerSideA="[arm]:[Tool]" RefPartnerSideB="[tool]:[Mount]"/>
    </InternalElement></InstanceHierarchy></CAEXFile>""",
        encoding="utf8",
    )
    main.write_text(
        """<COLLADA xmlns:r="urn:robotcell:assembly:0.1"><extra><technique profile="RobotCell">
    <r:assembly version="0.1"><r:instances>
    <r:instance kind="robot" name="Robot" instanceId="arm" modelURI="r.dae"/>
    <r:instance kind="gripper" name="Gripper" instanceId="tool" modelURI="g.dae"/>
    </r:instances><r:motionBindings>
    <r:binding instanceId="arm" joint="r.dae#joint1" alias="J1" type="hinge" unit="deg" lower="-350" upper="350"/>
    </r:motionBindings></r:assembly></technique></extra></COLLADA>""",
        encoding="utf8",
    )
    for name in ("r", "g"):
        (tmp_path / f"{name}.dae").write_text('<COLLADA><joint id="joint1"/></COLLADA>')
    # This synthetic fixture tests round-trip behavior only. ST010 uses the real CAEX schema.
    (tmp_path / "test.xsd").write_text(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:element name="CAEXFile"/></xs:schema>'
    )
    return aml, main


def test_caex_endpoint_references(assembly):
    aml, _ = assembly
    model, problems = parse_aml(aml)
    assert not problems
    assert model["topology"]["links"] == [
        {"name": "Mount", "a": "Plant/Workcell/Robot#Tool", "b": "Plant/Workcell/Gripper#Mount"}
    ]
    ambiguous = aml.read_text().replace('Name="Representation"', 'Name="Tool"', 1)
    model, problems = parse_aml(ambiguous)
    assert problems and not model["topology"]["links"]


def test_draft_has_no_addresses_and_cannot_publish_pending(assembly, tmp_path):
    draft = propose(*assembly)
    assert len(draft["points"]) == 9
    assert all(x["status"] == "pending" and not x["field_address"] for x in draft["points"])
    with pytest.raises(ValueError, match="待确认"):
        publish(*assembly, tmp_path / "result", review=draft)
    assert not (tmp_path / "result").exists()


def test_simulated_binding_and_roundtrip(assembly, tmp_path):
    aml, _ = assembly
    out = tmp_path / "sim"
    saved = aml.read_bytes()
    report = publish(*assembly, out, simulate=True, robot_mode="axis")
    assert saved == aml.read_bytes()
    assert report["links"] == 1
    assert len(report["points"]) == 6
    assert all(x["status"] == "simulation_only" and not x["field_address"] for x in report["points"])
    assert report["points"][0]["range"] == [-3500, 3500]
    model, problems = parse_aml(out / aml.name)
    items, pending = build_io_list(model)
    assert not (problems or pending)
    assert items == json.loads((out / "io_list.json").read_text(encoding="utf8"))
    assert (out / "r.dae").read_bytes() == (tmp_path / "r.dae").read_bytes()
    assert (out / "test.xsd").exists()
    with pytest.raises(ValueError, match="已存在"):
        publish(*assembly, out, simulate=True)


def review_ready(assembly, **kwargs):
    result = propose(*assembly, **kwargs)
    for point in result["points"]:
        point["status"] = "omit"
    selected = next(x for x in result["points"] if x["role"] == "ready")
    selected.update(status="confirmed", source="test fixture", field_address="%I1.0", valid_value="1")
    return result, selected


def test_tags_keep_actual_input_separate(assembly, tmp_path):
    tags = tmp_path / "tags.csv"
    tags.write_text(
        "Name,Data Type,Logical Address,Comment\nRobotReady,Bool,%I1.0,ready\n", encoding="utf8"
    )
    review, point = review_ready(assembly, tags=tags)
    point.update(field_tag="RobotReady", field_address="")
    report = publish(*assembly, tmp_path / "out", review=review, tags=tags)
    assert report["mode"] == "reviewed_mapping"
    assert report["points"][0]["field_address"] == "%I1.0"
    model, problems = parse_aml(tmp_path / "out" / assembly[0].name)
    assert not problems
    assert model["io_points"][0]["address"] == "%QX0.0"
    assert model["io_points"][0]["dir"] == "input"
    doc = ET.parse(tmp_path / "out" / assembly[0].name)
    assert doc.findtext(".//Attribute[@Name='field_address']/Value") == "%I1.0"
    tags.write_text(tags.read_text().replace("%I1.0", "%I1.1"))
    with pytest.raises(ValueError, match="版本"):
        publish(*assembly, tmp_path / "changed", review=review, tags=tags)


def test_field_crosscheck(assembly):
    review, row = review_ready(assembly)
    row.update(field_address="%Q0.0")
    with pytest.raises(ValueError, match="方向"):
        _prepare(review, propose(*assembly), False, {})
    row.update(field_address="%I1.0")
    fault = next(x for x in review["points"] if x["role"] == "fault")
    fault.update(status="confirmed", field_address="%IX1.0", source="test", valid_value="1")
    with pytest.raises(ValueError, match="重叠"):
        _prepare(review, propose(*assembly), False, {})
    job = next(x for x in review["points"] if x["role"] == "job")
    job.update(status="confirmed", field_address="%QW0", source="test", valid_value="job", range=[0, 42])
    start = next(x for x in review["points"] if x["role"] == "start")
    start.update(status="confirmed", field_address="%Q1.5", source="test", valid_value="1")
    with pytest.raises(ValueError, match="重叠"):
        _prepare(review, propose(*assembly), False, {})


def test_axis_feedback_is_required(assembly):
    review = propose(*assembly, robot_mode="axis")
    for row in review["points"]:
        row["status"] = "omit"
    review["points"][0].update(
        status="confirmed",
        source="test",
        valid_value="counts",
        unit="deg",
        range=[-32000, 32000],
        per_count=0.1,
        field_address="%QW2",
    )
    with pytest.raises(ValueError, match="不成对"):
        _prepare(review, propose(*assembly, robot_mode="axis"), False, {})


def test_agent_suggestions_never_approve(assembly, tmp_path):
    class FakeClient:
        def chat_completions(self, payload):
            return {"choices": [{"message": {"content": json.dumps([[candidate, self.tag, "ready"]])}}]}

    tags = tmp_path / "tags.csv"
    tags.write_text("Name,Data Type,Logical Address\nRobotReady,Bool,%I1.0\n")
    draft = propose(*assembly, tags=tags)
    ready = next(x for x in draft["points"] if x["role"] == "ready")
    candidate = ready["name"]
    client = FakeClient()
    client.tag = "unknown"
    with pytest.raises(ValueError, match="未知"):
        suggest_tags(draft, client, "mock")
    client.tag = "RobotReady"
    suggest_tags(draft, client, "mock")
    assert ready["field_tag"] == "RobotReady" and ready["status"] == "pending"
    assert not ready["field_address"]


def test_duplicate_tags_are_rejected(tmp_path):
    tags = tmp_path / "tags.csv"
    tags.write_text("Name,Data Type,Logical Address\nA,Bool,%I1.0\na,Bool,%I1.1\n")
    with pytest.raises(ValueError, match="重复"):
        read_tags(tags)


def test_xlsx_import_uses_tag_sheet_and_preserves_pending(tmp_path, assembly):
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.create_sheet("PLCTags")
    sheet.append(["Name", "Data Type", "Logical Address", "Comment"])
    sheet.append(["d_robot_ready", "Bool", "%I3.2", "来自测试夹具"])
    tags = tmp_path / "test_tags.xlsx"
    book.save(tags)
    book.close()
    draft = propose(*assembly, tags=tags)
    point = next(row for row in draft["points"] if row["role"] == "ready")
    assert point["field_tag"] == "d_robot_ready"
    assert point["status"] == "pending"
    assert draft["available_tags"][0]["address"] == "%I3.2"


def test_review_rejects_wrong_owner_and_missing_candidate(assembly):
    draft, point = review_ready(assembly)
    point["component_id"] = "tool"
    with pytest.raises(ValueError, match="component_id"):
        _prepare(draft, propose(*assembly), False, {})
    draft, _ = review_ready(assembly)
    draft["points"].pop()
    with pytest.raises(ValueError, match="缺少候选行"):
        _prepare(draft, propose(*assembly), False, {})


def test_missing_resource_does_not_leave_partial_package(assembly, tmp_path):
    (tmp_path / "g.dae").unlink()
    with pytest.raises(ValueError, match="引用文件缺失"):
        publish(*assembly, tmp_path / "out", simulate=True)
    assert not (tmp_path / "out").exists()


def review_rows(draft):
    for point in reversed(draft["points"]):
        ready = point["role"] == "ready"
        yield (
            point["signal"],
            "输入" if point["dir"] == "input" else "输出",
            point["type"],
            "已确认" if ready else "不使用",
            "RobotReady" if ready else None,
            "%I1.0" if ready else None,
            0 if ready else None,
            "test" if ready else None,
            None,
            None,
            None,
            None,
            point["candidate_id"],
        )


def test_worksheet_keys_are_order_independent_and_allow_active_low(assembly, tmp_path):
    draft = propose(*assembly)
    review = _apply_sheet(iter([REVIEW_HEADER, *review_rows(draft)]), draft)
    audit = publish(*assembly, tmp_path / "out", review=review)
    assert len(audit["points"]) == 1 and len(audit["omitted"]) == 8
    assert audit["points"][0]["valid_value"] == "0"
    assert audit["points"][0]["field_tag"] == "RobotReady"
    assert audit["points"][0]["field_address"] == "%I1.0"


@pytest.mark.parametrize("issue", ("mismatch", "duplicate", "deleted", "formula"))
def test_sheet_invalid_edits(assembly, issue):
    draft = propose(*assembly)
    rows = [REVIEW_HEADER, *review_rows(draft)]
    if issue == "mismatch":
        rows[1] = ("other", *rows[1][1:])
    elif issue == "duplicate":
        rows.append(rows[1])
    elif issue == "deleted":
        rows.pop()
    else:
        rows[1] = (*rows[1][:6], "=A1", *rows[1][7:])
    with pytest.raises(ValueError, match="核对表"):
        _apply_sheet(iter(rows), draft)


def test_review_with_export_needs_real_tag_even_with_address(assembly, tmp_path):
    tags = tmp_path / "tags.csv"
    tags.write_text("Name,Data Type,Logical Address\nRobotReady,Bool,%I1.0\n")
    review, _ = review_ready(assembly, tags=tags)
    with pytest.raises(ValueError, match="缺少现场变量名"):
        publish(*assembly, tmp_path / "out", review=review, tags=tags)


def test_direct_axis_mapping_is_recovered_from_aml(assembly, tmp_path):
    out = tmp_path / "axes"
    publish(*assembly, out, simulate=True, robot_mode="axis")
    channels = []
    model, problems = parse_aml(out / assembly[0].name, position_channels=channels)
    assert not problems and len(channels) == 1
    (axis,) = build_axes(model)
    assert axis["stroke"] == [-350, 350] and axis["unit"] == "deg"
    assert axis["io"] == {"cmd": "d_robot_1_target", "fb": "d_robot_1_actual"}
    assert channels[0]["source_id"] == "r.dae#joint1"
    assert channels[0]["component_id"] == "arm"
    assert channels[0]["per_count"] == 0.1
    items, pending = build_io_list(model)
    assert not pending
    items[0]["address"] = "%QW95"
    publish(*assembly, tmp_path / "copy", simulate=True, robot_mode="axis", io_list=items[::-1])
    updated = []
    _, errors = parse_aml(tmp_path / "copy" / assembly[0].name, position_channels=updated)
    assert not errors and updated[0]["cmd_addr"] == 95
    items[0]["address"] = items[1]["address"]
    with pytest.raises(ValueError, match="冲突"):
        publish(*assembly, tmp_path / "conflict", simulate=True, robot_mode="axis", io_list=items)
    items[0]["address"] = "%QW20"
    with pytest.raises(ValueError, match="已保留"):
        publish(*assembly, tmp_path / "reserved", simulate=True, robot_mode="axis", io_list=items)


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("per_count", "0.2"),
        ("component_id", "other"),
        ("source_id", "wrong#joint"),
        ("role", "target"),
        ("unit", "mm"),
        ("range_max", "8500"),
    ],
)
def test_reject_broken_axis_binding(assembly, tmp_path, field, bad_value):
    publish(*assembly, tmp_path / "out", simulate=True, robot_mode="axis")
    doc = ET.parse(tmp_path / "out" / assembly[0].name)
    doc.find(
        f".//ExternalInterface[@Name='d_robot_1_actual']/Attribute[@Name='{field}']/Value"
    ).text = bad_value
    model, problems = parse_aml(ET.tostring(doc.getroot(), encoding="unicode"))
    assert problems and not build_axes(model)


def test_instance_id_separates_shared_dae_joint(assembly, tmp_path):
    import copy

    publish(*assembly, tmp_path / "out", simulate=True, robot_mode="axis")
    doc = ET.parse(tmp_path / "out" / assembly[0].name)
    arm = copy.deepcopy(doc.find(".//InternalElement[@ID='arm']"))
    arm.attrib.update(ID="other", Name="OtherArm")
    for iface in arm.findall("ExternalInterface"):
        iface.attrib.pop("ID", None)
        if iface.get("Name", "").startswith("d_robot"):
            iface.set("Name", iface.get("Name").replace("robot", "other"))
            iface.find("Attribute[@Name='component_id']/Value").text = "other"
            address = iface.find("Attribute[@Name='address']/Value")
            address.text = "%QW" + str(int(address.text[3:]) + 10)
    doc.find(".//InternalElement[@ID='station']").append(arm)
    model, problems = parse_aml(ET.tostring(doc.getroot(), encoding="unicode"))
    assert not problems
    assert [a["io"]["fb"] for a in build_axes(model)] == ["d_robot_1_actual", "d_other_1_actual"]

"""Opt-in, single-joint virtual gripper. The four variables come from the assembled AML."""

import math
import re
import xml.etree.ElementTree as ET

from .robotcell_handoff import require

ROLES = {"open": "output", "close": "output", "opened": "input", "closed": "input"}


def spec_switches(points):
    """Recover the complete RobotCell four-bit interface in spec-only plan checks.

    The spec does not contain the CAEX role attribute. Only the C publisher's
    complete d_<device>_<role> set qualifies. Never infer a mechanical joint.
    """
    switches = set()
    for name in points:
        if not (name.startswith("d_") and name.endswith("_opened")):
            continue
        prefix = name.removesuffix("_opened")
        group = {role: points.get(f"{prefix}_{role}", {}) for role in ROLES}
        if all(p.get("dir") == ROLES[r] and p.get("type") == "BOOL" for r, p in group.items()):
            switches.update(group[r]["name"] for r in ("opened", "closed"))
    return switches


def resolve_gripper(aml, profile, manifest):
    require(
        profile.get("mode") == "simulation_only"
        and isinstance(profile.get("source"), str)
        and profile["source"].strip(),
        "夹爪仿真配置必须给出来源并标记 simulation_only",
    )
    cid = profile["component_id"]
    owners = [x for x in ET.parse(aml).iter("InternalElement") if x.get("ID") == cid]
    bodies = [p["body"] for p in manifest["placements"] if p["aml_id"] == cid and p["body"]]
    require(len(owners) == len(bodies) == 1, "夹爪设备编号不存在或不唯一")
    owner, body = owners[0], bodies[0]
    require(
        len(owner.findall("AdditionalInformation/RobotCellGripper")) == 1, "夹爪配置与设备实例不匹配"
    )
    matches = [
        j
        for j in manifest["joints"]
        if j["assembly"] == body
        and j["status"] == "active_preview"
        and j["source_id"].split("#", 1)[-1] == profile["joint_id"]
    ]
    require(len(matches) == 1, "夹爪关节必须能在指定设备上唯一定位")
    joint = matches[0]
    expected = {"revolute": "deg", "prismatic": "mm"}[joint["type"]]
    require(profile["unit"] == expected, "夹爪单位与关节不符")
    for k in ("open", "close", "tolerance", "speed_per_s"):
        require(type(profile[k]) in (float, int) and math.isfinite(profile[k]), f"无效的夹爪参数 {k}")
    require(
        0 < 2 * profile["tolerance"] < abs(profile["open"] - profile["close"])
        and profile["speed_per_s"] > 0,
        "开合窗口重叠或速度、容差无效",
    )
    points = {}
    for iface in owner.findall("ExternalInterface"):
        attrs = {a.get("Name"): a.findtext("Value") for a in iface.findall("Attribute")}
        role = attrs.get("role")
        if role not in ROLES:
            continue
        direction = ROLES[role]
        address = attrs.get("address") or ""
        match = re.fullmatch(r"%QX(0|[1-9]\d*)\.([0-7])", address)
        require(
            role not in points
            and match
            and attrs.get("component_id") == cid
            and attrs.get("status") == "simulation_only"
            and iface.get("RefBaseClassPath") == "RobotCellSignalLibrary/Digital" + direction.title(),
            f"夹爪信号类型、方向或归属错误 {role}",
        )
        points[role] = {
            "name": iface.attrib["Name"],
            "dir": direction,
            "type": "BOOL",
            "range": None,
            "address": address,
            "signal": attrs["signal"],
        }
    require(
        points.keys() == ROLES.keys() and len({p["address"] for p in points.values()}) == 4,
        "夹爪需要四个不同的仿真指令和反馈地址",
    )
    return {**profile, "joint": joint["mjcf_joint"], "device": owner.get("Name"), "points": points}

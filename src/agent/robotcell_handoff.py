"""Read the RobotCell DAE handoff. No access to the source AML or execution of vendor scripts."""

import hashlib
import json
import math
import shutil
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote, urlsplit

PROFILE = "{urn:robotcell:assembly:0.1}"
V1 = "{urn:308sjk:robotcell:assembly:1}"
ATT = "AutomationMLInterfaceClassLib/AutomationMLBaseInterface/AttachmentInterface"
COL = "AutomationMLInterfaceClassLib/AutomationMLBaseInterface/ExternalDataConnector/COLLADAInterface"
FRAME = "AutomationMLBaseRoleClassLib/AutomationMLBaseRole/Frame"
STRUCTURE = "AutomationMLBaseRoleClassLib/AutomationMLBaseRole/Structure"
SCHEMA = "{http://www.w3.org/2001/XMLSchema-instance}noNamespaceSchemaLocation"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def _id(key):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "robotcell/" + key))


def _local(folder, uri):
    parsed = urlsplit(uri)
    path = (folder / unquote(parsed.path)).resolve()
    require(
        not parsed.scheme and not parsed.netloc and path.is_relative_to(folder) and path.is_file(),
        f"缺少包内资源或路径越界 {uri}",
    )
    return path


def _check_manifest(main):
    folder = main.parent
    path = folder / "validation/source_manifest.json"
    if not path.is_file():
        return
    doc = json.loads(path.read_text(encoding="utf-8-sig"))
    files = doc["files"]
    if isinstance(files, list):
        files = {r["path"]: r["sha256"] for r in files}
        files[main.name] = doc["main_sha256"]
    require(main.name in files, "交付清单缺少 Main.dae")
    for name, digest in files.items():
        require(
            hashlib.sha256(_local(folder, name).read_bytes()).hexdigest() == digest,
            f"交付文件与清单不符 {name}",
        )


def _unique(elements, key):
    result = {}
    for item in elements:
        value = item.get(key)
        require(value and value not in result, f"标识重复或缺失 {key}={value}")
        result[value] = item
    return result


def read_assembly(main):
    """Normalize the two published layouts to the instance/port/binding representation."""
    main = Path(main).resolve()
    doc = ET.parse(main).getroot()
    ext = doc.find("./{*}extra/{*}technique[@profile='RobotCell']/{*}assembly")
    require(ext is not None, "缺少 RobotCell 装配信息")
    if ext.tag == PROFILE + "assembly" and ext.get("version") == "0.1":
        return ext
    require(ext.tag == V1 + "assembly" and ext.get("version") == "1", "不支持的 RobotCell 版本")
    require(
        doc.findtext("{*}asset/{*}up_axis") == "Z_UP"
        and float(doc.find("{*}asset/{*}unit").get("meter")) == 1,
        "主模型须为米、Z 向上",
    )
    scene_id = doc.find("{*}scene/{*}instance_visual_scene").attrib["url"].removeprefix("#")
    scenes = _unique(doc.findall("{*}library_visual_scenes/{*}visual_scene"), "id")
    groups = _unique(scenes[scene_id].findall("{*}node"), "id")
    nodes = _unique(groups[ext.attrib["node"]].findall("{*}node"), "id")
    out = ET.Element(PROFILE + "assembly", version="1")
    instances, ports, links, bindings = [
        ET.SubElement(out, PROFILE + tag)
        for tag in ("instances", "ports", "connections", "motionBindings")
    ]
    station = ext.attrib["station_id"]
    group = ET.SubElement(
        instances,
        PROFILE + "instance",
        instanceId=station,
        kind="group",
        name=ext.attrib["name"],
        rolePath=STRUCTURE,
    )
    ET.SubElement(group, PROFILE + "localMatrix").text = "1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"
    devices = _unique(ext.findall(V1 + "device"), "id")
    docs = {}
    for cid, el in devices.items():
        d = el.attrib
        node = nodes.pop(d["node"])
        uri = d["uri"]
        require(
            d["parent_id"] == station and node.find("{*}instance_node").get("url") == uri,
            f"设备归属或可视引用不符 {cid}",
        )
        file = _local(main.parent, uri)
        if file not in docs:
            docs[file] = _unique((x for x in ET.parse(file).iter() if x.get("id")), "id")
        require(unquote(urlsplit(uri).fragment) in docs[file], f"缺少设备根节点 {uri}")
        # The STEP layout and public reference use different spellings for the same roles.
        role = d["role"].strip().casefold()
        kind = {"linearaxis": "track", "rail": "track", "controller": "cabinet"}.get(role, role)
        item = ET.SubElement(
            instances,
            PROFILE + "instance",
            instanceId=cid,
            name=d["name"],
            parentId=station,
            kind=kind,
            modelURI=uri,
            rolePath=d.get("role_path") or STRUCTURE,
        )
        if kind == "cabinet" and item.get("rolePath").endswith("/Clamp"):
            item.set("roleReview", "controller_vs_Clamp")
        ET.SubElement(item, PROFILE + "localMatrix").text = node.findtext("{*}matrix")
    require(not nodes, "可视场景有未登记的设备")
    port_map = _unique(ext.findall(V1 + "port"), "id")
    for pid, el in port_map.items():
        p = el.attrib
        uri = devices[p["device"]].attrib["uri"]
        require(p["link"] in docs[_local(main.parent, uri)], f"找不到端口连杆 {pid}")
        port = ET.SubElement(
            ports,
            PROFILE + "port",
            endpointId=_id(pid),
            instanceId=p["device"],
            endpointName=p["name"],
            portName=p["name"],
            interfaceId=pid,
            target="./" + p["link"],
            refURI=uri,
            linkNode=uri.split("#")[0] + "#" + p["link"],
        )
        ET.SubElement(port, PROFILE + "nodeOffset").text = p["local"]
    for lid, el in _unique(ext.findall(V1 + "pair"), "id").items():
        p = el.attrib
        for side in ("host", "guest"):
            require(
                port_map[p[side]].get("device") == p[side + "_device"], f"安装端口与所属设备不符 {lid}"
            )
        link = ET.SubElement(
            links,
            PROFILE + "connection",
            name=lid,
            connectionId=_id("link/" + lid),
            type=p["kind"],
            groupId=station,
            host=_id(p["host"]),
            child=_id(p["guest"]),
        )
        ET.SubElement(link, PROFILE + "offsetHostFromChild").text = p["offset"]
    seen = set()
    for el in ext.findall(V1 + "joint"):
        j = el.attrib
        cid = j["device"]
        file = _local(main.parent, j["source_file"])
        require(
            file == _local(main.parent, devices[cid].attrib["uri"]) and (cid, j["id"]) not in seen,
            f"关节重复或文件与设备不符 {j['id']}",
        )
        seen.add((cid, j["id"]))
        source = docs[file][j["id"]]
        require(source.find("{*}" + j["kind"]) is not None, f"关节类型不符 {j['id']}")
        kind, factor, unit = {
            ("revolute", "deg"): ("hinge", 1, "deg"),
            ("prismatic", "mm"): ("slide", 0.001, "m"),
        }[(j["kind"], j["unit"])]
        lower, upper = map(float, j["limits"].split())
        q = float(j["q_init"])
        require(lower - 1e-6 <= q <= upper + 1e-6 and lower < upper, f"关节初始值或范围无效 {j['id']}")
        ET.SubElement(
            bindings,
            PROFILE + "binding",
            instanceId=cid,
            joint=j["source_file"] + "#" + j["id"],
            alias=source.get("name") or j["id"],
            type=kind,
            unit=unit,
            initial=str(q * factor),
            lower=str(lower * factor),
            upper=str(upper * factor),
            continuous=j.get("continuous", "false"),
        )
    return out


def _matrix(text):
    import numpy as np

    m = np.array([float(v) for v in text.split()]).reshape(4, 4)
    r = m[:3, :3]
    require(
        np.isfinite(m).all()
        and np.allclose(m[3], [0, 0, 0, 1])
        and np.allclose(r.T @ r, np.eye(3), atol=1e-6)
        and np.linalg.det(r) > 0,
        "安装矩阵不是刚体变换",
    )
    return m


def _attribute(parent, name, value, unit=None):
    a = ET.SubElement(
        parent, "Attribute", Name=name, AttributeDataType="xs:double" if unit else "xs:string"
    )
    if unit:
        a.set("Unit", unit)
    ET.SubElement(a, "Value").text = str(value)


def _frame(parent, text):
    m = _matrix(text)
    r = m[:3, :3]
    cy = math.hypot(r[0, 0], r[1, 0])
    rx = math.atan2(r[2, 1], r[2, 2]) if cy > 1e-10 else math.atan2(-r[1, 2], r[1, 1])
    ry = math.atan2(-r[2, 0], cy)
    rz = math.atan2(r[1, 0], r[0, 0]) if cy > 1e-10 else 0
    frame = ET.SubElement(parent, "Attribute", Name="Frame")
    for name, v in zip(("x", "y", "z", "rx", "ry", "rz"), [*m[:3, 3], *map(math.degrees, (rx, ry, rz))]):
        _attribute(frame, name, format(v, ".15g"), "m" if len(name) == 1 else "deg")


def _model(parent, uri, port=None):
    name = (
        "Attachment_COLLADA_" + port["portName"].removeprefix("Attachment_")
        if port
        else "Representation"
    )
    iface = ET.SubElement(
        parent, "ExternalInterface", Name=name, ID=_id(parent.get("ID") + name), RefBaseClassPath=COL
    )
    _attribute(iface, "refURI", uri)
    _attribute(iface, "refType", "implicit" if port else "explicit")
    if port:
        _attribute(iface, "target", port["target"])
        _attribute(iface, "linkNode", port["linkNode"])


def _classes(root, paths, kind):
    for path in sorted(paths):
        node = root
        for i, part in enumerate(path.split("/")):
            tag = kind + "Class" + ("Lib" if i == 0 else "")
            sub = next((x for x in node.findall(tag) if x.get("Name") == part), None)
            if sub is None:
                sub = ET.SubElement(node, tag, Name=part)
            node = sub
        if path == COL:
            for key in ("refURI", "refType", "target", "linkNode"):
                ET.SubElement(node, "Attribute", Name=key, AttributeDataType="xs:string")


def write_assembly(main, schema, folder):
    """Write a staging assembly. The caller publishes only after XSD, I/O and model checks."""
    main = main.resolve()
    _check_manifest(main)
    ext = read_assembly(main)
    root = ET.Element(
        "CAEXFile", {"FileName": "AmlDocument.aml", "SchemaVersion": "2.15", SCHEMA: schema.name}
    )
    ET.SubElement(root, "Description").text = "RobotCell DAE assembly. Verify interfaces before use."
    ET.SubElement(root, "AdditionalInformation", AutomationMLVersion="2.0")
    hierarchy = ET.SubElement(root, "InstanceHierarchy", Name="InstanceHierarchy", ID=_id("hierarchy"))
    holders, roles = {}, {}
    for cid, item in _unique(ext.find(PROFILE + "instances"), "instanceId").items():
        parent = holders[item.attrib["parentId"]] if "parentId" in item.attrib else hierarchy
        node = ET.SubElement(parent, "InternalElement", Name=item.attrib["name"], ID=cid)
        holders[cid] = node
        roles[cid] = item.attrib["rolePath"]
        for binding in ext.findall(PROFILE + "motionBindings/" + PROFILE + "binding"):
            if binding.get("instanceId") == cid:
                extra = ET.SubElement(node, "AdditionalInformation")
                ET.SubElement(
                    extra,
                    "RobotCellJoint",
                    **{
                        k: binding.attrib[k]
                        for k in ("joint", "type", "unit", "initial", "lower", "upper")
                    },
                )
        _frame(node, item.findtext(PROFILE + "localMatrix"))
        if item.get("roleReview"):
            _attribute(node, "RoleReview", item.get("roleReview"))
        if item.get("modelURI"):
            _model(node, item.get("modelURI"))
    ports = _unique(ext.find(PROFILE + "ports"), "endpointId")
    for pid, port in ports.items():
        p = port.attrib
        require(pid not in holders, "端口 ID 与设备冲突")
        node = ET.SubElement(holders[p["instanceId"]], "InternalElement", Name=p["endpointName"], ID=pid)
        holders[pid] = node
        roles[pid] = FRAME
        _frame(node, port.findtext(PROFILE + "nodeOffset"))
        ET.SubElement(
            node, "ExternalInterface", Name=p["portName"], ID=p["interfaceId"], RefBaseClassPath=ATT
        )
        _model(node, p["refURI"], p)
    parents = {}
    for lid, link in _unique(ext.find(PROFILE + "connections"), "connectionId").items():
        p = link.attrib
        require(p["type"] == "fixed", "仅支持跨设备固定连接")
        node = ET.SubElement(holders[p["groupId"]], "InternalLink", Name=p["name"], ID=lid)
        for side, key in (("A", "host"), ("B", "child")):
            pid = p[key]
            node.set("RefPartnerSide" + side, f"[{pid}]:[{ports[pid].attrib['portName']}]")
        child = ports[p["child"]].attrib["instanceId"]
        host = ports[p["host"]].attrib["instanceId"]
        require(child not in parents, "同一设备有多个安装父件")
        parents[child] = host
        while host in parents:
            require(host != child, "安装关系成环")
            host = parents[host]
        offset = link.findtext(PROFILE + "offsetHostFromChild")
        _matrix(offset)
        extra = ET.SubElement(node, "AdditionalInformation")
        ET.SubElement(extra, "RobotCellConnection", type="fixed", offsetHostFromChild=offset)
    for key, node in holders.items():
        ET.SubElement(node, "RoleRequirements", RefBaseRoleClassPath=roles[key])
    _classes(root, [ATT, COL], "Interface")
    _classes(root, set(roles.values()), "Role")
    folder.mkdir()
    # Only local resources, no symlinks or external libraries in the staged package.
    library = main.parent / "dae_lib"
    require(
        library.resolve().is_relative_to(main.parent)
        and all(not f.is_symlink() and f.resolve().is_relative_to(library) for f in library.rglob("*")),
        "设备库有包外引用",
    )
    shutil.copytree(library, folder / "dae_lib")
    shutil.copyfile(schema, folder / schema.name)
    result = folder / "AmlDocument.aml"
    ET.indent(root)
    ET.ElementTree(root).write(result, encoding="utf-8", xml_declaration=True)
    return result

"""Convert this CAEX 2.15 / COLLADA 1.5 tutorial package to an articulated preview.

Uses AML placements, COLLADA visual scenes and bounded kinematic joints.
This is a kinematic preview, not a calibrated dynamic or PLC model.
"""
import argparse
from collections import Counter
from functools import cache
import hashlib
import json
from pathlib import Path
from urllib.parse import unquote
import xml.etree.ElementTree as ET

import numpy as np


def numbers(values):
    return " ".join(f"{x:.9g}" for x in values)


def rotation(axis, degrees):
    x, y, z = axis / np.linalg.norm(axis)
    cross = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
    a = np.radians(degrees)
    return np.eye(3) + np.sin(a)*cross + (1-np.cos(a))*(cross @ cross)


def pose(xyz, angles):
    matrix = np.eye(4)
    matrix[:3, 3] = xyz
    for axis, angle in zip(np.eye(3), angles):
        # IEC 62714-3 §6 specifies fixed parent axes, applied X, Y, then Z.
        matrix[:3, :3] = rotation(axis, angle) @ matrix[:3, :3]
    return matrix


def joint_frame(frames, dae, target, transform_sid, kind, axis, absolute):
    """Resolve the exact SID before interpreting a final COLLADA member selector."""
    frame = frames.get((dae, target, transform_sid))
    if frame is not None:
        return frame[0], axis
    sid, dot, member = transform_sid.rpartition(".")
    if dot and ((kind == "hinge" and member == "ANGLE") or (kind == "slide" and member in ("X", "Y", "Z"))):
        frame = frames.get((dae, target, sid))
        if frame is None:
            raise ValueError(f"关节变换引用无法定位 {target}/{transform_sid}")
        # A translation member is expressed in the coordinate system before the transform.
        return frame[0], (axis if kind == "hinge" else np.eye(3)["XYZ".index(member)])
    return absolute, axis


class Preview:
    def __init__(self, source, output, assembly_mounts=()):
        self.source, self.output = source.resolve(), output.resolve()
        self.mesh_dir = self.output / "meshes"
        self.scene = ET.Element("mujoco", model="AutomationML_RobotCell_preview")
        ET.SubElement(self.scene, "compiler", angle="degree", meshdir="meshes")
        visual = ET.SubElement(self.scene, "visual")
        ET.SubElement(visual, "global", azimuth="135", elevation="-42", offwidth="1280", offheight="960")
        ET.SubElement(visual, "headlight", ambient="0.55 0.55 0.55", diffuse="0.65 0.65 0.65", specular="0.1 0.1 0.1")
        ET.SubElement(visual, "map", znear=".005", zfar="15")
        self.assets = ET.SubElement(self.scene, "asset")
        self.world = ET.SubElement(self.scene, "worldbody")
        self.meshes = {}
        self.counts = Counter()
        self.bounds = []
        self.placements = []
        self.joints = []
        self.component_bodies = {}
        self.body_poses = {self.world: np.eye(4)}
        self.attachment_links = []
        self.mount_carriers = {}
        self.assembly_mounts = assembly_mounts

    def resolve(self, base, uri):
        name, _, fragment = unquote(uri).partition("#")
        path = (base.parent / name).resolve() if name else base
        if not path.is_relative_to(self.source) or not path.is_file():
            raise ValueError(f"Unresolved local reference: {base.name}: {uri}")
        return path, fragment

    @cache
    def document(self, path):
        root = ET.parse(path).getroot()
        for el in root.iter():
            el.tag = el.tag.rsplit("}", 1)[-1]
        if root.tag != "COLLADA" or root.findtext("asset/up_axis") != "Z_UP":
            raise ValueError(f"Expected Z_UP COLLADA: {path.name}")
        unit = float(root.find("asset/unit").attrib["meter"])
        by_id = {el.attrib["id"]: el for el in root.iter() if "id" in el.attrib}
        return root, unit, by_id

    def node(self, path, element, world, active, frames, lineage=()):
        _, unit, lookup = self.document(path)
        key = (path, element)
        if key in active:
            raise ValueError(f"COLLADA node reference cycle: {key}")
        active = active | {key}
        identity = (path, element.get("id") or element.get("sid"))
        for el in element:
            t = np.eye(4)
            if el.tag == "matrix":
                t = np.fromstring(el.text, sep=" ").reshape(4, 4)
                t[:3, 3] *= unit
            elif el.tag == "rotate":
                v = np.fromstring(el.text, sep=" ")
                t[:3, :3] = rotation(v[:3], v[3])
            elif el.tag == "translate":
                t[:3, 3] = np.fromstring(el.text, sep=" ") * unit
            elif el.tag == "scale":
                t[:3, :3] = np.diag(np.fromstring(el.text, sep=" "))
            elif el.tag in ("skew", "lookat", "instance_controller"):
                raise ValueError(f"Unsupported COLLADA transform or controller: {el.tag}")
            else:
                continue
            if el.get("sid"):
                frames[(*identity, el.get("sid"))] = (world, ())
            world = world @ t
        lineage = (*lineage, identity)
        frames[identity] = (world, lineage)
        for el in element:
            if el.tag == "instance_geometry":
                target, fragment = self.resolve(path, el.attrib["url"])
                materials = {m.attrib["symbol"]: m.attrib["target"].lstrip("#")
                             for m in el.findall("bind_material/technique_common/instance_material")}
                for material, vertices, faces in self.geometry(target, fragment):
                    yield lineage, world, self.color(path, materials.get(material, material)), vertices, faces
            elif el.tag == "instance_node":
                target, fragment = self.resolve(path, el.attrib["url"])
                yield from self.node(target, self.document(target)[2][fragment], world, active, frames, lineage)
            elif el.tag == "node":
                yield from self.node(path, el, world, active, frames, lineage)

    @cache
    def color(self, path, material):
        lookup = self.document(path)[2]
        material = lookup.get(material)
        if material is not None:
            effect = lookup[material.find("instance_effect").attrib["url"].lstrip("#")]
            rgb = effect.findtext(".//diffuse/color")
            if rgb is not None:
                return numbers(np.clip(np.fromstring(rgb, sep=" "), 0, 1))
        return "0.57 0.6 0.64 1"

    @cache
    def geometry(self, path, fragment):
        _, unit, lookup = self.document(path)
        mesh = lookup[fragment].find("mesh")
        groups = {}
        for primitive in mesh:
            if primitive.tag in {"source", "vertices", "extra"}:
                continue
            kind = primitive.tag
            if kind not in {"triangles", "trifans", "tristrips", "polylist"}:
                raise ValueError(f"Unsupported mesh primitive: {path.name}: {kind}")
            offsets = primitive.findall("input")
            stride = max(int(i.get("offset", 0)) for i in offsets) + 1
            vertex_input = next(i for i in offsets if i.get("semantic") == "VERTEX")
            vertex_offset = int(vertex_input.get("offset", 0))
            position = lookup[vertex_input.attrib["source"].lstrip("#")].find("input[@semantic='POSITION']")
            source = lookup[position.attrib["source"].lstrip("#")]
            accessor = source.find("technique_common/accessor")
            raw = np.fromstring(lookup[accessor.attrib["source"].lstrip("#")].text, sep=" ")
            width, start, count = int(accessor.get("stride", 3)), int(accessor.get("offset", 0)), int(accessor.attrib["count"])
            vertices = raw[start:start+width*count].reshape(count, width)[:, :3] * unit
            batches = [np.fromstring(p.text, dtype=np.int32, sep=" ").reshape(-1, stride)[:, vertex_offset] for p in primitive.findall("p")]
            if kind == "polylist":
                counts = np.fromstring(primitive.findtext("vcount"), dtype=np.int32, sep=" ")
                batches = np.split(batches[0], np.cumsum(counts)[:-1])
            material = primitive.get("material", "")
            position_id = position.attrib["source"]
            group = groups.setdefault((position_id, material), (vertices, []))[1]
            for batch in batches:
                if len(batch) < 3:
                    continue
                if kind == "triangles":
                    faces = batch.reshape(-1, 3)
                elif kind == "tristrips":
                    faces = np.column_stack((batch[:-2], batch[1:-1], batch[2:]))
                    faces[1::2] = faces[1::2][:, [1, 0, 2]]
                else:
                    faces = np.column_stack((np.full(len(batch)-2, batch[0]), batch[1:-1], batch[2:]))
                group.append(faces)
        result = []
        for (_, material), (vertices, batches) in groups.items():
            if not batches:
                continue
            faces = np.concatenate(batches)
            if faces.min() < 0 or faces.max() >= len(vertices):
                raise ValueError(f"Mesh index out of range: {path.name}#{fragment}")
            a, b, c = vertices[faces].transpose(1, 0, 2)
            faces = faces[np.linalg.norm(np.cross(b-a, c-a), axis=1) > 1e-12]
            if not len(faces):
                self.counts["degenerate_mesh_groups"] += 1
                continue
            used, compact = np.unique(faces, return_inverse=True)
            result.append((material, vertices[used], compact.reshape(-1, 3)))
        return result

    def emit_mesh(self, body, world, rgba, vertices, faces):
        # Preserve the affine source placement, including mirrored parts. Split
        # into a proper rigid pose and a residual transform baked into the mesh.
        import mujoco
        linear = world[:3, :3]
        u, _, vt = np.linalg.svd(linear)
        rot = u @ vt
        if np.linalg.det(rot) < 0:
            u[:, -1] *= -1
            rot = u @ vt
        residual = rot.T @ linear
        if not np.allclose(residual, np.eye(3), atol=1e-5):
            vertices = vertices @ residual.T
            if np.linalg.det(residual) < 0:
                faces = faces[:, [0, 2, 1]]
        vertices = np.ascontiguousarray(vertices, dtype="<f4")
        faces = np.ascontiguousarray(faces, dtype="<i4")
        name = "mesh_" + hashlib.sha256(vertices.tobytes() + faces.tobytes()).hexdigest()[:24]
        if name not in self.meshes:
            import struct
            # Native MuJoCo binary mesh: header counts, positions, triangle indices.
            path = self.mesh_dir / (name + ".msh")
            # .msh requires at least four vertices, including for a single
            # visual triangle. An unused duplicate preserves the source face.
            stored = vertices if len(vertices) >= 4 else np.vstack((vertices, vertices[0]))
            path.write_bytes(struct.pack("<4i", len(stored), 0, 0, len(faces)) + stored.tobytes() + faces.tobytes())
            ET.SubElement(self.assets, "mesh", name=name, file=path.name, inertia="shell")
            self.meshes[name] = len(faces)
        q = np.zeros(4)
        mujoco.mju_mat2Quat(q, np.ascontiguousarray(rot).reshape(9))
        ET.SubElement(body, "geom", type="mesh", mesh=name, rgba=rgba,
                      pos=numbers(world[:3, 3]), quat=numbers(q), contype="0", conaffinity="0")
        self.counts["geometry_instances"] += 1
        self.counts["rendered_triangles"] += len(faces)

    @staticmethod
    def rigid(world):
        import mujoco
        u, _, v = np.linalg.svd(world[:3, :3])
        u[:, -1] *= np.linalg.det(u @ v)
        rot = u @ v
        q = np.zeros(4)
        mujoco.mju_mat2Quat(q, np.ascontiguousarray(rot).ravel())
        return {"pos": numbers(world[:3, 3]), "quat": numbers(q)}

    def articulated_bodies(self, dae, assembly, frames, declarations=()):
        root, unit, lookup = self.document(dae)
        declared = {e.attrib["joint"]: e.attrib for e in declarations}
        if len(declared) != len(declarations):
            raise ValueError("同一设备有重复的关节编号")
        params = {e.get("sid"): e for e in root.iter("newparam")}
        aliases = {e.get("symbol"): e.find("param").get("ref") for e in root.iter("bind")
                   if e.get("symbol") and e.find("param") is not None and e.find("param").get("ref")}
        infos = {e.get("axis"): e for e in root.iter("axis_info")}

        def parameter(name):
            return params.get(aliases.get(name, name))

        bindings = {}
        for binding in root.iter("bind_joint_axis"):
            axis_param = parameter(binding.findtext("axis/param"))
            target, _, transform_sid = binding.get("target", "").rpartition("/")
            if axis_param is None or (dae, target) not in frames:
                continue
            sidref = axis_param.findtext("SIDREF", "").split("/")
            if len(sidref) < 2:
                continue
            val = parameter(binding.findtext("value/param"))
            initial = float(val.findtext("float")) if val is not None and val.find("float") is not None else None
            bindings[sidref[-2]] = (target, initial, transform_sid, infos.get("/".join(sidref)))
        mapping = {}
        for model in root.findall("library_kinematics_models/kinematics_model"):
            definitions = {x.get("sid"): lookup[x.attrib["url"].lstrip("#")]
                           for x in model.findall("technique_common/instance_joint")}

            def chain(link, parent):
                for edge in link.findall("attachment_full"):
                    joint = edge.attrib["joint"].rsplit("/", 1)[-1]
                    child = edge.find("link")
                    body = parent
                    target, initial, transform_sid, info = bindings.get(joint, (None, None, None, None))
                    definition = definitions[joint]
                    motion = next(e for e in definition if e.tag in ("revolute", "prismatic"))
                    axis = np.fromstring(motion.findtext("axis"), sep=" ")
                    limit = [motion.findtext("limits/"+n) for n in ("min", "max")]
                    mechanical = limit
                    if info is not None:
                        limit = [info.findtext("limits/"+n+"/float") or value for n, value in zip(("min","max"), limit)]
                    source_id = dae.relative_to(self.source).as_posix()+"#"+definition.attrib["id"]
                    requested = declared.pop(source_id, None)
                    if requested:
                        scale = unit if motion.tag == "prismatic" else 1
                        expected = ("slide","m") if motion.tag == "prismatic" else ("hinge","deg")
                        bounds = [float(requested[k])/scale for k in ("lower","upper")]
                        if ((requested["type"], requested["unit"]) != expected or initial is None
                                or not np.isclose(initial*scale, float(requested["initial"]), atol=1e-8, rtol=0)
                                or not bounds[0] < bounds[1]):
                            raise ValueError(f"关节单位、初值或限位不符 {source_id}")
                        # Do not let a wider axis_info command range replace the physical joint limits.
                        if (None in mechanical or float(mechanical[0]) > bounds[0]+1e-7
                                or float(mechanical[1]) < bounds[1]-1e-7):
                            raise ValueError(f"交付行程超出 DAE 机械限位 {source_id}")
                        # A passive gripper can have a command window narrower than its joint range.
                        command_limit = list(map(float, limit))
                        limit = [max(bounds[0],command_limit[0]), min(bounds[1],command_limit[1])]
                        if not limit[0] < limit[1] or not limit[0]-1e-7 <= initial <= limit[1]+1e-7:
                            raise ValueError(f"交付行程与指令限位无有效交集 {source_id}")
                    enabled = info is None or (info.findtext("locked/bool") != "true" and info.findtext("active/bool") != "false")
                    record = {"assembly": assembly.get("name"), "source": dae.name, "joint": joint,
                              "source_id": source_id,
                              "parent_link": link.get("sid"), "child_link": child.get("sid"),
                              "target": target, "type": motion.tag, "axis": axis.tolist(), "source_limits": limit,
                              "source_initial": initial, "status": "locked_or_passive"}
                    if requested:
                        record.update(handoff_limits=bounds, command_limits=command_limit)
                    if enabled and None not in limit and float(limit[0]) < float(limit[1]):
                        if target is None or initial is None:
                            record["status"] = "unresolved_binding"
                        else:
                            absolute = frames[(dae, target)][0]
                            local = np.linalg.solve(self.body_poses[parent], absolute)
                            name = assembly.get("name") + "/" + joint
                            body = ET.SubElement(parent, "body", name=name, **self.rigid(local))
                            self.body_poses[body] = absolute
                            kind = "hinge" if motion.tag == "revolute" else "slide"
                            scale = 1 if kind == "hinge" else unit
                            pivot, drive_axis = joint_frame(frames, dae, target, transform_sid, kind, axis, absolute)
                            relative_pivot = np.linalg.solve(absolute, pivot)
                            axis_local = relative_pivot[:3, :3] @ drive_axis
                            ET.SubElement(body, "joint", name=name, type=kind, axis=numbers(axis_local),
                                          pos=numbers(relative_pivot[:3, 3]),
                                          range=numbers([float(x)*scale for x in limit]), ref=numbers([initial*scale]))
                            # Only supports kinematic posing; these placeholder inertias
                            # satisfy MJCF compilation and are not simulation parameters.
                            ET.SubElement(body, "inertial", pos="0 0 0", mass="1", diaginertia="0.01 0.01 0.01")
                            record.update(status="active_preview", mjcf_joint=name)
                    self.joints.append(record)
                    if target:
                        mapping[(dae, target)] = body
                    chain(child, body)
            for link in model.findall("technique_common/link"):
                chain(link, assembly)
        if declared:
            raise ValueError("交付关节在 DAE 中不存在：" + str(list(declared)))
        return mapping

    def attachments(self, hierarchy, aml_path):
        """Follow declared mounts when one side is a moving carrier and the other
        is an independent assembly base. Keep authored world pose at qpos0."""
        nodes = {e.get("ID"): e for e in hierarchy.iter("InternalElement")}
        parents = {child: parent for parent in hierarchy.iter() for child in parent.findall("InternalElement")}

        def endpoint(reference):
            node_id, name = (s.strip("[]") for s in reference.split(":", 1))
            el = nodes[node_id]
            interface = el.find(f"ExternalInterface[@Name='{name}']")
            if interface is None or not interface.get("RefBaseClassPath", "").endswith("/AttachmentInterface"):
                return []
            connector = el.find("ExternalInterface[@Name='Attachment_COLLADA_" + name.removeprefix("Attachment_") + "']")
            if connector is None:
                options = [e for e in el.findall("ExternalInterface") if e.get("Name", "").startswith("Attachment_COLLADA_")]
                connector = options[0] if len(options) == 1 else None
            if connector is None:
                # Some mounted assemblies publish their frame only in AML and
                # place the actual geometry on explicit child representations.
                owner = parents.get(el)
                if owner is None:
                    return []
                bodies = [self.component_bodies[part.get("ID")][0]
                          for part in owner.iter("InternalElement") if part.get("ID") in self.component_bodies]
                return [(body, body, None) for body in bodies if len(body)]
            uri = connector.findtext("Attribute[@Name='refURI']/Value")
            target = connector.findtext("Attribute[@Name='target']/Value", "").removeprefix("./")
            link_node = connector.findtext("Attribute[@Name='linkNode']/Value")
            port = el
            dae, fragment = self.resolve(aml_path, uri)
            while el is not None and el.get("ID") not in self.component_bodies:
                el = parents.get(el)
            if el is None:
                return []
            base, frames, mapping = self.component_bodies[el.get("ID")]
            located = frames.get((dae, target or fragment))
            if located is None:
                return []
            absolute, lineage = located
            if link_node:
                # Kinematic attachment follows the owning link, with the supplied local port frame.
                link_key = self.resolve(aml_path, link_node)
                _, lineage = frames[link_key]
                attrs = {a.get("Name"): float(a.findtext("Value"))
                         for a in port.findall("Attribute[@Name='Frame']/Attribute")}
                absolute = absolute @ pose([attrs[k] for k in ("x","y","z")],
                                           [attrs[k] for k in ("rx","ry","rz")])
            carrier = next((mapping[k] for k in reversed(lineage) if k in mapping), base)
            return [(base, carrier, absolute)]

        candidates = []
        for link in hierarchy.iter("InternalLink"):
            record = {**link.attrib, "status": "metadata_only"}
            left, right = (endpoint(link.attrib[f"RefPartnerSide{k}"]) for k in ("A", "B"))
            for a in left:
                for b in right:
                    if a[0] is b[0]:
                        continue
                    explicit = link.find("AdditionalInformation/RobotCellConnection")
                    if explicit is not None and explicit.get("offsetHostFromChild"):
                        offset = np.fromstring(explicit.get("offsetHostFromChild"), sep=" ").reshape(4,4)
                        if a[2] is None or b[2] is None or not np.allclose(a[2]@offset,b[2],atol=1e-5,rtol=0):
                            raise ValueError(f"安装端口的初态与偏置不符 {link.get('Name')}")
                    if explicit is None and a[2] is not None and b[2] is not None:
                        gap = float(np.linalg.norm(a[2][:3, 3] - b[2][:3, 3]))
                        record.update(placement_gap_m=gap)
                        if gap > .02:
                            continue
                    if a[0] is not a[1] and b[0] is b[1]:
                        candidates.append((b[0], a[1], record))
                    elif b[0] is not b[1] and a[0] is a[1]:
                        candidates.append((a[0], b[1], record))
            self.attachment_links.append(record)

        # Resolve uniquely declared mounts and keep the authored relative pose.
        carriers = {}
        for child, carrier, _ in candidates:
            carriers.setdefault(child, set()).add(carrier)
        for child, carrier, record in candidates:
            if len(carriers[child]) != 1 or carrier in child.iter() or child not in self.world:
                continue
            self.mount(child, carrier)
            record.update(status="mounted", carrier=carrier.get("name"))
            record.setdefault("children", []).append(child.get("name"))

    def mount(self, child, carrier):
        child.attrib.update(self.rigid(np.linalg.solve(self.body_poses[carrier], self.body_poses[child])))
        self.world.remove(child)
        carrier.append(child)
        self.mount_carriers[child] = carrier

    def apply_assembly_mount(self, record):
        child = self.component_bodies[record["child_aml_id"]][0]
        if "carrier_offset_m" in record:
            carrier = self.mount_carriers.get(child)
            if carrier is None or carrier.get("name") != record["carrier"]:
                raise ValueError(f"Mount fit has no matching carrier: {record}")
            offset = np.asarray(record["carrier_offset_m"], dtype=float)
            if offset.shape != (3,) or not np.isfinite(offset).all():
                raise ValueError(f"Invalid mounting offset: {record}")
            position = np.fromstring(child.get("pos"), sep=" ")
            child.set("pos", numbers(position + offset))
            status = "fit_adjusted"
        else:
            carrier = self.component_bodies[record["parent_aml_id"]][0]
            if child not in self.world or carrier in child.iter() or not len(carrier):
                raise ValueError(f"Invalid source assembly mount: {record}")
            self.mount(child, carrier)
            status = "mounted"
        self.attachment_links.append({**record, "status": status, "carrier": carrier.get("name"),
                                      "children": [child.get("name")]})

    def aml(self, item, path, frame, names):
        for el in item.findall("InternalElement"):
            name = el.attrib["Name"]
            lineage = (*names, name)
            attrs = {a.attrib["Name"]: float(a.findtext("Value")) for a in el.findall("Attribute[@Name='Frame']/Attribute")}
            world = frame @ pose([attrs.get(k, 0) for k in ("x", "y", "z")],
                                 [attrs.get(k, 0) for k in ("rx", "ry", "rz")])
            for representation in el.findall("ExternalInterface[@Name='Representation']"):
                if not representation.get("RefBaseClassPath", "").endswith("/COLLADAInterface"):
                    continue
                mode = representation.findtext("Attribute[@Name='refType']/Value")
                self.counts[f"representation_{mode}"] += 1
                if mode == "implicit":  # The containing DAE assembly already places these child parts.
                    continue
                if mode != "explicit":
                    raise ValueError(f"Unknown representation mode: {mode}")
                uri = representation.findtext("Attribute[@Name='refURI']/Value")
                dae, fragment = self.resolve(path, uri)
                root, _, lookup = self.document(dae)
                if not fragment:
                    fragment = root.find("scene/instance_visual_scene").attrib["url"].lstrip("#")
                body_name = f"aml_{len(self.placements):03d}_{name}"
                body = ET.SubElement(self.world, "body", name=body_name, **self.rigid(world))
                self.body_poses[body] = world
                frames = {}
                geometry = list(self.node(dae, lookup[fragment], world, set(), frames))
                mapping = self.articulated_bodies(dae, body, frames, el.findall("AdditionalInformation/RobotCellJoint"))
                for visual_lineage, transform, rgba, vertices, faces in geometry:
                    carrier = next((mapping[k] for k in reversed(visual_lineage) if k in mapping), body)
                    self.emit_mesh(carrier, np.linalg.solve(self.body_poses[carrier], transform), rgba, vertices, faces)
                    xyz = vertices @ transform[:3, :3].T + transform[:3, 3]
                    self.bounds.extend((xyz.min(axis=0), xyz.max(axis=0)))
                self.component_bodies[el.get("ID")] = (body, frames, mapping)
                if len(body) == 0:
                    self.world.remove(body)
                    self.counts["empty_representations"] += 1
                self.placements.append({"aml_path": "/".join(lineage), "aml_id": el.get("ID"), "representation": uri,
                                        "body": body_name if len(body) else None, "geoms": len(geometry)})
            self.aml(el, path, world, lineage)

    def build(self):
        self.mesh_dir.mkdir(parents=True)
        path = self.source / "AmlDocument.aml"
        aml = ET.parse(path).getroot()
        if aml.get("SchemaVersion") != "2.15":
            raise ValueError("Expected CAEX 2.15 tutorial package")
        for hierarchy in aml.findall("InstanceHierarchy"):
            self.aml(hierarchy, path, np.eye(4), ())
            self.attachments(hierarchy, path)
        for record in self.assembly_mounts:
            self.apply_assembly_mount(record)
        bounds = np.array(self.bounds)
        lo, hi = bounds.min(axis=0), bounds.max(axis=0)
        center = (lo + hi)/2
        size = max(hi-lo)
        ET.SubElement(self.scene, "statistic", center=numbers(center), extent=f"{size:.9g}")
        ET.SubElement(self.assets, "texture", name="ground_grid", type="2d", builtin="checker",
                      rgb1="0.16 0.19 0.23", rgb2="0.20 0.23 0.27", width="512", height="512")
        ET.SubElement(self.assets, "material", name="floor", texture="ground_grid", texrepeat="18 18", reflectance="0")
        ET.SubElement(self.world, "geom", name="floor", type="plane", material="floor",
                      pos=numbers([*center[:2], min(0, lo[2])-.015]), size=numbers([size, size, .01]),
                      contype="0", conaffinity="0")
        ET.indent(self.scene)
        ET.ElementTree(self.scene).write(self.output / "robot_cell.xml", encoding="utf-8", xml_declaration=True)
        manifest = {"source": path.name, "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "scope": "kinematic preview; no actuator, collision, calibrated dynamics, PLC or LogicXML execution",
                    "bounds_m": [lo.tolist(), hi.tolist()], "unique_meshes": len(self.meshes),
                    "unique_triangles": sum(self.meshes.values()), "counts": dict(self.counts),
                    "placements": self.placements, "joints": self.joints,
                    "joint_summary": dict(Counter(j["status"] for j in self.joints)),
                    "aml_attachment_links": self.attachment_links}
        (self.output / "import_manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({k:v for k,v in manifest.items() if k not in ("placements", "joints", "aml_attachment_links")}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="extracted AML_RobotCell_en directory")
    parser.add_argument("output", type=Path, help="new output directory")
    parser.add_argument("--assembly-mounts", type=Path, help="source-specific mounts for the initial assembly pose")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("choose a new output directory")
    mounts = json.loads(args.assembly_mounts.read_text(encoding="utf-8")) if args.assembly_mounts else ()
    Preview(args.source, args.output, mounts).build()


if __name__ == "__main__":
    main()

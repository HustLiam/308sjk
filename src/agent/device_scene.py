"""Bind an AML source to a fixed, controllable MJCF without naming device types.

The importer supplies joint provenance; this module owns stable virtual
interfaces. Models select resources and author the task, not addresses or axes.
"""
import hashlib
import json
import math
from pathlib import Path
import re
import xml.etree.ElementTree as ET

def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def fixed_scene_binding(aml, root):
    """Match by exact AML content so an unrelated preview is never used."""
    paths = sorted((Path(root) / "scenes").glob("*/device.binding.json"))
    if not paths:
        return None
    aml_hash = sha(aml)
    matches = []
    for path in paths:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc.get("aml_sha256") == aml_hash:
            if doc.get("robotcell_io"):
                from .aml_parser import parse_aml
                channels = []
                model, errors = parse_aml(aml, position_channels=channels)
                if errors or not channels:
                    raise ValueError("装配轴接口不可用：" + "、".join(errors))
                gripper = None
                profiles = ET.parse(aml).findall(".//InternalElement/AdditionalInformation/RobotCellGripper")
                if profiles:
                    from .gripper import resolve_gripper
                    if len(profiles) != 1:
                        raise ValueError("当前只支持一台试验夹爪")
                    manifest = json.loads((path.parent/doc["joint_manifest"]).read_text(encoding="utf8"))
                    gripper = resolve_gripper(aml,json.loads(profiles[0].text),manifest)
                bound = {p["name"] for p in gripper["points"].values()} if gripper else set()
                doc = {**doc, "position_channels": channels, "gripper":gripper,
                       "unbound_discrete": [p["signal"] or p["name"] for p in model["io_points"]
                                            if p["type"]=="BOOL" and p["name"] not in bound],
                       "reserved_bits": [p["address"] for p in model["io_points"] if p["type"]=="BOOL"]}
            matches.append((path, doc))
    if len(matches) > 1:
        raise ValueError("同一 AML 有多个固定模型绑定，请保留一个设备配置")
    return matches[0] if matches else None


def _interface_model(reference):
    """Read the validated joint tree for code generation, without loading visual meshes."""
    import xml.etree.ElementTree as ET
    import mujoco
    from runtime.joint_runtime import asset_digest
    path = Path(reference["model"])
    if sha(path) != reference["sha256"] or asset_digest(path) != reference["assets_sha256"]:
        raise ValueError("固定模型或网格已变化，请重新生成装配。")
    doc = ET.parse(path).getroot()
    if doc.find(".//include") is not None:
        raise ValueError("装配模型不能引用外部 MJCF 文件。")
    for node in list(doc):
        if node.tag not in ("compiler", "worldbody"):
            doc.remove(node)
    for body in doc.iter():
        if body.tag in ("worldbody", "body"):
            for child in list(body):
                if child.tag not in ("body", "joint", "inertial"):
                    body.remove(child)
    return mujoco.MjModel.from_xml_string(ET.tostring(doc, encoding="unicode"))


class FixedJointScene:
    def __init__(self, binding_path, config, *, interfaces_only=False):
        from runtime.joint_runtime import load_model
        self.root = binding_path.parent.resolve()
        self.document = config
        self.model_path = (self.root / config["mjcf"]).resolve()
        if not self.model_path.is_relative_to(self.root):
            raise ValueError("MJCF 须位于固定设备场景目录")
        self.manifest = json.loads((self.root / config["joint_manifest"]).read_text(encoding="utf-8"))
        if self.manifest["source_sha256"] != config["aml_sha256"]:
            raise ValueError("关节清单与 AML 内容不一致")
        self.channels = config.get("position_channels")
        self.gripper = config.get("gripper")
        self.use_gripper = False
        if config.get("robotcell_io"):
            if not self.channels or sha(self.model_path) != config["model_sha256"] or (
                    sha(self.root / config["joint_manifest"]) != config["manifest_sha256"]):
                raise ValueError("装配模型或关节清单已变化，须重新生成")
        self.identity = {"model": str(self.model_path), "sha256": sha(self.model_path),
                         "assets_sha256": config["assets_sha256"]}
        self.process_layout = None
        self.contact_layout = None
        self.geometry_evidence = None
        self.process_scene = None
        if config.get("geometry_evidence"):
            evidence = (self.root / config["geometry_evidence"]).resolve()
            if not evidence.is_relative_to(self.root):
                raise ValueError("几何依据须位于固定设备场景目录")
            self.geometry_evidence = json.loads(evidence.read_text(encoding="utf-8"))
        if config.get("process_layout"):
            layout = (self.root / config["process_layout"]).resolve()
            if not layout.is_relative_to(self.root):
                raise ValueError("工艺布局须位于固定设备场景目录")
            self.process_layout = json.loads(layout.read_text(encoding="utf-8"))
        if config.get("contact_layout"):
            layout = (self.root / config["contact_layout"]).resolve()
            if not layout.is_relative_to(self.root):
                raise ValueError("接触布局须位于固定设备场景目录")
            self.contact_layout = json.loads(layout.read_text(encoding="utf-8"))
        # Authenticate the local model once before any paid model call.
        if interfaces_only and not config.get("robotcell_io"):
            raise ValueError("仅支持已绑定接口的装配模型。")
        self.model = _interface_model(self.identity) if interfaces_only else load_model(self.identity)
        self.joints = {}
        names = {p["body"]: p["aml_path"] for p in self.manifest["placements"] if p["body"]}
        owners = {p["body"]: p.get("aml_id") for p in self.manifest["placements"] if p["body"]}
        channels = {(p["component_id"], p["source_id"]): p for p in self.channels or []}
        joint_bodies = {}
        import mujoco
        for n, joint in enumerate(j for j in self.manifest["joints"] if j["status"] == "active_preview"):
            name = joint["mjcf_joint"]
            n = joint.get("interface_index", n)
            if type(n) is not int or n < 0:
                raise ValueError("关节接口编号无效或重复：" + name)
            key = f"j{n+1:03d}"
            channel = None
            if self.channels:
                channel = channels.pop((owners[joint["assembly"]],joint["source_id"]), None)
                if channel is None:
                    continue  # e.g. a passive finger has no independent PLC position channel
                key = channel["axis"]
            if key in self.joints:
                raise ValueError("重复的关节接口编号：" + key)
            idx = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_JOINT, name)
            if idx < 0 or not self.model.jnt_limited[idx]:
                raise ValueError("模型关节不存在或缺限位：" + name)
            lo, hi = map(float, self.model.jnt_range[idx])
            zero = float(self.model.qpos0[self.model.jnt_qposadr[idx]])
            if not lo-1e-8 <= zero <= hi+1e-8:
                # Keep source initial pose in the preview, but do not offer an
                # initial-out-of-range joint as a controllable device resource.
                if channel:
                    raise ValueError(f"{name} 轴初始值超出行程")
                continue
            unit = "degree" if self.model.jnt_type[idx] == mujoco.mjtJoint.mjJNT_HINGE else "mm"
            self.joints[key] = {"id": key, "joint": name, "resource": names[joint["assembly"]],
                                "joint_label": joint["joint"], "unit": unit,
                                "native_range": [lo, hi], "initial": round(1000*(zero-lo)/(hi-lo)),
                                "initial_native": zero,
                                "fb": f"{key}_fb", "cmd": f"{key}_cmd",
                                "fb_addr": 30+2*n, "cmd_addr": 31+2*n,
                                "max_speed": float(config["virtual_speed_per_s"])}
            if channel:
                expected_unit = "deg" if unit == "degree" else "mm"
                native_step = channel["per_count"] * (math.pi/180 if unit == "degree" else .001)
                rng = channel["raw_range"]
                if (channel["unit"] != expected_unit or
                        any(abs(v * native_step - bound) > native_step+1e-8
                            for v, bound in zip(rng,(lo,hi))) or
                        not rng[0] <= round(zero/native_step) <= rng[1]):
                    raise ValueError(f"{name} 的单位、比例或行程与模型不符")
                self.joints[key].update({k:channel[k] for k in
                    ("fb","cmd","fb_addr","cmd_addr","raw_range","per_count","source_id","component_id")})
                self.joints[key].update(native_step=native_step, initial=round(zero/native_step))
            joint_bodies.setdefault(int(self.model.jnt_bodyid[idx]), []).append(key)
        if channels:
            raise ValueError("有轴信号未找到对应的运动关节：" + str(list(channels)))
        self.carried_resources = {}
        for name, resource in names.items():
            body = mujoco.mj_name2id(self.model, mujoco.mjtObj.mjOBJ_BODY, name)
            while body > 0:
                for key in joint_bodies.get(body, []):
                    if resource != self.joints[key]["resource"]:
                        self.carried_resources.setdefault(key, set()).add(resource)
                body = int(self.model.body_parentid[body])
        self.selected = []
        self.transport = None
        self.revision = False
        self.terminal_positions = []
        self.timing_requirements = []

        if interfaces_only:
            # This tree is only used to resolve identities, limits and initial values.
            self.model = None

    def named_resources(self, request):
        tokens = set(re.findall(r"[A-Za-z0-9_]+", request.casefold()))
        return {part for j in self.joints.values() for part in j["resource"].split("/")[1:]
                if part.casefold() in tokens}

    def bind_dialogue_selection(self, data, request, previous):
        named = self.named_resources(request)
        self.revision = bool(data.get("revision"))
        if self.revision and previous is None:
            raise ValueError("没有同一模型的已验收工程可供修订")
        if self.revision and data["joints"] != previous["joints"]:
            raise ValueError("定向修改必须保持上一版本的设备绑定")
        if data.get("gripper") is not None:
            self.select_gripper(data["gripper"], data["joints"])
        else:
            self.select_ids(data["joints"])
        transport = data["transport"]
        if transport is not None:
            if (not isinstance(transport, dict) or set(transport) != {"carrier", "payload"}
                    or data["joints"] != [transport["carrier"]] or not isinstance(transport["payload"], str)
                    or transport["payload"] not in self.carried_resources.get(transport["carrier"], set())):
                raise ValueError("随动设备必须由所选载体实际承载，joints 只列该载体关节")
        self.transport = transport
        refs = data["reference_only"]
        if not isinstance(refs, dict) or set(refs) - named or not all(
                isinstance(reason, str) and reason.strip() for reason in refs.values()):
            raise ValueError("reference_only 须引用点名设备并注明只作参照的原因")
        selected_resources = {part for j in self.selected for part in j["resource"].split("/")[1:]}
        if self.use_gripper:
            selected_resources.add(self.gripper["device"])
        if transport:
            selected_resources.update(transport["payload"].split("/")[1:])
        if selected_resources & refs.keys():
            raise ValueError("已为其选择运动关节的设备不能同时列为只作参照")
        missing = named - selected_resources - refs.keys()
        if missing:
            raise ValueError("漏选点名设备：" + ", ".join(sorted(missing)))
        self.bind_terminal_positions(data["terminal_positions"])
        timings = data["timing_requirements"]
        if not isinstance(timings, list) or len(timings) > 64:
            raise ValueError("明确反馈时限须为最多64项的数组")
        for rule in timings:
            if not isinstance(rule, dict) or set(rule) != {"label", "min_s", "max_s", "count"}:
                raise ValueError("反馈时限须包含 label、min_s、max_s、count")
            lo, hi, count = rule["min_s"], rule["max_s"], rule["count"]
            if (not all(type(n) in (int, float) and math.isfinite(n) for n in (lo, hi))
                    or not 0 <= lo < hi <= 180 or type(count) is not int or not 1 <= count <= 64
                    or not isinstance(rule["label"], str) or not rule["label"].strip()):
                raise ValueError("反馈时限的区间、次数或说明无效")
        self.timing_requirements = timings
        return self.device_model()

    def bind_terminal_positions(self, requests):
        if not isinstance(requests, list):
            raise ValueError("terminal_positions 须为列表")
        selected = {j["id"]: j for j in self.selected}
        normalized = {}
        for req in requests:
            if not isinstance(req, dict) or set(req) != {"joint", "mode", "value", "tolerance", "unit"}:
                raise ValueError("终态位置须指定关节、原始物理量及误差")
            key = req["joint"]
            if not isinstance(key, str) or key not in selected or key in normalized:
                raise ValueError("终态位置必须引用已选且未重复的关节")
            joint = selected[key]
            if req["unit"] != joint["unit"] or req["mode"] not in ("absolute", "relative_initial"):
                raise ValueError("终态位置单位或参考系不匹配：" + key)
            value, tolerance = req["value"], req["tolerance"]
            if not all(type(n) in (int, float) and math.isfinite(n) for n in (value, tolerance)) or tolerance <= 0:
                raise ValueError("终态位置及误差必须为有限数，误差须为正")
            factor = math.pi / 180 if joint["unit"] == "degree" else .001
            lo, hi = joint["native_range"]
            native = value * factor
            if req["mode"] == "relative_initial":
                native += joint["initial_native"]
            if not lo <= native <= hi:
                raise ValueError("终态位置超出模型行程：" + key)
            scale = joint.get("native_step", (hi-lo)/1000)
            center = (native if "native_step" in joint else native-lo) / scale
            # An integer feedback reading covers half a count on either side.
            margin = tolerance * factor / scale - .5
            if margin <= 0 or math.ceil(center - margin) > math.floor(center + margin):
                raise ValueError("现有反馈分辨率不足以验证终态位置误差：" + key)
            normalized[key] = {**req, "signal": joint["fb"], "center": center, "margin": margin}
        self.terminal_positions = list(normalized.values())

    def add_terminal_acceptance(self, spec):
        used = {a["id"] for a in spec["acceptance"]}
        n = 1
        for p in self.terminal_positions:
            while f"AC{n}" in used:
                n += 1
            spec["acceptance"].append({"id": f"AC{n}", "type": "region_containment", "asset": p["joint"],
                "desc": f"{p['joint']} 终态按设备量程换算核验 {p['mode']} {p['value']}±{p['tolerance']} {p['unit']}",
                "signals": [p["signal"]], "region_center": [p["center"]], "tolerance": p["margin"], "check_at": "end"})
            n += 1

    def select_ids(self, ids):
        if not isinstance(ids, list) or not 1 <= len(ids) <= 24 or not all(
                isinstance(x, str) and x in self.joints for x in ids) or len(set(ids)) != len(ids):
            raise ValueError("设备选择必须引用1～24个不同的现有关节")
        self.selected = [self.joints[x] for x in ids]
        self.use_gripper = False
        self.transport = None
        self.terminal_positions = []
        # Retain only the per-joint interface after preflight; the child owns
        # the loaded model, so do not keep a second large scene alive.
        self.model = None
        return self.device_model()

    def select_gripper(self, component_id, axes=()):
        """Select explicitly, so unrelated position tasks cannot move a finger."""
        if not self.gripper or component_id != self.gripper["component_id"]:
            raise ValueError("夹爪没有对应的仿真配置")
        if not isinstance(axes, (list, tuple)):
            raise ValueError("夹爪附带的轴必须是关节编号列表")
        if axes:
            self.select_ids(list(axes))
        else:
            self.selected, self.transport = [], None
            self.terminal_positions, self.timing_requirements = [], []
        self.timing_requirements = []
        self.use_gripper = True
        return self.device_model()

    def validate_plan(self, plan, spec):
        from .test_plan import TestPlanError, validate_test_plan
        if self.use_gripper:
            validate_test_plan(plan, spec, gripper=self.gripper)
        for check in plan["path_checks"]:
            if any(c == {"signal": "cycle_done", "equals": True} for rule in check.get("holds", [])
                   for c in rule["all"]):
                raise TestPlanError("cycle_done 是任务最终完成信号，不能用 holds 要求完成前持续为真。"
                                    "在最终路点或 completion 检查即可；检查重复周期要用 timing。")
        def has_motion(joint, check):
            feedback = joint["fb"]
            low = high = joint["initial"]
            for point in check["points"]:
                target, margin = point["values"][feedback], point["tolerance"][feedback]
                low, high = max(low, target - margin), min(high, target + margin)
            return math.ceil(low) > math.floor(high)

        ordered = [c for c in plan["path_checks"] if c.get("terminal") and len(c["points"]) > 1]
        main_paths = [check for check in ordered if all(has_motion(j, check) for j in self.selected)]
        if self.use_gripper:
            switches = [self.gripper["points"][r]["name"] for r in ("opened", "closed")]
            main_paths = [c for c in main_paths if any(
                any(p["states"].get(name) is True for name in switches) for p in c["points"]
            )]
        if not main_paths:
            raise TestPlanError("一条 terminal:true 主路径须按序覆盖所有设备的实际位移和终态。"
                                "合并顺序相关的阶段到同一条路径；不能仅在分散的单点检查中覆盖。")
        for expected in self.timing_requirements:
            lo, hi = expected["min_s"], expected["max_s"]
            intervals = {(r["from_step"],r["to_step"]) for check in main_paths for r in check.get("timing", [])
                         if math.isclose(r["min_s"], lo, abs_tol=1e-6) and math.isclose(r["max_s"], hi, abs_tol=1e-6)}
            if len(intervals) < expected["count"]:
                raise TestPlanError(f"主路径 timing 缺少 {expected['label']} 的反馈窗口："
                                    f"[{lo}, {hi}] 秒，至少 {expected['count']} 个不同间隔")

    def device_model(self):
        points, axes = [], []
        taken = set(self.document.get("reserved_bits", []))
        for name, direction, address, meaning in (
            ("run", "input", "%QX0.0", "使能：低电平从站保持当前位置"),
            ("cycle_start", "input", "%QX0.1", "启动所要求的完整动作"),
            ("cycle_reset", "input", "%QX0.2", "复位程序状态"),
            ("cycle_done", "output", "%QX1.0", "任务全部完成，须等待实际反馈"),
            ("cycle_busy", "output", "%QX1.1", "工艺执行中"),
        ):
            if address in taken:
                i = 16
                while f"%QX{i//8}.{i%8}" in taken:
                    i += 1
                address = f"%QX{i//8}.{i%8}"
            taken.add(address)
            points.append(dict(name=name, dir=direction, type="BOOL", range=None, address=address, signal=meaning))
        for j in self.selected:
            counts = j.get("raw_range", [0,1000])
            unit = "count" if "native_step" in j else "permille"
            note = (f"{j['resource']} {j['joint_label']} 的位置千分位：0为模型下限，1000为上限，"
                    f"初始={j['initial']}；物理单位 {j['unit']}，原生SI范围={j['native_range']}（rad或m）")
            if "native_step" in j:
                note = (f"{j['resource']} {j['joint_label']} 有符号位置计数，初始={j['initial']}，"
                        f"物理位置 = 计数 × {j['per_count']} {j['unit']}，使用 INT 计数控制和验收")
            for target in self.terminal_positions:
                if target["joint"] == j["id"]:
                    note += (f"；已确定终态反馈目标为 {round(target['center'])} {unit}，允许整数区间 "
                             f"[{math.ceil(target['center']-target['margin'])}, {math.floor(target['center']+target['margin'])}]。"
                             "使用该换算值，不要另行计算终态目标")
            for role in ("fb", "cmd"):
                points.append(dict(name=j[role], dir="input" if role=="fb" else "output", type="INT",
                                   range=counts, address=f"%QW{j[role+'_addr']}", unit=unit,
                                   signal=note + ("；真实仿真反馈" if role=="fb" else "；PLC位置目标")))
            axes.append(dict(axis=j["id"], type="rotary_finite" if j["unit"]=="degree" else "linear",
                             stroke=counts, unit=unit, poswin=3,
                             limits={"vmax": j["max_speed"] * (counts[1]-counts[0])/1000}, defaults=None,
                             io={k:j[k] for k in ("fb","cmd")}))
        devices = [{"name": j["resource"]} for j in self.selected]
        if self.use_gripper:
            points.extend(dict(p) for p in self.gripper["points"].values())
            devices.append({"name":self.gripper["device"]})
        if self.transport:
            devices.append({"name": self.transport["payload"] + "（由 " + self.transport["carrier"] + " 承载随动）"})
        return {"station": self.document["name"], "io_points": points, "kinematics": {"axes":axes}, "devices": devices}

    def generate(self, spec, _device=None):
        indexed = {p["name"]:p for p in spec["io_list"]}
        expected = {p["name"]:p for p in self.device_model()["io_points"]}
        if set(indexed) != set(expected) or any(
            indexed[name].get(k) != p[k] for name,p in expected.items()
            for k in ("dir","type","range","address")
        ):
            raise ValueError("任务IO偏离固定设备绑定")
        mapped = []
        for j in self.selected:
            for role, direction, quantity in (("fb","input","position"),("cmd","output","target")):
                mapped.append({"plc_var":j[role],"dir":direction,"type":"float",
                               "bind":{"asset":j["id"],"quantity":quantity,"range":j["native_range"]},
                               "modbus":{"plc_addr":f"%QW{j[role+'_addr']}","plc_encoding":"int16_scaled"}})
        byte, bit = map(int,expected["run"]["address"][3:].split("."))
        scene = {"backend":"fixed_joint_mjcf_v1", "scene_id":spec["task_id"],
                 "model_ref":self.identity, "joints":self.selected, "io_map":mapped,
                 "enable":{"signal":"run","bit":byte*8+bit}, "assets":[{"id":j["id"]} for j in self.selected]}
        if self.use_gripper:
            scene["gripper"] = self.gripper
            if self.selected:
                # Mixed-axis programs start from the measured assembly pose, often far from zero.
                scene["enable"]["require_initial_match"] = True
            scene["assets"].append({"id":self.gripper["component_id"]})
            for role,p in self.gripper["points"].items():
                mapped.append({"plc_var":p["name"],"dir":p["dir"],"type":"bool",
                               "bind":{"asset":self.gripper["component_id"],"quantity":role},
                               "modbus":{"plc_addr":p["address"],"plc_encoding":"bool"}})
        return {"scene":scene,"io_map":mapped}

    def build_artifacts(self, scene, _spec, folder):
        folder = Path(folder)
        (folder / "io_map.json").write_text(json.dumps(scene["io_map"],indent=2),encoding="utf-8")
        # Self-contained scene descriptor fingerprints the shared, immutable
        # source meshes. Do not copy ~100 MB of identical meshes each round.
        return scene["io_map"]

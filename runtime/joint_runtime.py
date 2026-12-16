"""Position-command virtual station for arbitrary MuJoCo hinge/slide joints.

This backend is kinematic: it enforces device ranges and speed, moves actual
MuJoCo joint coordinates, and exposes measured coordinate feedback. It is not a
force, collision or welding-process simulator.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
import time
import xml.etree.ElementTree as ET

if __name__ == "__main__" and os.environ.get("CSP_STUDIO_SOFTWARE_GL") == "1":
    from software_gl import activate_software_gl
    activate_software_gl()

import mujoco
import numpy as np
from pymodbus.client import ModbusTcpClient


def model_assets(path):
    """Resolve explicit model assets and reject unbound includes or external paths."""
    path = Path(path).resolve()
    xml = ET.parse(path).getroot()
    if xml.findall(".//include"):
        raise ValueError("固定模型需使用展开后的 MJCF，不接受未绑定的 include")
    compiler = xml.find("compiler")
    meshdir = compiler.get("meshdir", "") if compiler is not None else ""
    texturedir = compiler.get("texturedir", "") if compiler is not None else ""
    assetdir = compiler.get("assetdir", "") if compiler is not None else ""
    assets = {}
    for asset in xml.findall("asset/*[@file]"):
        suffix = meshdir if asset.tag == "mesh" else texturedir if asset.tag == "texture" else ""
        member = (path.parent / (suffix or assetdir) / asset.attrib["file"]).resolve()
        if not member.is_relative_to(path.parent):
            raise ValueError("模型资产不在固定场景目录内")
        key = member.relative_to(path.parent).as_posix()
        if key not in assets:
            assets[key] = member
    return assets


def asset_digest(path):
    fingerprints = {name: hashlib.sha256(p.read_bytes()).hexdigest() for name,p in model_assets(path).items()}
    return hashlib.sha256(json.dumps(fingerprints, sort_keys=True).encode()).hexdigest()


def load_model(reference, process=None, *, collision_only=False):
    path = Path(reference["model"])
    if hashlib.sha256(path.read_bytes()).hexdigest() != reference["sha256"] or asset_digest(path) != reference["assets_sha256"]:
        raise ValueError("固定模型或网格发生变化，拒绝用其他物理场景验收")
    if process:
        if str(path).isascii():
            spec = mujoco.MjSpec.from_file(str(path))
        else:
            spec = mujoco.MjSpec.from_string(path.read_text(encoding="utf-8"),
                                             assets={n:p.read_bytes() for n,p in model_assets(path).items()})
        if "physics" in process:
            try:
                from .contact_physics import add_contact_physics
            except ImportError:
                from contact_physics import add_contact_physics
            physics = process["physics"]
            if (collision_only and physics.get("preview_inertia") and not spec.pairs
                    and all(geom.contype == geom.conaffinity == 0 for geom in spec.geoms)):
                for geom in list(spec.geoms):
                    spec.delete(geom)
                for mesh in list(spec.meshes):
                    spec.delete(mesh)
            add_contact_physics(spec, physics)
            return spec.compile()
        if process.get("kind") == "agent_motion_program_v1":
            for name, obj in process["objects"].items():
                body = spec.worldbody.add_body(name="program_" + name, pos=obj["position"],
                                               quat=obj.get("quaternion", [1, 0, 0, 0]))
                body.add_freejoint(name=obj["joint"])
                body.add_geom(name="program_" + name + "_surface", type=mujoco.mjtGeom.mjGEOM_BOX,
                              size=[size / 2 for size in obj["size_m"]], rgba=obj.get("rgba", [.12, .54, .95, 1.]),
                              contype=0, conaffinity=0, mass=1.)
            return spec.compile()
        # Frozen pre-program-format artifacts retain their original replay semantics.
        body = spec.worldbody.add_body(name="process_panel", pos=process["stations"]["pickup"], quat=process["part_quat"])
        body.add_freejoint(name="process_panel_free")
        body.add_geom(name="process_panel_surface", type=mujoco.mjtGeom.mjGEOM_BOX,
                      size=[size/2 for size in process["part_size_m"]], rgba=[0.12, .54, .95, 1.],
                      contype=0, conaffinity=0, mass=1.)
        return spec.compile()
    if not str(path).isascii():
        return mujoco.MjModel.from_xml_string(path.read_text(encoding="utf-8"),
                                             assets={n:p.read_bytes() for n,p in model_assets(path).items()})
    return mujoco.MjModel.from_xml_path(str(path))


class VirtualGripper:
    """A single configured simulated joint with position switches, never a force measurement."""
    def __init__(self, model, config):
        self.config = config
        joint = model.joint(config["joint"])
        angular = joint.type[0] == mujoco.mjtJoint.mjJNT_HINGE
        if (config.get("mode") != "simulation_only" or not joint.limited[0]
                or joint.type[0] not in (mujoco.mjtJoint.mjJNT_HINGE, mujoco.mjtJoint.mjJNT_SLIDE)
                or config["unit"] != ("deg" if angular else "mm")):
            raise ValueError("夹爪必须绑定有界的仿真关节且单位匹配")
        self.address = int(joint.qposadr[0])
        self.factor = math.pi/180 if angular else .001
        self.goals = {role: config[role]*self.factor for role in ("open","close")}
        self.tolerance = config["tolerance"] * self.factor
        self.speed = config["speed_per_s"] * self.factor
        lo,hi = joint.range
        if (not all(lo <= v <= hi for v in self.goals.values())
                or not 0 < 2*self.tolerance < abs(self.goals["open"]-self.goals["close"])
                or not math.isfinite(self.speed) or self.speed <= 0):
            raise ValueError("夹爪运动超过行程、开合窗口重叠或速度无效")

    def switches(self, data):
        q = data.qpos[self.address]
        return {name:bool(abs(q-self.goals[role])<=self.tolerance)
                for name,role in (("opened","open"),("closed","close"))}

    def advance(self, data, commands, dt):
        if (not isinstance(commands,dict) or set(commands) != {"open","close"}
                or not all(type(v) is bool for v in commands.values())):
            raise ValueError("夹爪需要两个布尔指令")
        if commands["open"] and commands["close"]:
            raise ValueError("夹爪开合指令冲突")
        for role, active in commands.items():
            if active:
                err = self.goals[role] - data.qpos[self.address]
                limit = self.speed * dt
                data.qpos[self.address] += max(-limit, min(limit, err))


class JointPlant:
    def __init__(self, model, bindings, gripper=None):
        self.model, self.data = model, mujoco.MjData(model)
        self.axes = {}
        self.encoding = {}
        seen = set()
        for b in bindings:
            jid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_JOINT, b["joint"])
            if (jid < 0 or jid in seen or model.jnt_type[jid] not in
                    (mujoco.mjtJoint.mjJNT_SLIDE, mujoco.mjtJoint.mjJNT_HINGE) or not model.jnt_limited[jid]):
                raise ValueError("关节缺失、重复或非有界标量关节：" + b["joint"])
            seen.add(jid)
            lo, hi = map(float, model.jnt_range[jid])
            if [lo, hi] != b["native_range"] or not 0 < b["max_speed"] <= 100000:
                raise ValueError("模型关节限位或虚拟速度配置不匹配")
            if "native_step" in b:
                scale, bounds = b["native_step"], b["raw_range"]
                if (not math.isfinite(scale) or scale <= 0 or not -32768 <= bounds[0] < bounds[1] <= 32767
                        or any(abs(raw*scale-limit) > scale+1e-8 for raw,limit in zip(bounds,(lo,hi)))):
                    raise ValueError("关节计数范围或比例与模型不符")
                self.encoding[b["id"]] = (0., scale, *bounds)
            else:
                self.encoding[b["id"]] = (lo, (hi-lo)/1000, 0, 1000)
            self.axes[b["id"]] = (int(model.jnt_qposadr[jid]), lo, hi, b["max_speed"])
        self.gripper = VirtualGripper(model, gripper) if gripper else None
        if self.gripper and any(a[0] == self.gripper.address for a in self.axes.values()):
            raise ValueError("同一关节不可同时接位置和开合指令")
        mujoco.mj_forward(model, self.data)

    def feedback(self):
        result = {}
        for name, (adr, _, _, _) in self.axes.items():
            offset, scale, low, high = self.encoding[name]
            result[name] = min(high, max(low, round((self.data.qpos[adr]-offset)/scale)))
        return result

    def step(self, commands, enabled, dt, *, gripper_commands=None):
        if not math.isfinite(dt) or not 0 <= dt <= .1:
            raise ValueError("Invalid virtual servo step interval")
        if gripper_commands is not None and self.gripper is None:
            raise ValueError("未配置夹爪")
        if enabled:
            if self.gripper:
                self.gripper.advance(self.data, gripper_commands, dt)
            for name, (adr, lo, hi, speed) in self.axes.items():
                offset, scale, low, high = self.encoding[name]
                value = min(high, max(low, commands[name]))
                target = offset + scale * value
                step = speed*(hi-lo)*dt/1000
                error = target-self.data.qpos[adr]
                self.data.qpos[adr] = min(hi, max(lo, self.data.qpos[adr]+max(-step,min(step,error))))
        self.data.time += dt
        mujoco.mj_forward(self.model,self.data)
        if not np.isfinite(self.data.qpos).all():
            raise RuntimeError("Nonfinite joint feedback")


def grouped(addrs, max_span=120):
    """Split Modbus addresses into blocks; holes are never written."""
    blocks = []
    for x in sorted(set(addrs)):
        if not blocks or x != blocks[-1][-1]+1 or len(blocks[-1]) >= max_span:
            blocks.append([x])
        else:
            blocks[-1].append(x)
    return blocks


class JointFrameStream:
    """Render snapshots on a separate thread so the display cannot block PLC I/O."""
    def __init__(self, model, path, joints=()):
        self.samples = Queue(maxsize=1)
        self.stopped = Event()
        self.presentable = Event()
        self.model, self.path, self.joints = model, Path(path), joints

    def submit(self, data):
        if self.stopped.is_set():
            return
        sample = (data.time, data.qpos.copy())
        try:
            self.samples.get_nowait()
        except Empty:
            pass
        self.samples.put_nowait(sample)

    def render(self):
        frame = None
        try:
            try:
                from .frame_stream import FramePublisher
            except ImportError:
                from frame_stream import FramePublisher
            # Physics and the viewport each own an MjData. The immutable
            # geometry and dynamics model can be shared.
            model = self.model
            data = mujoco.MjData(model)
            mujoco.mj_forward(model, data)
            center, distance = viewport_camera(model, data, self.joints)
            print("[display] Initializing MuJoCo renderer", flush=True)
            frame = FramePublisher(model, self.path, fps=20, lookat=center, distance=distance)
            print("[display] MuJoCo renderer ready", flush=True)
            while not self.stopped.is_set():
                try:
                    time_state, qpos = self.samples.get(timeout=.25)
                except Empty:
                    continue
                data.time, data.qpos[:] = time_state, qpos
                mujoco.mj_forward(model, data)
                frame.publish(data)
                if self.path.exists():
                    self.presentable.set()
                self.stopped.wait(.05)
        except Exception as exc:
            print(f"[display] Renderer unavailable: {exc!r}", flush=True)
        finally:
            self.stopped.set()
            if frame:
                frame.close()

    def close(self):
        self.stopped.set()


def viewport_camera(model, data, joint_names):
    """Frame the moving bodies using the model hierarchy and its actual geometry."""
    roots = {int(model.jnt_bodyid[model.joint(name).id]) for name in joint_names}
    moving = set(roots)
    for body in range(1, model.nbody):
        if int(model.body_parentid[body]) in moving:
            moving.add(body)
    geometries = np.flatnonzero(np.isin(model.geom_bodyid, list(moving)))
    if not len(geometries):
        return model.stat.center.copy(), 1.5 * model.stat.extent
    centers = data.geom_xpos[geometries]
    radii = model.geom_rbound[geometries, None]
    low, high = np.min(centers-radii, axis=0), np.max(centers+radii, axis=0)
    return (low+high)/2, max(.65, 1.9 * float(np.linalg.norm(high-low)))


def plc_loop(plant, scene, args, frame, clock):
    process = bool(scene.get("process"))
    bindings = scene.get("process_channels", scene["joints"])
    client = ModbusTcpClient(args.plc_host, port=args.plc_port, timeout=1, retries=2)
    commands = {j["cmd_addr"]:j["id"] for j in bindings}
    feedback = {j["fb_addr"]:j["id"] for j in bindings}
    feedback.update({address: name for name, address in scene.get("process_telemetry", {}).items()})
    read = grouped(commands)
    write = grouped(feedback)
    ready, previous = False, clock()
    bit = scene["enable"]["bit"]
    sync_on_enable = scene["enable"].get("require_initial_match", False)
    was_enabled = False
    aligned = not sync_on_enable
    bits = {}
    if scene.get("gripper"):
        for role, point in scene["gripper"]["points"].items():
            byte, offset = map(int,point["address"][3:].split("."))
            bits[role] = byte*8+offset
        if len(set(bits.values())) != 4 or bit in bits.values():
            raise ValueError("夹爪与使能地址冲突")
    bit_span = (max([bit, *bits.values()])//16+1)*16
    try:
        if not client.connect():
            raise ConnectionError("OpenPLC Modbus connection failed")
        while frame is None or not frame.stopped.is_set():
            t = clock()
            states = client.read_coils(address=0, count=bit_span, slave=1)
            if states.isError():
                raise ConnectionError("读取设备使能失败")
            received = {}
            for block in read:
                resp = client.read_holding_registers(address=block[0], count=len(block), slave=1)
                if resp.isError():
                    raise ConnectionError("读取关节目标失败")
                for addr, value in zip(block, resp.registers, strict=True):
                    received[commands[addr]] = value if value < 32768 else value-65536
            elapsed = t-previous
            enabled = bool(states.bits[bit])
            if sync_on_enable:
                # Never apply power-up zeros, including on a later re-enable. The PLC must
                # first echo measured positions in a disabled scan, and start with those counts.
                if not enabled:
                    aligned = received == plant.feedback()
                elif not was_enabled and (not aligned or received != plant.feedback()):
                    raise ValueError("位置目标尚未与关节反馈同步，拒绝使能。请先停用并等待位置同步")
            was_enabled = enabled
            if bits:
                grip = {role:bool(states.bits[bits[role]]) for role in ("open","close")}
                plant.step(received, enabled, min(.1,elapsed), gripper_commands=grip)
                measured = plant.gripper.switches(plant.data)
                # Clear the previous switch first even if one scan covers the entire stroke.
                for role, value in sorted(measured.items(), key=lambda item: item[1]):
                    if client.write_coil(address=bits[role],value=value,slave=1).isError():
                        raise ConnectionError("夹爪到位反馈写入失败")
            else:
                plant.step(received, enabled, elapsed if process else min(.1, elapsed))
            previous = t
            positions = plant.feedback()
            for block in write:
                resp = client.write_registers(address=block[0], values=[positions[feedback[a]] & 0xffff for a in block], slave=1)
                if resp.isError():
                    raise ConnectionError("写入关节实际反馈失败")
            if not ready and aligned and (frame is None or frame.presentable.is_set()):
                print("PLC 回环已启动；PLC 物理反馈已就绪", flush=True)
                ready = True
            if frame:
                frame.submit(plant.data)
            time.sleep(max(0., .01-(clock()-t)))
    finally:
        client.close()


def online(args, clock=time.perf_counter):
    scene = json.loads(Path(args.scene).read_text(encoding="utf-8"))
    process = scene.get("process")
    model = load_model(scene["model_ref"], process)
    if process and "physics" in process:
        try:
            from .contact_physics import ContactPlant
        except ImportError:
            from contact_physics import ContactPlant
        plant = ContactPlant(model, process)
    elif process and process.get("kind") == "agent_motion_program_v1":
        try:
            from .program_plant import ProgramPlant
        except ImportError:
            from program_plant import ProgramPlant
        plant = ProgramPlant(model, process)
    elif process:
        try:
            from .process_plant import ProcessPlant
        except ImportError:
            from process_plant import ProcessPlant
        plant = ProcessPlant(model, process)
    else:
        plant = JointPlant(model, scene["joints"], scene.get("gripper"))
    if not args.frame_output:
        plc_loop(plant, scene, args, None, clock)
        return

    frame = JointFrameStream(plant.model, args.frame_output, [j["joint"] for j in (process or scene)["joints"]])
    errors = []

    def exchange():
        try:
            plc_loop(plant, scene, args, frame, clock)
        except Exception as exc:
            errors.append(exc)
        finally:
            frame.close()

    worker = Thread(target=exchange, name="joint-plc", daemon=True)
    worker.start()
    try:
        # Own the window and context on the runtime's main thread, as the
        # legacy scene does. Exchange continues on its own clock.
        frame.render()
    finally:
        frame.close()
        worker.join(timeout=2)
    if errors:
        raise errors[0]


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--scene", required=True)
    p.add_argument("--plc-host", default="127.0.0.1")
    p.add_argument("--plc-port", type=int, default=502)
    p.add_argument("--frame-output")
    online(p.parse_args())

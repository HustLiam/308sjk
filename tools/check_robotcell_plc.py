"""核对 ST010 夹爪的已生成程序。加 --run 时只连接本次新建的本机临时 OpenPLC。"""

import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import requests
from pymodbus.exceptions import ModbusException

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "src/pipeline")]

from compiler_guard import ensure_local_compiler
from mujoco_verdict import Collector, build_channels
from openplc_client import OpenPLCClient
from test_plan_runtime import evaluate_path_checks, execute_test_plan
from xml2st import convert

from agent.aml_parser import build_io_list
from agent.device_scene import FixedJointScene, fixed_scene_binding, sha
from agent.pipeline import PLCGenerator
from agent.robotcell_handoff import require
from agent.test_plan import validate_test_plan
from runtime.joint_runtime import JointPlant, plc_loop

SAMPLE = ROOT / "examples/robotcell/ST010_gripper_plc"
HOST = "127.0.0.1"
IMAGE = "sha256:d2a75b51d8e5737ed4be5dd8006a0abbf3f572483b7c881210db050db09bde50"


def load(path):
    return path.read_text(encoding="utf-8-sig")


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf8")


def frozen_inputs():
    task = json.loads(load(SAMPLE / "plan.json"))
    plan = json.loads(load(SAMPLE / "test_plan.json"))
    xml = SAMPLE / "plcopen.xml"
    text = load(xml)
    # The frozen byte hash was taken on Windows. Restore its CRLF even on an LF checkout.
    require(
        hashlib.sha256(text.replace("\n", "\r\n").encode()).hexdigest() == task["xml_sha256"],
        "PLCopen XML 与任务记录不符",
    )
    spec = dict(task_id=plan["task_id"], io_list=task["io_list"], acceptance=[])
    ok, errors = PLCGenerator(None, no_cards=True).gate(text, task["io_list"])
    require(ok, str(errors))
    ok, st, errors = convert(xml)
    require(ok, str(errors))
    for p in task["io_list"]:
        if p["dir"] == "input":
            require(
                not re.search(r"\b" + re.escape(p["name"]) + r"\s*:=", st, re.I),
                "输入被程序写入 " + p["name"],
            )
    # Validate the interval contract separately for lx versions whose plan reader only accepts waypoints.
    (check,) = plan["path_checks"]
    timing = check.pop("timing")
    require(
        timing
        == [
            dict(from_step=a, to_step=b, min_s=task["min_s"], max_s=task["max_s"])
            for a, b in task["timing_steps"]
        ]
        and timing,
        "验收时间窗口与原始任务不符",
    )
    require(
        all(1 <= r["from_step"] < r["to_step"] <= len(check["points"]) for r in timing), "计时路点不存在"
    )
    validate_test_plan(plan, spec)
    return task, plan, spec, timing, st


def connected_collector(port):
    """HTTP can report RUNNING before Modbus has completed the first PLC scan."""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        data = None
        ready = False
        try:
            data = Collector(HOST, port)
            reply = data.cli.read_holding_registers(address=20, count=1, slave=1)
            if not reply.isError() and reply.registers == [4]:
                ready = True
                return data
        except (OSError, ModbusException, AssertionError):
            pass
        finally:
            if data and not ready:
                data.cli.close()
        time.sleep(0.25)
    raise TimeoutError("OpenPLC 程序标识未就绪，未发送启动信号")


@contextmanager
def isolated_plc(st, output, program_name="st010_gripper"):
    cid = subprocess.check_output(
        [
            "docker",
            "run",
            "--pull",
            "never",
            "--rm",
            "-d",
            "-p",
            HOST + "::8080",
            "-p",
            HOST + "::502",
            IMAGE,
        ],
        text=True,
    ).strip()
    try:
        info = json.loads(subprocess.check_output(["docker", "inspect", cid]))[0]
        require(info["Id"] == cid and info["Image"] == IMAGE, "容器身份不一致")

        def port(number):
            (binding,) = info["NetworkSettings"]["Ports"][f"{number}/tcp"]
            require(binding["HostIp"] == HOST, "端口须绑定本机回环地址")
            return int(binding["HostPort"])

        url = f"http://{HOST}:{port(8080)}"
        compiler = ensure_local_compiler(url, container=cid)
        require(
            compiler.get("container_id") == cid and compiler.get("optimizer") == "bypassed",
            "编译环境不符",
        )
        plc = OpenPLCClient(base_url=url)
        for attempt in range(30):
            try:
                plc.login()
                break
            except requests.ConnectionError:
                if attempt == 29:
                    raise
                time.sleep(1)
        plc.upload_and_compile(st, program_name)
        ok, log = plc.wait_compilation()
        save(output / "compile.json", dict(compiler=compiler, success=ok, log=log))
        require(ok and plc.start() == "RUNNING", "OpenPLC 编译或启动失败，请看 compile.json")
        yield port(502)
    finally:
        subprocess.run(["docker", "stop", "-t", "5", cid], check=True, stdout=subprocess.DEVNULL)


class ControlCoils:
    """Restrict the plan executor's full-coil mask to the three external inputs."""

    def __init__(self, client, bits):
        self.client, self.bits = client, bits

    def read_coils(self, **kwargs):
        return self.client.read_coils(**kwargs)

    def read_holding_registers(self, **kwargs):
        return self.client.read_holding_registers(**kwargs)

    def write_coils(self, address, values, slave):
        for bit in self.bits:
            reply = self.client.write_coil(address=bit, value=values[bit - address], slave=slave)
            if reply.isError():
                return reply
        return reply

    def close(self):
        self.client.close()


def evaluate(plan, timing, trace):
    (result,) = evaluate_path_checks(plan, trace)
    result["intervals_s"] = []
    if result["pass"]:
        reached = result["reached"]
        for rule in timing:
            start, end = (reached[rule[name] - 1]["t"] for name in ("from_step", "to_step"))
            elapsed = round(end - start, 6)
            result["intervals_s"].append(elapsed)
            if not rule["min_s"] <= elapsed <= rule["max_s"]:
                result["pass"] = False
                result["evidence"] += f"。闭合间隔 {elapsed} 秒超出指定范围"
    return result


def capture(plant, scene, spec, plan, st, output, *, observe=None):
    """Execute one frozen plan in a new local container, recording PLC and plant separately."""
    channels, _, _ = build_channels(spec, scene["io_map"])
    control_bits = [x["bit"] for x in channels if x["name"] in ("cycle_start", "cycle_reset", "run")]
    require(len(control_bits) == 3 and len(channels) == len(spec["io_list"]), "采集信号不完整")
    adr = plant.gripper.address
    frames, errors = [], []
    stop, ready = threading.Event(), threading.Event()
    output.mkdir(parents=True, exist_ok=False)
    (output / "program.st").write_text(st, encoding="utf8")
    save(output / "io_map.json", scene["io_map"])
    with isolated_plc(st, output, plan["task_id"]) as port:
        collector = connected_collector(port)
        monitor = connected_collector(port)
        t0 = time.perf_counter()

        def record(data):
            stamp = time.perf_counter() - t0
            row = monitor.sample_once(channels)
            if observe:
                row.update(observe(data))
            frames.append(
                dict(
                    **row,
                    t=round(stamp, 6),
                    qpos=data.qpos.tolist(),
                    angle=math.degrees(data.qpos[adr]),
                )
            )
            if not scene["enable"].get("require_initial_match") or (
                not row[scene["enable"]["signal"]]
                and all(row[j["cmd"]] == row[j["fb"]] for j in scene["joints"])
            ):
                ready.set()

        def exchange():
            try:
                observer = SimpleNamespace(stopped=stop, presentable=threading.Event(), submit=record)
                args = SimpleNamespace(plc_host=HOST, plc_port=port)
                plc_loop(plant, scene, args, observer, time.perf_counter)
            except Exception as exc:
                errors.append(str(exc))
                ready.set()

        worker = threading.Thread(target=exchange, daemon=True)

        def start():
            worker.start()
            require(
                ready.wait(plan["runtime"]["startup_timeout_s"]) and not errors,
                f"关节仿真未就绪，请核对位置同步和连接 {errors}",
            )

        try:
            collector.cli = ControlCoils(collector.cli, control_bits)
            trace, execution = execute_test_plan(
                plan,
                collector,
                channels,
                start,
                runtime_alive=worker.is_alive,
                clock=time.perf_counter,
                report=lambda _: None,
            )
        finally:
            stop.set()
            if worker.ident is not None:
                worker.join(3)
            monitor.cli.close()
            collector.cli.close()
    save(output / "trace.json", trace)
    save(output / "frames.json", frames)
    save(output / "execution.json", execution)
    if worker.is_alive():
        errors.append("关节仿真未正常结束")
    return trace, frames, execution, errors


def replay(aml, output):
    task, plan, spec, timing, st = frozen_inputs()
    require(sha(aml) == task["aml_sha256"], "请使用与已验证程序对应的整站 AML")
    binding = fixed_scene_binding(aml, aml.parent.parent.parent)
    require(binding and binding[0].parent == aml.parent, "找不到匹配的场景")
    fixed = FixedJointScene(*binding)
    device = fixed.select_gripper(task["component"], task["position_axes"])
    io, pending = build_io_list(device)
    require(not pending and io == spec["io_list"], "AML 信号和已生成程序不一致")
    fixed.validate_plan(plan, spec)
    scene = fixed.generate(spec)["scene"]
    g = scene["gripper"]
    require(not scene["joints"] and g["mode"] == "simulation_only", "只允许单夹指仿真")
    plant = JointPlant(fixed.model, [], g)
    initial = plant.data.qpos.copy()
    adr = plant.gripper.address
    names = {r: p["name"] for r, p in g["points"].items()}
    trace, frames, execution, errors = capture(plant, scene, spec, plan, st, output)
    plc = evaluate(plan, timing, trace)
    # The plant can still report the disabled pose during the executor's cleanup writes.
    # Check the cycle_done latch during the enabled interval, retaining every raw frame.
    measured = evaluate(plan, timing, [row for row in frames if row["run"]])
    switches = all(
        row[names[r]] == (abs(row["angle"] - g[target]) <= g["tolerance"] + 1e-8)
        for row in frames
        for r, target in (("opened", "open"), ("closed", "close"))
    )
    other = np.arange(len(initial)) != adr
    stationary = all(np.array_equal(np.array(row["qpos"])[other], initial[other]) for row in frames)
    exclusive = all(not (r[names["open"]] and r[names["close"]]) for r in trace + frames)
    # Exclude transients before the first required endpoint, including pass-through on initial approach.
    events = []
    commands = []
    expected_command = {"opened": "open", "closed": "close"}
    held = True
    for i, row in enumerate(frames):
        for role in ("open", "close"):
            bit = names[role]
            if row[bit] and (not i or not frames[i - 1][bit]):
                commands.append(role)
        if len(commands) > len(events):
            command = commands[-1]
            feedback = names["opened" if command == "open" else "closed"]
            held &= row[names[command]] or row[feedback]
        for role in ("opened", "closed"):
            bit = names[role]
            if (
                row[bit]
                and (not i or not frames[i - 1][bit])
                and (events or role == task["expected"][0])
            ):
                events.append(role)
    correct_commands = commands == [expected_command[r] for r in task["expected"]] and held
    passed = bool(
        execution["pass"]
        and plc["pass"]
        and measured["pass"]
        and events == task["expected"]
        and correct_commands
        and switches
        and stationary
        and exclusive
        and not errors
    )
    verdict = dict(
        passed=passed,
        aml_sha256=sha(aml),
        xml_sha256=task["xml_sha256"],
        errors=errors,
        plc=plc,
        simulation=measured,
        events=events,
        commands=commands,
        commands_held_until_feedback=held,
        switches_match_position=switches,
        other_joints_unchanged=stationary,
        exclusive_commands=exclusive,
    )
    save(output / "verdict.json", verdict)
    require(passed, f"复测未通过，详见 {output / 'verdict.json'}")
    print("闭合间隔（秒）", plc["intervals_s"], "仿真采样", measured["intervals_s"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--run", type=Path, metavar="AML", help="在一次性 OpenPLC 容器内复测，需传入整站 AML 文件"
    )
    parser.add_argument("-o", type=Path, help="存放本次记录的新目录")
    args = parser.parse_args()
    if args.run:
        if not args.o:
            parser.error("--run 需要 -o 指定新目录")
        replay(args.run.resolve(), args.o.resolve())
    else:
        frozen_inputs()
        print("XML、定位变量和验收计划检查通过，未启动 PLC")

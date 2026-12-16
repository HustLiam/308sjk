"""Browser PLC generation for locally installed RobotCell assemblies. Never deploys."""
import json
from pathlib import Path
import re
import secrets
import threading

from .config import API_URL, MODEL, PROJECT_ROOT, get_api_key, generation_options
from .generation_control import GenerationCancelled, GenerationControl

FILES = {
    "plcopen.xml": "final/plcopen.xml",
    "test_plan.json": "test_plan.json",
    "requirement_spec.json": "requirements/requirement_spec.json",
    "gate.json": "final/gate.json",
    "scene.spec.json": "scene.spec.json",
    "devices.json": "devices.json",
    "checked_plcopen.xml": "verified/plcopen.xml",
    "checked_plc.st": "verified/plc.st",
    "offline_report.json": "verified/offline_report.json",
}
_JOB = re.compile(r"assembly_[0-9a-f]{32}\Z")
_DEEPSEEK_URL = "https://api.deepseek.com"


def supports_deepseek_account():
    return API_URL in (_DEEPSEEK_URL, _DEEPSEEK_URL + "/v1") and MODEL.lower().startswith("deepseek")


def _task_key(data):
    if "task_api_key" not in data:
        return get_api_key()
    if not supports_deepseek_account():
        raise ValueError("仅在使用 DeepSeek 官方接口时支持临时密钥。")
    value = data["task_api_key"]
    if not isinstance(value, str) or not re.fullmatch(r"sk-[a-zA-Z0-9_-]{12,200}", value.strip()):
        raise ValueError("请检查临时密钥是否完整。")
    return value.strip()


def check_account(data):
    """An explicit balance query. Never include the prompt, AML or raw upstream response."""
    import requests

    if not supports_deepseek_account():
        raise ValueError("当前模型不支持 DeepSeek 账户检查。")
    key = _task_key(data)
    if not key:
        raise ValueError("请先输入本次使用的 DeepSeek 密钥。")
    with requests.Session() as session:
        session.trust_env = False
        try:
            response = session.get(_DEEPSEEK_URL + "/user/balance", timeout=(4, 8),
                                   headers={"Authorization": "Bearer " + key}, allow_redirects=False)
            if response.status_code in (401, 403):
                return {"available": False, "message": "密钥无效或无权查询，请检查密钥。"}
            if response.status_code == 402:
                available = False
            elif response.status_code == 200:
                available = response.json()["is_available"]
            else:
                raise ValueError
            if not isinstance(available, bool):
                raise ValueError
        except (requests.RequestException, ValueError, KeyError, TypeError):
            raise ValueError("暂时无法查询 DeepSeek 余额，请稍后重试。") from None
    return {"available": available, "message": "账户有可用余额。" if available else "余额不足，请充值或换用有余额的密钥。"}


def _failure_message(message):
    if supports_deepseek_account():
        if "HTTP 402" in message or "insufficient_balance_error" in message:
            return "上次生成时 DeepSeek 账户余额不足（HTTP 402）。请充值或更换本次密钥，再重新生成。"
        if "HTTP 401" in message:
            return "上次生成时 DeepSeek 密钥未通过验证（HTTP 401）。请检查或更换本次密钥。"
    return message[:500]


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def save(path, data):
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2)
    path.write_text(payload, encoding="utf-8")


def catalog(root):
    """Only advertise complete local AML packages, identified by their actual content."""
    from .device_scene import sha
    base = (root / "scenes").resolve()
    for binding in sorted(base.glob("*/device.binding.json")):
        folder = binding.parent
        if folder.is_symlink() or folder.resolve().parent != base:
            continue
        try:
            config = read(binding)
            if not config.get("robotcell_io"):
                continue
            aml = folder / "AmlDocument.aml"
            key = sha(aml)
            report = read(folder / "build_report.json")
            if key != config["aml_sha256"] or key != report["aml_sha256"] or report["xsd"] != "passed":
                continue
            yield dict(id=key, station=config["name"], folder=folder.name,
                       axes=report["axes"], signals=report["signals"],
                       gripper=report["gripper_signals"], points=read(folder / "io_list.json"))
        except (OSError, ValueError, KeyError, TypeError):
            continue


def resolve(root, key):
    from .device_scene import FixedJointScene, fixed_scene_binding
    choices = [s for s in catalog(root) if s["id"] == key]
    if len(choices) != 1:
        raise ValueError("未找到唯一匹配的本地场景，请确认是否已加入场景。")
    aml = root / "scenes" / choices[0]["folder"] / "AmlDocument.aml"
    binding = fixed_scene_binding(aml, root)
    if not binding or binding[1]["aml_sha256"] != key or binding[0].parent != aml.parent:
        raise ValueError("AML 与场景版本已变化，请重新选择。")
    return aml, FixedJointScene(*binding, interfaces_only=True)


def _axis_interface(joint):
    """Expose the actual controller representation; native MuJoCo positions are radians/metres."""
    fields = ("id", "resource", "joint_label", "cmd", "fb")
    axis = {k: joint[k] for k in fields}
    if "native_step" in joint:
        axis.update(position_unit="count", initial=joint["initial"], limits=joint["raw_range"],
                    physical_unit=joint["unit"], per_count=joint["per_count"],
                    initial_physical=round(joint["initial"] * joint["per_count"], 9))
    else:
        axis.update(position_unit="permille", initial=joint["initial"], limits=[0, 1000])
    return axis


def choose_devices(client, fixed, request):
    """Give the dialogue agent a read-only tool. It must select IDs from this exact assembly."""
    from deepagents import create_deep_agent
    from langchain.agents.structured_output import ToolStrategy
    from langchain_core.messages import HumanMessage
    from pydantic import BaseModel, ConfigDict, Field

    class Selection(BaseModel):
        model_config = ConfigDict(extra="forbid")
        axes: list[str] = Field(description="本次要驱动的位置轴 ID")
        gripper: str | None = Field(description="需要控制的夹指组件 ID，不需要时为 null")
        task: str = Field(description="保留用户动作、对象、顺序、单位和时间约束的完整任务")
        question: str = Field(description="缺少必要信息时向用户提问，否则留空")

    inspected = False

    def inspect_assembly() -> dict:
        """读取当前工位可用轴、行程、计数换算、初态、控制接口和夹指能力。"""
        nonlocal inspected
        inspected = True
        return {"axes": [_axis_interface(j) for j in fixed.joints.values()], "gripper": fixed.gripper}

    agent = create_deep_agent(
        model=chat_model(client), tools=[inspect_assembly],
        system_prompt="你负责装配工位的 PLC 任务。先调用 inspect_assembly，看到结果后必须调用 Selection 提交，"
        "不能只回复文字。axes 使用轴的 id，gripper 使用夹指的 component_id。"
        "初始位置用 initial 的整数值及 position_unit 表达，不换算。动作说明保留原始要求，具体点位和节拍由后续计划确定。"
        "只选用户要求实际驱动的轴和夹指，"
        "被动随动件不选。夹指为开关控制。按能力整理需求，有歧义或要求超出能力时提问，不能擅自缩小任务。"
        "只做空载运动代码生成。禁止执行任何现场操作。",
        response_format=ToolStrategy(Selection, handle_errors=True))
    messages = [HumanMessage(content=request)]
    for attempt in range(2):
        result = agent.invoke({"messages": messages}, {"recursion_limit": 15})
        selected = result.get("structured_response")
        if isinstance(selected, Selection) and (inspected or selected.question.strip()):
            return selected.model_dump()
        if not attempt:
            reminder = "" if inspected else "先调用 inspect_assembly 查看实际设备。"
            messages = [*result["messages"], HumanMessage(content=reminder +
                "上一步没有得到可用的设备选择。请调用 Selection 工具提交结果，信息不足时用 question 提问。")]
    raise ValueError("智能体未能提交与当前装配匹配的设备清单，已停止生成。")


def chat_model(client):
    """Use the configured project client and cancellation for the agent's tool calls."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, convert_to_openai_messages
    from langchain_core.output_parsers.openai_tools import parse_tool_call
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_core.utils.function_calling import convert_to_openai_tool

    class AssemblyChat(BaseChatModel):
        @property
        def _llm_type(self):
            return "assembly-plc"

        def bind_tools(self, tools, **kwargs):
            # This stage can inspect the assembly and submit a selection only.
            definitions = [convert_to_openai_tool(tool) for tool in tools]
            return self.bind(tools=[t for t in definitions if t["function"]["name"] in
                                    {"inspect_assembly", "Selection"}])

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            options = generation_options(8192)
            options.update(thinking={"type": "disabled"})
            options.pop("reasoning_effort", None)
            payload = dict(model=MODEL, messages=convert_to_openai_messages(messages), **options)
            if kwargs.get("tools"):
                payload["tools"] = kwargs["tools"]
            reply = client.chat_completions(payload)["choices"][0]["message"]
            calls = [parse_tool_call(c, return_id=True) for c in reply.get("tool_calls", []) or []]
            return ChatResult(generations=[ChatGeneration(message=AIMessage(
                content=reply.get("content") or "", tool_calls=[c for c in calls if c]))])

    return AssemblyChat()


def generate(root, folder, key, request, client, progress, limit):
    from .requirement import RequirementUnderstander
    from .test_plan import TestPlanGenerator
    from .pipeline import PLCGenerator
    from .orchestrator import Orchestrator
    from .attribution import AttributionEngine
    from .memory import MemoryStore

    progress("读取 AML 和关节接口")
    aml, fixed = resolve(root, key)
    progress("智能体选择设备和动作")
    selected = choose_devices(client, fixed, request)
    save(folder / "devices.json", selected)
    if selected["question"].strip():
        return "clarify", selected["question"]
    if not selected["task"].strip():
        raise ValueError("智能体没有返回可执行任务。")
    model = (fixed.select_gripper(selected["gripper"], selected["axes"]) if selected["gripper"]
             else fixed.select_ids(selected["axes"]))
    progress("整理需求，核对 PLC 信号")
    intent = (request + "\n设备选择及任务说明：\n" + selected["task"] +
              "\n按设备接口的实际反馈判断动作完成。初始化时不要让内部插补器从虚拟零点出发替代实际反馈。"
              "\n已核对的 PLC 轴接口（回初始位置须使用 initial 的整数值，非回零）：\n" +
              json.dumps([_axis_interface(j) for j in fixed.selected], ensure_ascii=False))
    result = RequirementUnderstander(client=client).understand(intent, model, task_id=folder.name)
    save(folder / "requirement_report.json", result["report"])
    if not result["spec"]:
        problems = result["report"].get("problems") or result["report"].get("pending")
        raise ValueError("需求未通过检查：" + str(problems or "未返回有效的需求规格")[:400])
    spec = result["spec"]
    spec.update(task_id=folder.name, prog_id=4)
    fixed.generate(spec)
    (folder / "requirements").mkdir(exist_ok=True)
    save(folder / FILES["requirement_spec.json"], spec)
    progress("生成并校验测试计划")
    plan = TestPlanGenerator(client, validate_extra=fixed.validate_plan).generate(
        intent, spec, folder / "test_plan_generation", original=request)
    progress("生成 PLCopen XML 并执行静态检查")
    def report_generation(message):
        if message.startswith(("模型正在输出完整 XML", "正在联系模型", "模型回复完毕", "正在让模型做定向修复",
                               "修复稿收到", "模型输出达到额度上限")):
            progress(message)

    generator = PLCGenerator(client=client, no_cards=True, generation_mode="full_xml", report=report_generation)
    memory = MemoryStore(episodic_path=folder / "fixes.json", lessons_path=folder / "lessons.json")
    orch = Orchestrator(runs_root=folder.parent, max_iters=limit,
                        attribution_engine=AttributionEngine(client=client, model=MODEL, memory=memory))

    def event(name, info):
        if name == "iter_start":
            progress(f"第 {info['iter']} 轮生成与检查")
        if name == "gate_failed":
            progress("程序未通过检查，反馈给生成器")

    # Match closed_loop's fixed-scene contract. The PLC uses position words,
    # not the drawing template's MC_MOVEABSOLUTE instances. FixedJointScene
    # validates the axis ranges, scaling and bindings before each generation.
    interface = {"io_points": model["io_points"], "kinematics": {"axes": []}}
    outcome = orch.solve(spec, generator, deploy=False, acceptance=None, echo=event,
                         scene_generator=fixed, device_model=interface, aml_path=str(aml), test_plan=plan)
    if outcome["status"] != "final":
        raise ValueError("本轮未通过静态检查：" + str(outcome.get("stop_reason") or outcome["status"]))
    if not (folder / FILES["plcopen.xml"]).is_file() or not read(folder / FILES["gate.json"])["ok"]:
        raise ValueError("缺少通过静态检查的 XML 或检查记录。")
    return "ready", "PLCopen XML 已生成并通过静态检查。未部署、未运行 PLC 或物理仿真。"


class AssemblyJobs:
    def __init__(self, app):
        self.app = app
        self.root = app.root / "assembly-plc"
        self.lock = threading.Lock()
        self.current = None

    def folder(self, task):
        if not isinstance(task, str) or not _JOB.fullmatch(task):
            raise ValueError("任务编号无效。")
        return self.root / task

    def file(self, task, name):
        state = self.status(task)
        if name not in FILES or state["status"] != "ready" or name not in state["files"]:
            raise ValueError("没有可下载的已通过文件。")
        content = (self.folder(task) / FILES[name]).read_bytes()
        if state.get("offline_checked"):
            from hashlib import sha256
            if state.get("file_hashes", {}).get(name) != sha256(content).hexdigest():
                raise ValueError("文件与离线检查版本不一致，请重新核对。")
        return content

    def status(self, task):
        folder = self.folder(task)
        with self.lock:
            data = read(folder / "web.json")
            if data["status"] == "running" and (not self.current or self.current[0] != task):
                data.update(status="failed", message="上次任务中断，请重新提交。")
            if data["status"] == "failed":
                data["message"] = _failure_message(data["message"])
            return data

    def cancel(self, task):
        with self.lock:
            if self.current and self.current[0] == task:
                self.current[1].request()
        return self.status(task)

    def start(self, data):
        from .client import BigModelClient
        key, request = data.get("scene"), data.get("request")
        if not isinstance(request, str) or not 0 < len(request.strip()) <= 8000:
            raise ValueError("请输入 1 至 8000 字的动作要求。")
        api_key = _task_key(data)
        if data.get("confirm") is not True or not api_key:
            raise ValueError("请确认使用已配置的模型，并检查服务端密钥。")
        if not any(s["id"] == key for s in catalog(PROJECT_ROOT)):
            raise ValueError("本地装配版本不存在，请刷新列表。")
        task = "assembly_" + secrets.token_hex(16)
        folder = self.folder(task)
        control = GenerationControl()
        client = BigModelClient(api_key)
        client.control = control
        record = dict(task=task, scene=key, model=MODEL, request=request.strip(), status="running",
                      message="等待生成", steps=[], files=[])
        with self.lock:
            if self.current:
                raise ValueError("已有装配程序正在生成，请等待或停止该任务。")
            folder.mkdir(parents=True, exist_ok=False)
            save(folder / "web.json", record)
            self.current = (task, control)

        def progress(message):
            control.check()
            with self.lock:
                steps = record["steps"]
                if message.startswith("模型正在输出完整 XML") and steps and steps[-1].startswith("模型正在输出完整 XML"):
                    steps[-1] = message
                else:
                    steps.append(message)
                record["message"] = message
                save(folder / "web.json", record)

        def worker():
            try:
                status, message = generate(PROJECT_ROOT, folder, key, request.strip(), client, progress,
                                           self.app.max_iters)
                control.check()
                if status == "ready":
                    record["files"] = [k for k, path in FILES.items() if (folder / path).is_file()]
            except GenerationCancelled:
                status, message = "cancelled", "生成已停止。"
            except Exception as exc:
                status = "failed"
                message = _failure_message((client.blocked_error or str(exc) or type(exc).__name__).replace(api_key, "***"))
            finally:
                client.api_key = ""
                client.session.close()
                with self.lock:
                    try:
                        if control.cancelled.is_set():
                            status, message = "cancelled", "生成已停止。"
                        record.update(status=status, message=message)
                        save(folder / "web.json", record)
                    finally:
                        self.current = None
        self.app.executor.submit(worker)
        return self.status(task)

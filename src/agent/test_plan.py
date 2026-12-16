"""LLM 生成的声明式测试计划及设备引用校验；不执行模型输出的代码。"""
import json
import math
from pathlib import Path
import re


class TestPlanError(ValueError):
    __test__ = False


class PlanFeasibilityError(TestPlanError):
    """位置与设备误差余量冲突；先修正规格/计划，不通过改PLC绕过。"""


def _plan_error_feedback(plan, spec, first_error):
    """Report all structural errors together; retain semantic validation evidence."""
    errors = [str(first_error)]
    if isinstance(plan, dict):
        checks = plan.get('path_checks')
        if spec.get('axes') and (not isinstance(checks, list) or not any(
                isinstance(c, dict) and c.get('terminal') is True for c in checks)):
            errors.append('path_checks[]须有terminal:true，与id/desc/points同级；不能放在points[]内部')
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            pass  # The authoritative semantic validator still rejects the plan.
        else:
            schema = json.loads((Path(__file__).resolve().parents[2] / 'schemas/test_plan.schema.json').read_text(encoding='utf-8'))
            for error in Draft202012Validator(schema).iter_errors(plan):
                errors.append('Schema %s: %s' % ('/'.join(map(str, error.absolute_path)), error.message))
    return '\n'.join(dict.fromkeys(errors))


def _number(value, lo, hi, name):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not lo <= value <= hi):
        raise TestPlanError("%s 须在 [%s,%s] 内" % (name, lo, hi))


def _keys(value, required, optional=()):
    if not isinstance(value, dict) or set(value) - set(required) - set(optional) or set(required) - set(value):
        raise TestPlanError("对象字段应为 %s，可选 %s；实际 %s" % (required, optional, value))


def validate_test_plan(plan, spec, *, gripper=None):
    _keys(plan, ("version", "task_id", "intent", "runtime", "sampling", "timeout_s",
                 "initial_inputs", "actions", "completion", "cleanup_inputs", "path_checks"))
    if plan["version"] != "1.0" or plan["task_id"] != spec["task_id"]:
        raise TestPlanError("测试计划版本或 task_id 不匹配")
    if not isinstance(plan["intent"], str) or not plan["intent"].strip():
        raise TestPlanError("intent 不能为空")
    _keys(plan["runtime"], ("backend", "startup_timeout_s"))
    if plan["runtime"]["backend"] != "mujoco":
        raise TestPlanError("当前仅支持 mujoco 后端")
    _number(plan["runtime"]["startup_timeout_s"], 1, 60, "startup_timeout_s")
    _keys(plan["sampling"], ("scope", "period_ms"))
    if plan["sampling"]["scope"] != "all_mapped":
        raise TestPlanError("保留全部映射信号，scope 应为 all_mapped")
    _number(plan["sampling"]["period_ms"], 10, 500, "period_ms")
    _number(plan["timeout_s"], 1, 180, "timeout_s")
    points = {p["name"]: p for p in spec["io_list"]}
    feedback = {a["io"]["fb"]: a.get("poswin", 1) for a in spec.get("axes", []) if a.get("io", {}).get("fb")}
    protected = {n for a in spec.get("axes", []) for n in a.get("io", {}).values()
                 if n in points and points[n]["dir"] == "input"}

    from .gripper import spec_switches
    switches = spec_switches(points) if gripper is None else set()
    if gripper is not None:
        for role in ("opened", "closed"):
            channel = gripper["points"][role]
            name = channel["name"]
            point = points.get(name, {})
            if (point.get("dir") != "input" or point.get("type") != "BOOL"
                    or point.get("address") != channel["address"]):
                raise TestPlanError("夹爪到位反馈与场景绑定不符")
            switches.add(name)
        if len(switches) != 2:
            raise TestPlanError("夹爪开合反馈必须使用不同变量")
    protected.update(switches)

    def value(name, val, write=False):
        point = points.get(name)
        if point is None or not point.get("address"):
            raise TestPlanError("信号 %r 不存在或缺少地址" % name)
        if write and (point["dir"] != "input" or name in protected):
            raise TestPlanError("禁止写输出或物理反馈信号 %s" % name)
        if point["type"] == "BOOL":
            if not isinstance(val, bool) or not re.fullmatch(r"%QX\d+\.[0-7]", point["address"]):
                raise TestPlanError("%s 须为 BOOL 且具有 %%QX 地址" % name)
        elif point["type"] == "INT":
            if isinstance(val, bool) or not isinstance(val, int):
                raise TestPlanError("%s 须为整数" % name)
            _number(val, *point["range"], name)
            if not re.fullmatch(r"%QW\d+", point["address"]):
                raise TestPlanError("%s 缺少 %%QW 地址" % name)
        else:
            raise TestPlanError("不支持的信号类型 %s" % name)

    def values(mapping, write=False):
        if not isinstance(mapping, dict) or not mapping:
            raise TestPlanError("信号值表不得为空")
        for name, val in mapping.items():
            value(name, val, write)

    def conditions(items, path):
        if not isinstance(items, list) or not 1 <= len(items) <= 64:
            raise TestPlanError("条件数组应有1~64项")
        for index, item in enumerate(items):
            if "equals" in item:
                _keys(item, ("signal", "equals"))
                value(item["signal"], item["equals"])
            else:
                _keys(item, ("signal", "target", "tolerance"))
                value(item["signal"], item["target"])
                if points[item["signal"]]["type"] != "INT":
                    raise TestPlanError("target/tolerance 只适用于 INT")
                _number(item["tolerance"], 0, feedback.get(item["signal"], 65535),
                        f"{path}[{index}].tolerance ({item['signal']} 的设备到位窗口)")

    for field in ("initial_inputs", "cleanup_inputs"):
        values(plan[field], write=True)
        controls = {n for n, p in points.items() if p["dir"] == "input" and p["type"] == "BOOL" and n not in protected}
        if not controls.issubset(plan[field]):
            raise TestPlanError("%s 未定义全部 BOOL 控制输入：%s" % (field, sorted(controls - set(plan[field]))))
    actions = plan["actions"]
    if not isinstance(actions, list) or not 2 <= len(actions) <= 128:
        raise TestPlanError("actions 应有2~128项")
    if actions[0] != {"op": "start_simulation"}:
        raise TestPlanError("第一个动作必须是 start_simulation")
    _keys(plan["completion"], ("all", "settle_s"))
    _number(plan["completion"]["settle_s"], .1, 5, "settle_s")
    written = set(plan["initial_inputs"])
    stimulus = False
    minimum_duration = plan["completion"].get("settle_s", 0)
    for index, action in enumerate(actions[1:], start=1):
        op = action.get("op") if isinstance(action, dict) else None
        if op == "set":
            _keys(action, ("op", "values"))
            values(action["values"], write=True)
            written.update(action["values"])
            stimulus = True
        elif op == "pulse":
            _keys(action, ("op", "signal", "value", "restore", "duration_ms"))
            name = action["signal"]
            value(name, action["value"], write=True)
            value(name, action["restore"], write=True)
            if points[name]["type"] != "BOOL" or action["value"] == action["restore"]:
                raise TestPlanError(f"pulse 应为 BOOL 电平切换：{name} 的 value 与 restore 必须相反，"
                                    "上升沿启动用 value:true、restore:false。持续使能用 set。")
            _number(action["duration_ms"], max(100, 2 * plan["sampling"]["period_ms"]), 10000, "duration_ms")
            written.add(name)
            stimulus = True
            minimum_duration += action["duration_ms"] / 1000
        elif op == "wait":
            _keys(action, ("op", "seconds"))
            _number(action["seconds"], 0, 30, "wait seconds")
            minimum_duration += action["seconds"]
        elif op == "wait_until":
            _keys(action, ("op", "all", "timeout_s"))
            conditions(action["all"], f"actions[{index}].all")
            _number(action["timeout_s"], .1, plan["timeout_s"], "wait_until timeout_s")
        else:
            raise TestPlanError("未知动作 %r；禁止模型输出可执行脚本" % op)
    if not stimulus or not written.issubset(plan["cleanup_inputs"]):
        raise TestPlanError("缺少动作激励，或 cleanup_inputs 未覆盖全部被写信号")
    for ac in spec.get("acceptance", []):
        if ac.get("response_s", 0) > 0 and any(ac[key]["signal"] in written for key in ("when", "forbid")):
            raise TestPlanError("派生状态响应预算不能用于测试计划写入的命令输入；启停和安全互锁保持严格检查")
    _keys(plan["completion"], ("all", "settle_s"))
    conditions(plan["completion"]["all"], "completion.all")
    _number(plan["completion"]["settle_s"], .1, 5, "settle_s")
    if minimum_duration > plan["timeout_s"]:
        raise TestPlanError("固定等待和脉冲时长已超过测试总超时")
    checks = plan["path_checks"]
    if not isinstance(checks, list) or not 1 <= len(checks) <= 16:
        raise TestPlanError("运动任务必须提供1~16条物理路径检查")
    ids = {a["id"] for a in spec["acceptance"]} | {"EXECUTION"}
    for check in checks:
        _keys(check, ("id", "desc", "points"), ("segments", "terminal", "timing", "holds", "visits", "event_timing"))
        if "terminal" in check and not isinstance(check["terminal"], bool):
            raise TestPlanError("terminal 须为 BOOL，标记该路径最后一点是否为任务终态")
        if not isinstance(check["id"], str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", check["id"]) or check["id"] in ids:
            raise TestPlanError("检查 id 非法或重复")
        ids.add(check["id"])
        if not isinstance(check["desc"], str) or not check["desc"].strip():
            raise TestPlanError("路径检查 desc 不能为空")
        if not isinstance(check["points"], list) or not 1 <= len(check["points"]) <= 256:
            raise TestPlanError("每条路径须有1~256个路点")
        for index, point in enumerate(check["points"]):
            _keys(point, ("values", "tolerance", "states"))
            if feedback or not switches:
                values(point["values"])
            elif point["values"] != {}:
                raise TestPlanError("纯开关量任务的路点用 states 核对到位反馈，values 应为空对象")
            if set(point["values"]) != set(feedback):
                raise TestPlanError("路点必须使用全部轴的真实反馈信号，禁止用位置指令冒充")
            if not isinstance(point["tolerance"], dict) or set(point["tolerance"]) != set(feedback):
                raise TestPlanError("路点 tolerance 应逐轴定义")
            for name, tol in point["tolerance"].items():
                _number(tol, 0, feedback[name], f"{check['id']}.points[{index}].tolerance.{name}")
            if not isinstance(point["states"], dict):
                raise TestPlanError("states 应为对象")
            if switches and not feedback and not switches.intersection(point["states"]):
                raise TestPlanError("夹爪路点缺少实际到位反馈")
            if len(switches) == 2 and all(point["states"].get(n) is True for n in switches):
                raise TestPlanError("夹爪开合不能同时到位")
            for name, val in point["states"].items():
                if isinstance(val, dict):
                    conditions([{"signal": name, **val}], f"{check['id']}.points[{index}].states")
                else:
                    value(name, val)
        for field in ("timing", "holds"):
            if field not in check:
                continue
            rules = check[field]
            if not isinstance(rules, list) or not 1 <= len(rules) <= 64:
                raise TestPlanError(f"{field} 须为1～64条路点区间")
            for index, rule in enumerate(rules):
                _keys(rule, ("from_step", "to_step", "min_s", "max_s") if field == "timing"
                      else ("from_step", "to_step", "all"))
                a, b = rule["from_step"], rule["to_step"]
                if type(a) is not int or type(b) is not int or not 1 <= a < b <= len(check["points"]):
                    raise TestPlanError(f"{field} 必须引用按序的两个路点编号（从1开始）")
                if field == "timing":
                    _number(rule["min_s"], 0, plan["timeout_s"], "timing.min_s")
                    _number(rule["max_s"], rule["min_s"], plan["timeout_s"], "timing.max_s")
                else:
                    conditions(rule["all"], f"{check['id']}.holds[{index}].all")
                    for clause in rule["all"]:
                        signal = clause["signal"]
                        target = clause.get("equals", clause.get("target"))
                        margin = clause.get("tolerance", 0)
                        for step in range(a-1, b):
                            point = check["points"][step]
                            if signal in point["states"]:
                                observed_target, tol = point["states"][signal], 0
                                if isinstance(observed_target, dict):
                                    observed_target, tol = observed_target.get("equals", observed_target.get("target")), observed_target.get("tolerance", 0)
                            elif signal in point["values"]:
                                observed_target, tol = point["values"][signal], point["tolerance"][signal]
                            else:
                                continue
                            if abs(observed_target - target) > tol + margin:
                                raise TestPlanError(f"{check['id']}.holds[{index}] 与路点 {step+1} 的 {signal} 冲突")
        if "visits" in check:
            rules = check["visits"]
            if not isinstance(rules, list) or not 1 <= len(rules) <= 64:
                raise TestPlanError("visits 须为1～64条完整轨迹观察条件")
            commands = {a["io"]["cmd"] for a in spec.get("axes", [])}
            for index, rule in enumerate(rules):
                _keys(rule, ("all", "count"), ("min_s", "max_s"))
                if type(rule["count"]) is not int:
                    raise TestPlanError("visits.count 须为整数")
                _number(rule["count"], 0, 256, "visits.count")
                _number(rule.get("min_s", 0), 0, plan["timeout_s"], "visits.min_s")
                _number(rule.get("max_s", plan["timeout_s"]), rule.get("min_s", 0), plan["timeout_s"], "visits.max_s")
                conditions(rule["all"], f"{check['id']}.visits[{index}].all")
                names = {clause["signal"] for clause in rule["all"]}
                if names & (commands | written):
                    raise TestPlanError("visits 须检查实际反馈或可观测工艺状态，禁止使用运动命令冒充反馈")
        if "event_timing" in check:
            rules = check["event_timing"]
            if not isinstance(rules, list) or not 1 <= len(rules) <= 64:
                raise TestPlanError("event_timing 须为1～64条事件时间差规则")
            commands = {a["io"]["cmd"] for a in spec.get("axes", [])}
            for rule in rules:
                _keys(rule, ("from", "to", "min_s", "max_s"))
                _number(rule["min_s"], -plan["timeout_s"], plan["timeout_s"], "event_timing.min_s")
                _number(rule["max_s"], rule["min_s"], plan["timeout_s"], "event_timing.max_s")
                for role in ("from", "to"):
                    conditions(rule[role], f"{check['id']}.event_timing.{role}")
                    names = {clause["signal"] for clause in rule[role]}
                    if names & (commands | written):
                        raise TestPlanError("event_timing 须以实际反馈或工艺状态定义事件，禁止以运动命令冒充")
        if "segments" in check:
            from src.pipeline.test_plan_runtime import point_state_matches
            segments = check["segments"]
            _keys(segments, ("signals", "tolerance", "when"))
            signals = segments["signals"]
            if (not isinstance(signals, list) or not all(isinstance(n, str) for n in signals)
                    or len(signals) < 2 or len(set(signals)) != len(signals) or not set(signals).issubset(feedback)):
                raise TestPlanError("segments.signals 必须为至少两个不同的物理反馈信号")
            _number(segments["tolerance"], .01, max(feedback[n] for n in signals), "segments.tolerance")
            values(segments["when"])
            if any(not isinstance(v, bool) for v in segments["when"].values()):
                raise TestPlanError("segments.when 仅支持 BOOL 工艺状态")
            active = [p for p in check["points"] if all(point_state_matches(p, n, v) for n, v in segments["when"].items())]
            if len(active) < 2:
                raise TestPlanError("segments 至少需要两个工艺开启状态的路点")
            if not any(all(point_state_matches(a, n, v) and point_state_matches(b, n, v) for n, v in segments["when"].items())
                       and any(a["values"][n] != b["values"][n] for n in signals)
                       for a, b in zip(check["points"], check["points"][1:])):
                raise TestPlanError("segments 缺少相邻且不同的工艺开启路点")
            for a, b in zip(check["points"], check["points"][1:]):
                state_a = all(point_state_matches(a, n, v) for n, v in segments["when"].items())
                state_b = all(point_state_matches(b, n, v) for n, v in segments["when"].items())
                changed = [n for n in feedback if n not in signals and a["values"][n] != b["values"][n]]
                if (state_a != state_b and changed and all(a["values"][n] == b["values"][n] for n in signals)
                        and all(abs(a["values"][n] - b["values"][n]) <= 2 * feedback[n] for n in changed)):
                    raise PlanFeasibilityError("工艺状态切换的位置间距不足以区分设备到位误差：%s。间距须大于两倍poswin；先修正设备/规格/计划，不进入PLC生成。" % changed)
    from .completion_contract import CompletionConflict, validate_completion_contract
    try:
        validate_completion_contract(plan, spec)
    except CompletionConflict as exc:
        raise TestPlanError(str(exc)) from exc
    return plan


class TestPlanGenerator:
    __test__ = False
    def __init__(self, client, max_rounds=5, report=print, validate_extra=None):
        self.client, self.max_rounds, self.report = client, max_rounds, report
        self.validate_extra = validate_extra

    def generate(self, request, spec, evidence, *, original=None, process_evidence=None):
        from .config import MODEL, generation_options
        from .requirement import extract_json
        from src.pipeline.region_contract import terminal_region_problems
        region_problems = terminal_region_problems(spec)
        if region_problems:
            raise PlanFeasibilityError('需求终态区域无可行解释，先修正规格：' + '；'.join(region_problems))
        prompt = Path(__file__).with_name("prompts").joinpath("testplan_skill.md").read_text(encoding="utf-8")
        source = ("最新用户原话（显式约束优先）：\n" + original + "\n\n") if original else ""
        messages = [{"role": "system", "content": prompt}, {"role": "user", "content": source +
            "已解析的执行需求：\n%s\n\n已校验设备与需求规格：\n%s" % (request, json.dumps(spec, ensure_ascii=False, indent=2))}]
        if process_evidence:
            messages[-1]["content"] += "\n冻结场景的驱动绑定与独立检查：\n" + json.dumps(process_evidence, ensure_ascii=False)
        evidence = Path(evidence)
        evidence.mkdir(parents=True, exist_ok=True)
        for round_no in range(1, self.max_rounds + 1):
            self.report("[test-plan] LLM 正在生成启动、激励、采样与路径验收计划（第%d次）…" % round_no)
            payload = {"model": MODEL, "messages": messages, **generation_options(12288)}
            response = self.client.chat_completions(payload, prefer_stream=True)
            (evidence / ("round_%03d.response.json" % round_no)).write_text(
                json.dumps(response, ensure_ascii=False, indent=2), encoding="utf-8")
            reply = response["choices"][0]["message"].get("content") or ""
            plan = None
            try:
                plan = json.loads(extract_json(reply) or "null")
                validate_test_plan(plan, spec)
                if self.validate_extra is not None:
                    self.validate_extra(plan, spec)
                if spec.get("axes") and not any(c.get("terminal") is True for c in plan["path_checks"]):
                    raise TestPlanError("新生成的运动任务计划必须至少有一条 terminal:true 完整路径，明确结束时保持的位置和工艺状态")
                if original:
                    from .intent_review import intent_problem
                    problem = intent_problem(self.client, original, {
                        "task_goal": spec["task_goal"], "acceptance": spec["acceptance"],
                        "test_plan": plan, "independent_process_checks": process_evidence,
                        "mapped_motion_axes": spec.get("axes", []),
                        "measurement_channels": [p for p in spec["io_list"] if p["dir"] == "input"],
                    }, checks=(
                        "候选包含规格与可执行验收条件。只评估用户明确提出的约束，逐项核对程序实际验收覆盖，"
                        "运行器直接执行结构化的 actions、completion，并用真实采样执行 path_checks.points、"
                        "terminal、timing、holds、visits 和 event_timing；这些结构化字段都是可执行验收，无需在 acceptance 重复。"
                        "visits 的 min_s/max_s 逐次检查连续到位时长；不需再有 holds 或 timing 才算有效。"
                        "event_timing 检查 from/to 两组条件分别首次由假变真时的有符号时间差，允许负下界表达同步。"
                        "只有 intent 和 desc 是描述。wait_until 列为激励前置条件时，实测条件不满足会阻止激励并判失败。"
                        "mapped_motion_axes 是PLC控制接口轴，其中discrete接口通过动作程序驱动实际关节，"
                        "实际驱动清单及映射以independent_process_checks.driven_physical_joints和command_groups为准。"
                        "物理关节不必与PLC接口轴同名；只有两处都未绑定的关节才不接收运动指令。"
                        "discrete 轴反馈是动作完成码，measurement_channels 中另有真实位置或工艺测量，两者可同时用于验收。"
                        "路点 position tolerance 依据设备 poswin；用户未指定精度时可采用该默认值。"
                        "明确要求恰好 N 次时需用 visits 计数真实到位段，"
                        "或用等效的独立物理计数；按序匹配 N 个路点仍可能漏掉第 N+1 次。"
                        "明确要求在位置持续停留时，用 visits 的每次持续时间上下界，或可验证的持续区间；"
                        "用户只要求最终停止而未指定到位驻留时长时，以completion和terminal核验终态即可，"
                        "不为中途到位或最终停止自行增加驻留时限。"
                        "接受贴合采样与扫描周期的时限窗口，一次往返总用时不能替代到位停留。"
                        "独立物理判据覆盖的检查也无需在测试计划重复。"))
                    if problem:
                        raise TestPlanError("用户意图验收覆盖不足：" + problem)
            except (ValueError, TypeError, KeyError) as exc:
                error = _plan_error_feedback(plan, spec, exc)
                (evidence / ("round_%03d.error.txt" % round_no)).write_text(error, encoding="utf-8")
                if isinstance(exc, PlanFeasibilityError):
                    raise
                shown = error if len(error) <= 12000 else error[:12000] + '\n其余错误已保留在本轮error.txt，先修复上述字段。'
                messages += [{"role": "assistant", "content": reply}, {"role": "user", "content":
                    "计划未通过校验：%s。修复指出的结构、引用与验收覆盖问题，保留原始工艺目标；重新输出完整JSON。" % shown}]
            else:
                self.report("[test-plan] 计划校验通过：%d个动作，%d条路径检查，采样%sms。" %
                            (len(plan["actions"]), len(plan["path_checks"]), plan["sampling"]["period_ms"]))
                return plan
        raise TestPlanError("LLM 测试计划未通过校验：" + error)

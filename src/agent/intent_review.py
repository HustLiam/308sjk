"""Review intermediate artifacts against the latest user instruction."""
import json
import os

from .config import MODEL
from .requirement import extract_json


def review_options():
    thinking = os.environ.get("LLM_REVIEW_THINKING", "enabled")
    result = {"max_tokens": int(os.environ.get("LLM_REVIEW_MAX_OUTPUT_TOKENS",
                                               os.environ.get("LLM_MAX_OUTPUT_TOKENS", "32768"))),
              "thinking": {"type": thinking}}
    if thinking == "enabled":
        result["reasoning_effort"] = os.environ.get("LLM_REVIEW_REASONING_EFFORT", "low")
    return result


def intent_problem(client, original, artifact, *, checks):
    response = client.chat_completions({
        "model": MODEL,
        "max_tokens": 2048,
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": (
                "检查候选产物是否遵守最新用户消息明确提出的约束。最新消息可能是增量要求，"
                "允许候选用会话上下文补齐信息，但不可覆盖用户明说的对象、方向、次数、尺寸、次序、持续时间、禁动或终态。"
                "允许合理的未指定参数、求解余量以及满足下限且不违反上限的目标。只指出具体矛盾或漏验，"
                "不把缺省参数、说明文字的详略、与用户要求相容的额外证据视为冲突。"
                "每项问题须能由用户原话和候选产物直接证实。不要将符合要求、未见冲突、"
                "需要核对、可能存在的问题或执行阶段才需提供的证据放入issues。"
                "输出前逐条删除不构成当前阶段实际错误的条目，无确定错误时返回空数组。"
                "不要增加任务要求，不写代码。只返回 JSON {\"issues\":[\"具体冲突或漏验\"]}，无问题时数组为空。"
                + checks)},
            {"role": "user", "content": json.dumps({
                "latest_user_message": original, "candidate": artifact,
            }, ensure_ascii=False)},
        ],
    })
    content = response["choices"][0]["message"].get("content") or ""
    try:
        issues = json.loads(extract_json(content) or content)["issues"]
    except (ValueError, TypeError, KeyError) as exc:
        raise ValueError("用户意图核对未返回可用的结构化结果") from exc
    if not isinstance(issues, list) or any(not isinstance(issue, str) or not issue.strip() for issue in issues):
        raise ValueError("用户意图核对结果须为问题字符串数组")
    if not issues:
        return None
    # Reviewers can include satisfied requirements in their own issues list.
    # Adjudicate proposed blockers rather than forwarding an unfiltered essay
    # to the generator and forcing it to change an already correct artifact.
    confirmation = client.chat_completions({
        "model": MODEL, **review_options(),
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": (
                "裁决审查意见是否构成真实阻断。逐项核对用户原话、候选产物和当前阶段语义，只保留"
                "能直接证明的约束矛盾或明确漏验。已满足、未见冲突、推测、待执行证据、默认容差和合理采样窗口"
                "均不能因审查意见把它们列出就成为错误。不要新增问题，不要扩张用户要求。"
                "工序目录的动作半程数与完整周期数不同；完整程序/测试判据须结合解释器语义理解。"
                "返回 JSON {\"confirmed\":[确实构成阻断的意见下标]}，下标从0开始，无真实阻断返回空数组。"
                + checks)},
            {"role": "user", "content": json.dumps({"latest_user_message": original, "candidate": artifact,
                                                       "proposed_issues": issues}, ensure_ascii=False)},
        ],
    })
    content = confirmation["choices"][0]["message"].get("content") or ""
    try:
        indices = json.loads(extract_json(content) or content)["confirmed"]
    except (TypeError, ValueError, KeyError) as exc:
        raise ValueError("审查意见裁决未返回有效下标") from exc
    if (not isinstance(indices, list) or any(type(i) is not int or not 0 <= i < len(issues) for i in indices)
            or len(set(indices)) != len(indices)):
        raise ValueError("审查意见裁决下标无效")
    return "；".join(issues[i] for i in indices) or None

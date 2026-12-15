"""Account checks and task credentials must never need a live model."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests

from src.agent import assembly_plc as plc


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(plc, "MODEL", "deepseek-flash")
    monkeypatch.setattr(plc, "API_URL", "https://api.deepseek.com")
    monkeypatch.setattr(plc, "get_api_key", lambda: "default-for-test")
    monkeypatch.delattr(requests.Session, "send")


@pytest.mark.parametrize("code,available", [(200, True), (200, False), (401, False), (402, False)])
def test_check_account_only_queries_balance(code, available):
    key = "sk-temporary-for-test"
    with patch.object(requests.Session, "get") as get:
        get.return_value.status_code = code
        get.return_value.json.return_value = {"is_available": available, "balance_infos": ["private"]}
        result = plc.check_account({"task_api_key": key, "request": "must not be forwarded"})
        get.assert_called_once_with("https://api.deepseek.com/user/balance",
                                    headers={"Authorization": "Bearer " + key},
                                    timeout=(4, 8), allow_redirects=False)
        assert result["available"] is available
        assert key not in str(result) and "private" not in str(result)


def test_bad_response_and_other_provider_do_not_use_key(monkeypatch):
    with patch.object(requests.Session, "get") as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"is_available": "false"}
        with pytest.raises(ValueError, match="无法查询"):
            plc.check_account({})
        get.reset_mock()
        with pytest.raises(ValueError, match="完整"):
            plc.check_account({"task_api_key": ""})
        monkeypatch.setattr(plc, "API_URL", "https://api.deepseek.com.example.org")
        with pytest.raises(ValueError, match="不支持"):
            plc.check_account({})
        with pytest.raises(ValueError, match="官方接口"):
            plc._task_key({"task_api_key": "sk-temporary-for-test"})
        get.assert_not_called()


def test_temporary_key_is_isolated_and_never_saved(tmp_path, monkeypatch):
    seen = []
    temporary = "sk-temporary-for-test"

    def generate(root, folder, scene, request, client, progress, limit):
        seen.append(client.api_key)
        raise RuntimeError("test error " + client.api_key)

    monkeypatch.setattr(plc, "catalog", lambda root: [{"id": "sample"}])
    monkeypatch.setattr(plc, "generate", generate)
    with ThreadPoolExecutor(max_workers=1) as executor:
        jobs = plc.AssemblyJobs(SimpleNamespace(root=tmp_path, executor=executor, max_iters=1))
        payload = {"scene": "sample", "request": "motion"}
        with pytest.raises(ValueError):
            jobs.start(dict(payload, task_api_key=temporary))
        for options in ({"task_api_key": temporary}, {}):
            job = jobs.start(dict(payload, confirm=True, **options))
            executor.submit(lambda: None).result(timeout=3)
            state = jobs.status(job["task"])
            assert state["status"] == "failed" and state["message"] == "test error ***"
            text = (jobs.folder(job["task"]) / "web.json").read_text(encoding="utf-8")
            assert temporary not in text and "default-for-test" not in text
        assert seen == [temporary, "default-for-test"]


def test_reading_old_billing_failure_keeps_original_file(tmp_path):
    jobs = plc.AssemblyJobs(SimpleNamespace(root=tmp_path))
    task = "assembly_" + "0" * 32
    folder = jobs.folder(task)
    folder.mkdir(parents=True)
    original = {"status": "failed", "message": "HTTP 402 insufficient_balance_error", "request": "motion"}
    plc.save(folder / "web.json", original)
    status = jobs.status(task)
    assert "余额不足" in status["message"] and "insufficient_balance_error" not in status["message"]
    assert status["request"] == original["request"]
    assert plc.read(folder / "web.json") == original


def test_checked_download_does_not_expose_a_failed_or_changed_candidate(tmp_path):
    from hashlib import sha256

    jobs = plc.AssemblyJobs(SimpleNamespace(root=tmp_path))
    task = "assembly_" + "a" * 32
    folder = jobs.folder(task)
    name = "checked_plcopen.xml"
    candidate = folder / plc.FILES[name]
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"checked")
    old = folder / plc.FILES["plcopen.xml"]
    old.parent.mkdir()
    old.write_bytes(b"not compiled")
    plc.save(folder / "web.json", dict(status="ready", files=[name], offline_checked=True,
                                       file_hashes={name: sha256(b"checked").hexdigest()}))
    assert jobs.file(task, name) == b"checked"
    with pytest.raises(ValueError, match="没有可下载"):
        jobs.file(task, "plcopen.xml")
    candidate.write_bytes(b"modified")
    with pytest.raises(ValueError, match="版本不一致"):
        jobs.file(task, name)


@pytest.mark.parametrize("unit,count,scale,expected", [
    ("degree", 1759, 0.01, 17.59), ("mm", -17254, 0.1, -1725.4)])
def test_assembly_inspection_does_not_mix_si_and_plc_units(unit, count, scale, expected):
    joint = dict(id="j001", resource="unit", joint_label="joint", fb="fb", cmd="target",
                 native_step=0.001, initial_native=1.23, native_range=[-4, 4],
                 initial=count, unit=unit, per_count=scale, raw_range=[-20000, 20000])
    data = plc._axis_interface(joint)
    assert (data["initial"], data["position_unit"]) == (count, "count")
    assert (data["initial_physical"], data["physical_unit"]) == (expected, unit)
    assert not any("native" in name for name in data)


def test_missing_structured_reply_retries_without_inventing_devices():
    import json
    pytest.importorskip("deepagents")
    selected = dict(axes=["j001"], gripper=None, task="move", question="")
    replies = iter([("inspect_assembly", {}), (None, None), ("Selection", selected)])

    def chat(payload):
        assert {tool["function"]["name"] for tool in payload["tools"]} == {"inspect_assembly", "Selection"}
        name, args = next(replies)
        msg = {"role": "assistant", "content": "text without a selection"}
        if name:
            msg.update(content="", tool_calls=[dict(id="call_" + name, type="function",
                       function=dict(name=name, arguments=json.dumps(args)))])
        return {"choices": [{"message": msg}]}

    fixed = SimpleNamespace(joints={"j001": dict(id="j001", resource="unit", joint_label="axis",
                            fb="actual", cmd="target", initial=500)}, gripper=None)
    assert plc.choose_devices(SimpleNamespace(chat_completions=chat), fixed, "move") == selected

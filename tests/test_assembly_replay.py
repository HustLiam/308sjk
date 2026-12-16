"""The simulation tab must never mix recordings from two generated programs."""
from types import SimpleNamespace
from hashlib import sha256

import pytest

from src.agent.assembly_plc import AssemblyJobs, FILES, save
from src.agent.assembly_replay import AssemblyReplays
from src.agent.assembly_run import sources


@pytest.fixture
def recording(tmp_path):
    jobs = AssemblyJobs(SimpleNamespace(root=tmp_path))
    folder = jobs.folder("assembly_" + "a" * 32)
    files = ("plcopen.xml", "test_plan.json", "requirement_spec.json", "scene.spec.json")
    for name in files:
        path = folder / FILES[name]
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(name.encode())
    aml = b"assembly"
    (folder / "requirements" / "AmlDocument.aml").write_bytes(aml)
    state = dict(task=folder.name, status="ready", request="motion",
                 scene=sha256(aml).hexdigest(), files=files)
    save(folder/"web.json", state)
    _, _, hashes = sources(folder)
    take = folder / "simulation_01"
    take.mkdir()
    save(folder/"playback.json", dict(task=folder.name, hashes=hashes, passed=True, take=take.name))
    save(take/"playback.json", {"times":[0,1]})
    (take/"poses.bin").write_bytes(b"recorded")
    return AssemblyReplays(jobs), folder, take


def test_recording_belongs_to_published_take(recording):
    service, folder, take = recording
    assert service.listing()[0]["passed"] is True
    assert service.file(folder.name, take.name, "poses.bin") == b"recorded"
    for bad_take, name in [(take.name, "../web.json"), ("..", "poses.bin"),
                           ("simulation_02", "poses.bin"), (take.name, "compile.json")]:
        with pytest.raises(ValueError):
            service.file(folder.name, bad_take, name)


@pytest.mark.parametrize("file", ["final/plcopen.xml","requirements/AmlDocument.aml","test_plan.json","scene.spec.json"])
def test_recording_rejects_changed_inputs(recording, file):
    service, folder, take = recording
    (folder/file).write_bytes(b"new")
    assert not service.listing()
    with pytest.raises(ValueError):
        service.file(folder.name,take.name,"playback.json")


def test_no_implicit_run_or_mismatched_assembly(recording):
    service, folder, _ = recording
    for payload in ({"scene":sources(folder)[0]["scene"]}, {"confirm": True, "scene":"other"}):
        with pytest.raises(ValueError):
            service.start(dict(task=folder.name, **payload))
    assert service.active is None

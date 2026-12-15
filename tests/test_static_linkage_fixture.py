"""The arm example must work as a single static CAD export without a sidecar."""
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np

from src.agent.scene_agent.collada_import import ColladaImporter
from src.agent.scene_agent.handoff_input import stage_input
from src.agent.scene_agent.handoff_motion import joints_of, load_devices


ARM = Path(__file__).resolve().parents[1] / 'examples/robotcell/static_linkage/arm.dae'


def test_renamed_arm_imports_with_no_motion_or_external_dependencies(tmp_path, monkeypatch):
    # Only the visual assembly and the geometry should be available to B.
    path = tmp_path / 'other model.dae'
    path.write_bytes(ARM.read_bytes())
    doc = ET.parse(path)
    assert not any(doc.findall('.//{*}' + tag) for tag in (
        'joint', 'bind_joint_axis', 'library_kinematics_models', 'library_animations', 'extra'))
    monkeypatch.chdir(tmp_path)
    source, root = stage_input(tmp_path / 'task', path=path.name)
    resources, scenes = load_devices(root, source['devices'])
    assert set(resources.records) == {'dae_lib/' + path.name}
    assert (root / 'dae_lib' / path.name).read_bytes() == ARM.read_bytes()
    assert source['joints'] == source['checks'] == []
    assert not joints_of(scenes)

    reader = ColladaImporter(resources)
    nodes = reader.scene(root / 'Main.dae', source['devices'][0]['uri'])
    parts = {n['source_id']: n for n in nodes if n['meshes']}
    assert len(parts) == 8
    assert {'base', 'upper_cover', 'forearm_cover', 'flange'} <= parts.keys()
    for part in parts.values():
        mesh, = part['meshes']
        triangles = np.asarray(reader.meshes[mesh]['vertices'])[reader.meshes[mesh]['faces']]
        # Check winding as well as nonzero volume. This catches mirrored extrusions.
        a, b, c = triangles.transpose(1, 0, 2)
        assert (a * np.cross(b, c)).sum() > 0
    resources.verify()

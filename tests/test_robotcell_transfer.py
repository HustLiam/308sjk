"""Validate measured alignment and continuous workpiece ownership changes."""
from types import SimpleNamespace

import mujoco
import numpy as np
import pytest

from src.agent.scene_agent.common import write_json
from src.agent.scene_agent.robotcell_transfer import WorkpieceTransfer


def test_workpiece_handoff_requires_alignment_and_feedback_and_preserves_pose(tmp_path):
    names = ('stock', 'input_gripper', 'fixture', 'output_gripper')
    bodies = []
    nodes = []
    ports = {}
    for i, owner in enumerate(names):
        source_body, wrapper = 2*i, 2*i+1
        joint = '<joint type="slide" axis="1 0 0"/><geom size=".04"/>' if i == 1 else ''
        x = (0., .01, .101, .101)[i]
        bodies.append(f'<body name="b{source_body}" pos="{x} 0 0">{joint}<body name="b{wrapper}"/></body>')
        nodes.extend([{'id': owner+'-source', 'component_id': owner, 'source_id': owner+'-dae', 'name': owner},
                      {'id': owner, 'component_id': owner, 'name': owner+' wrapper'}])
        ports[owner] = {'component_id': owner, 'source_node_id': owner+'-dae', 'offset': np.eye(4).tolist()}
    bodies.append('<body name="b8" mocap="true"><geom type="box" size=".08 .05 .01"/></body>')
    nodes.append({'id': 'part', 'component_id': 'part', 'name': 'part'})
    write_json(tmp_path/'data_destinations.json', {'nodes': nodes})
    write_json(tmp_path/'body_mapping.json', {'bodies': {f'b{i}': n for i, n in enumerate(nodes)}})
    model = mujoco.MjModel.from_xml_string('<mujoco><worldbody>'+''.join(bodies)+'</worldbody></mujoco>')
    data = mujoco.MjData(model)
    mujoco.mj_kinematics(model, data)
    joint = {'component_id': 'input_gripper', 'source_file': 'part.dae', 'source_id': 'closure'}
    feedback = {'closure_actual': 0}
    bound = SimpleNamespace(model=model, data=data, targets=[{**joint, 'name': 'closure_target'}],
                            feedback=[{**joint, 'name': 'closure_actual'}], read_feedback=lambda: feedback)
    transfer = WorkpieceTransfer(tmp_path, bound, {'part_id': 'part', 'ports': ports})
    transfer.actions = [
        {'name': 'pick', 'from': 'stock', 'holder': 'input_gripper', 'align': 'input_gripper'},
        {'name': 'secure', 'from': 'input_gripper', 'holder': 'fixture', 'align': 'fixture'},
    ]
    transfer.expected = [{'closure_target': 1}, {'closure_target': 1}]

    feedback['closure_actual'] = 1
    assert transfer.observe(0)['reached'] is False
    assert transfer.holder == 'stock'
    data.qpos[0] = -.008
    mujoco.mj_kinematics(model, data)
    feedback['closure_actual'] = -1
    assert transfer.observe(0)['reached'] is False
    feedback['closure_actual'] = 1
    assert transfer.observe(0)['reached'] is True
    assert data.mocap_pos[0] == pytest.approx([0, 0, 0])

    data.qpos[0] += .1
    mujoco.mj_kinematics(model, data)
    assert transfer.observe(1)['workpiece_holder'] == 'fixture'
    assert data.mocap_pos[0] == pytest.approx([.1, 0, 0])
    data.qpos[0] = 0
    mujoco.mj_kinematics(model, data)
    assert transfer.observe(1)['reached'] is True
    assert data.mocap_pos[0] == pytest.approx([.1, 0, 0])

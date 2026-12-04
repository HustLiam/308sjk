from copy import deepcopy
import hashlib
import json
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from src.agent.scene_agent.package_import import import_package, inspect_package
from src.agent.scene_agent.robotcell_authoring import AuthoringClarification
from src.agent.scene_agent.robotcell_station import draft_station_from_dae, inspect_station_dae, station_device_ordinals
from src.agent.scene_agent.robotcell_station_workflow import _layout_reference, _review_station, build_station_task, ST030_TRIANGLE
from src.agent.scene_agent.robotcell_aml import read_position_io
from test_robotcell_authoring import articulated_model


@pytest.fixture
def station_sources(articulated_model):
    root = ET.parse(articulated_model).getroot()
    visual = root.find('./library_visual_scenes/visual_scene/node')
    visual.set('name', 'Fixture platform')
    for tag in ('library_joints', 'library_kinematics_models', 'library_kinematics_scenes'):
        root.remove(root.find(tag))
    scene = root.find('scene')
    scene.remove(scene.find('instance_kinematics_scene'))
    # Use a package-root URI to a dependency in the source directory.
    shapes = ET.Element('COLLADA')
    shapes.append(deepcopy(root.find('asset')))
    shapes.append(deepcopy(root.find('library_geometries')))
    ET.ElementTree(shapes).write(articulated_model.with_name('fixture-shapes.dae'), encoding='utf-8')
    for mesh in visual.iter('instance_geometry'):
        mesh.set('url', 'file:///fixture-shapes.dae' + mesh.get('url'))
    fixture = articulated_model.with_name('fixture.dae')
    ET.ElementTree(root).write(fixture, encoding='utf-8')
    return [articulated_model, fixture]


def layout():
    return {'name': 'ST030', 'placements': [
        {'key': 'device_01', 'position_m': [2, 0, 1], 'rotation_deg': [0, 0, 90],
         'source': 'provided', 'evidence': 'Robot base fixture reference'},
        {'key': 'device_02', 'parent_key': 'device_01', 'position_m': [1, 0, 0],
         'rotation_deg': [0, 0, 0], 'source': 'assumed', 'evidence': 'Preview spacing'},
    ]}


def test_station_preserves_source_mechanics_fixed_base_hierarchy_and_provenance(station_sources, tmp_path):
    hashes = {source: hashlib.sha256(source.read_bytes()).hexdigest() for source in station_sources}
    inventory = inspect_station_dae(station_sources)
    arm, fixture = inventory['devices']
    assert [joint['name'] for joint in arm['joints']] == ['turn']
    assert arm['joints'][0]['initial_deg'] == pytest.approx(12)
    assert not fixture['joints'] and fixture['bounds_m']['max'][2] == pytest.approx(.3)

    draft, evidence = draft_station_from_dae(station_sources, tmp_path/'package', layout=layout(),
                                             expected_inventory=inventory)
    assert evidence['inventory'] == inventory
    assert evidence['resource_aliases'] == {'fixture-shapes.dae': 'models/source_01/fixture-shapes.dae'}
    for source, device in zip(station_sources, inventory['devices']):
        assert hashlib.sha256(source.read_bytes()).hexdigest() == hashes[source]
        assert (draft.parent / device['source_file']).read_bytes() == source.read_bytes()

    _, manifest = inspect_package(draft, evidence['resource_aliases'])
    assert manifest['schema_validation']['status'] == 'passed'
    assert len(manifest['components']) == 3 and not manifest['connections']
    _, parent, child = manifest['components']
    assert child['parent_id'] == parent['id'] == arm['component_id']
    assert child['id'] == fixture['component_id']
    assert np.allclose(parent['world'][:3, 3], [2, 0, 1])
    assert np.allclose(child['world'][:3, 3], [2, 1, 1])
    assert child['attributes']['PlacementSource']['value'] == 'assumed'
    assert child['attributes']['PlacementEvidence']['value'] == 'Preview spacing'
    assert child['attributes']['PlacementReference']['value'] == 'fixed_parent_base'

    compiled = import_package(draft, tmp_path/'scene', aliases=evidence['resource_aliases'])
    assert compiled['assembly']['compiled'] is True
    assert compiled['assembly']['actual_joints'] == 1 and compiled['assembly']['actual_geoms'] == 4
    assert compiled['model_frozen'] is False


def test_station_rejects_invalid_parent_layout_before_publishing_package(station_sources, tmp_path):
    cyclic = layout()
    cyclic['placements'][0]['parent_key'] = 'device_02'
    output = tmp_path/'invalid'
    with pytest.raises(AuthoringClarification, match='闭环'):
        draft_station_from_dae(station_sources, output, layout=cyclic)
    assert not output.exists()


def test_station_resolves_a_scoped_dae_tool_frame_in_the_compiled_scene(station_sources, tmp_path):
    arm = station_sources[0]
    source = ET.parse(arm)
    link = source.find('.//node[@id="moving"]')
    marker = ET.SubElement(link, 'node', sid='tool_mount', name='FrameOfInterest_ToolMountPoint')
    ET.SubElement(marker, 'translate').text = '.1 0 .05'
    source.write(arm, encoding='utf-8')

    draft, evidence = draft_station_from_dae(station_sources, tmp_path/'tool_package', layout=layout())
    report = import_package(draft, tmp_path/'tool_scene', aliases=evidence['resource_aliases'])
    source_arm = evidence['inventory']['devices'][0]
    tool = report['assembly']['robotcell_tool_frames'][source_arm['component_id']]
    assert tool['sid'] == 'tool_mount' and tool['source_file'] == source_arm['source_file']
    expected = {device['component_id']: index for index, device in enumerate(evidence['inventory']['devices'], 1)}
    assert station_device_ordinals({**report, 'components': report['components'][::-1]}) == expected
    assert report['assembly']['compiled'] and tool['site'].startswith('tcp_')
    assert ET.parse(tmp_path/'tool_scene/scene.xml').find(f'.//site[@name="{tool["site"]}"]') is not None


def test_reference_triangle_requires_exact_resources_and_order():
    preset = json.loads(ST030_TRIANGLE.read_text(encoding='utf8'))
    inventory = {'resources_digest': preset['resources_digest'],
                 'devices': [{'file': name} for name in preset['device_files']]}
    assert _layout_reference(inventory) == preset['layout']
    assert _layout_reference({**inventory, 'devices': inventory['devices'][::-1]}) is None
    assert _layout_reference({**inventory, 'resources_digest': 'modified'}) is None


def test_station_review_resolves_known_device_references_after_invalid_reply():
    facts = {'components': [
        {'id': f'id-{index}', 'name': f'Arm_{index}', 'ordinal': index, 'tool_frame': {'site': f'tcp_{index}'}}
        for index in (1, 2, 3)
    ]}
    replies = [
        [{'kind': 'touch', 'device': 'unknown', 'target': 2}],
        [{'kind': 'touch', 'device': '机械臂 1', 'target': 2},
         {'kind': 'touch', 'device': 'Arm_2', 'target': 'device_03'},
         {'kind': 'translate', 'device': 'id-3', 'delta_m': [0, 0, .1]}],
    ]

    class Reviewer:
        def chat_completions(self, payload):
            if len(replies) == 1:
                assert 'unknown' in json.loads(payload['messages'][-1]['content'])['previous_action_error']
            answer = {'status': 'ready', 'summary': '顺序明确', 'questions': [], 'motion_request': '验证末端动作',
                      'cartesian_actions': replies.pop(0)}
            return {'choices': [{'message': {'content': json.dumps(answer)}}]}

    review = _review_station('审查工艺', facts, Reviewer())
    assert review['cartesian_actions'] == [
        {'kind': 'touch', 'device': 'id-1', 'target': 'id-2'},
        {'kind': 'touch', 'device': 'id-2', 'target': 'id-3'},
        {'kind': 'translate', 'device': 'id-3', 'delta_m': [0, 0, .1]},
    ]


def test_station_rejects_a_changed_dependency_even_if_layout_bounds_are_unchanged(station_sources, tmp_path):
    inventory = inspect_station_dae(station_sources)
    shape = station_sources[1].with_name('fixture-shapes.dae')
    shape.write_text(shape.read_text(encoding='utf-8')+'\n', encoding='utf-8')
    output = tmp_path/'stale'
    with pytest.raises(AuthoringClarification, match='资源已变化'):
        draft_station_from_dae(station_sources, output, layout=layout(), expected_inventory=inventory)
    assert not output.exists()


def test_station_uses_exact_frozen_layout_and_allocates_unique_multi_device_io(articulated_model, tmp_path):
    other = articulated_model.with_name('second-arm.dae')
    other.write_bytes(articulated_model.read_bytes())
    paths = [articulated_model, other]
    layout_proposal = layout()
    responses = iter((layout_proposal, {'status': 'ready', 'summary': '装配通过',
                                       'questions': [], 'motion_request': ''}))

    class ReviewClient:
        def chat_completions(self, payload):
            return {'choices': [{'message': {'content': json.dumps(next(responses))}}]}

    folder = tmp_path/'station_task'
    client = ReviewClient()
    staged = build_station_task(folder, dae_paths=paths, client=client, require_layout_approval=True)
    assert staged['review']['status'] == 'awaiting_layout_approval'
    assert not staged['scene'] and not (folder/'standard.aml').exists()
    saved_layout = json.loads((folder/'station_layout.json').read_text(encoding='utf-8'))
    assert all(p['source'] == 'assumed' for p in saved_layout['placements'])
    # A user approval operates on the captured geometry even if the original later changes.
    other.write_text('original authoring input revised', encoding='utf-8')
    accepted = build_station_task(folder, dae_paths=paths, client=client,
                                  layout=saved_layout, layout_approved=True)
    assert accepted['review']['ok'], accepted['review']
    assert accepted['review']['device_count'] == 2
    points = read_position_io(accepted['aml'])['io_list']
    assert len(points) == len({p['address'] for p in points}) == len({p['name'] for p in points}) == 8
    assert accepted['report']['assembly']['robotcell_io']['bindings'] == 4


def test_existing_station_aml_keeps_frames_and_fixed_mounts_without_replanning(station_sources, tmp_path):
    source, evidence = draft_station_from_dae(station_sources, tmp_path/'source_package', layout=layout())
    assert evidence['resource_aliases']
    # The portable draft's AML carries fixed Frames. It requires the standards-compatible
    # relative model dependencies before an independent re-import.
    fixture = station_sources[1]
    root = ET.parse(fixture)
    for mesh in root.iter('instance_geometry'):
        mesh.set('url', mesh.get('url').replace('file:///', ''))
    root.write(fixture, encoding='utf-8')
    source, _ = draft_station_from_dae(station_sources, tmp_path/'portable_package', layout=layout())

    class ReviewClient:
        calls = 0

        def chat_completions(self, payload):
            self.calls += 1
            return {'choices': [{'message': {'content': json.dumps({
                'status':'ready', 'summary':'原始安装位姿通过复核', 'questions':[], 'motion_request':'',
            })}}]}

    client = ReviewClient()
    result = build_station_task(tmp_path/'from_aml', aml_path=source, client=client)
    assert result['review']['ok'], result['review']
    assert client.calls == 1 and result['review']['layout_origin'] == 'source_aml'
    pre, post = (inspect_package(path)[1]['components'] for path in (source, result['aml']))
    assert [row['parent_id'] for row in pre] == [row['parent_id'] for row in post]
    for original, enriched in zip(pre, post):
        assert np.array_equal(original['world'], enriched['world'])

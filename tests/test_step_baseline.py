"""Round-trip real STEP Part 21 files, including shared products and external parts."""
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np
import pytest

pytest.importorskip('OCP')

from examples.robotcell.step_fixture import write_fixture
from src.agent.scene_agent.collada_import import ColladaImporter
from src.agent.scene_agent.common import read_json
from src.agent.scene_agent.resources import PackageResources
from src.agent.scene_agent.step_baseline import build_baseline, verify_baseline


@pytest.fixture
def assembly(tmp_path):
    step = write_fixture(tmp_path / '外部件' / 'cell.step', external=True)
    folder = tmp_path / 'baseline'
    build_baseline(step, folder, station_id='ST010')
    return step, folder, read_json(folder / 'index.json')


def test_external_assembly_occurrences_and_geometry(assembly, tmp_path):
    step, folder, design = assembly
    report = read_json(folder / 'baseline_check.json')
    assert (report['instances'], report['devices'], report['parts'], report['mesh_definitions']) == (13, 4, 8, 6)
    assert len(design['source']['files']) == 7
    assert len({r['id'] for r in design['instances']}) == 13
    arms = [r for r in design['instances'] if r['product_name'] == 'Arm']
    assert arms[0]['device'] != arms[1]['device']
    assert arms[0]['geometry_uri'] == arms[1]['geometry_uri']
    assert arms[0]['external_file_candidates'] == ['cell_Arm.stp']
    assert np.allclose(np.asarray([r['world'] for r in arms])[:, :3, 3], [[.43, .07, .26], [.97, .13, .23]])
    assert np.allclose(np.asarray(arms[0]['local'])[:3, 3], [-.03, -.03, .18])
    assert all(r['link'] == 'link_2' for r in arms)
    reader = ColladaImporter(PackageResources(folder))
    scene = reader.scene(folder / 'Main.dae', '')
    assert sum(bool(n['meshes']) for n in scene) == 8
    bed = next(row for row in design['instances'] if row['product_name'] == 'Bed')
    mesh = reader.meshes[bed['geometry_uri'].split('#')[0] + '#geometry']
    assert np.allclose(np.ptp(mesh['vertices'], axis=0), [1.2, .2, .05])
    a, b, c = np.asarray(mesh['vertices'])[mesh['faces']].transpose(1, 0, 2)
    assert np.sum(a * np.cross(b, c)) / 6 == pytest.approx(1.2 * .2 * .05)
    # Rebuilding elsewhere must preserve both occurrence IDs and geometry references.
    repeat = tmp_path / 'repeat'
    build_baseline(step, repeat, station_id='ST010')
    assert read_json(repeat / 'index.json') == design
    with pytest.raises(ValueError, match='已存在'):
        build_baseline(step, repeat, station_id='ST010')


def test_non_mm_source_and_y_up_are_applied_once(tmp_path):
    step = write_fixture(tmp_path / 'cell.step')
    step.write_bytes(step.read_bytes().replace(b'SI_UNIT(.MILLI.,.METRE.)', b'SI_UNIT(.CENTI.,.METRE.)'))
    folder = tmp_path / 'out'
    build_baseline(step, folder, station_id='S1', up_axis='Y')
    design = read_json(folder / 'index.json')
    assert design['source']['files'][step.name]['length_units'] == ['centimetre']
    arm = next(row for row in design['instances'] if row['name'] == 'Arm')
    assert np.allclose(np.asarray(arm['world'])[:3, 3], [4.3, -2.6, .7])
    reader = ColladaImporter(PackageResources(folder))
    reader.scene(folder / 'Main.dae', '')
    mesh = reader.meshes[arm['geometry_uri'].split('#')[0] + '#geometry']
    assert np.allclose(np.ptp(mesh['vertices'], axis=0), [2, .6, .8])


@pytest.mark.parametrize('reference,reason', [
    (b'missing.stp', '缺少 STEP 文件'),
    (b'../other.stp', '越出总装目录'),
    (b'cell.step', '成环'),
])
def test_invalid_external_ref_never_publishes(tmp_path, reference, reason):
    step = write_fixture(tmp_path / 'cell.step', external=True)
    step.write_bytes(step.read_bytes().replace(b'cell_Bed.stp', reference))
    with pytest.raises(ValueError, match=reason):
        build_baseline(step, tmp_path / 'out', station_id='S1')
    assert not (tmp_path / 'out').exists()


def test_selection_must_cover_each_part_once(assembly, tmp_path):
    step, folder, design = assembly
    layout = read_json(folder / 'layout.json')
    for item in layout['devices']:
        item.update(role='fixture', role_path='Test/Fixture')

    def rebuild():
        build_baseline(step, tmp_path / 'out', station_id='ST010', layout=layout)

    layout['devices'].append(dict(layout['devices'][0], id=design['instances'][0]['id']))
    with pytest.raises(ValueError, match='重叠'):
        rebuild()
    layout['devices'] = layout['devices'][:3]
    with pytest.raises(ValueError, match='未分配'):
        rebuild()
    layout['source_digest'] = 'different'
    with pytest.raises(ValueError, match='归属表'):
        rebuild()
    assert not (tmp_path / 'out').exists()


def test_detect_changed_station_and_mesh(assembly):
    _, folder, design = assembly
    main = folder / 'Main.dae'
    original = main.read_bytes()
    tree = ET.parse(main)
    station = tree.find('./{*}library_visual_scenes/{*}visual_scene/{*}node')
    ET.SubElement(station, 'translate').text = '0.25 0 0'
    tree.write(main)
    with pytest.raises(ValueError, match='工位坐标'):
        verify_baseline(folder, design)
    main.write_bytes(original)
    part = next(iter(design['source']['geometry'].values()))
    path = folder / Path(part['uri'].split('#')[0])
    path.write_bytes(path.read_bytes() + b'\n')
    with pytest.raises(ValueError, match='几何摘要'):
        verify_baseline(folder, design)

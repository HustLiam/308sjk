"""Reference extraction is independent of any workspace cache or simulation runtime."""
import hashlib
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from src.agent.scene_agent.common import SceneError
from src.agent.scene_agent.st010_reference import reference_input


AML = ROOT / 'AML_RobotCell_en_public/AML_RobotCell_en/AmlDocument.aml'


@pytest.fixture(scope='module')
def group():
    return reference_input(AML)


def test_reference_preserves_aml_identity_and_recursive_dae_provenance(group):
    source = group['source']
    assert source['kind'] == 'public_aml_reference'
    assert source['scope'] == 'ST010/010RB_100'
    assert source['sha256'] == hashlib.sha256(AML.read_bytes()).hexdigest()
    assert len(source['resource_sha256']) == 76
    assert len(group['devices']) == 4
    assert json.loads(json.dumps(group, allow_nan=False)) == group
    station = ET.parse(AML).find(".//{*}InternalElement[@Name='ST010']")
    assert group['station'] == dict(id=station.get('ID'), name='ST010')
    for device in group['devices']:
        el = station.find(f".//{{*}}InternalElement[@ID='{device['id']}']")
        assert el.get('Name') == device['name']
        assert el.find('{*}RoleRequirements').get('RefBaseRoleClassPath') == device['role_path']
        assert device['parent_id'] == station.get('ID')
        assert source['device_paths'][device['id']] == 'Station/ST010/010RB_100/' + device['name']
        file, node = device['uri'].split('#')
        assert file in source['resource_sha256']
        assert ET.parse(AML.parent / file).find(f".//{{*}}node[@id='{node}']") is not None
    for file, digest in source['resource_sha256'].items():
        assert file.startswith('dae_lib/') and file.endswith('.dae')
        assert hashlib.sha256((AML.parent / file).read_bytes()).hexdigest() == digest


def test_reference_uses_actual_slide_and_wrist_mounts(group):
    devices = {d['role']: d['id'] for d in group['devices']}
    ports = {p['id']: p for p in group['ports']}
    assert len(ports) == 4
    assert set(ports) == group['source']['port_references'].keys()
    assert len(group['source']['internal_links']) == 1
    connections = {}
    for pair in group['pairs']:
        host, guest = ports[pair['host']], ports[pair['guest']]
        connections[host['device']] = (host['link'], guest['device'])
        # Public source rounds attachment points to a few micrometres.
        assert np.linalg.norm(np.asarray(pair['offset'])[:3, 3]) < 1e-5
        assert 'InternalLink' in pair['evidence']
    assert connections == {
        devices['rail']: ('KL1500_3.1_Schlitten', devices['robot']),
        devices['robot']: ('KR240R2700prime_KRxxxRultra.6.1', devices['gripper']),
    }
    rail, *arm = group['checks']
    assert (rail['delta'], rail['unit']) == (100, 'mm')
    assert rail['joint'].endswith('_Prismatic.1')
    assert rail['follows'] == [devices['robot'], devices['gripper']]
    assert rail['stationary'] == [devices['controller']]
    assert len(arm) == 6
    for i, check in enumerate(arm, 1):
        assert check['joint'].endswith(f'_Joint_{i}')
        assert (check['delta'], check['unit']) == (10, 'deg')
        assert len(check['follows_links']) == 6 - i
        assert check['follows'] == [devices['gripper']]
        assert set(check['stationary']) == {devices['rail'], devices['controller']}


def test_full_station_retains_group_poses_and_adds_only_peripherals(group):
    station = reference_input(AML, whole_station=True)
    assert station['source']['scope'] == 'ST010'
    assert len(station['source']['resource_sha256']) == 86
    assert all(d in station['devices'] for d in group['devices'])
    extra = {d['id']: d['name'] for d in station['devices'] if d not in group['devices']}
    assert set(extra.values()) == {'T510198_7', '010ABS100'}
    assert all(extra.keys() <= set(c['stationary']) for c in station['checks'])
    assert station['ports'] == group['ports']
    assert station['pairs'] == group['pairs']


def test_reference_requires_st010_instead_of_substituting_another_station(tmp_path):
    other = tmp_path / 'other.aml'
    other.write_text('<CAEXFile><InstanceHierarchy><InternalElement Name="ST030" ID="other"/>'
                     '</InstanceHierarchy></CAEXFile>', encoding='utf-8')
    with pytest.raises(SceneError, match='ST010'):
        reference_input(other)

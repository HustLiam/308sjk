"""The offline animation must use real CAD shapes and MuJoCo bind poses."""
import base64
import json
from types import SimpleNamespace

import numpy as np
import pytest

from src.agent.scene_agent import handoff_preview_mesh as preview
from src.agent.scene_agent.common import SceneError
from src.agent.scene_agent.resources import PackageResources


def _decode(row):
    q = np.frombuffer(base64.b64decode(row['vertices']), dtype='<u2').reshape(-1, 3)
    f = np.frombuffer(base64.b64decode(row['faces']), dtype='<u4').reshape(-1, 3)
    xyz = row['lo'] + (np.array(row['hi']) - row['lo']) * (q / 65535)
    return xyz, f


def test_instance_transform_and_same_body_parts(tmp_path, monkeypatch):
    # Y_UP geometry in millimetres, including an unused point off the plane.
    path = tmp_path / 'plate.dae'
    path.write_text("""<COLLADA><asset><unit meter=".001"/><up_axis>Y_UP</up_axis></asset>
        <library_geometries><geometry id="plate"><mesh>
          <source id="points"><float_array>0 0 0  100 0 0  0 200 0  1000 1000 1000</float_array>
          <technique_common><accessor count="4" stride="3"/></technique_common></source>
          <triangles><input semantic="POSITION" source="#points"/><p>0 1 2</p></triangles>
        </mesh></geometry>
        <geometry id="tab"><mesh>
          <source id="tabPoints"><float_array>0 0 0  100 0 0  0 0 300</float_array>
          <technique_common><accessor count="3" stride="3"/></technique_common></source>
          <triangles><input semantic="POSITION" source="#tabPoints"/><p>0 1 2</p></triangles>
        </mesh></geometry></library_geometries></COLLADA>""", encoding='utf-8')
    a, b = 'plate.dae#plate', 'plate.dae#tab'
    scenes = {'tool': {'base': {'meshes': []}, 'tip': {'meshes': [a, b]}},
              'arm': {'tip': {'meshes': [a]}}}
    ids = {('tool', 'tip'): np.int32(1), ('arm', 'tip'): 2}
    data = SimpleNamespace(xmat=np.tile(np.eye(3).ravel(), (3, 1)),
                           xpos=np.array([[0, 0, 0], [1, 2, 3], [-2, 0, 1]]))
    data.xmat[1] = [0, -1, 0, 1, 0, 0, 0, 0, 1]
    reads = []
    original = preview.ColladaImporter.mesh

    def track(*args):
        key = original(*args)
        reads.append(key)
        return key

    monkeypatch.setattr(preview.ColladaImporter, 'mesh', track)
    rows = preview.preview_meshes(PackageResources(tmp_path), scenes, ids, data)
    assert reads == [a, b]
    assert [(r['device'], r['body']) for r in rows] == [('tool', 1), ('arm', 2)]
    assert json.loads(json.dumps(rows, allow_nan=False)) == rows
    points, faces = _decode(rows[0])
    np.testing.assert_array_equal(faces, [[0, 1, 2], [3, 4, 5]])
    np.testing.assert_allclose(points, [[1, 2, 3], [1, 2.1, 3], [1, 2, 3.2],
                                        [1, 2, 3], [1, 2.1, 3], [1.3, 2, 3]])
    flat, _ = _decode(rows[1])
    np.testing.assert_allclose(flat, [[-2, 0, 1], [-1.9, 0, 1], [-2, 0, 1.2]], atol=1e-12)


def test_decimation_keeps_tiny_disconnected_part_and_extents():
    # A tessellated flat plate and a tiny independent piece within the same
    # spatial cell, as encountered in CAD exports of multi-part fixtures.
    side = 32
    x, y = np.mgrid[:side, :side] / (side - 1)
    plate = np.stack((x.ravel(), y.ravel(), np.zeros(x.size)), axis=1)
    tab = np.array([[0., 0., .001], [.001, 0., .001], [0., .001, .001]])
    vertices = np.concatenate([plate, tab])
    a = np.arange(plate.shape[0]).reshape(side, side)[:-1, :-1].ravel()
    faces = np.vstack([np.stack((a, a + 1, a + side), axis=1),
                       np.stack((a + 1, a + side + 1, a + side), axis=1),
                       np.arange(3) + len(plate)])
    v, f = preview._simplify(vertices, faces, 130)
    assert 50 < len(f) < 200
    assert f.min() >= 0 and f.max() < len(v)
    np.testing.assert_allclose(v[f].min(axis=(0, 1)), [0, 0, 0])
    np.testing.assert_allclose(v[f].max(axis=(0, 1)), [1, 1, .001])
    np.testing.assert_allclose(v[f][v[f][:, :, 2].max(axis=1) > 0], [tab])
    again = preview._simplify(vertices, faces, 130)
    np.testing.assert_array_equal(again[0], v)
    np.testing.assert_array_equal(again[1], f)


def test_empty_or_invalid_geometry_never_draws_placeholder(tmp_path):
    resources = PackageResources(tmp_path)
    assert preview.preview_meshes(resources, {'a': {'n': {'meshes': []}}}, {}, None) == []
    (tmp_path / 'bad.dae').write_text('<COLLADA><geometry id="g"><mesh/></geometry></COLLADA>')
    with pytest.raises(SceneError, match='没有有效三角面'):
        preview.preview_meshes(resources, {'a': {'n': {'meshes': ['bad.dae#g']}}},
                               {('a', 'n'): 1}, None)


def test_face_budget_counts_reused_geometry_per_instance(monkeypatch):
    meshes = {'clip': (None, range(12)), 'arm': (None, range(2000)), 'base': (None, range(8000))}
    counts = {'clip': 40, 'arm': 3, 'base': 1}
    monkeypatch.setattr(preview, '_FACE_BUDGET', 2200)
    sizes = preview._targets(meshes, counts)
    assert sizes['clip'] == 12
    assert 0 < sizes['arm'] < sizes['base'] < 8000
    assert 2180 <= sum(counts[k] * sizes[k] for k in sizes) <= 2200

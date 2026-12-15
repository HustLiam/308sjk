"""Compact world-space CAD geometry for offline motion review only."""
import base64
from collections import Counter
import math

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

from .collada_import import ColladaImporter


_FACE_BUDGET = 190_000


def _targets(meshes, occurrences):
    """Share the page budget across instances without starving small parts."""
    counts = {key: len(f) for key, (_, f) in meshes.items()}
    if sum(n * occurrences[key] for key, n in counts.items()) <= _FACE_BUDGET:
        return counts
    # Cap each cost at its original size. Large CAD fixtures get fewer samples
    # per triangle so that the robot, wrist and small fittings retain detail.
    low, high = 0., math.sqrt(max(counts.values()))
    for _ in range(20):
        scale = (low + high) / 2
        targets = {key: min(n, max(32, round(math.sqrt(n) * scale))) for key, n in counts.items()}
        if sum(n * occurrences[key] for key, n in targets.items()) > _FACE_BUDGET:
            high = scale
        else:
            low = scale
    return targets


def _fit_vertices(vertices, faces, groups, normal, area):
    """Fit each cluster to its incident planes to preserve sharp CAD edges."""
    count = np.bincount(groups)
    center = np.column_stack([np.bincount(groups, weights=v) / count for v in vertices.T])
    # Normal equations of the area-weighted point-to-plane distances.
    plane = normal / np.sqrt(area[:, None])
    offset = np.einsum('ij,ij->i', plane, vertices[faces[:, 0]])
    corners = groups[faces].ravel()

    def total(values):
        return np.bincount(corners, weights=values.repeat(3), minlength=len(center))

    matrix = np.empty((len(center), 3, 3))
    for i in range(3):
        for j in range(i + 1):
            matrix[:, i, j] = matrix[:, j, i] = total(plane[:, i] * plane[:, j])
    rhs = np.column_stack([total(n * offset) for n in plane.T])
    # A small penalty towards the centroid handles flat/singular patches.
    weight = np.maximum(total(area) * .001, 1e-20)
    matrix += weight[:, None, None] * np.eye(3)
    rhs += weight[:, None] * center
    fit = np.linalg.solve(matrix, rhs[:, :, None])[:, :, 0]
    lower = np.full_like(fit, np.inf)
    upper = np.full_like(fit, -np.inf)
    np.minimum.at(lower, groups, vertices)
    np.maximum.at(upper, groups, vertices)
    fit = np.clip(fit, lower, upper)
    # Keep a component's outer dimensions (including thin flanges) intact.
    fit = np.where(lower == lower.min(axis=0), lower, fit)
    return np.where(upper == upper.max(axis=0), upper, fit)


def _cluster(vertices, faces, target):
    target = max(16, target)
    if len(faces) <= target:
        return vertices, faces
    normal = np.cross(vertices[faces[:, 1]] - vertices[faces[:, 0]],
                      vertices[faces[:, 2]] - vertices[faces[:, 0]])
    area = np.linalg.norm(normal, axis=1)  # twice the area, nonzero by importer
    span = np.ptp(vertices, axis=0)
    unit = (vertices - vertices.min(axis=0)) / np.where(span > 0, span, 1)
    pitch = math.sqrt(area.sum() / target)
    best = None
    for _ in range(5):
        # Quantize each axis separately to retain thin plates and flat meshes.
        size = np.clip(np.rint(span / pitch), 1, 65535).astype(np.int64)
        x, y, z = np.rint(unit * size).astype(np.int64).T
        keys = (x * (size[1] + 1) + y) * (size[2] + 1) + z
        groups = np.unique(keys, return_inverse=True)[1].ravel()
        mapped = groups[faces]
        i, j, k = mapped.T
        mapped = mapped[(i != j) & (j != k) & (i != k)]
        if not len(mapped):
            pitch /= 2
            continue
        # Preserve the original winding of a surviving triangle.
        a, b, c = np.sort(mapped, axis=1).T
        scale = groups.max() + 1
        keep = np.unique((a * scale + b) * scale + c, return_index=True)[1]
        error = abs(len(keep) - target)
        if best is None or error < best[0]:
            best = error, groups, mapped[keep]
        if error < .08 * target:
            break
        pitch *= math.sqrt(len(keep) / target)
    if best is None:
        return vertices, faces
    _, groups, mapped = best
    return _fit_vertices(vertices, faces, groups, normal, area), mapped


def _simplify(vertices, faces, target):
    """Keep disconnected subparts separate, even within the same geometry."""
    if len(faces) <= target:
        return vertices, faces
    # CAD exporters often duplicate vertices at seams. Weld coincident points
    # for connectivity only within this one mesh, never across moving bodies.
    vertices, inverse = np.unique(vertices, axis=0, return_inverse=True)
    faces = inverse.ravel()[faces]
    edges = (faces[:, 0].repeat(2), faces[:, 1:].ravel())
    graph = coo_matrix((np.ones(len(faces) * 2, dtype=bool), edges), shape=(len(vertices),) * 2)
    _, labels = connected_components(graph, directed=False)
    group = labels[faces[:, 0]]
    order = group.argsort(kind='stable')
    parts, triangles = [], []
    start = 0
    for indexes in np.split(order, np.flatnonzero(np.diff(group[order])) + 1):
        used, local = np.unique(faces[indexes], return_inverse=True)
        v, f = _cluster(vertices[used], local.reshape(-1, 3), round(target * len(indexes) / len(faces)))
        parts.append(v)
        triangles.append(f + start)
        start += len(v)
    return np.concatenate(parts), np.concatenate(triangles)


def _encode(device, body, sources, meshes, data):
    parts, triangles = [], []
    start = 0
    for source in sources:
        vertices, faces = meshes[source]
        parts.append(vertices)
        triangles.append(faces + start)
        start += len(vertices)
    # A node can have several instance_geometry children. Keep them together
    # and drop unreferenced vertices before computing the quantization bounds.
    used, faces = np.unique(np.concatenate(triangles), return_inverse=True)
    world = np.concatenate(parts)[used] @ data.xmat[body].reshape(3, 3).T + data.xpos[body]
    lo, hi = world.min(axis=0), world.max(axis=0)
    unit = (world - lo) / np.where(hi > lo, hi - lo, 1)
    packed = np.rint(unit * 65535).astype('<u2')
    # Discard zero-area triangles from clustering or quantization before the
    # viewer computes flat normals. Signed int64 also covers 65535² products.
    a, b, c = packed.astype(np.int64)[faces.reshape(-1, 3).T]
    faces = faces.reshape(-1, 3)[np.any(np.cross(b - a, c - a), axis=1)]
    return dict(body=int(body), device=device, lo=lo.tolist(), hi=hi.tolist(),
                vertices=base64.b64encode(packed.tobytes()).decode('ascii'),
                faces=base64.b64encode(faces.astype('<u4').tobytes()).decode('ascii'))


def preview_meshes(resources, scenes, ids, data):
    """Encode initial MjData poses in metres, preserving each body's identity."""
    bodies = [(device, ids[device, node_id], node['meshes'])
              for device, nodes in scenes.items() for node_id, node in nodes.items()
              if node['meshes']]
    occurrences = Counter(source for _, _, sources in bodies for source in sources)
    reader = ColladaImporter(resources)
    meshes = {}
    for source in occurrences:
        filename, ident = source.rsplit('#', 1)
        path = resources.root / filename
        geometry = resources.document(path)[1][ident]
        mesh = reader.meshes.pop(reader.mesh(path, geometry))
        meshes[source] = (np.asarray(mesh['vertices']), np.asarray(mesh['faces'], dtype=np.int32))
        del mesh
    for source, target in _targets(meshes, occurrences).items():
        meshes[source] = _simplify(*meshes[source], target)
    return [_encode(device, body, sources, meshes, data) for device, body, sources in bodies]

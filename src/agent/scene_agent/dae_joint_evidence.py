"""Read geometry evidence for trial motion from a static COLLADA assembly.

Positions in the inventory are in the DAE scene frame (metres, Z up). Only
proposed joint axes and origins are converted into the parent link frame.
Neither circular outlines nor the CAD pose establish limits or calibration.
"""
from collections import Counter, defaultdict
from itertools import combinations, islice
import re

import numpy as np

from .collada_import import ColladaImporter
from .handoff_motion import load_devices


def _rings(vertices, faces):
    """Vote for common axes using circumcircles of consecutive mesh edges.

    Requiring many separate vertices rejects isolated triangles. This works
    for oblique axes and models with all transforms baked into the vertices.
    """
    points, remap = np.unique(vertices, axis=0, return_inverse=True)
    adjacent = defaultdict(set)
    for a, b, c in remap.reshape(-1)[faces]:
        adjacent[a].update((b, c))
        adjacent[b].update((c, a))
        adjacent[c].update((a, b))
    # Fan hubs can have thousands of neighbours; they are not arc vertices.
    triples = [(a, b, c) for b, near in adjacent.items() if 2 <= len(near) <= 12
               for a, c in combinations(sorted(near), 2)]
    if not triples:
        return []
    i, j, k = np.asarray(triples).T
    u, v = points[i] - points[j], points[k] - points[j]
    du, dv = np.linalg.norm(u, axis=1), np.linalg.norm(v, axis=1)
    dot = np.einsum('ij,ij->i', u, v)
    # Only smooth turns with comparable chord lengths can vote.
    use = ((np.minimum(du, dv) > .75 * np.maximum(du, dv)) &
           (dot < -.65 * du * dv) & (dot > -.999995 * du * dv))
    u, v, j = u[use], v[use], j[use]
    cross = np.cross(u, v)
    norm = np.linalg.norm(cross, axis=1)[:, None]
    offset = (du[use, None]**2 * np.cross(v, cross) +
              dv[use, None]**2 * np.cross(cross, u)) / (2 * norm**2)
    centers = points[j] + offset
    radii = np.linalg.norm(offset, axis=1)
    normal = cross / norm
    normal *= np.sign(normal[np.arange(len(j)), abs(normal).argmax(axis=1)])[:, None]
    # Group by the closest point on the infinite axis, not by ring depth.
    foot = centers - normal * (normal * centers).sum(axis=1)[:, None]
    votes = defaultdict(list)
    for n, key in enumerate(np.column_stack((normal.round(3), foot.round(4)))):
        votes[tuple(key)].append(n)
    candidates = []
    for ids in votes.values():
        count = len(set(j[ids]))
        if count < 8:
            continue
        direction = normal[ids].mean(axis=0)
        direction /= np.linalg.norm(direction)
        radius = float(np.median(radii[ids]))
        candidates.append((count * radius, direction, centers[ids].mean(axis=0), radius))
    candidates.sort(key=lambda row: -row[0])
    largest = max((r for _, _, _, r in candidates), default=0)
    # Small bolt holes should not outrank a shaft or a bearing seat.
    return [(axis, center, radius) for _, axis, center, radius in candidates[:4] if radius >= .15 * largest]


def _inventory(scene, reader, cache):
    """Assign external mesh instances to their *local* DAE attachment node."""
    file = scene['0']['source_file']
    occurrences = Counter(n['source_id'] for n in scene.values() if n['source_file'] == file)
    nodes, owner = {}, {None: None}
    for key, node in scene.items():
        parent = owner[node['parent']]
        ident = node['source_id']
        world = node['world']
        rot, pos = world[:3, :3], world[:3, 3]
        if node['source_file'] == file and ident and occurrences[ident] == 1:
            nodes[ident] = dict(id=ident, name=node['name'], parent=parent, position_m=pos.tolist(),
                                rotation=rot.tolist(), rings=[], has_geometry=False)
            parent = ident
        owner[key] = parent
        if not parent:
            continue
        target = nodes[parent]
        for uri in node['meshes']:
            if uri not in cache:
                filename, gid = uri.rsplit('#', 1)
                path = reader.resources.root / filename
                key = reader.mesh(path, reader.resources.document(path)[1][gid])
                # The compact array cache replaces the importer's Python lists.
                mesh = reader.meshes.pop(key)
                faces = np.asarray(mesh['faces'])
                vertices = np.asarray(mesh['vertices'])
                # Bound the optional arc search on large tessellations. Mesh
                # bounds and the original assembly tree are always retained.
                circles = _rings(vertices, faces) if len(faces) <= 16000 else []
                cache[uri] = vertices[np.unique(faces)], circles
            vertices, circles = cache[uri]
            xyz = vertices @ rot.T + pos
            target['has_geometry'] = True
            _extend(target, xyz.min(axis=0), xyz.max(axis=0))
            for axis, center, radius in circles:
                target['rings'].append(dict(axis=(rot @ axis).tolist(), center_m=(rot @ center + pos).tolist(),
                                            radius_m=radius))
    for item in reversed(nodes.values()):
        if 'bounds_m' in item:
            lo, hi = item['bounds_m']
            item['center_m'] = np.mean([lo, hi], axis=0).tolist()
            parent = nodes.get(item['parent'])
            if parent and not parent['has_geometry']:
                _extend(parent, lo, hi)
        item['rings'] = sorted(item['rings'], key=lambda r: -r['radius_m'])[:4]
    return nodes


def _extend(item, lo, hi):
    old_lo, old_hi = item.get('bounds_m', (lo, hi))
    item['bounds_m'] = [np.minimum(lo, old_lo).tolist(), np.maximum(hi, old_hi).tolist()]


def _coaxial(first, second):
    # Dense assemblies can test hundreds of thousands of ring pairs. Avoid
    # allocating a NumPy array per vector in this inner loop.
    x, y, z = first['axis']
    a, b, c = second['axis']
    if abs(x*a + y*b + z*c) < .99999:
        return False
    px, py, pz = first['center_m']
    qx, qy, qz = second['center_m']
    u, v, w = qx-px, qy-py, qz-pz
    distance_sq = (y*w - z*v)**2 + (z*u - x*w)**2 + (x*v - y*u)**2
    return distance_sq <= (.02 * min(first['radius_m'], second['radius_m']))**2


def _ring_contacts(parent, child):
    """Yield nearby, co-axial outlines. Gap is between boxes, not physical clearance."""
    if not parent['rings'] or not child['rings']:
        return
    lo, hi = np.asarray(parent['bounds_m'])
    a, b = np.asarray(child['bounds_m'])
    gap = float(np.linalg.norm(np.maximum(0, np.maximum(a - hi, lo - b))))
    for ring in parent['rings']:
        for other in child['rings']:
            radius = min(ring['radius_m'], other['radius_m'])
            if gap <= .3 * radius and _coaxial(ring, other):
                yield ring, other, gap


def _matching_ring(parent, child):
    """Keep deterministic local proposals independent of the Agent's pair budget."""
    return next((ring for ring, _, _ in _ring_contacts(parent, child)), None)


_MAX_NEIGHBOURS = 20000
_MAX_AXIS_PAIRS = 256


def _nearby(parts):
    """Sweep padded bounds in the direction of largest spread, not all N² pairs."""
    bounds = np.asarray([part['bounds_m'] for part in parts])
    dim = int(np.ptp(bounds.mean(axis=1), axis=0).argmax())
    pad = np.array([max(r['radius_m'] for r in p['rings']) for p in parts]) * .15
    lo = bounds[:, 0, dim] - pad
    hi = bounds[:, 1, dim] + pad
    order = np.argsort(lo, kind='stable')
    starts = lo[order]
    ends = np.searchsorted(starts, hi[order], side='right')
    for k, i in enumerate(order):
        for j in order[k+1:ends[k]]:
            yield (i, j) if i < j else (j, i)


def _contacts(parts, neighbours):
    for i, j in sorted(neighbours):
        for left, right, gap in _ring_contacts(parts[i], parts[j]):
            # Check both directions for nearly-parallel rings far apart.
            if _coaxial(right, left):
                yield i, j, left, right, gap


def _axis_pairs(nodes):
    """Unoriented geometric evidence, including bearings and fixed interfaces.

    Return both endpoints in document order. A line can support several pairs
    and a pair can share more than one line. No part name is used as evidence.
    """
    parts = [p for p in nodes.values() if p['has_geometry'] and p['rings']]
    if len(parts) < 2:
        return [], False
    neighbours = list(islice(_nearby(parts), _MAX_NEIGHBOURS + 1))
    truncated = len(neighbours) > _MAX_NEIGHBOURS
    if truncated:
        neighbours.pop()
    pairs, lines, seen = [], [], set()
    for i, j, left, right, gap in _contacts(parts, neighbours):
        a, b = parts[i], parts[j]
        axis = np.asarray(left['axis'], dtype=float)
        other = np.asarray(right['axis'])
        axis = axis + np.sign(axis @ other) * other
        axis /= np.linalg.norm(axis)
        axis *= np.sign(axis[np.argmax(abs(axis))])
        radius = min(left['radius_m'], right['radius_m'])
        origin = (np.asarray(left['center_m']) + right['center_m']) / 2
        # Prefer an authored reference on the line, preserving the fitted axis.
        for node in (b, a):
            offset = np.asarray(node['position_m']) - origin
            if np.linalg.norm(np.cross(offset, axis)) < 1e-6:
                origin += axis * (axis @ offset)
                break
        ring = dict(axis=axis.tolist(), center_m=origin.tolist(), radius_m=radius)
        index = next((k for k, ref in enumerate(lines) if _coaxial(ref, ring) and _coaxial(ring, ref)), None)
        if index is None:
            index = len(lines)
            lines.append(ring)
        if (i, j, index) in seen:
            continue
        if len(pairs) == _MAX_AXIS_PAIRS:
            truncated = True
            break
        seen.add((i, j, index))
        pairs.append(dict(id=f'A{len(pairs)+1}', line_id=f'L{index+1}', a=a['id'], b=b['id'],
                          origin_m=ring['center_m'], axis=ring['axis'], gap_m=gap, radius_m=radius,
                          nested=a['parent'] == b['id'] or b['parent'] == a['id']))
    return pairs, truncated


_BASE = re.compile(r'^(?:fixed[ _-]?)?(?:base(?:[ _-]?link)?|ground|link[ _-]?0|(?:固定|J0?1)?(?:基座|底座|机座))$', re.I)
_ARM = re.compile(r'^(?:(?:joint|axis|j|link|关节|轴)[ _-]*[1-9]\d*(?:$|[ _.\-]|基座)|'
                  r'(?:大臂|小臂|腕部|转台|转盘|回转立柱|turntable|upper[ _-]?arm|forearm|wrist)$)', re.I)
_NUMBER = r'(?:joint|axis|j|关节|轴)[ _-]*(\d{1,3})'
_CONNECTOR = re.compile(_NUMBER + r'[ _-]*' + _NUMBER +
                        r'[ _-]*(?:连[接结](?:件|轴|板)?|联接件?|联轴器|转接件|connector|coupling|coupler|adapter)', re.I)


def _matches(node, pattern):
    return any(pattern.match(name.strip()) for name in (node['name'], node['id']))


def _connector(node):
    for text in (node['name'], node['id']):
        match = _CONNECTOR.fullmatch(text.strip())
        if match:
            return tuple(map(int, match.groups()))
    return None


def _trial_chain(device, nodes, reserved):
    parts = [p for p in nodes.values() if p['has_geometry']]
    bases = [p for p in parts if _matches(p, _BASE)]
    links = [p for p in parts if p not in bases and _matches(p, _ARM) and not _connector(p)]
    if len(bases) != 1 or not links:
        return [], '未找到唯一的固定基座和可辨认的运动连杆。'
    current = bases[0]
    chain = [current]
    rows, axes = [], []
    while links:
        matches = [(p, _matching_ring(current, p)) for p in links
                   if p['parent'] in (current['parent'], current['id'])]
        matches = [(p, ring) for p, ring in matches if ring is not None]
        if len(matches) != 1:
            break
        child, ring = matches[0]
        rot = np.asarray(current['rotation'])
        axis = rot.T @ ring['axis']
        axis /= np.linalg.norm(axis)
        origin = rot.T @ (np.asarray(ring['center_m']) - current['position_m'])
        # Use the authored pivot if it actually lies on the fitted axis.
        pivot = rot.T @ (np.asarray(child['position_m']) - current['position_m'])
        if np.linalg.norm(np.cross(pivot - origin, axis)) < 1e-6:
            origin = pivot
        name = f'J{len(rows)+1}'
        while name in reserved:
            name = 'trial_' + name
        rows.append(dict(id=name, device=device, kind='revolute', unit='deg',
                         parent=current['id'], child=child['id'], followers=[],
                         origin_m=origin.tolist(), axis=axis.tolist(), limits=[-15., 15.], q_init=0., zero=0.,
                         evidence=f"{current['name']} 与 {child['name']} 的网格存在同轴圆弧。"))
        links.remove(child)
        chain.append(child)
        axes.append(ring)
        current = child
    if not rows:
        return [], '未能从共轴轮廓和装配邻接确定唯一的关节链。'
    extra, connectors = _followers(parts, chain, rows, axes)
    basis = '轴向、限位与初始读数仅供仿真。'
    if connectors:
        basis += '请确认' + '、'.join(connectors) + '的随动归属。'
    if links:
        basis += '其余连杆缺少唯一的几何配对，请补充关节资料。'
    if extra:
        basis += '末端缺少独立输出件的证据，暂不增加关节。'
    return rows, basis


def _connector_owner(pair, part, chain, axes):
    # A shaft spanning two links can sit almost entirely inside the fixed
    # bearing housing. Check its name and actual fitted axis before overlap.
    prev, nxt = pair
    if not (1 <= prev < nxt <= len(axes) and nxt == prev + 1):
        return None
    for link in (chain[prev-1], chain[prev]):
        ring = _matching_ring(link, part)
        if not ring or not _coaxial(ring, axes[prev-1]):
            return None
    return prev


def _followers(parts, chain, rows, axes):
    """Retain nested ownership. For flat parts only suggest co-axial overlaps."""
    by_id = {item['id']: i for i, item in enumerate(chain)}
    extra = False
    connectors = []
    for part in parts:
        if part['id'] in by_id:
            continue
        owner = by_id.get(part['parent'])
        if owner is None and part['parent'] == chain[0]['parent']:
            pair = _connector(part)
            if pair:
                owner = _connector_owner(pair, part, chain, axes)
                reason = '未能确定归属'
                if owner:
                    row = rows[owner-1]
                    row['followers'].append(part['id'])
                    row['evidence'] += '连接件与两侧同轴。'
                    reason = '暂随 ' + row['id']
                connectors.append(f"{part['name']}（{reason}）")
                continue
            scores = []
            lo, hi = np.asarray(part['bounds_m'])
            for i, link in enumerate(chain):
                ring = _matching_ring(link, part)
                if ring is None:
                    continue
                a, b = np.asarray(link['bounds_m'])
                coverage = np.prod(np.maximum(0, np.minimum(hi, b) - np.maximum(lo, a)))
                scores.append((coverage, i, ring))
            if scores:
                scores.sort(key=lambda item: -item[0])
                if len(scores) > 1 and scores[0][0] == scores[1][0]:
                    continue
                _, owner, ring = scores[0]
                if owner == len(chain)-1 and not _coaxial(ring, axes[-1]):
                    extra = True
        if owner:
            rows[owner-1]['followers'].append(part['id'])
    return extra, connectors


def collect_evidence(source, root):
    """Return JSON-ready evidence for static devices, never replace supplied joints."""
    defined = {row['device'] for row in source.get('joints', [])}
    resources, scenes = load_devices(root, [d for d in source['devices'] if d['id'] not in defined])
    reader = ColladaImporter(resources)
    result, cache = [], {}
    for device, scene in scenes.items():
        if any(node.get('joint') for node in scene.values()):
            continue
        nodes = _inventory(scene, reader, cache)
        reserved = resources.document(resources.root / scene['0']['source_file'])[1]
        rows, basis = _trial_chain(device, nodes, reserved)
        pairs, truncated = _axis_pairs(nodes)
        result.append(dict(device=device, nodes=list(nodes.values()), proposals=rows, basis=basis,
                           axis_pairs=pairs, axis_pairs_truncated=truncated))
    resources.verify()
    return result

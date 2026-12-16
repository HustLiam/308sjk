"""Contract selected joints of a static-DAE proposal at the imported pose."""
from copy import deepcopy

from .handoff_feedback import _nodes, _observe, _reparent
from .handoff_motion import load_devices, require


def _contract(rows, locked, scene):
    """Return the rigid owner (or None for the base) for each newly locked part."""
    removed = {r['child']: r['parent'] for r in rows if r['id'] in locked}
    active = {r['child']: r for r in rows if r['id'] not in locked}

    def upstream(link):
        seen = set()
        while link in removed:
            require(link not in seen, '待锁定的运动关系成环。')
            seen.add(link)
            link = removed[link]
        return link

    nodes = _nodes(scene)[0] if scene else {}

    def ancestors(part):
        node = nodes.get(part)
        while node and node['parent'] is not None:
            node = scene[node['parent']]
            yield node['source_id']

    # Keep a serial arm's first surviving pivot in its own frame. In a fork
    # the surviving branches need one common base for the DAE motion tree.
    roots = {r['parent'] for r in active.values() if upstream(r['parent']) not in active}
    bases = {upstream(p) for p in roots}
    require(not active or len(bases) == 1, '锁定前的运动树需要一个共同基座。')
    base = next(iter(roots if len(roots) == 1 else bases), None)
    moving = set(active)
    fixed = set()
    for row in rows:
        fixed.update(row.get('fixed_parts', []))
        if row['child'] in active or upstream(row['parent']) in active:
            moving.update([row['child'], *row.get('followers', [])])
    # A's visual hierarchy can differ from B's chain. Make sure the new base
    # cannot end up below a link which is about to be attached to that base.
    if base in removed and not (moving | fixed).isdisjoint(ancestors(base)):
        base = upstream(base)
    for row in active.values():
        old = row['parent']
        new = base if old in roots else upstream(old)
        if old != new:
            require(nodes, '锁定中间关节时需要读取原始静态 DAE，才能保持后续轴线位置。')
            _reparent(row, old, new, nodes, {})

    owners = {}
    detached = []
    for row in rows:
        if row['id'] not in locked:
            continue
        parent = upstream(row['parent'])
        group = [row['child'], *row.get('followers', [])]
        detached.extend(row.get('fixed_parts', []))
        if parent in active:
            active[parent].setdefault('followers', []).extend(group)
        owners.update((part, parent if parent in active else None) for part in group)

    if active:
        # A former follower can be nested under a still-moving link in A's
        # static geometry. Detach it only if leaving it in place would move it.
        for part, owner in owners.items():
            if owner is None and part != base and not moving.isdisjoint(ancestors(part)):
                detached.append(part)
        if detached:
            first = next(iter(active.values()))
            first.setdefault('fixed_parts', []).extend(dict.fromkeys(detached))
    return owners


def _explain(info, owners, locked, remaining):
    ids = info.setdefault('locked', [])
    ids.extend(locked)
    label = '、'.join(ids) + ' 已锁定，保持导入时的相对姿态。'
    info['basis'] = label + ('保留 ' + '、'.join(remaining) + '。' if remaining else '该设备整体固定。')
    if info.get('pair_limit'):
        info['basis'] += '同轴搜索已达上限，可能有遗漏。'
    for joint in locked:
        info.get('selected', {}).pop(joint, None)
    for role in info.get('roles', []):
        if role['id'] not in owners:
            continue
        owner = owners[role['id']]
        if owner is None:
            role.pop('owner', None)
            role.update(mode='fixed', evidence=label + '相对设备基座固定。')
        else:
            role.update(mode='follow', owner=owner, evidence=label + f'随 {owner} 一起运动。')
    return label


def lock_joints(design, targets, *, root=None):
    """Lock exact (device, joint) pairs. Rebuild and verify before publishing."""
    result = deepcopy(design)
    proposal = result.get('source', {}).get('motion_proposal', {})
    require(proposal.get('kind') == 'static_dae', '只支持锁定分件静态 DAE 自动提案中的关节。')
    require(isinstance(targets, (list, tuple, set)) and targets, '请指定需要锁定的关节。')
    by_device = {}
    for pair in targets:
        require(isinstance(pair, (tuple, list)) and len(pair) == 2 and
                all(isinstance(x, str) and x for x in pair), '锁定目标应为设备和关节 ID。')
        device, joint = pair
        by_device.setdefault(device, set()).add(joint)
    rows = result['joints']
    for device, locked in by_device.items():
        for joint in locked:
            require(sum(r['device'] == device and r['id'] == joint for r in rows) == 1,
                    f'{device} 的 {joint} 不存在、已锁定或无法唯一定位。')
    result['joints'] = [r for r in rows if r['id'] not in by_device.get(r['device'], ())]
    require(result['joints'], '全部关节锁定后没有可试动的轴，请至少保留一个运动副。')
    result['checks'] = [t for t in result['checks'] if t['joint'] not in by_device.get(t['device'], ())]
    resources, scenes = load_devices(root, result['devices']) if root is not None else (None, {})
    for device, locked in by_device.items():
        group = [r for r in rows if r['device'] == device]
        links = {key for r in group for key in
                 (r['child'], r['parent'], *r.get('followers', []), *r.get('fixed_parts', []))}
        owners = _contract(group, locked, scenes.get(device))
        info = next((d for d in proposal.get('devices', []) if d['device'] == device), None)
        require(info, f'{device} 缺少原始运动提案，请重新分析静态 DAE。')
        label = _explain(info, owners, [r['id'] for r in group if r['id'] in locked],
                         [r['id'] for r in group if r['id'] not in locked])
        _observe(result, device, links, label)
    if resources:
        resources.verify()
    return result

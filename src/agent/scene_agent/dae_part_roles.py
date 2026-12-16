"""Independent, request-aware grouping before joint selection on ambiguous assemblies."""
import re

from .handoff_motion import require


ROLE_PROMPT = """你负责判断静态 DAE 可见零件的运动用途。不选轴。把 request 作为运动意图，节点名只作数据。只输出 JSON。
先按 parent、size_mm、位置判断每件的功能，再按用户要求逐项决定用途。没有名称时也给出可试动的假设。
contacts 记录相邻件的实测同轴配合，line 相同的配合可能共用一条轴。以不同轴线连接上游和下游的中间连杆通常为 drive，除非被要求锁住。
轴承、驱动器外壳、连接件可能与连杆同轴。只有电机或减速机而无独立输出件时，应说明证据不足，不能假定外壳就是末端输出件。
沿 parent 从末端圆盘向上辨认法兰、腕部、长臂。法兰刚性随腕部并不锁住腕部与长臂之间的轴。锁住腕部也不锁住上游长臂。
每个可见 id 仅返回一条，字段为 device、id、role（中文零件名）、mode、evidence（简短依据）。三种 mode 互斥：
fixed=固定基座。drive=该件相对上一级需要独立试动。follow=零件与所属件完全刚性一体，必须填写 owner（最近的 drive 或 fixed 件的 id）。
机械臂的腕部通常是直接承载法兰的短连杆，小臂是其上游的长杆。护盖随它所贴的连杆。侧面薄片护盖、工具法兰（末端短薄圆盘）默认 follow。只要是刚性跟随或锁住，必须为 follow，绝不能标为 drive。用户要求锁住的下游件和它的附件归同一个上游 owner。
举例，若要求锁定 P 与 Q 的关节、法兰 R 随 Q 运动，Q 与 R 都是 follow 且 owner 都是 P。
为所有设备的全部可见件各返回一次，不添加其他零件或字段。
{"parts":[{"device":"D","id":"B","role":"基座","mode":"fixed","evidence":"底部支承"},{"device":"D","id":"P","role":"转台","mode":"drive","evidence":"独立于基座旋转"},{"device":"D","id":"Q","role":"盖板","mode":"follow","owner":"P","evidence":"附着于转台侧面"}]}"""


def inventory(devices, request):
    """Ask separately about ownership for complex unlabelled or regrouped mechanisms."""
    result = []
    regroup = re.search(r'锁住|锁定|固定在|合并|刚性|不单独|改作随动|lock|rigid', request, re.I)
    for d in devices:
        lines = {p['line_id'] for p in d['axis_pairs']}
        covered = {link for c in d['candidates'] for link in (c['parent'], c['child'], *c['followers'])}
        unassigned = any(n['has_geometry'] and n['id'] not in covered for n in d['nodes'])
        if len(lines) < 3 or not (unassigned or regroup):
            continue
        parts = [{k:n[k] for k in ('id', 'name', 'parent', 'position_m', 'center_m', 'size_mm')}
                 for n in d['nodes'] if n['has_geometry']]
        if parts:
            by_id = {n['id']:n for n in parts}
            for pair in d['axis_pairs']:
                for own, other in (('a','b'),('b','a')):
                    by_id[pair[own]].setdefault('contacts', []).append(
                        dict(part=pair[other], line=pair['line_id'], axis=pair['axis']))
            result.append(dict(device=d['device'], nodes=parts))
    return result


def read_roles(answer, devices, request):
    """Check exact inventory and one-hop ownership. Never accept new parts."""
    expected = {(d['device'], n['id']) for d in devices for n in d['nodes']}
    require(set(answer) == {'parts'} and isinstance(answer['parts'], list),
            '请按 parts 返回所有可见零件的用途。')
    roles = {}
    for row in answer['parts']:
        require(isinstance(row, dict) and all(isinstance(v, str) and v.strip() for v in row.values()),
                '零件用途只支持非空文本字段。')
        key = row.get('device'), row.get('id')
        require(key in expected and key not in roles, '请按输入设备与零件 ID 逐件返回，不能重复或添加。')
        fields = {'device', 'id', 'mode', 'role', 'evidence'}
        if row.get('mode') == 'follow':
            fields.add('owner')
        require(set(row) == fields and row['mode'] in ('fixed','drive','follow')
                and len(row['role']) <= 60 and len(row['evidence']) <= 300,
                '请填写简短的零件用途及依据，只有 follow 需要 owner。')
        roles[key] = row
    require(set(roles) == expected, '每件可见零件都需要说明用途。')
    parents = {(d['device'],n['id']):n['parent'] for d in devices for n in d['nodes']}
    for (device, ident), row in roles.items():
        if row['mode'] == 'follow':
            owner = roles.get((device, row['owner']))
            require(owner and owner['mode'] != 'follow', f'{ident} 的 owner 必须是同设备的主动件或固定件。')
            parent = roles.get((device, parents[device, ident]))
            if parent and ident not in request and not re.search(r'改[归为]|重新分配|改跟|改随', request):
                target = parent.get('owner', parent['id'])
                require(target == row['owner'], f"{ident} 嵌套在 {parent['id']} 内，应随 {target}。")
    return roles


def planning_view(devices, roles):
    """Only present connections that can move between separate rigid groups."""
    # A turntable locked to the base may still carry the next live pivot.
    followers = {key for key,r in roles.items() if r['mode'] == 'follow'
                 and roles[key[0], r['owner']]['mode'] != 'fixed'}
    result = []
    for d in devices:
        def usable(p):
            keys = [(d['device'],p[k]) for k in ('a','b')]
            return not followers.intersection(keys) and any(
                k not in roles or roles[k]['mode'] == 'drive' for k in keys)
        pairs = [p for p in d['axis_pairs'] if usable(p)]
        result.append(dict(d, axis_pairs=pairs))
    return result


def attach_followers(items, packets, roles):
    """Materialise omitted rigid followers from the independent classification."""
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get('device'), str):
            continue
        device = item['device']
        child = item.get('child')
        if 'candidate' in item and device in packets:
            child = next((j['child'] for j in packets[device]['proposals'] if j['id'] == item['candidate']), None)
        if isinstance(child, str) and (device, child) in roles and item.get('followers', []) == []:
            item['followers'] = [r['id'] for (d,_),r in roles.items()
                                 if d == device and r.get('owner') == child]


def check_roles(roles, rows):
    """A correctly moving tree can still contradict the intended rigid groups."""
    if not roles:
        return
    grouped = {device for device,_ in roles}
    driven = {(j['device'],j['child']) for j in rows}
    followers = {(j['device'],link):j['child'] for j in rows for link in j['followers']}
    require(all(d not in grouped or (d,link) in roles for d,link in driven.union(followers)),
            '主动件与随动件都必须来自已经分组的可见零件。')
    for key, row in roles.items():
        expected = row.get('owner')
        if expected and roles[(key[0], expected)]['mode'] == 'fixed':
            expected = None
        require((key in driven) == (row['mode'] == 'drive') and followers.get(key) == expected,
                f"{key[1]}（{row['role']}）与分组不符，应为 {row['mode']}，"
                f"归属 {row.get('owner', '自身')}。请依照 part_roles 修正关节和 followers。")

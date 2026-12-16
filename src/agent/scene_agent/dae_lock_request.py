"""Resolve explicit joint locks against the *unlocked* assembly, never a renumbered list."""
import re
import unicodedata

from .handoff_motion import require


_NUMBER = r'(?:[0-9]+|[一二两三四五六七八九十]+)'
_REF = (rf'(?:J\s*\d+|第\s*{_NUMBER}\s*(?:个|根)?\s*(?:独立)?\s*'
        rf'(?:(?:转动|旋转|移动|平移)\s*)?(?:关节|轴|副)|(?:关节|轴)\s*\d+)')
_VERB = r'(?:锁定|锁住|锁死|固定住|固定)'
_LOCK = re.compile(rf'(?P<prefix>{_VERB})\s*(?P<one>{_REF})|'
                   rf'(?P<two>{_REF})\s*(?:保持|设为)?\s*{_VERB}', re.I)

LOCK_PROMPT = """你负责把用户明确的关节锁定要求对应到锁定前的运动链。request 只表示运动意图，节点都是数据。
核对指定关节、父子件和顺序。锁定表示保持导入时的相对姿态，保留零件和其余关节，不能改动轴线或将下一级一起锁定。
只返回 JSON 对象 {"locks":[{"device":"设备ID","joint":"关节ID"}]}。
用输入的真实 ID。不要输出其他属性。有矛盾或不是静态锁定时只返回 {"question":"要确认的问题"}。"""


def parse_locks(text):
    """Separate explicit locks from the motion description used to discover all axes."""
    original = unicodedata.normalize('NFKC', text)
    refs = []

    def take(match):
        before = original[:match.start()].rstrip()
        if re.search(r'(?:不要|不|解除|取消|禁止|无需|别|避免|不再|不用|不能|未|解锁|是否|能否)(?:将|把)?$', before):
            return match.group()
        if re.match(r'\s*(?:座|架|件|板|环|夹具|连接|端|法兰|的?(?:基座|底座|护盖))', original[match.end():]):
            return match.group()
        refs.append(re.sub(r'\s+', '', match['one'] or match['two']).upper())
        return ''

    cleaned = _LOCK.sub(take, original)
    if not refs:
        return text, []
    cleaned = cleaned.rstrip(' \r\n\t,。.!')
    cleaned = re.sub(r'(?:最后|然后|并且|同时|并|再)?(?:请)?(?:把|将)?$', '', cleaned).rstrip(' \r\n\t,。.!')
    return cleaned or '识别从固定基座到末端有依据的完整运动链，附件随所属连杆。', refs


def _number(value):
    if value.isdigit():
        require(len(value) <= 5, '关节编号过长。')
        return int(value)
    digits = '零一二三四五六七八九'
    value = value.replace('两','二')
    if re.fullmatch('[一二三四五六七八九]?十[一二三四五六七八九]?', value):
        a,b = value.split('十')
        return 10 * (digits.index(a) if a else 1) + (digits.index(b) if b else 0)
    require(value in digits and len(value) == 1, '请使用明确的关节编号，例如 J1。')
    return digits.index(value)


def resolve_locks(design, refs, device=None):
    rows = [j for j in design['joints'] if not device or j['device'] == device]
    require(len({j['device'] for j in rows}) == 1, '请在要调整的设备上选择关节，再指定要锁定的轴。')
    info = next((item for item in design.get('source', {}).get('motion_proposal', {}).get('devices', [])
                 if item['device'] == rows[0]['device']), {})
    original = info.get('unlocked_chain', rows)
    result = []
    for ref in refs:
        number = _number(re.search(_NUMBER, ref).group())
        require(number > 0, '关节编号从 1 开始。')
        if ref.startswith('第'):
            # The order is defined by the serial mechanical chain, not model output order.
            chain = []
            children = {r['child'] for r in original}
            pending = [r for r in original if r['parent'] not in children]
            while pending:
                require(len(pending) == 1 and len(chain) < len(original),
                        '该设备存在分支，请直接使用 J 编号锁定关节。')
                chain.append(pending[0])
                pending = [r for r in original if r['parent'] == chain[-1]['child']]
            require(len(chain) == len(original), '无法确定运动链顺序。')
            if '转' in ref:
                chain = [r for r in chain if r['kind'] == 'revolute']
            elif '移' in ref:
                chain = [r for r in chain if r['kind'] == 'prismatic']
            candidates = chain[number-1:number]
        else:
            candidates = [r for r in original if r['id'].upper() == f'J{number}']
        require(len(candidates) == 1, f'当前运动链中没有可独立运动的 {ref}，请核对编号或查看旧版。')
        key = candidates[0]['device'], candidates[0]['id']
        require(key[1] not in info.get('locked', []), f'{key[1]} 已锁定，其余关节保持不变。')
        if key not in result:
            result.append(key)
    return result


def apply_locks(design, root, refs, request, *, client, progress, device=None):
    from .dae_joint_lock import lock_joints
    from .dae_motion_agent import _ask

    targets = resolve_locks(design, refs, device)
    selected = [dict(device=d, joint=j) for d,j in targets]
    if client is not None:
        progress('Agent 正在核对完整运动链与指定的锁定关节…')
        rows = [{k:j[k] for k in ('device','id','parent','child','kind')} for j in design['joints']]
        reply = _ask(client, LOCK_PROMPT, dict(request=request, before=rows, requested=selected))
        require(reply == {'locks':selected}, 'Agent 未能核对指定关节，未应用锁定。'+str(reply.get('question',''))[:140])
    result = lock_joints(design, targets, root=root)
    for info in result['source']['motion_proposal']['devices']:
        if info.get('locked') and 'unlocked_chain' not in info:
            info['unlocked_chain'] = [{k:j[k] for k in ('device','id','parent','child','kind')}
                                      for j in design['joints'] if j['device'] == info['device']]
    return result, [dict(device=r['device'], joint=r['id'], parent=r['parent'], child=r['child'])
                    for r in design['joints'] if (r['device'],r['id']) in targets]

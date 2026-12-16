"""Human corrections regenerate a kinematic proposal without rewriting A's input."""
from copy import deepcopy
import json

import pytest

from src.agent.scene_agent.assembly_handoff import build_handoff
from src.agent.scene_agent.common import SceneError
from src.agent.scene_agent.handoff_feedback import propose_missing, revise_source
from src.agent.scene_agent.handoff_input import stage_input
from src.agent.scene_agent.handoff_motion import joints_of, load_devices
from src.agent.scene_agent.handoff_preview import build_motion_preview
from src.agent.scene_agent.handoff_review import prepare_review
from test_assembly_handoff import inputs


@pytest.fixture
def demo(tmp_path):
    return stage_input(tmp_path / 'demo', example='static')


def _preview(source, root):
    return build_motion_preview(prepare_review(source, root), source, root)['variants'][0]


@pytest.mark.parametrize('text', [
    '我想要在轴6后增加一个夹爪，轴6旋转带动夹爪旋转',
    '第六轴末端装一个夹爪', 'Ｊ６添加夹爪', '给末端安装机械手爪',
    '在轴６加装夹爪，不需要开合', 'Attach a gripper to the sixth axis.',
    '在第五轴上加夹爪', 'Mount a gripper on the fifth joint',
    '轴6旋转带动夹爪旋转', 'J1 带动夹爪，演示 5 度', '夹爪也应该动',
])
def test_no_missing_geometry_is_created_or_guessed_by_b(demo, text):
    source, root = demo
    source['source'] = {'kind': 'step_motion', 'tip': {'axis': [0, 0, 1]}}
    original = deepcopy(source)
    inputs = {p: p.read_bytes() for p in root.rglob('*.dae')}
    with pytest.raises(SceneError, match='A 侧.*独立夹爪节点.*B 侧'):
        revise_source(source, root, text, client=object())
    assert source == original
    assert {p: p.read_bytes() for p in root.rglob('*.dae')} == inputs


def test_wrist_alias_takes_precedence_over_selected_joint(demo):
    source, root = demo
    model, _ = revise_source(source, root, '新增 J6，转盘固定，工件绕 Z 轴旋转 20 度')
    selected = dict(device=model['joints'][0]['device'], joint='J1')
    for name in ('轴６', '第六轴', '第 6 根轴', 'J６', 'axis 6'):
        proposed, _ = revise_source(model, root, f'{name}反向演示5度', **selected)
        assert proposed['checks'][0] == model['checks'][0]
        assert proposed['checks'][1]['delta'] == -5
    with pytest.raises(SceneError, match='选中一根轴'):
        revise_source(model, root, 'p006 X6_60 part_J6 J6_cover 演示5度')


@pytest.mark.parametrize('text', [
    '轴6旋转带动夹爪旋转', '将已有夹爪装到第六轴', '不要增加夹爪，原夹爪跟随第六轴',
    '夹爪跟随第六轴，不需要开合', 'gripper跟随第六轴',
])
def test_existing_gripper_is_reassigned_without_creating_another(demo, text):
    source, root = demo
    dae = root / 'dae_lib/turntable.dae'
    dae.write_text(dae.read_text(encoding='utf8').replace('指针', '夹爪'), encoding='utf8')
    original = dae.read_bytes()
    model, _ = revise_source(source, root, '新增 J6，转盘固定，工件绕 Z 轴旋转 20 度')
    proposed, _ = revise_source(model, root, text)
    assert [j['followers'] for j in proposed['joints']] == [[], ['pointer']]
    assert _preview(proposed, root)['passed']
    with pytest.raises(SceneError, match='新增夹爪.*A 侧'):
        revise_source(model, root, '新增一个夹爪并跟随第六轴', client=object())
    with pytest.raises(SceneError, match='夹指节点'):
        revise_source(model, root, '第六轴夹爪开合', client=object())
    assert dae.read_bytes() == original


def test_static_turntable_rebuilds_and_reimports(demo, tmp_path):
    _, folder = demo
    path = folder / 'dae_lib/turntable.dae'
    original = path.read_bytes()
    source, root = stage_input(tmp_path / 'user', path=str(path))
    assert not source['joints'] and not joints_of(load_devices(root, source['devices'])[1])
    first, summary = propose_missing(source, root)
    assert '仿真假设' in summary and not source['joints']
    assert first['joints'][0]['origin_m'] == pytest.approx([0, 0, .12])
    modified, summary = revise_source(first, root, '指针和工件也要跟着转盘转')
    assert first['joints'][0]['followers'] == []
    assert modified['joints'][0]['followers'] == ['pointer', 'workpiece']
    assert '工件' in summary and '随动' in summary
    original_preview = _preview(first, root)
    preview = _preview(modified, root)
    assert preview['passed'] and original_preview['passed']
    assert len(preview['axes'][0]['moving']) == len(original_preview['axes'][0]['moving']) + 2
    sheet = prepare_review(modified, root)
    for proposal in sheet['candidates']:
        proposal['choice'] = 1
    output = tmp_path / 'build'
    assert build_handoff(modified, root, output, sheet)['passed']
    motion = next((output / 'dae_lib').glob('*.motion_*.dae'))
    bound, bound_root = stage_input(tmp_path / 'bound', path=str(motion))
    revised, message = revise_source(bound, bound_root, 'J1 改为演示 -5 度')
    assert '绑定保持不变' in message and not revised['joints']
    assert _preview(revised, bound_root)['axes'][0]['delta'] == -5
    with pytest.raises(SceneError, match='静态 DAE'):
        revise_source(bound, bound_root, '工件不跟随转盘')
    assert path.read_bytes() == original == (root / 'dae_lib/turntable.dae').read_bytes()


def test_create_drive_from_explicit_request(demo):
    source, folder = demo
    source.update(joints=[], checks=[])
    design, summary = revise_source(source, folder, '底座固定，转盘绕 Z 轴旋转 15 度，工件跟随转盘')
    row, = design['joints']
    assert row['child'] == 'turntable' and row['parent'] == 'base'
    assert row['followers'] == ['workpiece']
    assert row['zero'] == row['q_init'] == 0
    assert '仿真' in summary and '未经现场标定' in summary
    assert _preview(design, folder)['passed']


def test_slide_names_and_separate_acceptance_evidence(inputs):
    source, root, _ = inputs
    for joint in source['joints']:
        joint.pop('alternatives', None)
    before = deepcopy(source)
    bad, _ = revise_source(source, root, '盖板留在底座', device='A')
    assert before == source and bad['checks'] == source['checks']
    assert not _preview(bad, root)['passed']
    good, _ = revise_source(bad, root, '导轨反向，盖板跟随滑台，演示 8 厘米', device='A')
    assert good['joints'][0]['axis'] == [-1, 0, 0]
    assert good['checks'][0]['delta'] == 80
    assert good['joints'][1] == source['joints'][1]
    assert _preview(good, root)['passed']


def test_local_aliases_refer_to_actual_source_nodes(inputs):
    source, root, _ = inputs
    source.update(devices=source['devices'][:1], joints=[], checks=[], ports=[], pairs=[])
    file = root / 'dae_lib/slide.dae'
    text = file.read_text(encoding='utf8')
    for key, name in [('table', 'Schlitten'), ('cover', 'Kabel'), ('base', 'Base')]:
        text = text.replace(f'id="{key}"', f'id="rail_{key}" name="{name}"')
    file.write_text(text, encoding='utf8')
    generated, _ = propose_missing(source, root)
    assert generated['joints'][0]['child'] == 'rail_table'
    changed, _ = revise_source(source, root, '底座固定，滑台沿 X 轴平移 100 毫米，电缆跟随滑台')
    assert changed['joints'][0]['followers'] == ['rail_cover']
    assert _preview(changed, root)['passed']


def test_demo_edits_update_only_simulation_assumptions(demo):
    source, root = demo
    changed, _ = revise_source(source, root, '指针不跟随转盘，工件跟随转盘')
    assert changed['joints'][0]['followers'] == ['workpiece']
    assert _preview(changed, root)['passed']
    again, _ = revise_source(changed, root, '工件固定在底座，转盘改为反向旋转 30 度')
    assert again['joints'][0]['followers'] == []
    assert again['joints'][0]['axis'] == [0, 0, -1]
    assert _preview(again, root)['axes'][0]['delta'] == 30
    tweaked, _ = revise_source(again, root, '轴心改为 (0, 12, 20) 毫米，限位改为 -45 到 50 度，初值 15 度')
    row, = tweaked['joints']
    assert row['origin_m'] == [0., .012, .02]
    assert row['q_init'] == 15 and row['limits'] == [-45, 50]
    assert _preview(tweaked, root)['passed']


def test_move_follower_to_new_joint_preserves_ancestor_motion(demo):
    source, root = demo
    design, _ = revise_source(source, root, '新增 J2，转盘固定，工件绕 Z 轴旋转 20 度')
    assert _preview(design, root)['passed']
    design, _ = revise_source(design, root, 'J2 带动指针')
    assert [row['followers'] for row in design['joints']] == [[], ['pointer']]
    for test in design['checks']:
        assert 'pointer' in {ref['link'] for ref in test['follows_links']}
    assert _preview(design, root)['passed']
    design, _ = revise_source(design, root, 'J1 带动指针')
    assert [row['followers'] for row in design['joints']] == [['pointer'], []]
    assert 'pointer' in {ref['link'] for ref in design['checks'][1]['stationary_links']}
    assert _preview(design, root)['passed']


def test_replacing_an_active_link_preserves_downstream_world_axis(demo):
    source, root = demo
    design, _ = revise_source(source, root, '新增 J2，转盘固定，工件绕 X 轴旋转 20 度')
    before = _preview(design, root)['axes'][1]
    updated, summary = revise_source(design, root, 'J1 主动件改为指针')
    assert updated['joints'][0]['child'] == updated['joints'][1]['parent'] == 'pointer'
    assert updated['joints'][0]['followers'] == ['turntable'] and 'J2' in summary
    test = _preview(updated, root)
    assert test['passed']
    assert test['axes'][1]['anchor'] == pytest.approx(before['anchor'])
    assert test['axes'][1]['axis'] == pytest.approx(before['axis'])


@pytest.mark.parametrize('request_text', [
    'J4 演示 30 度', '转盘旋转 500 度', '轴心改为 (0, 1, 2)', '演示 10 毫米',
    '工件固定，工件随动', '转盘固定在底座', '改成更好', 'J1、J2 一起反向',
    '演示 0 度', '主动件改为底座', '限位改为 80 到 10 度'
])
def test_invalid_edits_do_not_change_source(demo, request_text):
    source, root = demo
    before = deepcopy(source)
    with pytest.raises(SceneError):
        revise_source(source, root, request_text)
    assert before == source


class _Client:
    def __init__(self, result):
        self.result = result

    def chat_completions(self, request):
        assert 'nodes' in json.loads(request['messages'][1]['content'])
        return {'choices': [{'message': {'content': json.dumps(self.result)}}]}


def test_model_may_suggest_known_nodes_but_cannot_change_checks(demo):
    source, root = demo
    edited, _ = revise_source(source, root, '也要一起走', client=_Client({'follow': ['workpiece']}))
    assert edited['joints'][0]['followers'] == ['pointer', 'workpiece']
    verbose = _Client(dict(parent='base', child='turntable', follow=['turntable', 'workpiece'], fix=[]))
    edited, _ = revise_source(source, root, '桌上的小块也要一起走', client=verbose)
    assert edited['joints'][0]['followers'] == ['pointer', 'workpiece']
    for result in ({'checks': []}, {'follow': ['out_of_scope']}, {'follow': 'workpiece'}):
        with pytest.raises(SceneError):
            revise_source(source, root, '也要一起走', client=_Client(result))


def test_unknown_static_input_requires_clarification_or_constrained_proposal(demo):
    source, root = demo
    source.update(joints=[], checks=[])
    path = root / 'dae_lib/turntable.dae'
    text = path.read_text(encoding='utf-8').replace('turntable', 'item').replace('转盘', '元素')
    path.write_text(text, encoding='utf-8')
    with pytest.raises(SceneError, match='关节资料'):
        propose_missing(source, root)
    proposal = dict(parent='base', child='item', kind='revolute', axis='Z')
    design, _ = propose_missing(source, root, client=_Client(proposal))
    assert _preview(design, root)['passed']
    with pytest.raises(SceneError, match='已有节点'):
        propose_missing(source, root, client=_Client(dict(proposal, child='unknown')))


def test_explicit_agent_dispatch_is_limited_to_node_relations(demo):
    source, root = demo
    prior = deepcopy(source)

    class Agent(_Client):
        def chat_completions(self, request):
            data = json.loads(request['messages'][1]['content'])
            assert data['current']['id'] == 'J1'
            assert all(len(n['position_m']) == 3 for n in data['nodes'])
            return super().chat_completions(request)

    # Without the explicit request the unambiguous command stays local.
    _, local = revise_source(source, root, '工件跟着转盘转', client=object())
    assert 'Agent' not in local
    edited, summary = revise_source(source, root, '工件跟着转盘转，演示 7 度',
                                    force_agent=True, client=Agent({'follow': ['workpiece']}))
    assert 'Agent' in summary and '待确认' in summary
    assert edited['checks'][0]['delta'] == 7 and 'workpiece' in edited['joints'][0]['followers']
    assert _preview(edited, root)['passed']
    _, local = revise_source(source, root, '演示 7 度', force_agent=True, client=object())
    assert '本地' in local
    with pytest.raises(SceneError, match='尚未配置模型'):
        revise_source(source, root, '工件跟随转盘', force_agent=True)
    for result in ({'follow': ['unknown']}, {'delta': 70}, {'question': '是哪根轴？'}, {}):
        with pytest.raises(SceneError):
            revise_source(source, root, '工件跟随转盘', force_agent=True, client=_Client(result))
    assert source == prior


def test_unnamed_static_parts_offer_a_small_trial_only_on_request(demo):
    source, root = demo
    source.update(joints=[], checks=[])
    path = root / 'dae_lib/turntable.dae'
    text = path.read_text(encoding='utf-8')
    for key, name, code in [('base', '底座', 'P01'), ('turntable', '转盘', 'P02')]:
        text = text.replace(f'id="{key}" name="{name}"', f'id="{code}" name="{code}"')
    path.write_text(text, encoding='utf-8')
    original = path.read_bytes()
    result, summary = propose_missing(source, root, allow_trial=True)
    assert '本地试转' in summary and '待确认' in summary
    row, = result['joints']
    assert (row['parent'], row['child']) == ('P01', 'P02')
    assert row['limits'] == [-5., 5.] and row['axis'] == [0, 0, 1]
    assert row['origin_m'] == pytest.approx([.003, 0, .1445])
    assert result['checks'][0]['delta'] == 5 and _preview(result, root)['passed']
    assert result == propose_missing(source, root, allow_trial=True)[0]
    unsure = _Client({'question': '哪件是底座？'})
    proposed, reason = propose_missing(source, root, client=unsure, allow_trial=True)
    assert 'Agent 证据不足' in reason and '哪件是底座' in reason and '本地试转' in reason
    assert proposed['checks'][0]['delta'] == 5 and _preview(proposed, root)['passed']
    with pytest.raises(SceneError, match='哪件是底座'):
        propose_missing(source, root, client=unsure)
    with pytest.raises(SceneError, match='方案字段无效'):
        propose_missing(source, root, client=_Client({'question':'请确认', 'extra':True}), allow_trial=True)
    with pytest.raises(SceneError, match='已有节点'):
        propose_missing(source, root, client=_Client(dict(parent='P01', child='missing', kind='revolute', axis='Z')),
                        allow_trial=True)
    assert path.read_bytes() == original and source['joints'] == []


def test_no_simulation_hypothesis_from_empty_or_single_mesh(demo):
    import xml.etree.ElementTree as ET

    source, root = demo
    source.update(joints=[], checks=[])
    path = root / 'dae_lib/turntable.dae'
    doc = ET.parse(path)
    group = doc.find(".//{*}node[@id='root']")
    for node in group.findall('{*}node'):
        if node.get('id') != 'base':
            group.remove(node)
    for child in (None, group.find('{*}node')):
        if child is not None:
            group.remove(child)
        doc.write(path, encoding='utf-8')
        with pytest.raises(SceneError, match='独立几何'):
            propose_missing(source, root, allow_trial=True, client=object())

"""RobotCell station authoring, deterministic IO assembly, and post-build review."""
import hashlib
import json
from pathlib import Path
import re
import shutil

from .common import SceneError, confined, digest, read_json, write_json
from .package_import import import_package, inspect_package
from .robotcell_aml import (
    XSD_LOCATION, _embedded_mapping, _source_capability, _unique_fields, _validated_xml,
)
from .robotcell_authoring import AuthoringClarification, _discover, allocate_test_io
from .robotcell_io import mapping_groups, validate_mapping
from .robotcell_mounts import prepare_tool_installations, tooling_inventory
from .robotcell_station import draft_station_from_dae, inspect_station_dae, station_device_ordinals
from .robotcell_transfer import OPERATIONS, read_transfer, transfer_devices
from .robotcell_workflow import _stage_package

ST030_TRIANGLE = Path(__file__).resolve().parents[3] / 'examples/robotcell/st030_tcp_triangle.layout.json'

LAYOUT_PROMPT = """你为隔离仿真提出 RobotCell 工位布局。根据用户要求和固定的设备清单，使用实际 key、米、度安排三维基座。
只返回 JSON：
{"name":"工位名称","placements":[{"key":"device_01","position_m":[0,0,0],"rotation_deg":[0,0,0],
"parent_key":null,"source":"assumed","evidence":"根据何种需求提出此仿真布置"}]}
每台设备恰好占一条。parent_key 只用于固定到另一设备基座，坐标相对于该基座；null 表示工位。
使用给出的包围盒决定基座高度、朝向、间距并避免初态设备重叠。按用户已给出的单位和尺寸放置。
末端接触工艺需要相邻机器人的可达空间重叠。参考 tool_frame 的初态位置和朝外轴，布置接收侧法兰朝向执行侧；
优先保持各机器人原有初始关节姿态和基座竖直。按提交顺序解释“机械臂1、2、3”。
用户允许提出仿真安装位置。对于只说三角形而没有尺寸的接触工艺，允许提出基座坐标和朝向，交由后续程序验算。
若输入含 reference_layout，且用户要求三角形末端交接、没有与之冲突的坐标或方向约束，优先原样采用，
只返回 {"use_reference_layout":true}。工位布局随后的可达性或几何检查仍需执行。
在末端交接上下文，未指定额外末端工具时使用源 DAE 中的法兰。末端上移由机械臂关节实现。
几何、轴向、限位、传感器、移动法兰安装点和 PLC 地址由工程数据约束，禁止臆造。
如果关键装配要求无法从支持的固定基座布局表达，返回 {"questions":["需补充的资料或决策"]}。
不要生成 AML、PLC 代码或额外字段。"""


REVIEW_PROMPT = """你审查一个已经由确定性程序装配的 RobotCell 工位，装配和 IO 事实不可修改。
检查设备清单、来源、布局与工艺要求是否一致。Agent 提议的布局是隔离仿真假设。
tool_installation_checks 记录编译模型的末端随动与停放件检查。按清单核对需求。随动通过只证明运动链正确。
tooling_inventory 是已识别的工具和安装设备，包括没有独立位置 IO 的实体。components 仅枚举带位置 IO 的设备。
如果清单确认实体存在，应明确反馈缺的是工艺坐标、控制信号或换枪状态定义。不要把没有独立位置 IO 当成实体缺失。
offsets_without_source_frame 列出仍缺安装坐标的部件。残差基于缺失端使用的默认原点，不能作为实物装错的结论。
按用户明确要求的本次交付作结论。“后续”“将来”“为…准备”里的工艺用途只作为背景。
若本次明确只做装配、信号准备或随动检查，且固定检查通过，应返回 ready、questions=[] 和空 motion_request。
只有本次待执行工艺缺少必要的设备、方向、位移或未声明的工艺条件时才提出澄清。关节位置测试可沿用源位姿。
支持已绑定轴的关节运动，其中 deg_per_count 对应角度，mm_per_count 对应直线位移。若下列动作设备均有 DAE 末端框架，也支持双法兰接触和工位坐标系直线平移。
“机械臂1、2、3”使用清单中从 DAE 输入顺序恢复的 ordinal。没有可信编号时按清单的名称或 ID 指定设备，不能自行编号。
在既无可信编号也无 DAE 末端框架的已有 AML 中，只有 role 为 Robot 的设备可解释为机械臂。
触碰另一台设备的静止法兰时，已核实的目标末端框架就是目标。程序会计算接触位姿、关节目标、绕行与脱离轨迹。
末端直线平移只需指定设备、工位方向和距离。其余设备保持上一步实际姿态，现有几何到位和 PLC 反馈为换步条件。
同时满足这些条件的末端工序应返回 ready 与 cartesian_actions。无需索取接触坐标、关节角、保持方式、分段时间或反馈时序。
按顺序描述明确的接触和平移动作就是执行请求。关节步序可按用户要求设置多设备同步；共同返回与逐台出发的顺序均须保留。
不得假称已验证碰撞、动力学、抓取、运输或未提供的设备。是否可达和是否干涉由后续固定程序计算。
只返回 JSON：{"status":"ready|needs_clarification|blocked","summary":"审查结果","questions":[],
"motion_request":"从用户需求中提取的明确关节运动指令，保留轴、数值、单位、时长、步序和等待；没有明确运动时返回空字符串"}。
summary 用不超过 160 个汉字简述本次是否可执行及主要依据。随动详情和缺少安装坐标的部件由界面逐项展示。
关节工艺的 motion_request 必须逐字写出每个实际参与运动设备的清单 name，即使清单只有一个设备。
末端工艺时，另外返回 cartesian_actions 数组。接触项为 {"kind":"touch","device":"移动设备 ID","target":"静止目标 ID"}；
直线平移项为 {"kind":"translate","device":"移动设备 ID","delta_m":[0,0,0.1]}，用工位坐标系和米。
device 和 target 也支持清单中唯一的名称或编号。清单给出了 ordinal 时，优先使用对应数字，程序会恢复实际 ID。
要求按顺序从一个末端依次到另一个末端时，每个末端相遇均为接触。不得猜测缺失的方向或位移。
末端工艺的 motion_request 原样保留用户描述。无末端工艺时省略 cartesian_actions。
纯场景准备可以 ready 且 motion_request 为空。缺少执行所必需的信息时 needs_clarification。
若用户明确要求未支持的功能，用 blocked 并说明缺口。禁止增加或省略用户动作，禁止以默认动作替代要求。
不要生成实物配置、地址、XML 或 PLC 代码。"""

TRANSFER_REVIEW_PROMPT = """你审查一个已装配的 RobotCell 隔离工件交接工位。
依据 workpiece_transfer 中已批准的替代件、行程、源端口和校准阶段，核对用户请求是否与准备好的工件交接工艺一致。
“到达料位”“到达夹具”“夹持到位”“抓稳”和“松开”等动作应匹配 phases 中的阶段。
每个阶段的 targets 已给出组件 ID、源文件、源关节 ID 与弧度或米的实际目标。align 引用同一份 AML 的 ports。
将这些目标、源端口和夹持位置信号作为工艺输入。位姿、夹持轴到位和换手条件由后续固定程序与 PLC 核验。
如果用户要求的操作与行程在声明覆盖范围内，返回 ready，questions 为空，motion_request 保留 request 全文。
若用户要求的设备、行程或工序与已有声明冲突或缺失，指出具体差异，给出 needs_clarification 或 blocked。
只返回 JSON：{"status":"ready|needs_clarification|blocked","summary":"中文审查结果",
"questions":[],"motion_request":"原工艺文本或空字符串"}。"""


def _agent_json(prompt, data, client):
    from ..client import BigModelClient
    from ..config import MODEL, generation_options, get_api_key

    if client is None:
        key = get_api_key()
        if not key:
            raise SceneError('未配置模型服务，无法提出布局或审查工位。', 'robotcell_station')
        client = BigModelClient(key, timeout=90)
    choice = client.chat_completions({'model': MODEL, 'messages': [
        {'role': 'system', 'content': prompt},
        {'role': 'user', 'content': json.dumps(data, ensure_ascii=False)},
    ], **generation_options(4096)})['choices'][0]
    if choice.get('finish_reason') == 'length':
        raise SceneError('模型返回的工位方案被截断。', 'robotcell_station')
    content = choice['message']['content'].strip()
    if content.startswith('```json') and content.endswith('```'):
        content = content[7:-3].strip()
    result = json.loads(content, object_pairs_hook=_unique_fields)
    if not isinstance(result, dict):
        raise ValueError('工位 Agent 必须返回 JSON 对象')
    return result


def _questions(value):
    if (not isinstance(value, list) or len(value) > 32
            or any(not isinstance(item, str) or not item.strip() or len(item) > 1000 for item in value)):
        raise ValueError('Agent 的待确认项格式无效')
    return value


def _check_review(assessment):
    fields = {'status', 'summary', 'questions', 'motion_request'}
    if not fields <= set(assessment) <= fields | {'cartesian_actions'}:
        raise ValueError('工位复核回复字段不符合约定。')
    status, motion_request, summary = (assessment[name] for name in ('status', 'motion_request', 'summary'))
    questions = _questions(assessment['questions'])
    if (status not in ('ready', 'needs_clarification', 'blocked') or not isinstance(motion_request, str)
            or len(motion_request) > 12000 or not isinstance(summary, str) or not summary.strip()
            or len(summary) > 2500 or (status == 'ready' and questions)
            or (status == 'needs_clarification' and not questions)):
        raise ValueError('工位复核内容无效。')


def _resolve_review_actions(actions, components):
    from .robotcell_cartesian import validate_cartesian_actions

    tools = {device['id']:device['tool_frame'] for device in components if device.get('tool_frame')}
    aliases = {}
    for device in components:
        cid = device['id']
        names = [cid, device['name'] or cid]
        if ordinal := device.get('ordinal'):
            names.extend((str(ordinal), f'{ordinal:02d}', f'机械臂{ordinal}', f'{ordinal}号机械臂',
                          f'device_{ordinal:02d}', f'robot{ordinal}'))
        for name in names:
            key = re.sub(r'\s+', '', name).casefold()
            aliases.setdefault(key, set()).add(cid)
    if not isinstance(actions, list):
        return validate_cartesian_actions(actions, tools)
    normalized = []
    for action in actions:
        if not isinstance(action, dict):
            return validate_cartesian_actions(actions, tools)
        action = dict(action)
        for field in ('device', 'target'):
            if field not in action:
                continue
            reference = action[field]
            if isinstance(reference, str) and reference in tools:
                continue
            if type(reference) not in (str, int):
                raise ValueError('末端工艺需使用清单中的设备 ID、名称或编号。')
            candidates = aliases.get(re.sub(r'\s+', '', str(reference)).casefold(), set())
            if len(candidates) != 1:
                raise ValueError(f'末端工艺中的设备“{reference}”没有对应到唯一的已装配设备。')
            action[field] = next(iter(candidates))
        normalized.append(action)
    return validate_cartesian_actions(normalized, tools)


def _review_station(prompt, facts, client):
    for attempt in range(2):
        assessment = _agent_json(prompt, facts, client)
        _check_review(assessment)
        if assessment['status'] != 'ready' or 'cartesian_actions' not in assessment:
            return assessment
        try:
            assessment['cartesian_actions'] = _resolve_review_actions(
                assessment['cartesian_actions'], facts['components'])
            return assessment
        except ValueError as exc:
            if attempt:
                raise
            facts = {**facts, 'previous_action_error': str(exc)}
            prompt += '\n请根据 previous_action_error 修正设备引用或动作格式。保持原需求的动作、顺序和数值，缺项时继续提出澄清。'


def _motion_devices(package, owners, tools):
    ordinals = station_device_ordinals(package)
    return [{'id': item['id'], 'name': item['name'], 'ordinal': ordinals.get(item['id']),
             'role': item['role'].get('RefBaseRoleClassPath', '').split('/')[-1],
             'tool_frame': tools.get(item['id'])}
            for item in package['components'] if item['id'] in owners]


def review_manual_motion(request, package, owners, tools, client):
    return _review_station(REVIEW_PROMPT, {
        'request': request,
        'components': _motion_devices(package, owners, tools),
        'assembly_scope': '当前已编译、位置 IO 已绑定的工位。保持当前布局，审查本次运动要求。',
    }, client)


def _review_assembled(review, request, report, evidence, transfer, client):
    assembly = report['assembly']
    binding = assembly['robotcell_io']
    io = report['robotcell_position_io']
    owners = mapping_groups(io)
    tools = assembly.get('robotcell_tool_frames', {})
    mounts = assembly.get('tool_installation_checks', {})
    failed = [row['component'] for row in mounts.get('checks', []) if not row['passed']]
    if failed:
        raise ValueError('末端随动检查未通过，请核对安装关系：'+'、'.join(failed))
    review['stage'] = 'post_build_review'
    facts = {'request': request, 'layout': evidence['layout'], 'layout_origin': evidence['layout_origin'],
             'components': _motion_devices(report, owners, tools),
             'io_list': io['io_list'], 'binding': binding, 'tool_installation_checks': mounts,
             'tooling_inventory': evidence.get('tooling_inventory', []),
             'assembly_scope': '已查核 MuJoCo 结构和源关节位置 IO'}
    mount_evidence = evidence.get('tool_installation_source', {})
    if mount_evidence.get('status') in ('applied', 'already_declared'):
        facts['tool_installation_source'] = {k:mount_evidence[k] for k in (
            'status', 'mounted_tool', 'carrier', 'reference_figure')}
    if transfer:
        facts['workpiece_transfer'] = {'operations': OPERATIONS, 'part_id': transfer['part_id'],
                                       'rail_travel_mm': transfer['rail_travel_mm'],
                                       'take_away_mm': transfer['take_away_mm'], 'ports': transfer['ports'],
                                       'phases': transfer['operations']}
    assessment = _review_station(TRANSFER_REVIEW_PROMPT if transfer else REVIEW_PROMPT, facts, client)
    status, motion_request, summary = (assessment[name] for name in ('status', 'motion_request', 'summary'))
    if status == 'ready' and transfer:
        motion_request = request
    elif status == 'ready' and 'cartesian_actions' in assessment:
        review['cartesian_actions'] = assessment['cartesian_actions']
        motion_request = request
    review.update(status='assembled' if status == 'ready' else status, ok=status=='ready',
                  summary=summary, questions=assessment['questions'],
                  motion_request=motion_request if status=='ready' else '',
                  layout_origin=evidence['layout_origin'], device_count=len(owners), binding=binding)


def can_review_assembled_station(review):
    return (review.get('stage') == 'post_build_review'
            and review.get('status') in ('needs_clarification', 'blocked'))


def review_assembled_station(folder, request, *, client=None):
    """Review revised process input on the existing assembly and binding snapshot."""
    folder = Path(folder).resolve()
    review_path = folder/'station_review.json'
    previous = read_json(review_path)
    if not can_review_assembled_station(previous):
        raise SceneError('当前工位没有等待复核的已装配工艺。')
    if not isinstance(request, str) or not request.strip() or len(request) > 12000:
        raise SceneError('请填写待重新审查的工艺要求，最多 12000 字。')
    aml, scene = folder/'standard.aml', folder/'imported_scene'
    report = read_json(scene/'package_manifest.json')
    evidence = read_json(folder/'station_evidence.json')
    proof = read_json(scene/'robotcell_io_bindings.json')
    assembly = report['assembly']
    if (not assembly.get('compiled') or not assembly.get('structural_checks_passed')
            or proof.get('status') != 'bound'
            or proof['aml_sha256'] != hashlib.sha256(aml.read_bytes()).hexdigest()
            or proof['scene_sha256'] != hashlib.sha256((scene/'scene.xml').read_bytes()).hexdigest()
            or not all(assembly['robotcell_io'][k] == evidence['robotcell_io'][k] == proof[k]
                       for k in ('status', 'aml_sha256', 'scene_sha256'))):
        raise SceneError('装配或 IO 绑定证据已变更，请重新装配。')
    review = {**previous, 'ok': False, 'status': 'blocked', 'questions': [], 'errors': [],
              'summary': '', 'motion_request': ''}
    review.pop('cartesian_actions', None)
    try:
        _review_assembled(review, request.strip(), report, evidence, read_transfer(aml), client)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, IndexError, ImportError) as exc:
        review['errors'].append(str(exc))
    if read_json(review_path) != previous:
        raise SceneError('工位审查已变更，请刷新后重试。')
    write_json(review_path, review)
    write_json(folder/'robotcell_review.json', review)
    return {'review': review, 'report': report, 'scene': str(scene), 'aml': str(aml)}


def _layout_reference(inventory):
    if not ST030_TRIANGLE.is_file():
        return None
    preset = read_json(ST030_TRIANGLE)
    if (inventory['resources_digest'] == preset['resources_digest']
            and [item['file'] for item in inventory['devices']] == preset['device_files']):
        return preset['layout']
    return None


def build_station_task(folder, *, dae_paths=None, aml_path=None, mapping=None, request='',
                       layout=None, client=None, progress=None, preview=None,
                       require_layout_approval=False, layout_approved=False):
    """Prepare a station snapshot and publish the compiled result with a separate review."""
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    note = progress or (lambda _message: None)
    review = {'ok': False, 'status': 'blocked', 'stage': 'input', 'questions': [],
              'errors': [], 'motion_request': ''}
    result = {'review': review, 'report': None, 'scene': None, 'aml': None}
    review_path = folder/'station_review.json'
    layout_path = folder/'station_layout.json'
    sources_path = folder/'station_sources.json'
    package_dir = folder/'package_input'
    try:
        if bool(dae_paths) == bool(aml_path):
            raise ValueError('请选择多个 DAE 组件或一个 AML 资源包作为工位入口。')
        if not isinstance(request, str) or len(request) > 12000:
            raise ValueError('工艺需求必须是最多 12000 字的文本。')
        if mapping is not None:
            if not isinstance(mapping, dict) or set(mapping) != {'io_list'}:
                raise ValueError('人工 IO 表必须仅包含 io_list。')
            validate_mapping(mapping, allow_multiple=True)
        input_digest = digest({'paths': [str(item) for item in dae_paths] if dae_paths else None,
                               'aml': str(aml_path) if aml_path else None, 'request': request, 'mapping': mapping})
        if layout_approved:
            saved = read_json(sources_path)
            if (read_json(review_path)['status'] != 'awaiting_layout_approval'
                    or saved['input_digest'] != input_digest or read_json(layout_path) != layout):
                raise ValueError('确认的布局或输入已经变化，请重新提出方案。')
            source = confined(package_dir, saved['entry'])
            for name, expected in saved['snapshot'].items():
                if hashlib.sha256(confined(package_dir, name).read_bytes()).hexdigest() != expected:
                    raise ValueError(f'确认前的源资源已经变化：{name}')
        else:
            if package_dir.exists() or review_path.exists():
                raise ValueError('请为新工位准备新的任务目录。')
            note('读取工位设备与来源证据')
            saved = {'input_digest': input_digest, 'source_mode': 'dae' if dae_paths else 'aml'}
            if dae_paths:
                inventory = inspect_station_dae(dae_paths)
                if layout is None:
                    note('Agent 根据组件几何与工艺需求提出仿真安装布局')
                    reference = _layout_reference(inventory)
                    facts = {'devices': inventory['devices'], 'request': request}
                    if reference:
                        facts['reference_layout'] = reference
                    proposal = _agent_json(LAYOUT_PROMPT, facts, client)
                    if proposal == {'use_reference_layout': True}:
                        if reference is None:
                            raise ValueError('当前 DAE 资源与工位参考布局不匹配。')
                        proposal = reference
                        saved['layout_reference'] = ST030_TRIANGLE.name
                    if set(proposal) == {'questions'}:
                        questions = _questions(proposal['questions'])
                        if not questions:
                            raise ValueError('布局澄清缺少具体问题。')
                        review.update(status='needs_clarification', stage='layout', questions=questions)
                        return result
                    layout = proposal
                    if isinstance(layout.get('placements'), list):
                        for item in layout['placements']:
                            if isinstance(item, dict):
                                item['source'] = 'assumed'
                    saved['layout_origin'] = 'agent_proposal'
                else:
                    saved['layout_origin'] = 'supplied'
                note('由固定程序校验布局并构造 CAEX 工位层级')
                source, evidence = draft_station_from_dae(dae_paths, package_dir, layout=layout,
                                                          expected_inventory=inventory)
                saved.update(evidence)
                layout = evidence['layout']
            else:
                if layout is not None:
                    raise ValueError('已有 AML 模式使用源文件中的位姿与安装关系。')
                original = Path(aml_path).resolve()
                if not original.is_file() or original.suffix.lower() != '.aml':
                    raise ValueError('请选择可读取的 AML 文件。')
                source = _stage_package(original, package_dir, folder)
                saved['layout_origin'] = 'source_aml'
                layout = {'name': original.stem, 'placements': []}
            saved['entry'] = source.name
            saved['snapshot'] = {path.relative_to(package_dir).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                                 for path in sorted(package_dir.rglob('*')) if path.is_file()}
            write_json(layout_path, layout)
            write_json(sources_path, saved)
            shutil.copyfile(source, folder/'input.aml')
            if dae_paths and require_layout_approval and saved['layout_origin'] == 'agent_proposal':
                review.update(status='awaiting_layout_approval', stage='layout',
                              summary='已保存仿真布局提案和源文件快照，确认后开始装配。')
                return result

        aliases = saved.get('resource_aliases')
        review['stage'] = 'fixed_assembly'
        note('固定程序合并工位 IO 并核对关节与 CAEX 结构')
        resources, package = inspect_package(source, aliases)
        if package['caex_version'] != '2.15' or package['schema_validation']['status'] != 'passed':
            raise ValueError('工位 AML 必须通过 CAEX 2.15 XSD 校验。')
        root, _ = resources.document(source)
        existing = _embedded_mapping(root)
        transfer = read_transfer(source)
        if dae_paths or transfer:
            source_bytes, mount_evidence = source.read_bytes(), {'status':'not_applicable'}
        else:
            source_bytes, mount_evidence = prepare_tool_installations(source, resources, package)
        if mount_evidence['status'] == 'needs_clarification':
            review['tool_installation_source'] = mount_evidence
            raise AuthoringClarification(mount_evidence['question'])
        aliases = {**mount_evidence.get('aliases', {}), **(aliases or {})}
        standard = package_dir/'standard.aml'
        if existing:
            if mapping is not None and mapping_groups(mapping) != mapping_groups(existing):
                raise ValueError('人工 IO 与 AML 内嵌 IO 不一致，请核对后选择同一来源。')
            if source != standard:
                standard.write_bytes(source_bytes)
        else:
            if mapping is None:
                selection = ' '.join(sorted(transfer_devices(transfer))) if transfer else request
                devices = ([item for item in saved['inventory']['devices'] if item['joints']]
                           if dae_paths else _discover(source, resources, package, selection, None, allow_linear=True))
                if transfer and {device['component_id'] for device in devices} != transfer_devices(transfer):
                    raise AuthoringClarification('工件交接声明中的运动设备缺少唯一的源关节绑定。')
                if not devices:
                    raise AuthoringClarification('工位中缺少带轴向、限位和初态的可动设备。')
                mapping = allocate_test_io(root, package, devices)
                write_json(folder/'robotcell.io.generated.json', mapping)
            else:
                for group in mapping_groups(mapping).values():
                    _source_capability(source, resources, package, group)
                write_json(folder/'robotcell.io.json', mapping)
            schema, _ = resources.resolve(source, root.get(XSD_LOCATION))
            standard.write_bytes(_validated_xml(source_bytes, mapping, schema.read_bytes()))
        resources.verify()
        review['io_origin'] = 'embedded' if existing else (
            'isolated_test_generated' if (folder/'robotcell.io.generated.json').is_file() else 'manual')
        shutil.copyfile(standard, folder/'standard.aml')
        result['aml'] = str(folder/'standard.aml')
        note('固定程序装配 MuJoCo 并解析同一份 AML 中的实际关节绑定')
        scene = folder/'imported_scene'
        mount_options = {'mount_expectations':mount_evidence['wrist_mounts']} if 'wrist_mounts' in mount_evidence else {}
        report = import_package(standard, scene, aliases=aliases, progress=note, preview=preview, **mount_options)
        result.update(report=report, scene=str(scene))
        assembly = report.get('assembly', {})
        binding = assembly.get('robotcell_io', {})
        if (not assembly.get('compiled') or not assembly.get('structural_checks_passed')
                or binding.get('status') != 'bound'):
            raise ValueError('工位的 MuJoCo 结构或 AML 关节绑定检查未通过。')
        mounts = assembly.get('tool_installation_checks', {})
        io = report['robotcell_position_io']
        components = {item['id']:item for item in package['components']}
        owners = mapping_groups(io)
        inventory = tooling_inventory(components, owners, mounts, mount_evidence)
        review['tool_installations'] = mounts
        evidence = {
            'source_mode': saved['source_mode'], 'layout_origin': saved['layout_origin'], 'layout': layout,
            'source_sha256': report['source']['sha256'], 'robotcell_io': binding,
            'compiled': assembly['compiled'], 'component_count': len(report['components']),
            'model_frozen': report.get('model_frozen', False),
            'tool_frames': assembly.get('robotcell_tool_frames', {}),
            'tool_installation_source': mount_evidence,
            'tool_installation_checks': mounts,
            'tooling_inventory': inventory,
        }
        write_json(folder/'station_evidence.json', evidence)
        note('Agent 审查装配事实、IO 与工艺要求')
        _review_assembled(review, request, report, evidence, transfer, client)
    except AuthoringClarification as exc:
        review.update(status='needs_clarification', questions=[str(exc)], candidates=exc.candidates)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, IndexError, ImportError) as exc:
        review['errors'].append(str(exc))
    finally:
        write_json(review_path, review)
        write_json(folder/'robotcell_review.json', review)
    return result

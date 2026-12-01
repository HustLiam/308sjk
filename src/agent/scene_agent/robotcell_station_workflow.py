"""RobotCell station authoring, deterministic IO assembly, and post-build review."""
import hashlib
import json
from pathlib import Path
import shutil

from .common import SceneError, confined, digest, read_json, write_json
from .package_import import import_package, inspect_package
from .robotcell_aml import (
    XSD_LOCATION, _embedded_mapping, _source_capability, _unique_fields, _validated_xml,
)
from .robotcell_authoring import AuthoringClarification, _discover, allocate_test_io
from .robotcell_io import mapping_groups, validate_mapping
from .robotcell_station import draft_station_from_dae, inspect_station_dae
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
支持已绑定轴的关节运动。若下列动作设备均有 DAE 末端框架，也支持双法兰接触和工位坐标系直线平移。
编号“机械臂1、2、3”严格对应清单 ordinal。同一动作只有 device 运动，其他设备保持。
不得假称已验证碰撞、动力学、抓取、运输或未提供的设备。是否可达和是否干涉由后续固定程序计算。
只返回 JSON：{"status":"ready|needs_clarification|blocked","summary":"审查结果","questions":[],
"motion_request":"从用户需求中提取的明确关节运动指令，保留设备名、轴、数值、时长、步序和等待；没有明确运动时返回空字符串"}。
末端工艺时，另外返回 cartesian_actions 数组。接触项为 {"kind":"touch","device":"移动设备 ID","target":"静止目标 ID"}；
直线平移项为 {"kind":"translate","device":"移动设备 ID","delta_m":[0,0,0.1]}，用工位坐标系和米。
要求按顺序从一个末端依次到另一个末端时，每个末端相遇均为接触。不得猜测缺失的方向或位移。
末端工艺的 motion_request 原样保留用户描述。无末端工艺时省略 cartesian_actions。
纯场景准备可以 ready 且 motion_request 为空。缺少执行所必需的信息时 needs_clarification。
若用户明确要求未支持的功能，用 blocked 并说明缺口。禁止增加或省略用户动作，禁止以默认动作替代要求。
不要生成实物配置、地址、XML 或 PLC 代码。"""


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
        standard = package_dir/'standard.aml'
        if existing:
            if mapping is not None and mapping_groups(mapping) != mapping_groups(existing):
                raise ValueError('人工 IO 与 AML 内嵌 IO 不一致，请核对后选择同一来源。')
            if source != standard:
                shutil.copyfile(source, standard)
        else:
            if mapping is None:
                devices = ([item for item in saved['inventory']['devices'] if item['joints']]
                           if dae_paths else _discover(source, resources, package, request, None))
                if not devices:
                    raise AuthoringClarification('工位中缺少带轴向、限位和初态的可动设备。')
                mapping = allocate_test_io(root, package, devices)
                write_json(folder/'robotcell.io.generated.json', mapping)
            else:
                for group in mapping_groups(mapping).values():
                    _source_capability(source, resources, package, group)
                write_json(folder/'robotcell.io.json', mapping)
            schema, _ = resources.resolve(source, root.get(XSD_LOCATION))
            resources.verify()
            standard.write_bytes(_validated_xml(source.read_bytes(), mapping, schema.read_bytes()))
        review['io_origin'] = 'embedded' if existing else (
            'isolated_test_generated' if (folder/'robotcell.io.generated.json').is_file() else 'manual')
        shutil.copyfile(standard, folder/'standard.aml')
        result['aml'] = str(folder/'standard.aml')
        note('固定程序装配 MuJoCo 并解析同一份 AML 中的实际关节绑定')
        scene = folder/'imported_scene'
        report = import_package(standard, scene, aliases=aliases, progress=note, preview=preview)
        result.update(report=report, scene=str(scene))
        assembly = report.get('assembly', {})
        binding = assembly.get('robotcell_io', {})
        if (not assembly.get('compiled') or not assembly.get('structural_checks_passed')
                or binding.get('status') != 'bound'):
            raise ValueError('工位的 MuJoCo 结构或 AML 关节绑定检查未通过。')
        write_json(folder/'station_evidence.json', {
            'source_mode': saved['source_mode'], 'layout_origin': saved['layout_origin'], 'layout': layout,
            'source_sha256': report['source']['sha256'], 'robotcell_io': binding,
            'compiled': assembly['compiled'], 'component_count': len(report['components']),
            'model_frozen': report.get('model_frozen', False),
            'tool_frames': assembly.get('robotcell_tool_frames', {}),
        })

        review['stage'] = 'post_build_review'
        note('Agent 审查装配事实、IO 与工艺要求')
        io = report['robotcell_position_io']
        names = {item['id']: item['name'] for item in package['components']}
        tools = assembly.get('robotcell_tool_frames', {})
        owners = mapping_groups(io)
        order = ([item['component_id'] for item in saved['inventory']['devices'] if item['component_id'] in owners]
                 if dae_paths else list(owners))
        facts = {'request': request, 'layout': layout, 'layout_origin': saved['layout_origin'],
                 'components': [{'id': cid, 'name': names[cid], 'ordinal': ordinal,
                                 'tool_frame': tools.get(cid)} for ordinal, cid in enumerate(order, 1)],
                 'io_list': io['io_list'], 'binding': binding,
                 'assembly_scope': '已查核 MuJoCo 结构和源关节位置 IO'}
        assessment = _agent_json(REVIEW_PROMPT, facts, client)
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
        if status == 'ready' and 'cartesian_actions' in assessment:
            from .robotcell_cartesian import validate_cartesian_actions

            review['cartesian_actions'] = validate_cartesian_actions(assessment['cartesian_actions'], tools)
            motion_request = request
        review.update(status='assembled' if status == 'ready' else status, ok=status=='ready',
                      summary=summary, questions=questions, motion_request=motion_request if status=='ready' else '',
                      layout_origin=saved['layout_origin'], device_count=len(owners), binding=binding)
    except AuthoringClarification as exc:
        review.update(status='needs_clarification', questions=[str(exc)], candidates=exc.candidates)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, IndexError, ImportError) as exc:
        review['errors'].append(str(exc))
    finally:
        write_json(review_path, review)
        write_json(folder/'robotcell_review.json', review)
    return result

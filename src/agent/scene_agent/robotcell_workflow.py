"""Prepare a RobotCell resource package and build it through the native importer."""
import hashlib
from pathlib import Path
import os
import shutil

from .common import SceneError, write_json
from .package_import import import_package
from .robotcell_aml import prepare_robotcell
from .robotcell_authoring import AuthoringClarification, DEFAULT_REQUEST, draft_from_dae, propose_test_io
from .robotcell_io import component_id as mapping_component, validate_mapping


_ASSET_SUFFIXES = frozenset({'.aml', '.dae', '.xml', '.xsd', '.obj', '.stl', '.mtl',
                             '.json', '.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff'})


def _stage_package(source, destination, task):
    """Snapshot local resources without following package-external links."""
    origin = source.parent
    destination.mkdir()
    for directory, subdirs, files in os.walk(origin):
        directory = Path(directory)
        subdirs[:] = [name for name in sorted(subdirs)
                      if not name.startswith('.') and (directory/name).resolve().parent == directory
                      and (directory/name).resolve() not in (task, destination)]
        for name in sorted(files):
            path = directory/name
            if (path == source or path.suffix.lower() not in _ASSET_SUFFIXES
                    or path.resolve() != path):
                continue
            target = destination/path.relative_to(origin)
            if target == destination/'standard.aml':
                raise SceneError('源资源包已占用输出名 standard.aml', 'robotcell_preflight')
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
    staged = destination/('input.aml' if source.name.casefold() == 'standard.aml' else source.name)
    shutil.copyfile(source, staged)
    return staged


def build_robotcell_task(source_aml, mapping, request, folder, *, model_path=None, component_id=None, joint_ids=None,
                         aliases=None, client=None,
                         progress=None, preview=None, scene_kind='imported_scene'):
    """Review immutable inputs, write enriched AML, then invoke GC assembly."""
    if bool(source_aml) == bool(model_path):
        raise SceneError('请选择一种设备来源：原始 AML 资源包或带运动学的 DAE', 'robotcell_preflight')
    source = Path(source_aml or model_path).resolve()
    folder = Path(folder).resolve()
    if not source.is_file() or (source_aml and source.suffix.casefold() != '.aml'):
        raise SceneError('请选择有效的 RobotCell AML 资源包入口或 DAE 文件', 'robotcell_preflight')
    folder.mkdir(parents=True, exist_ok=True)
    report_path = folder/'robotcell_review.json'
    if report_path.exists() or (folder/'standard.aml').exists():
        raise SceneError('RobotCell 审查需要新的任务目录', 'robotcell_preflight')
    progress = progress or (lambda message: None)
    source_mode = 'aml' if source_aml else 'articulated_dae'
    io_origin = 'isolated_test_generated' if mapping is None else 'manual'
    request_origin = 'isolated_test_default' if request is None or (isinstance(request, str) and not request.strip()) else 'user'
    authoring = {'source_mode': source_mode, 'input_file': source.name,
                 'io_origin': io_origin, 'request_origin': request_origin}
    if mapping is not None:
        write_json(folder/'robotcell.io.json', mapping)
    (folder/'requirement.txt').write_text(request if isinstance(request, str) else '', encoding='utf-8')
    request = DEFAULT_REQUEST if request_origin == 'isolated_test_default' else request
    authoring['effective_request'] = request if isinstance(request, str) else None
    progress('保存 RobotCell 原始设备资源并检查可用的轴')
    try:
        if not isinstance(request, str) or len(request) > 12000:
            raise ValueError('RobotCell 工艺需求必须是最多 12000 字的文本')
        if mapping is not None and (component_id is not None or joint_ids is not None):
            if not isinstance(mapping, dict) or set(mapping) != {'io_list'}:
                raise ValueError('人工 IO JSON 顶层必须仅有 io_list')
            validate_mapping(mapping)
            if component_id is not None and component_id != mapping_component(mapping):
                raise AuthoringClarification('所选组件与人工 IO 指向的组件不一致，请确认。')
            actual = {point['source_id'] for point in mapping['io_list'] if point['role'] == 'target'}
            if joint_ids is not None and (not isinstance(joint_ids, list)
                    or any(not isinstance(joint, str) for joint in joint_ids) or set(joint_ids) != actual):
                raise AuthoringClarification('关节选择与人工 IO 的范围不一致，请调整选择或提交相应 IO。')
        if source_aml:
            staged = _stage_package(source, folder/'package_input', folder)
            authoring['source_sha256'] = hashlib.sha256(staged.read_bytes()).hexdigest()
        else:
            staged, geometry = draft_from_dae(source, folder/'package_input', mapping=mapping,
                                              aliases=aliases, selected_component=component_id)
            authoring['geometry'] = geometry
            authoring['source_sha256'] = geometry['source_sha256']
            component_id = geometry['component_id']
        shutil.copyfile(staged, folder/'input.aml')
        if mapping is None:
            progress('从源关节生成仅用于隔离测试的位置 IO')
            mapping, evidence = propose_test_io(staged, request, aliases=aliases,
                                                selected_component=component_id, joint_ids=joint_ids)
            authoring['generated_io'] = evidence
            write_json(folder/'robotcell.io.generated.json', mapping)
    except (AuthoringClarification, ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        clarification = isinstance(exc, AuthoringClarification)
        review = {'ok': False, 'status': 'needs_clarification' if clarification else 'blocked',
                  'stage': 'authoring', 'errors': [] if clarification else [str(exc)],
                  'questions': [str(exc)] if clarification else [], 'output': None, 'review': None,
                  'source_mode': source_mode, 'io_origin': io_origin}
        if clarification and exc.candidates:
            review['candidates'] = exc.candidates
        write_json(folder/'robotcell_authoring.json', authoring)
        write_json(report_path, review)
        return {'review': review, 'report': None, 'scene': None, 'aml': None}

    standard = staged.parent/'standard.aml'
    progress('审查设备描述、位置 IO 和工艺需求')
    review = prepare_robotcell(staged, mapping, request, standard, aliases=aliases, client=client)
    review.update(source_mode=source_mode, io_origin=io_origin)
    write_json(folder/'robotcell_authoring.json', authoring)
    write_json(report_path, review)
    result = {'review': review, 'report': None, 'scene': None, 'aml': None}
    if not review['ok']:
        return result
    shutil.copyfile(standard, folder/'standard.aml')
    progress('使用 GC 资源装配器构建 MuJoCo 模型')
    scene = folder/scene_kind
    report = import_package(standard, scene, aliases=aliases, progress=progress, preview=preview)
    return {**result, 'report': report, 'scene': str(scene), 'aml': str(standard)}

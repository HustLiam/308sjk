"""Generate PLCopen from a RobotCell requirement and verify it on isolated OpenPLC v3."""
import argparse
import asyncio
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from ..generation_control import GenerationCancelled, GenerationControl
from ..pipeline import PLCGenerator
from . import robotcell_opcua
from .agent_control import deploy_program
from .common import SceneError, read_json, write_json
from .motion_agent import BoundMotionAgent, encoded_steps, resolve_device, resolve_devices
from .plc_preview import _lease_lock, _leases
from .robotcell_io import (BoundModel, _load_aml_bound, mapping_groups, position_from_qpos, position_scale,
                           position_speed, position_unit)
from .robotcell_opcua import ENDPOINT, NAMESPACE, RobotCellServer, bindings, local_endpoint, write_runtime_manifest
from .robotcell_station_workflow import review_manual_motion
from .robotcell_transfer import WorkpieceTransfer, read_transfer, transfer_devices


def motion_capability(aml, config, bound, request, cartesian_devices=None):
    if not isinstance(request, str) or not request.strip() or len(request) > 12000:
        raise SceneError('请填写设备名称、关节和运动要求')
    groups = mapping_groups(config)
    aml_devices = {e.get('ID'):e.get('Name') for e in ET.parse(aml).getroot().iter()
                   if e.tag.rsplit('}',1)[-1] == 'InternalElement' and e.get('ID') in groups}
    if aml_devices.keys() != groups.keys():
        raise SceneError('AML 缺少位置 IO 所属的设备。')
    devices = {cid:{'id':cid, 'name':aml_devices[cid] or cid} for cid in groups}
    if cartesian_devices is not None:
        if not cartesian_devices or not cartesian_devices <= devices.keys():
            raise SceneError('末端工艺包含未绑定的设备。')
        scope = {'component_ids':[cid for cid in devices if cid in cartesian_devices],
                 'components':list(devices.values())}
    elif len(devices) == 1:
        cid = resolve_device(request, devices)
        scope = {'component_id':cid, 'component_name':devices[cid]['name']}
    else:
        scope = {'component_ids':resolve_devices(request, devices), 'components':list(devices.values())}
    joints = []
    for point in bound.targets:
        channel = bound.channels[point['name']]
        unit = position_unit(point)
        joints.append({'variable':point['name'], 'source_id':point['source_id'], 'joint_id':channel['joint_id'],
                       f'current_{unit}':position_from_qpos(float(bound.data.qpos[channel['jnt_qposadr']]), unit),
                       f'range_{unit}':channel[f'range_{unit}'], f'{unit}_per_count':position_scale(point)})
        if len(devices) > 1 or cartesian_devices is not None:
            joints[-1].update(component_id=point['component_id'], source_file=point['source_file'])
    speeds = {f'max_speed_{unit}_s': position_speed(config['motion'], unit)
              for unit in {'deg', *(position_unit(point) for point in bound.targets)}}
    return {**scope, **speeds, 'joints':joints}


def _joint_motion_mapping(config, bound, capability, scene_dir):
    if robotcell_opcua.motion_point_count(config) <= robotcell_opcua.MAX_MAPPED_POINTS:
        return config, bound, capability
    selected = set(capability.get('component_ids', [capability.get('component_id')]))
    points = [p for p in config['io_list'] if p['component_id'] in selected]
    config = {**config, 'io_list':points, 'reserved_slots':[
        int(p['address'][3:]) for p in config['io_list'] if p['component_id'] not in selected]}
    count = robotcell_opcua.motion_point_count(config)
    if count > robotcell_opcua.MAX_MAPPED_POINTS:
        raise SceneError(f'本次选择的设备需要 {count} 个 OPC UA 点位，超过 {robotcell_opcua.MAX_MAPPED_POINTS} 点上限。')
    capability = {**capability, 'components':[c for c in capability['components'] if c['id'] in selected],
                  'joints':[p for p in capability['joints'] if p['component_id'] in selected]}
    folder = Path(scene_dir)
    # Reuse the verified scene and its exact initial pose. Only the adapter's channel set is smaller.
    bound = BoundModel(config, bound.model, bound.data, read_json(folder/'body_mapping.json')['bodies'],
                       read_json(folder/'assembly_checks.json')['joint_records'])
    return config, bound, capability


def verify_opcua_motion(aml_path, scene_dir, output, request, *, author_factory, adapter, motion,
                        endpoint, runtime_web, manifest, cancelled=None, progress=None, frame=None,
                        generate_only=False, cartesian_actions=None):
    """Verify the exact compiled model, generated PLC code, and PLC-observed joint feedback."""
    directory = Path(output).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    report = {'status':'failed', 'stage':'binding', 'mode':'openplc_opcua', 'transport':'opc_ua',
              'openplc_verified':False, 'endpoint':endpoint, 'runtime_web_url':runtime_web,
              'namespace':NAMESPACE, 'events':[]}
    check = cancelled or (lambda: None)
    note = progress or (lambda _message: None)
    key = None
    owner = object()
    cartesian = None
    transfer = None
    try:
        check()
        local_endpoint(endpoint, 'opc.tcp')
        local_endpoint(runtime_web, 'http')
        if not generate_only:
            manifest = Path(manifest).resolve()
            descriptor = read_json(manifest.parents[2]/'runtime.json')
            if runtime_web.rstrip('/') != descriptor['web_url'] or manifest != Path(descriptor['binding_file']).resolve():
                raise ValueError('The Runtime URL and manifest must match the isolated OpenPLC OPC UA build')
            key = ('robotcell-opcua', urlsplit(runtime_web).port)
            with _lease_lock:
                if key in _leases:
                    raise RuntimeError('Dedicated OPC UA OpenPLC Runtime is in use')
                _leases[key] = owner
        # The model configuration shape is shared with the existing preview.
        # Its runtime connection settings are unused by this UA data path.
        config, bound, audit = _load_aml_bound(aml_path, scene_dir, {**adapter,
            'runtime':{'host':'127.0.0.1', 'port':urlsplit(endpoint).port, 'web_url':runtime_web}}, motion)
        report.update(aml_sha256=audit['aml_sha256'], scene_sha256=audit['scene_sha256'], channels=bound.channels,
                      bound_component_ids=list(mapping_groups(config)))
        report['stage'] = 'planning'
        handling = read_transfer(aml_path)
        client = None
        if (cartesian_actions is None and not handling and isinstance(request, str)
                and len(request) <= 12000 and re.search(r'末端|法兰|\btcp\b|\bend[- ]effector\b|\bflanges?\b', request, re.I)):
            tools = read_json(Path(scene_dir)/'assembly_checks.json').get('robotcell_tool_frames', {})
            if tools:
                note('Agent 根据当前 AML 的末端框架审查本次运动要求')
                client = author_factory(GenerationControl()).client
                review = review_manual_motion(request, read_json(Path(scene_dir)/'package_manifest.json'),
                                              mapping_groups(config), tools, client)
                report['motion_review'] = review
                if review['status'] != 'ready':
                    raise SceneError(' '.join(review['questions']) or review['summary'])
                cartesian_actions = review.get('cartesian_actions')
        if handling:
            if cartesian_actions is not None:
                raise SceneError('工件交接与双法兰接触使用各自的工艺入口。')
            note('Agent 根据已校准的工位与工艺文本安排同一工件的送料和交接')
            transfer = WorkpieceTransfer(scene_dir, bound, handling)
            capability = motion_capability(aml_path, config, bound, request, transfer_devices(handling))
            write_json(directory/'request.json', {'request': request, 'capability': capability})
            plan = transfer.position_plan(request, capability, directory, author_factory(GenerationControl()).client)
            write_json(directory/'motion_plan.json', plan)
            capability['geometry_steps'] = list(range(len(plan['steps'])))
        elif cartesian_actions is None:
            capability = motion_capability(aml_path, config, bound, request)
            config, bound, capability = _joint_motion_mapping(config, bound, capability, scene_dir)
            note('依据 AML 位置 IO 与 MuJoCo 关节限位理解工艺需求')
            planner = BoundMotionAgent(client if client is not None else author_factory(GenerationControl()).client)
            plan = planner.plan(request, capability, directory)
        else:
            from .robotcell_cartesian import CartesianMotion

            if any(position_unit(p) == 'mm' for p in bound.targets):
                raise SceneError('当前末端接触和平移流程需要仅含旋转轴的工位映射。')
            note('从 DAE 末端框架求解关节轨迹并检查实际网格干涉')
            cartesian = CartesianMotion(Path(scene_dir), bound, cartesian_actions, check)
            capability = motion_capability(aml_path, config, bound, request,
                                           {action['device'] for action in cartesian.actions})
            plan = cartesian.build(capability)
            capability['geometry_steps'] = [index for index, item in enumerate(cartesian.details) if item['final']]
            note('连续插补各工艺动作并预检量化后的关节轨迹')
            waypoints = encoded_steps(plan, capability, opcua=True)
            trajectory = cartesian.smooth(waypoints, capability['max_speed_deg_s'])
            write_json(directory/'request.json', {'request': request, 'capability': capability})
            write_json(directory/'motion_plan.json', plan)
            write_json(directory/'cartesian_plan.json', {
                **cartesian.report(), 'checkpoint_states':list(range(len(trajectory))),
                'waypoint_checkpoint_states':capability['geometry_steps']})
            write_json(directory/'trajectory.json', {'phases': trajectory})
            capability['trajectory'] = trajectory
        check()
        report['stage'] = 'generation'
        program = PLCGenerator(None).generate_bound_motion(config, capability, plan, opcua=True)
        if transfer:
            note('预检量化后的导轨、夹具和工件交接位置')
            transfer.precheck(program['steps'])
        nodes = bindings(config, program)
        xml = directory/'plc.xml'
        temporary = directory/'.plc.xml.tmp'
        try:
            temporary.write_text(program['xml'], encoding='utf-8')
            temporary.replace(xml)
        finally:
            temporary.unlink(missing_ok=True)
        report.update(plc_identity_sha256=program['program_hash'], component_ids=program['component_ids'],
                      mapped_component_ids=list(mapping_groups(config)), opcua_point_count=len(nodes))
        write_json(directory/'plc_mapping.json', {'namespace':NAMESPACE, 'nodes':nodes,
                                                  'link_valid_slot':program['registers']['link_valid']})
        gates = {'xml2st':True, 'io_consistency':True, 'scene_binding':True}
        if transfer:
            gates['workpiece_precheck'] = True
        write_json(directory/'gates.json', gates)
        if generate_only:
            report.update(status='generated', stage='complete')
            return report

        async def run():
            server = RobotCellServer(endpoint, config, program, bound)
            started = False
            failure = None
            try:
                check()
                report['stage'] = 'deployment'
                note('启动模型侧 OPC UA Server，在专用 OpenPLC v3 真实编译和部署 PLCopen')
                await server.start()
                write_runtime_manifest(manifest, endpoint, config, program)
                await asyncio.to_thread(deploy_program, xml, config, directory, check)
                started = True
                report['stage'] = 'exchange'
                note('PLC 扫描驱动模型并核对位置反馈与步序')
                if cartesian or transfer:
                    observer = cartesian or transfer
                    process = {'transfer': transfer} if transfer else {'cartesian': cartesian}
                    count = await server.exchange(program, report['events'], check, frame, **process)
                    if len(observer.checkpoints) != len(observer.actions):
                        raise RuntimeError('未在 PLC 实收反馈中确认全部工艺动作。')
                else:
                    count = await server.exchange(program, report['events'], check, frame)
                report.update(confirmed_feedback_scans=count, unbound_qpos_unchanged=True,
                              inactive_qpos_unchanged=True)
            except BaseException as exc:
                failure = exc
                raise
            finally:
                try:
                    await server.disarm(started)
                    report['enable_cleared'] = started
                except Exception as exc:
                    report['disable_error'] = str(exc)
                    if failure is None:
                        raise
                finally:
                    await server.close()

        asyncio.run(run())
        report.update(status='passed', stage='complete', openplc_verified=True)
    except GenerationCancelled:
        report.update(status='cancelled', error='Cancelled')
    except Exception as exc:
        report['error'] = str(exc)
    finally:
        with _lease_lock:
            if _leases.get(key) is owner:
                _leases.pop(key)
        if cartesian:
            report['cartesian'] = cartesian.report()
        if transfer:
            report['transfer'] = transfer.report()
        write_json(directory/'test_report.json', report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--aml', required=True)
    parser.add_argument('--scene-dir', required=True)
    parser.add_argument('--request', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--endpoint', default=ENDPOINT)
    parser.add_argument('--runtime-web', default='http://127.0.0.1:18082')
    parser.add_argument('--manifest')
    parser.add_argument('--generate-only', action='store_true')
    parser.add_argument('--max-speed-deg-s', type=float, default=30)
    args = parser.parse_args()
    if not args.generate_only and not args.manifest:
        parser.error('--manifest is required for live deployment')
    from .web import SceneWorkbench
    result = verify_opcua_motion(args.aml, args.scene_dir, args.out, args.request, author_factory=SceneWorkbench._default_author,
                                 adapter={'scene_dir':args.scene_dir, 'cycle_hz':30, 'command_timeout_s':2},
                                 motion={'max_speed_deg_s':args.max_speed_deg_s}, endpoint=args.endpoint,
                                 runtime_web=args.runtime_web, manifest=args.manifest,
                                 generate_only=args.generate_only,
                                 progress=lambda message: print(message, flush=True))
    print(json.dumps({k:result.get(k) for k in ('status','stage','openplc_verified','confirmed_feedback_scans','error')},
                     ensure_ascii=False))
    return 0 if result['status'] in ('passed','generated') else 1


if __name__ == '__main__':
    raise SystemExit(main())

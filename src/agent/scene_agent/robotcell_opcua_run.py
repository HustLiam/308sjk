"""Generate PLCopen from a RobotCell requirement and verify it on isolated OpenPLC v3."""
import argparse
import asyncio
import json
import math
from pathlib import Path
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from ..generation_control import GenerationCancelled, GenerationControl
from ..pipeline import PLCGenerator
from .agent_control import deploy_program
from .common import SceneError, read_json, write_json
from .motion_agent import BoundMotionAgent, encoded_steps, resolve_device, resolve_devices
from .plc_preview import _lease_lock, _leases
from .robotcell_io import _load_aml_bound, mapping_groups
from .robotcell_opcua import ENDPOINT, NAMESPACE, RobotCellServer, bindings, local_endpoint, write_runtime_manifest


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
        joints.append({'variable':point['name'], 'source_id':point['source_id'], 'joint_id':channel['joint_id'],
                       'current_deg':math.degrees(float(bound.data.qpos[channel['jnt_qposadr']])),
                       'range_deg':channel['range_deg'], 'deg_per_count':point['deg_per_count']})
        if len(devices) > 1 or cartesian_devices is not None:
            joints[-1].update(component_id=point['component_id'], source_file=point['source_file'])
    return {**scope, 'max_speed_deg_s':config['motion']['max_speed_deg_s'], 'joints':joints}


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
        report.update(aml_sha256=audit['aml_sha256'], scene_sha256=audit['scene_sha256'], channels=bound.channels)
        report['stage'] = 'planning'
        if cartesian_actions is None:
            capability = motion_capability(aml_path, config, bound, request)
            note('依据 AML 位置 IO 与 MuJoCo 关节限位理解工艺需求')
            planner = BoundMotionAgent(author_factory(GenerationControl()).client)
            plan = planner.plan(request, capability, directory)
        else:
            from .robotcell_cartesian import CartesianMotion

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
        xml = directory/'plc.xml'
        temporary = directory/'.plc.xml.tmp'
        try:
            temporary.write_text(program['xml'], encoding='utf-8')
            temporary.replace(xml)
        finally:
            temporary.unlink(missing_ok=True)
        report.update(plc_identity_sha256=program['program_hash'], component_ids=program['component_ids'],
                      bound_component_ids=list(mapping_groups(config)))
        write_json(directory/'plc_mapping.json', {'namespace':NAMESPACE, 'nodes':bindings(config, program),
                                                  'link_valid_slot':program['registers']['link_valid']})
        write_json(directory/'gates.json', {'xml2st':True, 'io_consistency':True, 'scene_binding':True})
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
                if cartesian:
                    count = await server.exchange(program, report['events'], check, frame, cartesian=cartesian)
                    if len(cartesian.checkpoints) != len(cartesian.actions):
                        raise RuntimeError('未在 PLC 实收反馈中确认全部末端工艺动作。')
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

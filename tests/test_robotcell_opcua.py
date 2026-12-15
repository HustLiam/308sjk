"""Use a real OPC UA session to verify the model server's typed scan boundary."""
import asyncio
import json
import math
import socket
import time

import mujoco
import pytest

from src.agent.pipeline import PLCGenerator
from src.agent.scene_agent import robotcell_cartesian, robotcell_opcua, robotcell_opcua_run
from src.agent.scene_agent.common import SceneError, read_json, write_json
from src.agent.scene_agent.motion_agent import encoded_steps, resolve_devices, step_count, validate_plan
from src.agent.scene_agent.robotcell_io import BoundModel, load_config
from src.agent.scene_agent.robotcell_opcua import NAMESPACE, RobotCellServer, bindings, write_runtime_manifest
from src.agent.scene_agent.robotcell_opcua_run import _joint_motion_mapping, motion_capability
from src.agent.scene_agent.robotcell_trajectory import build_joint_curve
from test_robotcell_io import small_model
from test_scene_agent_control import capability, plan


def test_opcua_program_and_native_manifest_use_the_same_slots(tmp_path):
    config = load_config()
    cap = capability(config)
    program = PLCGenerator(None).generate_bound_motion(config, cap, plan(cap), opcua=True)
    assert 'vcheck_' not in program['xml']
    assert 'agent_motion_link_valid' in program['xml']
    assert program['io_list'][:len(config['io_list'])] == config['io_list']
    mapping = bindings(config, program)
    assert len({b['slot'] for b in mapping}) == len(mapping)
    assert [b['node'] for b in mapping if 'point' in b and b['point']['dir'] == 'input'][-1] == 'io/rb100_feedback_seq'
    assert mapping[-1]['node'] == 'control/output_sequence'
    manifest = tmp_path/'robotcell_opcua.conf'
    write_runtime_manifest(manifest, 'opc.tcp://127.0.0.1:14840/robotcell', config, program)
    assert f"link_valid {program['registers']['link_valid']}\n" in manifest.read_text()


def test_opcua_manifest_capacity_counts_control_nodes(tmp_path):
    config = load_config()
    axes = [p for p in config['io_list'] if p['name'] in ('rb100_j1_target', 'rb100_j1_actual')]
    controls = [p for p in config['io_list'] if p['role'] in ('enable', 'feedback_sequence')]
    config['io_list'] = controls + [
        {**p, 'name': f"joint_{axis}_{p['role']}", 'source_id': f'joint_{axis}',
         'address': f'%QW{200 + 2 * axis + offset}'}
        for axis in range(77) for offset, p in enumerate(axes)
    ]
    cap = capability(config)
    generator = PLCGenerator(None)
    program = generator.generate_bound_motion(config, cap, plan(cap), opcua=True)
    manifest = tmp_path/'robotcell_opcua.conf'
    endpoint = 'opc.tcp://127.0.0.1:14840/robotcell'
    write_runtime_manifest(manifest, endpoint, config, program)
    rows = manifest.read_text().splitlines()[3:]
    assert len(rows) == 256
    assert rows[-1].endswith(' control/output_sequence')

    cap['geometry_steps'] = [0]
    program = generator.generate_bound_motion(config, cap, plan(cap), opcua=True)
    with pytest.raises(ValueError, match=r'at most 256 mapped points \(received 257\)'):
        write_runtime_manifest(manifest, endpoint, config, program)
    assert manifest.read_text().splitlines()[3:] == rows


def test_opcua_starting_pose_is_encoded_inside_fractional_limits():
    config = load_config()
    cap = capability(config)
    cap['joints'][1].update(current_deg=-139.999, range_deg=[-139.999, -5])
    program = PLCGenerator(None).generate_bound_motion(config, cap, plan(cap), opcua=True)
    assert program['steps'][0]['from_deg']['rb100_j2_target'] == pytest.approx(-139.98)
    assert 'rb100_j2_target := REAL_TO_INT(-6999.0' in program['xml']


def test_opcua_linear_axis_uses_mm_and_moves_the_mounted_arm(tmp_path):
    config = load_config()
    signal_names = {'rb100_j1_target', 'rb100_j1_actual', 'rb100_enable', 'rb100_feedback_seq'}
    config['io_list'] = [{**p, 'component_id': 'rail', 'name': p['name'].replace('rb100_', 'rail_')}
                         for p in config['io_list'] if p['name'] in signal_names]
    for point in config['io_list']:
        if 'deg_per_count' in point:
            del point['deg_per_count']
            point.update(mm_per_count=.1, source_id='Prismatic.1')
    target = next(p for p in config['io_list'] if p['role'] == 'target')
    model = mujoco.MjModel.from_xml_string('''<mujoco><worldbody><body name="carriage">
        <joint name="rail_slide" type="slide" axis="1 0 0" ref="-1.725352" range="-2.555 .445"/>
        <geom size=".1"/><body name="arm" pos="0 0 1"/></body></worldbody></mujoco>''')
    data = mujoco.MjData(model)
    mujoco.mj_kinematics(model, data)
    bound = BoundModel(config, model, data, {'carriage': {'component_id': 'rail'}},
                       [{**target, 'body': 'carriage', 'locked': False}])
    aml = tmp_path/'rail.aml'
    aml.write_text('<CAEXFile><InternalElement ID="rail" Name="010GES191"/></CAEXFile>', encoding='utf8')
    cap = motion_capability(aml, config, bound, '010GES191 +100 mm')
    request = plan(cap)
    command = request['steps'][0]['targets'][0]
    with pytest.raises(ValueError, match='Expected a position in mm'):
        validate_plan(request, cap)
    del command['value_deg']
    command['value_mm'] = 100
    program = PLCGenerator(None).generate_bound_motion(config, cap, request, opcua=True)
    assert bound.channels[target['name']]['range_mm'] == pytest.approx([-2555, 445])
    assert step_count(program['steps'][0], 'to', target) == -16254
    start = data.body('arm').xpos.copy()
    for _ in range(30):
        feedback = bound.advance({target['name']: -16254}, 1/30, enabled={'rail'})
    assert feedback == {'rail_j1_actual': -16254}
    assert data.body('arm').xpos - start == pytest.approx([.099952, 0, 0])


def test_exchange_pairs_a_plc_echo_with_the_published_sample_it_identifies(monkeypatch):
    config = load_config()
    bound = small_model(config)
    cap = capability(config)
    program = PLCGenerator(None).generate_bound_motion(config, cap, plan(cap), opcua=True)
    server = RobotCellServer('opc.tcp://127.0.0.1:14840/robotcell', config, program, bound)
    targets = {p['name']: bound.read_feedback()[a['name']]
               for p, a in zip(bound.targets, bound.feedback)}
    targets['rb100_j1_target'] += 100
    scan = {**{'io/'+name:value for name, value in targets.items()}, 'io/'+server.enable:1,
            'control/state':0, 'control/echo_mode':1, 'control/echo_sequence':0,
            'control/output_sequence':1, 'control/done':0,
            **{'control/observed/'+p['name']:0 for p in bound.feedback}}

    async def wait_for_run(*_args):
        return scan

    monkeypatch.setattr(server, 'wait_scan', wait_for_run)
    server.scan = scan
    server.received_at = time.monotonic()
    events = []

    def next_scan(event, _bound):
        if len(events) == 1:
            scan['control/echo_sequence'] = event['feedback_sequence']
            scan.update({'control/observed/'+name: value for name, value in event['feedback'].items()})
        else:
            # The next packet echoes the same sequence with one corrupted count.
            scan['control/observed/rb100_j1_actual'] += 1
        scan['control/output_sequence'] += 1
        server.scan_count += 1

    with pytest.raises(RuntimeError, match='反馈序号 1'):
        asyncio.run(server.exchange(program, events, lambda: None, next_scan))
    first, second, failed = events
    assert first['plc_feedback_match'] is None
    assert second['feedback'] != second['plc_observed_feedback']
    assert second['plc_feedback_reference'] == first['feedback'] == second['plc_observed_feedback']
    assert second['plc_feedback_match'] is True
    assert failed['plc_echoed_sequence'] == first['feedback_sequence']
    assert failed['plc_feedback_reference'] == first['feedback']
    assert failed['plc_feedback_match'] is False


def test_exchange_stops_when_plc_link_guard_clears_armed_enables(multi_motion, monkeypatch):
    config, bound, cap, planned = multi_motion
    program = PLCGenerator(None).generate_bound_motion(config, cap, planned, opcua=True)
    server = RobotCellServer('opc.tcp://127.0.0.1:14840/robotcell', config, program, bound)
    scan = dict.fromkeys(server.outputs, 0)
    scan.update({'control/echo_mode':1, 'control/output_sequence':1})
    scan.update({'io/'+p['name']:round(math.degrees(bound.data.qpos[bound.channels[p['name']]['jnt_qposadr']])
                                      /p['deg_per_count']) for p in bound.targets})
    scan.update({'io/'+server.enable_names[cid]:1 for cid in server.active_devices})
    server.scan = scan
    server.received_at = time.monotonic()
    events = []

    async def wait_for_run(*_args):
        return scan

    def lose_link(_event, _bound):
        scan.update(dict.fromkeys(('io/'+name for name in server.enable_names.values()), 0))
        scan['control/output_sequence'] += 1
        server.scan_count += 1
        server.scan_gap_ms = 830.0

    monkeypatch.setattr(server, 'wait_scan', wait_for_run)
    with pytest.raises(TimeoutError, match='通信保护撤销使能'):
        asyncio.run(server.exchange(program, events, lambda: None, lose_link))
    moving, stopped = events
    assert moving['plc_enable'] == 1 and stopped['plc_enable'] == 0
    assert stopped['plc_scan_gap_ms'] == 830
    assert stopped['t_s'] == moving['t_s']


@pytest.mark.parametrize('multiple', [False, True])
def test_server_accepts_only_current_complete_typed_plc_scans(request, multiple):
    from asyncua import Client, ua
    if multiple:
        config, bound, cap, planned = request.getfixturevalue('multi_motion')
        prefix = 'a_'
    else:
        config = load_config()
        bound, cap = small_model(config), capability(config)
        planned, prefix = plan(cap), ''
    program = PLCGenerator(None).generate_bound_motion(config, cap, planned, opcua=True)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        endpoint = f"opc.tcp://127.0.0.1:{sock.getsockname()[1]}/robotcell"
    server = RobotCellServer(endpoint, config, program, bound)

    async def exchange():
        await server.start()
        try:
            async with Client(endpoint) as peer:
                ns = await peer.get_namespace_index(NAMESPACE)
                node = lambda address: peer.get_node(ua.NodeId(address, ns))
                var = lambda value: ua.Variant(value, ua.VariantType.Int16)
                assert await node('io/'+prefix+'rb100_j1_target').read_data_type_as_variant_type() == ua.VariantType.Int16
                assert await node('io/'+prefix+'rb100_j1_target/Address').read_value() == '%QW100'
                actual = prefix+'rb100_j1_actual'
                with pytest.raises(ua.UaStatusCodeError):
                    await node('io/'+actual).write_value(var(40))
                server.publish({actual: -23})
                assert await node('io/'+actual).read_value() == -23
                await node('control/output_sequence').write_value(var(1))
                assert server.scan is None
                output = [b['node'] for b in server.mapping if b['direction'] == 'output']
                value = dict.fromkeys(output, 0)
                value['control/output_sequence'] = 2
                await peer.write_values([node(n) for n in output], [var(value[n]) for n in output])
                assert server.scan is None
                for i in range(16):
                    word = int(program['program_hash'][4*i:4*i+4], 16)
                    value['control/identity/'+str(i)] = word if word < 32768 else word-65536
                await peer.write_values([node(n) for n in output], [var(value[n]) for n in output])
                assert server.scan == value
                timestamp = server.received_at
                await peer.write_values([node(n) for n in output], [var(value[n]) for n in output])
                assert server.received_at == timestamp
                disarmed = asyncio.create_task(server.disarm(True))
                await asyncio.sleep(0)
                tokens = await peer.read_values([node('io/'+name) for name in server.sequence_names.values()])
                assert len(set(tokens)) == 1 and tokens[0] != 0
                token = tokens[0]
                value['control/output_sequence'] = 3
                await peer.write_values([node(n) for n in output], [var(value[n]) for n in output])
                assert not disarmed.done()
                if multiple:
                    value.update({'control/output_sequence':4, list(server.echo_nodes.values())[0]:token})
                    await peer.write_values([node(n) for n in output], [var(value[n]) for n in output])
                    assert not disarmed.done()
                value.update(dict.fromkeys(server.echo_nodes.values(),token))
                value['control/output_sequence'] += 1
                await peer.write_values([node(n) for n in output], [var(value[n]) for n in output])
                await asyncio.wait_for(disarmed, 1)
        finally:
            await server.close()

    asyncio.run(exchange())


@pytest.fixture
def multi_motion(tmp_path):
    config = load_config()
    points = config['io_list']
    devices = ['robot-a', 'robot-b', 'robot-c']
    config['io_list'] = [{**p, 'name':cid[-1]+'_'+p['name'], 'component_id':cid,
                          'address':'%QW'+str(int(p['address'][3:])+offset)}
                         for cid,offset in zip(devices, (0, 100, -36)) for p in points]
    arms = [p for p in config['io_list'] if p['role']=='target']
    owners, records, bodies = {}, [], []
    for i,p in enumerate(arms):
        body = f'axis{i}'
        owners[body] = {'component_id':p['component_id']}
        records.append({**p,'body':body,'locked':False})
        bodies.append(f'<body name="{body}"><joint name="j{i}" range="-180 180" ref="{i/100}"/><geom size=".1"/></body>')
    model = mujoco.MjModel.from_xml_string('<mujoco><worldbody>'+''.join(bodies)+'</worldbody></mujoco>')
    bound = BoundModel(config, model, mujoco.MjData(model), owners, records)
    write_json(tmp_path/'body_mapping.json', {'bodies':owners})
    write_json(tmp_path/'assembly_checks.json', {'joint_records':records})
    aml = tmp_path/'input.aml'
    aml.write_text('<CAEXFile>'+''.join(f'<InternalElement ID="{cid}" Name="Arm_{cid[-1]}"/>' for cid in devices)
                   +'</CAEXFile>',encoding='utf8')
    cap = motion_capability(aml, config, bound, '同步移动 Arm_a 和 Arm_b')
    request = {'component_ids':cap['component_ids'], 'repeat':1, 'question':'', 'steps':[
        {'duration_s':1, 'hold_s':0, 'targets':[
            {'variable':'a_rb100_j1_target', 'mode':'relative', 'value_deg':1},
            {'variable':'b_rb100_j1_target', 'mode':'relative', 'value_deg':-2}]}]}
    return config, bound, cap, request


def test_manual_flange_request_reaches_cartesian_planning_without_a_saved_review(multi_motion, tmp_path, monkeypatch):
    config, bound, _, _ = multi_motion
    request = '让 Arm_a 的末端法兰触碰 Arm_b 的静止末端法兰。'
    tools = {cid: {'site': f'tcp_{cid}'} for cid in ('robot-a', 'robot-b')}
    assembly = tmp_path/'assembly_checks.json'
    write_json(assembly, {**read_json(assembly), 'robotcell_tool_frames': tools})
    write_json(tmp_path/'package_manifest.json', {
        'components': [{'id': f'robot-{label}', 'name': f'Arm_{label}', 'role': {}} for label in 'abc'],
        'resources': [], 'interfaces': [],
    })
    monkeypatch.setattr(robotcell_opcua_run, '_load_aml_bound',
                        lambda *args: (config, bound, {'aml_sha256': 'aml', 'scene_sha256': 'scene'}))
    actions = [{'kind': 'touch', 'device': 'robot-a', 'target': 'robot-b'}]

    class Author:
        def __init__(self):
            self.client = self

        def chat_completions(self, payload):
            facts = json.loads(payload['messages'][-1]['content'])
            assert facts['request'] == request
            assert facts['components'][1]['tool_frame'] == tools['robot-b']
            answer = {'status': 'ready', 'summary': '法兰接触', 'questions': [],
                      'motion_request': request, 'cartesian_actions': actions}
            return {'choices': [{'message': {'content': json.dumps(answer)}}]}

    def inspect_cartesian(scene, model, proposed, check):
        assert scene == tmp_path and model is bound
        assert robotcell_cartesian.validate_cartesian_actions(proposed, tools) == actions
        raise SceneError('reached Cartesian geometric planning')

    monkeypatch.setattr(robotcell_cartesian, 'CartesianMotion', inspect_cartesian)
    report = robotcell_opcua_run.verify_opcua_motion(
        tmp_path/'input.aml', tmp_path, tmp_path/'run', request, author_factory=lambda _: Author(),
        adapter={}, motion={}, endpoint=robotcell_opcua.ENDPOINT, runtime_web='http://127.0.0.1:18082',
        manifest=None, generate_only=True)
    assert report['motion_review']['cartesian_actions'] == actions
    assert report['stage'] == 'planning' and report['error'] == 'reached Cartesian geometric planning'


def test_multi_opcua_one_program_and_manifest_own_all_device_channels(multi_motion, tmp_path):
    config, bound, cap, request = multi_motion
    assert cap['component_ids'] == ['robot-a','robot-b']
    assert len(cap['joints']) == 18
    assert bound.channels['a_rb100_j1_target']['joint_id'] != bound.channels['b_rb100_j1_target']['joint_id']
    program = PLCGenerator(None).generate_bound_motion(config, cap, request, opcua=True)
    xml = program['xml']
    assert 'c_rb100_enable := 0;' in xml and 'c_rb100_enable := 1;' not in xml
    assert 'a_rb100_enable := 1;' in xml and 'b_rb100_enable := 1;' in xml
    assert 'a_rb100_j1_actual) - DINT#50' in xml and 'b_rb100_j1_actual) - DINT#-97' in xml
    assert 'c_rb100_feedback_seq = a_rb100_feedback_seq' in xml
    mapping = bindings(config, program)
    assert len(mapping) == 85 and len({b['slot'] for b in mapping}) == len(mapping)
    assert [b['node'] for b in mapping if b['direction']=='input'][-3:] == [
        'io/'+prefix+'_rb100_feedback_seq' for prefix in 'abc']
    assert list(program['registers']['echo_sequences']) == ['robot-a','robot-b','robot-c']
    assert program['component_ids'] == ['robot-a','robot-b']
    manifest = tmp_path/'robotcell_opcua.conf'
    write_runtime_manifest(manifest, 'opc.tcp://127.0.0.1:14840/robotcell', config, program)
    assert manifest.read_text().splitlines()[-1].endswith(' control/output_sequence')


def test_oversized_station_maps_the_requested_devices_without_changing_the_scene(multi_motion, tmp_path, monkeypatch):
    config, bound, cap, request = multi_motion
    assert robotcell_opcua.motion_point_count(config) == 85
    monkeypatch.setattr(robotcell_opcua, 'MAX_MAPPED_POINTS', 80)

    selected_config, selected_bound, selected_cap = _joint_motion_mapping(config, bound, cap, tmp_path)
    selected = set(request['component_ids'])
    assert selected_config['io_list'] == [p for p in config['io_list'] if p['component_id'] in selected]
    assert {p['component_id'] for p in selected_cap['joints']} == selected
    assert {p['component_id'] for p in cap['joints']} == {*selected, 'robot-c'}
    assert selected_bound.model is bound.model and selected_bound.data is bound.data
    assert all(channel == bound.channels[name] for name, channel in selected_bound.channels.items())

    program = PLCGenerator(None).generate_bound_motion(selected_config, selected_cap, request, opcua=True)
    nodes = bindings(selected_config, program)
    assert len(nodes) == robotcell_opcua.motion_point_count(selected_config) == 64
    omitted = {int(p['address'][3:]) for p in config['io_list'] if p['component_id'] not in selected}
    assert not omitted & ({node['slot'] for node in nodes} | {program['registers']['link_valid']})
    unreserved = PLCGenerator(None).generate_bound_motion(
        {**selected_config, 'reserved_slots':[]}, selected_cap, request, opcua=True)
    assert unreserved['registers']['mode'] in omitted
    assert unreserved['program_hash'] != program['program_hash']

    monkeypatch.setattr(robotcell_opcua, 'MAX_MAPPED_POINTS', 63)
    with pytest.raises(SceneError, match='64 个 OPC UA 点位'):
        _joint_motion_mapping(config, bound, cap, tmp_path)


def test_multi_plan_does_not_drop_a_named_device_or_accept_an_extra_one(multi_motion):
    _, _, cap, request = multi_motion
    targets = request['steps'][0]['targets']
    held = targets.pop()
    with pytest.raises(ValueError, match='omitted'):
        validate_plan(request, cap)
    targets.extend([held, {**held, 'variable':'c_rb100_j1_target'}])
    with pytest.raises(ValueError, match='outside'):
        validate_plan(request, cap)
    components = {c['id']:c for c in cap['components']}
    with pytest.raises(ValueError, match='多个'):
        resolve_devices('让 Arm 转动', components)


def test_opcua_geometry_confirmation_is_a_plc_transition_input(multi_motion):
    config, _, capability, request = multi_motion
    capability['geometry_steps'] = [0]
    program = PLCGenerator(None).generate_bound_motion(config, capability, request, opcua=True)
    match = [row for row in bindings(config, program) if row['node']=='control/geometry_ready']
    assert match == [{'direction':'input', 'slot':program['registers']['geometry_ready'],
                      'node':'control/geometry_ready'}]
    assert 'agent_motion_geometry_ready = 1 AND' in program['xml']
    assert not any(p['name']=='agent_motion_geometry_ready' for p in config['io_list'])
    capability['geometry_steps'] = [1]
    with pytest.raises(ValueError, match='checkpoints'):
        PLCGenerator(None).generate_bound_motion(config, capability, request, opcua=True)


def test_opcua_continuous_motion_uses_one_timer_and_stops_at_geometry_checkpoint(multi_motion):
    config, _, capability, request = multi_motion
    request['steps'] *= 2
    capability['geometry_steps'] = [1]
    steps = encoded_steps(request, capability, opcua=True)
    scales = {point['variable']: point['deg_per_count'] for point in capability['joints']}
    pieces, peak, rolling = build_joint_curve(steps, scales, 24, 1.)
    capability['trajectory'] = [{'last_waypoint':2, 'pieces':pieces}]

    assert rolling == 1 and 0 < peak <= 24
    name = 'a_rb100_j1_target'
    _, v, q, c = pieces[0]['coefficients'][name]
    assert (v+2*q+3*c)/pieces[0]['duration_ms'] == pytest.approx(
        pieces[1]['coefficients'][name][1]/pieces[1]['duration_ms'])
    assert pieces[1]['coefficients'][name][1] != 0
    program = PLCGenerator(None).generate_bound_motion(config, capability, request, opcua=True)
    assert len(program['steps']) == 1 and program['geometry_steps'] == [0]
    assert 'agent_motion_curve_fraction' in program['xml'] and 'agent_motion_timer1' not in program['xml']
    assert 'agent_motion_geometry_ready = 1 AND' in program['xml']

    pieces[1]['coefficients'][name][1] += 1
    pieces[1]['coefficients'][name][2] -= 1
    with pytest.raises(ValueError, match='velocity is discontinuous'):
        PLCGenerator(None).generate_bound_motion(config, capability, request, opcua=True)


@pytest.mark.parametrize('corrupt', [None, 'echo', 'actual', 'enable'])
def test_one_scanned_cycle_checks_each_device_and_holds_the_idle_device(multi_motion, monkeypatch, corrupt):
    config, bound, cap, request = multi_motion
    program = PLCGenerator(None).generate_bound_motion(config, cap, request, opcua=True)
    server = RobotCellServer('opc.tcp://127.0.0.1:14840/robotcell', config, program, bound)
    last = program['steps'][0]['to_deg']
    scan = {'control/state':0,'control/done':0,'control/echo_mode':1,'control/output_sequence':1}
    scan.update({node:0 for node in server.echo_nodes.values()})
    scan.update({'io/'+name:int(cid in server.active_devices) for cid,name in server.enable_names.items()})
    scan.update({'io/'+p['name']:round(last[p['name']]/p['deg_per_count']) for p in bound.targets})
    scan.update({'control/observed/'+name:value for name,value in bound.read_feedback().items()})
    scan['io/c_rb100_j1_target'] = 100  # An inactive device holds its exact measured initial qpos.
    idle = bound.channels['c_rb100_j1_target']['jnt_qposadr']
    initial = bound.data.qpos[idle]
    server.scan = scan
    server.received_at = time.monotonic()
    events = []

    async def wait_for_run(*_args):
        return scan

    monkeypatch.setattr(server, 'wait_scan', wait_for_run)

    def advance_scan(event, _bound):
        feedback_sequence = event['feedback_sequence']
        assert all(server.inputs['io/'+name] == feedback_sequence for name in server.sequence_names.values())
        scan.update(dict.fromkeys(server.echo_nodes.values(), feedback_sequence))
        scan.update({'control/observed/'+name:value for name,value in event['feedback'].items()})
        scan['control/output_sequence'] += 1
        server.scan_count += 1
        if len(events) == 1:
            if corrupt == 'echo':scan[server.echo_nodes['robot-b']] += 1
            if corrupt == 'actual':scan['control/observed/b_rb100_j1_actual'] += 1
            if corrupt == 'enable':scan['io/c_rb100_enable'] = 1
        if len(events) >= 4:
            scan.update({'control/state':1,'control/done':1})

    if corrupt:
        pattern = {'echo':'反馈序号不一致','actual':'PLC 实收值','enable':'设备使能与本次请求不一致'}[corrupt]
        with pytest.raises(RuntimeError, match=pattern):
            asyncio.run(server.exchange(program, events, lambda: None, advance_scan))
    else:
        assert asyncio.run(server.exchange(program, events, lambda: None, advance_scan)) >= 2
        assert math.degrees(events[-1]['qpos_rad']['a_rb100_j1_target']) == pytest.approx(1)
        assert math.degrees(events[-1]['qpos_rad']['b_rb100_j1_target']) == pytest.approx(-1.94)
        assert events[-1]['plc_echoed_sequences'] == dict.fromkeys(('robot-a','robot-b','robot-c'), 4)
    assert bound.data.qpos[idle] == initial

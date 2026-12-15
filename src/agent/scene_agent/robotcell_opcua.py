"""AML-derived OPC UA address space and scan-checked MuJoCo position exchange."""
import asyncio
from pathlib import Path
import time
from urllib.parse import quote, urlsplit
import uuid

import numpy as np

from .motion_agent import IDENTITY_WORDS, step_count, step_value
from .robotcell_io import mapping_groups, position_from_qpos, position_scale, position_unit


NAMESPACE = 'urn:308sjk:robotcell:io:1'
ENDPOINT = 'opc.tcp://127.0.0.1:14840/robotcell'
MAX_MAPPED_POINTS = 256
MOTION_CONTROLS = ('mode', 'arm', 'state', 'done', 'echo_mode', 'output_sequence')


def local_endpoint(endpoint, scheme):
    url = urlsplit(endpoint)
    if (url.scheme != scheme or url.hostname != '127.0.0.1' or not url.port
            or url.username or url.password or url.query or url.fragment
            or (scheme == 'opc.tcp' and not url.path.startswith('/'))
            or (scheme == 'http' and (url.port == 8080 or url.path not in ('', '/')))):
        raise ValueError('Use an explicit isolated loopback endpoint')


def feedback_echo_nodes(groups):
    if len(groups) == 1:
        return {next(iter(groups)): 'control/echo_sequence'}
    return {cid: 'control/echo_sequence/'+quote(cid, safe='') for cid in groups}


def motion_point_count(config):
    points = config['io_list']
    echoes = sum(p['role'] in ('actual', 'feedback_sequence') for p in points)
    return len(points) + echoes + len(MOTION_CONTROLS) + IDENTITY_WORDS


def bindings(config, program):
    """Generate the native v3 hardware mapping from AML and the emitted PLCopen."""
    r = program['registers']
    points = [p for p in config['io_list'] if p['role'] != 'feedback_sequence']
    result = [{'direction': p['dir'], 'slot': int(p['address'][3:]), 'node': 'io/'+p['name'], 'point': p}
              for p in points]
    for name in MOTION_CONTROLS[:-1]:
        result.append({'direction': 'input' if name in ('mode', 'arm') else 'output', 'slot': r[name],
                       'node': 'control/'+name})
    if 'geometry_ready' in r:
        result.append({'direction': 'input', 'slot': r['geometry_ready'], 'node':'control/geometry_ready'})
    echoes = feedback_echo_nodes(mapping_groups(config))
    echo_slots = {next(iter(echoes)): r['echo_sequence']} if len(echoes) == 1 else r['echo_sequences']
    result.extend({'direction':'output', 'slot':echo_slots[cid], 'node':node} for cid,node in echoes.items())
    result.extend({'direction':'input', 'slot':int(p['address'][3:]), 'node':'io/'+p['name'], 'point':p}
                  for p in config['io_list'] if p['role'] == 'feedback_sequence')
    result += [{'direction': 'output', 'slot': addr, 'node': 'control/observed/'+name}
               for name, addr in r['observed'].items()]
    result += [{'direction': 'output', 'slot': addr, 'node': 'control/identity/'+str(i)}
               for i, addr in enumerate(r['identity'])]
    result.append({'direction': 'output', 'slot': r['output_sequence'], 'node': 'control/output_sequence'})
    if len({b['slot'] for b in result} | {r['link_valid']}) != len(result)+1:
        raise ValueError('OpenPLC OPC UA slots overlap')
    if len(result) > MAX_MAPPED_POINTS:
        raise ValueError(f'The dedicated OpenPLC OPC UA layer supports at most {MAX_MAPPED_POINTS} mapped points '
                         f'(received {len(result)})')
    return result


def write_runtime_manifest(path, endpoint, config, program):
    """Install the mapping in the isolated v3 Web working directory before start."""
    local_endpoint(endpoint, 'opc.tcp')
    result = bindings(config, program)
    headers = [f'endpoint {endpoint}', f'namespace {NAMESPACE}', f"link_valid {program['registers']['link_valid']}"]
    rows = [f"{b['direction']} {b['slot']} {b['node']}" for b in result]
    path = Path(path)
    if path.name != 'robotcell_opcua.conf':
        raise ValueError('Expected the dedicated Runtime robotcell_opcua.conf path')
    temporary = path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        temporary.write_text('\n'.join(headers+rows)+'\n', encoding='ascii')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class RobotCellServer:
    def __init__(self, endpoint, config, program, bound):
        local_endpoint(endpoint, 'opc.tcp')
        self.endpoint, self.config, self.bound = endpoint, config, bound
        self.mapping = bindings(config, program)
        self.outputs = {b['node'] for b in self.mapping if b['direction'] == 'output'}
        self.inputs = {'control/mode': 0, 'control/arm': 0}
        if 'geometry_ready' in program['registers']:
            self.inputs['control/geometry_ready'] = 0
        self.identity = program['program_hash']
        self.scan = None
        self.scan_count = 0
        self.received_at = None
        self.scan_gap_ms = None
        groups = mapping_groups(config)
        self.sequence_names = {cid:next(p['name'] for p in group['io_list'] if p['role']=='feedback_sequence')
                               for cid,group in groups.items()}
        self.enable_names = {cid:next(p['name'] for p in group['io_list'] if p['role']=='enable')
                             for cid,group in groups.items()}
        self.echo_nodes = feedback_echo_nodes(groups)
        self.active_devices = set(program.get('component_ids', groups))
        if not self.active_devices or not self.active_devices.issubset(groups):
            raise ValueError('PLC motion scope does not match the AML devices')
        # Keep single-component callers and historical UI fields compatible.
        self.sequence = next(iter(self.sequence_names.values()))
        self.enable = next(iter(self.enable_names.values()))
        self.publish({**bound.read_feedback(), **dict.fromkeys(self.sequence_names.values(), 0)})
        self.server = None

    async def start(self):
        from asyncua import Server, ua
        from asyncua.common.callback import CallbackType
        self.ua = ua
        server = Server()
        await server.init()
        server.set_endpoint(self.endpoint)
        server.set_server_name('308sjk RobotCell Position IO')
        server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
        self.namespace = idx = await server.register_namespace(NAMESPACE)
        root = await server.nodes.objects.add_object(ua.NodeId('RobotCell', idx), 'RobotCell')
        groups = {'io': await root.add_object(ua.NodeId('IO', idx), 'IO'),
                  'control': await root.add_object(ua.NodeId('Control', idx), 'Control')}
        for b in self.mapping:
            node_id = b['node']
            group, label = node_id.split('/', 1)
            node = await groups[group].add_variable(ua.NodeId(node_id, idx), label,
                ua.Variant(self.inputs.get(node_id, 0), ua.VariantType.Int16))
            if b['direction'] == 'output':
                await node.set_writable()
            else:
                server.set_attribute_value_callback(node.nodeid, self._read_input)
            if 'point' in b:
                p = b['point']
                fields = {'Address':p['address'], 'Direction':p['dir'], 'PLCType':p['type'],
                          'Role':p['role'], 'ComponentId':p['component_id']}
                if p['role'] in ('target', 'actual'):
                    fields.update(SourceFile=p['source_file'], SourceJointId=p['source_id'],
                                  MuJoCoJoint=self.bound.channels[p['name']]['joint_name'])
                    scale_prop = 'MillimetersPerCount' if position_unit(p) == 'mm' else 'DegreesPerCount'
                    fields[scale_prop] = float(position_scale(p))
                for field, value in fields.items():
                    await node.add_property(ua.NodeId(node_id+'/'+field, idx), field, value)
        server.subscribe_server_callback(CallbackType.PostWrite, self._capture_scan)
        await server.start()
        self.server = server

    def _read_input(self, node_id, _attribute):
        return self.ua.DataValue(self.ua.Variant(self.inputs[node_id.Identifier], self.ua.VariantType.Int16))

    def _capture_scan(self, event, _service):
        if not event.is_external:
            return
        writes = event.request_params.NodesToWrite
        if (len(writes) != len(self.outputs) or any(not result.is_good() for result in event.response_params)
                or writes[-1].NodeId.Identifier != 'control/output_sequence'):
            return
        scan = {}
        for entry in writes:
            variant = entry.Value.Value
            if (entry.NodeId.NamespaceIndex != self.namespace or entry.AttributeId != self.ua.AttributeIds.Value
                    or variant is None or variant.VariantType != self.ua.VariantType.Int16
                    or type(variant.Value) is not int):
                return
            scan[entry.NodeId.Identifier] = variant.Value
        if set(scan) != self.outputs or not 1 <= scan['control/output_sequence'] <= 32767:
            return
        identity = ''.join(f"{scan['control/identity/'+str(i)] & 65535:04x}" for i in range(16))
        if identity != self.identity:
            return
        if self.scan and scan['control/output_sequence'] == self.scan['control/output_sequence']:
            return
        received = time.monotonic()
        if self.received_at is not None:
            self.scan_gap_ms = round((received-self.received_at)*1000, 1)
        self.scan = scan
        self.scan_count += 1
        self.received_at = received

    def request(self, armed):
        self.inputs = {**self.inputs, 'control/mode': int(armed), 'control/arm': int(armed)}

    def publish(self, feedback):
        self.inputs = {**self.inputs, **{'io/'+k: v for k,v in feedback.items()}}

    def scan_enables(self, scan):
        return {cid:scan['io/'+name] for cid,name in self.enable_names.items()}

    def scan_echoes(self, scan):
        return {cid:scan[node] for cid,node in self.echo_nodes.items()}

    async def wait_scan(self, predicate, check, timeout):
        deadline = time.monotonic()+timeout
        while True:
            check()
            if self.scan and time.monotonic()-self.received_at <= self.config['adapter']['command_timeout_s']:
                if predicate(self.scan):
                    return self.scan
            if time.monotonic() >= deadline:
                raise TimeoutError('OpenPLC OPC UA scan acknowledgement timed out')
            await asyncio.sleep(.01)

    async def exchange(self, program, events, check, frame=None, cartesian=None, transfer=None):
        observer = cartesian or transfer
        dt = 1/self.config['adapter']['cycle_hz']
        bound = self.bound
        baseline = bound.data.qpos.copy()
        selected = {c['jnt_qposadr'] for c in bound.channels.values()}
        unbound = [i for i in range(bound.model.nq) if i not in selected]
        inactive = [bound.channels[p['name']]['jnt_qposadr'] for p in bound.targets
                    if p['component_id'] not in self.active_devices]
        actual_names = {(p['component_id'], p['source_file'], p['source_id']):p['name'] for p in bound.feedback}
        expected_enables = {cid:int(cid in self.active_devices) for cid in self.enable_names}
        await self.wait_scan(lambda s: not any(self.scan_enables(s).values()) and s['control/echo_mode'] == 0, check, 12)
        seq, feedback_history, confirmed = 0, {}, set()
        geometry_history = {}
        self.request(True)
        await self.wait_scan(lambda s: self.scan_enables(s) == expected_enables and s['control/echo_mode'] == 1, check, 5)
        deadline = time.monotonic()+sum(s['duration_s']+s['hold_s'] for s in program['steps'])*3+15
        previous_state = 0
        previous_echo = 0
        processed_scan = -1
        while True:
            check()
            tick = time.monotonic()
            if tick > deadline:
                raise TimeoutError('PLC motion timed out')
            if tick-self.received_at > self.config['adapter']['command_timeout_s']:
                raise TimeoutError('OPC UA PLC scan expired; MuJoCo held')
            if self.scan_count == processed_scan:
                bound.hold()
                await asyncio.sleep(.01)
                continue
            processed_scan = self.scan_count
            scan = self.scan
            targets = {p['name']: scan['io/'+p['name']] for p in bound.targets}
            enables = self.scan_enables(scan)
            echoes = self.scan_echoes(scan)
            consistent_echo = len(set(echoes.values())) == 1
            echoed_seq = next(iter(echoes.values())) if consistent_echo else None
            observed = {p['name']: scan['control/observed/'+p['name']] for p in bound.feedback}
            # The PLC returns a previously published position and its sequence.
            # The new MuJoCo sample below gets its own sequence.
            prior = feedback_history.get(echoed_seq)
            state = scan['control/state']
            observation = {'state': state, 'targets_counts': targets,
                           'plc_scan_sequence': scan['control/output_sequence'],
                           'plc_scan_gap_ms': self.scan_gap_ms,
                           'plc_enable': (next(iter(enables.values())) if len(enables)==1
                                          else int(enables == expected_enables)),
                           'plc_echoed_mode': scan['control/echo_mode'],
                           'plc_echoed_sequence': echoed_seq, 'plc_observed_feedback': observed,
                           'plc_feedback_reference': prior,
                           'plc_feedback_match': observed == prior if prior is not None else None}
            if len(enables) > 1:
                observation.update(plc_enables=enables, plc_echoed_sequences=echoes)
            stopped = enables != expected_enables or observation['plc_echoed_mode'] != 1
            if stopped or not consistent_echo or observation['plc_feedback_match'] is False:
                events.append({**observation, 't_s': float(bound.data.time), 'feedback_sequence': seq,
                               'feedback': bound.read_feedback(), 'matched_feedback': observation['plc_feedback_match'] is True})
                if stopped:
                    # The model sends mode and arm together. An armed mode
                    # echoed with every enable cleared is the PLC link guard.
                    if observation['plc_echoed_mode'] == 1 and not any(enables.values()):
                        raise TimeoutError('OPC UA 通信中断，PLC 已按通信保护撤销使能，仿真已保持在最后位置。')
                    if len(enables) > 1:
                        raise RuntimeError('PLC 设备使能与本次请求不一致，仿真已保持在最后位置。')
                    raise RuntimeError('PLC 在运动中撤销了使能，仿真已保持在最后位置。')
                if not consistent_echo:
                    raise RuntimeError('PLC 各设备的反馈序号不一致，仿真已保持在最后位置。')
                raise RuntimeError(f'反馈序号 {echoed_seq} 的 PLC 实收值与 MuJoCo 发出值不一致。')
            if prior is not None:
                confirmed.add(echoed_seq)
            if state != previous_state:
                if state != previous_state+1 or state > len(program['steps']) or prior is None:
                    raise RuntimeError('PLC skipped a motion step or advanced without acknowledged feedback')
                step = program['steps'][state-1]
                expected = {p['name']: step_count(step, 'to', p) for p in bound.targets}
                if any(abs(expected[p['name']]-observed[actual_names[p['component_id'], p['source_file'], p['source_id']]]) > 1
                       for p in bound.targets):
                    raise RuntimeError('PLC moved to the next step before the requested position was reached')
                if state-1 in program.get('geometry_steps', []):
                    checkpoint = geometry_history.get(echoed_seq)
                    if not checkpoint or checkpoint['state'] != state-1 or not checkpoint['reached']:
                        raise RuntimeError('PLC 进入下一步前未收到对应的工艺几何确认。')
                    observer.checkpoints.append({**checkpoint, 'plc_feedback_sequence': echoed_seq})
                previous_state = state
            options = {'coordinated': True} if cartesian else {}
            feedback = bound.advance(targets, dt, enabled=self.active_devices, **options)
            if not np.array_equal(baseline[unbound], bound.data.qpos[unbound]):
                raise RuntimeError('Unbound MuJoCo joint moved')
            if not np.array_equal(baseline[inactive], bound.data.qpos[inactive]):
                raise RuntimeError('An inactive device moved')
            seq = seq % 32767+1
            feedback_history[seq] = feedback
            if observer:
                measurement = observer.observe(state)
                geometry_history[seq] = {**measurement, 'state': state} if measurement else None
                valid = state in program['geometry_steps'] and measurement and measurement['reached']
                self.inputs['control/geometry_ready'] = state+1 if valid else 0
                if measurement:
                    observation['cartesian' if cartesian else 'transfer'] = measurement
            self.publish({**feedback, **dict.fromkeys(self.sequence_names.values(), seq)})
            pose = {name: float(bound.data.qpos[c['jnt_qposadr']]) for name,c in bound.channels.items() if name in targets}
            rotary_pose, linear_pose = {}, {}
            for point in bound.targets:
                name = point['name']
                (linear_pose if position_unit(point) == 'mm' else rotary_pose)[name] = pose[name]
            if linear_pose:
                observation['qpos_m'] = linear_pose
            events.append({**observation, 't_s': float(bound.data.time), 'qpos_rad': rotary_pose,
                           'feedback': feedback, 'feedback_sequence': seq, 'matched_feedback': prior is not None})
            if frame:
                frame(events[-1], bound)
            if scan['control/done'] == 1 and state == len(program['steps']) and prior and echoed_seq != previous_echo:
                final = program['steps'][-1]
                if any(abs(position_from_qpos(pose[p['name']], position_unit(p))-step_value(final, 'to', p))
                       > position_scale(p)*1.1 for p in bound.targets):
                    raise RuntimeError('PLC completion differs from final MuJoCo position')
                if len(confirmed) < 2:
                    raise RuntimeError('No closed-loop position samples were observed')
                return len(confirmed)
            previous_echo = echoed_seq
            await asyncio.sleep(max(0, dt-(time.monotonic()-tick)))

    async def disarm(self, require_scan):
        before = self.scan_count
        self.request(False)
        if 'control/geometry_ready' in self.inputs:
            self.inputs['control/geometry_ready'] = 0
        token = self.inputs['io/'+self.sequence] % 32767 + 1
        self.publish(dict.fromkeys(self.sequence_names.values(),token))
        self.bound.hold()
        if require_scan:
            await self.wait_scan(lambda s: self.scan_count > before and s['control/echo_mode'] == 0
                                 and not any(self.scan_enables(s).values())
                                 and all(sequence==token for sequence in self.scan_echoes(s).values()),
                                 lambda: None, 3)

    async def close(self):
        if self.server:
            await self.server.stop()

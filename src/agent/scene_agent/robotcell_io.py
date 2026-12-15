"""Independent RobotCell IO experiment: PLC holding registers <-> MuJoCo qpos.

The generated PLCopen harness is the PLC source. Only the test driver writes
staging registers; the bridge reads PLC outputs and publishes model feedback.
This is position preview, not a torque controller or production acceptance.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time
from types import SimpleNamespace
from urllib.parse import urlparse

import mujoco
import numpy as np

from .plc_test import PlcTestTransport, save_harness


DEFAULT_PROFILE = Path(__file__).resolve().parents[3] / 'examples/robotcell/010RB_100.io.json'
MODEL_IO_TEXT = '308sjk_robotcell_position_io'
MODEL_IO_REPORT = 'robotcell_io_bindings.json'
DEFAULT_MAX_SPEED_MM_S = 250.0


def position_unit(point):
    return 'mm' if 'mm_per_count' in point else 'deg'


def position_scale(point):
    return point[position_unit(point) + '_per_count']


def position_from_qpos(value, unit):
    return value * 1000. if unit == 'mm' else math.degrees(value)


def position_to_qpos(value, unit):
    return value / 1000. if unit == 'mm' else math.radians(value)


def position_speed(motion, unit):
    return motion.get('max_speed_mm_s', DEFAULT_MAX_SPEED_MM_S) if unit == 'mm' else motion['max_speed_deg_s']


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def config_paths(profile=DEFAULT_PROFILE, adapter=None, motion=None):
    profile = Path(profile).resolve()
    base = profile.name.removesuffix('.io.json')
    return (profile, Path(adapter).resolve() if adapter else profile.with_name(base + '.adapter.json'),
            Path(motion).resolve() if motion else profile.with_name(base + '.motion.json'))


def component_id(config):
    ids = {p.get('component_id') for p in config['io_list']}
    if len(ids) != 1 or not all(isinstance(v, str) and v.strip() for v in ids):
        raise ValueError('Expected one device ID shared by all PLC variables')
    return next(iter(ids))


def mapping_groups(config):
    groups = {}
    for point in config['io_list']:
        groups.setdefault(point['component_id'], {'io_list': []})['io_list'].append(point)
    return groups


def validate_mapping(config, *, allow_multiple=False):
    if not isinstance(config.get('io_list'), list) or not config['io_list']:
        raise ValueError('Expected a nonempty PLC variable mapping list')
    if not allow_multiple:
        component_id(config)
    names, addresses, bindings = set(), set(), {}
    roles = {}
    for p in config['io_list']:
        device = p.get('component_id')
        if not isinstance(device, str) or not device.strip():
            raise ValueError('Invalid IO device ID')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', p['name']) or p['name'].lower() in names:
            raise ValueError('Duplicate/invalid IO name')
        names.add(p['name'].lower())
        if p['type'] != 'INT' or not re.fullmatch(r'%QW\d+', p['address']):
            raise ValueError('Expected INT in OpenPLC holding-register area %QW')
        address = int(p['address'][3:])
        if address in addresses or address == 20 or not 0 <= address < 1024:
            raise ValueError('Duplicate/reserved/out-of-range IO address')
        addresses.add(address)
        role = p['role']
        if role not in ('target', 'actual', 'enable', 'feedback_sequence'):
            raise ValueError('Unknown IO role')
        if p['dir'] != ('output' if role in ('target', 'enable') else 'input'):
            raise ValueError('IO direction is from PLC perspective')
        roles.setdefault(device, []).append(role)
        allowed = {'name', 'role', 'dir', 'type', 'address', 'component_id'}
        if role in ('target', 'actual'):
            if ('mm_per_count' in p) == ('deg_per_count' in p):
                raise ValueError('Expected one joint position scale')
            unit = position_unit(p)
            if unit == 'mm' and not allow_multiple:
                raise ValueError('Linear-axis IO requires the RobotCell OPC UA station')
            allowed.update(('source_file', 'source_id', unit + '_per_count'))
            key = (p['component_id'], p['source_file'], p['source_id'])
            if not all(isinstance(k, str) and k for k in key):
                raise ValueError('Invalid device/source joint')
            scale = position_scale(p)
            if type(scale) not in (int, float) or not math.isfinite(scale) or scale <= 0:
                raise ValueError('Invalid joint position scale')
            if role in bindings.setdefault(key, {}):
                raise ValueError('Duplicate joint binding')
            bindings[key][role] = p
        if set(p) != allowed:
            raise ValueError('Unexpected/missing PLC mapping fields: ' + p['name'])
    for device_roles in roles.values():
        if (device_roles.count('enable') != 1 or device_roles.count('feedback_sequence') != 1
                or 'target' not in device_roles or 'actual' not in device_roles):
            raise ValueError('Expected enable, feedback_sequence and paired joints for each device')
    for pair in bindings.values():
        if set(pair) != {'target', 'actual'}:
            raise ValueError('Each joint needs target and actual IO')
        target, actual = pair['target'], pair['actual']
        if position_unit(target) != position_unit(actual) or position_scale(target) != position_scale(actual):
            raise ValueError('Target and feedback encoding must match')
    return config


def validate(config, *, allow_multiple=False):
    validate_mapping(config, allow_multiple=allow_multiple)
    adapter, motion = config['adapter'], config['motion']
    if set(adapter) != {'cycle_hz', 'command_timeout_s', 'scene_dir', 'runtime'}:
        raise ValueError('Invalid adapter settings fields')
    if not {'max_speed_deg_s'} <= set(motion) <= {'max_speed_deg_s', 'max_speed_mm_s'}:
        raise ValueError('Invalid model motion settings fields')
    rates = {'cycle_hz': adapter['cycle_hz'], 'command_timeout_s': adapter['command_timeout_s'], **motion}
    for key, value in rates.items():
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError('Invalid ' + key)
    runtime = adapter['runtime']
    if set(runtime) != {'host', 'port', 'web_url'} or not isinstance(runtime['host'], str) or not runtime['host'].strip():
        raise ValueError('Invalid Runtime connection')
    if type(runtime['port']) is not int or not 1 <= runtime['port'] <= 65535:
        raise ValueError('Invalid Runtime port')
    url = urlparse(runtime['web_url'])
    if url.scheme not in ('http', 'https') or not url.hostname:
        raise ValueError('Invalid Runtime Web URL')
    if not isinstance(adapter['scene_dir'], str) or not adapter['scene_dir'].strip():
        raise ValueError('Invalid scene directory')
    return config


def load_config(profile=DEFAULT_PROFILE, adapter=None, motion=None):
    profile, adapter_path, motion_path = config_paths(profile, adapter, motion)
    mapping = read_json(profile)
    if not isinstance(mapping, dict) or set(mapping) != {'io_list'}:
        raise ValueError('IO file must contain only io_list')
    settings = read_json(adapter_path)
    config = validate({'io_list': mapping['io_list'], 'adapter': settings, 'motion': read_json(motion_path)})
    # Relative scene paths belong to the adapter file, independent of the IO file location.
    settings['scene_dir'] = str((adapter_path.parent / settings['scene_dir']).resolve())
    return config


def harness_ir(config, *, allow_multiple=False):
    validate_mapping(config, allow_multiple=allow_multiple)
    # Identity describes wiring/encoding only, never connection or motion settings.
    # Zero is the disabled harness startup value, not a model joint initial pose.
    points = [{**p, 'initial': 0, 'range': [0, 1] if p['role'] == 'enable' else
               [0, 32767] if p['role'] == 'feedback_sequence' else [-32768, 32767]}
              for p in config['io_list']]
    return {'source': {'io_list': config['io_list']}, 'io': points}


class BoundModel:
    def __init__(self, config, model, data, owners, records):
        self.config = validate(config, allow_multiple=True)
        self.model, self.data = model, data
        self.channels = self.resolve_channels(config, model, owners, records)
        self.targets = [{**p, 'range': self.channels[p['name']]['range_counts']}
                        for p in config['io_list'] if p['role'] == 'target']
        self.feedback = [p for p in config['io_list'] if p['role'] == 'actual']

    @staticmethod
    def resolve_channels(mapping, model, owners, records):
        """Resolve source IDs against the compiled model, independent of adapter settings."""
        validate_mapping(mapping, allow_multiple=True)
        channels = {}
        resolved = set()
        for p in mapping['io_list']:
            if p['role'] not in ('target', 'actual'):
                continue
            b = p
            matches = [r for r in records if not r.get('locked')
                       and r.get('source_file') == b['source_file']
                       and r.get('source_id') == b['source_id']
                       and owners.get(r.get('body'), {}).get('component_id') == b['component_id']]
            if len(matches) != 1:
                raise ValueError('Missing/ambiguous source joint: ' + p['name'])
            record = matches[0]
            bid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, record['body'])
            if bid < 0 or model.body_jntnum[bid] != 1:
                raise ValueError('Missing/ambiguous MuJoCo joint: ' + p['name'])
            jid = int(model.body_jntadr[bid])
            unit = position_unit(p)
            kind = mujoco.mjtJoint.mjJNT_SLIDE if unit == 'mm' else mujoco.mjtJoint.mjJNT_HINGE
            if model.jnt_type[jid] != kind or not model.jnt_limited[jid]:
                raise ValueError('Expected a limited joint with matching position units: ' + p['name'])
            qadr, dadr = int(model.jnt_qposadr[jid]), int(model.jnt_dofadr[jid])
            limits = model.jnt_range[jid] * 1000. if unit == 'mm' else np.degrees(model.jnt_range[jid])
            scale = position_scale(p)
            counts = [math.ceil(limits[0] / scale - 1e-7), math.floor(limits[1] / scale + 1e-7)]
            if not -32768 <= counts[0] <= counts[1] <= 32767:
                raise ValueError('Model joint range exceeds signed INT16 encoding')
            if p['role'] == 'target':
                if jid in resolved:
                    raise ValueError('Different bindings resolve to the same joint')
                resolved.add(jid)
            channels[p['name']] = {'joint_id': jid, 'jnt_qposadr': qadr, 'jnt_dofadr': dadr,
                'joint_name': mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_JOINT, jid),
                'body': record['body'], 'range_' + unit: limits.tolist(), 'range_counts': counts}
        return channels

    @classmethod
    def load(cls, config, folder):
        folder = Path(folder).resolve()
        model = mujoco.MjModel.from_xml_path(str(folder / 'scene.xml'))
        data = mujoco.MjData(model)
        mujoco.mj_kinematics(model, data)
        return cls(config, model, data, read_json(folder / 'body_mapping.json')['bodies'],
                   read_json(folder / 'assembly_checks.json')['joint_records'])

    def hold(self):
        for p in self.targets:
            self.data.qvel[self.channels[p['name']]['jnt_dofadr']] = 0

    def advance(self, values, dt, enabled, *, coordinated=False):
        if not math.isfinite(dt) or not 0 < dt <= 1 / self.config['adapter']['cycle_hz'] * 1.01:
            raise ValueError('Invalid cycle interval')
        self.hold()
        if enabled:
            targets = self.targets if enabled is True else [p for p in self.targets if p['component_id'] in enabled]
            # Validate the whole command before changing any joint.
            for p in targets:
                value = values[p['name']]
                if type(value) is not int or not p['range'][0] <= value <= p['range'][1]:
                    raise ValueError('Target outside joint range: ' + p['name'])
            changes = []
            for p in targets:
                c = self.channels[p['name']]
                unit = position_unit(p)
                target = position_to_qpos(values[p['name']] * position_scale(p), unit)
                step = position_to_qpos(position_speed(self.config['motion'], unit), unit) * dt
                old = float(self.data.qpos[c['jnt_qposadr']])
                changes.append((c, old, target-old, step))
            ratio = min((step / abs(delta) for _, _, delta, step in changes if abs(delta) > step),
                        default=1.) if coordinated else 1.
            for c, old, delta, step in changes:
                new = old + min(step, max(-step, delta*ratio))
                self.data.qpos[c['jnt_qposadr']] = new
                self.data.qvel[c['jnt_dofadr']] = (new - old) / dt
        self.data.time += dt
        mujoco.mj_kinematics(self.model, self.data)
        return self.read_feedback()

    def read_feedback(self):
        return {p['name']: round(position_from_qpos(float(self.data.qpos[self.channels[p['name']]['jnt_qposadr']]),
                                                  position_unit(p)) / position_scale(p)) for p in self.feedback}


def compiled_position_io(model):
    """Read the AML declarations that survived MuJoCo compilation."""
    ident = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_TEXT, MODEL_IO_TEXT)
    if ident < 0:
        raise ValueError('MuJoCo model has no RobotCell position IO metadata')
    start = int(model.text_adr[ident])
    size = int(model.text_size[ident])
    return json.loads(model.text_data[start:start + size].rstrip(b'\0').decode('utf-8'))


def load_aml_config(aml_path, scene_dir, *, adapter, motion):
    """Read position IO only from the exact AML snapshot compiled into this scene."""
    from .robotcell_aml import read_position_io

    aml, folder = Path(aml_path).resolve(), Path(scene_dir).resolve()
    source_sha = hashlib.sha256(aml.read_bytes()).hexdigest()
    mapping = read_position_io(aml)
    if not mapping:
        raise ValueError('AML has no embedded RobotCell position IO declarations')
    package = read_json(folder / 'package_manifest.json')
    assembly = read_json(folder / 'assembly_checks.json')
    if (package.get('schema_validation', {}).get('status') != 'passed'
            or assembly.get('compiled') is not True or assembly.get('structural_checks_passed') is not True):
        raise ValueError('CAEX XSD and native MuJoCo assembly checks must pass before RobotCell verification')
    report = read_json(folder / MODEL_IO_REPORT)
    scene_sha = hashlib.sha256((folder / 'scene.xml').read_bytes()).hexdigest()
    if (report.get('status') != 'bound' or report.get('aml_sha256') != source_sha
            or report.get('scene_sha256') != scene_sha or report.get('io_list') != mapping['io_list']):
        raise ValueError('Embedded AML declarations do not match the assembled model')
    return validate({**mapping, 'adapter': {**adapter, 'scene_dir': str(folder)}, 'motion': dict(motion)},
                    allow_multiple=True)


class Bridge:
    """One connection, one model owner; no direct writes to PLC output channels."""
    def __init__(self, config, bound, client, clock=time.monotonic):
        self.config, self.bound, self.clock = config, bound, clock
        self.wire = PlcTestTransport(harness_ir(config), client)
        self.contract = self.wire.contract
        self.enable = next(p for p in config['io_list'] if p['role'] == 'enable')
        self.sequence = next(p for p in config['io_list'] if p['role'] == 'feedback_sequence')
        self.last_sequence, self.last_command, self.feedback_sequence = None, clock(), 0

    def stamp(self):
        return tuple(self.wire.read_word(self.contract[k]) for k in ('request', 'commit', 'ack'))

    def cycle(self):
        try:
            self.wire.verify()
            before = self.stamp()
            values = {p['name']: self.wire.read_point(p) for p in self.config['io_list'] if p['dir'] == 'output'}
            after = self.stamp()
            if before != after or len(set(before)) != 1:
                raise RuntimeError('PLC command is not scan-acknowledged')
            now = self.clock()
            if before[0] != self.last_sequence:
                self.last_sequence, self.last_command = before[0], now
            if now - self.last_command > self.config['adapter']['command_timeout_s']:
                raise TimeoutError('PLC command heartbeat expired; model held')
            enabled = values[self.enable['name']]
            if enabled not in (0, 1):
                raise ValueError('Invalid enable value')
            feedback = self.bound.advance(values, 1 / self.config['adapter']['cycle_hz'], bool(enabled))
            self.feedback_sequence = self.feedback_sequence % 32767 + 1
            feedback[self.sequence['name']] = self.feedback_sequence
            # Sequence is published last. The PLC copies inputs into separate
            # observed slots, allowing tests to prove a PLC scan consumed them.
            for p in self.config['io_list']:
                if p['role'] == 'actual':
                    self.wire.write_word(int(p['address'][3:]), feedback[p['name']])
            self.wire.write_word(int(self.sequence['address'][3:]), self.feedback_sequence)
            return {'command_sequence': before[0], 'outputs': values, 'feedback': feedback,
                    'qpos_rad': {p['name']: float(self.bound.data.qpos[self.bound.channels[p['name']]['jnt_qposadr']])
                                 for p in self.bound.targets}}
        except BaseException:
            self.bound.hold()
            raise


class TestDriver:
    """External test stimuli enter staging; the PLC program owns actual outputs."""
    __test__ = False

    def __init__(self, config, client):
        self.wire = PlcTestTransport(harness_ir(config), client)
        self.values = dict(self.wire.outputs)

    def command(self, updates, timeout=3):
        self.wire.verify()
        for name, value in updates.items():
            p = self.wire.points[name]
            if p['dir'] != 'output' or type(value) is not int or not p['range'][0] <= value <= p['range'][1]:
                raise ValueError('Invalid test command')
        self.values.update(updates)
        seq = self.wire.read_word(self.wire.contract['ack']) % 65535 + 1
        self.wire.write_word(self.wire.contract['request'], seq)
        for name, value in self.values.items():
            self.wire.write_word(self.wire.contract['staging'][name], value)
        self.wire.write_word(self.wire.contract['commit'], seq)
        self.wait(lambda: self.wire.read_word(self.wire.contract['ack']) == seq, timeout)

    @staticmethod
    def wait(predicate, timeout):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                raise TimeoutError('PLC scan acknowledgement timed out')
            time.sleep(.002)

    def observed(self, expected, timeout=3):
        def matches():
            return all(self.wire.read_word(self.wire.contract['observed'][name]) == value & 65535
                       for name, value in expected.items())
        self.wait(matches, timeout)
        return dict(expected)


def exercise(config, bound, bridge, driver, *, cancelled=None, trace=None):
    check = cancelled or (lambda: None)
    initial = {p['name']: round(math.degrees(bound.data.qpos[bound.channels[p['name']]['jnt_qposadr']])
                               / p['deg_per_count']) for p in bound.targets}
    baseline = bound.data.qpos.copy()
    selected = {c['jnt_qposadr'] for c in bound.channels.values()}
    untouched = [i for i in range(bound.model.nq) if i not in selected]
    events = [] if trace is None else trace
    def sample(label):
        check()
        started = time.monotonic()
        event = bridge.cycle()
        event['plc_observed_inputs'] = driver.observed(event['feedback'])
        event['case'] = label
        if not np.array_equal(bound.data.qpos[untouched], baseline[untouched]):
            raise AssertionError('Unbound joint moved')
        events.append(event)
        time.sleep(max(0, 1 / config['adapter']['cycle_hz'] - (time.monotonic() - started)))
        return event
    try:
        check()
        driver.command({**initial, bridge.enable['name']: 0})
        sample('disabled')
        if not np.array_equal(bound.data.qpos, baseline):
            raise AssertionError('Disabled model moved')
        for direction in (1, -1, 0):
            check()
            targets = {p['name']: max(p['range'][0], min(p['range'][1], initial[p['name']]
                       + direction * (1 if i % 2 else -1) * round(3 / p['deg_per_count'])))
                       for i, p in enumerate(bound.targets)}
            driver.command({**targets, bridge.enable['name']: 1})
            start = heartbeat = time.monotonic()
            while True:
                if time.monotonic() - heartbeat >= config['adapter']['command_timeout_s'] / 3:
                    driver.command({})
                    heartbeat = time.monotonic()
                event = sample('move_' + str(direction))
                if event['outputs'] != {**targets, bridge.enable['name']: 1}:
                    raise AssertionError('PLC output differs from staging command')
                if all(abs(event['qpos_rad'][p['name']] - math.radians(targets[p['name']] * p['deg_per_count'])) < 1e-9
                       for p in bound.targets):
                    break
                if time.monotonic() - start > 10:
                    raise TimeoutError('Joint failed to reach target')
    finally:
        bound.hold()
        driver.command({bridge.enable['name']: 0})
        if bridge.wire.read_point(bridge.enable) != 0:
            raise RuntimeError('PLC disable was not confirmed')
    return {'status': 'passed', 'mode': 'kinematic_position_io', 'channels': bound.channels,
            'events': events, 'unbound_qpos_unchanged': True, 'enable_cleared': True}


class _ScanSubstitute:
    """In-memory test harness emulation. No OpenPLC or Modbus TCP is contacted."""

    def __init__(self, contract):
        self.contract = contract
        self.words = [0] * 1024
        identity = contract['identity_sha256']
        for index, address in enumerate(contract['identity']):
            self.words[address] = int(identity[4 * index:4 * (index + 1)], 16)

    def read_holding_registers(self, address, count=1):
        return SimpleNamespace(registers=self.words[address:address + count], isError=lambda: False)

    def write_register(self, address, value):
        self.words[address] = value
        contract = self.contract
        if self.words[contract['request']] == self.words[contract['commit']]:
            for point in contract['io']:
                register = int(point['address'][3:])
                if point['dir'] == 'output':
                    self.words[register] = self.words[contract['staging'][point['name']]]
                else:
                    self.words[contract['observed'][point['name']]] = self.words[register]
            self.words[contract['ack']] = self.words[contract['commit']]
        return SimpleNamespace(isError=lambda: False)

    def close(self):
        pass


def _connect_runtime(runtime):
    from pymodbus.client import ModbusTcpClient

    peer = ModbusTcpClient(runtime['host'], port=runtime['port'], timeout=1, retries=0)
    if not peer.connect():
        peer.close()
        raise ConnectionError('Dedicated OpenPLC Modbus endpoint is unavailable')
    return peer


def _deploy_test(xml_path, config, directory, check):
    from src.pipeline.openplc_client import OpenPLCClient
    from src.pipeline.xml2st import convert

    runtime = config['adapter']['runtime']
    url = urlparse(runtime['web_url'])
    if (url.port in (None, 8080) or runtime['port'] == 502
            or runtime['web_url'].rstrip('/') == os.environ.get('OPENPLC_URL', '').rstrip('/')):
        raise ValueError('Use an isolated OpenPLC Runtime instead of the shared deployment ports')
    loopback = {'localhost', '127.0.0.1', '::1'}
    host = runtime['host'].strip().lower()
    if host != url.hostname and not {host, url.hostname} <= loopback:
        raise ValueError('OpenPLC Web and Modbus must refer to the same isolated host')
    ok, st, problems = convert(xml_path)
    if not ok:
        raise ValueError(f'PLCopen XML validation failed: {problems}')
    client = OpenPLCClient(runtime['web_url'], username=os.environ.get('OPENPLC_USERNAME', 'openplc'),
                           password=os.environ.get('OPENPLC_PASSWORD', 'openplc'), timeout=5)
    deployment = {'status': 'failed', 'web_url': runtime['web_url'],
                  'xml_sha256': hashlib.sha256(xml_path.read_bytes()).hexdigest()}
    try:
        check()
        client.login()
        state = client.status()
        if state == 'RUNNING':
            peer = _connect_runtime(runtime)
            try:
                existing = PlcTestTransport(harness_ir(config), peer)
                enable = next(p for p in config['io_list'] if p['role'] == 'enable')
                if existing.read_point(enable) != 0:
                    raise RuntimeError('Dedicated OpenPLC still has motion enabled')
            finally:
                peer.close()
            state = client.stop()
        if state != 'STOPPED':
            raise RuntimeError('Dedicated OpenPLC Runtime is not ready to upload: ' + state)
        check()
        deployment['program'] = client.upload_and_compile(st, 'robotcell_aml_io_test')
        deadline = time.monotonic() + 180
        while True:
            check()
            compilation = client.compile_status()
            if compilation in ('SUCCESS', 'FAILED'):
                break
            if time.monotonic() >= deadline:
                raise TimeoutError('matiec compilation timed out')
            time.sleep(.5)
        (directory / 'compilation.log').write_text(client._request('GET', '/compilation-logs').text, encoding='utf-8')
        deployment['matiec_compiled'] = compilation == 'SUCCESS'
        if compilation != 'SUCCESS':
            raise RuntimeError('matiec compilation failed; see compilation.log')
        check()
        deployment['runtime_status'] = client.start()
        if deployment['runtime_status'] != 'RUNNING':
            raise RuntimeError('Dedicated OpenPLC Runtime did not start')
        deployment['status'] = 'deployed'
    except Exception as exc:
        deployment['error'] = str(exc)
        raise
    finally:
        client.session.close()
        write_json(directory / 'deployment.json', deployment)


def _load_aml_bound(aml_path, scene_dir, adapter, motion):
    config = load_aml_config(aml_path, scene_dir, adapter=adapter, motion=motion)
    folder = Path(config['adapter']['scene_dir'])
    expected = read_json(folder / MODEL_IO_REPORT)
    bound = BoundModel.load(config, folder)
    metadata = compiled_position_io(bound.model)
    if (metadata.get('io_list') != config['io_list'] or metadata.get('aml_sha256') != expected['aml_sha256']
            or bound.channels != expected['channels']):
        raise ValueError('Compiled MuJoCo position IO does not match the AML binding audit')
    return config, bound, expected


def verify_robotcell(aml_path, scene_dir, output, *, adapter, motion, offline=False, cancelled=None, progress=None):
    """Verify the AML binding with native GC, with an explicit offline or OpenPLC mode."""
    from ..generation_control import GenerationCancelled
    from .plc_preview import _lease_lock, _leases

    check = cancelled or (lambda: None)
    note = progress or (lambda _message: None)
    directory = Path(output).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    report = {'status': 'failed', 'mode': 'modbus_scan_substitute' if offline else 'openplc_modbus',
              'transport': 'in_memory' if offline else 'modbus_tcp',
              'openplc_verified': False, 'scope': 'kinematic_position_io', 'stage': 'binding', 'events': []}
    lease_owner, endpoint, peer = object(), None, None
    try:
        check()
        if offline:
            # BoundModel shares the online adapter schema, but the substitute
            # performs no network activity and needs no runtime selection.
            adapter = {**adapter, 'runtime': {'host': '127.0.0.1', 'port': 1502,
                                              'web_url': 'http://127.0.0.1:8081'}}
        config, bound, audit = _load_aml_bound(aml_path, scene_dir, adapter, motion)
        report.update(aml_sha256=audit['aml_sha256'], scene_sha256=audit['scene_sha256'])
        contract = save_harness(harness_ir(config), directory)
        report['plc_identity_sha256'] = contract['identity_sha256']
        if offline:
            note('使用扫描替身核验真实 MuJoCo 模型的双向位置 IO')
            peer = _ScanSubstitute(contract)
        else:
            runtime = config['adapter']['runtime']
            endpoint = runtime['host'], runtime['port']
            with _lease_lock:
                if endpoint in _leases:
                    raise RuntimeError('Dedicated OpenPLC Runtime is in use by another preview or test')
                _leases[endpoint] = lease_owner
            report['stage'] = 'deployment'
            note('在独立 OpenPLC 实例编译并部署当前 AML 的 IO 测试程序')
            _deploy_test(directory / 'io_test.xml', config, directory, check)
            peer = _connect_runtime(runtime)
        report['stage'] = 'exchange'
        check()
        payload = exercise(config, bound, Bridge(config, bound, peer), TestDriver(config, peer),
                           cancelled=check, trace=report['events'])
        payload.pop('mode')
        report.update(payload, openplc_verified=not offline, stage='complete')
    except GenerationCancelled:
        report.update(status='cancelled', error='Cancelled')
    except Exception as exc:
        report['error'] = str(exc)
    finally:
        try:
            if peer is not None:
                peer.close()
        finally:
            with _lease_lock:
                if _leases.get(endpoint) is lease_owner:
                    _leases.pop(endpoint)
            write_json(directory / 'test_report.json', report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('export', 'deploy', 'inspect', 'run', 'test', 'test-offline'))
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--config', help='Legacy independent IO mapping JSON')
    source.add_argument('--aml', help='Exact assembled AML containing embedded position IO')
    parser.add_argument('--adapter', help='Adapter settings JSON; defaults to adjacent .adapter.json')
    parser.add_argument('--motion', help='Model motion settings JSON; defaults to adjacent .motion.json')
    parser.add_argument('--scene-dir')
    parser.add_argument('--out', default='workspace/2026-11-17-robotcell-modbus')
    parser.add_argument('--host')
    parser.add_argument('--port', type=int)
    parser.add_argument('--web-url')
    parser.add_argument('--seconds', type=float, default=30)
    args = parser.parse_args()
    out = Path(args.out)
    if args.aml:
        if not args.scene_dir:
            parser.error('--aml requires --scene-dir with the native package assembly')
        _, adapter_file, motion_file = config_paths(DEFAULT_PROFILE, args.adapter, args.motion)
        adapter, motion = read_json(adapter_file), read_json(motion_file)
        adapter['runtime'] = {**adapter['runtime'], **{name: value for name, value in
                              (('host', args.host), ('port', args.port), ('web_url', args.web_url)) if value is not None}}
        if args.action in ('test', 'test-offline'):
            result = verify_robotcell(args.aml, args.scene_dir, out, adapter=adapter, motion=motion,
                                      offline=args.action == 'test-offline', progress=print)
            print(json.dumps({'status': result['status'], 'mode': result['mode'],
                              'cycles': len(result.get('events', [])), 'error': result.get('error')}, ensure_ascii=False))
            return 0 if result['status'] == 'passed' else 1
        config, bound, _ = _load_aml_bound(args.aml, args.scene_dir, adapter, motion)
        if args.action == 'deploy':
            parser.error('For AML, use test to compile, deploy and verify the isolated PLC program')
    else:
        if args.action == 'test-offline':
            parser.error('test-offline requires --aml and --scene-dir')
        config = load_config(args.config or DEFAULT_PROFILE, args.adapter, args.motion)
        bound = None
    out.mkdir(parents=True, exist_ok=True)
    if args.action in ('export', 'deploy'):
        contract = save_harness(harness_ir(config), out)
        if args.action == 'deploy':
            from src.pipeline.xml2st import convert
            from src.pipeline.openplc_client import OpenPLCClient
            ok, st, problems = convert(out / 'io_test.xml')
            if not ok:
                raise ValueError(str(problems))
            url = args.web_url or config['adapter']['runtime']['web_url']
            plc = OpenPLCClient(url)
            result = {'status': 'failed', 'url': url, 'identity': contract['identity_sha256']}
            try:
                plc.login()
                status = plc.status()
                if status == 'RUNNING':
                    status = plc.stop()
                if status != 'STOPPED':
                    raise RuntimeError('Runtime not stopped: ' + status)
                result['program'] = plc.upload_and_compile(st, 'robotcell_rb100_io')
                ok, log = plc.wait_compilation()
                (out / 'compilation.log').write_text(log, encoding='utf-8')
                if not ok:
                    raise RuntimeError('matiec compilation failed; see compilation.log')
                result['runtime_status'] = plc.start()
                if result['runtime_status'] != 'RUNNING':
                    raise RuntimeError('Runtime did not start')
                result['status'] = 'deployed'
            except Exception as exc:
                result['error'] = str(exc)
                raise
            finally:
                write_json(out / 'deployment.json', result)
                plc.session.close()
        print(json.dumps({'xml': str(out / 'io_test.xml'), 'identity': contract['identity_sha256']}))
        return
    if bound is None:
        folder = args.scene_dir or config['adapter']['scene_dir']
        print('Loading MuJoCo scene...', flush=True)
        bound = BoundModel.load(config, folder)
    write_json(out / 'resolved_bindings.json', bound.channels)
    if args.action == 'inspect':
        print(json.dumps(bound.channels, indent=2))
        return
    from pymodbus.client import ModbusTcpClient
    clients = []
    def client():
        c = ModbusTcpClient(args.host or config['adapter']['runtime']['host'],
                           port=args.port or config['adapter']['runtime']['port'], timeout=1, retries=0)
        clients.append(c)
        if not c.connect():
            raise ConnectionError('OpenPLC Modbus endpoint unavailable')
        return c
    try:
        connection = client()
        bridge = Bridge(config, bound, connection)
        if args.action == 'test':
            result = exercise(config, bound, bridge, TestDriver(config, connection))
        else:
            deadline = time.monotonic() + args.seconds
            events = []
            while time.monotonic() < deadline:
                start = time.monotonic()
                events.append(bridge.cycle())
                time.sleep(max(0, 1 / config['adapter']['cycle_hz'] - (time.monotonic() - start)))
            result = {'status': 'completed', 'events': events}
        write_json(out / (args.action + '_report.json'), result)
        if args.action == 'test':
            from .binding_registry import certify
            certify(args.config or DEFAULT_PROFILE, config, out/'test_report.json')
        print(json.dumps({'status': result['status'], 'cycles': len(result['events'])}))
    except Exception as exc:
        write_json(out / (args.action + '_report.json'), {'status': 'failed', 'error': str(exc)})
        raise
    finally:
        bound.hold()
        for c in clients:
            c.close()


if __name__ == '__main__':
    raise SystemExit(main())

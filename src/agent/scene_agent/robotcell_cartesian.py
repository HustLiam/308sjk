"""Plan and verify simulation TCP motions against the exact assembled model."""

from itertools import combinations
import math

import mujoco
import numpy as np

from .common import SceneError, read_json


CONTACT_DEPTH_M = .0015
TCP_TOL_M = .0015
PHYSICAL_CLEARANCE_M = .001


def validate_cartesian_actions(actions, tool_owners):
    if not isinstance(actions, list) or not 1 <= len(actions) <= 8:
        raise ValueError('末端工艺须有 1 至 8 个动作。')
    for action in actions:
        if not isinstance(action, dict) or not isinstance(action.get('device'), str):
            raise ValueError('末端动作需要明确的设备。')
        device = action['device']
        if device not in tool_owners:
            raise ValueError('动作设备缺少可追溯的 DAE 末端框架。')
        if action.get('kind') == 'touch' and set(action) == {'kind', 'device', 'target'}:
            target = action['target']
            if not isinstance(target, str) or target == device or target not in tool_owners:
                raise ValueError('触碰目标需为另一台有末端框架的设备。')
        elif action.get('kind') == 'translate' and set(action) == {'kind', 'device', 'delta_m'}:
            delta = action['delta_m']
            if (not isinstance(delta, list) or len(delta) != 3
                    or any(type(x) not in (int, float) or not -.5 <= x <= .5 for x in delta)
                    or not .001 <= math.hypot(*delta) <= .5):
                raise ValueError('末端平移需要工位坐标系内明确的位移向量，范围为 1 至 500 mm。')
        else:
            raise ValueError('工艺动作须为两台设备的末端接触或明确的工位坐标系平移。')
    return actions


class ToolGeometry:
    def __init__(self, scene, bound, devices):
        self.model = model = bound.model
        self.tools = {}
        self.geom_groups = {}
        bodies = read_json(scene/'body_mapping.json')['bodies']
        source = read_json(scene/'assembly_checks.json').get('robotcell_tool_frames', {})
        package = read_json(scene/'package_manifest.json')
        self.names = {item['id']: item['name'] for item in package['components']}
        body_rows = [bodies.get(mujoco.mj_id2name(model, mujoco.mjtObj.mjOBJ_BODY, body), {})
                     for body in range(model.nbody)]
        excluded = set()
        for body, row in enumerate(body_rows):
            name = row.get('name', '').casefold()
            if body and (int(model.body_parentid[body]) in excluded or name.startswith('saferobotparts')):
                # DAE SafeRobotParts defines the visualization of safety envelopes.
                excluded.add(body)
        self.excluded_envelope_geoms = sum(int(body) in excluded for body in model.geom_bodyid)
        self.geom_center, self.geom_half = np.zeros((model.ngeom, 3)), np.zeros((model.ngeom, 3))
        for geom, body in enumerate(model.geom_bodyid):
            owner = body_rows[int(body)].get('component_id')
            if not owner or int(body) in excluded:
                continue
            self.geom_groups.setdefault(owner, []).append(geom)
            if model.geom_type[geom] != mujoco.mjtGeom.mjGEOM_MESH:
                raise SceneError('末端工艺检查需要已导入的 DAE 网格。')
            mesh = int(model.geom_dataid[geom])
            start = model.mesh_vertadr[mesh]
            vertices = model.mesh_vert[start:start+model.mesh_vertnum[mesh]]
            low, high = vertices.min(axis=0), vertices.max(axis=0)
            self.geom_center[geom], self.geom_half[geom] = (low+high)/2, (high-low)/2
        self.group_pairs = [(frozenset((left, right)), np.asarray(a), np.asarray(b))
                            for (left, a), (right, b) in combinations(self.geom_groups.items(), 2)
                            if left in devices or right in devices]
        for cid in devices:
            evidence = source.get(cid, {})
            site = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_SITE, evidence.get('site', ''))
            if site < 0:
                raise SceneError('缺少可唯一绑定的 DAE 末端框架：'+self.names[cid])
            body = int(model.site_bodyid[site])
            ancestors = []
            while body:
                ancestors.append(body)
                body = int(model.body_parentid[body])
            points = sorted(
                (p for p in bound.targets if p['component_id'] == cid),
                key=lambda p: bound.channels[p['name']]['joint_id'],
            )
            channels = [bound.channels[p['name']] for p in points]
            joints = np.array([p['joint_id'] for p in channels], dtype=int)
            if not len(joints) or any(body not in ancestors for body in model.jnt_bodyid[joints]):
                raise SceneError('末端框架不在设备全部受控轴的运动链下：'+self.names[cid])
            terminal = int(model.jnt_bodyid[joints[-1]])
            branch = {terminal}
            for child in range(terminal+1, model.nbody):
                if int(model.body_parentid[child]) in branch:
                    branch.add(child)
            flange = [g for g in self.geom_groups[cid] if int(model.geom_bodyid[g]) in branch]
            if len(flange) != 1:
                raise SceneError('末端法兰网格无法唯一识别：'+self.names[cid])
            qpos = np.array([p['jnt_qposadr'] for p in channels], dtype=int)
            self.tools[cid] = {
                'site': site, 'flange': flange[0], 'qpos': qpos, 'dofs': model.jnt_dofadr[joints],
                'scale': np.array([p['deg_per_count'] for p in points]), 'names': [p['name'] for p in points],
                'limits_deg': np.array([p['range_counts'] for p in channels])
                * np.array([p['deg_per_count'] for p in points])[:, None],
                'source': evidence,
            }
        self.flange_pairs = {frozenset((a, b)): frozenset((self.tools[a]['flange'], self.tools[b]['flange']))
                             for a, b in combinations(self.tools, 2)}

    def pose(self, data, cid):
        site = self.tools[cid]['site']
        return data.site_xpos[site].copy(), data.site_xmat[site].reshape(3, 3)[:, 2].copy()

    def gap(self, data, a, b):
        return float(mujoco.mj_geomDistance(self.model, data, self.tools[a]['flange'],
                                           self.tools[b]['flange'], 10., None))

    def interference(self, data, allowed, clearance):
        rotation = data.geom_xmat.reshape(-1, 3, 3)
        centers = data.geom_xpos + np.einsum('nij,nj->ni', rotation, self.geom_center)
        extent = np.einsum('nij,nj->ni', abs(rotation), self.geom_half)
        distmax = max(.003, clearance)
        for pair, a, b in self.group_pairs:
            overlap = np.all(abs(centers[a, None]-centers[None, b]) <=
                             extent[a, None]+extent[None, b]+distmax, axis=-1)
            i, j = np.where(overlap)
            flange = self.flange_pairs.get(pair) if pair in allowed else None
            for g, h in zip(a[i], b[j]):
                threshold = -CONTACT_DEPTH_M if flange == {g, h} else clearance
                distance = mujoco.mj_geomDistance(self.model, data, int(g), int(h), distmax, None)
                if distance < threshold:
                    names = ' / '.join(self.names.get(cid, cid) for cid in sorted(pair))
                    return f'{names} 的网格 {g}/{h} 间距 {distance*1000:.2f} mm'
        return None


class CartesianMotion:
    """Lower TCP poses to quantized PLC waypoints and check the actual scan geometry."""

    def __init__(self, scene, bound, actions, check):
        tool_frames = read_json(scene/'assembly_checks.json').get('robotcell_tool_frames', {})
        self.actions = validate_cartesian_actions(actions, tool_frames)
        self.participants = {cid for action in actions for cid in (action['device'], action.get('target')) if cid}
        self.geometry = ToolGeometry(scene, bound, self.participants)
        self.bound, self.check = bound, check
        self.data = mujoco.MjData(bound.model)
        current = np.degrees(bound.data.qpos.copy())
        for p in bound.targets:
            pos = bound.channels[p['name']]['jnt_qposadr']
            scale = p['deg_per_count']
            current[pos] = np.clip(round(current[pos]/scale), *p['range'])*scale
        self.current = current
        self.steps, self.details = [], []
        self.execution_details = None
        self.trajectory_summary = []
        self.samples_checked = 0
        self.checkpoints = []
        self.lateral_error = {}
        self.held_delta_deg = 0.
        self.check_pose = None
        self.latest_state = None

    def at(self, q):
        self.data.qpos[:] = np.radians(q)
        mujoco.mj_kinematics(self.bound.model, self.data)

    def inverse(self, cid, point, normal):
        from scipy.optimize import least_squares

        tool = self.geometry.tools[cid]
        model, data = self.bound.model, self.data
        q, dofs = tool['qpos'], tool['dofs']
        body = int(model.site_bodyid[tool['site']])
        initial = np.radians(self.current[q])
        low, high = np.radians(tool['limits_deg']).T
        jacp, jacr = np.zeros((3, model.nv)), np.zeros((3, model.nv))
        weight, regular = .23, .00008
        self.at(self.current)

        def update(values):
            data.qpos[q] = values
            mujoco.mj_kinematics(model, data)
            return self.geometry.pose(data, cid)

        def residual(values):
            center, axis = update(values)
            return np.r_[center-point, (axis-normal)*weight, (values-initial)*regular]

        def jacobian(values):
            center, axis = update(values)
            mujoco.mj_comPos(model, data)
            mujoco.mj_jac(model, data, jacp, jacr, center, body)
            return np.vstack((jacp[:, dofs], np.cross(jacr[:, dofs].T, axis).T*weight,
                              np.eye(len(q))*regular))

        solution = least_squares(residual, np.clip(initial, low+1e-8, high-1e-8),
                                 jac=jacobian, bounds=(low, high), max_nfev=220,
                                 ftol=1e-10, xtol=1e-10, gtol=1e-10)
        result = self.current.copy()
        result[q] = np.round(np.degrees(solution.x)/tool['scale'])*tool['scale']
        self.at(result)
        p, n = self.geometry.pose(data, cid)
        if np.linalg.norm(p-point) > .0008 or np.linalg.norm(n-normal) > .006:
            raise SceneError('末端目标无法在关节限位内求解：'+self.geometry.names[cid])
        return result

    def edge(self, start, end, allowed=(), clearance=PHYSICAL_CLEARANCE_M, resolution=.8, line=None):
        count = max(1, math.ceil(np.max(abs(start-end))/resolution))
        for t in np.linspace(0, 1, count+1):
            self.check()
            self.at(start+t*(end-start))
            self.samples_checked += 1
            if violation := self.geometry.interference(self.data, allowed, clearance):
                return violation
            if line and self.line_error(self.data, line) > TCP_TOL_M:
                return '末端偏离要求的工位直线'
        return None

    def detour(self, cid, goal):
        if violation := self.edge(goal, goal):
            raise SceneError('末端接近位置存在干涉：'+violation)
        tool = self.geometry.tools[cid]
        q = tool['qpos']
        start = self.current[q]
        end = goal[q]
        low, high = tool['limits_deg'].T
        weights = np.maximum(high-low, 1.)
        rng = np.random.default_rng(1742)
        vicinity = weights*.2
        trees = [[start], [end]]
        parents = [[-1], [-1]]

        def full(value):
            vector = self.current.copy()
            vector[q] = np.round(value/tool['scale'])*tool['scale']
            return vector

        def grow(tree, parent, target):
            old = int(np.argmin(np.linalg.norm((tree-target)/weights, axis=1)))
            diff = target-tree[old]
            fraction = min(1, 12./max(np.max(abs(diff)), 1e-9))
            new = tree[old]+fraction*diff
            if self.edge(full(tree[old]), full(new), resolution=1.5):
                return None, False
            tree.append(new)
            parent.append(old)
            return len(tree)-1, fraction == 1

        def track(side, node):
            path = []
            while node >= 0:
                path.append(trees[side][node])
                node = parents[side][node]
            return path

        for k in range(800):
            side = k % 2
            other = 1-side
            if k % 7 == 0:
                sample = trees[other][0]
            elif k % 4 == 0:
                sample = rng.uniform(low, high)
            else:
                sample = rng.uniform(np.maximum(low, np.minimum(start, end)-vicinity),
                                     np.minimum(high, np.maximum(start, end)+vicinity))
            node, _ = grow(trees[side], parents[side], sample)
            if node is None:
                continue
            for _ in range(80):
                neighbor, reached = grow(trees[other], parents[other], trees[side][node])
                if neighbor is None or reached:
                    break
            if not reached:
                continue
            joined = track(side, node)[::-1][:-1]+track(other, neighbor)
            if side:
                joined.reverse()
            path = [full(point) for point in joined]
            route, i = [], 0
            while i < len(path)-1:
                j = next((j for j in range(len(path)-1, i, -1) if not self.edge(path[i], path[j])), None)
                if j is None:
                    break
                route.append(path[j])
                i = j
            if i == len(path)-1:
                return route
        raise SceneError('找不到末端之间的无干涉绕行路径，请调整布局或初始姿态。')

    def append(self, action_index, cid, goal, speed, *, allowed=(), contact=None, line=None, final=False, via=False):
        clearance = -1e-5 if allowed else PHYSICAL_CLEARANCE_M
        error = self.edge(self.current, goal, allowed, clearance, line=line)
        if error and via:
            for pose in self.detour(cid, goal):
                self.append(action_index, cid, pose, speed)
            return
        if error:
            raise SceneError(f'第 {action_index+1} 个工艺动作的轨迹未通过几何预检：{error}')
        tool = self.geometry.tools[cid]
        values = goal[tool['qpos']]
        travel = float(np.max(abs(goal-self.current)))
        duration = math.ceil(max(.3 if line else .18, travel/speed*1.35)*1000)/1000
        self.steps.append({'duration_s': duration, 'hold_s': .16 if final else .05, 'targets': [
            {'variable': name, 'mode': 'absolute', 'value_deg': float(value)}
            for name, value in zip(tool['names'], values)]})
        self.details.append({'action': action_index, 'device': cid, 'allowed': allowed,
                             'contact': contact, 'line': line, 'final': final})
        self.current = goal

    def build(self, capability):
        speed = capability['max_speed_deg_s']
        previous_contact = None
        for index, action in enumerate(self.actions):
            cid = action['device']
            self.at(self.current)
            center, normal = self.geometry.pose(self.data, cid)
            allowed = (frozenset(previous_contact),) if previous_contact else ()
            if action['kind'] == 'translate':
                delta = np.asarray(action['delta_m'])
                line = {'device': cid, 'origin_m': center.tolist(), 'delta_m': delta.tolist()}
                segments = max(1, math.ceil(np.linalg.norm(delta)/.025))
                for j in range(1, segments+1):
                    goal = self.inverse(cid, center+delta*j/segments, normal)
                    self.append(index, cid, goal, speed, allowed=allowed, line=line, final=j==segments)
                previous_contact = None
                continue
            other = action['target']
            if previous_contact and other not in previous_contact:
                if cid not in previous_contact:
                    raise SceneError('上一对末端仍接触，请给出可执行的脱离顺序。')
                goal = self.inverse(cid, center-.075*normal, normal)
                self.append(index, cid, goal, speed, allowed=allowed)
            self.at(self.current)
            target, outward = self.geometry.pose(self.data, other)
            self.append(index, cid, self.inverse(cid, target+.09*outward, -outward), speed, via=True)
            for gap in (.045, .015):
                self.append(index, cid, self.inverse(cid, target+gap*outward, -outward), speed)
            pair = (cid, other)
            result = None
            for gap in (-.0004, -.00065, -.0009):
                option = self.inverse(cid, target+gap*outward, -outward)
                if self.contact_measurement(self.data, pair)['reached']:
                    result = option
                    break
            if result is None:
                raise SceneError('量化后的 PLC 位置无法形成可核对的双末端法兰接触。')
            self.append(index, cid, result, speed, allowed=(frozenset(pair),), contact=pair, final=True)
            previous_contact = pair
        scope = [cid for cid in capability['component_ids'] if any(a['device']==cid for a in self.actions)]
        return {'component_ids': scope, 'repeat': 1, 'steps': self.steps, 'question': ''}

    def smooth(self, steps, speed):
        """Blend transit waypoints and validate the encoded curve through the assembled geometry."""
        from .robotcell_trajectory import build_joint_curve, curve_position

        positions = {p['name']: self.bound.channels[p['name']]['jnt_qposadr'] for p in self.bound.targets}
        scales = {p['name']: p['deg_per_count'] for p in self.bound.targets}
        qpos = list(positions.values())
        scale = np.asarray(list(scales.values()))
        limits = np.asarray([p['range'] for p in self.bound.targets])
        base = np.degrees(self.bound.data.qpos.copy())
        trajectory, execution_details = [], []
        first = 0
        for last, detail in enumerate(self.details):
            if not detail['final']:
                continue
            group = self.details[first:last+1]
            for strength in (1., .75, .5, .25, 0.):
                pieces, peak, rolling = build_joint_curve(steps[first:last+1], scales, speed*.8, strength)
                issue = None
                for piece, sample in zip(pieces, group):
                    seconds = piece['duration_ms']/1000
                    allowance = sample['allowed']
                    clearance = -1e-5 if allowance else PHYSICAL_CLEARANCE_M
                    coefficients = np.asarray(list(piece['coefficients'].values()))
                    count = math.ceil(seconds*max(45, peak/.5))
                    for fraction in np.linspace(0., 1., count+1):
                        self.check()
                        # The PLC issues integer counts. Preflight the same quantized trajectory.
                        counts = np.rint(curve_position(coefficients, fraction))
                        if np.any(counts < limits[:, 0]) or np.any(counts > limits[:, 1]):
                            issue = '曲线量化后超出关节限位。'
                            break
                        base[qpos] = counts*scale
                        self.at(base)
                        self.samples_checked += 1
                        issue = self.geometry.interference(self.data, allowance, clearance)
                        if sample['line'] and self.line_error(self.data, sample['line']) > TCP_TOL_M:
                            issue = '连续插补超出末端直线容差。'
                        if issue:
                            break
                    if issue:
                        break
                if not issue:
                    break
            if issue:
                raise SceneError(f'第 {detail["action"]+1} 个动作的连续轨迹校验失败：{issue}')
            summary = {'first_waypoint': first+1, 'last_waypoint': last+1, 'tangent_scale': strength,
                       'through_waypoints': rolling, 'peak_joint_speed_deg_s': peak,
                       'duration_s': sum(piece['duration_ms'] for piece in pieces)/1000}
            self.trajectory_summary.append(summary)
            trajectory.append({**summary, 'pieces': pieces})
            execution_details.append({**detail, 'allowed':set().union(*(row['allowed'] for row in group))})
            first = last+1
        self.execution_details = execution_details
        return trajectory

    def contact_measurement(self, data, pair):
        (first, first_normal), (second, second_normal) = (self.geometry.pose(data, cid) for cid in pair)
        separation = float(np.linalg.norm(first-second))
        gap = self.geometry.gap(data, *pair)
        return {'kind': 'touch', 'devices': list(pair), 'tcp_separation_m': separation, 'signed_gap_m': gap,
                'reached': -CONTACT_DEPTH_M <= gap <= 0 and separation <= TCP_TOL_M
                           and float(np.dot(first_normal, second_normal)) < -.999}

    def line_error(self, data, line):
        pose, _ = self.geometry.pose(data, line['device'])
        delta = np.asarray(line['delta_m'])
        direction = delta/np.linalg.norm(delta)
        offset = pose-np.asarray(line['origin_m'])
        return float(np.linalg.norm(offset-direction*np.dot(offset, direction)))

    def observe(self, state):
        data = self.bound.data
        details = self.execution_details if self.execution_details is not None else self.details
        detail = details[min(state, len(details)-1)]
        cid = detail['device']
        action = detail['action']
        if self.latest_state != action:
            self.latest_state = action
            self.check_pose = data.qpos.copy()
        for other, tool in self.geometry.tools.items():
            if other != cid:
                dq = np.degrees(data.qpos[tool['qpos']]-self.check_pose[tool['qpos']])
                self.held_delta_deg = max(self.held_delta_deg, float(np.max(abs(dq))))
                if float(np.max(abs(dq))) > float(np.max(tool['scale']))*1.1:
                    raise SceneError('工艺要求保持的机械臂发生运动：'+self.geometry.names[other])
        if violation := self.geometry.interference(data, detail['allowed'], -1e-5):
            raise SceneError('OPC UA 实际轨迹出现非计划干涉：'+violation)
        measurement = None
        if line := detail['line']:
            deviation = self.line_error(data, line)
            self.lateral_error[action] = max(deviation, self.lateral_error.get(action, 0.))
            if deviation > TCP_TOL_M:
                raise SceneError('OPC UA 实际末端轨迹偏离工位直线。')
            if detail['final']:
                center, _ = self.geometry.pose(data, cid)
                moved = center-np.asarray(line['origin_m'])
                error = float(np.linalg.norm(moved-line['delta_m']))
                measurement = {'kind': 'translate', 'device': cid, 'delta_m': moved.tolist(),
                               'expected_delta_m': line['delta_m'], 'end_error_m': error,
                               'max_lateral_error_m': self.lateral_error[action],
                               'reached': error <= TCP_TOL_M}
        if pair := detail['contact']:
            measurement = self.contact_measurement(data, pair)
        return measurement

    def report(self):
        return {'actions': self.actions, 'checkpoints': self.checkpoints,
                'tool_frames': {cid: tool['source'] for cid, tool in self.geometry.tools.items()},
                'device_names': self.geometry.names, 'checked_geometry_samples': self.samples_checked,
                'excluded_safety_envelope_geoms': self.geometry.excluded_envelope_geoms,
                'maximum_stationary_joint_drift_deg': self.held_delta_deg,
                'maximum_translation_line_error_m': max(self.lateral_error.values(), default=0.),
                'position_tolerance_m': TCP_TOL_M,
                'trajectory_phases': self.trajectory_summary}

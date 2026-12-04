"""Retimed cubic joint curves shared by MuJoCo preflight and PLCopen emission."""

import math

import numpy as np


def curve_position(coefficients, fraction):
    """Evaluate a cubic with count-valued coefficients and normalized time."""
    start, linear, quadratic, cubic = coefficients.T
    return start + fraction*(linear + fraction*(quadratic + fraction*cubic))


def _peak_speed(coefficients, seconds, scales):
    _, linear, quadratic, cubic = coefficients.transpose(2, 0, 1)
    # Velocity is quadratic. Its extrema occur at either endpoint or at a zero of acceleration.
    turning = np.divide(-quadratic, 3*cubic, out=np.zeros_like(cubic), where=cubic != 0)
    turning = np.clip(turning, 0, 1)
    at_turning = linear + turning*(2*quadratic + 3*turning*cubic)
    derivative = np.maximum.reduce([abs(linear), abs(linear + 2*quadratic + 3*cubic), abs(at_turning)])
    return float(np.max(derivative*scales/seconds[:, None]))


def build_joint_curve(steps, scales, speed, tangent_scale):
    """Pass through the encoded waypoints with shared knot velocities and zero end velocities."""
    from scipy.interpolate import PchipInterpolator

    names = list(scales)
    scale = np.asarray(list(scales.values()))
    positions = [steps[0]['from_deg'], *(step['to_deg'] for step in steps)]
    counts = np.rint(np.asarray([[pose[name] for name in names] for pose in positions])/scale)
    durations_ms = np.array([round(step['duration_s']*1000) for step in steps], dtype=int)
    for _ in range(4):
        seconds = durations_ms/1000
        time = np.r_[0., np.cumsum(seconds)]
        slopes = PchipInterpolator(time, counts, axis=0).derivative()(time)*tangent_scale
        slopes[[0, -1]] = 0
        incoming, outgoing = slopes[:-1]*seconds[:, None], slopes[1:]*seconds[:, None]
        delta = np.diff(counts, axis=0)
        coefficients = np.stack((counts[:-1], incoming, 3*delta-2*incoming-outgoing,
                                 -2*delta+incoming+outgoing), axis=-1)
        peak = _peak_speed(coefficients, seconds, scale)
        # Reserve headroom for the discrete PLC/OPC UA delivery cadence.
        if peak <= speed:
            pieces = [{'duration_ms': int(ms), 'coefficients': dict(zip(names, values.tolist()))}
                      for ms, values in zip(durations_ms, coefficients)]
            return pieces, peak, int(np.count_nonzero(np.any(abs(slopes[1:-1]) > 1e-6, axis=1)))
        durations_ms = np.ceil(durations_ms*(peak/speed)*1.01).astype(int)
    raise ValueError('Unable to retime the joint curve within its speed limit')


def trajectory_phases(trajectory, steps, geometry_steps, scales):
    """Check curve coverage, endpoints and velocity continuity before emitting PLC source."""
    phases, index = [], 0
    if not trajectory or len(trajectory) != len(geometry_steps):
        raise ValueError('The trajectory must cover all geometry checkpoints')
    for phase, last in zip(trajectory, geometry_steps):
        pieces = phase['pieces']
        if phase['last_waypoint'] != last+1 or len(pieces) != last-index+1:
            raise ValueError('The trajectory does not match the checked waypoints')
        previous_velocity = dict.fromkeys(scales, 0.)
        for piece, waypoint in zip(pieces, steps[index:last+1]):
            ms, coefficients = piece['duration_ms'], piece['coefficients']
            if type(ms) is not int or ms < 100 or set(coefficients) != scales.keys():
                raise ValueError('Invalid trajectory waypoint duration or axis set')
            duration = ms/1000
            for name, values in coefficients.items():
                if len(values) != 4 or not all(math.isfinite(value) for value in values):
                    raise ValueError('Invalid trajectory polynomial')
                offset, linear, quadratic, cubic = values
                start = round(waypoint['from_deg'][name]/scales[name])
                end = round(waypoint['to_deg'][name]/scales[name])
                if abs(offset-start) > 1e-6 or abs(sum(values)-end) > 1e-6:
                    raise ValueError('Trajectory endpoint differs from the checked waypoint')
                if not math.isclose(previous_velocity[name], linear/duration, abs_tol=1e-6):
                    raise ValueError('Trajectory velocity is discontinuous')
                previous_velocity[name] = (linear+2*quadratic+3*cubic)/duration
        if any(abs(value) > 1e-6 for value in previous_velocity.values()):
            raise ValueError('The trajectory must stop at a geometry checkpoint')
        phases.append({'from_deg':steps[index]['from_deg'], 'to_deg':steps[last]['to_deg'],
                       'duration_s':sum(piece['duration_ms'] for piece in pieces)/1000,
                       'hold_s':steps[last]['hold_s']})
        index = last+1
    if index != len(steps) or sum(s['duration_s']+s['hold_s'] for s in phases) > 600:
        raise ValueError('The trajectory must cover the full plan within 600 seconds')
    return phases


def plc_curve_code(phase, step, timer, elapsed, fraction, targets):
    """Evaluate every piece under one phase timer, then hold the terminal target."""
    lines = [f'    {elapsed} := TIME_TO_REAL({timer}.ET);']
    offset = 0
    for index, piece in enumerate(phase['pieces']):
        end_ms = offset+piece['duration_ms']
        keyword = 'IF' if index == 0 else 'ELSIF'
        lines += [f'    {keyword} {elapsed} < {end_ms/1000:.3f} THEN',
                  f'      {fraction} := ({elapsed} - {offset/1000:.3f}) / {piece["duration_ms"]/1000:.3f};']
        for name, (start, linear, quadratic, cubic) in piece['coefficients'].items():
            if linear == quadratic == cubic == 0:
                lines.append(f'      {name} := {round(start)};')
            else:
                lines.append(f'      {name} := REAL_TO_INT({start:.8f} + {fraction} * '
                             f'({linear:.8f} + {fraction} * ({quadratic:.8f} + {fraction} * {cubic:.8f})));')
        offset = end_ms
    lines.append('    ELSE')
    lines += [f'      {name} := {round(step["to_deg"][name]/point["deg_per_count"])};'
              for name, point in targets.items()]
    lines.append('    END_IF;')
    return lines

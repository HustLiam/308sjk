"""Reuse confirmed CAD part topology when a STEP preview enables fewer axes."""

from pathlib import Path
import re

import numpy as np

from .common import digest, read_json
from .step_authoring import normalize_joints


REFERENCE_DIR = Path(__file__).resolve().parents[3] / 'examples' / 'robotcell' / 'step-topologies'


def part_signature(facts):
    """Identify occurrences, including distinct instances of the same CAD part."""
    return digest([
        [part['id'], part['name'], part['path'],
         [[round(value, 3) for value in point] for point in part['bounds_mm']]]
        for part in sorted(facts['parts'], key=lambda part: part['id'])
    ])


def _installation(facts):
    checksum, up = facts.get('step_sha256', ''), facts.get('source_up')
    if (not isinstance(checksum, str) or not re.fullmatch('[0-9a-f]{64}', checksum)
            or up not in ('X_UP', 'Y_UP', 'Z_UP')):
        return None
    try:
        reference = read_json(REFERENCE_DIR / f'{checksum}-{up}.json')
        if (reference['step_sha256'] != checksum or reference['source_up'] != up
                or reference['parts_sha256'] != part_signature(facts)):
            return None
        source = reference['source']
        if not all(isinstance(source[key], str) and source[key] for key in ('id', 'label')):
            return None
        # Validate the reusable motion tree with the same checks as authored
        # joints. Limits and positions for the new task are supplied separately.
        joints = [{**joint, 'initial_deg': 0, 'reference_deg': 0, 'lower_deg': -1, 'upper_deg': 1}
                  for joint in reference['joints']]
        normalized = normalize_joints(joints, facts)
        return {**reference, 'joints': normalized}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _same_axis(left, right):
    """Compare axis lines, allowing reversed direction and any point on the line."""
    axis = np.asarray(left['axis'], dtype=float)
    other = np.asarray(right['axis'], dtype=float)
    offset = np.asarray(left['origin_mm'], dtype=float) - right['origin_mm']
    return (np.linalg.norm(np.cross(axis, other)) <= 1e-6
            and np.linalg.norm(np.cross(axis, offset)) <= .02)


def _chain(child, parents):
    while child is not None:
        yield child
        child = parents.get(child)


def _matches(row, prior, followers, candidates):
    if not _same_axis(row, prior):
        return False
    if row['child'] == prior['child']:
        return True
    # A blank row from the candidate chooser may currently point to the
    # upstream casing rather than the actual downstream link.
    if (row['followers'] or row['parent'] != prior['parent']
            or followers.get(row['child']) != prior['parent']):
        return False
    parts = {row['parent'], row['child']}
    return any({candidate['parent'], candidate['child']} == parts and _same_axis(row, candidate)
               for candidate in candidates)


def edited_followers(plan, previous):
    """Carry explicit follower edits across later previews of the same joint."""
    previous_joints = {(row['parent'], row['child']): row for row in previous['joints']}
    saved = set(previous.get('followers_evidence', {}).get('manual_joints', []))
    manual = set()
    for row in plan:
        prior = previous_joints.get((row['parent'], row['child']))
        if prior and _same_axis(row, prior) and (
                prior['name'] in saved or row['followers'] != prior['followers']):
            manual.add(row['name'])
    return manual


def complete_followers(plan, facts, *, manual_joints=()):
    """Project a confirmed source tree onto the selected active axes."""
    parts = {part['id'] for part in facts['parts']}
    evidence = {'status': 'unavailable', 'source': None, 'added_by_joint': {},
                'corrected_children': {}, 'manual_joints': sorted(manual_joints), 'questions': []}

    def result(joints, status, question=None):
        moving = {part for joint in joints for part in (joint['child'], *joint['followers'])}
        evidence.update(status=status, static_parts=sorted(parts - moving),
                        questions=[question] if question else [])
        return joints, evidence

    if not plan:
        return result(plan, 'unavailable')
    reference = _installation(facts)
    if reference is None:
        return result(plan, 'unavailable', '当前 STEP 没有同源安装参考，请核对未分配零件的随动关系。')
    evidence['source'] = {**reference['source'], 'step_sha256': reference['step_sha256'],
                          'source_up': reference['source_up']}
    reference_joints = reference['joints']
    parents = {row['child']: row['parent'] for row in reference_joints}
    followers = {part: row['child'] for row in reference_joints for part in row['followers']}
    current_parts = {part['id']: part['name'] for part in facts['parts']}
    active = {}
    matched = []
    for row in plan:
        matches = [prior for prior in reference_joints
                   if _matches(row, prior, followers, facts.get('axis_candidates', []))]
        if len(matches) != 1 or matches[0]['child'] in active:
            return result(plan, 'needs_review', f'{row["name"]} 未能唯一匹配同源安装参考，请确认其父子连杆。')
        prior = matches[0]
        matched.append(prior)
        active[prior['child']] = row

    corrected = {}
    expected = {}
    link_nodes = set()
    root = next(iter({row['parent'] for row in plan} - {row['child'] for row in plan}))
    for row, prior in zip(plan, matched):
        ancestors = list(_chain(prior['parent'], parents))
        nearest = next((part for part in ancestors if part in active), None)
        if nearest:
            if row['parent'] != active[nearest]['child']:
                return result(plan, 'needs_review', f'{row["name"]} 与同源安装参考中的上级关节不一致，请确认。')
            parent = nearest
        else:
            if row['parent'] != root or followers.get(root, root) not in ancestors:
                return result(plan, 'needs_review', f'{row["name"]} 与同源安装参考中的固定基座不一致，请确认。')
            parent = root
        child = prior['child']
        if child != row['child']:
            corrected[row['name']] = {'before': row['child'], 'after': child}
        link_nodes.update((parent, child))
        expected[row['name']] = {'parent': parent, 'child': child, 'followers': set()}

    for part in parts - link_nodes:
        ancestor = next((node for node in _chain(followers.get(part, part), parents) if node in active), None)
        if ancestor:
            expected[active[ancestor]['name']]['followers'].add(part)

    complete = []
    added = {}
    manually_assigned = {part for row in plan if row['name'] in manual_joints for part in row['followers']}
    for row in plan:
        name = row['name']
        placement = expected[name]
        if name in manual_joints:
            complete.append({**row, **placement, 'followers': row['followers']})
            continue
        known = placement['followers'] - manually_assigned
        other = set(row['followers']) - known
        if other:
            labels = '、'.join(current_parts[part] for part in sorted(other))
            return result(plan, 'needs_review', f'{name} 的现有随动选择与同源安装参考有差异，请确认 {labels}。')
        if missing := known - set(row['followers']):
            added[name] = sorted(missing)
        complete.append({**row, **placement, 'followers': sorted(known)})
    complete = normalize_joints(complete, facts)
    evidence.update(added_by_joint=added, corrected_children=corrected)
    if manual_joints:
        axes = '、'.join(sorted(manual_joints))
        return result(complete, 'needs_review', f'已保留 {axes} 的手动随动选择，请重新核对三维预览。')
    return result(complete, 'completed' if added or corrected else 'matched')

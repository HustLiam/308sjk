"""Offline motion choices bind to the reviewed proposal without approving each port by hand."""
from copy import deepcopy
from itertools import product

import pytest

from src.agent.scene_agent.common import SceneError
from src.agent.scene_agent.handoff_motion import load_devices
from src.agent.scene_agent.handoff_review import (
    _proposal_digest, apply_decisions, motion_variants, prepare_review, resolve_review,
)


@pytest.fixture
def proposal(tmp_path):
    joint = dict(id='J1', followers=['cover'], q_init=0.12345678901234568)
    source = dict(station=dict(id='workcell'), devices=[], ports=[dict(id='P1')],
                  joints=[dict(joint, alternatives=[dict(joint, followers=[])])])
    sheet = prepare_review(source, tmp_path, feedback='原始审查说明')
    reply = dict(proposal_digest=sheet['proposal_digest'], mode='motion_overview',
                 accepted=True, choices=[2, 1], answers=[])
    return source, sheet, reply


def test_motion_scope_preserves_original_values_and_build_gate(proposal, tmp_path):
    source, sheet, reply = proposal
    before = deepcopy(sheet)
    review = apply_decisions(sheet, dict(reply, feedback='请把 J1 零位改为 60°'))
    assert sheet == before
    assert review['confirmation_scope'] == 'motion_overview'
    assert review['feedback'] == '原始审查说明'
    assert review['review_feedback'] == '请把 J1 零位改为 60°'
    assert [(r['choice'], r['choice_source']) for r in review['candidates']] == [
        (2, 'motion_variant'), (1, 'rule')]
    resources, scenes = load_devices(tmp_path, [])
    selected = resolve_review(source, resources, scenes, review)
    assert selected['joints'] == source['joints'][0]['alternatives']
    assert selected['ports'] == source['ports']
    with pytest.raises(SceneError, match='输入或 DAE 已变更'):
        resolve_review(dict(source, ports=[]), resources, scenes, review)


@pytest.mark.parametrize('invalid', [
    dict(mode='unknown'), dict(decisions=[]), dict(proposal_digest='stale'),
    dict(accepted=False), dict(accepted=1), dict(accepted='true'), dict(feedback=42),
    dict(choices='11'), dict(choices=[]), dict(choices=[1, 1, 1]),
    dict(choices=[True, 1]), dict(choices=[1, 1.0]), dict(choices=[0, 1]),
    dict(choices=[1, 2]), dict(choices=['edit', 1]), dict(choices=[1, 'reject']),
    dict(answers=None), dict(answers=['extra']),
])
def test_invalid_motion_decision_is_rejected(proposal, invalid):
    _, sheet, reply = proposal
    with pytest.raises(SceneError):
        apply_decisions(sheet, dict(reply, **invalid))


@pytest.mark.parametrize('missing', ['mode', 'proposal_digest', 'accepted', 'choices', 'answers'])
def test_incomplete_motion_decision_is_rejected(proposal, missing):
    _, sheet, reply = proposal
    del reply[missing]
    with pytest.raises(SceneError):
        apply_decisions(sheet, reply)


def test_digest_and_answers_alone_do_not_confirm_motion(proposal):
    _, sheet, reply = proposal
    with pytest.raises(SceneError):
        apply_decisions(sheet, dict(proposal_digest=reply['proposal_digest'], answers=[]))


@pytest.mark.parametrize('kind', ['existing', 'locked'])
def test_motion_selection_cannot_replace_a_dae_joint(proposal, kind):
    _, sheet, reply = proposal
    sheet['candidates'][0].update(kind=kind, origin='dae')
    sheet['proposal_digest'] = reply['proposal_digest'] = _proposal_digest(sheet)
    with pytest.raises(SceneError, match='修订设备 DAE'):
        apply_decisions(sheet, reply)


def test_unanswered_questions_and_changed_proposals_block_confirmation(proposal):
    _, sheet, reply = proposal
    sheet['questions'] = [dict(question='护盖是否跟随？', answer='')]
    with pytest.raises(SceneError, match='原始候选或问题已变更'):
        apply_decisions(sheet, reply)
    sheet['proposal_digest'] = reply['proposal_digest'] = _proposal_digest(sheet)
    for answers in ([], ['   '], [True], [None]):
        with pytest.raises(SceneError):
            apply_decisions(sheet, dict(reply, answers=answers))
    review = apply_decisions(sheet, dict(reply, answers=['护盖固定']))
    assert review['questions'][0]['answer'] == '护盖固定'
    assert review['review_feedback'] == ''


def test_legacy_decision_file_still_allows_individual_edits(proposal):
    _, sheet, reply = proposal
    edit = dict(choice='edit', note='修订装配记录', replacement=dict(id='J1', followers=[]))
    legacy = dict(proposal_digest=reply['proposal_digest'], decisions=[edit, dict(choice=1)], answers=[])
    review = apply_decisions(sheet, legacy)
    assert 'confirmation_scope' not in review
    assert review['candidates'][0]['replacement'] == edit['replacement']


@pytest.mark.parametrize('counts', [(1,), (2, 1, 3), (2, 2, 2)])
def test_small_preview_sets_include_every_combination(counts):
    rows = [dict(options=range(n)) for n in counts]
    expected = set(product(*(range(1, n + 1) for n in counts)))
    variants = motion_variants(rows)
    assert variants[0] == (1,) * len(rows)
    assert len(variants) == len(expected) and set(variants) == expected


@pytest.mark.parametrize('counts', [(2,) * 4, (2,) * 128, (8, 1, 5, 12)])
def test_bounded_previews_cover_each_alternative_where_possible(counts):
    rows = [dict(options=range(n)) for n in counts]
    variants = motion_variants(rows)
    assert variants[0] == (1,) * len(rows)
    assert len(variants) == len(set(variants)) == 8
    for i, count in enumerate(counts):
        assert {v[i] for v in variants} == set(range(1, min(count, 8) + 1))


def test_overview_rejects_valid_numbers_outside_preview_but_legacy_is_unaffected(proposal):
    _, sheet, reply = proposal
    sheet['candidates'] = [deepcopy(sheet['candidates'][0]) for _ in range(4)]
    sheet['proposal_digest'] = reply['proposal_digest'] = _proposal_digest(sheet)
    variants = motion_variants(sheet['candidates'])
    for choices in variants:
        apply_decisions(sheet, dict(reply, choices=list(choices)))
    unseen = next(v for v in product((1, 2), repeat=4) if v not in variants)
    with pytest.raises(SceneError, match='预览范围'):
        apply_decisions(sheet, dict(reply, choices=list(unseen)))
    legacy = dict(proposal_digest=reply['proposal_digest'], answers=[],
                  decisions=[dict(choice=n) for n in unseen])
    review = apply_decisions(sheet, legacy)
    assert tuple(c['choice'] for c in review['candidates']) == unseen

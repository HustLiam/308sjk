import json
from pathlib import Path
import xml.etree.ElementTree as ET

import pytest

from src.agent.scene_agent.robotcell_aml import CLASS_PATH, prepare_robotcell, read_position_io


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'AML_RobotCell_en_public' / 'AML_RobotCell_en' / 'AmlDocument.aml'
PROFILE = ROOT / 'examples' / 'robotcell' / '010RB_100.io.json'
REQUEST = '让 010RB_100 第一轴转到 20 度，再检查实际位置反馈。'


class Review:
    def __init__(self, **fields):
        self.request = None
        self.result = {
            'status': 'ready', 'summary': '第一轴位置指令及反馈映射齐全。',
            'signals': ['rb100_j1_target', 'rb100_j1_actual'], 'questions': [], **fields,
        }

    def chat_completions(self, payload):
        self.request = json.loads(payload['messages'][-1]['content'])
        return {'choices': [{'message': {'content': json.dumps(self.result, ensure_ascii=False)}}]}


def test_robotcell_aml_extends_only_component_interfaces_and_preserves_io(tmp_path):
    mapping = json.loads(PROFILE.read_text(encoding='utf-8'))
    raw_source = SOURCE.read_bytes()
    output = tmp_path / 'standard.aml'
    review = Review()

    result = prepare_robotcell(SOURCE, mapping, REQUEST, output, client=review)

    assert result['ok'] and result['status'] == 'assembled', result
    assert review.request['request'] == REQUEST
    assert review.request['io_list'] == mapping['io_list']
    assert review.request['component']['joints'][1]['range_deg'] == [-140.0, -5.0]
    assert read_position_io(output) == mapping
    assert read_position_io(SOURCE) is None and SOURCE.read_bytes() == raw_source
    original = ET.fromstring(raw_source)
    merged = ET.parse(output).getroot()
    for tag in ('InternalElement', 'InternalLink'):
        assert [item.attrib for item in original.iter(tag)] == [item.attrib for item in merged.iter(tag)]
    owner = next(item for item in merged.iter('InternalElement') if item.get('ID') == result['component']['component_id'])
    embedded = [item for item in owner.findall('ExternalInterface') if item.get('RefBaseClassPath') == CLASS_PATH]
    assert [item.get('Name') for item in embedded] == [point['name'] for point in mapping['io_list']]


def test_robotcell_aml_rejects_missing_source_joint_before_agent(tmp_path):
    mapping = json.loads(PROFILE.read_text(encoding='utf-8'))
    for point in mapping['io_list']:
        if point['name'] in {'rb100_j1_target', 'rb100_j1_actual'}:
            point['source_id'] = 'Unmapped_Joint_1'
    output = tmp_path / 'standard.aml'
    review = Review()

    result = prepare_robotcell(SOURCE, mapping, REQUEST, output, client=review)

    assert not result['ok'] and result['stage'] == 'input'
    assert '无法唯一绑定' in result['errors'][0]
    assert review.request is None and not output.exists()


@pytest.mark.parametrize(('review', 'status'), [
    (Review(status='needs_clarification', signals=[], questions=['请明确目标角度。']), 'needs_clarification'),
    (Review(signals=['rb100_j1_target']), 'blocked'),
])
def test_robotcell_aml_requires_resolved_semantic_review(tmp_path, review, status):
    mapping = json.loads(PROFILE.read_text(encoding='utf-8'))
    output = tmp_path / 'standard.aml'

    result = prepare_robotcell(SOURCE, mapping, REQUEST, output, client=review)

    assert result['status'] == status
    assert not result['ok'] and result['stage'] == 'review' and not output.exists()

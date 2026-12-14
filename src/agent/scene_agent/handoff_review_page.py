"""Render an offline review without round-tripping the proposal through JS numbers."""
from base64 import b64encode
from hashlib import sha256
import json
from pathlib import Path


def write_review_page(sheet, source, out: Path):
    """Create a self-contained HTML file. The accompanying review JSON stays authoritative."""
    def record(value):
        return json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False)

    # Keep exact source numerals for the raw view and as the starting text for edits.
    candidates = [dict(kind=c['kind'], origin=c['origin'], choice=c['choice'], note=c['note'],
                       options=[record(o) for o in c['options']],
                       replacement=record(c['replacement']) if 'replacement' in c else None)
                  for c in sheet['candidates']]
    data = dict(station=sheet['station']['name'], feedback=sheet.get('feedback', ''),
                proposal_digest=sheet['proposal_digest'], candidates=candidates,
                questions=sheet['questions'],
                devices=[[d['id'], d['name']] for d in source['devices']])
    # The payload is inert JSON. A literal </script> must never end the data block.
    payload = record(data).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    template = Path(__file__).with_suffix('.html').read_text(encoding='utf-8')
    script = template.split('<script>', 1)[1].split('</script>', 1)[0]
    fingerprint = b64encode(sha256(script.encode('utf-8')).digest()).decode('ascii')
    page = template.replace('__SCRIPT_HASH__', fingerprint).replace('__REVIEW_DATA__', payload)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(page)

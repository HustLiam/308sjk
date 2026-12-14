"""Render a self-contained motion review. The separate proposal stays authoritative."""
from base64 import b64encode
from hashlib import sha256
import json
from pathlib import Path


def _alternatives(sheet):
    """Only name genuine visual differences. Never put technical records in the DOM."""
    result = []
    for i, candidate in enumerate(sheet['candidates']):
        options = candidate['options']
        if len(options) <= 1:
            continue
        labels = [f'方案 {n + 1}' for n in range(len(options))]
        if candidate['kind'] == 'joints':
            cables = [any('kabel' in f.lower() or 'cable' in f.lower() or '电缆' in f
                          for f in opt.get('followers', [])) for opt in options]
            if len(set(cables)) == len(options):
                labels = ['电缆随滑台移动' if moves else '电缆留在底座' for moves in cables]
        result.append(dict(index=i, device=options[0].get('device'), labels=labels))
    return result


def write_review_page(sheet, source, out: Path, *, root=None, preview=None, focus=None):
    """Prepare real poses and meshes at generation time. No server needed for playback."""
    from .handoff_preview import build_motion_preview

    out = Path(out)
    if out.exists():
        raise FileExistsError(out)
    if preview is None:
        preview = build_motion_preview(sheet, source, Path(root) if root is not None else out.parent)
    data = dict(station=sheet['station']['name'], proposal_digest=sheet['proposal_digest'],
                questions=[q['question'] for q in sheet['questions']],
                devices=[dict(id=d['id'], name=d['name'], role=d.get('role')) for d in source['devices']],
                alternatives=_alternatives(sheet), preview=preview, focus=focus)
    page = _render_page(data)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(page)


def workbench_page(archive: Path, proposal_digest, mode):
    """Use only the saved poses and UI data, never the archived JS or markup."""
    # Existing offline pages already carry the full preview in this inert block.
    # Leave them untouched so old revisions retain independent offline playback.
    snapshot = archive.read_bytes()
    marker = b'<script type="application/json" id="payload">'
    start = snapshot.find(marker)
    begin = start + len(marker)
    end = snapshot.find(b'</script>', begin)
    if start < 0 or end < 0:
        raise ValueError('预览数据缺失，请重新生成预览。')
    data = json.loads(snapshot[begin:end])
    if not isinstance(data, dict) or data.get('proposal_digest') != proposal_digest:
        raise ValueError('预览与当前运动版本不匹配，请重新生成预览。')
    return _render_page(data, mode).encode('utf-8')


def _render_page(data, mode=None):
    payload = json.dumps(data, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    # A literal </script> must never end the inert JSON data block.
    payload = payload.replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    path = Path(__file__)
    template = path.with_suffix('.html').read_text(encoding='utf-8')
    if mode is not None:
        if mode not in ('active', 'history', 'confirmed'):
            raise ValueError('未知的运动预览模式。')
        template = template.replace('<body>', f'<body data-workbench="{mode}">', 1)
    viewer = path.with_name('handoff_viewer.js').read_text(encoding='utf-8')
    player = path.with_name('handoff_player.js').read_text(encoding='utf-8')
    template = template.replace('__VIEWER_JS__', viewer).replace('__PLAYER_JS__', player)
    script = template.split('<script>', 1)[1].split('</script>', 1)[0]
    fingerprint = b64encode(sha256(script.encode('utf-8')).digest()).decode('ascii')
    return template.replace('__SCRIPT_HASH__', fingerprint).replace('__REVIEW_DATA__', payload)

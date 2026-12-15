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


def _parameter_origin(details, row, origin):
    """Only describe evidence for the readings. Axis geometry does not prove travel."""
    if origin == 'dae':
        return '原始运动学 DAE', '文件声明'
    if origin == 'agent':
        return 'Agent 提案', '仿真假设'
    kind = details.get('kind')
    proposal = details.get('motion_proposal') or {}
    if proposal.get('kind') == 'static_dae':
        label = 'Agent 运动提案' if proposal.get('method') == 'agent' else '本地几何提案'
        return label, '仿真假设'
    if kind == 'static_rail_exercise' or (
            row.get('reference_file') and (details.get('motion_proposal') or {}).get('kind') == 'st010_1a'):
        return '同源公开 DAE', '同源参考'
    if details.get('supplied') or details.get('motion_sha256'):
        label = '装配索引与关节表' if details.get('index_sha256') else '用户关节表'
        return label, '资料给定'
    if kind == 'step_motion':
        return 'STEP 试转设置', '仿真假设'
    if kind == 'static_demo':
        return '示例试转设置', '仿真假设'
    if details.get('index_sha256'):
        return '装配索引', '资料给定'
    return '当前运动方案', '仿真设定'


def _with_parameters(preview, sheet, details):
    """Join a variant to its chosen rows without copying meshes or re-opening DAEs."""
    edits = {(r['device'], r['joint']): r['fields'] for r in details.get('parameter_edits', [])}
    variants = []
    for variant in preview['variants']:
        if not variant['axes']:
            variants.append(variant)
            continue
        selected = {}
        for candidate, choice in zip(sheet['candidates'], variant.get('choices', [])):
            if candidate['kind'] not in ('joints', 'existing'):
                continue
            if type(choice) is not int or not 1 <= choice <= len(candidate['options']):
                raise ValueError('预览与当前运动方案不匹配，请重新生成预览。')
            row = candidate['options'][choice - 1]
            selected[row['device'], row['id']] = (row, candidate['origin'])
        axes = []
        for axis in variant['axes']:
            key = axis['device'], axis['joint']
            row, origin = selected.get(key, ({}, None))
            limits = row.get('limits', axis.get('limits'))
            continuous = bool(row.get('continuous'))
            source, confidence = _parameter_origin(details, row, origin)
            fields = edits.get(key)
            if origin == 'index' and fields:
                confidence = '仿真设定'
                if 'limits' in fields and 'q_init' in fields:
                    source = '手动调整限位和初始读数'
                elif 'limits' in fields:
                    source = '手动调整限位，初始读数沿用' + source
                elif 'q_init' in fields:
                    source = '手动调整初始读数，限位沿用' + source
            editable = origin == 'index' and not continuous and bool(limits)
            parameters = dict(limits=limits, editable=editable, continuous=continuous,
                              source=source, confidence=confidence)
            axes.append(dict(axis, parameters=parameters))
        variants.append(dict(variant, axes=axes))
    return dict(preview, variants=variants)


def write_review_page(sheet, source, out: Path, *, root=None, preview=None, focus=None):
    """Prepare real poses and meshes at generation time. No server needed for playback."""
    from .handoff_preview import build_motion_preview

    out = Path(out)
    if out.exists():
        raise FileExistsError(out)
    if preview is None:
        preview = build_motion_preview(sheet, source, Path(root) if root is not None else out.parent)
    preview = _with_parameters(preview, sheet, source.get('source', {}))
    data = dict(station=sheet['station']['name'], proposal_digest=sheet['proposal_digest'],
                questions=[q['question'] for q in sheet['questions']],
                devices=[dict(id=d['id'], name=d['name'], role=d.get('role')) for d in source['devices']],
                alternatives=_alternatives(sheet), preview=preview, focus=focus)
    page = _render_page(data)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(page)


def workbench_page(archive: Path, sheet, mode):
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
    if not isinstance(data, dict) or data.get('proposal_digest') != sheet['proposal_digest']:
        raise ValueError('预览与当前运动版本不匹配，请重新生成预览。')
    if any('parameters' not in axis for v in data['preview']['variants'] for axis in v['axes']):
        # Older archives have the exact poses. Their small revision index and
        # review sheet supply provenance, including the selected alternative.
        from .common import read_json
        source = read_json(archive.with_name('index.json'))
        data['preview'] = _with_parameters(data['preview'], sheet, source.get('source', {}))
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
    parameters = path.with_name('handoff_parameters.js').read_text(encoding='utf-8')
    template = template.replace('__VIEWER_JS__', viewer).replace('__PLAYER_JS__', player)
    template = template.replace('__PARAMETERS_JS__', parameters)
    script = template.split('<script>', 1)[1].split('</script>', 1)[0]
    fingerprint = b64encode(sha256(script.encode('utf-8')).digest()).decode('ascii')
    return template.replace('__SCRIPT_HASH__', fingerprint).replace('__REVIEW_DATA__', payload)

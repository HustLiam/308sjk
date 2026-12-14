"""Build and read the unconfirmed first preview of the bundled ST010 rail exercise."""
import gzip
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import zlib

from .common import canonical, confined, digest
from .handoff_motion import load_devices, require
from .handoff_preview import build_motion_preview, reviewable
from .handoff_review import prepare_review, _proposal_digest


ROOT = Path(__file__).resolve().parents[3]
PUBLIC = ROOT / 'AML_RobotCell_en_public/AML_RobotCell_en'
EXAMPLE = ROOT / 'examples/robotcell/ST010/rail-preview.json.gz'
RAIL = 'dae_lib/KL1500_3.1_Product.dae'
DRAFT = 'dae_lib/KL1500_3.1_Product.motion_1.dae'


def _generator():
    # Only data can be reused. HTML, scripts, task IDs, downloads and decisions
    # always belong to the current workbench.
    modules = ('handoff_input', 'st010_reference', 'handoff_motion', 'handoff_review',
               'handoff_preview', 'handoff_preview_mesh', 'assembly_handoff',
               'dae_motion_writer', 'collada_import', 'resources')
    return digest({m: Path(__file__).with_name(m+'.py').read_text(encoding='utf-8') for m in modules})


def _original(path, expected):
    # Git may check out XML with LF or CRLF. Only accept the exact bytes
    # used to build the example (possibly after reversing that conversion).
    require(path.stat().st_size <= 64 * 1024 * 1024, '公开样例单个文件超过 64 MiB')
    raw = path.read_bytes()
    if sha256(raw).hexdigest() == expected:
        return raw
    lf = raw.replace(b'\r\n', b'\n')
    for data in (lf, lf.replace(b'\n', b'\r\n')):
        if sha256(data).hexdigest() == expected:
            return data
    raise ValueError('导轨练习源文件已变化')


def restore(folder):
    """Snapshot verified inputs into a fresh job, or leave it empty for a live rebuild."""
    try:
        packed = EXAMPLE.read_bytes()
        if sha256(packed).hexdigest() != EXAMPLE.with_suffix('.sha256').read_text(encoding='ascii').strip():
            return None
        data = json.loads(gzip.decompress(packed))
        if data['generator'] != _generator():
            return None
        source, sheet = data['source'], data['sheet']
        info = source['source']
        require(info['kind'] == 'static_rail_exercise' and sheet['status'] == 'pending'
                and not sheet['feedback'] and sheet['proposal_digest'] == _proposal_digest(sheet),
                '导轨样例版本不匹配')
        _original(PUBLIC/'AmlDocument.aml', info['sha256'])
        hashes = dict(info['resource_sha256'])
        require(RAIL in hashes and DRAFT not in hashes, '导轨样例输入异常')
        with TemporaryDirectory(dir=folder, prefix='.rail-') as tmp:
            root = Path(tmp)/'input'
            for name, checksum in hashes.items():
                require(name.startswith('dae_lib/') and name.endswith('.dae'), '导轨资源类型不符')
                blob = _original(confined(PUBLIC, name), checksum)
                if name == RAIL:
                    blob = data['static'].encode('utf-8')
                    hashes[name] = sha256(blob).hexdigest()
                target = confined(root, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open('xb') as stream:
                    stream.write(blob)
            require(sheet['source_digest'] == digest(dict(index=source, resources=hashes)),
                    '导轨输入快照不匹配')
            root.rename(folder/'input')
        return data, hashes
    except (OSError, EOFError, zlib.error, KeyError, TypeError, ValueError):
        # An absent, outdated or damaged sample must not disable live authoring.
        return None


def build():
    """Regenerate from the public AML and DAEs, never from a user's saved task."""
    from .handoff_input import stage_input

    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        source, root = stage_input(folder, example='rail')
        _, scenes = load_devices(root, source['devices'])
        nodes = list(dict.fromkeys(n.get('name') or n['source_id'] for group in scenes.values()
                                   for n in group.values() if n['source_id']))[:80]
        sheet = prepare_review(source, root)
        preview = build_motion_preview(sheet, source, root, drafts=folder/'drafts', progress=print)
        good, bad = preview['variants']
        require(reviewable(good) and good['checks'] == 7 and not reviewable(bad)
                and 'Kabel' in bad['error'] and len(bad['axes']) == 7, '电缆对照检查异常')
        data = dict(generator=_generator(), source=source, nodes=nodes, sheet=sheet, preview=preview,
                    static=(root/RAIL).read_bytes().decode('utf-8'),
                    draft=(folder/'drafts/1'/DRAFT).read_bytes().decode('utf-8'))
        packed = gzip.compress(canonical(data).encode('utf-8'), mtime=0)
        EXAMPLE.write_bytes(packed)
        EXAMPLE.with_suffix('.sha256').write_text(sha256(packed).hexdigest()+'\n', encoding='ascii')


if __name__ == '__main__':
    build()

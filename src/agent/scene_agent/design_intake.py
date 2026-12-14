"""Persist design inputs before entering an existing scene authoring workflow."""

import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import shutil
from tempfile import TemporaryDirectory
from threading import Lock
import time
import uuid

from .common import canonical, confined, read_json, write_json


FILE_LIMIT = 256 * 1024 * 1024
BATCH_LIMIT = 1024 * 1024 * 1024
ITEM_LIMIT = 512
STEP_LIMIT = 64 * 1024 * 1024
SMALL_JSON_LIMIT = 512 * 1024
CATEGORIES = {'geometry', 'aml', 'mechanical', 'electrical', 'process', 'reference'}
ROLES = {'geometry', 'kinematics', 'layout', 'io', 'process', 'acceptance'}
DEFAULT_ROLES = {'geometry': 'geometry', 'aml': 'geometry', 'mechanical': 'kinematics',
                 'electrical': 'io', 'process': 'process', 'reference': 'acceptance'}
IDENT = re.compile(r'[0-9a-f]{32}\Z')
HANDOFF = ('step', 'dae', 'aml', 'joints', 'io', 'process', 'resources', 'references')
EXTENSIONS = {
    **dict.fromkeys(('.stp', '.step'), 'step'), '.dae': 'dae', '.aml': 'aml',
    **dict.fromkeys(('.stl', '.obj', '.igs', '.iges', '.3mf', '.glb', '.gltf', '.ply', '.fbx'), 'geometry_reference'),
    '.xsd': 'xsd', '.xml': 'xml', '.json': 'json', '.pdf': 'pdf',
    **dict.fromkeys(('.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.tif', '.tiff', '.dds', '.tga'), 'image'),
    **dict.fromkeys(('.txt', '.md'), 'text'),
    **dict.fromkeys(('.docx', '.doc', '.odt', '.rtf'), 'document'),
    **dict.fromkeys(('.xlsx', '.xls', '.csv', '.tsv', '.ods'), 'sheet'),
    **dict.fromkeys(('.zip', '.amlx', '.7z', '.rar', '.tar', '.gz'), 'archive'),
}
COMMIT_LOCK = Lock()


class IntakeError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _name(value):
    if not isinstance(value, str) or not value or len(value) > 512:
        raise IntakeError('附件名或相对路径无效')
    parts = value.split('/')
    for part in parts:
        if (not part or part in ('.', '..') or part.endswith(('.', ' '))
                or re.search(r'[<>:"\\|?*\x00-\x1f\x7f]', part) or PureWindowsPath(part).is_reserved()):
            raise IntakeError('附件名须使用有效文件名与同组相对目录')
    return value


def _copy(stream, target, length):
    sha256 = hashlib.sha256()
    with target.open('xb') as output:
        remaining = length
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise IntakeError('附件传输未完成，请重新上传')
            output.write(chunk)
            sha256.update(chunk)
            remaining -= len(chunk)
    return sha256.hexdigest()


def _unique_pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('JSON contains repeated fields')
    return result


def _classify(item, path):
    fmt = item['format']
    if not item['size']:
        return 'references', None, '附件为空，已保留原文件。'
    if fmt == 'step' and item['size'] > STEP_LIMIT:
        return 'references', None, 'STEP 大于现有工作区入口的 64 MiB 限制，已保存原件。'
    if fmt in ('step', 'dae', 'aml'):
        return fmt, None, None
    if fmt in ('xsd', 'xml') or fmt == 'image' and item['category'] != 'reference':
        return 'resources', None, None
    if fmt == 'json' and item['size'] <= SMALL_JSON_LIMIT:
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'), object_pairs_hook=_unique_pairs)
            canonical(data)
            if isinstance(data, dict) and set(data) in ({'joints'}, {'io_list'}):
                key, = data
                rows = data[key]
                if isinstance(rows, list) and rows:
                    if key == 'joints':
                        from .step_authoring import JOINT_FIELDS

                        if all(isinstance(row, dict) and set(row) == JOINT_FIELDS for row in rows):
                            return 'joints', data, None
                    elif all(isinstance(row, dict) and {'name', 'role', 'dir', 'type', 'address'} <= row.keys()
                             for row in rows):
                        return 'io', data, None
        except (UnicodeError, ValueError, RecursionError):
            pass
        return 'references', None, '已保存 JSON 原件，未识别为可带入的关节定义或 IO 清单。'
    if fmt == 'text' and item['category'] == 'process' and item['size'] <= 48_003:
        try:
            data = path.read_text(encoding='utf-8-sig')
            if data.strip() and len(data) <= 12_000 and '\x00' not in data:
                return 'process', data, None
        except UnicodeError:
            pass
    return 'references', None, None


def _saved(item, path, sha256):
    kind, data, note = _classify(item, path)
    item.update(state='saved', sha256=sha256, handoff_kind=kind)
    if data is not None:
        item['handoff_data'] = data
    if note:
        item['note'] = note


def _batch(root, ident):
    if not isinstance(ident, str) or not IDENT.fullmatch(ident):
        raise IntakeError('设计资料批次不存在', 404)
    folder = confined(Path(root) / 'design_intake', ident)
    path = folder / 'manifest.json'
    if not path.is_file():
        raise IntakeError('设计资料批次不存在', 404)
    return folder, path


def _result(folder, manifest):
    items = manifest['items']
    saved = all(item['state'] == 'saved' for item in items)
    handoff = {key: [] for key in HANDOFF}
    result = []
    for item in items:
        public = {key: value for key, value in item.items()
                  if key not in ('archive', 'original_path', 'handoff_kind', 'handoff_data')}
        if item['state'] == 'saved':
            path = confined(folder, item['archive'])
            public['path'] = str(path)
            if saved:
                kind = item['handoff_kind']
                # Existing complete AML/DAE packages keep access to their sibling resources.
                entry = {'index': item['index'], 'name': item['name'],
                         'path': item.get('original_path', str(path)) if kind in ('aml', 'dae')
                         or Path(item['name']).name.lower() == 'index.json' else str(path)}
                if 'original_path' in item:
                    entry['archive_path'] = str(path)
                if 'handoff_data' in item:
                    entry['data'] = item['handoff_data']
                handoff[kind].append(entry)
        result.append(public)
    return {'id': manifest['id'], 'request': manifest['request'], 'items': result,
            'status': 'saved' if saved else 'awaiting_uploads', 'handoff': handoff}


def inspect(root, data):
    """Create one archive and snapshot pre-selected local files."""
    rows, request = data.get('items'), data.get('request', '')
    if not isinstance(request, str) or len(request) > 12_000:
        raise IntakeError('工艺说明必须是最多 12000 字的文本')
    if not isinstance(rows, list) or len(rows) > ITEM_LIMIT or not rows and not request.strip():
        raise IntakeError('请选择附件或填写工艺说明，每批最多 512 个附件')
    entries, upload_names, total = [], set(), 0
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get('category'), str) or row['category'] not in CATEGORIES:
            raise IntakeError('请选择有效的设计资料类别')
        role = row.get('role', DEFAULT_ROLES[row['category']])
        if not isinstance(role, str) or role not in ROLES:
            raise IntakeError('请选择有效的资料输入栏')
        fields = row.keys() - {'role'}
        if fields == {'category', 'path'} and isinstance(row['path'], str):
            original = Path(row['path'].strip()).expanduser()
            if not original.is_absolute() or not original.is_file():
                raise IntakeError('请选择后端主机上存在的文件完整路径')
            original = original.resolve()
            name, size = _name(original.name), original.stat().st_size
            location = {'original_path': str(original), 'archive': f'paths/{index}/{name}', 'source': 'path'}
        elif fields == {'category', 'name', 'size'}:
            name, size = _name(row['name']), row['size']
            folded = name.casefold()
            if any(folded == old or folded.startswith(old+'/') or old.startswith(folded+'/') for old in upload_names):
                raise IntakeError('同批上传的附件相对路径重复或冲突')
            upload_names.add(folded)
            location = {'archive': 'uploads/'+name, 'source': 'upload'}
        else:
            raise IntakeError('附件须提供上传文件信息或一个后端完整路径')
        if type(size) is not int or not 0 <= size <= FILE_LIMIT:
            raise IntakeError('每份附件不得超过 256 MiB', 413)
        total += size
        if total > BATCH_LIMIT:
            raise IntakeError('同批附件总计不得超过 1 GiB', 413)
        entries.append({'index': index, 'category': row['category'], 'role': role, 'name': name, 'size': size,
                        'format': EXTENSIONS.get(Path(name).suffix.casefold(), 'other'), 'state': 'pending', **location})

    base = Path(root) / 'design_intake'
    base.mkdir(parents=True, exist_ok=True)
    ident = uuid.uuid4().hex
    folder = confined(base, ident)
    folder.mkdir()
    try:
        for item in entries:
            if item['source'] == 'path':
                original = Path(item['original_path'])
                path = confined(folder, item['archive'])
                path.parent.mkdir(parents=True, exist_ok=True)
                stat = original.stat()
                with original.open('rb') as source:
                    checksum = _copy(source, path, item['size'])
                    if source.read(1) or original.stat().st_mtime_ns != stat.st_mtime_ns:
                        raise IntakeError('保存期间源文件发生变化，请重试', 409)
                _saved(item, path, checksum)
        manifest = {'id': ident, 'request': request, 'created_at': time.time(), 'items': entries}
        # Until the manifest is published, the UUID directory is not a readable batch.
        write_json(folder/'manifest.json', manifest)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return _result(folder, manifest)


def state(root, ident):
    folder, path = _batch(root, ident)
    return _result(folder, read_json(path))


def upload(root, ident, index, length, stream):
    folder, manifest_path = _batch(root, ident)
    with COMMIT_LOCK:
        manifest = read_json(manifest_path)
        if type(index) is not int or not 0 <= index < len(manifest['items']):
            raise IntakeError('附件不存在', 404)
        item = manifest['items'][index]
        if item['source'] != 'upload' or length != item['size']:
            raise IntakeError('上传字节数与已登记的附件不匹配', 409)
    with TemporaryDirectory(dir=folder, prefix='.upload-') as temporary:
        received = Path(temporary) / 'content'
        checksum = _copy(stream, received, length)
        _saved(item, received, checksum)
        with COMMIT_LOCK:
            manifest = read_json(manifest_path)
            existing = manifest['items'][index]
            if existing['state'] == 'saved':
                if existing['sha256'] != checksum:
                    raise IntakeError('此附件已保存，上传内容已变化，请创建新批次', 409)
            else:
                path = confined(folder, item['archive'])
                path.parent.mkdir(parents=True, exist_ok=True)
                received.replace(path)
                manifest['items'][index] = item
                write_json(manifest_path, manifest)
    return _result(folder, manifest)

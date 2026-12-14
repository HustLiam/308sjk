"""Extract STEP Part 21 product definitions and occurrences with OCCT XDE."""
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
import re
from shutil import copyfile
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, uuid5

import numpy as np
from OCP.IFSelect import IFSelect_RetDone
from OCP.STEPCAFControl import STEPCAFControl_Reader
from OCP.STEPConstruct import STEPConstruct_ExternRefs
from OCP.TCollection import TCollection_AsciiString, TCollection_ExtendedString
from OCP.TColStd import TColStd_SequenceOfAsciiString
from OCP.TDataStd import TDataStd_Name
from OCP.TDF import TDF_Label, TDF_LabelSequence, TDF_Tool
from OCP.TDocStd import TDocStd_Document
from OCP.TopLoc import TopLoc_Location
from OCP.XCAFDoc import XCAFDoc_DocumentTool, XCAFDoc_ShapeTool

from .handoff_motion import require
from .resource_resolution import rigid_matrix


def _checksum(path):
    checksum = sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            checksum.update(block)
    return checksum.hexdigest()


def _open_model(path):
    reader = STEPCAFControl_Reader()
    require(reader.ReadFile(str(path)) == IFSelect_RetDone, f'STEP 解析失败 {path.name}')
    reader.ChangeReader().SetSystemLengthUnit(1.0)  # OCCT system units in mm.
    return reader


def _read_file(path, root, files, stack):
    """Resolve referenced products before XDE starts loading the external shapes."""
    relative = path.relative_to(root).as_posix()
    require(path not in stack, f'STEP 外部引用成环 {relative}')
    require(path.is_file(), f'缺少 STEP 文件 {relative}')
    checksum = _checksum(path)
    with path.open('rb') as stream:
        header = stream.read(1024 * 1024)
    schema = re.search(rb"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", header, re.I)
    require(schema, f'无法识别 STEP Part 21 文件头 {relative}')
    protocol = schema[1].decode('ascii').split()[0]
    if not stack:
        require(protocol.upper().startswith('AP242'), f'总装须为 STEP AP242，实际为 {protocol}')
    reader = _open_model(path)
    model = reader.Reader()
    lengths = TColStd_SequenceOfAsciiString()
    model.FileUnits(lengths, TColStd_SequenceOfAsciiString(), TColStd_SequenceOfAsciiString())
    units = [lengths.Value(i).ToCString() for i in range(1, lengths.Length() + 1)]
    refs = STEPConstruct_ExternRefs(model.WS())
    refs.LoadExternRefs()
    external = []
    products = []
    for i in range(1, refs.NbExternRefs() + 1):
        name = refs.FileName(i)
        require(name and not Path(name).is_absolute() and ':' not in name,
                f'{relative} 需要包内相对引用 {name}')
        target = (path.parent / name).resolve()
        require(target.is_relative_to(root), f'STEP 引用越出总装目录 {relative} → {name}')
        key = target.relative_to(root).as_posix()
        if key not in files:
            _read_file(target, root, files, stack | {path})
        external.append(key)
        product = refs.ProdDef(i)
        if product and product.Formation() and product.Formation().OfProduct():
            name_attr = product.Formation().OfProduct().Name()
            if name_attr:
                products.append(dict(name=name_attr.ToCString(), file=key))
    files[relative] = dict(schema=protocol, length_units=units, sha256=checksum,
                           references=external, external_products=products)
    return reader


def _transfer(path, files, reader, doc):
    # OCCT 7.9 can return success with empty compounds when resolving external
    # files under a Unicode parent. Keep the relative references intact.
    if len(files) == 1 or str(path.parent).isascii():
        require(reader.Transfer(doc), f'无法转换 STEP 总装 {path.name}')
        return
    with TemporaryDirectory(prefix='ap242-') as tmp:
        for name, info in files.items():
            destination = Path(tmp) / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            copyfile(path.parent / name, destination)
            require(_checksum(destination) == info['sha256'], f'STEP 文件在复制时改变 {name}')
        staged = _open_model(Path(tmp) / path.name)
        require(staged.Transfer(doc), f'无法转换 STEP 总装 {path.name}')


def _name(label):
    attr = TDataStd_Name()
    if label.FindAttribute(TDataStd_Name.GetID_s(), attr):
        return attr.Get().ToExtString().strip()
    return ''


def _definition(label):
    product = TDF_Label()
    if not XCAFDoc_ShapeTool.GetReferredShape_s(label, product):
        product = label
    key = TCollection_AsciiString()
    TDF_Tool.Entry_s(product, key)
    return product, key.ToCString()


def _placement(shape):
    trsf = shape.Location().Transformation()
    pose = np.eye(4)
    pose[:3] = [[trsf.Value(i, j) for j in range(1, 5)] for i in range(1, 4)]
    pose[:3, 3] /= 1000
    return rigid_matrix(pose)


def read_step(path, station_id, up_axis):
    """Return a preorder occurrence tree, shared unplaced B-reps, and source inventory."""
    path = Path(path).resolve()
    files = {}
    reader = _read_file(path, path.parent, files, set())
    doc = TDocStd_Document(TCollection_ExtendedString('MDTV-XCAF'))
    _transfer(path, files, reader, doc)
    by_product = defaultdict(set)
    for relative, info in files.items():
        require(_checksum(path.parent / relative) == info['sha256'], f'STEP 读取期间文件发生变化 {relative}')
        for product in info['external_products']:
            by_product[product['name']].add(product['file'])
    tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    roots = TDF_LabelSequence()
    tool.GetFreeShapes(roots)
    require(roots.Length(), 'STEP 中没有可定位的根实例')
    instances, shapes = [], {}
    basis = np.eye(4)
    if up_axis == 'Y':
        basis[:3, :3] = [[1, 0, 0], [0, 0, -1], [0, 1, 0]]
    elif up_axis == 'X':
        basis[:3, :3] = [[0, 0, -1], [0, 1, 0], [1, 0, 0]]
    else:
        require(up_axis == 'Z', '请指定 X、Y 或 Z 向上')

    def walk(label, parent, occurrence, ancestors):
        product, definition = _definition(label)
        require(definition not in ancestors, f'装配树成环 {occurrence}')
        raw_name, product_name = _name(label), _name(product)
        name = raw_name if raw_name and not raw_name.isdecimal() else product_name or raw_name
        name = name or f'Unnamed_{occurrence}'
        shape = tool.GetShape_s(label)
        require(not shape.IsNull(), f'{occurrence} {name} 缺少实体或外部引用')
        local = _placement(shape)
        # Only the root frame is converted. The part coordinates stay in the CAD basis.
        if parent is None:
            local = basis @ local
        world = np.asarray(parent['world']) @ local if parent else local
        instance_id = str(uuid5(NAMESPACE_URL, f'308sjk/step/{station_id}/{occurrence}'))
        children = TDF_LabelSequence()
        tool.GetComponents_s(product, children)
        row = dict(id=instance_id, parent_id=parent['id'] if parent else None, name=name,
                   occurrence=occurrence, occurrence_name=raw_name, product_name=product_name,
                   source_path=[*(parent['source_path'] if parent else []), name],
                   definition=definition, local=local.tolist(), world=world.tolist(),
                   kind='assembly' if children.Length() else 'part')
        instances.append(row)
        if not children.Length():
            row['source_geometry'] = f'{path.name}#xde:{definition}'
            # Product names may repeat. Never infer the identity of a part from its name.
            if product_name in by_product:
                row['external_file_candidates'] = sorted(by_product[product_name])
            if definition not in shapes:
                shapes[definition] = shape.Located(TopLoc_Location())
        for i in range(1, children.Length() + 1):
            walk(children.Value(i), row, f'{occurrence}.{i}', ancestors | {definition})

    for i in range(1, roots.Length() + 1):
        walk(roots.Value(i), None, str(i), set())
    return instances, shapes, files

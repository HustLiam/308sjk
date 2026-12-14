"""Read a STEP assembly with OCCT and retain its as-exported placements."""

from collections import defaultdict
import hashlib
from itertools import combinations
from pathlib import Path
import re

import numpy as np

from .common import SceneError


UP_AXES = {
    'Z_UP': np.eye(3),
    'Y_UP': np.array([[1, 0, 0], [0, 0, -1], [0, 1, 0]]),
    'X_UP': np.array([[0, 0, -1], [0, 1, 0], [1, 0, 0]]),
}


def _occt_shapes(path, gbk):
    try:
        try:
            from OCP.TDF import TDF_LabelSequence as Sequence_TDF_Label
        except ImportError:  # OCP 8 moved generated sequence bindings.
            from OCP.collections import Sequence_TDF_Label
        from OCP.IFSelect import IFSelect_ReturnStatus
        from OCP.Interface import Interface_Static
        from OCP.Resource import Resource_FormatType_GBK
        from OCP.STEPCAFControl import STEPCAFControl_Reader
        from OCP.TCollection import TCollection_ExtendedString
        from OCP.TDataStd import TDataStd_Name
        from OCP.TDF import TDF_Label
        from OCP.TDocStd import TDocStd_Document
        from OCP.TopLoc import TopLoc_Location
        from OCP.XCAFDoc import XCAFDoc_DocumentTool, XCAFDoc_ShapeTool
    except ImportError as exc:
        raise SceneError('STEP 解析需要 OCCT Python 环境，请安装 requirements-step.txt。', 'resource_import') from exc

    reader = STEPCAFControl_Reader()
    reader.SetNameMode(True)
    previous = Interface_Static.IVal_s('read.step.codepage')
    if gbk:
        Interface_Static.SetIVal_s('read.step.codepage', int(Resource_FormatType_GBK))
    try:
        if reader.ReadFile(str(path)) != IFSelect_ReturnStatus.IFSelect_RetDone:
            raise SceneError('OCCT 无法读取这份 STEP，请检查导出文件。', 'resource_import')
        reader.Reader().SetSystemLengthUnit(1.0)  # OCCT output coordinates in millimetres.
        document = TDocStd_Document(TCollection_ExtendedString('MDTV-XCAF'))
        if not reader.Transfer(document):
            raise SceneError('STEP 装配无法转入 OCCT，需核对导出的装配资源。', 'resource_import')
    finally:
        if gbk:
            Interface_Static.SetIVal_s('read.step.codepage', previous)

    def labels(values):
        return (values.Value(index) for index in range(1, values.Length() + 1))

    def walk(label, parent, names):
        local = XCAFDoc_ShapeTool.GetLocation_s(label)
        location = parent.Multiplied(local)
        definition = TDF_Label()
        if not XCAFDoc_ShapeTool.GetReferredShape_s(label, definition):
            definition = label
        attribute = TDataStd_Name()
        named = definition.FindAttribute(TDataStd_Name.GetID_s(), attribute)
        name = attribute.Get().ToExtString().strip() if named else ''
        name = name or '零件 ' + str(label.Tag())
        ancestry = [*names, name]
        if XCAFDoc_ShapeTool.IsAssembly_s(definition):
            children = Sequence_TDF_Label()
            XCAFDoc_ShapeTool.GetComponents_s(definition, children)
            for member in labels(children):
                yield from walk(member, location, ancestry)
        else:
            yield ancestry, XCAFDoc_ShapeTool.GetShape_s(definition).Located(location)

    tool = XCAFDoc_DocumentTool.ShapeTool_s(document.Main())
    roots = Sequence_TDF_Label()
    tool.GetFreeShapes(roots)
    for label in labels(roots):
        yield from walk(label, TopLoc_Location(), [])


def _part_geometry(shape, basis):
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.GeomAbs import GeomAbs_SurfaceType
    from OCP.TopAbs import TopAbs_Orientation, TopAbs_ShapeEnum
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS

    if shape.IsNull() or not BRepMesh_IncrementalMesh(shape, 0.25, False, 0.35).IsDone():
        raise SceneError('STEP 零件缺少可网格化的形体。', 'resource_import')
    points, indices, faces, cylinders = [], {}, [], {}
    explorer = TopExp_Explorer(shape, TopAbs_ShapeEnum.TopAbs_FACE)
    while explorer.More():
        face = TopoDS.Face(explorer.Current())
        explorer.Next()
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() == GeomAbs_SurfaceType.GeomAbs_Cylinder:
            cylinder = surface.Cylinder()
            direction = basis @ cylinder.Axis().Direction().Coord()
            if direction[np.argmax(np.abs(direction))] < 0:
                direction = -direction
            center = basis @ cylinder.Location().Coord()
            foot = center - np.dot(center, direction) * direction
            radius = cylinder.Radius()
            key = (*direction.round(5), *foot.round(2), round(radius, 2))
            cylinders[key] = {'axis': direction.round(8).tolist(), 'origin_mm': center.round(6).tolist(),
                              'radius_mm': round(radius, 6)}
        location = TopLoc_Location()
        mesh = BRep_Tool.Triangulation_s(face, location)
        if mesh is None:
            continue
        transform = location.Transformation()
        node_ids = {}
        for index in range(1, mesh.NbNodes() + 1):
            point = tuple((basis @ mesh.Node(index).Transformed(transform).Coord()).round(6))
            if point not in indices:
                indices[point] = len(points)
                points.append(point)
            node_ids[index] = indices[point]
        reversed_face = face.Orientation() == TopAbs_Orientation.TopAbs_REVERSED
        for index in range(1, mesh.NbTriangles() + 1):
            a, b, c = (node_ids[n] for n in mesh.Triangle(index).Get())
            if len({a, b, c}) == 3:
                faces.append((a, c, b) if reversed_face else (a, b, c))
    if len(points) < 4 or not faces or not np.isfinite(points).all():
        raise SceneError('STEP 零件没有可用于三维预览的有限网格。', 'resource_import')
    bounds = [np.min(points, axis=0).tolist(), np.max(points, axis=0).tolist()]
    return {'vertices_mm': points, 'faces': faces}, bounds, cylinders


def _axis_candidates(features):
    """Match coaxial CAD surfaces of the same radius. These are proposals."""
    candidates = {}
    for key, parts in features.items():
        if key[-1] < 3 or len(parts) < 2:
            continue
        for parent, child in combinations(sorted(parts), 2):
            item = {'parent': parent, 'child': child, **parts[parent]}
            rank = (parent, child, key[:6])
            if rank not in candidates or item['radius_mm'] > candidates[rank]['radius_mm']:
                candidates[rank] = item
    by_radius = sorted(candidates.values(), key=lambda item: -item['radius_mm'])
    return by_radius[:32]


def read_step(path, name, up_axis):
    if up_axis not in UP_AXES:
        raise SceneError('请选择 STEP 的向上轴。', 'resource_import')
    path = Path(path)
    raw = path.read_bytes()
    if not raw.lstrip().startswith(b'ISO-10303-21;'):
        raise SceneError('请选择 ISO 10303-21 STEP 文件。', 'resource_import')
    try:
        raw.decode('utf-8')
        gbk = False
    except UnicodeDecodeError:
        gbk = b'SolidWorks' in raw[:2048]
    parts, meshes, features = [], {}, defaultdict(dict)
    for index, (ancestry, shape) in enumerate(_occt_shapes(path, gbk), 1):
        key = f'p{index:03d}'
        try:
            mesh, bounds, cylinders = _part_geometry(shape, UP_AXES[up_axis])
        except SceneError as exc:
            raise SceneError(f'{ancestry[-1]} · {exc}', 'resource_import') from exc
        parts.append({'id': key, 'name': ancestry[-1], 'path': ancestry, 'bounds_mm': bounds})
        meshes[key] = mesh
        for line, cylinder in cylinders.items():
            features[line][key] = cylinder
    if not parts:
        raise SceneError('STEP 没有已加载的零件。', 'resource_import')
    schema = re.search(rb'FILE_SCHEMA\s*\(\s*\(\s*\x27([^\x27]+)', raw[:8192], flags=re.I)
    mechanisms = bool(re.search(rb'\b(?:KINEMATIC_[A-Z_]+|REVOLUTE_PAIR|PRISMATIC_PAIR)\s*\(', raw, flags=re.I))
    facts = {'name': name, 'step_sha256': hashlib.sha256(raw).hexdigest(), 'source_up': up_axis,
             'step_schema': schema[1].decode('ascii', errors='replace') if schema else '',
             'kinematics_detected': mechanisms, 'parts': parts, 'axis_candidates': _axis_candidates(features)}
    return facts, meshes

"""Tessellate a part definition in millimetres into a metre-based COLLADA mesh."""

import math
from pathlib import Path
from tempfile import NamedTemporaryFile
import xml.etree.ElementTree as ET

import numpy as np


def _mesh(shape, deflection_mm):
    from OCP.BRep import BRep_Tool
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS

    if shape.IsNull() or not math.isfinite(deflection_mm) or deflection_mm <= 0:
        raise ValueError('需要有效零件和有限的正网格偏差（毫米）')
    mesher = BRepMesh_IncrementalMesh(shape, deflection_mm)
    if not mesher.IsDone():
        raise ValueError('零件三角化失败')

    positions, indices = [], []
    vertex_count = triangle_count = 0
    faces = TopExp_Explorer(shape, TopAbs_FACE)
    while faces.More():
        face = TopoDS.Face_s(faces.Current())
        location = TopLoc_Location()
        mesh = BRep_Tool.Triangulation_s(face, location)
        if mesh is None or not mesh.NbTriangles():
            raise ValueError('零件中有面无法三角化')
        transform = location.Transformation()
        points = np.array([mesh.Node(i).Transformed(transform).Coord()
                           for i in range(1, mesh.NbNodes() + 1)]) * 0.001
        if not np.isfinite(points).all():
            raise ValueError('零件含非有限顶点坐标')
        triangles = np.array([mesh.Triangle(i).Get() for i in range(1, mesh.NbTriangles() + 1)]) - 1
        if (face.Orientation() == TopAbs_REVERSED) != transform.IsNegative():
            triangles = triangles[:, [0, 2, 1]]
        # Curved faces can have collapsed triangles at a pole. Match the importer's threshold in metres.
        a, b, c = points[triangles].transpose(1, 0, 2)
        triangles = triangles[np.linalg.norm(np.cross(b - a, c - a), axis=1) > 1e-16]
        if len(triangles):
            positions.append(' '.join(format(x, '.16g') for x in points.flat))
            indices.append(' '.join(map(str, (triangles + vertex_count).flat)))
            vertex_count += len(points)
            triangle_count += len(triangles)
        faces.Next()
    if not triangle_count:
        raise ValueError('零件不含有效三角面')
    return vertex_count, triangle_count, positions, indices


def write_part(shape, path, deflection_mm):
    """Write a local Z-up part without an instance placement. Return its triangle count."""
    vertex_count, triangle_count, positions, indices = _mesh(shape, deflection_mm)
    root = ET.Element('COLLADA', xmlns='http://www.collada.org/2008/03/COLLADASchema', version='1.5.0')
    asset = ET.SubElement(root, 'asset')
    # COLLADA requires timestamps. Use a fixed epoch for reproducible generated resources.
    for name in ('created', 'modified'):
        ET.SubElement(asset, name).text = '1970-01-01T00:00:00Z'
    ET.SubElement(asset, 'unit', name='meter', meter='1')
    ET.SubElement(asset, 'up_axis').text = 'Z_UP'

    geometries = ET.SubElement(root, 'library_geometries')
    mesh = ET.SubElement(ET.SubElement(geometries, 'geometry', id='geometry'), 'mesh')
    source = ET.SubElement(mesh, 'source', id='positions')
    array = ET.SubElement(source, 'float_array', id='coordinates', count=str(3 * vertex_count))
    array.text = ' '.join(positions)
    technique = ET.SubElement(source, 'technique_common')
    accessor = ET.SubElement(technique, 'accessor', source='#coordinates', count=str(vertex_count), stride='3')
    for axis in 'XYZ':
        ET.SubElement(accessor, 'param', name=axis, type='float')
    vertices = ET.SubElement(mesh, 'vertices', id='vertices')
    ET.SubElement(vertices, 'input', semantic='POSITION', source='#positions')
    triangles = ET.SubElement(mesh, 'triangles', count=str(triangle_count))
    ET.SubElement(triangles, 'input', semantic='VERTEX', source='#vertices', offset='0')
    ET.SubElement(triangles, 'p').text = ' '.join(indices)

    scenes = ET.SubElement(root, 'library_visual_scenes')
    scene = ET.SubElement(scenes, 'visual_scene', id='scene')
    node = ET.SubElement(scene, 'node', id='part_root')
    ET.SubElement(node, 'instance_geometry', url='#geometry')
    ET.SubElement(ET.SubElement(root, 'scene'), 'instance_visual_scene', url='#scene')

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    ET.indent(root, space='  ')
    with NamedTemporaryFile(dir=target.parent, delete=False) as temp:
        pending = Path(temp.name)
    try:
        ET.ElementTree(root).write(pending, encoding='utf-8', xml_declaration=True)
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    return triangle_count

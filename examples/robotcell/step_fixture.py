"""Generate a synthetic ST010-style AP242 assembly for geometry handoff tests.

All dimensions are in millimetres. The model uses synthetic test dimensions.
Robot and RobotCopy share one product. In external mode OCCT 7.9 writes an
AP242 assembly referencing AP214 parts and uses numeric occurrence names.
"""
import argparse
from math import radians
from pathlib import Path
from tempfile import TemporaryDirectory

from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.IFSelect import IFSelect_RetDone
from OCP.Interface import Interface_Static
from OCP.STEPCAFControl import STEPCAFControl_Writer
from OCP.STEPControl import STEPControl_AsIs
from OCP.TCollection import TCollection_ExtendedString
from OCP.TDataStd import TDataStd_Name
from OCP.TDocStd import TDocStd_Document
from OCP.TopLoc import TopLoc_Location
from OCP.XCAFDoc import XCAFDoc_DocumentTool
from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Trsf, gp_Vec


def _assembly():
    document = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    shapes = XCAFDoc_DocumentTool.ShapeTool_s(document.Main())

    def product(name, solid=None):
        label = shapes.NewShape() if solid is None else shapes.AddShape(solid.Shape(), False)
        TDataStd_Name.Set_s(label, TCollection_ExtendedString(name))
        return label

    def install(parent, child, name, xyz=(0, 0, 0), angle=0):
        pose = gp_Trsf()
        pose.SetRotation(gp_Ax1(gp_Pnt(), gp_Dir(0, 0, 1)), radians(angle))
        pose.SetTranslationPart(gp_Vec(*xyz))
        instance = shapes.AddComponent(parent, child, TopLoc_Location(pose))
        TDataStd_Name.Set_s(instance, TCollection_ExtendedString(name))

    station = product("ST010")
    rail = product("Rail")
    install(rail, product("Bed", BRepPrimAPI_MakeBox(1200, 200, 50)), "Bed")
    install(rail, product("Carriage", BRepPrimAPI_MakeBox(200, 160, 30)), "Carriage", (300, 20, 50))
    robot = product("Robot")
    install(robot, product("Base", BRepPrimAPI_MakeCylinder(65, 180)), "Base")
    install(robot, product("Arm", BRepPrimAPI_MakeBox(200, 60, 80)), "Arm", (-30, -30, 180))
    gripper = product("Gripper")
    install(gripper, product("Plate", BRepPrimAPI_MakeBox(60, 60, 20)), "Plate")
    install(gripper, product("Finger", BRepPrimAPI_MakeBox(20, 60, 80)), "Finger", (20, 0, 20))
    install(station, rail, "Rail")
    install(station, robot, "Robot", (400, 100, 80), 90)
    install(station, gripper, "Gripper", (370, 210, 340))
    install(station, robot, "RobotCopy", (1000, 100, 50), -90)
    shapes.UpdateAssemblies()
    return document


def write_fixture(path, *, external=False):
    """Write a new STEP file, optionally referencing individual part files beside it."""
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(path)
    writer = STEPCAFControl_Writer()
    previous = Interface_Static.CVal_s("write.step.schema")
    try:
        if not Interface_Static.SetCVal_s("write.step.schema", "AP242DIS"):
            raise RuntimeError("Could not select STEP AP242")
        document = _assembly()
        if external:
            transferred = writer.Transfer(document, STEPControl_AsIs, path.stem + "_")
        else:
            transferred = writer.Transfer(document, STEPControl_AsIs)
        with TemporaryDirectory(dir=path.parent) as tmp:
            main = Path(tmp) / path.name
            if not transferred or writer.Write(str(main)) != IFSelect_RetDone:
                raise RuntimeError(f"STEP export failed: {path}")
            # Publish the assembly only after all six external parts are available.
            parts = [p for p in Path(tmp).iterdir() if p != main]
            if external and len(parts) != 6:
                raise RuntimeError("Expected six external part definitions")
            for part in parts:
                if (path.parent / part.name).exists():
                    raise FileExistsError(path.parent / part.name)
            for part in parts:
                part.rename(path.parent / part.name)
            main.rename(path)
    finally:
        Interface_Static.SetCVal_s("write.step.schema", previous)
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--external", action="store_true", help="Write each part to a separate STEP file")
    args = parser.parse_args()
    write_fixture(args.path, external=args.external)

#!/usr/bin/env python3
"""Headless ECAD-MCAD 3D Collision, Exact Clearance, Swept-Access & Height-Keepout Gate (v6.2.0).

Powered by OpenCASCADE Technology (OCCT 8.0.1 via `cadquery-ocp-novtk` / `OCP`) in an isolated
`mcad-python` venv, with automatic transparent re-exec when invoked from `pcb-python` or `python3`.

Core capabilities:
  1. Full XCAF STEP Assembly Reader (`STEPCAFControl_Reader` + `XCAFDoc_ShapeTool`):
     - Walks arbitrary assembly hierarchy (`Sequence_TDF_Label`, `GetFreeShapes`, `GetComponents_s`),
       accumulating `TopLoc_Location` transforms down to every leaf instance.
     - Preserves EVERY individual occurrence name (`RefDes`, e.g., C1..C5 or C57/C85) even when
       dozens of components share one STEP prototype `TShape` definition.
     - Validates every shape with `BRepCheck_Analyzer` (invalid B-Rep fails closed with exit 4).
     - Audits 3D model coverage against `--pcb <board.kicad_pcb>` and/or `expected_critical_refs`
       in `--spec` (missing critical 3D model -> exit 4 `MCAD_MISSING_CRITICAL_MODEL`, NEVER silent PASS!).
  2. Board-to-Enclosure Rigid Registration:
     - Explicit 4x4 homogeneous transform or `(translation_mm, rotation_deg / axis_angle)` in `--spec`.
     - Verifies orthonormality (`R^T R = I`) and `det(R) = +1` (rejects mirror / scale corruption with exit 4).
  3. Exact 3D Minimum Clearance, Volume Penetration & Full Containment:
     - Conservative AABB broad-phase pruning (`Bnd_Box` via `BRepBndLib.AddOptimal_s`).
     - Exact B-Rep distance via `BRepExtrema_DistShapeShape` with 3D witness points `(p_pcb, p_enclosure)`.
     - Tests the common volume whenever AABBs overlap, including parts buried within solid bosses.
     - Volume interference vs surface touching via `BRepAlgoAPI_Common` + `BRepGProp.VolumeProperties_s`.
     - Worst-case tolerance stackup: `margin_mm = dist_mm - req_clearance - dim_tol - place_tol - reg_tol`.
  4. Swept Access Envelopes:
     - Checks plug insertion corridors, screwdriver shafts, and assembly paths (`box` / `cylinder` swept
       along `sweep_vec_mm`) against the enclosure and all non-excluded PCB components (`MCAD_ACCESS_ENVELOPE_VIOLATION`).
  5. Automatic Height-Keepout Extraction (`--export-height-keepouts <out.json>`):
     - Slices transformed enclosure solids across configured Z height slabs above `top_z_mm` and below
       `bottom_z_mm`, projects obstacles onto XY conservatively (inflated by clearance + tolerances +
       mesh chord bound), and exports polygons + rectangles ready for `unsat_check.py`.

Semantic exit codes (strict precedence 5 > 1 > 4 > 3 > 6 > 0):
    0 = PASS (all clearance, collision, containment, access-envelope & model-coverage checks passed)
    1 = TOOL_MISSING_FAIL_CLOSED (`OCP` / `mcad-python` unavailable)
    3 = DESIGN_VIOLATION (`MCAD_COLLISION`, `MCAD_CONTAINMENT`, `MCAD_CLEARANCE_VIOLATION`, `MCAD_ACCESS_ENVELOPE_VIOLATION`)
    4 = VALIDATION_INCOMPLETE (missing critical 3D model, invalid B-Rep, bad registration matrix, missing/corrupt STEP/spec)
    5 = UNSOUND_TAMPER
    6 = EXTERNAL_CONFIRMATION
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5
EXIT_EXTERNAL_CONFIRMATION = 6

_EXIT_PRECEDENCE = {
    EXIT_UNSOUND_TAMPER: 5,
    EXIT_TOOL_MISSING: 4,
    EXIT_VALIDATION_INCOMPLETE: 3,
    EXIT_DESIGN_VIOLATION: 2,
    EXIT_EXTERNAL_CONFIRMATION: 1,
    EXIT_PASS: 0,
}


def _combine_exit_codes(*codes: int) -> int:
    best = EXIT_PASS
    best_rank = -1
    for c in codes:
        rank = _EXIT_PRECEDENCE.get(c, 3)  # Unknown non-zero treated as VALIDATION_INCOMPLETE
        if rank > best_rank:
            best = c
            best_rank = rank
    return best


def _maybe_reexec_mcad_python() -> None:
    """If OCP is unavailable in the current interpreter, transparently re-exec via mcad-python."""
    try:
        import OCP  # noqa: F401
        return
    except ImportError:
        pass
    if os.environ.get("_MCAD_FIT_GATE_REEXEC") == "1":
        return

    candidates: list[str] = []
    env_py = os.environ.get("MCAD_PYTHON")
    if env_py:
        candidates.append(env_py)
    which_py = shutil.which("mcad-python")
    if which_py:
        candidates.append(which_py)
    local_py = Path.home() / ".local" / "bin" / "mcad-python"
    if local_py.is_file():
        candidates.append(str(local_py))

    cur_real = os.path.realpath(sys.executable)
    for cand in candidates:
        p = Path(cand)
        if p.is_file() and os.access(p, os.X_OK) and os.path.realpath(str(p)) != cur_real:
            env = dict(os.environ)
            env["_MCAD_FIT_GATE_REEXEC"] = "1"
            os.execve(str(p), [str(p), *sys.argv], env)


if __name__ == "__main__":
    _maybe_reexec_mcad_python()

try:
    import ctypes
    import numpy as np
    from shapely.geometry import Polygon, box
    from shapely.ops import unary_union
    from OCP.Bnd import Bnd_Box
    from OCP.BRep import BRep_Tool
    from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeSolid, BRepBuilderAPI_Sewing, BRepBuilderAPI_Transform
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.BRepGProp import BRepGProp
    from OCP.BRepLib import BRepLib
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakePrism
    from OCP.collections import Sequence_TDF_Label
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Trsf, gp_Vec
    from OCP.GeomAbs import GeomAbs_Line, GeomAbs_Plane
    from OCP.GProp import GProp_GProps
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Message import Message
    from OCP.STEPCAFControl import STEPCAFControl_Reader, STEPCAFControl_Writer
    from OCP.STEPControl import STEPControl_AsIs
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.TDataStd import TDataStd_Name
    from OCP.TDocStd import TDocStd_Document
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SHELL, TopAbs_SOLID, TopAbs_VERTEX
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS
    from OCP.XCAFApp import XCAFApp_Application
    from OCP.XCAFDoc import XCAFDoc_DocumentTool

    # Silence OCCT DefaultMessenger printers so C++ banners never corrupt JSON stdout
    try:
        _msgr = Message.DefaultMessenger_s()
        while _msgr.Printers().Length() > 0:
            _msgr.RemovePrinters(_msgr.Printers().Value(1).DynamicType())
    except Exception:
        pass

    OCP_OK = True
    OCP_ERR = ""
except Exception as _exc:
    OCP_OK = False
    OCP_ERR = str(_exc)


@contextlib.contextmanager
def _suppress_c_stdout():
    """Suppress verbose C/C++ OCCT stdout banners and flush libc buffers before restoring fd 1."""
    sys.stdout.flush()
    libc = None
    try:
        libc = ctypes.CDLL(None)
        libc.fflush(None)
    except Exception:
        libc = None
    saved_fd = os.dup(1)
    try:
        with open(os.devnull, "w", encoding="utf-8") as devnull:
            os.dup2(devnull.fileno(), 1)
        yield
    finally:
        sys.stdout.flush()
        if libc is not None:
            try:
                libc.fflush(None)
            except Exception:
                pass
        os.dup2(saved_fd, 1)
        os.close(saved_fd)


def _finite_float(
    val: Any,
    *,
    name: str,
    strict_positive: bool = False,
    non_negative: bool = False,
) -> float:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite number, got {val!r}")
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number, got {val!r}") from exc
    if not math.isfinite(f):
        raise ValueError(f"{name} must be finite, got {val!r}")
    if strict_positive and f <= 0.0:
        raise ValueError(f"{name} must be > 0, got {f}")
    if non_negative and f < 0.0:
        raise ValueError(f"{name} must be >= 0, got {f}")
    return f


def _find_nonfinite_path(obj: Any, path: str = "$") -> str | None:
    if isinstance(obj, bool) or obj is None:
        return None
    if isinstance(obj, float):
        return None if math.isfinite(obj) else path
    if isinstance(obj, dict):
        for k, v in obj.items():
            bad = _find_nonfinite_path(v, f"{path}.{k}")
            if bad is not None:
                return bad
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            bad = _find_nonfinite_path(v, f"{path}[{i}]")
            if bad is not None:
                return bad
    return None


def _is_auto_xcaf_name(name: str) -> bool:
    s = (name or "").strip()
    return (not s) or s.startswith("=>[")


def _get_label_name(lbl: Any) -> str:
    attr = TDataStd_Name()
    if lbl.FindAttribute(TDataStd_Name.GetID_s(), attr):
        return str(attr.Get().ToExtString()).strip()
    return ""


def _shape_bbox(shape: Any) -> tuple[float, float, float, float, float, float] | None:
    bb = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, bb, True, False)
    if bb.IsVoid():
        BRepBndLib.Add_s(shape, bb)
    if bb.IsVoid():
        return None
    cmin = bb.CornerMin()
    cmax = bb.CornerMax()
    return (
        float(cmin.X()),
        float(cmin.Y()),
        float(cmin.Z()),
        float(cmax.X()),
        float(cmax.Y()),
        float(cmax.Z()),
    )


def _shape_volume(shape: Any) -> float:
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props)
    v = float(props.Mass())
    return v if math.isfinite(v) and v > 0.0 else 0.0


def _extract_solids(shape: Any) -> list[Any]:
    solids: list[Any] = []
    exp = TopExp_Explorer(shape, TopAbs_SOLID)
    while exp.More():
        solids.append(TopoDS.Solid(exp.Current()))
        exp.Next()
    return solids


def _solid_boundary_point(solid: Any) -> Any | None:
    """Return a guaranteed point on the boundary of `solid` (vertex preferred, face point fallback)."""
    exp_v = TopExp_Explorer(solid, TopAbs_VERTEX)
    if exp_v.More():
        v = TopoDS.Vertex(exp_v.Current())
        return BRep_Tool.Pnt_s(v)
    exp_f = TopExp_Explorer(solid, TopAbs_FACE)
    if exp_f.More():
        face = TopoDS.Face(exp_f.Current())
        surf = BRepAdaptor_Surface(face, True)
        u = 0.5 * (surf.FirstUParameter() + surf.LastUParameter())
        v = 0.5 * (surf.FirstVParameter() + surf.LastVParameter())
        return surf.Value(u, v)
    return None


def _aabb_overlap(
    b1: tuple[float, float, float, float, float, float],
    b2: tuple[float, float, float, float, float, float],
    pad: float = 0.0,
) -> bool:
    return not (
        b1[3] + pad < b2[0]
        or b2[3] + pad < b1[0]
        or b1[4] + pad < b2[1]
        or b2[4] + pad < b1[1]
        or b1[5] + pad < b2[2]
        or b2[5] + pad < b1[2]
    )


def _aabb_distance(
    b1: tuple[float, float, float, float, float, float],
    b2: tuple[float, float, float, float, float, float],
) -> float:
    """Exact minimum Euclidean distance between two 3D AABBs (0.0 if overlapping or touching)."""
    dx = max(0.0, b1[0] - b2[3], b2[0] - b1[3])
    dy = max(0.0, b1[1] - b2[4], b2[1] - b1[4])
    dz = max(0.0, b1[2] - b2[5], b2[2] - b1[5])
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _union_bboxes(
    bboxes: list[tuple[float, float, float, float, float, float]],
) -> tuple[float, float, float, float, float, float] | None:
    if not bboxes:
        return None
    return (
        min(b[0] for b in bboxes),
        min(b[1] for b in bboxes),
        min(b[2] for b in bboxes),
        max(b[3] for b in bboxes),
        max(b[4] for b in bboxes),
        max(b[5] for b in bboxes),
    )


def _project_bbox_along_axis(
    bb: tuple[float, float, float, float, float, float],
    u: np.ndarray,
) -> tuple[float, float]:
    """Return (min_proj, max_proj) of a 3D AABB projected onto unit vector u."""
    xs = (bb[0], bb[3])
    ys = (bb[1], bb[4])
    zs = (bb[2], bb[5])
    projs = [
        float(u[0]) * x + float(u[1]) * y + float(u[2]) * z
        for x in xs
        for y in ys
        for z in zs
    ]
    return min(projs), max(projs)


def _build_oriented_extrusion_box(
    face_center: np.ndarray,
    u: np.ndarray,
    width_mm: float,
    height_mm: float,
    length_mm: float,
) -> Any:
    """Build a 3D box starting at `face_center` extending `length_mm` along unit vector `u`
    with transverse cross-section `width_mm` (board-parallel) x `height_mm` (board-normal/Z).
    """
    ux, uy, uz = float(u[0]), float(u[1]), float(u[2])
    cx, cy, cz = float(face_center[0]), float(face_center[1]), float(face_center[2])
    if abs(ux) > 1.0 - 1e-6:
        x0, x1 = (cx, cx + length_mm) if ux > 0 else (cx - length_mm, cx)
        return BRepPrimAPI_MakeBox(
            gp_Pnt(x0, cy - width_mm / 2.0, cz - height_mm / 2.0),
            gp_Pnt(x1, cy + width_mm / 2.0, cz + height_mm / 2.0),
        ).Shape()
    if abs(uy) > 1.0 - 1e-6:
        y0, y1 = (cy, cy + length_mm) if uy > 0 else (cy - length_mm, cy)
        return BRepPrimAPI_MakeBox(
            gp_Pnt(cx - width_mm / 2.0, y0, cz - height_mm / 2.0),
            gp_Pnt(cx + width_mm / 2.0, y1, cz + height_mm / 2.0),
        ).Shape()
    if abs(uz) > 1.0 - 1e-6:
        z0, z1 = (cz, cz + length_mm) if uz > 0 else (cz - length_mm, cz)
        return BRepPrimAPI_MakeBox(
            gp_Pnt(cx - width_mm / 2.0, cy - height_mm / 2.0, z0),
            gp_Pnt(cx + width_mm / 2.0, cy + height_mm / 2.0, z1),
        ).Shape()

    z_ref = np.array([0.0, 0.0, 1.0], dtype=float)
    w_dir = np.cross(z_ref, u)
    w_norm = float(np.linalg.norm(w_dir))
    if w_norm < 1e-6:
        w_dir = np.array([1.0, 0.0, 0.0], dtype=float)
    else:
        w_dir = w_dir / w_norm
    h_dir = np.cross(u, w_dir)
    h_dir = h_dir / max(float(np.linalg.norm(h_dir)), 1e-9)

    local_box = BRepPrimAPI_MakeBox(
        gp_Pnt(0.0, -width_mm / 2.0, -height_mm / 2.0),
        gp_Pnt(length_mm, width_mm / 2.0, height_mm / 2.0),
    ).Shape()
    trsf = gp_Trsf()
    trsf.SetValues(
        float(u[0]), float(w_dir[0]), float(h_dir[0]), cx,
        float(u[1]), float(w_dir[1]), float(h_dir[1]), cy,
        float(u[2]), float(w_dir[2]), float(h_dir[2]), cz,
    )
    return BRepBuilderAPI_Transform(local_box, trsf, True).Shape()


def _bbox_front_face_center(
    bb: tuple[float, float, float, float, float, float],
    u: np.ndarray,
) -> np.ndarray:
    """Return center of the face of `bb` extremal in unit direction `u`."""
    cx = 0.5 * (bb[0] + bb[3])
    cy = 0.5 * (bb[1] + bb[4])
    cz = 0.5 * (bb[2] + bb[5])
    ux, uy, uz = float(u[0]), float(u[1]), float(u[2])
    if abs(ux) >= abs(uy) and abs(ux) >= abs(uz):
        return np.array([bb[3] if ux >= 0 else bb[0], cy, cz], dtype=float)
    if abs(uy) >= abs(ux) and abs(uy) >= abs(uz):
        return np.array([cx, bb[4] if uy >= 0 else bb[1], cz], dtype=float)
    return np.array([cx, cy, bb[5] if uz >= 0 else bb[2]], dtype=float)


_OVERMOLD_PRESETS: dict[str, dict[str, float]] = {
    "usb_c_overmold": {
        "overmold_width_mm": 12.35,
        "overmold_height_mm": 6.5,
        "overmold_length_mm": 15.0,
        "max_recess_mm": 2.5,
    },
    "terminal_block_plug": {
        "overmold_width_mm": 15.0,
        "overmold_height_mm": 12.0,
        "overmold_length_mm": 15.0,
        "max_recess_mm": 2.5,
    },
}


def _build_rigid_matrix(reg: dict[str, Any]) -> tuple[Any | None, Any | None, str | None]:
    """Validate and construct rigid 4x4 numpy matrix & OCCT gp_Trsf (det(R) = +1, R^T R = I)."""
    if not reg:
        mat = np.eye(4, dtype=float)
        return mat, gp_Trsf(), None

    if "matrix_4x4" in reg and reg["matrix_4x4"] is not None:
        m_raw = reg["matrix_4x4"]
        if not isinstance(m_raw, list) or len(m_raw) != 4 or any(not isinstance(r, list) or len(r) != 4 for r in m_raw):
            return None, None, "registration.matrix_4x4 must be a 4x4 nested list of finite numbers."
        try:
            mat = np.array([[_finite_float(v, name=f"matrix_4x4[{i}][{j}]") for j, v in enumerate(row)] for i, row in enumerate(m_raw)], dtype=float)
        except ValueError as exc:
            return None, None, str(exc)
        if np.max(np.abs(mat[3, :] - np.array([0.0, 0.0, 0.0, 1.0]))) > 1e-4:
            return None, None, f"registration.matrix_4x4 bottom row must be [0, 0, 0, 1], got {mat[3, :].tolist()}"
    else:
        try:
            t_raw = reg.get("translation_mm", [0.0, 0.0, 0.0])
            if not isinstance(t_raw, list) or len(t_raw) != 3:
                return None, None, "registration.translation_mm must be [tx, ty, tz]."
            tx, ty, tz = (_finite_float(t_raw[i], name=f"translation_mm[{i}]") for i in range(3))

            if "axis_angle" in reg and reg["axis_angle"] is not None:
                aa = reg["axis_angle"]
                if not isinstance(aa, dict):
                    return None, None, "registration.axis_angle must be an object with 'axis' and 'angle_deg'."
                axis_raw = aa.get("axis")
                if not isinstance(axis_raw, list) or len(axis_raw) != 3:
                    return None, None, "registration.axis_angle.axis must be [ax, ay, az]."
                ax = np.array([_finite_float(axis_raw[i], name=f"axis[{i}]") for i in range(3)], dtype=float)
                norm = float(np.linalg.norm(ax))
                if norm < 1e-9:
                    return None, None, "registration.axis_angle.axis must be non-zero."
                ax = ax / norm
                ang = math.radians(_finite_float(aa.get("angle_deg", 0.0), name="angle_deg"))
                kx, ky, kz = ax
                K = np.array([[0.0, -kz, ky], [kz, 0.0, -kx], [-ky, kx, 0.0]], dtype=float)
                R = np.eye(3) + math.sin(ang) * K + (1.0 - math.cos(ang)) * (K @ K)
            else:
                r_raw = reg.get("rotation_deg", [0.0, 0.0, 0.0])
                if not isinstance(r_raw, list) or len(r_raw) != 3:
                    return None, None, "registration.rotation_deg must be [rx, ry, rz]."
                rx, ry, rz = (math.radians(_finite_float(r_raw[i], name=f"rotation_deg[{i}]")) for i in range(3))
                cx, sx = math.cos(rx), math.sin(rx)
                cy, sy = math.cos(ry), math.sin(ry)
                cz, sz = math.cos(rz), math.sin(rz)
                Rx = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx], [0.0, sx, cx]], dtype=float)
                Ry = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=float)
                Rz = np.array([[cz, -sz, 0.0], [sz, cz, 0.0], [0.0, 0.0, 1.0]], dtype=float)
                R = Rz @ Ry @ Rx

            mat = np.eye(4, dtype=float)
            mat[:3, :3] = R
            mat[:3, 3] = [tx, ty, tz]
        except ValueError as exc:
            return None, None, str(exc)

    R = mat[:3, :3]
    ortho_err = float(np.max(np.abs(R.T @ R - np.eye(3))))
    det_r = float(np.linalg.det(R))
    if ortho_err > 1e-4:
        return None, None, (
            f"Registration rotation matrix is not orthonormal (||R^T R - I||_inf = {ortho_err:.6g}, det = {det_r:.6f}); "
            "scale or shear corruption rejected."
        )
    if abs(det_r - 1.0) > 1e-4:
        return None, None, (
            f"Registration rotation matrix has det(R) = {det_r:.6f} != +1 (mirror/reflection corruption rejected)."
        )

    # If caller specified board_to_enclosure direction, invert so enclosure maps into board frame
    direction = str(reg.get("direction", "enclosure_to_board")).strip().lower()
    if direction == "board_to_enclosure":
        mat_inv = np.eye(4, dtype=float)
        mat_inv[:3, :3] = R.T
        mat_inv[:3, 3] = -(R.T @ mat[:3, 3])
        mat = mat_inv
    elif direction not in ("enclosure_to_board", ""):
        return None, None, f"Unsupported registration.direction '{direction}'; expected 'enclosure_to_board' or 'board_to_enclosure'."

    trsf = gp_Trsf()
    trsf.SetValues(
        float(mat[0, 0]), float(mat[0, 1]), float(mat[0, 2]), float(mat[0, 3]),
        float(mat[1, 0]), float(mat[1, 1]), float(mat[1, 2]), float(mat[1, 3]),
        float(mat[2, 0]), float(mat[2, 1]), float(mat[2, 2]), float(mat[2, 3]),
    )
    return mat, trsf, None


def read_step_xcaf(
    step_path: Path,
    extra_trsf: Any | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Read a STEP assembly via XCAF, preserving EVERY individual occurrence RefDes and transform.

    Returns (occurrences, invalid_shapes, error_msg).
    Each occurrence dict has:
      - ref_des: str (individual occurrence RefDes preserved even when sharing a STEP prototype!)
      - proto_name: str (underlying STEP prototype name)
      - path: list[str]
      - is_pcb_substrate: bool
      - shape: TopoDS_Shape (positioned in world/board frame)
      - solids: list[TopoDS_Solid]
      - bbox: (xmin, ymin, zmin, xmax, ymax, zmax)
      - volume_mm3: float
      - brep_valid: bool
    """
    if not step_path.is_file():
        return [], [], f"STEP file not found: {step_path}"

    app = XCAFApp_Application.GetApplication_s()
    doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    app.NewDocument(TCollection_ExtendedString("MDTV-XCAF"), doc)

    reader = STEPCAFControl_Reader()
    reader.SetNameMode(True)
    reader.SetPropsMode(True)
    with _suppress_c_stdout():
        status = reader.ReadFile(str(step_path))
        if status != IFSelect_RetDone:
            return [], [], f"STEPCAFControl_Reader.ReadFile failed on '{step_path}' (status={status})"
        ok_transfer = reader.Transfer(doc)
        if not ok_transfer:
            return [], [], f"STEPCAFControl_Reader.Transfer failed on '{step_path}'"

    st = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    roots = Sequence_TDF_Label()
    st.GetFreeShapes(roots)
    if roots.Length() == 0:
        return [], [], f"STEP file '{step_path}' contains 0 free shapes."

    occurrences: list[dict[str, Any]] = []
    invalid_shapes: list[dict[str, Any]] = []
    extra_loc = TopLoc_Location(extra_trsf) if extra_trsf is not None else TopLoc_Location()

    def _resolve_ref_des(occ_name: str, proto_name: str, path: list[str]) -> str:
        # A shared model may contain auto-named or numbered solids below
        # its component instance. Nested assemblies can also contain named leaves.
        names = [occ_name, *reversed(path[1:])]
        for name in names:
            if re.fullmatch(r"[A-Za-z]+[0-9]+[A-Za-z]?", name):
                return name
        for name in names:
            if not _is_auto_xcaf_name(name) and not name.isdecimal():
                return name
        if not _is_auto_xcaf_name(occ_name):
            return occ_name
        if not _is_auto_xcaf_name(proto_name):
            return proto_name
        return f"unnamed_{len(occurrences)}"

    def _record_leaf(raw_shape: Any, cum_loc: Any, occ_name: str, proto_name: str, path: list[str]) -> None:
        if raw_shape is None or raw_shape.IsNull():
            return
        total_loc = extra_loc.Multiplied(cum_loc)
        positioned = raw_shape.Moved(total_loc)
        # If extra_trsf is non-identity, materialize transform when needed for BRepAlgoAPI robustness
        if extra_trsf is not None and extra_trsf.Form() != 0:
            positioned = BRepBuilderAPI_Transform(raw_shape.Moved(cum_loc), extra_trsf, True).Shape()

        ref_des = _resolve_ref_des(occ_name, proto_name, path)
        bb = _shape_bbox(positioned)
        if bb is None:
            return
        is_valid = bool(BRepCheck_Analyzer(positioned).IsValid())
        solids = _extract_solids(positioned)
        vol = _shape_volume(positioned)
        is_pcb = (
            proto_name.upper().endswith("_PCB")
            or proto_name.upper() == "PCB"
            or ref_des.upper().endswith("_PCB")
            or ref_des.upper() == "PCB"
        )
        rec = {
            "ref_des": ref_des,
            "occurrence_name": occ_name,
            "proto_name": proto_name,
            "path": list(path) + ([occ_name] if occ_name else []),
            "is_pcb_substrate": is_pcb,
            "shape": positioned,
            "solids": solids,
            "bbox": bb,
            "volume_mm3": vol,
            "brep_valid": is_valid,
        }
        occurrences.append(rec)
        if not is_valid:
            invalid_shapes.append(
                {
                    "ref_des": ref_des,
                    "proto_name": proto_name,
                    "path": rec["path"],
                    "file": str(step_path),
                }
            )

    def _walk(lbl: Any, parent_loc: Any, path: list[str]) -> None:
        name = _get_label_name(lbl)
        if st.IsReference_s(lbl):
            loc = st.GetLocation_s(lbl)
            cum_loc = parent_loc.Multiplied(loc)
            ref_lbl = lbl.__class__()
            st.GetReferredShape_s(lbl, ref_lbl)
            rname = _get_label_name(ref_lbl)
            occ_label = name or rname
            if st.IsAssembly_s(ref_lbl):
                comps = Sequence_TDF_Label()
                st.GetComponents_s(ref_lbl, comps)
                if comps.Length() > 0:
                    for k in range(1, comps.Length() + 1):
                        _walk(comps.Value(k), cum_loc, path + [occ_label])
                    return
            shp = st.GetShape_s(ref_lbl)
            _record_leaf(shp, cum_loc, name, rname, path)
        elif st.IsAssembly_s(lbl):
            comps = Sequence_TDF_Label()
            st.GetComponents_s(lbl, comps)
            if comps.Length() > 0:
                for k in range(1, comps.Length() + 1):
                    _walk(comps.Value(k), parent_loc, path + [name])
            else:
                shp = st.GetShape_s(lbl)
                _record_leaf(shp, parent_loc, name, name, path)
        else:
            shp = st.GetShape_s(lbl)
            _record_leaf(shp, parent_loc, name, name, path)

    for k in range(1, roots.Length() + 1):
        _walk(roots.Value(k), TopLoc_Location(), [])

    if not occurrences:
        return [], invalid_shapes, f"No geometric occurrences extracted from STEP file '{step_path}'."
    return occurrences, invalid_shapes, None


def _extract_pcb_expected_refs(pcb_path: Path) -> tuple[set[str] | None, str | None]:
    """Extract placed non-DNP, non-excluded component RefDes from a KiCad 7/8/9/10 `.kicad_pcb`."""
    if not pcb_path.is_file():
        return None, f"--pcb file not found: {pcb_path}"
    try:
        txt = pcb_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return None, f"Failed to read --pcb '{pcb_path}': {exc}"
    if "(kicad_pcb" not in txt:
        return None, f"--pcb file does not contain (kicad_pcb ...): {pcb_path}"

    refs: set[str] = set()
    idx = 0
    n = len(txt)
    while idx < n:
        pos = txt.find("(footprint ", idx)
        if pos == -1:
            pos = txt.find("(footprint\n", idx)
        if pos == -1:
            break
        depth = 0
        j = pos
        in_str = False
        while j < n:
            ch = txt[j]
            if ch == '"' and (j == 0 or txt[j - 1] != "\\"):
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
            j += 1
        block = txt[pos:j]
        idx = j

        # Skip DNP / board_only / exclude_from_bom footprints
        m_attr = re.search(r"\(attr\s+([^)]+)\)", block)
        if m_attr:
            attr_tokens = set(m_attr.group(1).split())
            if attr_tokens & {"dnp", "board_only", "exclude_from_bom", "virtual"}:
                continue
        if re.search(r"\(dnp\s+yes\)", block) or re.search(r"\(exclude_from_bom\s+yes\)", block):
            continue

        ref: str | None = None
        m_prop = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', block)
        if m_prop:
            ref = m_prop.group(1).strip()
        else:
            m_fpt = re.search(r'\(fp_text\s+reference\s+"([^"]+)"', block)
            if m_fpt:
                ref = m_fpt.group(1).strip()
        if not ref or ref in ("REF**", "G***", "~"):
            continue
        # Skip fiducials / testpoints / mounting holes from default PCB 3D model check
        if re.match(r"^(FID|TP|H|MH|NT)\d+", ref, re.IGNORECASE):
            continue
        refs.add(ref)
    return refs, None


def _check_pair_exact(
    occ_a: dict[str, Any],
    occ_b: dict[str, Any],
    req_clearance_mm: float,
    total_tol_mm: float,
) -> dict[str, Any]:
    """Compute exact 3D minimum distance, penetration, and full-containment between two shapes."""
    shape_a = occ_a["shape"]
    shape_b = occ_b["shape"]
    bb_a = occ_a["bbox"]
    bb_b = occ_b["bbox"]

    extrema = BRepExtrema_DistShapeShape(shape_a, shape_b)
    if not extrema.IsDone() or extrema.NbSolution() < 1:
        return {"error": f"BRepExtrema_DistShapeShape failed for {occ_a['ref_des']} vs {occ_b['ref_des']}"}

    dist_mm = float(extrema.Value())
    p1 = extrema.PointOnShape1(1)
    p2 = extrema.PointOnShape2(1)
    w_a = [round(float(p1.X()), 4), round(float(p1.Y()), 4), round(float(p1.Z()), 4)]
    w_b = [round(float(p2.X()), 4), round(float(p2.Y()), 4), round(float(p2.Z()), 4)]

    classification = "CLEAR"
    interference_vol_mm3 = 0.0

    # A buried part may have positive surface distance. Test the actual
    # intersection even in that case, and take a witness from the common solid.
    if _aabb_overlap(bb_a, bb_b, pad=1e-4):
        common = BRepAlgoAPI_Common(shape_a, shape_b)
        common.Build()
        if not common.IsDone():
            return {"error": f"BRepAlgoAPI_Common failed for {occ_a['ref_des']} vs {occ_b['ref_des']}"}
        cvol = _shape_volume(common.Shape())
        interference_vol_mm3 = cvol
        if cvol > 1e-6:
            dist_mm = 0.0
            pt = _solid_boundary_point(common.Shape())
            if pt is not None:
                w_a = [round(v, 4) for v in (pt.X(), pt.Y(), pt.Z())]
                w_b = list(w_a)
            smaller_volume = min(occ_a["volume_mm3"], occ_b["volume_mm3"])
            classification = "CONTAINMENT" if 0 < 0.99 * smaller_volume <= cvol else "COLLISION"
        elif dist_mm <= 1e-4:
            classification = "TOUCHING"

    margin_mm = dist_mm - req_clearance_mm - total_tol_mm
    if classification == "CLEAR" and margin_mm < -1e-6:
        classification = "CLEARANCE_VIOLATION"

    return {
        "classification": classification,
        "dist_mm": round(dist_mm, 5),
        "required_clearance_mm": round(req_clearance_mm, 4),
        "total_tolerance_mm": round(total_tol_mm, 4),
        "margin_mm": round(margin_mm, 5),
        "interference_volume_mm3": round(interference_vol_mm3, 6),
        "witness_pcb_mm": w_a,
        "witness_other_mm": w_b,
    }


def _build_swept_envelope_shape(
    env_spec: dict[str, Any],
    idx: int,
    connector_bbox: tuple[float, float, float, float, float, float] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Build exact 3D OCCT solid for a swept access envelope (box, cylinder, or overmold preset)."""
    if not isinstance(env_spec, dict):
        return None, f"access_envelopes[{idx}] must be an object."
    if not isinstance(env_spec.get("check_enclosure", True), bool):
        return None, f"access_envelopes[{idx}].check_enclosure must be a boolean."
    name = str(env_spec.get("name") or f"access_envelope_{idx}")
    shape_kind = str(env_spec.get("shape", "box")).strip().lower()
    connector_ref_raw = env_spec.get("connector_ref")
    connector_ref = str(connector_ref_raw).strip() if connector_ref_raw is not None and str(connector_ref_raw).strip() else None
    exclude_refs = {str(r).strip() for r in (env_spec.get("exclude_refs") or []) if str(r).strip()}
    if connector_ref:
        exclude_refs.add(connector_ref)
    min_clr = _finite_float(env_spec.get("min_clearance_mm", 0.0), name=f"access_envelopes[{idx}].min_clearance_mm", non_negative=True)

    preset_raw = env_spec.get("preset")
    preset = str(preset_raw).strip().lower() if preset_raw is not None and str(preset_raw).strip() else None
    if preset is not None and preset not in _OVERMOLD_PRESETS:
        return None, (
            f"Unsupported access_envelopes[{idx}].preset '{preset}'; "
            f"expected one of {sorted(_OVERMOLD_PRESETS.keys())}."
        )

    has_explicit_overmold = (
        env_spec.get("overmold_width_mm") is not None
        or env_spec.get("overmold_height_mm") is not None
    )
    has_overmold = (preset is not None) or has_explicit_overmold
    overmold_w: float | None = None
    overmold_h: float | None = None
    overmold_len: float | None = None
    max_recess_mm = 2.5
    if has_overmold:
        pdef = _OVERMOLD_PRESETS.get(preset or "usb_c_overmold", _OVERMOLD_PRESETS["usb_c_overmold"])
        try:
            overmold_w = _finite_float(
                env_spec.get("overmold_width_mm", pdef["overmold_width_mm"]),
                name=f"access_envelopes[{idx}].overmold_width_mm",
                strict_positive=True,
            )
            overmold_h = _finite_float(
                env_spec.get("overmold_height_mm", pdef["overmold_height_mm"]),
                name=f"access_envelopes[{idx}].overmold_height_mm",
                strict_positive=True,
            )
            max_recess_mm = _finite_float(
                env_spec.get("max_recess_mm", pdef["max_recess_mm"]),
                name=f"access_envelopes[{idx}].max_recess_mm",
                non_negative=True,
            )
            if env_spec.get("overmold_length_mm") is not None:
                overmold_len = _finite_float(
                    env_spec["overmold_length_mm"],
                    name=f"access_envelopes[{idx}].overmold_length_mm",
                    strict_positive=True,
                )
        except ValueError as exc:
            return None, str(exc)

    sweep_raw = env_spec.get("sweep_vec_mm", [0.0, 0.0, 0.0])
    if not isinstance(sweep_raw, list) or len(sweep_raw) != 3:
        return None, f"access_envelopes[{idx}].sweep_vec_mm must be [vx, vy, vz]."
    vx, vy, vz = (_finite_float(sweep_raw[i], name=f"access_envelopes[{idx}].sweep_vec_mm[{i}]") for i in range(3))
    sweep_vec = np.array([vx, vy, vz], dtype=float)
    sweep_norm = float(np.linalg.norm(sweep_vec))

    ins_axis_u: np.ndarray | None = None
    if env_spec.get("insertion_axis") is not None:
        ia_raw = env_spec["insertion_axis"]
        if not isinstance(ia_raw, list) or len(ia_raw) != 3:
            return None, f"access_envelopes[{idx}].insertion_axis must be [ax, ay, az]."
        ia_v = np.array([_finite_float(ia_raw[i], name=f"access_envelopes[{idx}].insertion_axis[{i}]") for i in range(3)], dtype=float)
        ia_n = float(np.linalg.norm(ia_v))
        if ia_n < 1e-9:
            return None, f"access_envelopes[{idx}].insertion_axis must be non-zero."
        ins_axis_u = ia_v / ia_n
    elif sweep_norm > 1e-9:
        ins_axis_u = sweep_vec / sweep_norm

    start_bbox: tuple[float, float, float, float, float, float] | None = None
    mating_origin: np.ndarray | None = None
    pure_preset_only = (
        has_overmold
        and shape_kind == "box"
        and env_spec.get("size_mm") is None
    )

    if pure_preset_only:
        if ins_axis_u is None:
            return None, (
                f"access_envelopes[{idx}] preset '{preset}' without explicit size_mm requires "
                "non-zero 'sweep_vec_mm' or 'insertion_axis'."
            )
        assert overmold_w is not None and overmold_h is not None
        eff_len = overmold_len if overmold_len is not None else (sweep_norm if sweep_norm > 1e-6 else 15.0)
        if env_spec.get("origin_mm") is not None:
            o_raw = env_spec["origin_mm"]
            if not isinstance(o_raw, list) or len(o_raw) != 3:
                return None, f"access_envelopes[{idx}].origin_mm must be [x, y, z]."
            face_c = np.array([_finite_float(o_raw[i], name=f"access_envelopes[{idx}].origin_mm[{i}]") for i in range(3)], dtype=float)
            mating_origin = face_c
        elif env_spec.get("center_mm") is not None:
            c_raw = env_spec["center_mm"]
            if not isinstance(c_raw, list) or len(c_raw) != 3:
                return None, f"access_envelopes[{idx}].center_mm must be [cx, cy, cz]."
            face_c = np.array([_finite_float(c_raw[i], name=f"access_envelopes[{idx}].center_mm[{i}]") for i in range(3)], dtype=float)
            mating_origin = face_c
        elif connector_bbox is not None:
            face_c = _bbox_front_face_center(connector_bbox, ins_axis_u)
        else:
            return None, (
                f"access_envelopes[{idx}] preset '{preset}' requires 'origin_mm'/'center_mm' or "
                "a valid 'connector_ref' present in --board-step."
            )
        shp = _build_oriented_extrusion_box(face_c, ins_axis_u, overmold_w, overmold_h, eff_len)
        start_shp = _build_oriented_extrusion_box(face_c, ins_axis_u, overmold_w, overmold_h, min(0.5, eff_len))
        start_bbox = _shape_bbox(start_shp)
    elif shape_kind == "box":
        size_raw = env_spec.get("size_mm")
        if not isinstance(size_raw, list) or len(size_raw) != 3:
            return None, f"access_envelopes[{idx}].size_mm must be [dx, dy, dz]."
        dx, dy, dz = (_finite_float(size_raw[i], name=f"access_envelopes[{idx}].size_mm[{i}]", strict_positive=True) for i in range(3))
        if "origin_mm" in env_spec and env_spec["origin_mm"] is not None:
            o_raw = env_spec["origin_mm"]
            if not isinstance(o_raw, list) or len(o_raw) != 3:
                return None, f"access_envelopes[{idx}].origin_mm must be [x, y, z]."
            x0, y0, z0 = (_finite_float(o_raw[i], name=f"access_envelopes[{idx}].origin_mm[{i}]") for i in range(3))
        elif "center_mm" in env_spec and env_spec["center_mm"] is not None:
            c_raw = env_spec["center_mm"]
            if not isinstance(c_raw, list) or len(c_raw) != 3:
                return None, f"access_envelopes[{idx}].center_mm must be [cx, cy, cz]."
            cx, cy, cz = (_finite_float(c_raw[i], name=f"access_envelopes[{idx}].center_mm[{i}]") for i in range(3))
            x0, y0, z0 = cx - dx / 2.0, cy - dy / 2.0, cz - dz / 2.0
        else:
            return None, f"access_envelopes[{idx}] box requires 'origin_mm' or 'center_mm'."

        start_bbox = (x0, y0, z0, x0 + dx, y0 + dy, z0 + dz)
        if ins_axis_u is not None:
            mating_origin = _bbox_front_face_center(start_bbox, ins_axis_u)
        nz_axes = sum(1 for v in (vx, vy, vz) if abs(v) > 1e-9)
        if nz_axes <= 1:
            # Exact axis-aligned swept box
            sx0, sx1 = min(x0, x0 + vx), max(x0 + dx, x0 + dx + vx)
            sy0, sy1 = min(y0, y0 + vy), max(y0 + dy, y0 + dy + vy)
            sz0, sz1 = min(z0, z0 + vz), max(z0 + dz, z0 + dz + vz)
            shp = BRepPrimAPI_MakeBox(gp_Pnt(sx0, sy0, sz0), gp_Pnt(sx1, sy1, sz1)).Shape()
        else:
            # General oblique sweep: fuse base box with swept prism of every face along sweep_vec
            base = BRepPrimAPI_MakeBox(gp_Pnt(x0, y0, z0), gp_Pnt(x0 + dx, y0 + dy, z0 + dz)).Shape()
            svec = gp_Vec(vx, vy, vz)
            shp = base
            exp_f = TopExp_Explorer(base, TopAbs_FACE)
            while exp_f.More():
                face = TopoDS.Face(exp_f.Current())
                prism = BRepPrimAPI_MakePrism(face, svec).Shape()
                if _shape_volume(prism) > 1e-9:
                    fused = BRepAlgoAPI_Fuse(shp, prism)
                    fused.Build()
                    if fused.IsDone():
                        shp = fused.Shape()
                exp_f.Next()
    elif shape_kind == "cylinder":
        o_raw = env_spec.get("origin_mm")
        if not isinstance(o_raw, list) or len(o_raw) != 3:
            return None, f"access_envelopes[{idx}].origin_mm must be [x, y, z]."
        x0, y0, z0 = (_finite_float(o_raw[i], name=f"access_envelopes[{idx}].origin_mm[{i}]") for i in range(3))
        ax_raw = env_spec.get("axis", [0.0, 0.0, 1.0])
        if not isinstance(ax_raw, list) or len(ax_raw) != 3:
            return None, f"access_envelopes[{idx}].axis must be [ax, ay, az]."
        ax_v = np.array([_finite_float(ax_raw[i], name=f"access_envelopes[{idx}].axis[{i}]") for i in range(3)], dtype=float)
        ax_n = float(np.linalg.norm(ax_v))
        if ax_n < 1e-9:
            return None, f"access_envelopes[{idx}].axis must be non-zero."
        ax_u = ax_v / ax_n
        rad = _finite_float(env_spec.get("radius_mm"), name=f"access_envelopes[{idx}].radius_mm", strict_positive=True)
        length = _finite_float(env_spec.get("length_mm"), name=f"access_envelopes[{idx}].length_mm", strict_positive=True)

        base_cyl = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x0, y0, z0), gp_Dir(*ax_u)), rad, length).Shape()
        start_bbox = _shape_bbox(base_cyl)
        mating_origin = np.array([x0, y0, z0], dtype=float)

        sv = np.array([vx, vy, vz], dtype=float)
        axial = float(np.dot(sv, ax_u))
        lateral = sv - axial * ax_u
        origin = np.array([x0, y0, z0])
        if np.linalg.norm(lateral) <= 1e-9:
            start = origin + min(0.0, axial) * ax_u
            axis = gp_Ax2(gp_Pnt(*start), gp_Dir(*ax_u))
            shp = BRepPrimAPI_MakeCylinder(axis, rad, length + abs(axial)).Shape()
        else:
            # Split the barrel at the two tangent generators. Keep its trailing
            # half at the start, its leading half at the end, and extrude the
            # four silhouette edges between them. This also handles oblique
            # travel without Boolean fusions of nearly coincident surfaces.
            if axial < 0:
                origin += length * ax_u
                ax_u = -ax_u
            tangent = np.cross(sv, ax_u)
            tangent /= np.linalg.norm(tangent)
            axis = gp_Ax2(gp_Pnt(*origin), gp_Dir(*ax_u), gp_Dir(*tangent))
            opposite = gp_Ax2(gp_Pnt(*origin), gp_Dir(*ax_u), gp_Dir(*(-tangent)))
            cylinder = BRepPrimAPI_MakeCylinder(axis, rad, length)
            leading = BRepPrimAPI_MakeCylinder(axis, rad, length, math.pi)
            trailing = BRepPrimAPI_MakeCylinder(opposite, rad, length, math.pi)
            travel = gp_Vec(*sv)
            transform = gp_Trsf()
            transform.SetTranslation(travel)
            end = TopLoc_Location(transform)

            shell = BRepBuilderAPI_Sewing()
            shell.Add(cylinder.Cylinder().BottomFace())
            shell.Add(cylinder.Cylinder().TopFace().Moved(end))
            shell.Add(trailing.Face())
            shell.Add(leading.Face().Moved(end))
            for edge in (leading.Cylinder().StartEdge(), leading.Cylinder().EndEdge(),
                         leading.Cylinder().BottomEdge(), trailing.Cylinder().TopEdge()):
                shell.Add(BRepPrimAPI_MakePrism(edge, travel).Shape())
            shell.Perform()
            sewn = shell.SewedShape()
            if sewn.IsNull() or sewn.ShapeType() != TopAbs_SHELL or shell.NbFreeEdges():
                return None, f"Could not close swept cylinder for access_envelopes[{idx}]."
            shp = BRepBuilderAPI_MakeSolid(TopoDS.Shell(sewn)).Solid()
            if not BRepLib.OrientClosedSolid_s(shp) or not BRepCheck_Analyzer(shp).IsValid():
                return None, f"Invalid swept cylinder for access_envelopes[{idx}]."
    else:
        return None, f"Unsupported access_envelopes[{idx}].shape '{shape_kind}'; expected 'box' or 'cylinder'."

    bb = _shape_bbox(shp)
    if bb is None:
        return None, f"Failed to construct geometry for access_envelopes[{idx}] '{name}'."

    # Build supplementary overmold solid when explicit box/cylinder ALSO requests overmold checking
    overmold_occ: dict[str, Any] | None = None
    if has_overmold and (not pure_preset_only) and ins_axis_u is not None:
        assert overmold_w is not None and overmold_h is not None
        ov_len = overmold_len if overmold_len is not None else max(sweep_norm, 15.0)
        if mating_origin is not None:
            ov_face_c = mating_origin
        else:
            ov_ref_bb = connector_bbox if connector_bbox is not None else (start_bbox or bb)
            ov_face_c = _bbox_front_face_center(ov_ref_bb, ins_axis_u)
        ov_shp = _build_oriented_extrusion_box(ov_face_c, ins_axis_u, overmold_w, overmold_h, ov_len)
        ov_bb = _shape_bbox(ov_shp)
        if ov_bb is not None:
            overmold_occ = {
                "ref_des": f"{name}__overmold",
                "shape": ov_shp,
                "solids": _extract_solids(ov_shp),
                "bbox": ov_bb,
                "volume_mm3": _shape_volume(ov_shp),
            }

    return {
        "ref_des": name,
        "connector_ref": connector_ref,
        "preset": preset,
        "has_overmold": has_overmold,
        "overmold_width_mm": overmold_w,
        "overmold_height_mm": overmold_h,
        "max_recess_mm": max_recess_mm,
        "insertion_axis": ins_axis_u,
        "mating_origin_mm": [float(mating_origin[0]), float(mating_origin[1]), float(mating_origin[2])] if mating_origin is not None else None,
        "overmold_occ": overmold_occ,
        "start_bbox": start_bbox or bb,
        "shape": shp,
        "solids": _extract_solids(shp),
        "bbox": bb,
        "volume_mm3": _shape_volume(shp),
        "exclude_refs": exclude_refs,
        "min_clearance_mm": min_clr,
    }, None


def _parse_board_bounds(raw: Any, *, name: str = "board_bounds_mm") -> tuple[float, float, float, float]:
    """Validate board bounds as (xmin, ymin, xmax, ymax) in KiCad mm with positive extents."""
    if isinstance(raw, str):
        parts = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        raise ValueError(f"{name} must be [xmin, ymin, xmax, ymax] or 'xmin,ymin,xmax,ymax'.")
    if len(parts) != 4:
        raise ValueError(f"{name} requires exactly 4 numbers (xmin, ymin, xmax, ymax).")
    bounds = tuple(_finite_float(v, name=f"{name}[{i}]") for i, v in enumerate(parts))
    if bounds[2] <= bounds[0] or bounds[3] <= bounds[1]:
        raise ValueError(f"{name} requires xmax > xmin and ymax > ymin, got {list(bounds)}.")
    return bounds  # type: ignore[return-value]


def _enclosure_kicad_xy_footprint(enclosure_occs: list[dict[str, Any]], deflection: float) -> Any:
    """Return Shapely union of all enclosure shapes projected onto KiCad XY (X, -Y)."""
    polys = []
    for occ in enclosure_occs:
        for _, _, fp in _project_faces_kicad_xy(occ["shape"], deflection, guard_curves=False):
            if not fp.is_empty:
                polys.append(fp)
    if polys:
        return unary_union(polys)
    boxes = [box(o["bbox"][0], -o["bbox"][4], o["bbox"][3], -o["bbox"][1]) for o in enclosure_occs if o.get("bbox")]
    return unary_union(boxes) if boxes else Polygon()


def _project_faces_kicad_xy(shape: Any, deflection: float, *, guard_curves: bool = False):
    """Yield each face's STEP bounds and projected footprint in KiCad XY."""
    mesh = BRepMesh_IncrementalMesh(shape, deflection)
    mesh.Perform()
    exp = TopExp_Explorer(shape, TopAbs_FACE)
    while exp.More():
        face = TopoDS.Face(exp.Current())
        exp.Next()
        loc = TopLoc_Location()
        tri = BRep_Tool.Triangulation_s(face, loc)
        if tri is None:
            raise ValueError("Could not triangulate enclosure face for height keepout")
        trsf = loc.Transformation()
        triangles = []
        for t in range(1, tri.NbTriangles() + 1):
            points = [tri.Node(i).Transformed(trsf) for i in tri.Triangle(t).Get()]
            poly = Polygon([(pt.X(), -pt.Y()) for pt in points])
            if poly.area > 0:
                triangles.append(poly)
        if triangles:
            bounds = Bnd_Box()
            BRepBndLib.AddOptimal_s(face, bounds, False, False)
            footprint = unary_union(triangles)
            if guard_curves:
                planar = BRepAdaptor_Surface(face).GetType() == GeomAbs_Plane
                edges = TopExp_Explorer(face, TopAbs_EDGE)
                while planar and edges.More():
                    planar = BRepAdaptor_Curve(TopoDS.Edge(edges.Current())).GetType() == GeomAbs_Line
                    edges.Next()
                if not planar:
                    footprint = footprint.buffer(deflection, join_style=2)
            yield bounds.CornerMin().Z(), bounds.CornerMax().Z(), footprint


def _polygon_parts(geom):
    if geom.geom_type == "Polygon" and not geom.is_empty:
        yield geom
    elif hasattr(geom, "geoms"):
        for part in geom.geoms:
            yield from _polygon_parts(part)


def _keepout_rectangles(poly):
    """Cover the projection with X strips, retaining interior windows on orthogonal parts."""
    if poly.equals(poly.envelope):
        yield poly.bounds
        return
    xs = sorted({x for ring in (poly.exterior, *poly.interiors) for x, y in ring.coords})
    _, y0, _, y1 = poly.bounds
    for left, right in zip(xs, xs[1:]):
        for piece in _polygon_parts(poly.intersection(box(left, y0, right, y1))):
            yield piece.bounds


def extract_height_keepouts(
    enclosure_occs: list[dict[str, Any]],
    *,
    top_z_mm: float = 0.0,
    bottom_z_mm: float = -1.6,
    clearance_mm: float = 0.5,
    total_tol_mm: float = 0.0,
    top_slabs_mm: list[float] | None = None,
    bottom_slabs_mm: list[float] | None = None,
    mesh_deflection_mm: float = 0.05,
    enclosure_only: bool = False,
    board_bounds_mm: tuple[float, ...] | None = None,
) -> dict[str, Any]:
    """Slice solids in board-local STEP coordinates, exporting KiCad XY (X, -Y).

    Standalone geometry defaults to a top-surface datum of zero. The KiCad
    STEP entry point supplies its mounting planes from the board thickness.
    """
    if not enclosure_occs:
        return {"height_keepout_regions": [], "unsat_keepout_rects": [], "keepouts": []}

    ex0 = min(o["bbox"][0] for o in enclosure_occs) - 5.0
    ey0 = min(o["bbox"][1] for o in enclosure_occs) - 5.0
    ex1 = max(o["bbox"][3] for o in enclosure_occs) + 5.0
    ey1 = max(o["bbox"][4] for o in enclosure_occs) + 5.0

    t_slabs = sorted({float(h) for h in (top_slabs_mm if top_slabs_mm is not None else [2.0, 4.0, 6.0, 8.0, 10.0, 15.0]) if float(h) > 0})
    b_slabs = sorted({float(h) for h in (bottom_slabs_mm if bottom_slabs_mm is not None else []) if float(h) > 0})

    inflate_xy = clearance_mm + total_tol_mm + mesh_deflection_mm
    if enclosure_only:
        # Include the furthest solid on either side, independent of component inventory.
        t_slabs = sorted(set(t_slabs + [max(0, max(o["bbox"][5] for o in enclosure_occs) - top_z_mm) + 1]))
        b_slabs = sorted(set(b_slabs + [max(0, bottom_z_mm - min(o["bbox"][2] for o in enclosure_occs)) + 1]))
    board_clip = box(*board_bounds_mm) if board_bounds_mm is not None else None
    enc_xy_overlap_area_mm2: float | None = None
    enc_xy_overlap_ratio: float | None = None
    if board_clip is not None:
        enc_xy = _enclosure_kicad_xy_footprint(enclosure_occs, mesh_deflection_mm)
        enc_xy_overlap_area_mm2 = float(enc_xy.intersection(board_clip).area)
        enc_xy_overlap_ratio = enc_xy_overlap_area_mm2 / board_clip.area if board_clip.area > 0.0 else 0.0
    z_margin = clearance_mm + total_tol_mm
    regions: list[dict[str, Any]] = []
    unsat_rects: list[dict[str, Any]] = []

    def process_side(side, plane, direction, slabs):
        covered = Polygon()
        near = plane
        for h in slabs:
            far = plane + direction * (h + z_margin)
            z_lo, z_hi = sorted((near, far))
            if abs(z_hi - z_lo) <= 1e-3:
                continue
            near = far
            try:
                slab = BRepPrimAPI_MakeBox(gp_Pnt(ex0, ey0, z_lo), gp_Pnt(ex1, ey1, z_hi)).Shape()
            except Exception as exc:
                raise ValueError(
                    f"OCCT failed to construct {side} height-keepout slab ({z_lo:g}, {z_hi:g}) mm: {exc}"
                ) from exc
            slab_bb = (ex0, ey0, z_lo, ex1, ey1, z_hi)
            footprints = {}
            for enc in enclosure_occs:
                if not _aabb_overlap(enc["bbox"], slab_bb):
                    continue
                try:
                    common = BRepAlgoAPI_Common(enc["shape"], slab)
                    if not common.IsDone():
                        raise ValueError(f"BRepAlgoAPI_Common did not finish for {side} slab ({z_lo:g}, {z_hi:g}) mm")
                    common_shape = common.Shape()
                except Exception as exc:
                    raise ValueError(
                        f"Could not slice enclosure for {side} slab ({z_lo:g}, {z_hi:g}) mm: {exc}"
                    ) from exc
                for solid in _extract_solids(common_shape):
                    for low, high, footprint in _project_faces_kicad_xy(solid, mesh_deflection_mm, guard_curves=False):
                        distance = low - plane if direction > 0 else plane - high
                        limit = round(distance - z_margin, 12) if enclosure_only else max(0.0, distance - z_margin)
                        footprints.setdefault(limit, []).append(footprint)

            # The closest face controls each XY location, including on a
            # single solid with a raised roof and a lower rib. A sloping face
            # uses its closest Z within this slice as a conservative limit.
            for limit, footprints_at_height in sorted(footprints.items()):
                footprint = unary_union(footprints_at_height).buffer(inflate_xy, join_style=2)
                if board_clip is not None:
                    footprint = footprint.intersection(board_clip)
                exposed = footprint.difference(covered)
                covered = covered.union(footprint)
                for poly in _polygon_parts(exposed):
                    region_id = f"{side.lower()}_h{h:g}_{len(regions)}"
                    regions.append({
                        "id": region_id, "side": side, "max_height_mm": limit,
                        "forbids_height_gt_mm": limit, "z_slab_mm": [z_lo, z_hi],
                        "xy_inflation_mm": round(inflate_xy, 4), "bbox_mm": list(poly.bounds),
                        "area_mm2": poly.area, "polygon_mm": list(poly.exterior.coords)[:-1],
                        "holes_mm": [list(ring.coords)[:-1] for ring in poly.interiors],
                    })
                    for idx, (x0, y0, x1, y1) in enumerate(_keepout_rectangles(poly)):
                        width, height = x1 - x0, y1 - y0
                        unsat_rects.append({
                            "id": f"{region_id}_r{idx}", "region_id": region_id, "side": side,
                            "layers": ["F.Cu" if direction > 0 else "B.Cu"], "max_height_mm": limit,
                            "x_min_mm": x0, "y_min_mm": y0, "width_mm": width, "height_mm": height,
                            "x": x0, "y": y0, "w": width, "h": height,
                            "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                        })

    process_side("Top", top_z_mm, 1, t_slabs)
    process_side("Bot", bottom_z_mm, -1, b_slabs)

    return {
        "schema": "mcad_height_keepouts.v1",
        "xy_frame": "kicad_board_mm",
        "keepouts": unsat_rects,
        "top_z_mm": top_z_mm,
        "bottom_z_mm": bottom_z_mm,
        "clearance_mm": clearance_mm,
        "total_tolerance_mm": total_tol_mm,
        "curve_deflection_mm": mesh_deflection_mm,
        "xy_inflation_mm": round(inflate_xy, 4),
        "board_bounds_mm": list(board_bounds_mm) if board_bounds_mm is not None else None,
        "enclosure_xy_overlap_area_mm2": round(enc_xy_overlap_area_mm2, 4) if enc_xy_overlap_area_mm2 is not None else None,
        "enclosure_xy_overlap_ratio": round(enc_xy_overlap_ratio, 6) if enc_xy_overlap_ratio is not None else None,
        "height_keepout_regions": regions,
        "unsat_keepout_rects": unsat_rects,
    }


def audit_mcad_fit(
    board_step: Path | None,
    enclosure_step: Path,
    *,
    pcb_path: Path | None = None,
    spec_path: Path | None = None,
    min_clearance_mm: float | None = None,
    export_height_keepouts: Path | None = None,
    board_thickness_mm: float | None = None,
    board_bounds_mm: tuple[float, ...] | None = None,
) -> tuple[int, dict[str, Any]]:
    if not OCP_OK:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "exit_code": EXIT_TOOL_MISSING,
            "error": f"Required OCCT/OCP Python dependencies missing (use mcad-python): {OCP_ERR}",
        }

    spec: dict[str, Any] = {}
    spec_sha256: str | None = None
    if spec_path is not None:
        if not spec_path.is_file():
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_SPEC_NOT_FOUND",
                "spec_sha256": None,
                "error": f"MCAD spec file not found: {spec_path}",
            }
        try:
            spec_bytes = spec_path.read_bytes()
            spec_sha256 = hashlib.sha256(spec_bytes).hexdigest()
            spec_raw = json.loads(spec_bytes.decode("utf-8"))
        except Exception as exc:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_SPEC_PARSE_ERROR",
                "spec_sha256": spec_sha256,
                "error": f"Failed to parse MCAD spec JSON '{spec_path}': {exc}",
            }
        if not isinstance(spec_raw, dict):
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_SPEC_INVALID",
                "spec_sha256": spec_sha256,
                "error": f"MCAD spec must be a JSON object, got {type(spec_raw).__name__}",
            }
        if spec_raw.get("_example_template"):
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "EXAMPLE_SPEC_UNMODIFIED",
                "spec_sha256": spec_sha256,
                "error": (
                    "Refused to run with unmodified --example-spec template (_example_template: true). "
                    "Edit the spec for your project and remove '_example_template'."
                ),
            }
        bad_nf = _find_nonfinite_path(spec_raw)
        if bad_nf is not None:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_SPEC_NONFINITE",
                "spec_sha256": spec_sha256,
                "error": f"MCAD spec contains non-finite number at {bad_nf}",
            }
        spec = spec_raw

    # Parse tolerances, board Z planes, clearance thresholds, and optional board bounds
    try:
        eff_min_clr = _finite_float(
            min_clearance_mm if min_clearance_mm is not None else spec.get("min_clearance_mm", 0.5),
            name="min_clearance_mm",
            non_negative=True,
        )
        board_thickness = _finite_float(board_thickness_mm if board_thickness_mm is not None else spec.get("board_thickness_mm", 1.6), name="board_thickness_mm", strict_positive=True)
        top_z = _finite_float(spec.get("top_z_mm", board_thickness), name="top_z_mm")
        bottom_z = _finite_float(spec.get("bottom_z_mm", top_z - board_thickness), name="bottom_z_mm")

        eff_board_bounds: tuple[float, float, float, float] | None = None
        if board_bounds_mm is not None:
            eff_board_bounds = _parse_board_bounds(board_bounds_mm, name="board_bounds_mm")
        elif spec.get("board_bounds_mm") is not None:
            eff_board_bounds = _parse_board_bounds(spec["board_bounds_mm"], name="spec.board_bounds_mm")

        tols = spec.get("tolerances") or {}
        if not isinstance(tols, dict):
            raise ValueError("spec.tolerances must be a JSON object.")
        dim_tol = _finite_float(tols.get("dim_tol_mm", spec.get("dim_tol_mm", 0.0)), name="dim_tol_mm", non_negative=True)
        place_tol = _finite_float(tols.get("place_tol_mm", spec.get("place_tol_mm", 0.0)), name="place_tol_mm", non_negative=True)
        reg_tol = _finite_float(tols.get("reg_tol_mm", spec.get("reg_tol_mm", 0.0)), name="reg_tol_mm", non_negative=True)
        pcb_xy_tol = _finite_float(tols.get("pcb_xy_tol_mm", spec.get("pcb_xy_tol_mm", 0.0)), name="pcb_xy_tol_mm", non_negative=True)
        enclosure_tol = _finite_float(tols.get("enclosure_tol_mm", spec.get("enclosure_tol_mm", 0.0)), name="enclosure_tol_mm", non_negative=True)
        z_tol = _finite_float(tols.get("z_tol_mm", spec.get("z_tol_mm", 0.0)), name="z_tol_mm", non_negative=True)
        total_tol = dim_tol + place_tol + reg_tol + pcb_xy_tol + enclosure_tol + z_tol

        ref_clr_overrides: dict[str, float] = {}
        for rkey, rval in (spec.get("ref_clearance_overrides_mm") or {}).items():
            ref_clr_overrides[str(rkey).strip()] = _finite_float(rval, name=f"ref_clearance_overrides_mm.{rkey}", non_negative=True)
    except ValueError as exc:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "code": "MCAD_SPEC_INVALID",
            "spec_sha256": spec_sha256,
            "error": str(exc),
        }

    # Audit spec relaxations & zero-tolerance nominal-only assumptions
    spec_relaxations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if eff_min_clr < 0.30 - 1e-9:
        relax_msg = (
            f"min_clearance_mm={eff_min_clr:.3f} mm is relaxed below 0.30 mm "
            "(engineering default 0.50 mm); verify assembly & molding tolerances."
        )
        spec_relaxations.append({
            "code": "SPEC_RELAXED",
            "field": "min_clearance_mm",
            "value": round(eff_min_clr, 4),
            "threshold_mm": 0.30,
            "default_mm": 0.50,
            "message": relax_msg,
        })
        warnings.append({
            "code": "SPEC_RELAXED",
            "field": "min_clearance_mm",
            "value": round(eff_min_clr, 4),
            "detail": relax_msg,
        })
    if total_tol <= 1e-12:
        zero_tol_msg = (
            "All tolerance keys (dim_tol_mm, place_tol_mm, reg_tol_mm, pcb_xy_tol_mm, "
            "enclosure_tol_mm, z_tol_mm) are 0.0 or omitted; nominal-only 3D check assumed."
        )
        spec_relaxations.append({
            "code": "MCAD_ZERO_TOLERANCE_ASSUMED",
            "field": "tolerances",
            "value": 0.0,
            "message": zero_tol_msg,
        })
        warnings.append({
            "code": "MCAD_ZERO_TOLERANCE_ASSUMED",
            "field": "tolerances",
            "detail": zero_tol_msg,
        })

    # Validate rigid registration transform (det(R) = +1, R^T R = I)
    reg_mat, reg_trsf, reg_err = _build_rigid_matrix(spec.get("registration") or {})
    if reg_err or reg_mat is None or reg_trsf is None:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "code": "MCAD_INVALID_REGISTRATION_TRANSFORM",
            "spec_sha256": spec_sha256,
            "error": reg_err or "Invalid registration transform.",
        }

    # Enclosure-only mode fail-closed guards (NEVER silently discard fit-check inputs!)
    if board_step is None:
        if export_height_keepouts is None:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_BOARD_STEP_REQUIRED",
                "spec_sha256": spec_sha256,
                "error": "--board-step is required unless exporting enclosure height keepouts.",
            }
        disallowed_spec_keys = [
            k for k in ("expected_critical_refs", "expected_refs", "access_envelopes")
            if k in spec and spec[k] is not None
        ]
        if pcb_path is not None or disallowed_spec_keys:
            parts_msg = []
            if pcb_path is not None:
                parts_msg.append("--pcb")
            if disallowed_spec_keys:
                parts_msg.append(f"spec keys {disallowed_spec_keys}")
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_ENCLOSURE_ONLY_UNSUPPORTED_ARGS",
                "spec_sha256": spec_sha256,
                "error": (
                    f"Enclosure-only height export cannot run fit/coverage/access checks ({', '.join(parts_msg)}). "
                    "Supply --board-step for a 3D fit check, or remove fit-check arguments to export keepouts only."
                ),
            }
        if eff_board_bounds is None:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_BOARD_BOUNDS_REQUIRED",
                "spec_sha256": spec_sha256,
                "error": (
                    "Enclosure-only height keepout export requires --board-bounds-mm xmin,ymin,xmax,ymax "
                    "(or board_bounds_mm in --spec) in KiCad coordinates."
                ),
            }

    if board_step is not None:
        board_occs, board_invalid, board_err = read_step_xcaf(board_step, extra_trsf=None)
        if board_err:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_BOARD_STEP_READ_ERROR",
                "spec_sha256": spec_sha256,
                "error": board_err,
            }

    enc_occs, enc_invalid, enc_err = read_step_xcaf(enclosure_step, extra_trsf=reg_trsf)
    if enc_err:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "code": "MCAD_ENCLOSURE_STEP_READ_ERROR",
            "spec_sha256": spec_sha256,
            "error": enc_err,
        }

    enclosure_sha256 = hashlib.sha256(enclosure_step.read_bytes()).hexdigest()
    tool_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    def build_keepouts_data() -> dict[str, Any]:
        top_slabs = spec.get("height_keepout_slabs_mm")
        bot_slabs = spec.get("bottom_height_keepout_slabs_mm")
        hk_data = extract_height_keepouts(
            enc_occs,
            top_z_mm=top_z,
            bottom_z_mm=bottom_z,
            clearance_mm=eff_min_clr,
            total_tol_mm=total_tol,
            top_slabs_mm=top_slabs,
            bottom_slabs_mm=bot_slabs,
            enclosure_only=board_step is None,
            board_bounds_mm=eff_board_bounds,
        )
        hk_data["enclosure_sha256"] = enclosure_sha256
        hk_data["tool_sha256"] = tool_sha256
        hk_data["spec_sha256"] = spec_sha256
        return hk_data

    def write_keepouts(hk_data: dict[str, Any]) -> dict[str, Any]:
        assert export_height_keepouts is not None
        export_height_keepouts.parent.mkdir(parents=True, exist_ok=True)
        export_height_keepouts.write_text(json.dumps(hk_data, indent=2), encoding="utf-8")
        return {
            "exported_path": str(export_height_keepouts),
            "regions_count": len(hk_data["height_keepout_regions"]),
            "unsat_rects_count": len(hk_data["unsat_keepout_rects"]),
            "xy_inflation_mm": hk_data["xy_inflation_mm"],
            "board_bounds_mm": hk_data["board_bounds_mm"],
            "enclosure_xy_overlap_ratio": hk_data["enclosure_xy_overlap_ratio"],
            "enclosure_sha256": enclosure_sha256,
        }

    if board_step is None:
        if enc_invalid or any(not occ["solids"] for occ in enc_occs):
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_INVALID_BREP_SHAPE",
                "spec_sha256": spec_sha256,
                "error": "Height export requires valid enclosure solids.",
            }
        hk_data = build_keepouts_data()
        overlap_area = hk_data.get("enclosure_xy_overlap_area_mm2")
        overlap_ratio = hk_data.get("enclosure_xy_overlap_ratio")
        if overlap_area is None or overlap_area <= 1e-9:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_ENCLOSURE_BOARD_BOUNDS_DISJOINT",
                "spec_sha256": spec_sha256,
                "enclosure_step": str(enclosure_step),
                "enclosure_sha256": enclosure_sha256,
                "board_bounds_mm": list(eff_board_bounds) if eff_board_bounds is not None else None,
                "enclosure_xy_overlap_ratio": 0.0,
                "error": (
                    f"Enclosure XY footprint in KiCad (X, -Y) frame has 0 overlap with board_bounds_mm="
                    f"{list(eff_board_bounds) if eff_board_bounds is not None else None}. "
                    "Check Y-sign convention (Y_step = -Y_kicad) and spec.registration."
                ),
            }
        if len(hk_data["height_keepout_regions"]) == 0:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_EMPTY_HEIGHT_KEEPOUTS",
                "spec_sha256": spec_sha256,
                "enclosure_step": str(enclosure_step),
                "enclosure_sha256": enclosure_sha256,
                "board_bounds_mm": list(eff_board_bounds) if eff_board_bounds is not None else None,
                "enclosure_xy_overlap_ratio": overlap_ratio,
                "error": (
                    "Enclosure height keepout export produced 0 regions within board_bounds_mm. "
                    "Verify board_bounds_mm, top_z_mm/bottom_z_mm, and spec.registration."
                ),
            }
        hk_summary = write_keepouts(hk_data)
        export_findings: list[dict[str, Any]] = []
        for w in warnings:
            export_findings.append({
                "code": w["code"],
                "severity": "warning",
                "message": w["detail"],
            })
        if overlap_ratio is not None and overlap_ratio < 0.5:
            export_findings.append({
                "code": "MCAD_PARTIAL_BOARD_OVERLAP",
                "severity": "warning",
                "message": (
                    f"Enclosure XY footprint covers only {overlap_ratio:.1%} of board_bounds_mm; "
                    "verify Y-sign convention (Y_step = -Y_kicad) and registration."
                ),
            })
        return EXIT_PASS, {
            "status": "EXPORTED_NOT_A_FIT_CHECK",
            "exit_code": EXIT_PASS,
            "mode": "enclosure_height_keepouts_only",
            "enclosure_step": str(enclosure_step),
            "enclosure_sha256": enclosure_sha256,
            "spec_sha256": spec_sha256,
            "enclosure_parts_count": len(enc_occs),
            "board_bounds_mm": list(eff_board_bounds) if eff_board_bounds is not None else None,
            "height_keepouts": hk_summary,
            "spec_relaxations": spec_relaxations,
            "warnings": warnings,
            "findings": export_findings,
        }

    incomplete_reasons: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []

    if board_invalid or enc_invalid:
        incomplete_reasons.append(
            {
                "code": "MCAD_INVALID_BREP_SHAPE",
                "board_invalid_count": len(board_invalid),
                "enclosure_invalid_count": len(enc_invalid),
                "samples": (board_invalid + enc_invalid)[:10],
                "detail": "BRepCheck_Analyzer detected invalid B-Rep solid(s) in STEP input.",
            }
        )

    # 1. Model coverage verification (against --pcb and/or spec.expected_critical_refs / spec.expected_refs)
    found_refs = sorted({o["ref_des"] for o in board_occs})
    found_ref_set = set(found_refs)

    expected_critical: set[str] = set()
    for r in (spec.get("expected_critical_refs") or []):
        if str(r).strip():
            expected_critical.add(str(r).strip())
    for r in (spec.get("expected_refs") or []):
        if str(r).strip():
            expected_critical.add(str(r).strip())

    pcb_refs: set[str] = set()
    if pcb_path is not None:
        extracted, pcb_err = _extract_pcb_expected_refs(pcb_path)
        if pcb_err or extracted is None:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_PCB_READ_ERROR",
                "spec_sha256": spec_sha256,
                "error": pcb_err or "Failed to read --pcb.",
            }
        pcb_refs = extracted
        expected_critical |= pcb_refs

    missing_critical = sorted(expected_critical - found_ref_set)
    if missing_critical:
        incomplete_reasons.append(
            {
                "code": "MCAD_MISSING_CRITICAL_MODEL",
                "missing_refs": missing_critical,
                "expected_count": len(expected_critical),
                "matched_count": len(expected_critical - set(missing_critical)),
                "detail": (
                    f"{len(missing_critical)} expected/critical component(s) are missing 3D models in board STEP: "
                    f"{missing_critical[:15]}. Refusing silent PASS!"
                ),
            }
        )

    # 2. Board-vs-Enclosure exact 3D clearance, collision & full-containment check
    allowed_contact_refs = {str(r).strip() for r in (spec.get("allowed_contact_refs") or []) if str(r).strip()}
    exclude_pcb_substrate = bool(spec.get("exclude_pcb_substrate_from_clearance", False))

    pairs_tested_exact = 0
    min_observed_dist_mm: float | None = None
    min_observed_margin_mm: float | None = None
    closest_pair_summary: dict[str, Any] | None = None

    for b_occ in board_occs:
        b_ref = b_occ["ref_des"]
        if exclude_pcb_substrate and b_occ["is_pcb_substrate"]:
            continue
        if b_ref in allowed_contact_refs:
            continue
        req_clr = ref_clr_overrides.get(b_ref, eff_min_clr)
        broad_pad = req_clr + total_tol + 0.05

        for e_occ in enc_occs:
            if not _aabb_overlap(b_occ["bbox"], e_occ["bbox"], pad=broad_pad):
                # Still track true minimum distance if no pairs are close? Only run exact on broad-phase hits,
                # plus compute exact distance if we haven't found any close pair yet and assembly is small.
                continue

            pairs_tested_exact += 1
            res = _check_pair_exact(b_occ, e_occ, req_clr, total_tol)
            if "error" in res:
                incomplete_reasons.append({"code": "MCAD_EXACT_QUERY_ERROR", "detail": res["error"]})
                continue

            d = res["dist_mm"]
            m = res["margin_mm"]
            if min_observed_dist_mm is None or d < min_observed_dist_mm:
                min_observed_dist_mm = d
                min_observed_margin_mm = m
                closest_pair_summary = {
                    "pcb_ref": b_ref,
                    "enclosure_part": e_occ["ref_des"],
                    **res,
                }

            cls = res["classification"]
            if cls == "CONTAINMENT":
                violations.append(
                    {
                        "code": "MCAD_CONTAINMENT",
                        "ref_des": b_ref,
                        "enclosure_part": e_occ["ref_des"],
                        **res,
                        "detail": (
                            f"Component '{b_ref}' is completely contained inside solid enclosure part '{e_occ['ref_des']}' "
                            f"(overlap volume={res['interference_volume_mm3']:.4f} mm^3)."
                        ),
                    }
                )
            elif cls == "COLLISION":
                violations.append(
                    {
                        "code": "MCAD_COLLISION",
                        "ref_des": b_ref,
                        "enclosure_part": e_occ["ref_des"],
                        **res,
                        "detail": (
                            f"Component '{b_ref}' collides with enclosure part '{e_occ['ref_des']}' "
                            f"(interference volume={res['interference_volume_mm3']:.4f} mm^3)."
                        ),
                    }
                )
            elif cls in ("TOUCHING", "CLEARANCE_VIOLATION") and m < -1e-6:
                violations.append(
                    {
                        "code": "MCAD_CLEARANCE_VIOLATION",
                        "ref_des": b_ref,
                        "enclosure_part": e_occ["ref_des"],
                        **res,
                        "detail": (
                            f"Component '{b_ref}' violates clearance to enclosure '{e_occ['ref_des']}': "
                            f"dist={d:.4f} mm, required={req_clr:.3f} mm + tol={total_tol:.3f} mm -> margin={m:.4f} mm."
                        ),
                    }
                )

    # If broad-phase pruned every pair (all components comfortably far from enclosure), compute exact global min
    # distance across non-excluded pairs when pair count is moderate (<= 5000) so `min_distance_mm` is always reported!
    if min_observed_dist_mm is None:
        active_board = [
            b for b in board_occs
            if not (exclude_pcb_substrate and b["is_pcb_substrate"]) and b["ref_des"] not in allowed_contact_refs
        ]
        if len(active_board) * len(enc_occs) <= 5000:
            for b_occ in active_board:
                b_ref = b_occ["ref_des"]
                req_clr = ref_clr_overrides.get(b_ref, eff_min_clr)
                for e_occ in enc_occs:
                    ex = BRepExtrema_DistShapeShape(b_occ["shape"], e_occ["shape"])
                    if not ex.IsDone() or ex.NbSolution() < 1:
                        continue
                    d = float(ex.Value())
                    m = d - req_clr - total_tol
                    if min_observed_dist_mm is None or d < min_observed_dist_mm:
                        p1, p2 = ex.PointOnShape1(1), ex.PointOnShape2(1)
                        min_observed_dist_mm = round(d, 5)
                        min_observed_margin_mm = round(m, 5)
                        closest_pair_summary = {
                            "pcb_ref": b_ref,
                            "enclosure_part": e_occ["ref_des"],
                            "classification": "CLEAR",
                            "dist_mm": min_observed_dist_mm,
                            "required_clearance_mm": round(req_clr, 4),
                            "total_tolerance_mm": round(total_tol, 4),
                            "margin_mm": min_observed_margin_mm,
                            "interference_volume_mm3": 0.0,
                            "witness_pcb_mm": [round(float(p1.X()), 4), round(float(p1.Y()), 4), round(float(p1.Z()), 4)],
                            "witness_other_mm": [round(float(p2.X()), 4), round(float(p2.Y()), 4), round(float(p2.Z()), 4)],
                        }

    # 3. Swept Access Envelopes check (with per-envelope distance, connector anchoring & overmold/recess audit)
    raw_envelopes = spec.get("access_envelopes") or []
    if not isinstance(raw_envelopes, list):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "code": "MCAD_SPEC_INVALID",
            "spec_sha256": spec_sha256,
            "error": "spec.access_envelopes must be a JSON list.",
        }

    # Index board component 3D bounding boxes by RefDes for connector anchoring & overmold recess checks
    board_bboxes_by_ref: dict[str, list[tuple[float, float, float, float, float, float]]] = {}
    for occ in board_occs:
        board_bboxes_by_ref.setdefault(occ["ref_des"], []).append(occ["bbox"])
    enc_union_bb = _union_bboxes([o["bbox"] for o in enc_occs])

    envelopes_audited = 0
    envelope_details: list[dict[str, Any]] = []
    for eidx, env_spec in enumerate(raw_envelopes):
        raw_conn_ref = env_spec.get("connector_ref") if isinstance(env_spec, dict) else None
        conn_ref_key = str(raw_conn_ref).strip() if raw_conn_ref is not None and str(raw_conn_ref).strip() else None
        conn_bbox = _union_bboxes(board_bboxes_by_ref.get(conn_ref_key, [])) if conn_ref_key else None

        env_occ, env_err = _build_swept_envelope_shape(env_spec, eidx, connector_bbox=conn_bbox)
        if env_err or env_occ is None:
            return EXIT_VALIDATION_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "code": "MCAD_INVALID_ACCESS_ENVELOPE",
                "spec_sha256": spec_sha256,
                "error": env_err or f"Invalid access_envelopes[{eidx}].",
            }
        envelopes_audited += 1
        env_name = env_occ["ref_des"]
        env_clr = float(env_occ["min_clearance_mm"])
        env_pad = env_clr + total_tol + 0.05
        excl = env_occ["exclude_refs"]
        conn_ref = env_occ["connector_ref"]

        # Connector anchoring check (1.5 mm threshold against actual connector 3D bounding box)
        anchored_to_connector: bool | None
        if conn_ref is None:
            anchored_to_connector = None
            warnings.append({
                "code": "MCAD_ENVELOPE_NO_CONNECTOR_REF",
                "envelope_name": env_name,
                "detail": (
                    f"Access envelope '{env_name}' omits 'connector_ref'; cannot verify "
                    "that the corridor starts anchored to the mating connector."
                ),
            })
        elif conn_bbox is None:
            anchored_to_connector = False
            warnings.append({
                "code": "MCAD_ENVELOPE_UNANCHORED",
                "envelope_name": env_name,
                "connector_ref": conn_ref,
                "detail": (
                    f"Access envelope '{env_name}' references connector_ref '{conn_ref}', "
                    "which was not found in --board-step."
                ),
            })
        else:
            anchor_dist = _aabb_distance(env_occ["start_bbox"], conn_bbox)
            if anchor_dist > 1.5 + 1e-6:
                anchored_to_connector = False
                warnings.append({
                    "code": "MCAD_ENVELOPE_UNANCHORED",
                    "envelope_name": env_name,
                    "connector_ref": conn_ref,
                    "anchor_distance_mm": round(anchor_dist, 4),
                    "max_anchor_distance_mm": 1.5,
                    "detail": (
                        f"Access envelope '{env_name}' starts {anchor_dist:.2f} mm away from "
                        f"connector '{conn_ref}' 3D bounding box (> 1.5 mm limit); "
                        "verify envelope origin is anchored at the connector face."
                    ),
                })
            else:
                anchored_to_connector = True

        obstacles = [("component", occ) for occ in board_occs
                     if occ["ref_des"] not in excl and not (exclude_pcb_substrate and occ["is_pcb_substrate"])]
        if env_spec.get("check_enclosure", True):
            obstacles.extend(("enclosure", occ) for occ in enc_occs)

        targets_to_audit: list[tuple[str, dict[str, Any]]] = [("envelope", env_occ)]
        if env_occ.get("overmold_occ") is not None:
            targets_to_audit.append(("overmold", env_occ["overmold_occ"]))

        env_min_dist: float | None = None
        env_closest_obstacle: str | None = None
        env_had_violation = False

        for target_tag, target_occ in targets_to_audit:
            tested_ids: set[int] = set()
            for oidx, (kind, obstacle) in enumerate(obstacles):
                if not _aabb_overlap(obstacle["bbox"], target_occ["bbox"], pad=env_pad):
                    continue
                tested_ids.add(oidx)
                res = _check_pair_exact(obstacle, target_occ, env_clr, total_tol)
                if "error" in res:
                    incomplete_reasons.append({"code": "MCAD_EXACT_QUERY_ERROR", "detail": res["error"]})
                    continue
                d_val = float(res["dist_mm"])
                if env_min_dist is None or d_val < env_min_dist:
                    env_min_dist = round(d_val, 5)
                    env_closest_obstacle = obstacle["ref_des"]
                cls = res["classification"]
                if cls in ("COLLISION", "CONTAINMENT") or res["margin_mm"] < -1e-6:
                    env_had_violation = True
                    target_desc = (
                        f"overmold envelope ({env_occ['overmold_width_mm']:g}x{env_occ['overmold_height_mm']:g} mm) of '{env_name}'"
                        if target_tag == "overmold"
                        else f"swept access envelope '{env_name}'"
                    )
                    violations.append(
                        {
                            "code": "MCAD_ACCESS_ENVELOPE_VIOLATION",
                            "envelope_name": env_name,
                            "envelope_part": target_tag,
                            "obstacle_type": kind,
                            "ref_des": obstacle["ref_des"],
                            **res,
                            "detail": (
                                f"{kind.title()} '{obstacle['ref_des']}' blocks {target_desc} "
                                f"({cls}, dist={res['dist_mm']:.4f} mm, vol={res['interference_volume_mm3']:.4f} mm^3)."
                            ),
                        }
                    )

            # Exact AABB-pruned minimum distance sweep so passing envelopes also report true min_distance_mm & closest_obstacle
            remaining = [
                (_aabb_distance(obstacle["bbox"], target_occ["bbox"]), obstacle)
                for oidx, (_, obstacle) in enumerate(obstacles)
                if oidx not in tested_ids
            ]
            remaining.sort(key=lambda item: item[0])
            for lb_dist, obstacle in remaining:
                if env_min_dist is not None and lb_dist >= env_min_dist - 1e-6:
                    break
                ex = BRepExtrema_DistShapeShape(obstacle["shape"], target_occ["shape"])
                if not ex.IsDone() or ex.NbSolution() < 1:
                    continue
                d_val = float(ex.Value())
                if env_min_dist is None or d_val < env_min_dist:
                    env_min_dist = round(d_val, 5)
                    env_closest_obstacle = obstacle["ref_des"]

        # Receptacle recess check for overmold presets / overmold dimensions
        if (
            env_occ.get("has_overmold")
            and (env_occ.get("mating_origin_mm") is not None or conn_bbox is not None)
            and enc_union_bb is not None
            and env_occ.get("insertion_axis") is not None
        ):
            u_axis = env_occ["insertion_axis"]
            if env_occ.get("mating_origin_mm") is not None:
                recess_face_c = np.array(env_occ["mating_origin_mm"], dtype=float)
                conn_front = float(np.dot(recess_face_c, u_axis))
            else:
                recess_face_c = _bbox_front_face_center(conn_bbox, u_axis)
                _, conn_front = _project_bbox_along_axis(conn_bbox, u_axis)
            _, enc_outer = _project_bbox_along_axis(enc_union_bb, u_axis)
            recess_mm = enc_outer - conn_front
            max_recess = float(env_occ.get("max_recess_mm", 2.5))
            if recess_mm > max_recess + 1e-6:
                ov_w = float(env_occ["overmold_width_mm"])
                ov_h = float(env_occ["overmold_height_mm"])
                recess_shp = _build_oriented_extrusion_box(recess_face_c, u_axis, ov_w, ov_h, recess_mm)
                recess_bb = _shape_bbox(recess_shp)
                overmold_blocked_by_wall = False
                if recess_bb is not None:
                    for e_occ in enc_occs:
                        if not _aabb_overlap(e_occ["bbox"], recess_bb, pad=1e-4):
                            continue
                        common_r = BRepAlgoAPI_Common(e_occ["shape"], recess_shp)
                        common_r.Build()
                        if common_r.IsDone() and _shape_volume(common_r.Shape()) > 1e-6:
                            overmold_blocked_by_wall = True
                            break
                        ex_r = BRepExtrema_DistShapeShape(e_occ["shape"], recess_shp)
                        if ex_r.IsDone() and ex_r.NbSolution() >= 1 and float(ex_r.Value()) <= 1e-4:
                            overmold_blocked_by_wall = True
                            break
                if overmold_blocked_by_wall:
                    conn_label = conn_ref or env_name
                    warnings.append({
                        "code": "MCAD_RECEPTACLE_RECESS",
                        "envelope_name": env_name,
                        "connector_ref": conn_ref,
                        "recess_mm": round(recess_mm, 3),
                        "max_recess_mm": round(max_recess, 3),
                        "overmold_mm": [round(ov_w, 2), round(ov_h, 2)],
                        "detail": (
                            f"Connector '{conn_label}' front face is recessed {recess_mm:.2f} mm behind the enclosure "
                            f"outer wall (> {max_recess:.1f} mm limit) without sufficient opening width/height "
                            f"for the {ov_w:g}x{ov_h:g} mm plug overmold."
                        ),
                    })

        envelope_details.append({
            "name": env_name,
            "connector_ref": conn_ref,
            "min_distance_mm": env_min_dist,
            "closest_obstacle": env_closest_obstacle,
            "required_clearance_mm": round(env_clr, 4),
            "passed": not env_had_violation,
            "anchored_to_connector": anchored_to_connector,
        })

    height_keepouts_summary = write_keepouts(build_keepouts_data()) if export_height_keepouts is not None else None

    # Combine exit codes with strict precedence 5 > 1 > 4 > 3 > 6 > 0
    codes: list[int] = [EXIT_PASS]
    if incomplete_reasons:
        codes.append(EXIT_VALIDATION_INCOMPLETE)
    if violations:
        codes.append(EXIT_DESIGN_VIOLATION)
    rc = _combine_exit_codes(*codes)

    status_map = {
        EXIT_PASS: "PASS",
        EXIT_TOOL_MISSING: "TOOL_MISSING_FAIL_CLOSED",
        EXIT_DESIGN_VIOLATION: "DESIGN_VIOLATION",
        EXIT_VALIDATION_INCOMPLETE: "VALIDATION_INCOMPLETE",
        EXIT_UNSOUND_TAMPER: "UNSOUND_TAMPER",
        EXIT_EXTERNAL_CONFIRMATION: "EXTERNAL_CONFIRMATION",
    }

    tolerances_report: dict[str, float] = {
        "dim_tol_mm": dim_tol,
        "place_tol_mm": place_tol,
        "reg_tol_mm": reg_tol,
        "total_tol_mm": total_tol,
    }
    if pcb_xy_tol > 0.0:
        tolerances_report["pcb_xy_tol_mm"] = pcb_xy_tol
    if enclosure_tol > 0.0:
        tolerances_report["enclosure_tol_mm"] = enclosure_tol
    if z_tol > 0.0:
        tolerances_report["z_tol_mm"] = z_tol

    report: dict[str, Any] = {
        "status": status_map.get(rc, "VALIDATION_INCOMPLETE"),
        "exit_code": rc,
        "board_step": str(board_step),
        "enclosure_step": str(enclosure_step),
        "enclosure_sha256": enclosure_sha256,
        "spec_sha256": spec_sha256,
        "min_clearance_mm": eff_min_clr,
        "tolerances_mm": tolerances_report,
        "registration_det_r": round(float(np.linalg.det(reg_mat[:3, :3])), 6),
        "board_occurrences_count": len(board_occs),
        "board_unique_refs_count": len(found_refs),
        "board_refs": found_refs,
        "enclosure_parts_count": len(enc_occs),
        "model_coverage": {
            "expected_critical_count": len(expected_critical),
            "matched_count": len(expected_critical - set(missing_critical)),
            "missing_critical_refs": missing_critical,
        },
        "pairs_tested_exact": pairs_tested_exact,
        "envelopes_audited": envelopes_audited,
        "envelope_details": envelope_details,
        "min_distance_mm": min_observed_dist_mm,
        "min_margin_mm": min_observed_margin_mm,
        "closest_pair": closest_pair_summary,
        "height_keepouts": height_keepouts_summary,
        "spec_relaxations": spec_relaxations,
        "warning_count": len(warnings),
        "warnings": warnings,
        "incomplete_reasons_count": len(incomplete_reasons),
        "incomplete_reasons": incomplete_reasons,
        "violation_count": len(violations),
        "violations": violations,
    }
    if incomplete_reasons and len(incomplete_reasons) == 1:
        report["code"] = incomplete_reasons[0]["code"]
    return rc, report


def _write_xcaf_step(step_path: Path, root_name: str, parts: list[tuple[str, str, Any, tuple[float, float, float]]]) -> None:
    """Helper to write a real XCAF STEP assembly (supporting shared prototypes across multiple occurrences)."""
    app = XCAFApp_Application.GetApplication_s()
    doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    app.NewDocument(TCollection_ExtendedString("MDTV-XCAF"), doc)
    st = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())

    root_lbl = st.NewShape()
    TDataStd_Name.Set_s(root_lbl, TCollection_ExtendedString(root_name))

    proto_cache: dict[str, Any] = {}
    for occ_name, proto_name, shape, (tx, ty, tz) in parts:
        if proto_name not in proto_cache:
            plbl = st.AddShape(shape, False)
            TDataStd_Name.Set_s(plbl, TCollection_ExtendedString(proto_name))
            proto_cache[proto_name] = plbl
        tr = gp_Trsf()
        tr.SetTranslation(gp_Vec(float(tx), float(ty), float(tz)))
        clbl = st.AddComponent(root_lbl, proto_cache[proto_name], TopLoc_Location(tr))
        TDataStd_Name.Set_s(clbl, TCollection_ExtendedString(occ_name))

    st.UpdateAssemblies()
    writer = STEPCAFControl_Writer()
    writer.SetNameMode(True)
    with _suppress_c_stdout():
        writer.Transfer(doc, STEPControl_AsIs)
        status = writer.Write(str(step_path))
    if status != IFSelect_RetDone:
        raise RuntimeError(f"STEPCAFControl_Writer failed writing '{step_path}' (status={status})")


def _emit_report(report: dict[str, Any], out: Path | None, *, exit_code: int | None = None) -> None:
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if exit_code is not None:
        report["exit_code"] = exit_code
    elif "exit_code" not in report:
        report["exit_code"] = EXIT_PASS
    if "spec_sha256" not in report:
        report["spec_sha256"] = None
    if "findings" not in report:
        findings: list[dict[str, Any]] = []
        for v in report.get("violations") or []:
            findings.append({
                "code": v.get("code", "MCAD_VIOLATION"),
                "severity": "error",
                "ref": v.get("ref_des"),
                "message": v.get("detail") or str(v.get("code", "MCAD_VIOLATION")),
            })
        for w in report.get("warnings") or []:
            findings.append({
                "code": w.get("code", "MCAD_WARNING"),
                "severity": "warning",
                "ref": w.get("connector_ref") or w.get("ref_des"),
                "message": w.get("detail") or str(w.get("code", "MCAD_WARNING")),
            })
        for ir in report.get("incomplete_reasons") or []:
            findings.append({
                "code": ir.get("code", "VALIDATION_INCOMPLETE"),
                "severity": "error",
                "message": ir.get("detail") or str(ir.get("code", "VALIDATION_INCOMPLETE")),
            })
        if report.get("error") and not findings:
            findings.append({
                "code": report.get("code") or report.get("status", "ERROR"),
                "severity": "error",
                "message": str(report["error"]),
            })
        report["findings"] = findings
    data = json.dumps(report, indent=2)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(data + "\n", encoding="utf-8")
    print(data)


def run_self_test(out: Path | None = None) -> int:
    if not OCP_OK:
        _emit_report(
            {
                "status": "TOOL_MISSING_FAIL_CLOSED",
                "self_test": "FAIL",
                "exit_code": EXIT_TOOL_MISSING,
                "error": OCP_ERR,
            },
            out,
        )
        return EXIT_TOOL_MISSING

    with tempfile.TemporaryDirectory(prefix="mcad_fit_v6_test_") as td:
        root = Path(td)

        # Shared prototype box for 5 identical capacitors C1..C5 (2 x 1 x 2 mm)
        cap_proto = BRepPrimAPI_MakeBox(2.0, 1.0, 2.0).Shape()
        # Tall capacitor (4 x 4 x 8 mm)
        tall_cap = BRepPrimAPI_MakeBox(4.0, 4.0, 8.0).Shape()
        # Small component (1.0 x 1.0 x 1.0 mm)
        tiny_part = BRepPrimAPI_MakeBox(1.0, 1.0, 1.0).Shape()
        # USB connector body at board edge (x in [0..6], y in [10..18], z in [0..4])
        conn_body = BRepPrimAPI_MakeBox(6.0, 8.0, 4.0).Shape()
        # Blocker component placed directly in front of USB connector plug corridor
        blocker_part = BRepPrimAPI_MakeBox(2.0, 2.0, 3.0).Shape()

        # Hollow enclosure: outer [-5..45] x [-5..45] x [-5..12], inner cavity [0..40] x [0..40] x [-2..10]
        # Inside cavity top ceiling is at z = 10.0 mm; bottom cavity floor at z = -2.0 mm.
        enc_outer = BRepPrimAPI_MakeBox(gp_Pnt(-5, -5, -5), gp_Pnt(45, 45, 12)).Shape()
        enc_inner = BRepPrimAPI_MakeBox(gp_Pnt(0, 0, -2), gp_Pnt(40, 40, 10)).Shape()
        enc_hollow = BRepAlgoAPI_Cut(enc_outer, enc_inner).Shape()
        # Add a lid rib hanging down to z = 6.0 mm in region x in [18..24], y in [5..35], z in [6..10]
        lid_rib = BRepPrimAPI_MakeBox(gp_Pnt(18, 5, 6), gp_Pnt(24, 35, 10)).Shape()
        enc_with_rib = BRepAlgoAPI_Fuse(enc_hollow, lid_rib).Shape()
        # Add a solid mounting boss in corner x in [30..38], y in [30..38], z in [0..10]
        solid_boss = BRepPrimAPI_MakeBox(gp_Pnt(30, 30, 0), gp_Pnt(38, 38, 10)).Shape()
        enc_full = BRepAlgoAPI_Fuse(enc_with_rib, solid_boss).Shape()

        enc_step = root / "enclosure.step"
        _write_xcaf_step(enc_step, "Enclosure_Asm", [("ENCLOSURE_SHELL", "ENCLOSURE_BODY", enc_full, (0, 0, 0))])

        # ------------------------------------------------------------------
        # TEST 1 & 2: Shared-definition XCAF occurrence preservation (C1..C5) + Clean clearance (2.0 mm gap vs 0.5 mm min)
        # Place C1..C5 inside cavity with z in [0..2], and a 4mm-tall part at (19, 15, 0..4) under the z=6 rib -> exact 2.0 mm gap!
        # ------------------------------------------------------------------
        board_clean_step = root / "board_clean.step"
        med_part = BRepPrimAPI_MakeBox(2.0, 2.0, 4.0).Shape()
        _write_xcaf_step(
            board_clean_step,
            "Board_Clean",
            [
                ("C1", "CAP_SHARED_PROTO", cap_proto, (4.0, 4.0, 0.0)),
                ("C2", "CAP_SHARED_PROTO", cap_proto, (8.0, 4.0, 0.0)),
                ("C3", "CAP_SHARED_PROTO", cap_proto, (12.0, 4.0, 0.0)),
                ("C4", "CAP_SHARED_PROTO", cap_proto, (4.0, 10.0, 0.0)),
                ("C5", "CAP_SHARED_PROTO", cap_proto, (8.0, 10.0, 0.0)),
                ("U1", "IC_MED_4MM", med_part, (20.0, 15.0, 0.0)),  # z in [0..4] directly under z=6 rib -> exact 2.0 mm gap!
            ],
        )
        hk_out = root / "height_keepouts.json"
        spec_clean = root / "spec_clean.json"
        spec_clean.write_text(
            json.dumps(
                {
                    "min_clearance_mm": 0.5,
                    "top_z_mm": 0.0,
                    "board_thickness_mm": 1.6,
                    "expected_critical_refs": ["C1", "C2", "C3", "C4", "C5", "U1"],
                    "height_keepout_slabs_mm": [4.0, 7.0],
                }
            ),
            encoding="utf-8",
        )
        rc_clean, out_clean = audit_mcad_fit(
            board_clean_step,
            enc_step,
            spec_path=spec_clean,
            export_height_keepouts=hk_out,
        )
        hk_data = json.loads(hk_out.read_text(encoding="utf-8"))

        # ------------------------------------------------------------------
        # TEST 3: Collision — tall capacitor C_TALL (height 8 mm) hitting lid rib at z=6 mm -> exit 3 (MCAD_COLLISION)
        # ------------------------------------------------------------------
        board_hit_step = root / "board_hit.step"
        _write_xcaf_step(
            board_hit_step,
            "Board_Hit",
            [
                ("C1", "CAP_SHARED_PROTO", cap_proto, (4.0, 4.0, 0.0)),
                ("C_TALL", "ELEC_CAP_8MM", tall_cap, (19.0, 15.0, 0.0)),  # z in [0..8] penetrates z=[6..10] rib!
            ],
        )
        rc_hit, out_hit = audit_mcad_fit(board_hit_step, enc_step, min_clearance_mm=0.5)
        hit_v = [v for v in out_hit["violations"] if v["code"] == "MCAD_COLLISION" and v["ref_des"] == "C_TALL"]

        # ------------------------------------------------------------------
        # TEST 4: Full containment trap — small part completely buried inside solid boss (zero surface intersection!)
        # Boss is [30..38] x [30..38] x [0..10]; place R_BURIED (1x1x1) at [33.5..34.5, 33.5..34.5, 4.5..5.5]
        # Note: surface distance to boss walls is 3.5 mm >> 0.5 mm min_clearance — MUST still fail with MCAD_CONTAINMENT!
        # ------------------------------------------------------------------
        board_buried_step = root / "board_buried.step"
        _write_xcaf_step(
            board_buried_step,
            "Board_Buried",
            [
                ("C1", "CAP_SHARED_PROTO", cap_proto, (4.0, 4.0, 0.0)),
                ("R_BURIED", "TINY_RES", tiny_part, (33.5, 33.5, 4.5)),
            ],
        )
        rc_buried, out_buried = audit_mcad_fit(board_buried_step, enc_step, min_clearance_mm=0.5)
        buried_v = [v for v in out_buried["violations"] if v["code"] == "MCAD_CONTAINMENT" and v["ref_des"] == "R_BURIED"]

        # ------------------------------------------------------------------
        # TEST 5: Swept plug insertion clash — component clear of enclosure, but blocks USB plug insertion corridor!
        # ------------------------------------------------------------------
        board_plug_step = root / "board_plug.step"
        _write_xcaf_step(
            board_plug_step,
            "Board_Plug",
            [
                ("J_USB", "USB_CONN", conn_body, (10.0, 10.0, 0.0)),  # x in [10..16], y in [10..18], z in [0..4]
                ("C_BLOCK", "BLOCKER_CAP", blocker_part, (4.0, 13.0, 0.0)),  # sits in x in [4..6], y in [13..15] right in front of J_USB!
            ],
        )
        spec_plug = root / "spec_plug.json"
        spec_plug.write_text(
            json.dumps(
                {
                    "min_clearance_mm": 0.5,
                    "access_envelopes": [
                        {
                            "name": "usb_plug_insertion_corridor",
                            "shape": "box",
                            "origin_mm": [7.0, 11.0, 0.5],
                            "size_mm": [3.0, 6.0, 3.0],
                            "sweep_vec_mm": [-6.0, 0.0, 0.0],  # sweeps x from 10 down to 1 -> hits C_BLOCK at x=[4..6]!
                            "exclude_refs": ["J_USB"],
                            "min_clearance_mm": 0.2,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        rc_plug, out_plug = audit_mcad_fit(board_plug_step, enc_step, spec_path=spec_plug)
        plug_v = [
            v for v in out_plug["violations"]
            if v["code"] == "MCAD_ACCESS_ENVELOPE_VIOLATION" and v["ref_des"] == "C_BLOCK"
        ]

        # ------------------------------------------------------------------
        # Extend the insertion path through the wall. Excluding the enclosure
        # from this envelope must still report the capacitor in the plug path.
        plug_spec = json.loads(spec_plug.read_text())
        envelope = plug_spec["access_envelopes"][0]
        envelope["sweep_vec_mm"][0] = -10.0
        wall_blockers = []
        for check_wall in (True, False):
            if not check_wall:
                envelope["check_enclosure"] = False
            spec_plug.write_text(json.dumps(plug_spec))
            _, wall_report = audit_mcad_fit(board_plug_step, enc_step, spec_path=spec_plug)
            wall_blockers.append({v["obstacle_type"] for v in wall_report["violations"]
                                  if v["code"] == "MCAD_ACCESS_ENVELOPE_VIOLATION"})
        wall_ok = wall_blockers == [{"component", "enclosure"}, {"component"}]

        # TEST 6: Missing critical 3D model -> exit 4 (MCAD_MISSING_CRITICAL_MODEL)
        # ------------------------------------------------------------------
        spec_missing = root / "spec_missing.json"
        spec_missing.write_text(
            json.dumps({"min_clearance_mm": 0.5, "expected_critical_refs": ["C1", "J_MISSING"]}),
            encoding="utf-8",
        )
        rc_missing, out_missing = audit_mcad_fit(board_clean_step, enc_step, spec_path=spec_missing)

        # ------------------------------------------------------------------
        # TEST 7: Mirror registration matrix (det(R) = -1) -> exit 4 (MCAD_INVALID_REGISTRATION_TRANSFORM)
        # ------------------------------------------------------------------
        spec_mirror = root / "spec_mirror.json"
        spec_mirror.write_text(
            json.dumps(
                {
                    "registration": {
                        "matrix_4x4": [
                            [-1.0, 0.0, 0.0, 0.0],
                            [0.0, 1.0, 0.0, 0.0],
                            [0.0, 0.0, 1.0, 0.0],
                            [0.0, 0.0, 0.0, 1.0],
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        rc_mirror, out_mirror = audit_mcad_fit(board_clean_step, enc_step, spec_path=spec_mirror)

        # A 6 mm rib above the top plane leaves 5.5 mm after clearance.
        rib_keepout_hit = any(
            reg["side"] == "Top" and abs(reg["max_height_mm"] - 5.5) < 1e-6
            and Polygon(reg["polygon_mm"], reg["holes_mm"]).covers(box(20.5, -20.5, 21.5, -19.5))
            for reg in hk_data["height_keepout_regions"]
        )

        # Volume increment is the projected silhouette area times travel.
        sweep_ok = True
        for vx, vy, vz in ((-3, 4, 0), (3, 4, -2), (0.003, 0, 100)):
            swept, error = _build_swept_envelope_shape({
                "shape": "cylinder", "origin_mm": [2, -1, 3], "radius_mm": 1.2,
                "length_mm": 3, "sweep_vec_mm": [vx, vy, vz],
            }, 0)
            volume = math.pi * 1.2**2 * (3 + abs(vz)) + 2 * 1.2 * 3 * math.hypot(vx, vy)
            sweep_ok = sweep_ok and error is None and len(swept["solids"]) == 1 and math.isclose(
                swept["volume_mm3"], volume, rel_tol=1e-9
            )

        ring_ok = any(
            reg["holes_mm"] and math.isclose(Polygon(reg["polygon_mm"], reg["holes_mm"]).area, reg["area_mm2"])
            for reg in hk_data["height_keepout_regions"]
        )
        # Exercise both public CLIs with the same XCAF file, KiCad coordinates and JSON artifact.
        height_path = root / "height.json"
        report_path = root / "export.json"
        export_run = subprocess.run(
            [sys.executable, __file__, "--enclosure-step", str(enc_step), "--export-height-keepouts",
             str(height_path), "--board-bounds-mm", "0,-40,40,0", "--out", str(report_path)],
            capture_output=True, text=True, check=True,
        )
        export_report = json.loads(export_run.stdout)
        exported_hk = json.loads(height_path.read_text(encoding="utf-8"))
        regions = exported_hk["height_keepout_regions"]
        # Rib [18, 24] x [-35, -5] inflated conservatively by 0.55 mm (clearance 0.5 + deflection 0.05) -> [17.45, 24.55] x [-35.55, -4.45]
        inflated_rib_box = box(17.45, -35.55, 24.55, -4.45)
        inflated_rib_ok = (
            abs(float(exported_hk.get("xy_inflation_mm", 0.0)) - 0.55) < 1e-6
            and bool(exported_hk.get("enclosure_sha256"))
            and bool(exported_hk.get("tool_sha256"))
            and exported_hk.get("board_bounds_mm") == [0.0, -40.0, 40.0, 0.0]
            and any(
                r["side"] == "Top" and abs(r["max_height_mm"] - 3.9) < 1e-6
                and Polygon(r["polygon_mm"], r["holes_mm"]).equals(inflated_rib_box)
                for r in regions
            )
        )
        clipped = all(box(0, -40, 40, 0).covers(Polygon(r["polygon_mm"], r["holes_mm"])) for r in regions)
        rib_cases = {}
        checks = [
            ("at_limit", "F.Cu", 3.9, 21.0),
            ("over_limit", "F.Cu", 4.0, 21.0),
            # Touching raw rib edge x=18 (center 17.0, width 2.0 -> right edge 18.0) MUST be UNSAT due to 0.55 mm XY inflation!
            ("rib_touching", "F.Cu", 4.0, 17.0),
            ("bottom_at_limit", "B.Cu", 1.5, 21.0),
            ("bottom_over_limit", "B.Cu", 1.51, 21.0),
        ]
        intent_path = root / "intent.json"
        for label, layer, height, x_pos in checks:
            intent_path.write_text(json.dumps({
                "board": {"origin_y_mm": -40, "width_mm": 40, "height_mm": 40},
                "components": [{"ref": "U1", "side": layer, "width_mm": 2, "depth_mm": 2,
                                "mount_height_mm": height, "fixed": True, "x_mm": x_pos, "y_mm": -20}],
            }), encoding="utf-8")
            proc = subprocess.run([sys.executable, str(Path(__file__).with_name("unsat_check.py")),
                                   "--input", str(intent_path), "--height-keepouts", str(height_path)],
                                  capture_output=True, text=True)
            rib_cases[label] = [proc.returncode, json.loads(proc.stdout)["status"]]

        # Enclosure-only safety negative tests (MUST exit 4)
        enc_only_pcb_proc = subprocess.run(
            [sys.executable, __file__, "--enclosure-step", str(enc_step),
             "--export-height-keepouts", str(root / "h_pcb.json"),
             "--board-bounds-mm", "0,-40,40,0", "--pcb", str(root / "missing.kicad_pcb")],
            capture_output=True, text=True,
        )
        fit_only_spec_path = root / "fit_only_spec.json"
        fit_only_spec_path.write_text(json.dumps({
            "expected_critical_refs": ["J1"],
            "access_envelopes": [{"shape": "box", "origin_mm": [0, 0, 0], "size_mm": [1, 1, 1]}],
        }), encoding="utf-8")
        enc_only_fit_spec_proc = subprocess.run(
            [sys.executable, __file__, "--enclosure-step", str(enc_step),
             "--export-height-keepouts", str(root / "h_fitspec.json"),
             "--board-bounds-mm", "0,-40,40,0", "--spec", str(fit_only_spec_path)],
            capture_output=True, text=True,
        )
        enc_only_missing_bounds_proc = subprocess.run(
            [sys.executable, __file__, "--enclosure-step", str(enc_step),
             "--export-height-keepouts", str(root / "h_nobounds.json")],
            capture_output=True, text=True,
        )
        enc_only_disjoint_proc = subprocess.run(
            [sys.executable, __file__, "--enclosure-step", str(enc_step),
             "--export-height-keepouts", str(root / "h_disjoint.json"),
             "--board-bounds-mm", "100,100,140,140"],
            capture_output=True, text=True,
        )
        ex_spec_proc = subprocess.run([sys.executable, __file__, "--example-spec"], capture_output=True, text=True, check=True)
        ex_spec_path = root / "example_spec.json"
        ex_spec_path.write_text(ex_spec_proc.stdout, encoding="utf-8")
        ex_reject_proc = subprocess.run(
            [sys.executable, __file__, "--enclosure-step", str(enc_step),
             "--export-height-keepouts", str(root / "h_ex.json"),
             "--board-bounds-mm", "0,-40,40,0", "--spec", str(ex_spec_path)],
            capture_output=True, text=True,
        )
        ex_reject_json = json.loads(ex_reject_proc.stdout) if ex_reject_proc.stdout.strip().startswith("{") else {}

        enclosure_only_guards_ok = (
            export_report["status"] == "EXPORTED_NOT_A_FIT_CHECK"
            and export_report["exit_code"] == EXIT_PASS
            and isinstance(export_report.get("findings"), list)
            and enc_only_pcb_proc.returncode == EXIT_VALIDATION_INCOMPLETE
            and enc_only_fit_spec_proc.returncode == EXIT_VALIDATION_INCOMPLETE
            and enc_only_missing_bounds_proc.returncode == EXIT_VALIDATION_INCOMPLETE
            and enc_only_disjoint_proc.returncode == EXIT_VALIDATION_INCOMPLETE
            and ex_reject_proc.returncode == EXIT_VALIDATION_INCOMPLETE
            and ex_reject_json.get("code") == "EXAMPLE_SPEC_UNMODIFIED"
        )
        preplacement_ok = (
            export_report["mode"] == "enclosure_height_keepouts_only"
            and export_report == json.loads(report_path.read_text(encoding="utf-8"))
            and enclosure_only_guards_ok
            and inflated_rib_ok and clipped and rib_cases == {
                "at_limit": [0, "SAT"], "over_limit": [3, "UNSAT"],
                "rib_touching": [3, "UNSAT"],
                "bottom_at_limit": [0, "SAT"], "bottom_over_limit": [3, "UNSAT"]}
        )
        # v6.2.0 checks: envelope_details, connector anchoring, usb_c_overmold + recess, spec_relaxations
        plug_det = out_plug.get("envelope_details") or []
        plug_warn_codes = {w["code"] for w in (out_plug.get("warnings") or [])}
        # Floating unanchored envelope + recessed USB-C connector + relaxed clearance (0.20 mm) & zero tol
        spec_v62 = root / "spec_v62.json"
        spec_v62.write_text(
            json.dumps(
                {
                    "min_clearance_mm": 0.20,
                    "access_envelopes": [
                        {
                            "name": "floating_env",
                            "connector_ref": "J_USB",
                            "shape": "box",
                            "origin_mm": [25.0, 11.0, 0.5],  # > 1.5 mm from J_USB [10..16]
                            "size_mm": [2.0, 4.0, 2.0],
                            "sweep_vec_mm": [0.0, 0.0, 0.0],
                            "min_clearance_mm": 0.2,
                        },
                        {
                            "name": "usbc_overmold_recessed",
                            "connector_ref": "J_USB",
                            "preset": "usb_c_overmold",
                            "sweep_vec_mm": [-18.0, 0.0, 0.0],  # J_USB front is x=10, enc outer wall is x=-5 -> 15 mm recess!
                            "min_clearance_mm": 0.2,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        _, out_v62 = audit_mcad_fit(board_plug_step, enc_step, spec_path=spec_v62)
        v62_warn_codes = {w["code"] for w in (out_v62.get("warnings") or [])}
        v62_relax_codes = {r["code"] for r in (out_v62.get("spec_relaxations") or [])}
        v62_det_map = {d["name"]: d for d in (out_v62.get("envelope_details") or [])}
        v62_ok = (
            len(plug_det) == 1
            and plug_det[0]["name"] == "usb_plug_insertion_corridor"
            and plug_det[0]["closest_obstacle"] == "C_BLOCK"
            and plug_det[0]["passed"] is False
            and plug_det[0]["anchored_to_connector"] is None
            and "MCAD_ENVELOPE_NO_CONNECTOR_REF" in plug_warn_codes
            and "MCAD_ENVELOPE_UNANCHORED" in v62_warn_codes
            and v62_det_map.get("floating_env", {}).get("anchored_to_connector") is False
            and v62_det_map.get("usbc_overmold_recessed", {}).get("anchored_to_connector") is True
            and "MCAD_RECEPTACLE_RECESS" in v62_warn_codes
            and "SPEC_RELAXED" in v62_relax_codes
            and "MCAD_ZERO_TOLERANCE_ASSUMED" in v62_relax_codes
        )

        shared_refs_ok = all(f"C{i}" in out_clean["board_refs"] for i in range(1, 6))
        ok = (
            rc_clean == EXIT_PASS
            and shared_refs_ok
            and out_clean["board_occurrences_count"] >= 6
            and out_clean["min_distance_mm"] is not None
            and abs(out_clean["min_distance_mm"] - 2.0) < 0.02
            and rc_hit == EXIT_DESIGN_VIOLATION
            and len(hit_v) >= 1
            and hit_v[0]["interference_volume_mm3"] > 1.0
            and rc_buried == EXIT_DESIGN_VIOLATION
            and len(buried_v) >= 1
            and rc_plug == EXIT_DESIGN_VIOLATION
            and len(plug_v) >= 1 and wall_ok
            and rc_missing == EXIT_VALIDATION_INCOMPLETE
            and out_missing.get("code") == "MCAD_MISSING_CRITICAL_MODEL"
            and "J_MISSING" in out_missing["model_coverage"]["missing_critical_refs"]
            and rc_mirror == EXIT_VALIDATION_INCOMPLETE
            and out_mirror.get("code") == "MCAD_INVALID_REGISTRATION_TRANSFORM"
            and rib_keepout_hit and ring_ok and sweep_ok and preplacement_ok and v62_ok
        )
        _emit_report(
            {
                "self_test": "PASS" if ok else "FAIL",
                "python_executable": Path(sys.executable).name,
                "enclosure_inflated_rib_polygon": inflated_rib_ok,
                "enclosure_only_guards_ok": enclosure_only_guards_ok,
                "enclosure_bounds_clipped": clipped,
                "enclosure_height_cases": rib_cases,
                "v62_envelope_overmold_relaxation_ok": v62_ok,
                "shared_proto_occurrences_count": out_clean["board_occurrences_count"],
                "shared_proto_refs": out_clean["board_refs"],
                "clean_clearance_rc": rc_clean,
                "clean_min_distance_mm": out_clean["min_distance_mm"],
                "collision_tall_cap_rc": rc_hit,
                "collision_ref": hit_v[0]["ref_des"] if hit_v else None,
                "collision_volume_mm3": hit_v[0]["interference_volume_mm3"] if hit_v else None,
                "containment_buried_rc": rc_buried,
                "containment_ref": buried_v[0]["ref_des"] if buried_v else None,
                "cylinder_sweep_volumes_ok": sweep_ok,
                "height_keepout_hole_roundtrip_ok": ring_ok,
                "swept_plug_clash_rc": rc_plug,
                "swept_plug_blocking_ref": plug_v[0]["ref_des"] if plug_v else None,
                "missing_critical_model_rc": rc_missing,
                "missing_critical_refs": out_missing["model_coverage"]["missing_critical_refs"],
                "mirror_transform_rejected_rc": rc_mirror,
                "height_keepout_regions_count": len(hk_data["height_keepout_regions"]),
                "height_keepout_lid_rib_captured": rib_keepout_hit,
            },
            out,
            exit_code=EXIT_PASS if ok else EXIT_VALIDATION_INCOMPLETE,
        )
        return EXIT_PASS if ok else EXIT_VALIDATION_INCOMPLETE


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Headless ECAD-MCAD 3D XCAF Collision, Exact Clearance, Swept-Access & Height-Keepout Gate (v6.2.0)."
    )
    parser.add_argument("--example-spec", action="store_true", help="Print a valid example MCAD spec and exit")
    parser.add_argument("--board-thickness-mm", type=float, help="Board thickness in mm (default 1.6)")
    parser.add_argument("--board-bounds-mm", help="Clip the export to KiCad xmin,ymin,xmax,ymax in mm")
    parser.add_argument("--board-step", type=Path, help="Path to PCB assembly STEP file")
    parser.add_argument("--enclosure-step", type=Path, help="Path to enclosure STEP file")
    parser.add_argument("--pcb", type=Path, default=None, help="Optional .kicad_pcb for 3D model coverage audit")
    parser.add_argument("--spec", type=Path, default=None, help="Optional mcad_spec.json (registration, tolerances, envelopes, expected_critical_refs)")
    parser.add_argument("--min-clearance-mm", type=float, default=None, help="Minimum required 3D clearance in mm (default: 0.5)")
    parser.add_argument("--export-height-keepouts", type=Path, default=None, help="Optional output JSON path for XY height-keepout polygons")
    parser.add_argument("--self-test", action="store_true", help="Run XCAF fit and enclosure-to-placement integration tests")
    parser.add_argument("--out", type=Path, help="Write the JSON report to this path as well as stdout")
    return parser.parse_args()


def _main_inner(args: argparse.Namespace) -> int:

    if args.example_spec:
        print(json.dumps({
            "_example_template": True,
            "board_thickness_mm": 1.6,
            "min_clearance_mm": 0.5,
            "board_bounds_mm": [0.0, 0.0, 65.0, 45.0],
        }))
        return EXIT_PASS
    if args.self_test:
        return run_self_test(args.out)
    if not args.enclosure_step or (not args.board_step and not args.export_height_keepouts):
        _emit_report({
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": "Supply --enclosure-step and either --board-step or --export-height-keepouts.",
        }, args.out, exit_code=EXIT_VALIDATION_INCOMPLETE)
        return EXIT_VALIDATION_INCOMPLETE
    bounds = None
    if args.board_bounds_mm is not None:
        bounds = _parse_board_bounds(args.board_bounds_mm, name="--board-bounds-mm")

    rc, res = audit_mcad_fit(
        args.board_step,
        args.enclosure_step,
        pcb_path=args.pcb,
        spec_path=args.spec,
        min_clearance_mm=args.min_clearance_mm,
        export_height_keepouts=args.export_height_keepouts,
        board_thickness_mm=args.board_thickness_mm,
        board_bounds_mm=bounds,
    )
    _emit_report(res, args.out, exit_code=rc)
    return rc


def main() -> int:
    args = _parse_args()
    try:
        return _main_inner(args)
    except Exception as exc:
        report = {"status": "ERROR", "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"}
        try:
            _emit_report(report, args.out)
        except OSError:
            print(json.dumps(report))
        return EXIT_VALIDATION_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

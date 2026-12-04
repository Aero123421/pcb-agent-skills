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
import posixpath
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


def _load_v7_defaults() -> dict[str, Any]:
    """Pinned 3-tier lookup for core/pcbkit/defaults.v7.json (co-located repo core before env override)."""
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    xdg_home = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    candidates = [
        Path(__file__).resolve().parents[3] / "core",
        xdg_home / "pcb-agent-skills" / "core",
        Path(os.environ["PCBX_CORE_DIR"]).expanduser() if os.environ.get("PCBX_CORE_DIR") else None,
    ]
    for core_dir in candidates:
        if core_dir is None:
            continue
        p = core_dir / "pcbkit" / "defaults.v7.json"
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
    return {
        "mcad": {
            "anchor_axial_tol_mm": 0.25,
            "anchor_lateral_tol_mm": 0.50,
            "min_clearance_mm": 0.50,
        }
    }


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
    from OCP.BRepBuilderAPI import BRepBuilderAPI_GTransform, BRepBuilderAPI_MakeSolid, BRepBuilderAPI_Sewing, BRepBuilderAPI_Transform
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.BRepGProp import BRepGProp
    from OCP.BRepLib import BRepLib
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakePrism
    from OCP.collections import Sequence_TDF_Label
    from OCP.gp import gp_Ax2, gp_Dir, gp_GTrsf, gp_Mat, gp_Pnt, gp_Trsf, gp_Vec, gp_XYZ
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


def _connector_upper_body_bbox(
    conn_bbox: tuple[float, float, float, float, float, float],
    top_z: float,
    bottom_z: float,
) -> tuple[float, float, float, float, float, float]:
    """Clip THT pin tails below/above the PCB planes so mating datum derives from the connector body, not solder pins."""
    x0, y0, z0, x1, y1, z1 = conn_bbox
    above = z1 - top_z
    below = bottom_z - z0
    if z0 < top_z and z1 > top_z + 0.2 and above >= below:
        return (x0, y0, top_z, x1, y1, z1)
    if z1 > bottom_z and z0 < bottom_z - 0.2 and below > above:
        return (x0, y0, z0, x1, y1, bottom_z)
    return conn_bbox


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


def _parse_models_in_block(block: str) -> list[dict[str, Any]]:
    """Extract all (model "<path>" ... (hide yes) (offset ...) (scale ...) (rotate ...)) entries from a footprint block."""
    models: list[dict[str, Any]] = []
    idx = 0
    n = len(block)
    num_p = r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
    while idx < n:
        pos = block.find("(model ", idx)
        if pos == -1:
            pos = block.find("(model\n", idx)
        if pos == -1:
            break
        depth = 0
        j = pos
        in_str = False
        while j < n:
            ch = block[j]
            if ch == '"' and (j == 0 or block[j - 1] != "\\"):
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
        mblk = block[pos:j]
        idx = j

        m_path = re.search(r'\(model\s+"([^"]+)"', mblk)
        if not m_path:
            m_path = re.search(r"\(model\s+([^\s()]+)", mblk)
        path_str = m_path.group(1).strip() if m_path else ""

        ox = oy = oz = 0.0
        m_off = re.search(rf"\(offset\s+\(xyz\s+{num_p}\s+{num_p}\s+{num_p}\)", mblk)
        if m_off:
            ox, oy, oz = float(m_off.group(1)), float(m_off.group(2)), float(m_off.group(3))

        sx = sy = sz = 1.0
        m_scl = re.search(rf"\(scale\s+\(xyz\s+{num_p}\s+{num_p}\s+{num_p}\)", mblk)
        if m_scl:
            sx, sy, sz = float(m_scl.group(1)), float(m_scl.group(2)), float(m_scl.group(3))

        rx = ry = rz = 0.0
        m_rot = re.search(rf"\(rotate\s+\(xyz\s+{num_p}\s+{num_p}\s+{num_p}\)", mblk)
        if m_rot:
            rx, ry, rz = float(m_rot.group(1)), float(m_rot.group(2)), float(m_rot.group(3))

        # KiCad 8/9/10 uses (hide yes); KiCad 7 also supports bare 'hide' token right after model path
        is_hidden = bool(re.search(r"\(hide\s+yes\)", mblk, re.IGNORECASE))
        if not is_hidden:
            hdr_before_sub = mblk.split("(", 2)[1] if mblk.count("(") >= 2 else mblk
            if re.search(r"\bhide\b", hdr_before_sub, re.IGNORECASE):
                is_hidden = True

        models.append({
            "path": path_str,
            "basename": Path(path_str.replace("\\", "/")).name.lower() if path_str else "",
            "offset_mm": (ox, oy, oz),
            "scale_xyz": (sx, sy, sz),
            "rotate_deg": (rx, ry, rz),
            "hide": is_hidden,
            "raw_block": mblk,
        })
    return models


def _extract_pcb_footprint_details(pcb_path: Path) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
    """Extract per-RefDes lib_id, placement (at x y rot), layer, and (model offset/rotate) from a .kicad_pcb."""
    if not pcb_path.is_file():
        return None, f"--pcb file not found: {pcb_path}"
    try:
        txt = pcb_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return None, f"Failed to read --pcb '{pcb_path}': {exc}"
    if "(kicad_pcb" not in txt:
        return None, f"--pcb file does not contain (kicad_pcb ...): {pcb_path}"

    details: dict[str, dict[str, Any]] = {}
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

        m_lib = re.match(r'\(footprint\s+"([^"]+)"', block)
        if not m_lib:
            m_lib = re.match(r"\(footprint\s+([^\s()]+)", block)
        lib_id = m_lib.group(1).strip() if m_lib else ""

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

        m_lyr = re.search(r'\(layer\s+"?([^"\s)]+)"?\)', block)
        layer = m_lyr.group(1).strip() if m_lyr else "F.Cu"

        fx = fy = frot = 0.0
        # Match top-level footprint (at x y [rot]) near header (before pads)
        pad_pos = block.find("(pad ")
        hdr = block[:pad_pos] if pad_pos != -1 else block
        m_at = re.search(
            r"\(at\s+([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s+"
            r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)(?:\s+([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?))?\)",
            hdr,
        )
        if m_at:
            fx, fy = float(m_at.group(1)), float(m_at.group(2))
            if m_at.group(3):
                frot = float(m_at.group(3))

        models = _parse_models_in_block(block)
        details[ref] = {
            "ref": ref,
            "lib_id": lib_id,
            "layer": layer,
            "at_mm": (fx, fy, frot),
            "models": models,
        }
    return details, None


_STANDARD_KICAD_FP_LIB_PREFIXES = (
    "Capacitor_",
    "Resistor_",
    "Connector_",
    "Package_",
    "Inductor_",
    "Diode_",
    "LED_",
    "Crystal",
    "MountingHole",
    "Button_Switch_",
    "Fuse",
    "TerminalBlock",
    "OptoDevice",
    "Relay_",
    "Transformer_",
    "Audio_Module",
    "Battery",
    "Buzzer_Beeper",
    "Converter_",
    "Display",
    "Filter",
    "Heatsink",
    "Jumper",
    "Module",
    "Oscillator",
    "Potentiometer_",
    "RF_",
    "Rotary_Encoder",
    "Sensor",
    "Socket",
    "Symbol",
    "TestPoint",
    "Valve",
    "Varistor",
)


def _is_standard_kicad_fp_lib(lib_name: str) -> bool:
    ln = (lib_name or "").strip()
    if not ln:
        return False
    return any(ln == p or ln.startswith(p) for p in _STANDARD_KICAD_FP_LIB_PREFIXES)


def _parse_sexpr_tree(text: str) -> list[Any]:
    """Parse KiCad S-expressions using pcbkit.sexpr when available, with pure-Python fallback."""
    core_dir = Path(__file__).resolve().parents[3] / "core"
    if core_dir.is_dir() and str(core_dir) not in sys.path:
        sys.path.insert(0, str(core_dir))
    try:
        from pcbkit import sexpr as _pk_sexpr  # type: ignore
        return [_pk_sexpr.parse(text)]
    except Exception:
        pass
    tokens: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch in "()":
            tokens.append(ch)
            i += 1
            continue
        if ch == '"':
            j = i + 1
            buf: list[str] = []
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    buf.append(text[j + 1])
                    j += 2
                elif text[j] == '"':
                    j += 1
                    break
                else:
                    buf.append(text[j])
                    j += 1
            tokens.append("".join(buf))
            i = j
            continue
        j = i
        while j < n and not text[j].isspace() and text[j] not in "()":
            j += 1
        tokens.append(text[i:j])
        i = j

    stack: list[list[Any]] = [[]]
    for tok in tokens:
        if tok == "(":
            lst: list[Any] = []
            stack[-1].append(lst)
            stack.append(lst)
        elif tok == ")":
            if len(stack) > 1:
                stack.pop()
        else:
            stack[-1].append(tok)
    return stack[0]


def _parse_fp_lib_table(table_path: Path, project_dir: Path) -> dict[str, Path]:
    mapping: dict[str, Path] = {}
    if not table_path.is_file():
        return mapping
    txt = table_path.read_text(encoding="utf-8", errors="replace")
    env_vars = {
        "KIPRJMOD": str(project_dir),
        "KICAD10_FOOTPRINT_DIR": os.environ.get("KICAD10_FOOTPRINT_DIR", "/usr/share/kicad/footprints"),
        "KICAD9_FOOTPRINT_DIR": os.environ.get("KICAD9_FOOTPRINT_DIR", "/usr/share/kicad/footprints"),
        "KICAD8_FOOTPRINT_DIR": os.environ.get("KICAD8_FOOTPRINT_DIR", "/usr/share/kicad/footprints"),
        "KICAD_FOOTPRINT_DIR": os.environ.get("KICAD_FOOTPRINT_DIR", "/usr/share/kicad/footprints"),
        "KICAD10_3DMODEL_DIR": os.environ.get("KICAD10_3DMODEL_DIR", "/usr/share/kicad/3dmodels"),
        "KICAD9_3DMODEL_DIR": os.environ.get("KICAD9_3DMODEL_DIR", "/usr/share/kicad/3dmodels"),
    }

    def _expand_uri(uri: str) -> str:
        def _repl(m: re.Match[str]) -> str:
            key = m.group(1)
            if key in env_vars:
                return env_vars[key]
            return os.environ.get(key, m.group(0))
        return re.sub(r"\$\{([^}]+)\}", _repl, uri)

    def _walk(node: Any) -> None:
        if not isinstance(node, list) or not node:
            return
        if node[0] == "lib":
            name = ""
            uri = ""
            for child in node[1:]:
                if isinstance(child, list) and len(child) >= 2:
                    if child[0] == "name":
                        name = str(child[1]).strip()
                    elif child[0] == "uri":
                        uri = str(child[1]).strip()
            if name and uri:
                mapping[name] = Path(_expand_uri(uri))
            return
        for child in node:
            if isinstance(child, list):
                _walk(child)

    for root_expr in _parse_sexpr_tree(txt):
        _walk(root_expr)
    return mapping


def _is_subpath(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except Exception:
        return False


def _find_library_kicad_mod(
    lib_id: str,
    pcb_path: Path,
    lib_fp_dirs: list[Path] | None = None,
    fp_table_cache: dict[str, Path] | None = None,
) -> Path | None:
    if not lib_id:
        return None
    if ":" in lib_id:
        lib_name, fp_name = lib_id.split(":", 1)
    else:
        lib_name, fp_name = "", lib_id
    mod_file = f"{fp_name}.kicad_mod"

    def _probe_base(base: Path) -> Path | None:
        if not base.exists():
            return None
        cands = [base / mod_file]
        if lib_name:
            cands.insert(0, base / f"{lib_name}.pretty" / mod_file)
            cands.insert(1, base / lib_name / mod_file)
        for c in cands:
            if c.is_file():
                return c
        return None

    # 1. Explicit pinned --lib-fp-dir directories FIRST
    for d in (lib_fp_dirs or []):
        if d is not None:
            hit = _probe_base(d)
            if hit is not None:
                return hit

    # 2. Official system KiCad footprint directories SECOND (NEVER shadowed by project-local .pretty!)
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    xdg_home = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    sys_dirs: list[Path] = []
    for env_key in ("KICAD10_FOOTPRINT_DIR", "KICAD9_FOOTPRINT_DIR", "KICAD8_FOOTPRINT_DIR", "KICAD_FOOTPRINT_DIR"):
        if os.environ.get(env_key):
            sys_dirs.append(Path(os.environ[env_key]).expanduser())
    sys_dirs.extend([
        xdg_home / "pcb-agent-skills" / "kicad-share" / "footprints",
        Path("/usr/share/kicad/footprints"),
        Path("/usr/local/share/kicad/footprints"),
    ])
    for base in sys_dirs:
        hit = _probe_base(base)
        if hit is not None:
            return hit

    # 3. Non-project-local fp-lib-table entries
    proj_dir = pcb_path.parent
    is_std_lib = _is_standard_kicad_fp_lib(lib_name)
    if fp_table_cache and lib_name and lib_name in fp_table_cache:
        tdir = fp_table_cache[lib_name]
        if not _is_subpath(tdir, proj_dir):
            cand = tdir / mod_file
            if cand.is_file():
                return cand

    # 4. Project-local libraries ONLY for custom (non-standard) library names
    if not is_std_lib:
        if fp_table_cache and lib_name and lib_name in fp_table_cache:
            cand = fp_table_cache[lib_name] / mod_file
            if cand.is_file():
                return cand
        hit = _probe_base(proj_dir)
        if hit is not None:
            return hit
    return None


def _shift_occurrence(occ: dict[str, Any], dx: float, dy: float, dz: float) -> dict[str, Any]:
    """Return a translated copy of an OCCT occurrence for counterfactual clearance re-checking."""
    tr = gp_Trsf()
    tr.SetTranslation(gp_Vec(float(dx), float(dy), float(dz)))
    moved_shp = BRepBuilderAPI_Transform(occ["shape"], tr, True).Shape()
    bb = _shape_bbox(moved_shp)
    return {
        **occ,
        "shape": moved_shp,
        "solids": _extract_solids(moved_shp),
        "bbox": bb if bb is not None else occ["bbox"],
    }


def _rot_mat_xyz_deg(rx_deg: float, ry_deg: float, rz_deg: float) -> np.ndarray:
    rx, ry, rz = math.radians(rx_deg), math.radians(ry_deg), math.radians(rz_deg)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    mx = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx], [0.0, sx, cx]], dtype=float)
    my = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]], dtype=float)
    mz = np.array([[cz, -sz, 0.0], [sz, cz, 0.0], [0.0, 0.0, 1.0]], dtype=float)
    # KiCad step_pcb_model.cpp applies model rotations in extrinsic X -> Y -> Z order: Rz @ Ry @ Rx
    return mz @ my @ mx


def _fp_frame_matrix(frot_deg: float, is_bot: bool) -> np.ndarray:
    """Exact KiCad footprint-to-STEP rotation matrix: Rz(theta) on F.Cu, Rz(theta) @ Rx(pi) on B.Cu."""
    rad = math.radians(frot_deg)
    c, s = math.cos(rad), math.sin(rad)
    rz = np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]], dtype=float)
    if not is_bot:
        return rz
    rx_pi = np.array([[1.0, 0.0, 0.0], [0.0, -1.0, 0.0], [0.0, 0.0, -1.0]], dtype=float)
    return rz @ rx_pi


def _transform_occurrence_counterfactual(
    occ: dict[str, Any],
    fpd: dict[str, Any],
    pm: dict[str, Any],
    lm: dict[str, Any],
    *,
    top_z: float,
    bottom_z: float,
) -> dict[str, Any]:
    """Revert PCB (offset, rotate, scale) back to unmodified library (offset, rotate, scale) analytically via OCCT."""
    fx, fy, frot = fpd["at_mm"]
    is_bot = fpd["layer"].lower().startswith("b.")
    m_fp = _fp_frame_matrix(frot, is_bot)

    pox, poy, poz = pm["offset_mm"]
    lox, loy, loz = lm["offset_mm"]
    prx, pry, prz = pm["rotate_deg"]
    lrx, lry, lrz = lm["rotate_deg"]
    psx, psy, psz = pm.get("scale_xyz", (1.0, 1.0, 1.0))
    lsx, lsy, lsz = lm.get("scale_xyz", (1.0, 1.0, 1.0))

    rot_changed = any(abs(((a - b + 180.0) % 360.0) - 180.0) > 1e-3 for a, b in zip((prx, pry, prz), (lrx, lry, lrz)))
    scl_changed = any(abs(a - b) > 1e-3 for a, b in zip((psx, psy, psz), (lsx, lsy, lsz)))

    d_off = np.array([pox - lox, poy - loy, poz - loz], dtype=float)
    w_d_off = m_fp @ d_off  # exact bottom-side sign: wdx = dx*c + dy*s, wdy = dx*s - dy*c, wdz = -dz!

    if not rot_changed and not scl_changed:
        return _shift_occurrence(occ, -float(w_d_off[0]), -float(w_d_off[1]), -float(w_d_off[2]))

    # General affine restoration about footprint PCB-face anchor p_anchor:
    # M_pcb = m_fp @ R(p) @ diag(ps), M_lib = m_fp @ R(l) @ diag(ls)
    # x_cur = p_anchor + w_off_pcb + M_pcb @ u  =>  x_cf = p_anchor + w_off_lib + M_lib @ inv(M_pcb) @ (x_cur - p_anchor - w_off_pcb)
    eps_s = 1e-6
    sp = np.diag([psx if abs(psx) > eps_s else eps_s, psy if abs(psy) > eps_s else eps_s, psz if abs(psz) > eps_s else eps_s])
    sl = np.diag([lsx, lsy, lsz])
    m_pcb = m_fp @ _rot_mat_xyz_deg(-prx, -pry, -prz) @ sp
    m_lib = m_fp @ _rot_mat_xyz_deg(-lrx, -lry, -lrz) @ sl
    a_mat = m_lib @ np.linalg.inv(m_pcb)

    w_off_pcb = m_fp @ np.array([pox, poy, poz], dtype=float)
    w_off_lib = m_fp @ np.array([lox, loy, loz], dtype=float)

    bb = occ["bbox"]
    z_face = float(bottom_z if is_bot else top_z)
    p_kicad = np.array([float(fx), -float(fy), z_face], dtype=float)
    bb_center = np.array([0.5 * (bb[0] + bb[3]), 0.5 * (bb[1] + bb[4]), z_face], dtype=float)
    bb_diag = math.sqrt((bb[3] - bb[0]) ** 2 + (bb[4] - bb[1]) ** 2 + (bb[5] - bb[2]) ** 2)
    # Use exact KiCad footprint origin (fx, -fy, z_face) when it aligns with STEP coordinates; fallback to bbox XY center on synthetic STEPs
    if float(np.linalg.norm(p_kicad[:2] - bb_center[:2])) <= max(bb_diag, 10.0) + 10.0:
        p_anchor = p_kicad
    else:
        p_anchor = bb_center

    t_vec = p_anchor + w_off_lib - a_mat @ (p_anchor + w_off_pcb)
    gtrsf = gp_GTrsf()
    gtrsf.SetVectorialPart(
        gp_Mat(
            float(a_mat[0, 0]), float(a_mat[0, 1]), float(a_mat[0, 2]),
            float(a_mat[1, 0]), float(a_mat[1, 1]), float(a_mat[1, 2]),
            float(a_mat[2, 0]), float(a_mat[2, 1]), float(a_mat[2, 2]),
        )
    )
    gtrsf.SetTranslationPart(gp_XYZ(float(t_vec[0]), float(t_vec[1]), float(t_vec[2])))
    moved_shp = BRepBuilderAPI_GTransform(occ["shape"], gtrsf, True).Shape()
    new_bb = _shape_bbox(moved_shp)
    return {
        **occ,
        "shape": moved_shp,
        "solids": _extract_solids(moved_shp),
        "bbox": new_bb if new_bb is not None else occ["bbox"],
    }


def _resolve_kicad_cli_for_mcad() -> str | None:
    env_cli = os.environ.get("PCB_KICAD_CLI", "").strip()
    if env_cli:
        if Path(env_cli).is_file() and os.access(env_cli, os.X_OK):
            return env_cli
        found = shutil.which(env_cli)
        if found:
            return found
    for cand in ("kicad10-cli", "kicad-cli"):
        found = shutil.which(cand)
        if found:
            return found
    return None


def _reexport_counterfactual_board_occs(
    pcb_path: Path,
    restored_models_by_ref: dict[str, list[str]],
) -> dict[str, list[dict[str, Any]]] | None:
    """Best-effort exact KiCad STEP re-export with library (model ...) blocks restored for tampered refs."""
    if not restored_models_by_ref:
        return None
    kicad_cli = _resolve_kicad_cli_for_mcad()
    if not kicad_cli:
        return None
    try:
        orig_txt = pcb_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None

    # Replace (model ...) blocks inside tampered footprints only
    out_parts: list[str] = []
    idx = 0
    n = len(orig_txt)
    replaced_any = False
    while idx < n:
        pos = orig_txt.find("(footprint ", idx)
        if pos == -1:
            pos = orig_txt.find("(footprint\n", idx)
        if pos == -1:
            out_parts.append(orig_txt[idx:])
            break
        out_parts.append(orig_txt[idx:pos])
        depth = 0
        j = pos
        in_str = False
        while j < n:
            ch = orig_txt[j]
            if ch == '"' and (j == 0 or orig_txt[j - 1] != "\\"):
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
        block = orig_txt[pos:j]
        idx = j

        m_prop = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', block)
        if not m_prop:
            m_prop = re.search(r'\(fp_text\s+reference\s+"([^"]+)"', block)
        ref = m_prop.group(1).strip() if m_prop else ""
        if ref in restored_models_by_ref:
            # Strip existing (model ...) blocks and inject reference library (model ...) blocks before closing ')'
            new_blk_parts: list[str] = []
            bi = 0
            bn = len(block)
            while bi < bn:
                mpos = block.find("(model ", bi)
                if mpos == -1:
                    mpos = block.find("(model\n", bi)
                if mpos == -1:
                    new_blk_parts.append(block[bi:])
                    break
                new_blk_parts.append(block[bi:mpos])
                md = 0
                mj = mpos
                m_str = False
                while mj < bn:
                    mc = block[mj]
                    if mc == '"' and (mj == 0 or block[mj - 1] != "\\"):
                        m_str = not m_str
                    elif not m_str:
                        if mc == "(":
                            md += 1
                        elif mc == ")":
                            md -= 1
                            if md == 0:
                                mj += 1
                                break
                    mj += 1
                bi = mj
            stripped_blk = "".join(new_blk_parts).rstrip()
            if stripped_blk.endswith(")"):
                injected = "\n    ".join(restored_models_by_ref[ref])
                block = stripped_blk[:-1] + f"\n    {injected}\n  )"
                replaced_any = True
        out_parts.append(block)

    if not replaced_any:
        return None

    try:
        with tempfile.TemporaryDirectory(prefix="mcad_cf_reexport_") as td:
            tdir = Path(td)
            tmp_pcb = tdir / pcb_path.name
            tmp_step = tdir / "cf_board.step"
            tmp_pcb.write_text("".join(out_parts), encoding="utf-8")
            proc = subprocess.run(
                [kicad_cli, "pcb", "export", "step", "--subst-models", "-o", str(tmp_step), str(tmp_pcb)],
                capture_output=True,
                text=True,
                check=False,
                timeout=90,
            )
            if proc.returncode != 0 or not tmp_step.is_file() or tmp_step.stat().st_size == 0:
                return None
            cf_occs, _, cf_err = read_step_xcaf(tmp_step, extra_trsf=None)
            if cf_err or not cf_occs:
                return None
            by_ref: dict[str, list[dict[str, Any]]] = {}
            for o in cf_occs:
                by_ref.setdefault(o["ref_des"], []).append(o)
            return by_ref
    except Exception:
        return None


_KICAD_3D_ENV_VARS = (
    "KICAD10_3DMODEL_DIR",
    "KICAD9_3DMODEL_DIR",
    "KICAD8_3DMODEL_DIR",
    "KICAD7_3DMODEL_DIR",
    "KICAD6_3DMODEL_DIR",
    "KICAD_3DMODEL_DIR",
    "KISYS3DMOD",
)


def _known_kicad_3dmodel_roots() -> list[Path]:
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    xdg_home = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    roots: list[Path] = []
    for key in _KICAD_3D_ENV_VARS:
        val = os.environ.get(key, "").strip()
        if val:
            roots.append(Path(val).expanduser())
    roots.extend([
        xdg_home / "pcb-agent-skills" / "kicad-share" / "3dmodels",
        Path("/usr/share/kicad/3dmodels"),
        Path("/usr/share/kicad10/3dmodels"),
        Path("/usr/local/share/kicad/3dmodels"),
        Path.home() / ".local" / "share" / "kicad" / "3dmodels",
    ])
    return roots


def _normalize_model_identity(
    path_str: str,
    *,
    pcb_dir: Path | None = None,
    lib_mod_path: Path | None = None,
    sys_3d_roots: list[Path] | None = None,
) -> tuple[str, Path | None]:
    """Resolve a KiCad 3D model path into a canonical relative identity (NEVER bare basename)
    and optional resolved existing file path for SHA-256 digest verification.
    """
    raw = (path_str or "").strip().replace("\\", "/")
    if not raw:
        return "", None

    roots = sys_3d_roots if sys_3d_roots is not None else _known_kicad_3dmodel_roots()
    resolved_file: Path | None = None

    m_var = re.match(r"^\$\{([^}]+)\}/?(.*)$", raw)
    if m_var:
        var_name = m_var.group(1).strip()
        rel_tail = posixpath.normpath(m_var.group(2).lstrip("/"))
        if rel_tail == ".":
            rel_tail = ""
        if var_name in _KICAD_3D_ENV_VARS:
            canon = f"<KICAD_3DMODEL_DIR>/{rel_tail}" if rel_tail else "<KICAD_3DMODEL_DIR>"
            for r in roots:
                cand = r / rel_tail if rel_tail else r
                if cand.is_file():
                    resolved_file = cand.resolve()
                    break
            return canon, resolved_file
        if var_name == "KIPRJMOD":
            canon = f"<KIPRJMOD>/{rel_tail}" if rel_tail else "<KIPRJMOD>"
            if pcb_dir is not None and rel_tail:
                cand = pcb_dir / rel_tail
                if cand.is_file():
                    resolved_file = cand.resolve()
            return canon, resolved_file
        env_val = os.environ.get(var_name, "").strip()
        if env_val and rel_tail:
            cand = Path(env_val).expanduser() / rel_tail
            if cand.is_file():
                resolved_file = cand.resolve()
        canon = f"${{{var_name}}}/{rel_tail}" if rel_tail else f"${{{var_name}}}"
        return canon, resolved_file

    # Plain absolute or relative path
    if raw.startswith("/") or re.match(r"^[A-Za-z]:/", raw):
        p_abs = Path(raw)
        if p_abs.is_file():
            resolved_file = p_abs.resolve()
        p_norm_str = posixpath.normpath(raw)
        for r in roots:
            try:
                r_norm = str(r.resolve()).replace("\\", "/") if r.exists() else posixpath.normpath(str(r).replace("\\", "/"))
            except Exception:
                r_norm = posixpath.normpath(str(r).replace("\\", "/"))
            if r_norm and (p_norm_str == r_norm or p_norm_str.startswith(r_norm.rstrip("/") + "/")):
                rel_tail = p_norm_str[len(r_norm.rstrip("/")):].lstrip("/")
                return f"<KICAD_3DMODEL_DIR>/{posixpath.normpath(rel_tail)}", resolved_file
        return p_norm_str, resolved_file

    rel_norm = posixpath.normpath(raw)
    search_bases: list[Path] = []
    if lib_mod_path is not None:
        search_bases.append(lib_mod_path.parent)
    if pcb_dir is not None:
        search_bases.append(pcb_dir)
    search_bases.extend(roots)
    for base in search_bases:
        cand = base / rel_norm
        if cand.is_file():
            resolved_file = cand.resolve()
            break
    return rel_norm, resolved_file


def _audit_model_offset_tamper(
    pcb_path: Path,
    board_occs: list[dict[str, Any]],
    enc_occs: list[dict[str, Any]],
    *,
    ref_clr_overrides: dict[str, float],
    eff_min_clr: float,
    total_tol: float,
    allowed_contact_refs: set[str],
    existing_violation_refs: set[str],
    lib_fp_dirs: list[Path] | None = None,
    built_envelopes: list[dict[str, Any]] | None = None,
    top_z: float = 1.6,
    bottom_z: float = 0.0,
    incomplete_reasons: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Compare ALL PCB footprint (model ...) attributes (resolved identity/digest, offset, rotate, scale, hide)
    against the complete set of library .kicad_mod models and run counterfactual checks against BOTH
    enclosure solids AND access envelopes.
    """
    fp_details, err = _extract_pcb_footprint_details(pcb_path)
    if err or not fp_details:
        return [], [], []

    fp_table = _parse_fp_lib_table(pcb_path.parent / "fp-lib-table", pcb_path.parent)
    sys_3d_roots = _known_kicad_3dmodel_roots()
    digest_cache: dict[Path, str] = {}

    def _file_digest(p: Path | None) -> str | None:
        if p is None or not p.is_file():
            return None
        if p not in digest_cache:
            try:
                digest_cache[p] = hashlib.sha256(p.read_bytes()).hexdigest()
            except Exception:
                return None
        return digest_cache[p]

    occ_by_ref: dict[str, list[dict[str, Any]]] = {}
    for occ in board_occs:
        occ_by_ref.setdefault(occ["ref_des"], []).append(occ)

    offset_warnings: list[dict[str, Any]] = []
    tamper_findings: list[dict[str, Any]] = []
    audit_records: list[dict[str, Any]] = []

    # First pass: detect all modified/removed refs & collect library blocks for optional batch kicad-cli re-export
    tampered_items: list[dict[str, Any]] = []
    restored_models_by_ref: dict[str, list[str]] = {}
    needs_reexport = False

    for ref, fpd in sorted(fp_details.items()):
        mod_path = _find_library_kicad_mod(fpd["lib_id"], pcb_path, lib_fp_dirs=lib_fp_dirs, fp_table_cache=fp_table)
        if mod_path is None:
            continue
        try:
            lib_models = _parse_models_in_block(mod_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if not lib_models:
            continue

        # Annotate normalized relative identity, file existence, & optional file SHA-256 digest on every library and PCB model
        lib_infos: list[tuple[dict[str, Any], str, str | None, Path | None]] = []
        for lm_item in lib_models:
            l_id, l_file = _normalize_model_identity(
                lm_item["path"], pcb_dir=pcb_path.parent, lib_mod_path=mod_path, sys_3d_roots=sys_3d_roots
            )
            lib_infos.append((lm_item, l_id, _file_digest(l_file), l_file))

        lib_vis_count = sum(1 for lm_it in lib_models if not lm_it.get("hide", False))
        pcb_vis_count = sum(1 for pm_it in fpd["models"] if not pm_it.get("hide", False))

        if not fpd["models"]:
            # All library 3D models were stripped from the PCB footprint!
            for lm_item, l_id, _, l_file in lib_infos:
                if lm_item.get("hide", False):
                    continue
                tampered_items.append({
                    "ref": ref,
                    "fpd": fpd,
                    "mod_path": mod_path,
                    "pm": {
                        "path": "",
                        "basename": "",
                        "norm_id": "",
                        "offset_mm": (0.0, 0.0, 0.0),
                        "scale_xyz": (1.0, 1.0, 1.0),
                        "rotate_deg": (0.0, 0.0, 0.0),
                        "hide": True,
                    },
                    "lm": {**lm_item, "norm_id": l_id},
                    "model_removed": True,
                    "lib_visible_model_count": lib_vis_count,
                    "pcb_visible_model_count": pcb_vis_count,
                    "lib_model_exists": bool(l_file is not None and l_file.is_file()),
                    "pcb_model_exists": False,
                    "lib_model_is_stock_kicad": bool(l_id.startswith("<KICAD_3DMODEL_DIR>/")),
                    "path_changed": True,
                    "hide_changed": True,
                    "offset_delta": (0.0, 0.0, 0.0),
                    "offset_norm": 0.0,
                    "rotate_delta": (0.0, 0.0, 0.0),
                    "scale_delta": (0.0, 0.0, 0.0),
                })
            if any(not lm_item.get("hide", False) for lm_item in lib_models):
                restored_models_by_ref[ref] = [lm["raw_block"] for lm in lib_models if lm.get("raw_block")]
                needs_reexport = True
            continue

        pcb_infos: list[tuple[dict[str, Any], str, str | None, Path | None]] = []
        for pm_item in fpd["models"]:
            p_id, p_file = _normalize_model_identity(
                pm_item["path"], pcb_dir=pcb_path.parent, lib_mod_path=None, sys_3d_roots=sys_3d_roots
            )
            pcb_infos.append((pm_item, p_id, _file_digest(p_file), p_file))

        # 1-to-1 matching against complete library model set by resolved normalized identity (never bare basename!)
        unmatched_lib_idx: list[int] = list(range(len(lib_infos)))
        matched_pairs: list[tuple[tuple[dict[str, Any], str, str | None, Path | None], tuple[dict[str, Any], str, str | None, Path | None]]] = []
        unmatched_pcb_infos: list[tuple[dict[str, Any], str, str | None, Path | None]] = []

        # Pass A: exact resolved identity matches (preferring matching digest & closest transform)
        for p_info in pcb_infos:
            pm_item, p_id, p_dig, _ = p_info
            best_l_pos: int | None = None
            best_key: tuple[int, float] | None = None
            for pos, l_idx in enumerate(unmatched_lib_idx):
                lm_item, l_id, l_dig, _ = lib_infos[l_idx]
                if not (p_id and p_id == l_id):
                    continue
                dig_mismatch = 1 if (p_dig and l_dig and p_dig != l_dig) else 0
                pox, poy, poz = pm_item["offset_mm"]
                lox, loy, loz = lm_item["offset_mm"]
                d_off = math.sqrt((pox - lox) ** 2 + (poy - loy) ** 2 + (poz - loz) ** 2)
                cand_k = (dig_mismatch, d_off)
                if best_key is None or cand_k < best_key:
                    best_key = cand_k
                    best_l_pos = pos
            if best_l_pos is not None:
                l_idx = unmatched_lib_idx.pop(best_l_pos)
                matched_pairs.append((p_info, lib_infos[l_idx]))
            else:
                unmatched_pcb_infos.append(p_info)

        # Pass B: pair remaining unmatched PCB models with remaining unmatched library models (path swap!)
        for p_info in unmatched_pcb_infos:
            if unmatched_lib_idx:
                l_idx = unmatched_lib_idx.pop(0)
                matched_pairs.append((p_info, lib_infos[l_idx]))

        for (pm, p_id, p_dig, p_file), (lm, l_id, l_dig, l_file) in matched_pairs:
            pox, poy, poz = pm["offset_mm"]
            lox, loy, loz = lm["offset_mm"]
            dx, dy, dz = pox - lox, poy - loy, poz - loz
            delta_norm = math.sqrt(dx * dx + dy * dy + dz * dz)

            prx, pry, prz = pm["rotate_deg"]
            lrx, lry, lrz = lm["rotate_deg"]
            drx = ((prx - lrx + 180.0) % 360.0) - 180.0
            dry = ((pry - lry + 180.0) % 360.0) - 180.0
            drz = ((prz - lrz + 180.0) % 360.0) - 180.0
            rot_diff = max(abs(drx), abs(dry), abs(drz))

            psx, psy, psz = pm.get("scale_xyz", (1.0, 1.0, 1.0))
            lsx, lsy, lsz = lm.get("scale_xyz", (1.0, 1.0, 1.0))
            dsx, dsy, dsz = psx - lsx, psy - lsy, psz - lsz
            scl_diff = max(abs(dsx), abs(dsy), abs(dsz))

            id_changed = bool(l_id) and (p_id != l_id)
            digest_changed = bool(p_dig and l_dig and p_dig != l_dig)
            path_changed = id_changed or digest_changed
            hide_changed = bool(pm.get("hide", False)) != bool(lm.get("hide", False))

            if delta_norm <= 1e-3 and rot_diff <= 1e-3 and scl_diff <= 1e-3 and not path_changed and not hide_changed:
                continue

            tampered_items.append({
                "ref": ref,
                "fpd": fpd,
                "mod_path": mod_path,
                "pm": {**pm, "norm_id": p_id, "sha256": p_dig},
                "lm": {**lm, "norm_id": l_id, "sha256": l_dig},
                "model_removed": False,
                "lib_visible_model_count": lib_vis_count,
                "pcb_visible_model_count": pcb_vis_count,
                "lib_model_exists": bool(l_file is not None and l_file.is_file()),
                "pcb_model_exists": bool(p_file is not None and p_file.is_file()),
                "lib_model_is_stock_kicad": bool(l_id.startswith("<KICAD_3DMODEL_DIR>/")),
                "path_changed": path_changed,
                "hide_changed": hide_changed,
                "offset_delta": (dx, dy, dz),
                "offset_norm": delta_norm,
                "rotate_delta": (drx, dry, drz),
                "scale_delta": (dsx, dsy, dsz),
            })
            if path_changed or hide_changed or rot_diff > 1e-3 or scl_diff > 1e-3:
                restored_models_by_ref[ref] = [m["raw_block"] for m in lib_models if m.get("raw_block")]
                needs_reexport = True

        # Pass C: any remaining unmatched visible library model was dropped/removed from the PCB footprint!
        for l_idx in unmatched_lib_idx:
            lm_item, l_id, l_dig, l_file = lib_infos[l_idx]
            if lm_item.get("hide", False):
                continue
            tampered_items.append({
                "ref": ref,
                "fpd": fpd,
                "mod_path": mod_path,
                "pm": {
                    "path": "",
                    "basename": "",
                    "norm_id": "",
                    "offset_mm": (0.0, 0.0, 0.0),
                    "scale_xyz": (1.0, 1.0, 1.0),
                    "rotate_deg": (0.0, 0.0, 0.0),
                    "hide": True,
                },
                "lm": {**lm_item, "norm_id": l_id, "sha256": l_dig},
                "model_removed": True,
                "lib_visible_model_count": lib_vis_count,
                "pcb_visible_model_count": pcb_vis_count,
                "lib_model_exists": bool(l_file is not None and l_file.is_file()),
                "pcb_model_exists": False,
                "lib_model_is_stock_kicad": bool(l_id.startswith("<KICAD_3DMODEL_DIR>/")),
                "path_changed": True,
                "hide_changed": True,
                "offset_delta": (0.0, 0.0, 0.0),
                "offset_norm": 0.0,
                "rotate_delta": (0.0, 0.0, 0.0),
                "scale_delta": (0.0, 0.0, 0.0),
            })
            restored_models_by_ref[ref] = [m["raw_block"] for m in lib_models if m.get("raw_block")]
            needs_reexport = True

    reexported_by_ref: dict[str, list[dict[str, Any]]] | None = None
    if needs_reexport and restored_models_by_ref:
        reexported_by_ref = _reexport_counterfactual_board_occs(pcb_path, restored_models_by_ref)

    for item in tampered_items:
        ref = item["ref"]
        fpd = item["fpd"]
        mod_path = item["mod_path"]
        pm = item["pm"]
        lm = item["lm"]
        dx, dy, dz = item["offset_delta"]
        delta_norm = item["offset_norm"]
        drx, dry, drz = item["rotate_delta"]
        dsx, dsy, dsz = item["scale_delta"]
        pox, poy, poz = pm["offset_mm"]
        lox, loy, loz = lm["offset_mm"]

        diff_tags: list[str] = []
        if delta_norm > 1e-3:
            diff_tags.append(f"offset_delta={[round(dx,3), round(dy,3), round(dz,3)]}mm")
        if max(abs(drx), abs(dry), abs(drz)) > 1e-3:
            diff_tags.append(f"rotate_delta={[round(drx,3), round(dry,3), round(drz,3)]}deg")
        if max(abs(dsx), abs(dsy), abs(dsz)) > 1e-3:
            diff_tags.append(f"scale_delta={[round(dsx,4), round(dsy,4), round(dsz,4)]}")
        if item["path_changed"]:
            p_lbl = pm.get("norm_id") or pm.get("path") or pm.get("basename", "")
            l_lbl = lm.get("norm_id") or lm.get("path") or lm.get("basename", "")
            diff_tags.append(f"path='{p_lbl}'!='{l_lbl}'")
        if item["hide_changed"]:
            diff_tags.append(f"hide={pm.get('hide', False)}!={lm.get('hide', False)}")
        if item["model_removed"]:
            diff_tags.append("model_removed=True")

        warn_entry = {
            "code": "MCAD_MODEL_OFFSET_MODIFIED",
            "ref_des": ref,
            "lib_id": fpd["lib_id"],
            "library_mod": str(mod_path),
            "pcb_model_identity": pm.get("norm_id", pm.get("path", "")),
            "lib_model_identity": lm.get("norm_id", lm.get("path", "")),
            "pcb_offset_mm": [round(pox, 4), round(poy, 4), round(poz, 4)],
            "lib_offset_mm": [round(lox, 4), round(loy, 4), round(loz, 4)],
            "delta_offset_mm": [round(dx, 4), round(dy, 4), round(dz, 4)],
            "delta_norm_mm": round(delta_norm, 4),
            "pcb_rotate_deg": [round(v, 4) for v in pm["rotate_deg"]],
            "lib_rotate_deg": [round(v, 4) for v in lm["rotate_deg"]],
            "delta_rotate_deg": [round(drx, 4), round(dry, 4), round(drz, 4)],
            "pcb_scale": [round(v, 4) for v in pm.get("scale_xyz", (1.0, 1.0, 1.0))],
            "lib_scale": [round(v, 4) for v in lm.get("scale_xyz", (1.0, 1.0, 1.0))],
            "path_changed": item["path_changed"],
            "hide_changed": item["hide_changed"],
            "model_removed": item["model_removed"],
            "detail": (
                f"Footprint '{ref}' ({fpd['lib_id']}) 3D model differs from reference library '{mod_path.name}' "
                f"({', '.join(diff_tags)})."
            ),
        }
        offset_warnings.append(warn_entry)

        if ref in allowed_contact_refs:
            audit_records.append({**warn_entry, "counterfactual_checked": False})
            continue

        def _count_occ_solids(occs_list: list[dict[str, Any]]) -> int:
            total_s = 0
            for o in occs_list:
                sols = o.get("solids")
                if isinstance(sols, list) and sols:
                    total_s += len(sols)
                else:
                    total_s += 1
            return total_s

        # Prefer exact re-exported OCCT solids from kicad-cli when available for this ref.
        # For path, visibility, or multi-model removal changes, NEVER fall back to transforming
        # tampered/surviving STEP geometry — require restored original library geometry!
        cf_occs: list[dict[str, Any]] = []
        cf_method = "analytic"
        cf_error_msg: str | None = None
        requires_original_geom = bool(item["hide_changed"] or item["model_removed"] or item["path_changed"])
        restored_missing_model = bool(
            item["model_removed"]
            or (item["hide_changed"] and bool(pm.get("hide", False)) and not bool(lm.get("hide", False)))
        )
        if reexported_by_ref and reexported_by_ref.get(ref):
            cf_occs = reexported_by_ref[ref]
            cf_method = "kicad_cli_reexport"
            if restored_missing_model:
                exp_vis = max(1, int(item.get("lib_visible_model_count") or 1))
                pcb_vis = max(0, int(item.get("pcb_visible_model_count") or 0))
                missing_cnt = max(1, exp_vis - pcb_vis)
                orig_solids = _count_occ_solids(occ_by_ref.get(ref, []))
                cf_solids = _count_occ_solids(cf_occs)
                req_solids = max(exp_vis, orig_solids + missing_cnt)
                if cf_solids < req_solids:
                    cf_error_msg = (
                        f"Counterfactual STEP re-export for '{ref}' yielded {cf_solids} solid(s) "
                        f"({len(cf_occs)} occurrence(s)), expected >= {req_solids} restored solid(s) "
                        f"(library declares {exp_vis} visible model(s), tampered board had {orig_solids} solid(s))."
                    )
        elif not requires_original_geom:
            ref_occs = occ_by_ref.get(ref, [])
            if ref_occs:
                try:
                    for occ in ref_occs:
                        cf_occs.append(
                            _transform_occurrence_counterfactual(
                                occ, fpd, pm, lm, top_z=top_z, bottom_z=bottom_z
                            )
                        )
                except Exception as exc:
                    cf_error_msg = f"Analytic counterfactual transform failed for '{ref}': {exc}"

        req_clr = ref_clr_overrides.get(ref, eff_min_clr)
        cf_failed = False
        cf_failure_detail: dict[str, Any] | None = None

        if cf_error_msg is not None:
            if incomplete_reasons is not None:
                incomplete_reasons.append({
                    "code": "MCAD_COUNTERFACTUAL_ERROR",
                    "ref_des": ref,
                    "detail": cf_error_msg,
                })
            audit_records.append({
                **warn_entry,
                "counterfactual_checked": False,
                "counterfactual_method": cf_method,
                "counterfactual_error": cf_error_msg,
            })
            continue

        if not cf_occs and requires_original_geom:
            # Case B (Missing Stock Library Baseline on Host — NOT tamper!):
            # When the stock KiCad library footprint's referenced ${KICAD*_3DMODEL_DIR}/... file
            # literally does not exist on disk on this host, while the PCB footprint was NOT hidden
            # or removed and supplies an existing project-local STEP/WRL replacement, emit
            # MODEL_BASELINE_UNAVAILABLE (exit 4 VALIDATION_INCOMPLETE) instead of false exit 5 tamper!
            is_missing_stock_baseline = bool(
                not item["model_removed"]
                and not item["hide_changed"]
                and not pm.get("hide", False)
                and item["path_changed"]
                and item.get("lib_model_is_stock_kicad", False)
                and not item.get("lib_model_exists", False)
                and item.get("pcb_model_exists", False)
            )
            if is_missing_stock_baseline:
                baseline_detail = (
                    f"Stock library 3D model baseline '{lm.get('path', '')}' for '{ref}' ({fpd['lib_id']}) "
                    f"is not present on disk on this host, while PCB supplies existing local model "
                    f"'{pm.get('path', '')}'; counterfactual baseline check unavailable (not classified as tamper)."
                )
                if incomplete_reasons is not None:
                    incomplete_reasons.append({
                        "code": "MODEL_BASELINE_UNAVAILABLE",
                        "severity": "error",
                        "ref_des": ref,
                        "lib_id": fpd["lib_id"],
                        "lib_model_path": lm.get("path", ""),
                        "pcb_model_path": pm.get("path", ""),
                        "detail": baseline_detail,
                    })
                audit_records.append({
                    **warn_entry,
                    "counterfactual_checked": False,
                    "counterfactual_method": cf_method,
                    "baseline_unavailable": True,
                    "baseline_status": "MODEL_BASELINE_UNAVAILABLE",
                    "detail": baseline_detail,
                })
                continue

            # Case A (Genuine Tamper -> MUST KEEP exit 5 UNSOUND_TAMPER):
            # Model hidden/removed/swapped out of STEP and original library geometry could not be re-exported -> fail closed as tamper!
            cf_failed = True
            cf_failure_detail = {
                "classification": "MODEL_HIDDEN_OR_REMOVED",
                "margin_mm": -1.0,
                "detail": f"Library 3D model for '{ref}' was hidden/removed/replaced in PCB and original geometry is unavailable.",
            }
        elif not cf_occs:
            audit_records.append({**warn_entry, "counterfactual_checked": False})
            continue
        else:
            for cf_occ in cf_occs:
                # Check against ALL enclosure solids
                for e_occ in enc_occs:
                    if not _aabb_overlap(cf_occ["bbox"], e_occ["bbox"], pad=req_clr + total_tol + 0.05):
                        continue
                    try:
                        cf_res = _check_pair_exact(cf_occ, e_occ, req_clr, total_tol)
                    except Exception as exc:
                        cf_res = {"error": f"OCCT exception during counterfactual check ({ref} vs {e_occ['ref_des']}): {exc}"}
                    if "error" in cf_res:
                        cf_error_msg = str(cf_res["error"])
                        break
                    cls = cf_res["classification"]
                    if cls in ("COLLISION", "CONTAINMENT") or cf_res["margin_mm"] < -1e-6:
                        cf_failed = True
                        cf_failure_detail = {"enclosure_part": e_occ["ref_des"], **cf_res}
                        break
                if cf_failed or cf_error_msg is not None:
                    break
                # Check against ALL access envelopes (and overmold envelopes)
                for env_entry in (built_envelopes or []):
                    if ref in env_entry["exclude_refs"]:
                        continue
                    target_occ = env_entry["target_occ"]
                    e_clr = float(env_entry["min_clr"])
                    if not _aabb_overlap(cf_occ["bbox"], target_occ["bbox"], pad=e_clr + total_tol + 0.05):
                        continue
                    try:
                        cf_res = _check_pair_exact(cf_occ, target_occ, e_clr, total_tol)
                    except Exception as exc:
                        cf_res = {
                            "error": f"OCCT exception during counterfactual envelope check ({ref} vs {env_entry['envelope_name']}): {exc}"
                        }
                    if "error" in cf_res:
                        cf_error_msg = str(cf_res["error"])
                        break
                    cls = cf_res["classification"]
                    if cls in ("COLLISION", "CONTAINMENT") or cf_res["margin_mm"] < -1e-6:
                        cf_failed = True
                        cf_failure_detail = {
                            "access_envelope": env_entry["envelope_name"],
                            "envelope_part": env_entry["target_tag"],
                            **cf_res,
                        }
                        break
                if cf_failed or cf_error_msg is not None:
                    break

        if cf_error_msg is not None:
            if incomplete_reasons is not None:
                incomplete_reasons.append({
                    "code": "MCAD_COUNTERFACTUAL_ERROR",
                    "ref_des": ref,
                    "detail": cf_error_msg,
                })
            audit_records.append({
                **warn_entry,
                "counterfactual_checked": False,
                "counterfactual_method": cf_method,
                "counterfactual_error": cf_error_msg,
            })
            continue

        audit_records.append({
            **warn_entry,
            "counterfactual_checked": True,
            "counterfactual_method": cf_method,
            "counterfactual_failed": cf_failed,
            "counterfactual_failure": cf_failure_detail,
        })
        if cf_failed and ref not in existing_violation_refs:
            tamper_findings.append({
                "code": "MCAD_PASS_DEPENDS_ON_MODEL_OFFSET",
                "severity": "error",
                "ref_des": ref,
                "lib_id": fpd["lib_id"],
                "pcb_offset_mm": [round(pox, 4), round(poy, 4), round(poz, 4)],
                "lib_offset_mm": [round(lox, 4), round(loy, 4), round(loz, 4)],
                "delta_offset_mm": [round(dx, 4), round(dy, 4), round(dz, 4)],
                "delta_rotate_deg": [round(drx, 4), round(dry, 4), round(drz, 4)],
                "pcb_scale": [round(v, 4) for v in pm.get("scale_xyz", (1.0, 1.0, 1.0))],
                "lib_scale": [round(v, 4) for v in lm.get("scale_xyz", (1.0, 1.0, 1.0))],
                "counterfactual_method": cf_method,
                "counterfactual_failure": cf_failure_detail,
                "detail": (
                    f"TAMPER: Footprint '{ref}' passed clearance ONLY because its 3D model was modified "
                    f"({', '.join(diff_tags)}) from library default; counterfactual with unmodified library "
                    f"model fails ({cf_failure_detail['classification']}, margin={cf_failure_detail['margin_mm']} mm)."
                ),
            })

    return offset_warnings, tamper_findings, audit_records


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
    default_min_clearance_mm: float = 0.0,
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
    raw_env_clr = env_spec.get("min_clearance_mm")
    min_clr = _finite_float(
        default_min_clearance_mm if raw_env_clr is None else raw_env_clr,
        name=f"access_envelopes[{idx}].min_clearance_mm",
        non_negative=True,
    )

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
        "explicit_mating_origin": bool(
            env_spec.get("origin_mm") is not None
            or env_spec.get("center_mm") is not None
            or env_spec.get("mating_origin_mm") is not None
        ),
        "explicit_mating_override_mm": (
            [float(x) for x in env_spec["mating_origin_mm"]]
            if isinstance(env_spec.get("mating_origin_mm"), list) and len(env_spec["mating_origin_mm"]) == 3
            else None
        ),
        "min_pcb_edge_clearance_mm": (
            _finite_float(env_spec["min_pcb_edge_clearance_mm"], name=f"access_envelopes[{idx}].min_pcb_edge_clearance_mm", non_negative=True)
            if env_spec.get("min_pcb_edge_clearance_mm") is not None
            else None
        ),
        "allow_own_connector_edge_overhang": bool(env_spec.get("allow_own_connector_edge_overhang", True)),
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


def _cluster_sorted_coords(coords: list[float], tol_mm: float = 0.15) -> list[float]:
    """Snap/cluster near-duplicate sorted 1D coordinates within `tol_mm`, preserving exact outer endpoints."""
    if len(coords) <= 2:
        return list(coords)
    lo, hi = coords[0], coords[-1]
    if hi - lo <= tol_mm:
        return [lo, hi]
    out = [lo]
    for c in coords[1:-1]:
        if c - out[-1] >= tol_mm and hi - c >= tol_mm:
            out.append(c)
    out.append(hi)
    return out


def _merge_adjacent_keepout_rects(
    rects: list[tuple[float, float, float, float]],
    tol_mm: float = 1e-3,
) -> list[tuple[float, float, float, float]]:
    """Conservatively merge adjacent/overlapping co-linear rectangles and drop redundant contained ones.

    Strictly conservative: never shrinks coverage of any input rectangle.
    """
    if len(rects) <= 1:
        return list(rects)
    cur = list(rects)
    eps = 1e-9
    changed = True
    while changed:
        changed = False
        # 1. Remove rectangles strictly covered by another rectangle (zero uncovered area loss)
        keep: list[tuple[float, float, float, float]] = []
        for i, a in enumerate(cur):
            ax0, ay0, ax1, ay1 = a
            covered = False
            for j, b in enumerate(cur):
                if i == j:
                    continue
                bx0, by0, bx1, by1 = b
                if (
                    bx0 <= ax0 + eps
                    and by0 <= ay0 + eps
                    and bx1 >= ax1 - eps
                    and by1 >= ay1 - eps
                ):
                    # Break ties deterministically on identical rects
                    if j < i or not (
                        ax0 <= bx0 + eps
                        and ay0 <= by0 + eps
                        and ax1 >= bx1 - eps
                        and ay1 >= by1 - eps
                    ):
                        covered = True
                        break
            if not covered:
                keep.append(a)
        if len(keep) != len(cur):
            cur = keep
            changed = True
            continue

        # 2. Conservatively merge co-linear horizontal or vertical neighbors (min/max expands safely)
        merged = False
        n = len(cur)
        for i in range(n):
            ax0, ay0, ax1, ay1 = cur[i]
            for j in range(i + 1, n):
                bx0, by0, bx1, by1 = cur[j]
                same_y = abs(ay0 - by0) <= tol_mm and abs(ay1 - by1) <= tol_mm
                touch_x = max(ax0, bx0) <= min(ax1, bx1) + tol_mm
                same_x = abs(ax0 - bx0) <= tol_mm and abs(ax1 - bx1) <= tol_mm
                touch_y = max(ay0, by0) <= min(ay1, by1) + tol_mm
                if (same_y and touch_x) or (same_x and touch_y):
                    cur[i] = (min(ax0, bx0), min(ay0, by0), max(ax1, bx1), max(ay1, by1))
                    cur.pop(j)
                    changed = True
                    merged = True
                    break
            if merged:
                break
    return cur


def _exact_sorted_unique_coords(coords: list[float], eps_mm: float = 1e-6) -> list[float]:
    """Deduplicate sorted 1D coordinates only within floating-point epsilon, preserving outer endpoints."""
    if len(coords) <= 2:
        return list(coords)
    lo, hi = coords[0], coords[-1]
    if hi - lo <= eps_mm:
        return [lo, hi]
    out = [lo]
    for c in coords[1:-1]:
        if c - out[-1] > eps_mm and hi - c > eps_mm:
            out.append(c)
    out.append(hi)
    return out


def _collect_poly_xs(geom, x_min: float, x_max: float) -> list[float]:
    xs_set = {float(x_min), float(x_max)}
    for sp in _polygon_parts(geom):
        for ring in (sp.exterior, *sp.interiors):
            for x, _ in ring.coords:
                fx = float(x)
                if x_min <= fx <= x_max:
                    xs_set.add(fx)
    return sorted(xs_set)


def _keepout_rectangles(
    poly,
    *,
    max_height_mm: float | None = None,
    simplify_tol_mm: float = 0.15,
):
    """Conservatively cover `poly` with clean, simplified, merged axis-aligned rectangles.

    Guarantees BOTH:
    - ZERO uncovered area (strict conservative superset of `poly.buffer(0)`; never drops
      non-empty slivers with `area > 1e-6 mm^2`), AND
    - ZERO full-board over-cover on thin frames/rings (never collapses a strip whose
      polygon fill ratio `piece.area / bbox_area < 0.90`; recursively re-slices using
      exact un-clustered polygon vertices).
    - Compact convex/nearly-circular mounting-boss / standoff polygons
      (`area <= 60 mm^2`, `max_height_mm <= 0.0`, no holes, `fill >= 0.72`) collapse
      into a single conservative bounding box.
    """
    if poly.is_empty:
        return
    clean_poly = poly if poly.is_valid else poly.buffer(0)
    if clean_poly.is_empty:
        return

    all_rects: list[tuple[float, float, float, float]] = []

    def _emit_exact_unclustered(piece, depth: int = 0) -> None:
        if piece.is_empty or piece.area <= 0.0:
            return
        px0, py0, px1, py1 = piece.bounds
        pw, ph = px1 - px0, py1 - py0
        if pw <= 0.0 or ph <= 0.0:
            return
        if piece.area <= 1e-6:
            all_rects.append((px0, py0, px1, py1))
            return
        bbox_area = pw * ph
        fill = piece.area / bbox_area if bbox_area > 0.0 else 1.0
        if fill >= 0.90 or (not piece.interiors and (bbox_area - piece.area) <= 0.25) or depth >= 2:
            all_rects.append((px0, py0, px1, py1))
            return

        # Step A (depth == 0): un-clustered simplified vertices first (splits frames/rings cleanly
        # without exploding curved fillets into dozens of tiny chords).
        # Step B (depth == 1): exact un-simplified vertices of `piece`.
        src_geom = piece.simplify(simplify_tol_mm, preserve_topology=True) if depth == 0 else piece
        ex_xs = _exact_sorted_unique_coords(_collect_poly_xs(src_geom, px0, px1))
        if len(ex_xs) <= 2 and depth == 0:
            ex_xs = _exact_sorted_unique_coords(_collect_poly_xs(piece, px0, px1))
            depth = 1
        if len(ex_xs) <= 2:
            all_rects.append((px0, py0, px1, py1))
            return

        emitted_any = False
        for sl, sr in zip(ex_xs, ex_xs[1:]):
            if sr <= sl:
                continue
            for sub in _polygon_parts(piece.intersection(box(sl, py0, sr, py1))):
                if sub.is_empty or sub.area <= 0.0:
                    continue
                sx0, sy0, sx1, sy1 = sub.bounds
                if sx1 <= sx0 or sy1 <= sy0:
                    continue
                emitted_any = True
                if sub.area <= 1e-6:
                    all_rects.append((sx0, sy0, sx1, sy1))
                    continue
                sub_bbox = (sx1 - sx0) * (sy1 - sy0)
                sub_fill = sub.area / sub_bbox if sub_bbox > 0.0 else 1.0
                if sub_fill < 0.90 and (sub.interiors or (sub_bbox - sub.area) > 0.25) and depth < 1:
                    _emit_exact_unclustered(sub, depth=depth + 1)
                else:
                    all_rects.append((sx0, sy0, sx1, sy1))
        if not emitted_any:
            all_rects.append((px0, py0, px1, py1))

    for part in _polygon_parts(clean_poly):
        if part.is_empty or part.area <= 0.0:
            continue
        x_min, y_min, x_max, y_max = part.bounds
        if x_max <= x_min or y_max <= y_min:
            continue
        if part.area <= 1e-6:
            all_rects.append((x_min, y_min, x_max, y_max))
            continue
        env_area = (x_max - x_min) * (y_max - y_min)
        if part.equals(part.envelope) or (not part.interiors and part.area >= 0.999 * env_area):
            all_rects.append((x_min, y_min, x_max, y_max))
            continue
        # Compact convex / nearly-circular mounting-boss / standoff polygon: single tight conservative bbox
        if (
            max_height_mm is not None
            and max_height_mm <= 0.0
            and not part.interiors
            and part.area <= 60.0
            and env_area > 0.0
            and (part.area / env_area) >= 0.72
        ):
            all_rects.append((x_min, y_min, x_max, y_max))
            continue

        simp = part.simplify(simplify_tol_mm, preserve_topology=True)
        xs = _cluster_sorted_coords(_collect_poly_xs(simp, x_min, x_max), tol_mm=simplify_tol_mm)

        part_rects_start = len(all_rects)
        for left, right in zip(xs, xs[1:]):
            if right <= left:
                continue
            for piece in _polygon_parts(part.intersection(box(left, y_min, right, y_max))):
                if piece.is_empty or piece.area <= 0.0:
                    continue
                px0, py0, px1, py1 = piece.bounds
                pw, ph = px1 - px0, py1 - py0
                if pw <= 0.0 or ph <= 0.0:
                    continue
                if piece.area <= 1e-6:
                    all_rects.append((px0, py0, px1, py1))
                    continue
                bbox_area = pw * ph
                fill = piece.area / bbox_area if bbox_area > 0.0 else 1.0
                if fill < 0.90 and (piece.interiors or (bbox_area - piece.area) > 0.25):
                    _emit_exact_unclustered(piece, depth=0)
                else:
                    all_rects.append((px0, py0, px1, py1))

        if len(all_rects) == part_rects_start:
            # Fail-safe: never drop an entire valid polygon
            all_rects.append((x_min, y_min, x_max, y_max))

    for rect in _merge_adjacent_keepout_rects(all_rects):
        yield rect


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
                covered_before = covered
                exposed = footprint.difference(covered_before)
                covered = covered_before.union(footprint)
                # Any hole/cutout inside `footprint` (e.g., where a cylindrical standoff boss fuses into
                # the ceiling face) or bite punched by `covered_before` is ALREADY covered by a stricter
                # keepout (limit_covered <= limit). Taking `(footprint | covered_before) & poly.envelope`
                # preserves 100% of genuine open cavities while eliminating circular-boss hole slivers!
                effective_cover = footprint.union(covered_before) if not covered_before.is_empty else footprint
                limit_region_ids: list[str] = []
                limit_rects: list[tuple[float, float, float, float]] = []
                for poly in _polygon_parts(exposed):
                    region_id = f"{side.lower()}_h{h:g}_{len(regions)}"
                    limit_region_ids.append(region_id)
                    regions.append({
                        "id": region_id, "side": side, "max_height_mm": limit,
                        "forbids_height_gt_mm": limit, "z_slab_mm": [z_lo, z_hi],
                        "xy_inflation_mm": round(inflate_xy, 4), "bbox_mm": list(poly.bounds),
                        "area_mm2": poly.area, "polygon_mm": list(poly.exterior.coords)[:-1],
                        "holes_mm": [list(ring.coords)[:-1] for ring in poly.interiors],
                    })
                    rect_source = effective_cover.intersection(poly.envelope)
                    for rpoly in _polygon_parts(rect_source):
                        for rect in _keepout_rectangles(rpoly, max_height_mm=limit):
                            limit_rects.append(rect)

                merged_limit_rects = _merge_adjacent_keepout_rects(limit_rects)
                primary_rid = limit_region_ids[0] if limit_region_ids else f"{side.lower()}_h{h:g}_{len(regions)}"
                # Map each merged rect back to the overlapping region_id if multiple regions exist at this limit
                for idx, (x0, y0, x1, y1) in enumerate(merged_limit_rects):
                    width, height = x1 - x0, y1 - y0
                    rid_for_rect = primary_rid
                    if len(limit_region_ids) > 1:
                        rbox = box(x0, y0, x1, y1)
                        best_ov = -1.0
                        for rid_cand in limit_region_ids:
                            # Find region dict by id from tail of regions
                            reg_d = next((r for r in reversed(regions) if r["id"] == rid_cand), None)
                            if reg_d is not None:
                                rb = reg_d["bbox_mm"]
                                ov = rbox.intersection(box(*rb)).area
                                if ov > best_ov:
                                    best_ov = ov
                                    rid_for_rect = rid_cand
                    unsat_rects.append({
                        "id": f"{rid_for_rect}_r{idx}", "region_id": rid_for_rect, "side": side,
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
    lib_fp_dirs: list[Path] | None = None,
    strict_margin: bool = False,
) -> tuple[int, dict[str, Any]]:
    pcb_sha256: str | None = None
    if pcb_path is not None and pcb_path.is_file():
        pcb_sha256 = hashlib.sha256(pcb_path.read_bytes()).hexdigest()
    v7_mcad_defaults = (_load_v7_defaults().get("mcad") or {})
    anchor_axial_tol_mm = float(v7_mcad_defaults.get("anchor_axial_tol_mm", 0.25))
    anchor_lateral_tol_mm = float(v7_mcad_defaults.get("anchor_lateral_tol_mm", 0.50))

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
    spec_pcb_edge_clr = (
        _finite_float(spec["min_pcb_edge_clearance_mm"], name="min_pcb_edge_clearance_mm", non_negative=True)
        if spec.get("min_pcb_edge_clearance_mm") is not None
        else None
    )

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
        if b_occ["is_pcb_substrate"] and spec_pcb_edge_clr is not None:
            req_clr = spec_pcb_edge_clr
        else:
            req_clr = ref_clr_overrides.get(b_ref, eff_min_clr)
        broad_pad = max(req_clr * 1.15, req_clr + 0.05) + total_tol + 0.05

        for e_occ in enc_occs:
            if not _aabb_overlap(b_occ["bbox"], e_occ["bbox"], pad=broad_pad):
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
            elif req_clr > 0.0 and m >= -1e-6 and (d - total_tol) < 1.10 * req_clr - 1e-6:
                eff_clr_meas = d - total_tol
                razor_entry = {
                    "code": "MARGIN_RAZOR_THIN",
                    "ref_des": b_ref,
                    "enclosure_part": e_occ["ref_des"],
                    "dist_mm": round(d, 5),
                    "effective_clearance_mm": round(eff_clr_meas, 5),
                    "required_clearance_mm": round(req_clr, 4),
                    "margin_mm": round(m, 5),
                    "ratio_to_required": round(eff_clr_meas / req_clr, 4),
                    "detail": (
                        f"Component '{b_ref}' clearance to '{e_occ['ref_des']}' ({eff_clr_meas:.4f} mm) "
                        f"is < 1.10x required {req_clr:.3f} mm (razor-thin margin={m:.4f} mm)."
                    ),
                }
                if strict_margin:
                    violations.append(razor_entry)
                else:
                    warnings.append(razor_entry)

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
    built_envelopes_for_cf: list[dict[str, Any]] = []
    for eidx, env_spec in enumerate(raw_envelopes):
        raw_conn_ref = env_spec.get("connector_ref") if isinstance(env_spec, dict) else None
        conn_ref_key = str(raw_conn_ref).strip() if raw_conn_ref is not None and str(raw_conn_ref).strip() else None
        conn_bbox_raw = _union_bboxes(board_bboxes_by_ref.get(conn_ref_key, [])) if conn_ref_key else None
        conn_bbox = (
            _connector_upper_body_bbox(conn_bbox_raw, top_z, bottom_z)
            if conn_bbox_raw is not None
            else None
        )

        env_occ, env_err = _build_swept_envelope_shape(
            env_spec, eidx, connector_bbox=conn_bbox, default_min_clearance_mm=eff_min_clr
        )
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

        # v7.0: Connector upper-body mating datum derivation & hand-invented override audit
        derived_mating_datum_mm: list[float] | None = None
        if conn_ref is not None and conn_bbox is not None and env_occ.get("insertion_axis") is not None:
            u_ax = env_occ["insertion_axis"]
            derived_datum = _bbox_front_face_center(conn_bbox, u_ax)
            derived_mating_datum_mm = [round(float(derived_datum[0]), 4), round(float(derived_datum[1]), 4), round(float(derived_datum[2]), 4)]
            spec_origin_vec = None
            if env_occ.get("explicit_mating_override_mm") is not None:
                spec_origin_vec = np.array(env_occ["explicit_mating_override_mm"], dtype=float)
            elif env_occ.get("explicit_mating_origin") and env_occ.get("mating_origin_mm") is not None:
                spec_origin_vec = np.array(env_occ["mating_origin_mm"], dtype=float)
            if spec_origin_vec is not None:
                diff_v = spec_origin_vec - derived_datum
                axial_err = abs(float(np.dot(diff_v, u_ax)))
                lateral_v = diff_v - float(np.dot(diff_v, u_ax)) * u_ax
                lateral_err = float(np.linalg.norm(lateral_v))
                if axial_err > anchor_axial_tol_mm + 1e-6 or lateral_err > anchor_lateral_tol_mm + 1e-6:
                    violations.append({
                        "code": "MCAD_CONNECTOR_DATUM_MISMATCH",
                        "envelope_name": env_name,
                        "connector_ref": conn_ref,
                        "spec_mating_origin_mm": [round(float(spec_origin_vec[i]), 4) for i in range(3)],
                        "derived_mating_datum_mm": derived_mating_datum_mm,
                        "axial_error_mm": round(axial_err, 4),
                        "lateral_error_mm": round(lateral_err, 4),
                        "axial_tol_mm": anchor_axial_tol_mm,
                        "lateral_tol_mm": anchor_lateral_tol_mm,
                        "detail": (
                            f"Access envelope '{env_name}' hand-declared mating origin for connector '{conn_ref}' "
                            f"disagrees with 3D body mating datum {derived_mating_datum_mm} "
                            f"(axial_err={axial_err:.3f} mm vs <={anchor_axial_tol_mm:.2f} mm, "
                            f"lateral_err={lateral_err:.3f} mm vs <={anchor_lateral_tol_mm:.2f} mm)."
                        ),
                    })

        obstacles = [("component", occ) for occ in board_occs
                     if occ["ref_des"] not in excl and not (exclude_pcb_substrate and occ["is_pcb_substrate"])]
        if env_spec.get("check_enclosure", True):
            obstacles.extend(("enclosure", occ) for occ in enc_occs)

        targets_to_audit: list[tuple[str, dict[str, Any]]] = [("envelope", env_occ)]
        if env_occ.get("overmold_occ") is not None:
            targets_to_audit.append(("overmold", env_occ["overmold_occ"]))
        for t_tag, t_occ in targets_to_audit:
            built_envelopes_for_cf.append({
                "envelope_name": env_name,
                "target_tag": t_tag,
                "target_occ": t_occ,
                "min_clr": env_clr,
                "exclude_refs": excl,
            })

        env_min_dist: float | None = None
        env_closest_obstacle: str | None = None
        env_had_violation = False
        env_pcb_edge_clr = (
            env_occ["min_pcb_edge_clearance_mm"]
            if env_occ.get("min_pcb_edge_clearance_mm") is not None
            else spec_pcb_edge_clr
        )

        for target_tag, target_occ in targets_to_audit:
            tested_ids: set[int] = set()
            for oidx, (kind, obstacle) in enumerate(obstacles):
                is_sub = kind == "component" and bool(obstacle.get("is_pcb_substrate"))
                eff_pair_clr = float(env_pcb_edge_clr) if (is_sub and env_pcb_edge_clr is not None) else env_clr
                eff_pair_pad = max(eff_pair_clr * 1.15, eff_pair_clr + 0.05) + total_tol + 0.05
                if not _aabb_overlap(obstacle["bbox"], target_occ["bbox"], pad=eff_pair_pad):
                    continue
                tested_ids.add(oidx)
                res = _check_pair_exact(obstacle, target_occ, eff_pair_clr, total_tol)
                if "error" in res:
                    incomplete_reasons.append({"code": "MCAD_EXACT_QUERY_ERROR", "detail": res["error"]})
                    continue
                # v7.0: Tightened plug-over-own-connector-edge downgrade:
                # axial window [-1.0, +0.5] mm, lateral window bounded by connector's own width (perpendicular to u_ax),
                # and downgraded rather than continue-skipping MARGIN_RAZOR_THIN!
                overhang_downgraded = False
                if (
                    is_sub
                    and env_occ.get("allow_own_connector_edge_overhang", True)
                    and conn_bbox is not None
                    and env_occ.get("insertion_axis") is not None
                    and res["classification"] in ("TOUCHING", "CLEARANCE_VIOLATION", "COLLISION")
                ):
                    u_ax = env_occ["insertion_axis"]
                    c_front = _bbox_front_face_center(conn_bbox, u_ax)
                    w_sub = np.array(res["witness_pcb_mm"], dtype=float)
                    rel_w = w_sub - c_front
                    axial_pos = float(np.dot(rel_w, u_ax))
                    lat_v = rel_w - axial_pos * u_ax
                    ex = conn_bbox[3] - conn_bbox[0]
                    ey = conn_bbox[4] - conn_bbox[1]
                    ez = conn_bbox[5] - conn_bbox[2]
                    # Lateral width of connector perpendicular to insertion axis (never depth!)
                    ax_abs = np.abs(u_ax)
                    if ax_abs[0] >= ax_abs[1] and ax_abs[0] >= ax_abs[2]:
                        conn_lat_w = ey
                    elif ax_abs[1] >= ax_abs[0] and ax_abs[1] >= ax_abs[2]:
                        conn_lat_w = ex
                    else:
                        conn_lat_w = min(ex, ey)
                    ov_w_only = float(env_occ.get("overmold_width_mm") or 0.0)
                    lat_allow = 0.5 * max(conn_lat_w, ov_w_only) + 0.5
                    if (
                        -1.0 <= axial_pos <= 0.5
                        and float(np.linalg.norm(lat_v)) <= lat_allow
                        and res["interference_volume_mm3"] <= 1e-6
                    ):
                        overhang_downgraded = True

                d_val = float(res["dist_mm"])
                if env_min_dist is None or d_val < env_min_dist:
                    env_min_dist = round(d_val, 5)
                    env_closest_obstacle = obstacle["ref_des"]
                cls = res["classification"]
                if (cls in ("COLLISION", "CONTAINMENT") or res["margin_mm"] < -1e-6) and not overhang_downgraded:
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
                elif overhang_downgraded:
                    warnings.append({
                        "code": "MCAD_OWN_CONNECTOR_EDGE_OVERHANG",
                        "envelope_name": env_name,
                        "ref_des": obstacle["ref_des"],
                        "dist_mm": round(d_val, 5),
                        "margin_mm": round(res["margin_mm"], 5),
                        "detail": (
                            f"Access envelope '{env_name}' has minor overhang at connector's own PCB edge "
                            f"(dist={d_val:.4f} mm); downgraded from violation."
                        ),
                    })
                if eff_pair_clr > 0.0 and (res["margin_mm"] >= -1e-6 or overhang_downgraded) and (d_val - total_tol) < 1.10 * eff_pair_clr - 1e-6:
                    eff_clr_meas = d_val - total_tol
                    razor_env = {
                        "code": "MARGIN_RAZOR_THIN",
                        "envelope_name": env_name,
                        "ref_des": obstacle["ref_des"],
                        "dist_mm": round(d_val, 5),
                        "effective_clearance_mm": round(eff_clr_meas, 5),
                        "required_clearance_mm": round(eff_pair_clr, 4),
                        "margin_mm": round(res["margin_mm"], 5),
                        "ratio_to_required": round(eff_clr_meas / eff_pair_clr, 4),
                        "detail": (
                            f"Access envelope '{env_name}' clearance to '{obstacle['ref_des']}' ({eff_clr_meas:.4f} mm) "
                            f"is < 1.10x required {eff_pair_clr:.3f} mm (razor-thin margin={res['margin_mm']:.4f} mm)."
                        ),
                    }
                    if strict_margin and not overhang_downgraded:
                        violations.append(razor_env)
                    else:
                        warnings.append(razor_env)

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
            "derived_mating_datum_mm": derived_mating_datum_mm,
            "min_distance_mm": env_min_dist,
            "closest_obstacle": env_closest_obstacle,
            "required_clearance_mm": round(env_clr, 4),
            "passed": not env_had_violation,
            "anchored_to_connector": anchored_to_connector,
        })

    # 4. v7.0: 3D Model Offset Tamper Audit & Counterfactual Clearance Re-Check
    tamper_findings: list[dict[str, Any]] = []
    model_offset_audit: list[dict[str, Any]] = []
    if pcb_path is not None:
        existing_v_refs = {str(v.get("ref_des") or "") for v in violations}
        off_warns, off_tampers, model_offset_audit = _audit_model_offset_tamper(
            pcb_path,
            board_occs,
            enc_occs,
            ref_clr_overrides=ref_clr_overrides,
            eff_min_clr=eff_min_clr,
            total_tol=total_tol,
            allowed_contact_refs=allowed_contact_refs,
            existing_violation_refs=existing_v_refs,
            lib_fp_dirs=lib_fp_dirs,
            built_envelopes=built_envelopes_for_cf,
            top_z=top_z,
            bottom_z=bottom_z,
            incomplete_reasons=incomplete_reasons,
        )
        warnings.extend(off_warns)
        tamper_findings.extend(off_tampers)

    height_keepouts_summary = write_keepouts(build_keepouts_data()) if export_height_keepouts is not None else None

    # Combine exit codes with strict precedence 5 > 1 > 4 > 3 > 6 > 0
    codes: list[int] = [EXIT_PASS]
    if tamper_findings:
        codes.append(EXIT_UNSOUND_TAMPER)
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
        **({"pcb_sha256": pcb_sha256} if pcb_sha256 is not None else {}),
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
        "model_offset_audit": model_offset_audit,
        "pairs_tested_exact": pairs_tested_exact,
        "envelopes_audited": envelopes_audited,
        "envelope_details": envelope_details,
        "min_distance_mm": min_observed_dist_mm,
        "min_margin_mm": min_observed_margin_mm,
        "closest_pair": closest_pair_summary,
        "height_keepouts": height_keepouts_summary,
        "spec_relaxations": spec_relaxations,
        "tamper_count": len(tamper_findings),
        "tamper_findings": tamper_findings,
        "warning_count": len(warnings),
        "warnings": warnings,
        "incomplete_reasons_count": len(incomplete_reasons),
        "incomplete_reasons": incomplete_reasons,
        "violation_count": len(violations),
        "violations": violations,
    }
    if tamper_findings and len(tamper_findings) == 1:
        report["code"] = tamper_findings[0]["code"]
    elif incomplete_reasons and len(incomplete_reasons) == 1:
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
        for t in report.get("tamper_findings") or []:
            findings.append({
                "code": t.get("code", "MCAD_TAMPER"),
                "severity": "error",
                "ref": t.get("ref_des"),
                "message": t.get("detail") or str(t.get("code", "MCAD_TAMPER")),
            })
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
                **({"ref": ir["ref_des"]} if ir.get("ref_des") else {}),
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
    parser.add_argument("--pcb", type=Path, default=None, help="Optional .kicad_pcb for 3D model coverage & offset tamper audit")
    parser.add_argument("--lib-fp-dir", type=Path, action="append", default=None, help="Optional library footprint directory (.pretty or .kicad_mod) for 3D model offset audit")
    parser.add_argument("--strict-margin", action="store_true", help="Treat MARGIN_RAZOR_THIN (<1.10x required clearance) as a hard violation (exit 3)")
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
        lib_fp_dirs=args.lib_fp_dir,
        strict_margin=args.strict_margin,
    )
    if args.pcb is not None and args.pcb.is_file() and "pcb_sha256" not in res:
        res["pcb_sha256"] = hashlib.sha256(args.pcb.read_bytes()).hexdigest()
    if args.enclosure_step is not None and args.enclosure_step.is_file() and "enclosure_sha256" not in res:
        res["enclosure_sha256"] = hashlib.sha256(args.enclosure_step.read_bytes()).hexdigest()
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

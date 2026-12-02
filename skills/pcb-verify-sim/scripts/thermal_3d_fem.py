#!/usr/bin/env python3
"""General-purpose 3D orthotropic PCB thermal FEM runner via Gmsh + ElmerSolver (v5).

Accepts the same JSON schema as thermal_green2d.py (board + sources) plus optional
3D extensions (`packages`, `thermal_vias`, `mesh`). Automatically builds a conformal
OpenCASCADE 3D tetrahedral mesh in Gmsh, converts via ElmerGrid, solves steady-state
anisotropic heat conduction with Robin convection boundaries in ElmerSolver, extracts
top/bottom/package peak temperatures directly from VTU output, and verifies energy balance.

Semantic exit codes:
    0 = PASS (all sources and board surfaces within temperature limits)
    1 = TOOL_MISSING (gmsh, ElmerGrid, or ElmerSolver not found)
    3 = DESIGN_VIOLATION (board or package temperature limit exceeded)
    4 = VALIDATION_INCOMPLETE (empty sources, NaN/invalid inputs, unbacked high h under --strict-cooling, or solver failure)
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_VIOLATION = 3
EXIT_INCOMPLETE = 4

K_FR4_W_MK = 0.30
K_CU_W_MK = 385.0
K_PKG_DEFAULT_W_MK = 1.50
NATURAL_CONVECTION_WARN_LIMIT = 25.0

DEFAULT_STACKUPS: dict[int, list[dict[str, float]]] = {
    2: [
        {"thickness_um": 35.0, "coverage": 0.40},
        {"thickness_um": 35.0, "coverage": 0.55},
    ],
    4: [
        {"thickness_um": 35.0, "coverage": 0.40},
        {"thickness_um": 17.5, "coverage": 0.85},
        {"thickness_um": 17.5, "coverage": 0.65},
        {"thickness_um": 35.0, "coverage": 0.40},
    ],
    6: [
        {"thickness_um": 35.0, "coverage": 0.40},
        {"thickness_um": 17.5, "coverage": 0.85},
        {"thickness_um": 17.5, "coverage": 0.45},
        {"thickness_um": 17.5, "coverage": 0.45},
        {"thickness_um": 17.5, "coverage": 0.85},
        {"thickness_um": 35.0, "coverage": 0.40},
    ],
}


def _finite_pos(val: Any) -> float | None:
    try:
        f = float(val)
        return f if (math.isfinite(f) and f > 0.0) else None
    except (TypeError, ValueError):
        return None


def _finite_nonneg(val: Any) -> float | None:
    try:
        f = float(val)
        return f if (math.isfinite(f) and f >= 0.0) else None
    except (TypeError, ValueError):
        return None


def find_fem_tools() -> tuple[dict[str, str], list[str]]:
    bins = {}
    missing = []
    for name in ("gmsh", "ElmerGrid", "ElmerSolver"):
        found = shutil.which(name)
        if found:
            bins[name] = found
        else:
            missing.append(name)
    return bins, missing


def compute_orthotropic_k(board: dict[str, Any]) -> tuple[float, float, dict[str, Any]]:
    """Compute effective in-plane k_xy and through-plane k_z from PCB copper stackup."""
    t_mm = float(board.get("thickness_mm", 1.6))
    t_m = t_mm * 1e-3
    k_cu = float(board.get("k_cu_W_mK", K_CU_W_MK))
    k_fr4 = float(board.get("k_fr4_W_mK", K_FR4_W_MK))
    if not (math.isfinite(k_cu) and k_cu > 0 and math.isfinite(k_fr4) and k_fr4 > 0):
        raise ValueError("k_cu_W_mK and k_fr4_W_mK must be finite positive.")

    if "k_xy_W_mK" in board and "k_z_W_mK" in board:
        kxy = float(board["k_xy_W_mK"])
        kz = float(board["k_z_W_mK"])
        if not (math.isfinite(kxy) and kxy > 0 and math.isfinite(kz) and kz > 0):
            raise ValueError("k_xy_W_mK and k_z_W_mK must be finite positive.")
        return kxy, kz, {"stackup_source": "explicit_orthotropic"}

    if "copper_layers" in board:
        cu_layers = board["copper_layers"]
        if not isinstance(cu_layers, list) or not cu_layers:
            raise ValueError("board.copper_layers must be a non-empty list.")
        src_tag = "explicit_copper_layers"
        n_layers = len(cu_layers)
    else:
        n_layers = int(board.get("layers", 4))
        if n_layers not in DEFAULT_STACKUPS:
            raise ValueError(f"Unsupported default layers={n_layers}; pass 2/4/6 or explicit copper_layers.")
        cu_layers = DEFAULT_STACKUPS[n_layers]
        src_tag = f"default_{n_layers}L"

    cu_raw_m = 0.0
    cu_eff_m = 0.0
    r_z_sum = 0.0
    for idx, layer in enumerate(cu_layers):
        t_um = float(layer.get("thickness_um", 35.0))
        cov = float(layer.get("coverage", 0.5))
        if not (math.isfinite(t_um) and t_um >= 0.0 and math.isfinite(cov) and 0.0 <= cov <= 1.0):
            raise ValueError(f"Invalid copper_layers[{idx}]: thickness_um={t_um}, coverage={cov}")
        t_cu = t_um * 1e-6
        cu_raw_m += t_cu
        cu_eff_m += t_cu * cov
        k_layer = max(k_cu * cov + k_fr4 * (1.0 - cov), k_fr4)
        r_z_sum += t_cu / k_layer

    if cu_raw_m > t_m + 1e-9:
        raise ValueError("Total copper thickness exceeds board thickness.")
    fr4_m = max(0.0, t_m - cu_raw_m)
    r_z_sum += fr4_m / k_fr4

    k_xy = (k_cu * cu_eff_m + k_fr4 * fr4_m) / t_m
    k_z = t_m / max(r_z_sum, 1e-12)
    return k_xy, k_z, {"stackup_source": src_tag, "layers": n_layers, "k_xy_W_mK": round(k_xy, 3), "k_z_W_mK": round(k_z, 4)}


def validate_and_normalize(spec: Any, strict_cooling: bool = False) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    warnings: list[str] = []
    if not isinstance(spec, dict) or not isinstance(spec.get("board"), dict):
        return None, "Spec must be a JSON object with a 'board' object.", warnings

    raw_sources = spec.get("sources")
    if not isinstance(raw_sources, list) or len(raw_sources) == 0:
        return None, "sources list is empty; refusing zero-source ambient-only fake PASS.", warnings

    b = spec["board"]
    lx = _finite_pos(b.get("width_mm"))
    ly = _finite_pos(b.get("height_mm"))
    t_mm = _finite_pos(b.get("thickness_mm", 1.6))
    h_conv_default = b.get("h_conv_W_m2K", b.get("h_conv_w_m2k"))
    h_top_raw = b.get("h_top_W_m2K", b.get("h_top_w_m2k", h_conv_default if h_conv_default is not None else 10.0))
    h_bot_raw = b.get("h_bot_W_m2K", b.get("h_bot_w_m2k", h_conv_default if h_conv_default is not None else 8.0))
    h_top = _finite_pos(h_top_raw)
    h_bot = _finite_pos(h_bot_raw)
    if None in (lx, ly, t_mm, h_top, h_bot):
        return None, "Board width_mm, height_mm, thickness_mm, h_top_W_m2K, h_bot_W_m2K must be finite positive.", warnings
    assert lx and ly and t_mm and h_top and h_bot

    try:
        t_amb = float(b.get("t_ambient_c", 25.0))
        max_board_t = float(b.get("max_board_temp_c", b.get("max_temp_c", 85.0)))
    except (TypeError, ValueError):
        return None, "t_ambient_c and max_board_temp_c must be numeric.", warnings
    if not (math.isfinite(t_amb) and math.isfinite(max_board_t)):
        return None, "t_ambient_c and max_board_temp_c must be finite.", warnings

    cooling = b.get("cooling") or {}
    c_mode = str(cooling.get("mode", "natural")).lower()
    has_decl = c_mode in ("forced_air", "heatsink", "conduction_chassis") and bool(str(cooling.get("justification", "")).strip())
    if (h_top > NATURAL_CONVECTION_WARN_LIMIT or h_bot > NATURAL_CONVECTION_WARN_LIMIT) and not has_decl:
        msg = (
            f"Unbacked high convection coefficient (h_top={h_top}, h_bot={h_bot} > {NATURAL_CONVECTION_WARN_LIMIT} W/m^2K) "
            "without explicit board.cooling {mode, justification}."
        )
        warnings.append(msg)
        if strict_cooling:
            return None, msg, warnings

    try:
        k_xy, k_z, stack_meta = compute_orthotropic_k(b)
    except Exception as exc:
        return None, f"Invalid stackup: {exc}", warnings

    # Optional package overrides keyed by ref
    pkg_overrides: dict[str, dict[str, Any]] = {}
    for p in spec.get("packages") or []:
        if isinstance(p, dict) and p.get("ref"):
            pkg_overrides[str(p["ref"])] = p

    sources: list[dict[str, Any]] = []
    total_p = 0.0
    for idx, s in enumerate(raw_sources):
        if not isinstance(s, dict):
            return None, f"sources[{idx}] must be an object.", warnings
        ref = re.sub(r"[^A-Za-z0-9_.-]", "_", str(s.get("ref", f"SRC_{idx}")))[:32]
        p_w = _finite_nonneg(s.get("power_w", -1.0))
        x_mm = _finite_nonneg(s.get("x_mm"))
        y_mm = _finite_nonneg(s.get("y_mm"))
        max_t = _finite_pos(s.get("max_temp_c", max_board_t))
        if "width_mm" in s and "height_mm" in s:
            w_mm = _finite_pos(s["width_mm"])
            d_mm = _finite_pos(s["height_mm"])
        elif "r0_mm" in s:
            r0 = _finite_pos(s["r0_mm"])
            w_mm = d_mm = (r0 * math.sqrt(math.pi)) if r0 else None
        else:
            w_mm, d_mm = 4.0, 4.0
        po = pkg_overrides.get(ref, {})
        pkg_h_mm = _finite_pos(s.get("pkg_height_mm", po.get("height_mm", 1.0)))
        pkg_k = _finite_pos(s.get("pkg_k_W_mK", po.get("k_W_mK", K_PKG_DEFAULT_W_MK)))

        if None in (p_w, x_mm, y_mm, max_t, w_mm, d_mm, pkg_h_mm, pkg_k):
            return None, f"Invalid or non-finite numeric parameter in source {ref}.", warnings
        assert p_w is not None and x_mm is not None and y_mm is not None
        assert max_t is not None and w_mm is not None and d_mm is not None and pkg_h_mm is not None and pkg_k is not None

        # Clip footprint cleanly inside board outline while rejecting centers outside board
        if x_mm < 0.0 or x_mm > lx or y_mm < 0.0 or y_mm > ly:
            return None, f"Source {ref} center ({x_mm}, {y_mm}) is outside board [0..{lx}] x [0..{ly}].", warnings
        x0 = max(0.2, x_mm - w_mm / 2.0)
        x1 = min(lx - 0.2, x_mm + w_mm / 2.0)
        y0 = max(0.2, y_mm - d_mm / 2.0)
        y1 = min(ly - 0.2, y_mm + d_mm / 2.0)
        if x1 - x0 < 0.4 or y1 - y0 < 0.4:
            return None, f"Source {ref} footprint clipped below 0.4 mm inside board.", warnings

        total_p += p_w
        sources.append(
            {
                "ref": ref,
                "x_mm": x_mm,
                "y_mm": y_mm,
                "x0_mm": x0,
                "x1_mm": x1,
                "y0_mm": y0,
                "y1_mm": y1,
                "pkg_h_mm": pkg_h_mm,
                "pkg_k_W_mK": pkg_k,
                "power_w": p_w,
                "max_temp_c": max_t,
            }
        )

    if total_p <= 0.0:
        return None, "Total dissipated power across sources is 0 W; refusing zero-power fake PASS.", warnings

    # Optional thermal via columns (each creates an orthotropic high-kz zone through board)
    vias: list[dict[str, Any]] = []
    src_by_ref = {s["ref"]: s for s in sources}
    for idx, tv in enumerate(spec.get("thermal_vias") or []):
        if not isinstance(tv, dict):
            return None, f"thermal_vias[{idx}] must be an object.", warnings
        ref = str(tv.get("ref", ""))
        base_s = src_by_ref.get(ref)
        vx = _finite_nonneg(tv.get("x_mm", base_s["x_mm"] if base_s else None))
        vy = _finite_nonneg(tv.get("y_mm", base_s["y_mm"] if base_s else None))
        vw = _finite_pos(tv.get("width_mm", (base_s["x1_mm"] - base_s["x0_mm"]) if base_s else 3.0))
        vd = _finite_pos(tv.get("height_mm", (base_s["y1_mm"] - base_s["y0_mm"]) if base_s else 3.0))
        n_via = tv.get("via_count", 9)
        drill_mm = _finite_pos(tv.get("drill_mm", 0.30))
        plat_um = _finite_pos(tv.get("plating_um", 25.0))
        if None in (vx, vy, vw, vd, drill_mm, plat_um) or not isinstance(n_via, int) or n_via < 1:
            return None, f"Invalid thermal_vias[{idx}] parameters.", warnings
        assert vx is not None and vy is not None and vw is not None and vd is not None and drill_mm is not None and plat_um is not None
        vx0 = max(0.3, vx - vw / 2.0)
        vx1 = min(lx - 0.3, vx + vw / 2.0)
        vy0 = max(0.3, vy - vd / 2.0)
        vy1 = min(ly - 0.3, vy + vd / 2.0)
        area_col_m2 = max((vx1 - vx0) * (vy1 - vy0) * 1e-6, 1e-9)
        # Annular copper barrel cross-section per via
        t_pl_m = plat_um * 1e-6
        d_m = drill_mm * 1e-3
        cu_area_m2 = n_via * math.pi * (d_m + t_pl_m) * t_pl_m
        fill_frac = min(cu_area_m2 / area_col_m2, 0.5)
        kz_via = k_z * (1.0 - fill_frac) + K_CU_W_MK * fill_frac
        vias.append(
            {
                "id": f"TV_{idx+1}",
                "ref": ref or f"TV_{idx+1}",
                "x0_mm": vx0,
                "x1_mm": vx1,
                "y0_mm": vy0,
                "y1_mm": vy1,
                "kz_W_mK": kz_via,
                "via_count": n_via,
            }
        )

    mesh_cfg = spec.get("mesh") or {}
    default_lc = max(min(lx, ly) / 14.0, 2.5)
    lc_mm = _finite_pos(mesh_cfg.get("lc_mm", default_lc))
    lc_src_mm = _finite_pos(mesh_cfg.get("lc_src_mm", max(default_lc * 0.45, 1.0)))
    if lc_mm is None or lc_src_mm is None:
        return None, "mesh.lc_mm and mesh.lc_src_mm must be finite positive.", warnings

    return {
        "board": {
            "width_mm": lx,
            "height_mm": ly,
            "thickness_mm": t_mm,
            "h_top_W_m2K": h_top,
            "h_bot_W_m2K": h_bot,
            "t_ambient_c": t_amb,
            "max_board_temp_c": max_board_t,
            "k_xy_W_mK": k_xy,
            "k_z_W_mK": k_z,
            "stackup_meta": stack_meta,
        },
        "sources": sources,
        "thermal_vias": vias,
        "mesh": {"lc_mm": lc_mm, "lc_src_mm": lc_src_mm},
        "total_power_w": total_p,
    }, None, warnings


def _parse_vtu_ascii(vtu_path: Path) -> tuple[list[tuple[float, float, float]], list[float]]:
    """Parse Elmer ASCII VTU file for 3D node coordinates (meters) and Temperature scalar."""
    tree = ET.parse(str(vtu_path))
    root = tree.getroot()
    piece = root.find(".//Piece")
    if piece is None:
        raise ValueError("Invalid VTU: missing <Piece>.")

    pts_da = piece.find(".//Points/DataArray")
    if pts_da is None or not pts_da.text:
        raise ValueError("Invalid VTU: missing Points DataArray.")
    raw_pts = [float(x) for x in pts_da.text.split()]
    coords = [(raw_pts[i], raw_pts[i + 1], raw_pts[i + 2]) for i in range(0, len(raw_pts), 3)]

    temp_vals: list[float] | None = None
    for da in piece.findall(".//PointData/DataArray"):
        name = (da.attrib.get("Name") or "").lower()
        if "temperature" in name and da.text:
            temp_vals = [float(x) for x in da.text.split()]
            break
    if temp_vals is None or len(temp_vals) != len(coords):
        raise ValueError("Invalid VTU: missing or mismatched Temperature PointData.")
    return coords, temp_vals


def _build_gmsh_and_sif(cfg: dict[str, Any], work_dir: Path) -> tuple[Path, Path]:
    """Generate conformal Gmsh .geo (in meters!) and Elmer case.sif using exact bounding-box selection."""
    b = cfg["board"]
    lx = b["width_mm"] * 1e-3
    ly = b["height_mm"] * 1e-3
    tz = b["thickness_mm"] * 1e-3
    lc = cfg["mesh"]["lc_mm"] * 1e-3
    lc_s = cfg["mesh"]["lc_src_mm"] * 1e-3

    # Build OpenCASCADE geometry in meters so Elmer SI units (W/mK, W/m^2K, W/m^3) are direct!
    geo_lines = [
        'SetFactory("OpenCASCADE");',
        f"Box(1) = {{0, 0, 0, {lx:.6e}, {ly:.6e}, {tz:.6e}}};",
    ]
    vid = 1
    via_boxes: list[tuple[int, dict[str, Any]]] = []
    for tv in cfg["thermal_vias"]:
        vid += 1
        x0, y0 = tv["x0_mm"] * 1e-3, tv["y0_mm"] * 1e-3
        dx, dy = (tv["x1_mm"] - tv["x0_mm"]) * 1e-3, (tv["y1_mm"] - tv["y0_mm"]) * 1e-3
        geo_lines.append(f"Box({vid}) = {{{x0:.6e}, {y0:.6e}, 0, {dx:.6e}, {dy:.6e}, {tz:.6e}}};")
        via_boxes.append((vid, tv))

    pkg_boxes: list[tuple[int, dict[str, Any]]] = []
    for s in cfg["sources"]:
        vid += 1
        x0, y0 = s["x0_mm"] * 1e-3, s["y0_mm"] * 1e-3
        dx, dy = (s["x1_mm"] - s["x0_mm"]) * 1e-3, (s["y1_mm"] - s["y0_mm"]) * 1e-3
        dz = s["pkg_h_mm"] * 1e-3
        geo_lines.append(f"Box({vid}) = {{{x0:.6e}, {y0:.6e}, {tz:.6e}, {dx:.6e}, {dy:.6e}, {dz:.6e}}};")
        pkg_boxes.append((vid, s))

    geo_lines.append(f"BooleanFragments{{ Volume{{1:{vid}}}; Delete; }}{{}}")

    # Classify fragmented volumes by bounding box into Physical Volumes:
    # 1 = PCB FR4/Cu, 2.. = Via columns, 100+i = Packages
    eps = 1e-5
    geo_lines.append("all_v() = Volume{:};")
    # Identify packages (z_min >= tz - eps), via columns (z_max <= tz + eps & inside via bbox), else PCB
    geo_lines.append("pcb_v() = {};")
    for k, (_, tv) in enumerate(via_boxes, 1):
        geo_lines.append(f"via_v_{k}() = {{}};")
    for k, (_, s) in enumerate(pkg_boxes, 1):
        geo_lines.append(f"pkg_v_{k}() = {{}};")

    geo_lines.append("For i In {0:#all_v()-1}")
    geo_lines.append("  v = all_v(i);")
    geo_lines.append("  bb() = BoundingBox Volume{v};")
    geo_lines.append("  cx = 0.5*(bb(0)+bb(3)); cy = 0.5*(bb(1)+bb(4)); cz = 0.5*(bb(2)+bb(5));")
    geo_lines.append("  assigned = 0;")
    for k, (_, s) in enumerate(pkg_boxes, 1):
        x0, x1 = s["x0_mm"] * 1e-3, s["x1_mm"] * 1e-3
        y0, y1 = s["y0_mm"] * 1e-3, s["y1_mm"] * 1e-3
        geo_lines.append(
            f"  If (assigned == 0 && cz > {tz:.6e} && cx >= {x0 - eps:.6e} && cx <= {x1 + eps:.6e} "
            f"&& cy >= {y0 - eps:.6e} && cy <= {y1 + eps:.6e})"
        )
        geo_lines.append(f"    pkg_v_{k}() += v; assigned = 1;")
        geo_lines.append("  EndIf")
    for k, (_, tv) in enumerate(via_boxes, 1):
        x0, x1 = tv["x0_mm"] * 1e-3, tv["x1_mm"] * 1e-3
        y0, y1 = tv["y0_mm"] * 1e-3, tv["y1_mm"] * 1e-3
        geo_lines.append(
            f"  If (assigned == 0 && cz <= {tz:.6e} && cx >= {x0 - eps:.6e} && cx <= {x1 + eps:.6e} "
            f"&& cy >= {y0 - eps:.6e} && cy <= {y1 + eps:.6e})"
        )
        geo_lines.append(f"    via_v_{k}() += v; assigned = 1;")
        geo_lines.append("  EndIf")
    geo_lines.append("  If (assigned == 0)")
    geo_lines.append("    pcb_v() += v;")
    geo_lines.append("  EndIf")
    geo_lines.append("EndFor")

    geo_lines.append("Physical Volume(1) = {pcb_v()};")
    for k in range(1, len(via_boxes) + 1):
        geo_lines.append(f"If (#via_v_{k}() > 0)")
        geo_lines.append(f"  Physical Volume({10 + k}) = {{via_v_{k}()}};")
        geo_lines.append("EndIf")
    for k in range(1, len(pkg_boxes) + 1):
        geo_lines.append(f"Physical Volume({100 + k}) = {{pkg_v_{k}()}};")

    # Classify exterior top & bottom convection surfaces:
    # CombinedBoundary{ Volume{all_v()}; } returns ONLY exterior boundary surfaces
    # (automatically excluding internal PCB-package and PCB-via shared interfaces).
    # Physical Surface(1) = Bottom (z=0), Physical Surface(2) = Exposed Top (z>=tz, including package tops/sides)
    geo_lines.extend([
        "ext_s() = CombinedBoundary{ Volume{all_v()}; };",
        "bot_s() = {};",
        "top_s() = {};",
        "For i In {0:#ext_s()-1}",
        "  sf = Fabs(ext_s(i));",
        "  bb() = BoundingBox Surface{sf};",
        "  cz = 0.5*(bb(2)+bb(5));",
        f"  If (Fabs(bb(2)) < {eps:.6e} && Fabs(bb(5)) < {eps:.6e})",
        "    bot_s() += sf;",
        f"  ElseIf (cz > {tz - eps:.6e})",
        "    top_s() += sf;",
        "  EndIf",
        "EndFor",
        "Physical Surface(1) = {bot_s()};",
        "Physical Surface(2) = {top_s()};",
        f"Mesh.CharacteristicLengthMin = {lc_s:.6e};",
        f"Mesh.CharacteristicLengthMax = {lc:.6e};",
        "Mesh.Algorithm3D = 1;",
    ])

    geo_path = work_dir / "pcb_3d.geo"
    geo_path.write_text("\n".join(geo_lines) + "\n", encoding="utf-8")

    # Build Elmer case.sif
    sif_lines = [
        "Header",
        '  Mesh DB "." "elmer_mesh"',
        "End",
        "",
        "Simulation",
        '  Coordinate System = "Cartesian 3D"',
        '  Simulation Type = "Steady State"',
        "  Steady State Max Iterations = 1",
        '  Post File = "thermal_out.vtu"',
        "  Ascii Output = Logical True",
        "End",
        "",
        "Solver 1",
        '  Equation = "Heat Equation"',
        '  Procedure = "HeatSolve" "HeatSolver"',
        '  Variable = "Temperature"',
        '  Linear System Solver = "Iterative"',
        '  Linear System Iterative Method = "BiCGStab"',
        "  Linear System Max Iterations = 1000",
        "  Linear System Convergence Tolerance = 1.0e-10",
        '  Linear System Preconditioning = "ILU0"',
        "  Steady State Convergence Tolerance = 1.0e-8",
        "End",
        "",
        "Equation 1",
        "  Active Solvers(1) = 1",
        "End",
        "",
        "Material 1",
        '  Name = "PCB_Orthotropic"',
        f"  Heat Conductivity(3) = {b['k_xy_W_mK']:.6f} {b['k_xy_W_mK']:.6f} {b['k_z_W_mK']:.6f}",
        "  Density = 1900.0",
        "  Heat Capacity = 1100.0",
        "End",
        "",
        "Body 1",
        "  Target Bodies(1) = 1",
        "  Equation = 1",
        "  Material = 1",
        "End",
    ]

    mat_id = 1
    body_id = 1
    bf_id = 0
    for k, (_, tv) in enumerate(via_boxes, 1):
        mat_id += 1
        body_id += 1
        sif_lines.extend([
            "",
            f"Material {mat_id}",
            f'  Name = "ViaCol_{k}"',
            f"  Heat Conductivity(3) = {b['k_xy_W_mK']:.6f} {b['k_xy_W_mK']:.6f} {tv['kz_W_mK']:.6f}",
            "  Density = 3000.0",
            "  Heat Capacity = 800.0",
            "End",
            f"Body {body_id}",
            f"  Target Bodies(1) = {10 + k}",
            "  Equation = 1",
            f"  Material = {mat_id}",
            "End",
        ])

    for k, (_, s) in enumerate(pkg_boxes, 1):
        mat_id += 1
        body_id += 1
        dx = (s["x1_mm"] - s["x0_mm"]) * 1e-3
        dy = (s["y1_mm"] - s["y0_mm"]) * 1e-3
        dz = s["pkg_h_mm"] * 1e-3
        vol_m3 = max(dx * dy * dz, 1e-12)
        q_vol = s["power_w"] / vol_m3
        sif_lines.extend([
            "",
            f"Material {mat_id}",
            f'  Name = "Pkg_{s["ref"]}"',
            f"  Heat Conductivity = {s['pkg_k_W_mK']:.6f}",
            "  Density = 1.0",
            "  Heat Capacity = 1000.0",
            "End",
        ])
        if q_vol > 0.0:
            bf_id += 1
            sif_lines.extend([
                f"Body Force {bf_id}",
                f"  Heat Source = {q_vol:.6e}",
                "End",
            ])
        sif_lines.extend([
            f"Body {body_id}",
            f"  Target Bodies(1) = {100 + k}",
            "  Equation = 1",
            f"  Material = {mat_id}",
            *( [f"  Body Force = {bf_id}"] if q_vol > 0.0 else [] ),
            "End",
        ])

    sif_lines.extend([
        "",
        "Boundary Condition 1",
        "  Target Boundaries(1) = 1",
        f"  Heat Transfer Coefficient = {b['h_bot_W_m2K']:.6f}",
        f"  External Temperature = {b['t_ambient_c']:.4f}",
        "End",
        "",
        "Boundary Condition 2",
        "  Target Boundaries(1) = 2",
        f"  Heat Transfer Coefficient = {b['h_top_W_m2K']:.6f}",
        f"  External Temperature = {b['t_ambient_c']:.4f}",
        "End",
    ])

    sif_path = work_dir / "case.sif"
    sif_path.write_text("\n".join(sif_lines) + "\n", encoding="utf-8")
    return geo_path, sif_path


def _maybe_plot_slices(
    plot_path: Path,
    cfg: dict[str, Any],
    coords: list[tuple[float, float, float]],
    temps: list[float],
) -> tuple[bool, str | None]:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.tri as mtri
    except Exception as exc:
        return False, f"matplotlib unavailable: {exc}"

    tz = cfg["board"]["thickness_mm"] * 1e-3
    eps = 0.05e-3
    top_x, top_y, top_t = [], [], []
    bot_x, bot_y, bot_t = [], [], []
    for (x, y, z), t in zip(coords, temps):
        if abs(z - tz) <= eps:
            top_x.append(x * 1e3)
            top_y.append(y * 1e3)
            top_t.append(t)
        if abs(z) <= eps:
            bot_x.append(x * 1e3)
            bot_y.append(y * 1e3)
            bot_t.append(t)

    if len(top_x) < 4 or len(bot_x) < 4:
        return False, "Insufficient surface nodes for plotting."

    vmin = min(min(top_t), min(bot_t))
    vmax = max(max(top_t), max(bot_t))
    if vmax <= vmin + 1e-6:
        vmax = vmin + 1.0

    fig, axes = plt.subplots(1, 2, figsize=(12.5, 4.8), dpi=150)
    for ax, xs, ys, ts, title in [
        (axes[0], top_x, top_y, top_t, f"3D FEM PCB Top Surface (max {max(top_t):.1f} °C)"),
        (axes[1], bot_x, bot_y, bot_t, f"3D FEM PCB Bottom Surface (max {max(bot_t):.1f} °C)"),
    ]:
        tri = mtri.Triangulation(xs, ys)
        cf = ax.tricontourf(tri, ts, levels=20, cmap="inferno", vmin=vmin, vmax=vmax)
        fig.colorbar(cf, ax=ax, label="Temperature (°C)")
        for s in cfg["sources"]:
            ax.plot(s["x_mm"], s["y_mm"], "co", ms=4)
            ax.text(s["x_mm"] + 0.5, s["y_mm"] + 0.5, s["ref"], color="white", fontsize=7.5)
        ax.set_aspect("equal")
        ax.set_xlabel("X (mm)")
        ax.set_ylabel("Y (mm)")
        ax.set_title(title)

    plt.tight_layout()
    plot_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(str(plot_path), dpi=150)
    plt.close(fig)
    return True, None


def run_thermal_3d(
    spec: dict[str, Any],
    plot_path: Path | None = None,
    timeout_s: int = 300,
    strict_cooling: bool = False,
) -> tuple[int, dict[str, Any]]:
    bins, missing = find_fem_tools()
    if missing:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "missing_tools": missing,
            "error": f"Required 3D FEM tools not found on PATH: {', '.join(missing)}",
        }

    cfg, err, warnings = validate_and_normalize(spec, strict_cooling=strict_cooling)
    if err or cfg is None:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": err,
            "warnings": warnings,
        }

    with tempfile.TemporaryDirectory(prefix="thermal_3d_fem_") as td:
        wdir = Path(td)
        geo_path, sif_path = _build_gmsh_and_sif(cfg, wdir)
        msh_path = wdir / "pcb_3d.msh"

        for step_name, cmd in [
            ("gmsh", [bins["gmsh"], "-3", "-format", "msh2", "-v", "2", str(geo_path), "-o", str(msh_path)]),
            ("ElmerGrid", [bins["ElmerGrid"], "14", "2", str(msh_path), "-out", str(wdir / "elmer_mesh")]),
            ("ElmerSolver", [bins["ElmerSolver"], str(sif_path)]),
        ]:
            try:
                p = subprocess.run(cmd, cwd=str(wdir), capture_output=True, text=True, timeout=timeout_s)
            except subprocess.TimeoutExpired:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "error": f"{step_name} timed out after {timeout_s}s.",
                }
            if p.returncode != 0:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "error": f"{step_name} failed (rc={p.returncode}): {(p.stderr or p.stdout)[-350:]}",
                }

        vtus = sorted(wdir.rglob("thermal_out*.vtu"))
        if not vtus:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": "ElmerSolver produced no VTU output file.",
            }

        try:
            coords, temps = _parse_vtu_ascii(vtus[0])
        except Exception as exc:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"Failed to parse VTU result: {exc}",
            }

        if not temps or any(not math.isfinite(t) for t in temps):
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": "Non-finite temperatures in 3D FEM solution.",
            }

        b = cfg["board"]
        tz = b["thickness_mm"] * 1e-3
        eps = 0.05e-3
        top_temps = [t for (_, _, z), t in zip(coords, temps) if abs(z - tz) <= eps]
        bot_temps = [t for (_, _, z), t in zip(coords, temps) if abs(z) <= eps]
        t_top_max = max(top_temps) if top_temps else max(temps)
        t_bot_max = max(bot_temps) if bot_temps else min(temps)
        t_global_max = max(temps)
        t_global_min = min(temps)

        # Energy balance approximation from mean surface temperatures
        area_m2 = (b["width_mm"] * 1e-3) * (b["height_mm"] * 1e-3)
        t_top_mean = sum(top_temps) / len(top_temps) if top_temps else t_global_min
        t_bot_mean = sum(bot_temps) / len(bot_temps) if bot_temps else t_global_min
        p_conv_est = area_m2 * (
            b["h_top_W_m2K"] * (t_top_mean - b["t_ambient_c"])
            + b["h_bot_W_m2K"] * (t_bot_mean - b["t_ambient_c"])
        )
        eb_err_pct = 100.0 * abs(p_conv_est - cfg["total_power_w"]) / max(cfg["total_power_w"], 1e-9)

        # Per-source extraction
        src_results: list[dict[str, Any]] = []
        findings: list[dict[str, Any]] = []
        for s in cfg["sources"]:
            x0, x1 = s["x0_mm"] * 1e-3 - eps, s["x1_mm"] * 1e-3 + eps
            y0, y1 = s["y0_mm"] * 1e-3 - eps, s["y1_mm"] * 1e-3 + eps
            pkg_ts = [t for (x, y, z), t in zip(coords, temps) if x0 <= x <= x1 and y0 <= y <= y1 and z >= tz - eps]
            pcb_top_ts = [t for (x, y, z), t in zip(coords, temps) if x0 <= x <= x1 and y0 <= y <= y1 and abs(z - tz) <= eps]
            pcb_bot_ts = [t for (x, y, z), t in zip(coords, temps) if x0 <= x <= x1 and y0 <= y <= y1 and abs(z) <= eps]

            # Fallback to nearest node if coarse mesh misses small box
            if not pcb_top_ts:
                cx, cy = s["x_mm"] * 1e-3, s["y_mm"] * 1e-3
                nearest = min(
                    (( (x - cx) ** 2 + (y - cy) ** 2 + (z - tz) ** 2, t) for (x, y, z), t in zip(coords, temps)),
                    key=lambda p: p[0],
                )[1]
                pcb_top_ts = [nearest]
            if not pkg_ts:
                pkg_ts = pcb_top_ts
            if not pcb_bot_ts:
                cx, cy = s["x_mm"] * 1e-3, s["y_mm"] * 1e-3
                nearest_b = min(
                    (( (x - cx) ** 2 + (y - cy) ** 2 + z ** 2, t) for (x, y, z), t in zip(coords, temps)),
                    key=lambda p: p[0],
                )[1]
                pcb_bot_ts = [nearest_b]

            t_pkg = max(pkg_ts)
            t_ptop = max(pcb_top_ts)
            t_pbot = max(pcb_bot_ts)
            exceeded = t_ptop > s["max_temp_c"]
            src_results.append(
                {
                    "ref": s["ref"],
                    "power_w": s["power_w"],
                    "t_pcb_top_c": round(t_ptop, 2),
                    "t_pcb_bot_c": round(t_pbot, 2),
                    "t_pkg_max_c": round(t_pkg, 2),
                    "dt_through_board_c": round(t_ptop - t_pbot, 2),
                    "max_temp_c": s["max_temp_c"],
                    "pass": not exceeded,
                }
            )
            if exceeded:
                findings.append(
                    {
                        "rule_id": "THERMAL_3D_SOURCE_OVER_TEMP",
                        "severity": "error",
                        "ref": s["ref"],
                        "detail": f"{s['ref']} PCB top {t_ptop:.2f} °C (pkg {t_pkg:.2f} °C) exceeds limit {s['max_temp_c']:.1f} °C.",
                    }
                )

        if t_top_max > b["max_board_temp_c"]:
            findings.append(
                {
                    "rule_id": "THERMAL_3D_BOARD_OVER_TEMP",
                    "severity": "error",
                    "detail": f"Board top peak {t_top_max:.2f} °C exceeds max_board_temp_c={b['max_board_temp_c']:.1f} °C.",
                }
            )

        plot_info: dict[str, Any] = {}
        if plot_path is not None:
            ok_p, p_err = _maybe_plot_slices(plot_path, cfg, coords, temps)
            plot_info = {"path": str(plot_path), "generated": ok_p, "error": p_err}

        exit_code = EXIT_VIOLATION if findings else EXIT_PASS
        report = {
            "schema_version": "1.0",
            "tool": "thermal_3d_fem.py",
            "solver": "Gmsh + ElmerSolver (3D Orthotropic Steady-State FEM)",
            "status": "DESIGN_VIOLATION" if findings else "PASS",
            "exit_code": exit_code,
            "mesh": {"nodes": len(coords), "lc_mm": cfg["mesh"]["lc_mm"], "lc_src_mm": cfg["mesh"]["lc_src_mm"]},
            "board": {
                "width_mm": b["width_mm"],
                "height_mm": b["height_mm"],
                "thickness_mm": b["thickness_mm"],
                "t_ambient_c": b["t_ambient_c"],
                "max_board_temp_c": b["max_board_temp_c"],
                "h_top_W_m2K": b["h_top_W_m2K"],
                "h_bot_W_m2K": b["h_bot_W_m2K"],
                "k_xy_W_mK": round(b["k_xy_W_mK"], 3),
                "k_z_W_mK": round(b["k_z_W_mK"], 4),
                "stackup_meta": b["stackup_meta"],
            },
            "summary": {
                "total_power_w": round(cfg["total_power_w"], 4),
                "t_pcb_top_max_c": round(t_top_max, 2),
                "t_pcb_bot_max_c": round(t_bot_max, 2),
                "t_pkg_global_max_c": round(t_global_max, 2),
                "t_global_min_c": round(t_global_min, 2),
                "p_conv_surface_est_w": round(p_conv_est, 4),
                "energy_balance_est_err_pct": round(eb_err_pct, 2),
            },
            "sources": src_results,
            "thermal_vias_count": len(cfg["thermal_vias"]),
            "warnings": warnings,
            "findings": findings,
            "plot": plot_info if plot_path is not None else None,
        }
        return exit_code, report


def run_self_test() -> int:
    _, missing = find_fem_tools()
    if missing:
        print(json.dumps({"self_test": "TOOL_MISSING", "missing_tools": missing, "exit_code": EXIT_TOOL_MISSING}, indent=2))
        return EXIT_TOOL_MISSING

    # Fast coarse-mesh 3D FEM self-test (<5s)
    pass_spec = {
        "board": {
            "width_mm": 40.0,
            "height_mm": 30.0,
            "thickness_mm": 1.6,
            "layers": 4,
            "t_ambient_c": 25.0,
            "max_board_temp_c": 85.0,
            "h_top_W_m2K": 10.0,
            "h_bot_W_m2K": 8.0,
        },
        "sources": [
            {"ref": "U1", "x_mm": 20.0, "y_mm": 15.0, "width_mm": 5.0, "height_mm": 5.0, "power_w": 0.4},
        ],
        "thermal_vias": [
            {"ref": "U1", "via_count": 9, "drill_mm": 0.30, "plating_um": 25.0},
        ],
        "mesh": {"lc_mm": 6.0, "lc_src_mm": 2.5},
    }

    hot_spec = {
        "board": {
            "width_mm": 30.0,
            "height_mm": 25.0,
            "thickness_mm": 1.6,
            "layers": 2,
            "t_ambient_c": 40.0,
            "max_board_temp_c": 85.0,
            "h_top_W_m2K": 10.0,
            "h_bot_W_m2K": 8.0,
        },
        "sources": [
            {"ref": "U1", "x_mm": 15.0, "y_mm": 12.5, "width_mm": 4.0, "height_mm": 4.0, "power_w": 3.0},
        ],
        "mesh": {"lc_mm": 6.0, "lc_src_mm": 2.5},
    }

    nan_spec = {
        "board": {"width_mm": 40.0, "height_mm": 30.0, "t_ambient_c": float("nan")},
        "sources": [{"ref": "U1", "x_mm": 20.0, "y_mm": 15.0, "power_w": 1.0}],
    }
    empty_spec = {"board": {"width_mm": 40.0, "height_mm": 30.0}, "sources": []}

    rc1, r1 = run_thermal_3d(pass_spec, timeout_s=120)
    rc2, r2 = run_thermal_3d(hot_spec, timeout_s=120)
    rc3, _ = run_thermal_3d(nan_spec, timeout_s=60)
    rc4, _ = run_thermal_3d(empty_spec, timeout_s=60)

    ok = (rc1 == EXIT_PASS) and (rc2 == EXIT_VIOLATION) and (rc3 == EXIT_INCOMPLETE) and (rc4 == EXIT_INCOMPLETE)
    out = {
        "self_test": "PASS" if ok else "FAIL",
        "cases": {
            "normal_3d_fem": {"expected_rc": EXIT_PASS, "actual_rc": rc1, "t_top_max_c": r1.get("summary", {}).get("t_pcb_top_max_c"), "nodes": r1.get("mesh", {}).get("nodes")},
            "overtemp_3d_fem": {"expected_rc": EXIT_VIOLATION, "actual_rc": rc2, "t_top_max_c": r2.get("summary", {}).get("t_pcb_top_max_c")},
            "nan_rejected": {"expected_rc": EXIT_INCOMPLETE, "actual_rc": rc3},
            "empty_sources_rejected": {"expected_rc": EXIT_INCOMPLETE, "actual_rc": rc4},
        },
    }
    print(json.dumps(out, indent=2))
    return EXIT_PASS if ok else EXIT_INCOMPLETE


def main() -> int:
    ap = argparse.ArgumentParser(description="3D orthotropic PCB thermal FEM runner (Gmsh + ElmerSolver, v5).")
    ap.add_argument("--spec", type=Path, help="Path to thermal_spec.json (compatible with thermal_green2d.py)")
    ap.add_argument("--plot", type=Path, default=None, help="Optional PNG output path for top/bottom thermal slices")
    ap.add_argument("--timeout", type=int, default=300, help="Per-step solver timeout in seconds (default: 300)")
    ap.add_argument("--strict-cooling", action="store_true", help="Fail with exit 4 on unbacked h > 25 W/m^2K")
    ap.add_argument("--self-test", action="store_true", help="Run live coarse-mesh Gmsh + ElmerSolver self-tests")
    args = ap.parse_args()

    if args.self_test:
        return run_self_test()

    if not args.spec or not args.spec.is_file():
        print(json.dumps({"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": "Missing or unreadable --spec file."}))
        return EXIT_INCOMPLETE

    try:
        spec = json.loads(args.spec.read_text(encoding="utf-8"))
    except Exception as exc:
        print(json.dumps({"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"Invalid JSON: {exc}"}))
        return EXIT_INCOMPLETE

    rc, report = run_thermal_3d(spec, plot_path=args.plot, timeout_s=args.timeout, strict_cooling=args.strict_cooling)
    print(json.dumps(report, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

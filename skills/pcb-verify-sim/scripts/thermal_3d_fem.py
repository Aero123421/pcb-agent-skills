#!/usr/bin/env python3
"""General-purpose 3D orthotropic PCB thermal FEM runner via Gmsh + ElmerSolver (v6.2.1).

Accepts the same JSON schema as thermal_green2d.py (board + sources) plus optional
3D extensions (`packages`, `thermal_vias`, `mesh`). Builds a conformal OpenCASCADE
3D tetrahedral mesh in Gmsh using BooleanDifference + BooleanFragments with exact
volume-containment classification and local Box refinement around heat sources,
solves steady-state anisotropic heat conduction with Robin convection boundaries in
ElmerSolver, parses all VTU pieces, gates BOTH board and package peak temperatures,
and enforces exact FEM boundary-integral energy conservation (<5% default).

Semantic exit codes:
    0 = PASS (all sources, packages, board surfaces, and energy balance within limits)
    1 = TOOL_MISSING (gmsh, ElmerGrid, or ElmerSolver not found)
    3 = DESIGN_VIOLATION (board or package/junction temperature limit exceeded)
    4 = VALIDATION_INCOMPLETE / SOLVER_ACCURACY_FAIL / INTERNAL_ERROR
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


def _load_pcbkit_sexpr():
    """3-tier import for pcbkit.sexpr."""
    try:
        from pcbkit import sexpr  # type: ignore
        return sexpr
    except ImportError:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        xdg_home = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
        candidates = [
            Path(os.environ["PCBX_CORE_DIR"]).expanduser() if os.environ.get("PCBX_CORE_DIR") else None,
            Path(__file__).resolve().parents[3] / "core",
            xdg_home / "pcb-agent-skills" / "core",
        ]
        for core_dir in candidates:
            if core_dir and (core_dir / "pcbkit" / "sexpr.py").is_file():
                s_core = str(core_dir.resolve())
                if s_core not in sys.path:
                    sys.path.insert(0, s_core)
                try:
                    from pcbkit import sexpr  # type: ignore
                    return sexpr
                except ImportError:
                    pass
    return None


def _extract_pcb_thermal_geometry(pcb_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Extract board outline, copper layer count, footprints, and thermal via counts from a .kicad_pcb."""
    if not pcb_path.is_file():
        return None, f"--pcb file not found: {pcb_path}"
    try:
        txt = pcb_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return None, f"Failed to read --pcb '{pcb_path}': {exc}"
    if "(kicad_pcb" not in txt:
        return None, f"Invalid .kicad_pcb file (missing '(kicad_pcb'): {pcb_path}"

    sexpr_mod = _load_pcbkit_sexpr()
    if sexpr_mod is None:
        return None, "pcbkit.sexpr unavailable to parse .kicad_pcb"
    try:
        trees = sexpr_mod.parse_sexpr_all(txt, strict=False)
        root = trees[0] if trees and isinstance(trees[0], list) else []
    except Exception as exc:
        return None, f"Failed to parse .kicad_pcb S-expressions: {exc}"

    cu_layers: list[str] = []
    stackup_cu_um: list[float] = []
    thickness_mm = 1.6
    edge_xs: list[float] = []
    edge_ys: list[float] = []
    vias: list[tuple[float, float]] = []
    footprints: dict[str, dict[str, Any]] = {}

    for child in root[1:]:
        if not isinstance(child, list) or not child:
            continue
        tag = str(child[0])
        if tag == "general":
            for gc in child[1:]:
                if isinstance(gc, list) and len(gc) >= 2 and str(gc[0]) == "thickness":
                    try:
                        thickness_mm = float(str(gc[1]))
                    except ValueError:
                        pass
        elif tag == "setup":
            for sc in child[1:]:
                if isinstance(sc, list) and sc and str(sc[0]) == "stackup":
                    for lyr_node in sc[1:]:
                        if isinstance(lyr_node, list) and len(lyr_node) >= 2 and str(lyr_node[0]) == "layer":
                            lname = str(lyr_node[1])
                            if lname.endswith(".Cu"):
                                for attr in lyr_node[2:]:
                                    if isinstance(attr, list) and len(attr) >= 2 and str(attr[0]) == "thickness":
                                        try:
                                            t_cu_mm = float(str(attr[1]))
                                            if math.isfinite(t_cu_mm) and t_cu_mm > 0.0:
                                                stackup_cu_um.append(t_cu_mm * 1000.0)
                                        except ValueError:
                                            pass
        elif tag == "layers":
            for lc in child[1:]:
                if isinstance(lc, list) and len(lc) >= 2:
                    lname = str(lc[1])
                    if lname.endswith(".Cu"):
                        cu_layers.append(lname)
        elif tag in ("gr_line", "gr_rect", "gr_arc", "gr_poly", "gr_circle"):
            lyr = ""
            pts_local: list[tuple[float, float]] = []
            c_center: tuple[float, float] | None = None
            c_end: tuple[float, float] | None = None
            for gc in child[1:]:
                if not isinstance(gc, list) or not gc:
                    continue
                gt = str(gc[0])
                if gt == "layer" and len(gc) >= 2:
                    lyr = str(gc[1])
                elif gt == "center" and len(gc) >= 3:
                    try:
                        c_center = (float(str(gc[1])), float(str(gc[2])))
                    except ValueError:
                        pass
                elif gt in ("start", "end", "mid") and len(gc) >= 3:
                    try:
                        pt_v = (float(str(gc[1])), float(str(gc[2])))
                        pts_local.append(pt_v)
                        if gt == "end":
                            c_end = pt_v
                    except ValueError:
                        pass
                elif gt == "pts":
                    for pt in gc[1:]:
                        if isinstance(pt, list) and len(pt) >= 3 and str(pt[0]) == "xy":
                            try:
                                pts_local.append((float(str(pt[1])), float(str(pt[2]))))
                            except ValueError:
                                pass
            if lyr == "Edge.Cuts":
                if tag == "gr_circle" and c_center is not None and c_end is not None:
                    rad_c = math.hypot(c_end[0] - c_center[0], c_end[1] - c_center[1])
                    edge_xs.extend([c_center[0] - rad_c, c_center[0] + rad_c])
                    edge_ys.extend([c_center[1] - rad_c, c_center[1] + rad_c])
                else:
                    for px, py in pts_local:
                        edge_xs.append(px)
                        edge_ys.append(py)
        elif tag == "via":
            for vc in child[1:]:
                if isinstance(vc, list) and len(vc) >= 3 and str(vc[0]) == "at":
                    try:
                        vias.append((float(str(vc[1])), float(str(vc[2]))))
                    except ValueError:
                        pass
        elif tag in ("footprint", "module"):
            fx = fy = frot = 0.0
            ref = ""
            fp_layer = "F.Cu"
            pad_xs: list[float] = []
            pad_ys: list[float] = []
            crtyd_xs: list[float] = []
            crtyd_ys: list[float] = []
            for fc in child[1:]:
                if not isinstance(fc, list) or not fc:
                    continue
                ft = str(fc[0])
                if ft == "layer" and len(fc) >= 2:
                    fp_layer = str(fc[1]).strip()
                elif ft == "at" and len(fc) >= 3:
                    try:
                        fx, fy = float(str(fc[1])), float(str(fc[2]))
                        if len(fc) >= 4:
                            frot = float(str(fc[3]))
                    except ValueError:
                        pass
                elif ft == "property" and len(fc) >= 3 and str(fc[1]) == "Reference":
                    ref = str(fc[2]).strip()
                elif ft == "fp_text" and len(fc) >= 3 and str(fc[1]) == "reference" and not ref:
                    ref = str(fc[2]).strip()
                elif ft in ("fp_line", "fp_rect", "fp_poly"):
                    flyr = ""
                    fpts: list[tuple[float, float]] = []
                    for pc in fc[1:]:
                        if isinstance(pc, list) and pc:
                            ptag = str(pc[0])
                            if ptag == "layer" and len(pc) >= 2:
                                flyr = str(pc[1])
                            elif ptag in ("start", "end") and len(pc) >= 3:
                                try:
                                    fpts.append((float(str(pc[1])), float(str(pc[2]))))
                                except ValueError:
                                    pass
                            elif ptag == "pts":
                                for q in pc[1:]:
                                    if isinstance(q, list) and len(q) >= 3 and str(q[0]) == "xy":
                                        try:
                                            fpts.append((float(str(q[1])), float(str(q[2]))))
                                        except ValueError:
                                            pass
                    if flyr in ("F.CrtYd", "B.CrtYd"):
                        rad = math.radians(-frot)
                        for px, py in fpts:
                            crtyd_xs.append(fx + px * math.cos(rad) - py * math.sin(rad))
                            crtyd_ys.append(fy + px * math.sin(rad) + py * math.cos(rad))
                elif ft == "pad":
                    px = py = 0.0
                    sx = sy = 1.0
                    for pc in fc[1:]:
                        if isinstance(pc, list) and len(pc) >= 3:
                            ptag = str(pc[0])
                            if ptag == "at":
                                try:
                                    px, py = float(str(pc[1])), float(str(pc[2]))
                                except ValueError:
                                    pass
                            elif ptag == "size":
                                try:
                                    sx, sy = float(str(pc[1])), float(str(pc[2]))
                                except ValueError:
                                    pass
                    rad = math.radians(-frot)
                    gx = fx + px * math.cos(rad) - py * math.sin(rad)
                    gy = fy + px * math.sin(rad) + py * math.cos(rad)
                    pad_xs.extend([gx - sx * 0.5, gx + sx * 0.5])
                    pad_ys.extend([gy - sy * 0.5, gy + sy * 0.5])
            if ref:
                if pad_xs and pad_ys:
                    x0_bb, x1_bb = min(pad_xs), max(pad_xs)
                    y0_bb, y1_bb = min(pad_ys), max(pad_ys)
                    w_mm = max(x1_bb - x0_bb, 1.0)
                    h_mm = max(y1_bb - y0_bb, 1.0)
                    cx_mm = 0.5 * (x0_bb + x1_bb)
                    cy_mm = 0.5 * (y0_bb + y1_bb)
                else:
                    w_mm, h_mm = 3.0, 3.0
                    x0_bb, x1_bb = fx - 1.5, fx + 1.5
                    y0_bb, y1_bb = fy - 1.5, fy + 1.5
                    cx_mm, cy_mm = fx, fy
                max_w_mm = max(w_mm, (max(crtyd_xs) - min(crtyd_xs)) if crtyd_xs else 0.0)
                max_h_mm = max(h_mm, (max(crtyd_ys) - min(crtyd_ys)) if crtyd_ys else 0.0)
                footprints[ref] = {
                    "ref": ref,
                    "layer": fp_layer,
                    "side": "bottom" if fp_layer.upper().startswith("B.") else "top",
                    "x_mm": cx_mm,
                    "y_mm": cy_mm,
                    "at_x_mm": fx,
                    "at_y_mm": fy,
                    "width_mm": w_mm,
                    "height_mm": h_mm,
                    "max_width_mm": max_w_mm,
                    "max_height_mm": max_h_mm,
                    "bbox": (x0_bb, y0_bb, x1_bb, y1_bb),
                }

    for fp in footprints.values():
        x0, y0, x1, y1 = fp["bbox"]
        margin = 0.5
        fp["via_count"] = sum(
            1 for vx, vy in vias if (x0 - margin) <= vx <= (x1 + margin) and (y0 - margin) <= vy <= (y1 + margin)
        )

    board_info: dict[str, Any] = {
        "thickness_mm": thickness_mm,
        "copper_layers_count": len(cu_layers) if cu_layers else None,
        "stackup_cu_um": stackup_cu_um if stackup_cu_um else None,
        "via_count_total": len(vias),
        "origin_x_mm": min(edge_xs) if edge_xs else 0.0,
        "origin_y_mm": min(edge_ys) if edge_ys else 0.0,
        "width_mm": (max(edge_xs) - min(edge_xs)) if edge_xs else None,
        "height_mm": (max(edge_ys) - min(edge_ys)) if edge_ys else None,
    }
    return {"board": board_info, "footprints": footprints, "vias": vias}, None


_STEFAN_BOLTZMANN = 5.670374419e-8


def _compute_enclosure_thermal_rise(
    enclosure: dict[str, Any] | None,
    total_power_w: float,
    t_amb_declared: float,
) -> tuple[float, float, dict[str, Any] | None, list[dict[str, Any]]]:
    """Compute multi-wall parallel enclosure resistance (internal film + conduction + external conv/rad) and DeltaT_enclosure."""
    if not isinstance(enclosure, dict) or not enclosure:
        return 0.0, t_amb_declared, None, []

    enc_findings: list[dict[str, Any]] = []
    has_ext_cool_ev = bool(enclosure.get("external_cooling_evidence") or enclosure.get("cooling_evidence"))
    has_mat_ev = bool(enclosure.get("material_evidence"))
    sealed_flag = enclosure.get("sealed", True) is not False

    def _cap_h_ext(h_val: float) -> float:
        if not has_ext_cool_ev and h_val > 25.0:
            enc_findings.append({
                "rule_id": "THERMAL_ENCLOSURE_PARAM_CLAMPED",
                "code": "THERMAL_ENCLOSURE_PARAM_CLAMPED",
                "severity": "warning",
                "param": "h_ext_W_m2K",
                "declared": round(h_val, 3),
                "clamped": 25.0,
                "detail": f"Enclosure h_ext={h_val:g} W/m^2K exceeds natural-convection cap (25.0) without cooling_evidence; clamped to 25.0.",
            })
            return 25.0
        return h_val

    def _cap_k_wall(k_val: float) -> float:
        if not has_mat_ev and k_val > 400.0:
            enc_findings.append({
                "rule_id": "THERMAL_ENCLOSURE_PARAM_CLAMPED",
                "code": "THERMAL_ENCLOSURE_PARAM_CLAMPED",
                "severity": "warning",
                "param": "wall_k_W_mK",
                "declared": round(k_val, 3),
                "clamped": 400.0,
                "detail": f"Enclosure wall_k={k_val:g} W/mK exceeds physical upper bound (400.0) without material_evidence; clamped to 400.0.",
            })
            return 400.0
        return k_val

    h_in_default = _finite_pos(enclosure.get("h_in_W_m2K", 4.0)) or 4.0
    if not has_ext_cool_ev and h_in_default > 12.0:
        h_in_default = 12.0
    emissivity = _finite(enclosure.get("emissivity", 0.85))
    emissivity = 0.85 if emissivity is None else min(max(float(emissivity), 0.0), 1.0)

    t_ext_raw = enclosure.get("t_ambient_ext_c", enclosure.get("external_ambient_c"))
    t_ext_val = _finite(t_ext_raw)
    if t_ext_val is None:
        t_ext = t_amb_declared
    elif t_ext_val < t_amb_declared - 1.0 and not has_ext_cool_ev:
        enc_findings.append({
            "rule_id": "THERMAL_ENCLOSURE_AMBIENT_CLAMPED",
            "code": "THERMAL_ENCLOSURE_AMBIENT_CLAMPED",
            "severity": "warning",
            "t_ambient_ext_declared_c": round(t_ext_val, 3),
            "t_ambient_c": round(t_amb_declared, 3),
            "detail": (
                f"Enclosure t_ambient_ext_c={t_ext_val:.2f} °C is below board t_ambient_c={t_amb_declared:.2f} °C "
                "without external_cooling_evidence; clamping t_ext to t_ambient_c."
            ),
        })
        t_ext = max(t_ext_val, t_amb_declared)
    else:
        t_ext = float(t_ext_val)

    raw_walls: list[dict[str, Any]] = []
    walls_in = enclosure.get("walls")
    if isinstance(walls_in, list) and walls_in:
        for idx, w in enumerate(walls_in):
            if not isinstance(w, dict):
                continue
            area_m2 = _finite_pos(w.get("area_m2"))
            if area_m2 is None:
                ww = _finite_pos(w.get("width_mm"))
                wh = _finite_pos(w.get("height_mm", w.get("length_mm")))
                if ww is not None and wh is not None:
                    area_m2 = (ww * 1e-3) * (wh * 1e-3)
            if area_m2 is None:
                continue
            h_i = _cap_h_ext(_finite_pos(w.get("h_W_m2K", w.get("h_ext_W_m2K", enclosure.get("h_ext_W_m2K", 8.0)))) or 8.0)
            h_in_i = _finite_pos(w.get("h_in_W_m2K", h_in_default)) or h_in_default
            if not has_ext_cool_ev and h_in_i > 12.0:
                h_in_i = 12.0
            t_i_mm = _finite(w.get("thickness_mm", enclosure.get("wall_thickness_mm", 2.0)))
            t_i_m = max(0.0, float(t_i_mm if t_i_mm is not None else 2.0)) * 1e-3
            k_i = _cap_k_wall(_finite_pos(w.get("k_W_mK", enclosure.get("wall_k_W_mK", 0.20))) or 0.20)
            raw_walls.append({"name": str(w.get("name", f"wall_{idx}")), "area_m2": area_m2, "t_m": t_i_m, "k_w": k_i, "h_conv": h_i, "h_in": h_in_i})
    elif enclosure.get("dimensions_mm") is not None:
        dims = enclosure["dimensions_mm"]
        lx = ly = lz = None
        if isinstance(dims, list) and len(dims) == 3:
            lx, ly, lz = _finite_pos(dims[0]), _finite_pos(dims[1]), _finite_pos(dims[2])
        elif isinstance(dims, dict):
            lx = _finite_pos(dims.get("width_mm", dims.get("x_mm")))
            ly = _finite_pos(dims.get("length_mm", dims.get("depth_mm", dims.get("y_mm"))))
            lz = _finite_pos(dims.get("height_mm", dims.get("z_mm")))
        if lx is not None and ly is not None and lz is not None:
            lx_m, ly_m, lz_m = lx * 1e-3, ly * 1e-3, lz * 1e-3
            t_m = max(0.0, float(_finite(enclosure.get("wall_thickness_mm", 2.0)) or 2.0)) * 1e-3
            k_w = _cap_k_wall(_finite_pos(enclosure.get("wall_k_W_mK", 0.20)) or 0.20)
            h_def = _cap_h_ext(_finite_pos(enclosure.get("h_ext_W_m2K", 8.0)) or 8.0)
            h_top_e = _cap_h_ext(_finite_pos(enclosure.get("h_top_W_m2K", h_def)) or h_def)
            h_bot_e = _cap_h_ext(_finite_pos(enclosure.get("h_bot_W_m2K", h_def * 0.7)) or (h_def * 0.7))
            h_side_e = _cap_h_ext(_finite_pos(enclosure.get("h_side_W_m2K", h_def)) or h_def)
            for fname, area_m2, h_i in (
                ("top", lx_m * ly_m, h_top_e),
                ("bottom", lx_m * ly_m, h_bot_e),
                ("side_x0", ly_m * lz_m, h_side_e),
                ("side_x1", ly_m * lz_m, h_side_e),
                ("side_y0", lx_m * lz_m, h_side_e),
                ("side_y1", lx_m * lz_m, h_side_e),
            ):
                if area_m2 > 0:
                    raw_walls.append({"name": fname, "area_m2": area_m2, "t_m": t_m, "k_w": k_w, "h_conv": h_i, "h_in": h_in_default})

    t_inf_k = t_ext + 273.15
    t_surf_k = t_inf_k + 10.0
    r_walls = 0.0
    h_rad = 0.0
    if raw_walls:
        total_area = sum(w["area_m2"] for w in raw_walls)
        for _ in range(5):
            h_rad = emissivity * _STEFAN_BOLTZMANN * (t_surf_k * t_surf_k + t_inf_k * t_inf_k) * (t_surf_k + t_inf_k)
            inv_r = 0.0
            r_list: list[tuple[float, float, float]] = []
            for w in raw_walls:
                a_i = w["area_m2"]
                r_in = 1.0 / (w["h_in"] * a_i)
                r_cond = w["t_m"] / (w["k_w"] * a_i)
                r_ext = 1.0 / ((w["h_conv"] + h_rad) * a_i)
                r_i = r_in + r_cond + r_ext
                inv_r += 1.0 / r_i
                r_list.append((a_i, r_ext, r_i))
            r_walls = (1.0 / inv_r) if inv_r > 0.0 else 0.0
            dt_est = total_power_w * r_walls
            if total_area > 0.0:
                surf_rise = sum(a_i * dt_est * (r_ext / r_i) for a_i, r_ext, r_i in r_list) / total_area
                t_surf_k = t_inf_k + max(0.0, surf_rise)

    vent_used = False
    vent_area_m2 = _finite_pos(enclosure.get("vent_area_m2"))
    if vent_area_m2 is None and _finite_pos(enclosure.get("vent_area_mm2")) is not None:
        vent_area_m2 = float(enclosure["vent_area_mm2"]) * 1e-6
    stack_h_m = _finite_pos(enclosure.get("stack_height_m"))
    if stack_h_m is None and _finite_pos(enclosure.get("stack_height_mm")) is not None:
        stack_h_m = float(enclosure["stack_height_mm"]) * 1e-3

    if not sealed_flag:
        if vent_area_m2 is not None and stack_h_m is not None:
            vent_used = True
        else:
            enc_findings.append({
                "rule_id": "THERMAL_VENT_EVIDENCE_MISSING",
                "code": "THERMAL_VENT_EVIDENCE_MISSING",
                "severity": "warning",
                "detail": (
                    "enclosure.sealed=false specified without valid vent_area_m2 (>0) and stack_height_m (>0) evidence; "
                    "falling back to conservative sealed enclosure resistance."
                ),
            })

    if not raw_walls:
        if not sealed_flag and not vent_used:
            return 0.0, t_amb_declared, {"sealed": False, "vent_evidence_missing": True, "delta_t_enclosure_c": 0.0}, enc_findings
        if not vent_used:
            return 0.0, t_amb_declared, None, enc_findings

    if vent_used and vent_area_m2 is not None and stack_h_m is not None:
        rho_cp = 1.16 * 1005.0
        c_d = _finite_pos(enclosure.get("discharge_coeff", 0.6)) or 0.6
        coeff = rho_cp * c_d * vent_area_m2 * math.sqrt(2.0 * 9.81 * stack_h_m / max(t_inf_k, 100.0))
        inv_rw = (1.0 / r_walls) if r_walls > 0.0 else 0.0
        hi_dt = (total_power_w * r_walls) if r_walls > 0.0 else max((total_power_w / max(coeff, 1e-12)) ** (2.0 / 3.0) * 2.0, 1.0)
        lo_dt = 0.0
        for _ in range(60):
            mid = 0.5 * (lo_dt + hi_dt)
            p_mid = coeff * (mid ** 1.5) + inv_rw * mid
            if p_mid < total_power_w:
                lo_dt = mid
            else:
                hi_dt = mid
        delta_t_enc = 0.5 * (lo_dt + hi_dt)
        r_enc_eff = (delta_t_enc / total_power_w) if total_power_w > 0.0 else r_walls
    else:
        r_enc_eff = r_walls
        delta_t_enc = total_power_w * r_walls

    t_amb_expected = t_ext + delta_t_enc
    t_amb_eff = max(t_amb_declared, t_amb_expected)

    enc_model = {
        "sealed": sealed_flag or (not vent_used),
        "vented_natural_draft": vent_used,
        "walls_count": len(raw_walls),
        "h_in_W_m2K": round(h_in_default, 3),
        "h_rad_W_m2K": round(h_rad, 3),
        "r_walls_c_per_w": round(r_walls, 4),
        "r_enclosure_c_per_w": round(r_enc_eff, 4),
        "t_ambient_ext_c": round(t_ext, 3),
        "delta_t_enclosure_c": round(delta_t_enc, 3),
        "t_ambient_effective_c": round(t_amb_eff, 3),
    }
    if t_amb_declared < t_amb_expected - 5.0:
        enc_findings.append({
            "rule_id": "SEALED_ENCLOSURE_AMBIENT_UNDERESTIMATED",
            "code": "SEALED_ENCLOSURE_AMBIENT_UNDERESTIMATED",
            "severity": "warning",
            "t_ambient_declared_c": round(t_amb_declared, 3),
            "t_ambient_ext_c": round(t_ext, 3),
            "delta_t_enclosure_c": round(delta_t_enc, 3),
            "t_ambient_effective_c": round(t_amb_eff, 3),
            "r_enclosure_c_per_w": round(r_enc_eff, 4),
            "detail": (
                f"Enclosure internal air rise +{delta_t_enc:.2f} °C (R_enc={r_enc_eff:.2f} °C/W, "
                f"h_in={h_in_default:.1f}, h_rad={h_rad:.2f} W/m^2K, P_total={total_power_w:.2f} W) "
                f"raises effective internal ambient to {t_amb_eff:.2f} °C "
                f"(vs declared t_ambient_c={t_amb_declared:.2f} °C); applying {t_amb_eff:.2f} °C in 3D FEM."
            ),
        })
    return delta_t_enc, t_amb_eff, enc_model, enc_findings


def _electrical_lower_bound_power_w(src: dict[str, Any]) -> tuple[float, str | None]:
    """Compute electrical lower-bound power dissipation P_min from I_rms^2*R_on, V_drop*I, or P_out*(1/eta - 1)."""
    p_bounds: list[tuple[float, str]] = []
    i_rms = _finite_pos(src.get("i_rms_a"))
    r_on = _finite_pos(src.get("r_on_ohm", src.get("rds_on_ohm", src.get("r_ohm"))))
    if i_rms is not None and r_on is not None:
        p_bounds.append((i_rms * i_rms * r_on, f"I_rms^2*R_on ({i_rms:g}^2*{r_on:g})"))

    v_drop = _finite_pos(src.get("v_drop_v"))
    i_a = _finite_pos(src.get("i_a", src.get("i_load_a", src.get("i_out_a"))))
    if v_drop is not None and i_a is not None:
        p_bounds.append((v_drop * i_a, f"V_drop*I ({v_drop:g}*{i_a:g})"))

    eff_raw = _finite_pos(src.get("efficiency"))
    p_out = _finite_pos(src.get("p_out_w"))
    if p_out is None:
        v_out = _finite_pos(src.get("v_out_v"))
        if v_out is not None and i_a is not None:
            p_out = v_out * i_a
    if eff_raw is not None and p_out is not None:
        eta = eff_raw / 100.0 if 1.0 < eff_raw < 100.0 else eff_raw
        if 0.0 < eta < 1.0:
            p_bounds.append((p_out * (1.0 / eta - 1.0), f"P_out*(1/eta-1) ({p_out:g}*(1/{eta:g}-1))"))

    if not p_bounds:
        return 0.0, None
    return max(p_bounds, key=lambda item: item[0])


EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "board": {
    "width_mm": 40,
    "height_mm": 30,
    "thickness_mm": 1.6,
    "layers": 2,
    "max_board_temp_c": 85
  },
  "sources": [{
    "ref": "R1", "power_w": 0.12,
    "x_mm": 20, "y_mm": 15,
    "width_mm": 3.2, "height_mm": 1.6
  }]
}"""


def _has_example_template_flag(obj: Any) -> bool:
    if isinstance(obj, dict):
        if obj.get("_example_template") is True:
            return True
        return any(_has_example_template_flag(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_example_template_flag(v) for v in obj)
    return False


def _emit_report(report: dict[str, Any], exit_code: int, out: Path | None = None) -> None:
    payload = _report_json(report, exit_code)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload + "\n", encoding="utf-8")
    print(payload)


def _report_json(report: dict[str, Any], exit_code: int) -> str:
    """Serialize a CLI report, preserving the gate's native result fields."""
    report = dict(report)
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    report["exit_code"] = exit_code
    report.setdefault("status", report.get("self_test", "ERROR" if exit_code else "PASS"))
    findings = report.setdefault("findings", [])
    if not findings and (exit_code or report.get("error")):
        findings = [{
            "code": report.get("reason", report.get("code", report["status"])),
            "detail": report.get("error") or report.get("detail") or report["status"],
        }]
        report["findings"] = findings
    report.setdefault("summary", {"finding_count": len(findings)})
    return json.dumps(report, indent=2)


EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_VIOLATION = 3
EXIT_INCOMPLETE = 4
EXIT_UNSOUND_TAMPER = 5

K_FR4_W_MK = 0.30
K_CU_W_MK = 385.0
K_PKG_DEFAULT_W_MK = 1.50
NATURAL_CONVECTION_WARN_LIMIT = 25.0
DEFAULT_MAX_ENERGY_ERR_PCT = 5.0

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


def _finite(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _finite_pos(val: Any) -> float | None:
    f = _finite(val)
    return f if (f is not None and f > 0.0) else None


def _finite_nonneg(val: Any) -> float | None:
    f = _finite(val)
    return f if (f is not None and f >= 0.0) else None


def _strict_int(val: Any) -> int | None:
    if isinstance(val, bool) or not isinstance(val, int):
        return None
    return val


def find_fem_tools() -> tuple[dict[str, str], list[str]]:
    bins: dict[str, str] = {}
    missing: list[str] = []
    for name in ("gmsh", "ElmerGrid", "ElmerSolver"):
        found = shutil.which(name)
        if found:
            bins[name] = found
        else:
            missing.append(name)
    return bins, missing


def compute_orthotropic_k(board: dict[str, Any]) -> tuple[float, float, float, dict[str, Any]]:
    """Compute effective in-plane k_xy, through-plane k_z, and k_cu from PCB stackup."""
    t_mm = _finite_pos(board.get("thickness_mm", 1.6))
    k_cu = _finite_pos(board.get("k_cu_W_mK", K_CU_W_MK))
    k_fr4 = _finite_pos(board.get("k_fr4_W_mK", K_FR4_W_MK))
    if t_mm is None or k_cu is None or k_fr4 is None:
        raise ValueError("thickness_mm, k_cu_W_mK, and k_fr4_W_mK must be finite positive.")
    t_m = t_mm * 1e-3

    has_kxy = "k_xy_W_mK" in board and board["k_xy_W_mK"] is not None
    has_kz = "k_z_W_mK" in board and board["k_z_W_mK"] is not None
    if has_kxy != has_kz:
        raise ValueError("Specify both k_xy_W_mK and k_z_W_mK together (not only one).")
    if has_kxy and has_kz:
        kxy = _finite_pos(board["k_xy_W_mK"])
        kz = _finite_pos(board["k_z_W_mK"])
        if kxy is None or kz is None:
            raise ValueError("k_xy_W_mK and k_z_W_mK must be finite positive.")
        return kxy, kz, k_cu, {"stackup_source": "explicit_orthotropic"}

    if "copper_layers" in board and board["copper_layers"] is not None:
        cu_layers = board["copper_layers"]
        if not isinstance(cu_layers, list) or not cu_layers:
            raise ValueError("board.copper_layers must be a non-empty list.")
        src_tag = "explicit_copper_layers"
        n_layers = len(cu_layers)
    else:
        n_layers = _strict_int(board.get("layers", 4))
        if n_layers is None or n_layers not in DEFAULT_STACKUPS:
            raise ValueError(f"Unsupported default layers={board.get('layers')!r}; pass integer 2/4/6 or explicit copper_layers.")
        cu_layers = DEFAULT_STACKUPS[n_layers]
        src_tag = f"default_{n_layers}L"

    cu_raw_m = 0.0
    cu_eff_m = 0.0
    r_z_sum = 0.0
    for idx, layer in enumerate(cu_layers):
        if not isinstance(layer, dict):
            raise ValueError(f"copper_layers[{idx}] must be an object.")
        t_um = _finite_nonneg(layer.get("thickness_um", 35.0))
        cov = _finite_nonneg(layer.get("coverage", 0.5))
        if t_um is None or cov is None or cov > 1.0:
            raise ValueError(f"Invalid copper_layers[{idx}]: thickness_um={layer.get('thickness_um')}, coverage={layer.get('coverage')}")
        t_cu = t_um * 1e-6
        cu_raw_m += t_cu
        cu_eff_m += t_cu * cov
        k_layer = max(k_cu * cov + k_fr4 * (1.0 - cov), k_fr4)
        r_z_sum += t_cu / k_layer

    if cu_raw_m > t_m + 1e-9:
        raise ValueError("Total copper thickness exceeds board thickness.")
    fr4_z_m = max(0.0, t_m - cu_raw_m)
    r_z_sum += fr4_z_m / k_fr4

    # Exact in-plane rule of mixtures: non-copper fraction of copper layers is FR4 resin
    fr4_eff_m = max(0.0, t_m - cu_eff_m)
    k_xy = (k_cu * cu_eff_m + k_fr4 * fr4_eff_m) / t_m
    k_z = t_m / max(r_z_sum, 1e-12)
    return k_xy, k_z, k_cu, {"stackup_source": src_tag, "layers": n_layers, "k_xy_W_mK": round(k_xy, 3), "k_z_W_mK": round(k_z, 4)}


def _boxes_overlap(a: dict[str, Any], b: dict[str, Any], margin: float = 1e-4) -> bool:
    return not (
        a["x1_mm"] <= b["x0_mm"] + margin
        or b["x1_mm"] <= a["x0_mm"] + margin
        or a["y1_mm"] <= b["y0_mm"] + margin
        or b["y1_mm"] <= a["y0_mm"] + margin
    )


def validate_and_normalize(
    spec: Any,
    strict_cooling: bool = False,
    pcb_geom: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    warnings: list[str] = []
    if _has_example_template_flag(spec):
        return None, "EXAMPLE_SPEC_UNMODIFIED: Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'.", warnings
    if not isinstance(spec, dict):
        return None, "Spec must be a JSON object with a 'board' object.", warnings
    if not isinstance(spec.get("board"), dict):
        if pcb_geom is not None:
            spec = dict(spec)
            spec["board"] = {}
        else:
            return None, "Spec must be a JSON object with a 'board' object.", warnings

    raw_sources = spec.get("sources")
    if not isinstance(raw_sources, list) or len(raw_sources) == 0:
        return None, "sources list is empty; refusing zero-source ambient-only fake PASS.", warnings

    b = dict(spec["board"])
    pre_violations: list[dict[str, Any]] = []
    pre_warnings: list[dict[str, Any]] = []
    pcb_ox = 0.0
    pcb_oy = 0.0
    if pcb_geom is not None:
        pb = pcb_geom["board"]
        pcb_ox = float(pb.get("origin_x_mm") or 0.0)
        pcb_oy = float(pb.get("origin_y_mm") or 0.0)
        # Cross-check explicit board dimensions & layer count against --pcb BEFORE filling blanks
        if b.get("width_mm") is not None and pb.get("width_mm"):
            sw = _finite_pos(b.get("width_mm"))
            if sw is not None and abs(sw - float(pb["width_mm"])) > 1.5:
                pre_violations.append({
                    "rule_id": "THERMAL_SPEC_PCB_MISMATCH",
                    "code": "THERMAL_SPEC_PCB_MISMATCH",
                    "severity": "error",
                    "field": "board.width_mm",
                    "spec_mm": round(sw, 3),
                    "pcb_mm": round(float(pb["width_mm"]), 3),
                    "detail": (
                        f"Spec board.width_mm ({sw:.2f} mm) disagrees with --pcb Edge.Cuts width "
                        f"({float(pb['width_mm']):.2f} mm) by > 1.5 mm."
                    ),
                })
        if b.get("height_mm") is not None and pb.get("height_mm"):
            sh = _finite_pos(b.get("height_mm"))
            if sh is not None and abs(sh - float(pb["height_mm"])) > 1.5:
                pre_violations.append({
                    "rule_id": "THERMAL_SPEC_PCB_MISMATCH",
                    "code": "THERMAL_SPEC_PCB_MISMATCH",
                    "severity": "error",
                    "field": "board.height_mm",
                    "spec_mm": round(sh, 3),
                    "pcb_mm": round(float(pb["height_mm"]), 3),
                    "detail": (
                        f"Spec board.height_mm ({sh:.2f} mm) disagrees with --pcb Edge.Cuts height "
                        f"({float(pb['height_mm']):.2f} mm) by > 1.5 mm."
                    ),
                })
        pcb_layers = pb.get("copper_layers_count")
        if pcb_layers:
            spec_layers = len(b["copper_layers"]) if isinstance(b.get("copper_layers"), list) else b.get("layers")
            if spec_layers is not None and not isinstance(spec_layers, bool):
                try:
                    if int(spec_layers) != int(pcb_layers):
                        pre_violations.append({
                            "rule_id": "THERMAL_SPEC_PCB_MISMATCH",
                            "code": "THERMAL_SPEC_PCB_MISMATCH",
                            "severity": "error",
                            "field": "board.layers",
                            "spec_layers": int(spec_layers),
                            "pcb_layers": int(pcb_layers),
                            "detail": (
                                f"Spec declares {int(spec_layers)} copper layers, disagreeing with "
                                f"--pcb ({int(pcb_layers)} copper layers)."
                            ),
                        })
                except (TypeError, ValueError):
                    pass

        if b.get("width_mm") is None and pb.get("width_mm"):
            b["width_mm"] = pb["width_mm"]
        if b.get("height_mm") is None and pb.get("height_mm"):
            b["height_mm"] = pb["height_mm"]
        if "thickness_mm" not in b and pb.get("thickness_mm"):
            b["thickness_mm"] = pb["thickness_mm"]
        if "layers" not in b and "copper_layers" not in b and pb.get("copper_layers_count") in DEFAULT_STACKUPS:
            b["layers"] = pb["copper_layers_count"]
    def _b_or_top(*keys: str, default: Any = None) -> Any:
        for k in keys:
            if k in b and b[k] is not None:
                return b[k]
        for k in keys:
            if k in spec and spec[k] is not None:
                return spec[k]
        return default

    spec_ox = float(_finite(b.get("origin_x_mm", 0.0)) or 0.0)
    spec_oy = float(_finite(b.get("origin_y_mm", 0.0)) or 0.0)
    lx = _finite_pos(b.get("width_mm"))
    ly = _finite_pos(b.get("height_mm"))
    t_mm = _finite_pos(b.get("thickness_mm", 1.6))
    h_conv_default = _b_or_top("h_conv_W_m2K", "h_conv_w_m2k")
    h_top_raw = _b_or_top("h_top_W_m2K", "h_top_w_m2k", "h_top", default=(h_conv_default if h_conv_default is not None else 10.0))
    h_bot_raw = _b_or_top("h_bot_W_m2K", "h_bot_w_m2k", "h_bot", default=(h_conv_default if h_conv_default is not None else 8.0))
    h_top = _finite_pos(h_top_raw)
    h_bot = _finite_pos(h_bot_raw)
    if None in (lx, ly, t_mm, h_top, h_bot):
        return None, "Board width_mm, height_mm, thickness_mm, h_top_W_m2K, h_bot_W_m2K must be finite positive.", warnings
    assert lx is not None and ly is not None and t_mm is not None and h_top is not None and h_bot is not None

    t_amb = _finite(_b_or_top("t_ambient_c", "ambient_c", "ambient_max_c", default=25.0))
    max_board_t = _finite_pos(_b_or_top("max_board_temp_c", "max_temp_c", default=85.0))
    max_pkg_t = _finite_pos(_b_or_top("max_pkg_temp_c", "t_j_max_c", "max_source_temp_c", default=max_board_t))
    if t_amb is None or max_board_t is None or max_pkg_t is None:
        return None, "t_ambient_c, max_board_temp_c, and max_pkg_temp_c/t_j_max_c must be finite numbers.", warnings

    raw_cooling = b.get("cooling")
    if raw_cooling is None:
        cooling: dict[str, Any] = {}
    elif isinstance(raw_cooling, dict):
        cooling = raw_cooling
    else:
        return None, "board.cooling must be a JSON object.", warnings
    c_mode = str(cooling.get("mode", "natural")).lower()
    has_decl = c_mode in ("forced_air", "heatsink", "conduction_chassis") and bool(str(cooling.get("justification", "")).strip())
    forced_airflow = bool(spec.get("forced_airflow", b.get("forced_airflow", False)))
    heatsink_attached = bool(spec.get("heatsink_attached", b.get("heatsink_attached", False)))
    has_active_cooling = has_decl or forced_airflow or heatsink_attached
    if (h_top > NATURAL_CONVECTION_WARN_LIMIT or h_bot > NATURAL_CONVECTION_WARN_LIMIT) and not has_decl:
        msg = (
            f"Unbacked high convection coefficient (h_top={h_top}, h_bot={h_bot} > {NATURAL_CONVECTION_WARN_LIMIT} W/m^2K) "
            "without explicit board.cooling {mode, justification}."
        )
        warnings.append(msg)
        if strict_cooling:
            return None, msg, warnings

    try:
        k_xy, k_z, k_cu, stack_meta = compute_orthotropic_k(b)
    except Exception as exc:
        return None, f"Invalid stackup: {exc}", warnings

    # With --pcb, constrain explicit k_xy_W_mK / k_z_W_mK to realistic stackup-derived upper bounds unless evidence provided
    if pcb_geom is not None and stack_meta.get("stackup_source") == "explicit_orthotropic" and not (b.get("k_evidence") or b.get("stackup_evidence")):
        pb = pcb_geom["board"]
        n_cu = int(pb.get("copper_layers_count") or 4)
        t_pcb_mm = float(pb.get("thickness_mm") or t_mm)
        stack_um = pb.get("stackup_cu_um")
        if isinstance(stack_um, list) and len(stack_um) >= 1:
            cu_max_mm = sum(float(u) for u in stack_um) * 1e-3
        else:
            cu_max_mm = n_cu * 0.070
        cu_max_mm = min(cu_max_mm, t_pcb_mm)
        k_xy_upper = 1.25 * (K_CU_W_MK * cu_max_mm + K_FR4_W_MK * max(0.0, t_pcb_mm - cu_max_mm)) / max(t_pcb_mm, 1e-6)
        r_z_100 = (max(0.0, t_pcb_mm - cu_max_mm) / K_FR4_W_MK) + (cu_max_mm / K_CU_W_MK)
        k_z_100 = t_pcb_mm / max(r_z_100, 1e-9)
        k_z_upper = max(3.0, 5.0 * k_z_100)
        if k_xy > k_xy_upper:
            pre_violations.append({
                "rule_id": "THERMAL_SPEC_PCB_MISMATCH",
                "code": "THERMAL_SPEC_PCB_MISMATCH",
                "severity": "error",
                "field": "board.k_xy_W_mK",
                "spec_k_xy_W_mK": round(k_xy, 3),
                "pcb_upper_bound_W_mK": round(k_xy_upper, 3),
                "detail": (
                    f"Explicit k_xy_W_mK={k_xy:.2f} W/mK exceeds realistic stackup upper bound "
                    f"{k_xy_upper:.2f} W/mK for {n_cu}-layer {t_pcb_mm:.2f} mm PCB without stackup_evidence."
                ),
            })
        if k_z > k_z_upper:
            pre_violations.append({
                "rule_id": "THERMAL_SPEC_PCB_MISMATCH",
                "code": "THERMAL_SPEC_PCB_MISMATCH",
                "severity": "error",
                "field": "board.k_z_W_mK",
                "spec_k_z_W_mK": round(k_z, 3),
                "pcb_upper_bound_W_mK": round(k_z_upper, 3),
                "detail": (
                    f"Explicit k_z_W_mK={k_z:.2f} W/mK exceeds realistic stackup upper bound "
                    f"{k_z_upper:.2f} W/mK for {n_cu}-layer {t_pcb_mm:.2f} mm PCB without stackup_evidence."
                ),
            })

    # Optional package overrides keyed by ref
    raw_pkgs = spec.get("packages")
    if raw_pkgs is not None and not isinstance(raw_pkgs, list):
        return None, "packages must be a list when specified.", warnings
    pkg_overrides: dict[str, dict[str, Any]] = {}
    for idx_p, p in enumerate(raw_pkgs or []):
        if not isinstance(p, dict):
            return None, f"packages[{idx_p}] must be an object.", warnings
        if p.get("ref"):
            pkg_overrides[str(p["ref"])] = p

    sources: list[dict[str, Any]] = []
    total_p = 0.0
    pcb_fps = (pcb_geom or {}).get("footprints") or {}

    for idx, s in enumerate(raw_sources):
        if not isinstance(s, dict):
            return None, f"sources[{idx}] must be an object.", warnings
        raw_ref = str(s.get("ref", f"SRC_{idx}"))
        ref = re.sub(r"[^A-Za-z0-9_.-]", "_", raw_ref)[:32]
        fp_match = pcb_fps.get(raw_ref) if pcb_geom is not None else None
        if pcb_geom is not None:
            if fp_match is None:
                pre_violations.append({
                    "rule_id": "THERMAL_SPEC_PCB_MISMATCH",
                    "code": "THERMAL_SPEC_PCB_MISMATCH",
                    "severity": "error",
                    "ref": raw_ref,
                    "detail": f"Heat source '{raw_ref}' declared in thermal spec does not exist in --pcb.",
                })
            else:
                exp_x_local = fp_match["x_mm"] - pcb_ox
                exp_y_local = fp_match["y_mm"] - pcb_oy
                if s.get("x_mm") is not None and s.get("y_mm") is not None:
                    sx_raw = _finite(s.get("x_mm"))
                    sy_raw = _finite(s.get("y_mm"))
                    if sx_raw is not None and sy_raw is not None:
                        sx_loc = sx_raw - spec_ox
                        sy_loc = sy_raw - spec_oy
                        d_err = math.hypot(sx_loc - exp_x_local, sy_loc - exp_y_local)
                        if d_err > 2.0:
                            pre_violations.append({
                                "rule_id": "THERMAL_SPEC_PCB_MISMATCH",
                                "code": "THERMAL_SPEC_PCB_MISMATCH",
                                "severity": "error",
                                "ref": raw_ref,
                                "spec_xy_mm": [round(sx_loc, 3), round(sy_loc, 3)],
                                "pcb_xy_mm": [round(exp_x_local, 3), round(exp_y_local, 3)],
                                "offset_mm": round(d_err, 3),
                                "detail": (
                                    f"Heat source '{raw_ref}' spec coordinates ({sx_loc:.2f}, {sy_loc:.2f}) mm disagree "
                                    f"with --pcb footprint ({exp_x_local:.2f}, {exp_y_local:.2f}) mm by {d_err:.2f} mm (> 2.0 mm)."
                                ),
                            })
                decl_vias = s.get("via_count", s.get("thermal_via_count"))
                if decl_vias is not None and not isinstance(decl_vias, bool):
                    try:
                        dv = int(decl_vias)
                        av = int(fp_match["via_count"])
                        if dv > 0 and (av == 0 or dv >= 2 * av):
                            pre_violations.append({
                                "rule_id": "THERMAL_SPEC_PCB_MISMATCH",
                                "code": "THERMAL_SPEC_PCB_MISMATCH",
                                "severity": "error",
                                "ref": raw_ref,
                                "declared_via_count": dv,
                                "pcb_via_count": av,
                                "detail": (
                                    f"Heat source '{raw_ref}' claims {dv} thermal vias, >= 2x the {av} via(s) "
                                    "actually found under this footprint in --pcb."
                                ),
                            })
                    except (TypeError, ValueError):
                        pass

        p_w = _finite_nonneg(s.get("power_w", s.get("pkg_power_w", -1.0)))
        if p_w is not None:
            p_min_elec, p_min_expr = _electrical_lower_bound_power_w(s)
            if p_min_elec > 0.0 and p_w < 0.85 * p_min_elec:
                pre_violations.append({
                    "rule_id": "THERMAL_POWER_UNDERSTATED",
                    "code": "THERMAL_POWER_UNDERSTATED",
                    "severity": "error",
                    "ref": raw_ref,
                    "declared_power_w": round(p_w, 5),
                    "electrical_min_power_w": round(p_min_elec, 5),
                    "formula": p_min_expr,
                    "detail": (
                        f"Heat source '{raw_ref}' declared power_w={p_w:.4f} W is < 85% of electrical lower bound "
                        f"P_min={p_min_elec:.4f} W ({p_min_expr})."
                    ),
                })

        if s.get("x_mm") is not None:
            x_mm_raw = _finite(s.get("x_mm"))
            x_mm = (x_mm_raw - spec_ox) if x_mm_raw is not None else None
        elif fp_match is not None:
            x_mm = float(fp_match["x_mm"] - pcb_ox)
        else:
            x_mm = None
        if s.get("y_mm") is not None:
            y_mm_raw = _finite(s.get("y_mm"))
            y_mm = (y_mm_raw - spec_oy) if y_mm_raw is not None else None
        elif fp_match is not None:
            y_mm = float(fp_match["y_mm"] - pcb_oy)
        else:
            y_mm = None

        max_t = _finite_pos(s.get("max_temp_c", s.get("t_j_max_c", max_pkg_t)))
        has_explicit_size = False
        if "width_mm" in s or "height_mm" in s:
            w_mm = _finite_pos(s.get("width_mm"))
            d_mm = _finite_pos(s.get("height_mm"))
            has_explicit_size = True
        elif "w_mm" in s or "h_mm" in s:
            w_mm = _finite_pos(s.get("w_mm"))
            d_mm = _finite_pos(s.get("h_mm"))
            has_explicit_size = True
        elif "r0_mm" in s:
            r0 = _finite_pos(s["r0_mm"])
            w_mm = d_mm = (r0 * math.sqrt(math.pi)) if r0 is not None else None
            if fp_match is not None and r0 is not None:
                fp_span = max(float(fp_match.get("max_width_mm", fp_match["width_mm"])), float(fp_match.get("max_height_mm", fp_match["height_mm"])), 1.0)
                if 2.0 * r0 > 1.25 * fp_span + 1e-6:
                    pre_violations.append({
                        "rule_id": "THERMAL_SPEC_PCB_MISMATCH",
                        "code": "THERMAL_SPEC_PCB_MISMATCH",
                        "severity": "error",
                        "ref": raw_ref,
                        "field": "r0_mm",
                        "spec_diam_mm": round(2.0 * r0, 3),
                        "pcb_bbox_max_mm": round(fp_span, 3),
                        "detail": (
                            f"Heat source '{raw_ref}' diameter 2*r0={2.0*r0:.2f} mm exceeds --pcb footprint "
                            f"span {fp_span:.2f} mm by > 25%."
                        ),
                    })
        elif fp_match is not None:
            w_mm = max(float(fp_match["width_mm"]), 0.5)
            d_mm = max(float(fp_match["height_mm"]), 0.5)
        else:
            w_mm, d_mm = 4.0, 4.0
        if has_explicit_size and fp_match is not None and w_mm is not None and d_mm is not None:
            fp_w_lim = max(float(fp_match.get("max_width_mm", fp_match["width_mm"])), 1.0)
            fp_h_lim = max(float(fp_match.get("max_height_mm", fp_match["height_mm"])), 1.0)
            if w_mm > 1.25 * fp_w_lim + 1e-6 or d_mm > 1.25 * fp_h_lim + 1e-6:
                pre_violations.append({
                    "rule_id": "THERMAL_SPEC_PCB_MISMATCH",
                    "code": "THERMAL_SPEC_PCB_MISMATCH",
                    "severity": "error",
                    "ref": raw_ref,
                    "field": "width_mm/height_mm",
                    "spec_size_mm": [round(w_mm, 3), round(d_mm, 3)],
                    "pcb_size_mm": [round(fp_w_lim, 3), round(fp_h_lim, 3)],
                    "detail": (
                        f"Heat source '{raw_ref}' size ({w_mm:.2f}x{d_mm:.2f} mm) exceeds --pcb footprint "
                        f"({fp_w_lim:.2f}x{fp_h_lim:.2f} mm) by > 25%."
                    ),
                })
        po = pkg_overrides.get(ref, {})
        pkg_h_mm = _finite_pos(s.get("pkg_height_mm", po.get("height_mm", 1.0)))
        pkg_k = _finite_pos(s.get("pkg_k_W_mK", po.get("k_W_mK", K_PKG_DEFAULT_W_MK)))
        raw_tjc = s.get("pkg_theta_jc", po.get("pkg_theta_jc", po.get("theta_jc_c_per_w", po.get("theta_jc"))))
        pkg_theta_jc = _finite_nonneg(raw_tjc) if raw_tjc is not None else 0.0
        if raw_tjc is not None and pkg_theta_jc is None:
            return None, f"Invalid pkg_theta_jc in source {ref}.", warnings

        if None in (p_w, x_mm, y_mm, max_t, w_mm, d_mm, pkg_h_mm, pkg_k):
            return None, f"Invalid or non-finite numeric parameter in source {ref}.", warnings
        assert p_w is not None and x_mm is not None and y_mm is not None
        assert max_t is not None and w_mm is not None and d_mm is not None and pkg_h_mm is not None and pkg_k is not None

        if x_mm < 0.0 or x_mm > lx or y_mm < 0.0 or y_mm > ly:
            return None, f"Source {ref} center ({x_mm}, {y_mm}) is outside board [0..{lx}] x [0..{ly}].", warnings
        x0 = x_mm - w_mm / 2.0
        x1 = x_mm + w_mm / 2.0
        y0 = y_mm - d_mm / 2.0
        y1 = y_mm + d_mm / 2.0
        if x0 < -1e-6 or x1 > lx + 1e-6 or y0 < -1e-6 or y1 > ly + 1e-6:
            return None, f"Source {ref} footprint [{x0:.2f}..{x1:.2f}] x [{y0:.2f}..{y1:.2f}] extends outside board [0..{lx}] x [0..{ly}].", warnings
        # Keep tiny inset from board edge for clean OpenCASCADE boolean conformal faces
        x0 = max(0.05, x0)
        x1 = min(lx - 0.05, x1)
        y0 = max(0.05, y0)
        y1 = min(ly - 0.05, y1)
        if x1 - x0 < 0.2 or y1 - y0 < 0.2:
            return None, f"Source {ref} footprint dimension below 0.2 mm.", warnings
        vol_m3 = (x1 - x0) * (y1 - y0) * pkg_h_mm * 1e-9
        if vol_m3 < 1e-13:
            return None, f"Source {ref} package volume ({vol_m3:.3e} m^3) is too small to resolve in 3D FEM.", warnings

        raw_side = str(s.get("side", po.get("side", "")) or "").strip().lower()
        raw_layer = str(s.get("layer", po.get("layer", "")) or "").strip()
        spec_side: str | None = None
        if raw_side in ("bottom", "bot", "b", "back"):
            spec_side = "bottom"
        elif raw_side in ("top", "t", "front"):
            spec_side = "top"
        elif raw_layer:
            spec_side = "bottom" if raw_layer.upper().startswith("B.") else "top"
        pcb_side = str(fp_match.get("side", "top")) if fp_match is not None else None
        if pcb_side is not None and spec_side is not None and spec_side != pcb_side:
            pre_violations.append({
                "rule_id": "THERMAL_SPEC_PCB_MISMATCH",
                "code": "THERMAL_SPEC_PCB_MISMATCH",
                "severity": "error",
                "ref": raw_ref,
                "field": "side",
                "spec_side": spec_side,
                "pcb_side": pcb_side,
                "detail": f"Heat source '{raw_ref}' spec side '{spec_side}' disagrees with --pcb footprint side '{pcb_side}'.",
            })
        side = pcb_side if pcb_side is not None else (spec_side or "top")

        total_p += p_w
        sources.append(
            {
                "ref": ref,
                "side": side,
                "x_mm": x_mm,
                "y_mm": y_mm,
                "x0_mm": x0,
                "x1_mm": x1,
                "y0_mm": y0,
                "y1_mm": y1,
                "pkg_h_mm": pkg_h_mm,
                "pkg_k_W_mK": pkg_k,
                "pkg_theta_jc": float(pkg_theta_jc or 0.0),
                "power_w": p_w,
                "max_temp_c": max_t,
            }
        )

    if total_p <= 0.0:
        return None, "Total dissipated power across sources is 0 W; refusing zero-power fake PASS.", warnings

    for i in range(len(sources)):
        for j in range(i + 1, len(sources)):
            if sources[i].get("side", "top") == sources[j].get("side", "top") and _boxes_overlap(sources[i], sources[j]):
                return None, f"Overlapping heat source footprints ({sources[i]['ref']} and {sources[j]['ref']}); separate footprints so total power is conserved.", warnings

    # Optional thermal via columns (each creates an orthotropic high-kz zone through board)
    raw_vias = spec.get("thermal_vias")
    if raw_vias is not None and not isinstance(raw_vias, list):
        return None, "thermal_vias must be a list when specified.", warnings
    vias: list[dict[str, Any]] = []
    src_by_ref = {s["ref"]: s for s in sources}
    board_area_mm2 = lx * ly
    for idx, tv in enumerate(raw_vias or []):
        if not isinstance(tv, dict):
            return None, f"thermal_vias[{idx}] must be an object.", warnings
        ref = str(tv.get("ref", ""))
        base_s = src_by_ref.get(ref)
        fp_tv = pcb_fps.get(ref) if (pcb_geom is not None and ref) else None
        vx = _finite(tv.get("x_mm", base_s["x_mm"] if base_s else None))
        vy = _finite(tv.get("y_mm", base_s["y_mm"] if base_s else None))
        if "x_mm" in tv and vx is not None:
            vx = vx - spec_ox
        if "y_mm" in tv and vy is not None:
            vy = vy - spec_oy
        if "width_mm" in tv or "height_mm" in tv:
            vw = _finite_pos(tv.get("width_mm"))
            vd = _finite_pos(tv.get("height_mm"))
        elif "radius_mm" in tv:
            rad = _finite_pos(tv.get("radius_mm"))
            vw = vd = (2.0 * rad) if rad is not None else None
        else:
            vw = _finite_pos((base_s["x1_mm"] - base_s["x0_mm"]) if base_s else 3.0)
            vd = _finite_pos((base_s["y1_mm"] - base_s["y0_mm"]) if base_s else 3.0)
        has_explicit_n = ("via_count" in tv) or ("count" in tv)
        if has_explicit_n:
            n_via = _strict_int(tv.get("via_count", tv.get("count")))
        elif fp_tv is not None:
            n_via = max(int(fp_tv["via_count"]), 0)
            if n_via == 0:
                continue
        else:
            n_via = 9
        if fp_tv is not None and has_explicit_n and n_via is not None:
            av = int(fp_tv["via_count"])
            if n_via > 0 and (av == 0 or n_via >= 2 * av):
                pre_violations.append({
                    "rule_id": "THERMAL_SPEC_PCB_MISMATCH",
                    "code": "THERMAL_SPEC_PCB_MISMATCH",
                    "severity": "error",
                    "ref": ref,
                    "declared_via_count": n_via,
                    "pcb_via_count": av,
                    "detail": (
                        f"thermal_vias[{idx}] for '{ref}' claims {n_via} vias, >= 2x the {av} via(s) "
                        "actually found under this footprint in --pcb."
                    ),
                })
        drill_mm = _finite_pos(tv.get("drill_mm", 0.30))
        plat_um = _finite_pos(tv.get("plating_um", 25.0))
        if None in (vx, vy, vw, vd, drill_mm, plat_um) or n_via is None or n_via < 1:
            return None, f"Invalid thermal_vias[{idx}] parameters.", warnings
        assert vx is not None and vy is not None and vw is not None and vd is not None and drill_mm is not None and plat_um is not None
        if vx < 0.0 or vx > lx or vy < 0.0 or vy > ly:
            return None, f"thermal_vias[{idx}] center ({vx}, {vy}) is outside board [0..{lx}] x [0..{ly}].", warnings
        vx0 = vx - vw / 2.0
        vx1 = vx + vw / 2.0
        vy0 = vy - vd / 2.0
        vy1 = vy + vd / 2.0
        if vx0 < -1e-6 or vx1 > lx + 1e-6 or vy0 < -1e-6 or vy1 > ly + 1e-6:
            return None, f"thermal_vias[{idx}] extends outside board [0..{lx}] x [0..{ly}].", warnings
        vx0 = max(0.1, vx0)
        vx1 = min(lx - 0.1, vx1)
        vy0 = max(0.1, vy0)
        vy1 = min(ly - 0.1, vy1)
        if vx1 - vx0 < 0.2 or vy1 - vy0 < 0.2:
            return None, f"thermal_vias[{idx}] region smaller than 0.2 mm.", warnings
        via_area_mm2 = (vx1 - vx0) * (vy1 - vy0)
        if via_area_mm2 >= 0.90 * board_area_mm2:
            return None, f"thermal_vias[{idx}] covers >=90% of board area; use board copper_layers instead.", warnings
        area_col_m2 = via_area_mm2 * 1e-6
        t_pl_m = plat_um * 1e-6
        d_m = drill_mm * 1e-3
        cu_area_m2 = n_via * math.pi * (d_m + t_pl_m) * t_pl_m
        fill_frac = min(cu_area_m2 / area_col_m2, 0.5)
        kz_via = k_z * (1.0 - fill_frac) + k_cu * fill_frac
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

    for i in range(len(vias)):
        for j in range(i + 1, len(vias)):
            if _boxes_overlap(vias[i], vias[j]):
                return None, f"Overlapping thermal_vias columns ({vias[i]['id']} and {vias[j]['id']}).", warnings

    raw_mesh = spec.get("mesh")
    if raw_mesh is None:
        mesh_cfg: dict[str, Any] = {}
    elif isinstance(raw_mesh, dict):
        mesh_cfg = raw_mesh
    else:
        return None, "mesh must be a JSON object.", warnings
    default_lc = max(min(lx, ly) / 14.0, 2.5)
    lc_mm = _finite_pos(mesh_cfg.get("lc_mm", default_lc))
    lc_src_mm = _finite_pos(mesh_cfg.get("lc_src_mm", mesh_cfg.get("lc_source_mm", max(default_lc * 0.45, 1.0))))
    if lc_mm is None or lc_src_mm is None:
        return None, "mesh.lc_mm and mesh.lc_src_mm must be finite positive.", warnings
    lc_upper_reject = max(min(lx, ly), 25.0)
    if lc_mm > lc_upper_reject:
        return None, f"mesh.lc_mm={lc_mm:g} mm exceeds maximum allowed coarseness ({lc_upper_reject:.1f} mm).", warnings
    lc_upper_cap = max(min(lx, ly) / 2.5, 10.0)
    if lc_mm > lc_upper_cap:
        warnings.append(f"mesh.lc_mm={lc_mm:g} mm capped to {lc_upper_cap:.2f} mm for numerical fidelity.")
        lc_mm = lc_upper_cap
    conv_check_enabled = bool(spec.get("mesh_convergence_check", mesh_cfg.get("convergence_check", True)))

    # Multi-wall parallel enclosure resistance & effective internal ambient
    enc_cfg = spec.get("enclosure") if isinstance(spec.get("enclosure"), dict) else b.get("enclosure")
    delta_t_enc, t_amb_eff, enc_model, enc_findings = _compute_enclosure_thermal_rise(enc_cfg, total_p, t_amb)
    for ef in enc_findings:
        pre_warnings.append(ef)
        warnings.append(ef.get("detail") or str(ef))

    return {
        "board": {
            "width_mm": lx,
            "height_mm": ly,
            "thickness_mm": t_mm,
            "h_top_W_m2K": h_top,
            "h_bot_W_m2K": h_bot,
            "has_active_cooling": has_active_cooling,
            "forced_airflow": forced_airflow,
            "heatsink_attached": heatsink_attached,
            "t_ambient_declared_c": t_amb,
            "t_ambient_c": t_amb_eff,
            "delta_t_enclosure_c": delta_t_enc,
            "enclosure_model": enc_model,
            "max_board_temp_c": max_board_t,
            "max_pkg_temp_c": max_pkg_t,
            "k_xy_W_mK": k_xy,
            "k_z_W_mK": k_z,
            "stackup_meta": stack_meta,
        },
        "sources": sources,
        "thermal_vias": vias,
        "mesh": {"lc_mm": lc_mm, "lc_src_mm": min(lc_src_mm, lc_mm), "convergence_check": conv_check_enabled},
        "total_power_w": total_p,
        "pre_violations": pre_violations,
        "pre_warnings": pre_warnings,
    }, None, warnings


def _parse_vtu_ascii(vtu_path: Path) -> tuple[list[tuple[float, float, float]], list[float]]:
    """Parse ALL <Piece> blocks of an Elmer ASCII VTU file for 3D node coords and exact Temperature scalar."""
    tree = ET.parse(str(vtu_path))
    root = tree.getroot()
    pieces = root.findall(".//Piece")
    if not pieces:
        raise ValueError("Invalid VTU: missing <Piece>.")

    coords: list[tuple[float, float, float]] = []
    temps: list[float] = []

    for p_idx, piece in enumerate(pieces):
        pts_da = piece.find(".//Points/DataArray")
        if pts_da is None or not pts_da.text:
            raise ValueError(f"Invalid VTU Piece[{p_idx}]: missing Points DataArray.")
        if (pts_da.attrib.get("format") or "ascii").lower() != "ascii":
            raise ValueError(f"Unsupported non-ASCII VTU format in Piece[{p_idx}].")
        raw_pts = [float(x) for x in pts_da.text.split()]
        if len(raw_pts) % 3 != 0 or len(raw_pts) == 0:
            raise ValueError(f"Invalid VTU Piece[{p_idx}]: malformed Points length.")
        p_coords = [(raw_pts[i], raw_pts[i + 1], raw_pts[i + 2]) for i in range(0, len(raw_pts), 3)]

        # Prefer exact Name="temperature" (case-insensitive); reject error/gradient arrays
        data_arrays = piece.findall(".//PointData/DataArray")
        chosen: ET.Element | None = None
        for da in data_arrays:
            nm = (da.attrib.get("Name") or "").strip().lower()
            if nm == "temperature":
                chosen = da
                break
        if chosen is None:
            raise ValueError(f"Invalid VTU Piece[{p_idx}]: missing exact 'temperature' PointData DataArray.")
        n_comp = chosen.attrib.get("NumberOfComponents")
        if n_comp is not None and int(n_comp) != 1:
            raise ValueError(f"Invalid VTU Piece[{p_idx}]: temperature array has NumberOfComponents={n_comp} != 1.")
        if (chosen.attrib.get("format") or "ascii").lower() != "ascii" or not chosen.text:
            raise ValueError(f"Invalid VTU Piece[{p_idx}]: non-ASCII or empty temperature DataArray.")
        p_temps = [float(x) for x in chosen.text.split()]
        if len(p_temps) != len(p_coords):
            raise ValueError(f"Invalid VTU Piece[{p_idx}]: temperature count ({len(p_temps)}) != points ({len(p_coords)}).")
        coords.extend(p_coords)
        temps.extend(p_temps)

    if any(not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)) for x, y, z in coords):
        raise ValueError("Invalid VTU: non-finite node coordinates.")
    if not temps or any(not math.isfinite(t) for t in temps):
        raise ValueError("Invalid VTU: non-finite temperatures.")
    return coords, temps


def _compute_exact_boundary_convection(
    elmer_mesh_dir: Path,
    coords: list[tuple[float, float, float]],
    temps: list[float],
    h_bot: float,
    h_top: float,
    t_amb: float,
) -> tuple[float | None, int]:
    """Compute exact P1 FEM Robin convection integral over mesh.boundary triangles (BC 1=bot, BC 2=top)."""
    bnd_file = elmer_mesh_dir / "mesh.boundary"
    if not bnd_file.is_file():
        return None, 0

    n_nodes = len(coords)
    p_conv = 0.0
    tri_count = 0
    for line in bnd_file.read_text(encoding="utf-8", errors="replace").splitlines():
        sp = line.split()
        if len(sp) < 8 or sp[4] != "303":
            continue
        bc_id = int(sp[1])
        h = h_bot if bc_id == 1 else (h_top if bc_id == 2 else 0.0)
        if h <= 0.0:
            continue
        n1, n2, n3 = int(sp[5]), int(sp[6]), int(sp[7])
        if not (1 <= n1 <= n_nodes and 1 <= n2 <= n_nodes and 1 <= n3 <= n_nodes):
            return None, 0
        p1, p2, p3 = coords[n1 - 1], coords[n2 - 1], coords[n3 - 1]
        ux, uy, uz = p2[0] - p1[0], p2[1] - p1[1], p2[2] - p1[2]
        vx, vy, vz = p3[0] - p1[0], p3[1] - p1[1], p3[2] - p1[2]
        cx = uy * vz - uz * vy
        cy = uz * vx - ux * vz
        cz = ux * vy - uy * vx
        area = 0.5 * math.sqrt(cx * cx + cy * cy + cz * cz)
        t_avg = (temps[n1 - 1] + temps[n2 - 1] + temps[n3 - 1]) / 3.0
        p_conv += h * area * (t_avg - t_amb)
        tri_count += 1
    return (p_conv, tri_count) if tri_count > 0 else (None, 0)


def _build_gmsh_and_sif(cfg: dict[str, Any], work_dir: Path) -> tuple[Path, Path]:
    """Generate conformal Gmsh .geo (in meters) with BooleanDifference+BooleanFragments & Box refinement."""
    b = cfg["board"]
    lx = b["width_mm"] * 1e-3
    ly = b["height_mm"] * 1e-3
    tz = b["thickness_mm"] * 1e-3
    lc = cfg["mesh"]["lc_mm"] * 1e-3
    lc_s = cfg["mesh"]["lc_src_mm"] * 1e-3

    geo_lines = [
        'SetFactory("OpenCASCADE");',
        f"Box(1) = {{0, 0, 0, {lx:.9e}, {ly:.9e}, {tz:.9e}}};",
    ]
    vid = 1
    via_boxes: list[tuple[int, dict[str, Any]]] = []
    for tv in cfg["thermal_vias"]:
        vid += 1
        x0, y0 = tv["x0_mm"] * 1e-3, tv["y0_mm"] * 1e-3
        dx, dy = (tv["x1_mm"] - tv["x0_mm"]) * 1e-3, (tv["y1_mm"] - tv["y0_mm"]) * 1e-3
        geo_lines.append(f"Box({vid}) = {{{x0:.9e}, {y0:.9e}, 0, {dx:.9e}, {dy:.9e}, {tz:.9e}}};")
        via_boxes.append((vid, tv))

    pkg_boxes: list[tuple[int, dict[str, Any]]] = []
    for s in cfg["sources"]:
        vid += 1
        x0, y0 = s["x0_mm"] * 1e-3, s["y0_mm"] * 1e-3
        dx, dy = (s["x1_mm"] - s["x0_mm"]) * 1e-3, (s["y1_mm"] - s["y0_mm"]) * 1e-3
        dz = s["pkg_h_mm"] * 1e-3
        z0 = -dz if s.get("side") == "bottom" else tz
        geo_lines.append(f"Box({vid}) = {{{x0:.9e}, {y0:.9e}, {z0:.9e}, {dx:.9e}, {dy:.9e}, {dz:.9e}}};")
        pkg_boxes.append((vid, s))

    # Cut via boxes from PCB first (keeping via boxes intact), then BooleanFragments for conformal faces!
    other_ids = [v for v, _ in via_boxes] + [v for v, _ in pkg_boxes]
    if via_boxes:
        via_id_list = ", ".join(str(v) for v, _ in via_boxes)
        geo_lines.append(f"pcb_cut() = BooleanDifference{{ Volume{{1}}; Delete; }}{{ Volume{{{via_id_list}}}; }};")
    else:
        geo_lines.append("pcb_cut() = {1};")

    if other_ids:
        other_list = ", ".join(str(v) for v in other_ids)
        geo_lines.append(f"all_v() = BooleanFragments{{ Volume{{pcb_cut()}}; Delete; }}{{ Volume{{{other_list}}}; Delete; }};")
    else:
        geo_lines.append("all_v() = {pcb_cut()};")

    # Classify fragmented volumes by FULL BOUNDING-BOX CONTAINMENT (immune to centered-via BBox center trap!)
    eps = 1e-5
    geo_lines.append("pcb_v() = {};")
    for k in range(1, len(via_boxes) + 1):
        geo_lines.append(f"via_v_{k}() = {{}};")
    for k in range(1, len(pkg_boxes) + 1):
        geo_lines.append(f"pkg_v_{k}() = {{}};")

    geo_lines.append("For i In {0:#all_v()-1}")
    geo_lines.append("  v = all_v(i);")
    geo_lines.append("  bb() = BoundingBox Volume{v};")
    geo_lines.append("  assigned = 0;")
    for k, (_, s) in enumerate(pkg_boxes, 1):
        x0, x1 = s["x0_mm"] * 1e-3, s["x1_mm"] * 1e-3
        y0, y1 = s["y0_mm"] * 1e-3, s["y1_mm"] * 1e-3
        if s.get("side") == "bottom":
            z_lo = -s["pkg_h_mm"] * 1e-3
            z_hi = 0.0
        else:
            z_lo = tz
            z_hi = tz + s["pkg_h_mm"] * 1e-3
        geo_lines.append(
            f"  If (assigned == 0 && bb(2) >= {z_lo - eps:.9e} && bb(5) <= {z_hi + eps:.9e} "
            f"&& bb(0) >= {x0 - eps:.9e} && bb(3) <= {x1 + eps:.9e} "
            f"&& bb(1) >= {y0 - eps:.9e} && bb(4) <= {y1 + eps:.9e})"
        )
        geo_lines.append(f"    pkg_v_{k}() += v; assigned = 1;")
        geo_lines.append("  EndIf")
    for k, (_, tv) in enumerate(via_boxes, 1):
        x0, x1 = tv["x0_mm"] * 1e-3, tv["x1_mm"] * 1e-3
        y0, y1 = tv["y0_mm"] * 1e-3, tv["y1_mm"] * 1e-3
        geo_lines.append(
            f"  If (assigned == 0 && bb(2) >= {-eps:.9e} && bb(5) <= {tz + eps:.9e} "
            f"&& bb(0) >= {x0 - eps:.9e} && bb(3) <= {x1 + eps:.9e} "
            f"&& bb(1) >= {y0 - eps:.9e} && bb(4) <= {y1 + eps:.9e})"
        )
        geo_lines.append(f"    via_v_{k}() += v; assigned = 1;")
        geo_lines.append("  EndIf")
    geo_lines.append("  If (assigned == 0)")
    geo_lines.append("    pcb_v() += v;")
    geo_lines.append("  EndIf")
    geo_lines.append("EndFor")

    # Emit exact volume conservation diagnostics parsed by Python before solving
    geo_lines.extend([
        "m_pcb = 0; For i In {0:#pcb_v()-1} m_pcb += Mass Volume{pcb_v(i)}; EndFor",
        "m_via = 0; n_via_v = 0;",
    ])
    for k in range(1, len(via_boxes) + 1):
        geo_lines.append(f"n_via_v += #via_v_{k}(); For i In {{0:#via_v_{k}()-1}} m_via += Mass Volume{{via_v_{k}(i)}}; EndFor")
    geo_lines.append("m_pkg = 0; n_pkg_v = 0;")
    for k in range(1, len(pkg_boxes) + 1):
        geo_lines.append(f"n_pkg_v += #pkg_v_{k}(); For i In {{0:#pkg_v_{k}()-1}} m_pkg += Mass Volume{{pkg_v_{k}(i)}}; EndFor")
    geo_lines.append(
        'Printf("VOL_CHECK pcb_cnt=%g pcb_mm3=%.6f via_cnt=%g via_mm3=%.6f pkg_cnt=%g pkg_mm3=%.6f", '
        '#pcb_v(), m_pcb*1e9, n_via_v, m_via*1e9, n_pkg_v, m_pkg*1e9);'
    )

    geo_lines.append("Physical Volume(1) = {pcb_v()};")
    for k in range(1, len(via_boxes) + 1):
        geo_lines.append(f"Physical Volume({10 + k}) = {{via_v_{k}()}};")
    for k in range(1, len(pkg_boxes) + 1):
        geo_lines.append(f"Physical Volume({100 + k}) = {{pkg_v_{k}()}};")

    # Classify exterior top & bottom convection surfaces via CombinedBoundary
    # (cz < eps covers exposed PCB bottom z=0 AND all bottom-side package exterior faces z<=0;
    #  cz > tz - eps covers exposed PCB top z=tz AND all top-side package exterior faces z>=tz;
    #  PCB vertical edges have cz = tz/2 and remain adiabatic.)
    geo_lines.extend([
        "ext_s() = CombinedBoundary{ Volume{all_v()}; };",
        "bot_s() = {};",
        "top_s() = {};",
        "For i In {0:#ext_s()-1}",
        "  sf = Fabs(ext_s(i));",
        "  bb() = BoundingBox Surface{sf};",
        "  cz = 0.5*(bb(2)+bb(5));",
        f"  If (cz < {eps:.9e})",
        "    bot_s() += sf;",
        f"  ElseIf (cz > {tz - eps:.9e})",
        "    top_s() += sf;",
        "  EndIf",
        "EndFor",
        "Physical Surface(1) = {bot_s()};",
        "Physical Surface(2) = {top_s()};",
    ])

    # Local Box mesh refinement around every heat source so lc_src_mm is truly active
    field_ids: list[int] = []
    pad_m = max(lc_s * 1.5, 2.0e-3)
    for k, (_, s) in enumerate(pkg_boxes, 1):
        fx0 = max(0.0, s["x0_mm"] * 1e-3 - pad_m)
        fx1 = min(lx, s["x1_mm"] * 1e-3 + pad_m)
        fy0 = max(0.0, s["y0_mm"] * 1e-3 - pad_m)
        fy1 = min(ly, s["y1_mm"] * 1e-3 + pad_m)
        if s.get("side") == "bottom":
            fz0 = -(s["pkg_h_mm"] * 1e-3) - 1.0e-3
            fz1 = tz + 1.0e-3
        else:
            fz0 = -1.0e-3
            fz1 = tz + s["pkg_h_mm"] * 1e-3 + 1.0e-3
        geo_lines.extend([
            f"Field[{k}] = Box;",
            f"Field[{k}].VIn = {lc_s:.9e};",
            f"Field[{k}].VOut = {lc:.9e};",
            f"Field[{k}].XMin = {fx0:.9e}; Field[{k}].XMax = {fx1:.9e};",
            f"Field[{k}].YMin = {fy0:.9e}; Field[{k}].YMax = {fy1:.9e};",
            f"Field[{k}].ZMin = {fz0:.9e}; Field[{k}].ZMax = {fz1:.9e};",
        ])
        field_ids.append(k)
    if field_ids:
        min_fid = len(field_ids) + 1
        flist = ", ".join(str(f) for f in field_ids)
        geo_lines.extend([
            f"Field[{min_fid}] = Min;",
            f"Field[{min_fid}].FieldsList = {{{flist}}};",
            f"Background Field = {min_fid};",
            "Mesh.CharacteristicLengthExtendFromBoundary = 0;",
            "Mesh.CharacteristicLengthFromPoints = 0;",
            "Mesh.CharacteristicLengthFromCurvature = 0;",
        ])
    else:
        geo_lines.extend([
            f"Mesh.CharacteristicLengthMin = {lc_s:.9e};",
            f"Mesh.CharacteristicLengthMax = {lc:.9e};",
        ])
    geo_lines.append("Mesh.Algorithm3D = 1;")

    geo_path = work_dir / "pcb_3d.geo"
    geo_path.write_text("\n".join(geo_lines) + "\n", encoding="utf-8")

    # Build Elmer case.sif (note: steady-state HeatSolve uses Heat Source [W/kg]*Density [kg/m^3] = W/m^3; Density=1.0 on packages!)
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
        f"  Heat Conductivity(3) = {b['k_xy_W_mK']:.9e} {b['k_xy_W_mK']:.9e} {b['k_z_W_mK']:.9e}",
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
            f"  Heat Conductivity(3) = {b['k_xy_W_mK']:.9e} {b['k_xy_W_mK']:.9e} {tv['kz_W_mK']:.9e}",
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
        vol_m3 = dx * dy * dz
        q_vol = s["power_w"] / vol_m3
        sif_lines.extend([
            "",
            f"Material {mat_id}",
            f'  Name = "Pkg_{s["ref"]}"',
            f"  Heat Conductivity = {s['pkg_k_W_mK']:.9e}",
            "  Density = 1.0",
            "  Heat Capacity = 1000.0",
            "End",
        ])
        if q_vol > 0.0:
            bf_id += 1
            sif_lines.extend([
                f"Body Force {bf_id}",
                f"  Heat Source = {q_vol:.9e}",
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
        f"  Heat Transfer Coefficient = {b['h_bot_W_m2K']:.9e}",
        f"  External Temperature = {b['t_ambient_c']:.9e}",
        "End",
        "",
        "Boundary Condition 2",
        "  Target Boundaries(1) = 2",
        f"  Heat Transfer Coefficient = {b['h_top_W_m2K']:.9e}",
        f"  External Temperature = {b['t_ambient_c']:.9e}",
        "End",
    ])

    sif_path = work_dir / "case.sif"
    sif_path.write_text("\n".join(sif_lines) + "\n", encoding="utf-8")
    return geo_path, sif_path


def _parse_gmsh_vol_check(stdout_text: str) -> dict[str, float] | None:
    m = re.search(
        r"VOL_CHECK\s+pcb_cnt=([0-9.eE+-]+)\s+pcb_mm3=([0-9.eE+-]+)\s+"
        r"via_cnt=([0-9.eE+-]+)\s+via_mm3=([0-9.eE+-]+)\s+"
        r"pkg_cnt=([0-9.eE+-]+)\s+pkg_mm3=([0-9.eE+-]+)",
        stdout_text,
    )
    if not m:
        return None
    return {
        "pcb_cnt": int(round(float(m.group(1)))),
        "pcb_mm3": float(m.group(2)),
        "via_cnt": int(round(float(m.group(3)))),
        "via_mm3": float(m.group(4)),
        "pkg_cnt": int(round(float(m.group(5)))),
        "pkg_mm3": float(m.group(6)),
    }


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
    except Exception as exc:
        return False, f"plot generation failed: {exc}"


def _evaluate_solution_fields(
    cfg: dict[str, Any],
    coords: list[tuple[float, float, float]],
    temps: list[float],
    elmer_mesh_dir: Path | None,
    warnings: list[str],
    vol_check: dict[str, float] | None = None,
    plot_path: Path | None = None,
    max_energy_err_pct: float = DEFAULT_MAX_ENERGY_ERR_PCT,
) -> tuple[int, dict[str, Any]]:
    """Evaluate nodal temperature fields, exact energy balance, and board/package temperature gates."""
    b = cfg["board"]
    tz = b["thickness_mm"] * 1e-3
    eps = 0.05e-3
    top_temps = [t for (_, _, z), t in zip(coords, temps) if abs(z - tz) <= eps]
    bot_temps = [t for (_, _, z), t in zip(coords, temps) if abs(z) <= eps]
    if not top_temps or not bot_temps:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": f"Mesh surface extraction failed (top_nodes={len(top_temps)}, bot_nodes={len(bot_temps)}).",
        }

    t_top_max = max(top_temps)
    t_bot_max = max(bot_temps)
    t_global_max = max(temps)
    t_global_min = min(temps)

    # Exact FEM Robin boundary convection integral when elmer_mesh/mesh.boundary is available
    p_conv_exact: float | None = None
    tri_count = 0
    if elmer_mesh_dir is not None:
        p_conv_exact, tri_count = _compute_exact_boundary_convection(
            elmer_mesh_dir, coords, temps, b["h_bot_W_m2K"], b["h_top_W_m2K"], b["t_ambient_c"]
        )

    if p_conv_exact is not None:
        p_conv_w = p_conv_exact
        eb_method = "exact_fem_boundary_integral"
    else:
        area_m2 = (b["width_mm"] * 1e-3) * (b["height_mm"] * 1e-3)
        t_top_mean = sum(top_temps) / len(top_temps)
        t_bot_mean = sum(bot_temps) / len(bot_temps)
        p_conv_w = area_m2 * (
            b["h_top_W_m2K"] * (t_top_mean - b["t_ambient_c"])
            + b["h_bot_W_m2K"] * (t_bot_mean - b["t_ambient_c"])
        )
        eb_method = "surface_mean_fallback"

    eb_err_pct = 100.0 * abs(p_conv_w - cfg["total_power_w"]) / max(cfg["total_power_w"], 1e-12)

    # Gate energy conservation accuracy (fail closed exit 4 if > max_energy_err_pct)
    if eb_err_pct > max_energy_err_pct:
        return EXIT_INCOMPLETE, {
            "status": "SOLVER_ACCURACY_FAIL",
            "exit_code": EXIT_INCOMPLETE,
            "error": (
                f"3D FEM energy balance error {eb_err_pct:.2f}% exceeds limit {max_energy_err_pct:.2f}% "
                f"(P_in={cfg['total_power_w']:.4f} W, P_conv={p_conv_w:.4f} W, method={eb_method})."
            ),
            "summary": {
                "total_power_w": round(cfg["total_power_w"], 4),
                "p_conv_w": round(p_conv_w, 4),
                "energy_balance_method": eb_method,
                "energy_balance_err_pct": round(eb_err_pct, 3),
                "t_pcb_top_max_c": round(t_top_max, 2),
                "t_pkg_global_max_c": round(t_global_max, 2),
            },
        }

    # Per-source extraction & BOTH package and PCB-top gating
    src_results: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = list(cfg.get("pre_warnings") or [])
    spec_relaxations: list[dict[str, Any]] = []
    out_warnings = list(warnings)

    # Optimistic h sensitivity audit (natural convection defaults are h_top <= 10.0, h_bot <= 8.0 W/m^2K)
    h_top = b["h_top_W_m2K"]
    h_bot = b["h_bot_W_m2K"]
    has_active = bool(b.get("has_active_cooling", False))
    if (h_top > 10.0 + 1e-9 or h_bot > 8.0 + 1e-9) and not has_active:
        h_top_cons = min(h_top, 9.5)
        h_bot_cons = min(h_bot, 7.0)
        area_m2 = (b["width_mm"] * 1e-3) * (b["height_mm"] * 1e-3)
        delta_conv_c = (
            cfg["total_power_w"] / (area_m2 * (h_top_cons + h_bot_cons))
            - cfg["total_power_w"] / (area_m2 * (h_top + h_bot))
        )
        cons_board_est = round(t_top_max + delta_conv_c, 2)
        cons_pkg_est = round(t_global_max + delta_conv_c, 2)
        h_detail = (
            f"Optimistic natural convection (h_top={h_top:g}, h_bot={h_bot:g} W/m^2K > 10.0/8.0) "
            f"without forced_airflow/heatsink_attached; conservative-h ({h_top_cons:g}/{h_bot_cons:g} W/m^2K) "
            f"adds +{delta_conv_c:.2f} °C (est board={cons_board_est:.2f} °C, pkg={cons_pkg_est:.2f} °C)."
        )
        relax_entry = {
            "code": "THERMAL_H_OPTIMISTIC",
            "h_top_W_m2K": h_top,
            "h_bot_W_m2K": h_bot,
            "conservative_h_top_W_m2K": h_top_cons,
            "conservative_h_bot_W_m2K": h_bot_cons,
            "sensitivity_delta_c": round(delta_conv_c, 2),
            "conservative_board_max_c_est": cons_board_est,
            "conservative_pkg_max_c_est": cons_pkg_est,
            "detail": h_detail,
        }
        spec_relaxations.append(relax_entry)
        findings.append(
            {
                "rule_id": "THERMAL_H_OPTIMISTIC",
                "code": "THERMAL_H_OPTIMISTIC",
                "severity": "warning",
                "sensitivity_delta_c": round(delta_conv_c, 2),
                "conservative_board_max_c_est": cons_board_est,
                "conservative_pkg_max_c_est": cons_pkg_est,
                "detail": h_detail,
            }
        )
        out_warnings.append(h_detail)

    for s in cfg["sources"]:
        x0, x1 = s["x0_mm"] * 1e-3 - eps, s["x1_mm"] * 1e-3 + eps
        y0, y1 = s["y0_mm"] * 1e-3 - eps, s["y1_mm"] * 1e-3 + eps
        is_bot_side = s.get("side") == "bottom"
        if is_bot_side:
            pkg_ts = [t for (x, y, z), t in zip(coords, temps) if x0 <= x <= x1 and y0 <= y <= y1 and z <= eps]
        else:
            pkg_ts = [t for (x, y, z), t in zip(coords, temps) if x0 <= x <= x1 and y0 <= y <= y1 and z >= tz - eps]
        pcb_top_ts = [t for (x, y, z), t in zip(coords, temps) if x0 <= x <= x1 and y0 <= y <= y1 and abs(z - tz) <= eps]
        pcb_bot_ts = [t for (x, y, z), t in zip(coords, temps) if x0 <= x <= x1 and y0 <= y <= y1 and abs(z) <= eps]

        if not pcb_top_ts or not pkg_ts or not pcb_bot_ts:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"Mesh missed nodes for source {s['ref']} (side={s.get('side', 'top')}, pkg={len(pkg_ts)}, top={len(pcb_top_ts)}, bot={len(pcb_bot_ts)}); refine lc_src_mm.",
            }

        t_pkg = max(pkg_ts)
        t_ptop = max(pcb_top_ts)
        t_pbot = max(pcb_bot_ts)
        theta_jc = float(s.get("pkg_theta_jc", 0.0) or 0.0)
        t_j_est = t_pkg + s["power_w"] * theta_jc
        t_peak_src = max(t_j_est, t_pkg, t_ptop, t_pbot)
        exceeded = t_peak_src > s["max_temp_c"]
        src_entry: dict[str, Any] = {
            "ref": s["ref"],
            "side": s.get("side", "top"),
            "power_w": s["power_w"],
            "t_pcb_top_c": round(t_ptop, 2),
            "t_pcb_bot_c": round(t_pbot, 2),
            "t_pkg_max_c": round(t_pkg, 2),
            "dt_through_board_c": round((t_pbot - t_ptop) if is_bot_side else (t_ptop - t_pbot), 2),
            "max_temp_c": s["max_temp_c"],
            "pass": not exceeded,
        }
        if theta_jc > 0.0:
            src_entry["pkg_theta_jc"] = theta_jc
            src_entry["t_j_est_c"] = round(t_j_est, 2)
        src_results.append(src_entry)
        if exceeded:
            findings.append(
                {
                    "rule_id": "THERMAL_3D_SOURCE_OVER_TEMP",
                    "severity": "error",
                    "ref": s["ref"],
                    "detail": (
                        f"{s['ref']} ({s.get('side', 'top')}) peak temp {t_peak_src:.2f} °C "
                        f"(pkg {t_pkg:.2f} °C, PCB top {t_ptop:.2f} °C, PCB bot {t_pbot:.2f} °C) exceeds limit {s['max_temp_c']:.1f} °C."
                    ),
                }
            )

    t_board_max = max(t_top_max, t_bot_max)
    if t_board_max > b["max_board_temp_c"]:
        findings.append(
            {
                "rule_id": "THERMAL_3D_BOARD_OVER_TEMP",
                "severity": "error",
                "detail": f"Board surface peak {t_board_max:.2f} °C (top={t_top_max:.2f} °C, bot={t_bot_max:.2f} °C) exceeds max_board_temp_c={b['max_board_temp_c']:.1f} °C.",
            }
        )
    if t_global_max > b["max_pkg_temp_c"]:
        findings.append(
            {
                "rule_id": "THERMAL_3D_GLOBAL_OVER_TEMP",
                "severity": "error",
                "detail": f"Global/package peak {t_global_max:.2f} °C exceeds max_pkg_temp_c={b['max_pkg_temp_c']:.1f} °C.",
            }
        )

    plot_info: dict[str, Any] = {}
    if plot_path is not None:
        ok_p, p_err = _maybe_plot_slices(plot_path, cfg, coords, temps)
        plot_info = {"path": str(plot_path), "generated": ok_p, "error": p_err}

    error_findings = [f for f in findings if f.get("severity", "error") == "error"]
    exit_code = EXIT_VIOLATION if error_findings else EXIT_PASS
    max_temp_overall = max(
        [t_board_max, t_global_max]
        + [float(sr.get("t_j_est_c", sr["t_pkg_max_c"])) for sr in src_results]
    )
    report = {
        "schema_version": "1.3",
        "tool_version": "v7.0.0",
        "tool": "thermal_3d_fem.py",
        "fidelity": "fem",
        "passed": exit_code == EXIT_PASS,
        "max_temp_c": round(max_temp_overall, 2),
        "t_ambient_effective_c": round(float(b["t_ambient_c"]), 3),
        "delta_t_enclosure_c": round(float(b.get("delta_t_enclosure_c", 0.0)), 3),
        "enclosure_model": b.get("enclosure_model"),
        "solver": "Gmsh + ElmerSolver (3D Orthotropic Steady-State FEM)",
        "status": "DESIGN_VIOLATION" if error_findings else "PASS",
        "exit_code": exit_code,
        "mesh": {
            "nodes": len(coords),
            "boundary_triangles": tri_count,
            "lc_mm": cfg["mesh"]["lc_mm"],
            "lc_src_mm": cfg["mesh"]["lc_src_mm"],
            "volume_check": vol_check,
        },
        "board": {
            "width_mm": b["width_mm"],
            "height_mm": b["height_mm"],
            "thickness_mm": b["thickness_mm"],
            "t_ambient_c": b["t_ambient_c"],
            "max_board_temp_c": b["max_board_temp_c"],
            "max_pkg_temp_c": b["max_pkg_temp_c"],
            "h_top_W_m2K": b["h_top_W_m2K"],
            "h_bot_W_m2K": b["h_bot_W_m2K"],
            "k_xy_W_mK": round(b["k_xy_W_mK"], 3),
            "k_z_W_mK": round(b["k_z_W_mK"], 4),
            "stackup_meta": b["stackup_meta"],
        },
        "summary": {
            "total_power_w": round(cfg["total_power_w"], 4),
            "t_pcb_max_c": round(t_board_max, 2),
            "t_pcb_top_max_c": round(t_top_max, 2),
            "t_pcb_bot_max_c": round(t_bot_max, 2),
            "t_pkg_global_max_c": round(t_global_max, 2),
            "t_global_min_c": round(t_global_min, 2),
            "p_conv_surface_est_w": round(p_conv_w, 4),
            "energy_balance_method": eb_method,
            "energy_balance_est_err_pct": round(eb_err_pct, 3),
            "energy_balance_limit_pct": max_energy_err_pct,
        },
        "sources": src_results,
        "thermal_vias_count": len(cfg["thermal_vias"]),
        "spec_relaxations": spec_relaxations,
        "warnings": out_warnings,
        "findings": findings,
        "plot": plot_info if plot_path is not None else None,
    }
    return exit_code, report


def _run_fem_pass(
    cfg: dict[str, Any],
    bins: dict[str, str],
    warnings: list[str],
    *,
    plot_path: Path | None = None,
    timeout_s: int = 300,
    max_energy_err_pct: float = DEFAULT_MAX_ENERGY_ERR_PCT,
    deadline: float | None = None,
) -> tuple[int, dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="thermal_3d_fem_") as td:
        wdir = Path(td)
        geo_path, sif_path = _build_gmsh_and_sif(cfg, wdir)
        msh_path = wdir / "pcb_3d.msh"
        gmsh_out = ""

        for step_name, cmd in [
            ("gmsh", [bins["gmsh"], "-3", "-format", "msh2", "-v", "3", str(geo_path), "-o", str(msh_path)]),
            ("ElmerGrid", [bins["ElmerGrid"], "14", "2", str(msh_path), "-out", str(wdir / "elmer_mesh")]),
            ("ElmerSolver", [bins["ElmerSolver"], str(sif_path)]),
        ]:
            step_to = float(timeout_s)
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0.2:
                    return EXIT_INCOMPLETE, {
                        "status": "VALIDATION_INCOMPLETE",
                        "exit_code": EXIT_INCOMPLETE,
                        "error": f"{step_name} skipped: time budget exhausted.",
                    }
                step_to = min(step_to, rem)
            try:
                p = subprocess.run(
                    cmd,
                    cwd=str(wdir),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=step_to,
                )
            except subprocess.TimeoutExpired:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "error": f"{step_name} timed out after {step_to:.1f}s.",
                }
            if p.returncode != 0:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "error": f"{step_name} failed (rc={p.returncode}): {(p.stderr or p.stdout)[-350:]}",
                }
            if step_name == "gmsh":
                gmsh_out = (p.stdout or "") + "\n" + (p.stderr or "")

        # Verify Gmsh OpenCASCADE volume partitioning & conservation (catches via-hijack or missing package bugs)
        vol_check = _parse_gmsh_vol_check(gmsh_out)
        if vol_check is None:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": "Gmsh did not emit VOL_CHECK geometry diagnostic.",
            }
        b = cfg["board"]
        exp_board_mm3 = b["width_mm"] * b["height_mm"] * b["thickness_mm"]
        exp_via_mm3 = sum((v["x1_mm"] - v["x0_mm"]) * (v["y1_mm"] - v["y0_mm"]) * b["thickness_mm"] for v in cfg["thermal_vias"])
        exp_pcb_mm3 = exp_board_mm3 - exp_via_mm3
        exp_pkg_mm3 = sum((s["x1_mm"] - s["x0_mm"]) * (s["y1_mm"] - s["y0_mm"]) * s["pkg_h_mm"] for s in cfg["sources"])

        if vol_check["pcb_cnt"] < 1 or vol_check["pkg_cnt"] < len(cfg["sources"]) or vol_check["via_cnt"] < len(cfg["thermal_vias"]):
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"Gmsh volume classification error: {vol_check}",
            }
        if abs(vol_check["pcb_mm3"] - exp_pcb_mm3) > max(0.01 * exp_board_mm3, 1e-3):
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"Gmsh PCB volume mismatch: got {vol_check['pcb_mm3']:.3f} mm^3, expected {exp_pcb_mm3:.3f} mm^3.",
            }
        if abs(vol_check["via_mm3"] - exp_via_mm3) > max(0.01 * max(exp_via_mm3, 1.0), 1e-3):
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"Gmsh via-column volume mismatch: got {vol_check['via_mm3']:.3f} mm^3, expected {exp_via_mm3:.3f} mm^3.",
            }
        if abs(vol_check["pkg_mm3"] - exp_pkg_mm3) > max(0.01 * max(exp_pkg_mm3, 1.0), 1e-3):
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"Gmsh package volume mismatch: got {vol_check['pkg_mm3']:.3f} mm^3, expected {exp_pkg_mm3:.3f} mm^3.",
            }

        vtus = sorted(wdir.rglob("thermal_out*.vtu"))
        if not vtus:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": "ElmerSolver produced no VTU output file.",
            }

        try:
            coords, temps = _parse_vtu_ascii(vtus[-1])
        except Exception as exc:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"Failed to parse VTU result: {exc}",
            }

        return _evaluate_solution_fields(
            cfg=cfg,
            coords=coords,
            temps=temps,
            elmer_mesh_dir=wdir / "elmer_mesh",
            warnings=warnings,
            vol_check=vol_check,
            plot_path=plot_path,
            max_energy_err_pct=max_energy_err_pct,
        )


def run_thermal_3d(
    spec: dict[str, Any],
    plot_path: Path | None = None,
    timeout_s: int = 300,
    strict_cooling: bool = False,
    max_energy_err_pct: float = DEFAULT_MAX_ENERGY_ERR_PCT,
    mesh_convergence_check: bool | None = None,
    pcb_path: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    pcb_sha256: str | None = None
    pcb_geom: dict[str, Any] | None = None
    if pcb_path is not None:
        if pcb_path.is_file():
            pcb_sha256 = hashlib.sha256(pcb_path.read_bytes()).hexdigest()
        pcb_geom, pcb_err = _extract_pcb_thermal_geometry(pcb_path)
        if pcb_err or pcb_geom is None:
            rep_pcb: dict[str, Any] = {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "fidelity": "fem",
                "passed": False,
                "error": pcb_err or "Failed to parse --pcb.",
            }
            if pcb_sha256 is not None:
                rep_pcb["pcb_sha256"] = pcb_sha256
            return EXIT_INCOMPLETE, rep_pcb

    # Validate spec BEFORE checking tools so malformed specs always fail with exit 4
    cfg, err, warnings = validate_and_normalize(spec, strict_cooling=strict_cooling, pcb_geom=pcb_geom)
    if err or cfg is None:
        rep: dict[str, Any] = {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "fidelity": "fem",
            "passed": False,
            "error": err,
            "warnings": warnings,
        }
        if pcb_sha256 is not None:
            rep["pcb_sha256"] = pcb_sha256
        if err and "EXAMPLE_SPEC_UNMODIFIED" in err:
            rep["reason"] = "EXAMPLE_SPEC_UNMODIFIED"
            rep["code"] = "EXAMPLE_SPEC_UNMODIFIED"
        return EXIT_INCOMPLETE, rep

    # Under --strict-cooling, refuse disabling mesh_convergence_check via spec or CLI (exit 5 UNSOUND_TAMPER)
    conv_enabled_req = cfg["mesh"]["convergence_check"] if mesh_convergence_check is None else mesh_convergence_check
    if strict_cooling and not conv_enabled_req:
        rep_cc: dict[str, Any] = {
            "schema_version": "1.3",
            "tool_version": "v7.0.0",
            "tool": "thermal_3d_fem.py",
            "fidelity": "fem",
            "passed": False,
            "status": "UNSOUND_TAMPER",
            "exit_code": EXIT_UNSOUND_TAMPER,
            "code": "THERMAL_CONVERGENCE_CHECK_DISABLED",
            "error": "mesh_convergence_check=false is forbidden under --strict-cooling.",
            "findings": [{
                "rule_id": "THERMAL_CONVERGENCE_CHECK_DISABLED",
                "code": "THERMAL_CONVERGENCE_CHECK_DISABLED",
                "severity": "error",
                "detail": "Disabling mesh_convergence_check is forbidden under --strict-cooling.",
            }],
        }
        if pcb_sha256 is not None:
            rep_cc["pcb_sha256"] = pcb_sha256
        return EXIT_UNSOUND_TAMPER, rep_cc

    # Fail closed immediately (exit 3) on CAD mismatch or understated electrical power
    pre_viols = cfg.get("pre_violations") or []
    if pre_viols:
        rep_pv: dict[str, Any] = {
            "schema_version": "1.3",
            "tool_version": "v7.0.0",
            "tool": "thermal_3d_fem.py",
            "fidelity": "fem",
            "passed": False,
            "status": "DESIGN_VIOLATION",
            "exit_code": EXIT_VIOLATION,
            "max_temp_c": None,
            "t_ambient_effective_c": round(float(cfg["board"]["t_ambient_c"]), 3),
            "delta_t_enclosure_c": round(float(cfg["board"].get("delta_t_enclosure_c", 0.0)), 3),
            "enclosure_model": cfg["board"].get("enclosure_model"),
            "warnings": warnings,
            "findings": pre_viols + list(cfg.get("pre_warnings") or []),
        }
        if pcb_sha256 is not None:
            rep_pv["pcb_sha256"] = pcb_sha256
        return EXIT_VIOLATION, rep_pv

    bins, missing = find_fem_tools()
    if missing:
        rep_tm: dict[str, Any] = {
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "fidelity": "fem",
            "passed": False,
            "missing_tools": missing,
            "error": f"Required 3D FEM tools not found on PATH: {', '.join(missing)}",
        }
        if pcb_sha256 is not None:
            rep_tm["pcb_sha256"] = pcb_sha256
        return EXIT_TOOL_MISSING, rep_tm

    rc, report = _run_fem_pass(
        cfg=cfg,
        bins=bins,
        warnings=warnings,
        plot_path=plot_path,
        timeout_s=timeout_s,
        max_energy_err_pct=max_energy_err_pct,
    )

    conv_enabled = cfg["mesh"]["convergence_check"] if mesh_convergence_check is None else mesh_convergence_check
    if rc == EXIT_PASS and conv_enabled:
        b = cfg["board"]
        summ = report.get("summary", {})
        t_board_top = float(summ.get("t_pcb_top_max_c", 0.0))
        t_board_bot = float(summ.get("t_pcb_bot_max_c", 0.0))
        t_board = max(t_board_top, t_board_bot)
        t_pkg = float(summ.get("t_pkg_global_max_c", 0.0))
        board_margin = b["max_board_temp_c"] - t_board
        pkg_margin = b["max_pkg_temp_c"] - t_pkg
        coarse_src_peaks: dict[str, float] = {}
        src_margins: list[float] = []
        for sr in report.get("sources", []):
            pk = max(
                float(sr["t_pkg_max_c"]),
                float(sr["t_pcb_top_c"]),
                float(sr.get("t_pcb_bot_c", 0.0)),
                float(sr.get("t_j_est_c", 0.0)),
            )
            coarse_src_peaks[str(sr["ref"])] = pk
            src_margins.append(float(sr["max_temp_c"]) - pk)
        min_margin = min([board_margin, pkg_margin, *src_margins])
        if min_margin < 5.0:
            fine_cfg = copy.deepcopy(cfg)
            # ALWAYS enforce strict refinement (lc_fine <= 0.65 * lc_coarse, never clamping lc_fine == lc_coarse!)
            coarse_lc = float(cfg["mesh"]["lc_mm"])
            coarse_lc_src = float(cfg["mesh"]["lc_src_mm"])
            fine_lc = max(coarse_lc * 0.65, 0.05) if coarse_lc > 0.08 else (coarse_lc * 0.65)
            fine_lc_src = max(coarse_lc_src * 0.65, 0.04) if coarse_lc_src > 0.06 else (coarse_lc_src * 0.65)
            fine_cfg["mesh"]["lc_mm"] = round(fine_lc, 5)
            fine_cfg["mesh"]["lc_src_mm"] = round(fine_lc_src, 5)
            fine_deadline = time.monotonic() + min(float(timeout_s), 20.0)
            fine_rc, fine_rep = _run_fem_pass(
                cfg=fine_cfg,
                bins=bins,
                warnings=[],
                plot_path=None,
                timeout_s=min(timeout_s, 20),
                max_energy_err_pct=max_energy_err_pct,
                deadline=fine_deadline,
            )
            coarse_nodes = int((report.get("mesh") or {}).get("nodes", 0))
            fine_summ = fine_rep.get("summary") if isinstance(fine_rep, dict) else None
            fine_nodes_raw = (fine_rep.get("mesh") or {}).get("nodes") if isinstance(fine_rep, dict) else None
            has_valid_fine = False
            not_refined_reason: str | None = None
            if (
                fine_rc in (EXIT_PASS, EXIT_VIOLATION)
                and isinstance(fine_summ, dict)
                and fine_nodes_raw is not None
                and "t_pcb_top_max_c" in fine_summ
                and "t_pkg_global_max_c" in fine_summ
            ):
                try:
                    _fn = int(fine_nodes_raw)
                    _fb_top = float(fine_summ["t_pcb_top_max_c"])
                    _fb_bot = float(fine_summ.get("t_pcb_bot_max_c", _fb_top))
                    _fp = float(fine_summ["t_pkg_global_max_c"])
                    if _fn <= coarse_nodes:
                        not_refined_reason = (
                            f"fine_mesh_not_refined (fine_nodes={_fn} <= coarse_nodes={coarse_nodes}, "
                            f"lc={coarse_lc}->{fine_cfg['mesh']['lc_mm']} mm, lc_src={coarse_lc_src}->{fine_cfg['mesh']['lc_src_mm']} mm)"
                        )
                    else:
                        has_valid_fine = math.isfinite(_fb_top) and math.isfinite(_fb_bot) and math.isfinite(_fp)
                except (TypeError, ValueError):
                    has_valid_fine = False

            if has_valid_fine:
                fine_nodes = int(fine_nodes_raw)
                fine_board_top = float(fine_summ["t_pcb_top_max_c"])
                fine_board_bot = float(fine_summ.get("t_pcb_bot_max_c", fine_board_top))
                fine_board = max(fine_board_top, fine_board_bot)
                fine_pkg = float(fine_summ["t_pkg_global_max_c"])
                delta_board = fine_board - t_board
                delta_pkg = fine_pkg - t_pkg
                src_deltas: dict[str, float] = {}
                for fsr in (fine_rep.get("sources") or []):
                    sref = str(fsr.get("ref", ""))
                    if sref in coarse_src_peaks:
                        fpk = max(
                            float(fsr["t_pkg_max_c"]),
                            float(fsr["t_pcb_top_c"]),
                            float(fsr.get("t_pcb_bot_c", 0.0)),
                            float(fsr.get("t_j_est_c", 0.0)),
                        )
                        src_deltas[sref] = fpk - coarse_src_peaks[sref]
                delta_src_max = max((abs(d) for d in src_deltas.values()), default=0.0)
                report["mesh_convergence"] = {
                    "coarse_nodes": coarse_nodes,
                    "fine_nodes": fine_nodes,
                    "coarse_lc_mm": coarse_lc,
                    "fine_lc_mm": fine_cfg["mesh"]["lc_mm"],
                    "coarse_lc_src_mm": coarse_lc_src,
                    "fine_lc_src_mm": fine_cfg["mesh"]["lc_src_mm"],
                    "delta_board_c": round(delta_board, 3),
                    "delta_pkg_c": round(delta_pkg, 3),
                    "delta_source_max_c": round(delta_src_max, 3),
                    "fine_board_max_c": round(fine_board, 2),
                    "fine_pkg_max_c": round(fine_pkg, 2),
                    "coarse_min_margin_c": round(min_margin, 2),
                }
                max_delta = max(abs(delta_board), abs(delta_pkg), delta_src_max)
                if fine_rc == EXIT_VIOLATION:
                    msg = (
                        f"Fine-mesh verification ({fine_nodes} nodes vs {coarse_nodes}) exceeded thermal limits "
                        f"(fine board={fine_board:.2f} °C, pkg={fine_pkg:.2f} °C; delta_board={delta_board:+.2f} °C, "
                        f"delta_pkg={delta_pkg:+.2f} °C, max|delta_src|={delta_src_max:.2f} °C)."
                    )
                    report.setdefault("findings", []).append(
                        {
                            "rule_id": "THERMAL_MARGIN_BELOW_MESH_UNCERTAINTY",
                            "code": "THERMAL_MARGIN_BELOW_MESH_UNCERTAINTY",
                            "severity": "error",
                            "detail": msg,
                        }
                    )
                    report["status"] = "DESIGN_VIOLATION"
                    report["exit_code"] = EXIT_VIOLATION
                    rc = EXIT_VIOLATION
                elif max_delta > min_margin:
                    msg = (
                        f"Thermal margin ({min_margin:.2f} °C) is smaller than mesh discretization change "
                        f"(|delta_board|={abs(delta_board):.2f} °C, |delta_pkg|={abs(delta_pkg):.2f} °C, "
                        f"max|delta_src|={delta_src_max:.2f} °C across {coarse_nodes}->{fine_nodes} nodes); "
                        "refine mesh or add thermal margin."
                    )
                    report.setdefault("findings", []).append(
                        {
                            "rule_id": "THERMAL_MARGIN_BELOW_MESH_UNCERTAINTY",
                            "code": "THERMAL_MARGIN_BELOW_MESH_UNCERTAINTY",
                            "severity": "error",
                            "detail": msg,
                        }
                    )
                    report["status"] = "DESIGN_VIOLATION"
                    report["exit_code"] = EXIT_VIOLATION
                    rc = EXIT_VIOLATION
            else:
                reason = (
                    not_refined_reason
                    or (fine_rep.get("error") if isinstance(fine_rep, dict) else None)
                    or f"fine_mesh_incomplete (rc={fine_rc})"
                )
                msg = (
                    "Mandatory fine-mesh convergence check did not complete when thermal margin < 5.0 C; "
                    f"refusing to pass on coarse mesh alone ({reason})."
                )
                report["mesh_convergence"] = {
                    "coarse_nodes": coarse_nodes,
                    "fine_nodes": None,
                    "coarse_min_margin_c": round(min_margin, 2),
                    "fine_rc": fine_rc,
                    "skipped_reason": reason,
                }
                report.setdefault("findings", []).append(
                    {
                        "rule_id": "THERMAL_CONVERGENCE_INCOMPLETE",
                        "code": "THERMAL_CONVERGENCE_INCOMPLETE",
                        "severity": "error",
                        "detail": msg,
                    }
                )
                report["error"] = msg
                report["status"] = "VALIDATION_INCOMPLETE"
                report["exit_code"] = EXIT_INCOMPLETE
                rc = EXIT_INCOMPLETE

    if pcb_sha256 is not None:
        report["pcb_sha256"] = pcb_sha256
    report["passed"] = rc == EXIT_PASS
    return rc, report


def run_self_test(out: Path | None = None) -> int:
    try:
        _, missing = find_fem_tools()
        if missing:
            _emit_report({"self_test": "TOOL_MISSING", "missing_tools": missing, "exit_code": EXIT_TOOL_MISSING}, EXIT_TOOL_MISSING, out)
            return EXIT_TOOL_MISSING

        # Case 1 (P0 regression): Dead-center thermal via at (W/2, H/2) must NOT hijack board volume + exact energy balance <1%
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
            "mesh": {"lc_mm": 6.0, "lc_src_mm": 2.0},
        }

        # Case 2: Over-temperature board/package -> DESIGN_VIOLATION (3)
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
            "mesh": {"lc_mm": 6.0, "lc_src_mm": 2.0},
        }

        # Case 3 (P0 regression): Cool PCB top (43°C) + hot 150°C package MUST fail (exit 3), and 100% energy error MUST fail (exit 4)
        cfg_pkg_test, _, _ = validate_and_normalize(pass_spec)
        assert cfg_pkg_test is not None
        # Synthetic balanced field where PCB top=43.5°C, bot=43.5°C (P_conv ≈ 0.40 W), but pkg top node=150°C!
        syn_coords = [
            (20e-3, 15e-3, 0.0),
            (20e-3, 15e-3, 1.6e-3),
            (20e-3, 15e-3, 2.6e-3),
        ]
        syn_temps_hot_pkg = [43.52, 43.52, 150.0]
        rc_pkg_hot, _ = _evaluate_solution_fields(cfg_pkg_test, syn_coords, syn_temps_hot_pkg, None, [])
        syn_temps_bad_eb = [25.0, 25.0, 150.0]  # 0 W convected vs 0.4 W input -> 100% error -> exit 4
        rc_bad_eb, _ = _evaluate_solution_fields(cfg_pkg_test, syn_coords, syn_temps_bad_eb, None, [])

        # Case 4-6: Invalid specs (NaN, empty sources, out-of-board via) -> exit 4
        nan_spec = {
            "board": {"width_mm": 40.0, "height_mm": 30.0, "t_ambient_c": float("nan")},
            "sources": [{"ref": "U1", "x_mm": 20.0, "y_mm": 15.0, "power_w": 1.0}],
        }
        empty_spec = {"board": {"width_mm": 40.0, "height_mm": 30.0}, "sources": []}
        oob_via_spec = {
            "board": {"width_mm": 40.0, "height_mm": 30.0},
            "sources": [{"ref": "U1", "x_mm": 20.0, "y_mm": 15.0, "power_w": 0.5}],
            "thermal_vias": [{"x_mm": 1000.0, "y_mm": 15.0, "width_mm": 3.0, "height_mm": 3.0}],
        }

        rc1, r1 = run_thermal_3d(pass_spec, timeout_s=120)
        rc2, r2 = run_thermal_3d(hot_spec, timeout_s=120)
        rc4, _ = run_thermal_3d(nan_spec, timeout_s=60)
        rc5, _ = run_thermal_3d(empty_spec, timeout_s=60)
        rc6, _ = run_thermal_3d(oob_via_spec, timeout_s=60)
        rc7, r7 = run_thermal_3d(json.loads(EXAMPLE_SPEC), timeout_s=60)

        vc1 = (r1.get("mesh") or {}).get("volume_check") or {}
        eb1 = (r1.get("summary") or {}).get("energy_balance_est_err_pct", 999.0)
        ok = (
            rc1 == EXIT_PASS
            and vc1.get("pcb_cnt", 0) >= 1
            and vc1.get("pcb_mm3", 0.0) > 1800.0
            and eb1 < 2.0
            and rc2 == EXIT_VIOLATION
            and rc_pkg_hot == EXIT_VIOLATION
            and rc_bad_eb == EXIT_INCOMPLETE
            and rc4 == EXIT_INCOMPLETE
            and rc5 == EXIT_INCOMPLETE
            and rc6 == EXIT_INCOMPLETE
            and rc7 == EXIT_INCOMPLETE
            and r7.get("reason") == "EXAMPLE_SPEC_UNMODIFIED"
        )
        out_rep = {
            "self_test": "PASS" if ok else "FAIL",
            "cases": {
                "normal_3d_fem_centered_via": {
                    "expected_rc": EXIT_PASS,
                    "actual_rc": rc1,
                    "t_top_max_c": r1.get("summary", {}).get("t_pcb_top_max_c"),
                    "t_pkg_max_c": r1.get("summary", {}).get("t_pkg_global_max_c"),
                    "energy_balance_err_pct": eb1,
                    "volume_check": vc1,
                    "nodes": r1.get("mesh", {}).get("nodes"),
                },
                "overtemp_3d_fem": {
                    "expected_rc": EXIT_VIOLATION,
                    "actual_rc": rc2,
                    "t_pkg_max_c": r2.get("summary", {}).get("t_pkg_global_max_c"),
                },
                "hot_150c_pkg_cool_pcb_caught": {"expected_rc": EXIT_VIOLATION, "actual_rc": rc_pkg_hot},
                "energy_balance_100pct_err_rejected": {"expected_rc": EXIT_INCOMPLETE, "actual_rc": rc_bad_eb},
                "nan_rejected": {"expected_rc": EXIT_INCOMPLETE, "actual_rc": rc4},
                "empty_sources_rejected": {"expected_rc": EXIT_INCOMPLETE, "actual_rc": rc5},
                "out_of_board_via_rejected": {"expected_rc": EXIT_INCOMPLETE, "actual_rc": rc6},
                "example_spec_rejected": {"expected_rc": EXIT_INCOMPLETE, "actual_rc": rc7, "reason": r7.get("reason")},
            },
        }
        _emit_report(out_rep, EXIT_PASS if ok else EXIT_INCOMPLETE, out)
        return EXIT_PASS if ok else EXIT_INCOMPLETE
    except Exception as exc:
        _emit_report({"self_test": "FAIL", "status": "INTERNAL_ERROR", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}, EXIT_INCOMPLETE, out)
        return EXIT_INCOMPLETE


def main() -> int:
    try:
        ap = argparse.ArgumentParser(description="3D orthotropic PCB thermal FEM runner (Gmsh + ElmerSolver, v7.0).")
        ap.add_argument("--spec", "--input", dest="spec", type=Path, help="Path to thermal_spec.json (compatible with thermal_green2d.py)")
        ap.add_argument("--pcb", type=Path, default=None, help="Optional .kicad_pcb to auto-extract & cross-check coordinates, footprint size, and thermal vias")
        ap.add_argument("--fidelity", choices=("fast", "fem"), default="fem", help="Thermal solver fidelity (fem=3D Gmsh+Elmer, fast=dispatch to thermal_green2d.py)")
        ap.add_argument("--plot", type=Path, default=None, help="Optional PNG output path for top/bottom thermal slices")
        ap.add_argument("--timeout", type=int, default=300, help="Per-step solver timeout in seconds (default: 300)")
        ap.add_argument("--strict-cooling", action="store_true", help="Fail with exit 4 on unbacked h > 25 W/m^2K")
        ap.add_argument(
            "--no-mesh-convergence-check",
            action="store_true",
            help="Disable automatic finer-mesh verification pass when thermal margin < 5 C",
        )
        ap.add_argument(
            "--max-energy-error-pct",
            type=float,
            default=DEFAULT_MAX_ENERGY_ERR_PCT,
            help="Max allowed steady-state energy balance error %% before exit 4 (default: 5.0)",
        )
        ap.add_argument("--out", type=Path, help="Optional output path for JSON report (also printed to stdout)")
        ap.add_argument("--example-spec", action="store_true", help="Print a minimal JSON specification and exit")
        ap.add_argument("--self-test", action="store_true", help="Run live coarse-mesh Gmsh + ElmerSolver self-tests")
        args = ap.parse_args()

        if args.example_spec:
            print(EXAMPLE_SPEC)
            return 0

        if args.self_test:
            return run_self_test(args.out)

        if not args.spec or not args.spec.is_file():
            _emit_report({"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": "Missing or unreadable --spec file."}, EXIT_INCOMPLETE, args.out)
            return EXIT_INCOMPLETE

        if args.fidelity == "fast":
            fast_script = Path(__file__).resolve().parents[2] / "pcb-floorplan" / "scripts" / "thermal_green2d.py"
            if fast_script.is_file():
                cmd = [sys.executable, str(fast_script), "--input", str(args.spec)]
                if args.pcb is not None:
                    cmd.extend(["--pcb", str(args.pcb)])
                if args.strict_cooling:
                    cmd.append("--strict-cooling")
                if args.out is not None:
                    cmd.extend(["--out", str(args.out)])
                proc = subprocess.run(cmd, check=False)
                return int(proc.returncode)

        try:
            spec_raw = args.spec.read_bytes()
            spec_sha256 = hashlib.sha256(spec_raw).hexdigest()
            spec = json.loads(spec_raw.decode("utf-8"))
        except Exception as exc:
            _emit_report({"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"Invalid JSON: {exc}"}, EXIT_INCOMPLETE, args.out)
            return EXIT_INCOMPLETE

        max_eb = _finite_pos(args.max_energy_error_pct)
        if max_eb is None:
            _emit_report({"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "spec_sha256": spec_sha256, "error": "--max-energy-error-pct must be finite positive."}, EXIT_INCOMPLETE, args.out)
            return EXIT_INCOMPLETE

        rc, report = run_thermal_3d(
            spec,
            plot_path=args.plot,
            timeout_s=args.timeout,
            strict_cooling=args.strict_cooling,
            max_energy_err_pct=max_eb,
            mesh_convergence_check=(False if args.no_mesh_convergence_check else None),
            pcb_path=args.pcb,
        )
        report["spec_sha256"] = spec_sha256
        if args.pcb is not None and args.pcb.is_file() and "pcb_sha256" not in report:
            report["pcb_sha256"] = hashlib.sha256(args.pcb.read_bytes()).hexdigest()
        _emit_report(report, rc, args.out)
        return rc
    except Exception as exc:
        print(_report_json({"status": "INTERNAL_ERROR", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}, EXIT_INCOMPLETE))
        return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

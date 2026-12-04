#!/usr/bin/env python3
"""Closed-form 2D Neumann Green's function PCB board-surface thermal surrogate (v6.2.0).

Anti-fail-open hardening in v3:
- Rejects empty `sources=[]` with exit 4 (VALIDATION_INCOMPLETE) — prevents zero-source ambient fake PASS.
- Rejects negative `image_order`, NaN/Inf values, negative power, or invalid dimensions (exit 4).
- Warns (and under --strict fails with exit 4) if h_top or h_bot > 25 W/(m^2*K) without an explicit
  forced-air / heatsink cooling declaration (`board.cooling.mode` + `justification`).
- Clearly labels outputs as 2D board-surface temperature estimates (`t_board_est_c`), distinct from Tj.

Semantic exit codes:
    0 = PASS (all sources and board hotspots within thermal limits)
    3 = DESIGN_VIOLATION (thermal limit exceeded)
    4 = VALIDATION_INCOMPLETE (empty sources, invalid parameters, or unbacked high h under --strict)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable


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
    zone_area_mm2 = 0.0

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
        elif tag == "zone":
            for zc in child[1:]:
                if isinstance(zc, list) and zc and str(zc[0]) == "filled_polygon":
                    for fpc in zc[1:]:
                        if isinstance(fpc, list) and fpc and str(fpc[0]) == "pts":
                            poly = []
                            for pt in fpc[1:]:
                                if isinstance(pt, list) and len(pt) >= 3 and str(pt[0]) == "xy":
                                    try:
                                        poly.append((float(str(pt[1])), float(str(pt[2]))))
                                    except ValueError:
                                        pass
                            if len(poly) >= 3:
                                a2 = 0.0
                                for i in range(len(poly)):
                                    x1, y1 = poly[i]
                                    x2, y2 = poly[(i + 1) % len(poly)]
                                    a2 += x1 * y2 - x2 * y1
                                zone_area_mm2 += 0.5 * abs(a2)
        elif tag in ("footprint", "module"):
            fx = fy = frot = 0.0
            ref = ""
            pad_xs: list[float] = []
            pad_ys: list[float] = []
            crtyd_xs: list[float] = []
            crtyd_ys: list[float] = []
            pad_cu_mm2 = 0.0
            for fc in child[1:]:
                if not isinstance(fc, list) or not fc:
                    continue
                ft = str(fc[0])
                if ft == "at" and len(fc) >= 3:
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
                    pad_cu_mm2 += sx * sy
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
                    "x_mm": cx_mm,
                    "y_mm": cy_mm,
                    "at_x_mm": fx,
                    "at_y_mm": fy,
                    "width_mm": w_mm,
                    "height_mm": h_mm,
                    "max_width_mm": max_w_mm,
                    "max_height_mm": max_h_mm,
                    "bbox": (x0_bb, y0_bb, x1_bb, y1_bb),
                    "local_copper_fraction": min(1.0, pad_cu_mm2 / max(w_mm * h_mm, 1e-6)),
                }

    # Count thermal vias inside each footprint's expanded bounding box (+0.5 mm margin)
    for fp in footprints.values():
        x0, y0, x1, y1 = fp["bbox"]
        margin = 0.5
        v_cnt = sum(1 for vx, vy in vias if (x0 - margin) <= vx <= (x1 + margin) and (y0 - margin) <= vy <= (y1 + margin))
        fp["via_count"] = v_cnt

    board_info: dict[str, Any] = {
        "thickness_mm": thickness_mm,
        "copper_layers_count": len(cu_layers) if cu_layers else None,
        "stackup_cu_um": stackup_cu_um if stackup_cu_um else None,
        "via_count_total": len(vias),
    }
    if edge_xs and edge_ys:
        bx0, bx1 = min(edge_xs), max(edge_xs)
        by0, by1 = min(edge_ys), max(edge_ys)
        board_info["origin_x_mm"] = bx0
        board_info["origin_y_mm"] = by0
        board_info["width_mm"] = max(bx1 - bx0, 0.0)
        board_info["height_mm"] = max(by1 - by0, 0.0)
        b_area = max((bx1 - bx0) * (by1 - by0), 1e-6)
        n_l = max(len(cu_layers), 1)
        board_info["estimated_copper_coverage"] = min(1.0, zone_area_mm2 / (b_area * n_l))
    else:
        board_info["origin_x_mm"] = 0.0
        board_info["origin_y_mm"] = 0.0
        board_info["width_mm"] = None
        board_info["height_mm"] = None
        board_info["estimated_copper_coverage"] = None

    return {"board": board_info, "footprints": footprints, "vias": vias}, None


_STEFAN_BOLTZMANN = 5.670374419e-8


def _compute_enclosure_thermal_rise(
    enclosure: dict[str, Any] | None,
    total_power_w: float,
    t_amb_declared: float,
) -> tuple[float, float, dict[str, Any] | None, list[dict[str, Any]]]:
    """Compute multi-wall parallel enclosure resistance (internal film + conduction + external conv/rad) and DeltaT_enclosure.

    Includes:
      - Internal air->wall film resistance 1/(h_in * A_i) (default h_in = 4.0 W/m^2K)
      - Wall conduction t_i / (k_i * A_i)
      - External convection + linearized radiation 1/((h_conv + h_rad) * A_i) with fixed-point iteration
      - Vented enclosure natural-draft solver requiring explicit vent_area_m2 & stack_height_m (falls back to sealed without evidence)
      - Anti-bypass clamping on t_ambient_ext_c < t_ambient_c - 1.0, h_ext > 25 (natural), and k_wall > 400 W/mK
    """
    if not isinstance(enclosure, dict) or not enclosure:
        return 0.0, t_amb_declared, None, []

    enc_findings: list[dict[str, Any]] = []
    has_ext_cool_ev = bool(enclosure.get("external_cooling_evidence") or enclosure.get("cooling_evidence"))
    has_mat_ev = bool(enclosure.get("material_evidence"))
    sealed_flag = enclosure.get("sealed", True) is not False

    # Cap h_ext <= 25 W/m^2K (natural) and k_wall <= 400 W/mK unless evidence provided
    def _cap_h_ext(h_val: float) -> float:
        if not has_ext_cool_ev and h_val > 25.0:
            enc_findings.append({
                "code": "THERMAL_ENCLOSURE_PARAM_CLAMPED",
                "severity": "warning",
                "param": "h_ext_W_m2K",
                "declared": round(h_val, 3),
                "clamped": 25.0,
                "message": f"Enclosure h_ext={h_val:g} W/m^2K exceeds natural-convection cap (25.0) without cooling_evidence; clamped to 25.0.",
            })
            return 25.0
        return h_val

    def _cap_k_wall(k_val: float) -> float:
        if not has_mat_ev and k_val > 400.0:
            enc_findings.append({
                "code": "THERMAL_ENCLOSURE_PARAM_CLAMPED",
                "severity": "warning",
                "param": "wall_k_W_mK",
                "declared": round(k_val, 3),
                "clamped": 400.0,
                "message": f"Enclosure wall_k={k_val:g} W/mK exceeds physical upper bound (400.0) without material_evidence; clamped to 400.0.",
            })
            return 400.0
        return k_val

    h_in_default = _finite_pos(enclosure.get("h_in_W_m2K", 4.0)) or 4.0
    if not has_ext_cool_ev and h_in_default > 12.0:
        h_in_default = 12.0
    emissivity = _finite_any(enclosure.get("emissivity", 0.85))
    emissivity = 0.85 if emissivity is None else min(max(float(emissivity), 0.0), 1.0)

    # Anti-bypass on t_ambient_ext_c < t_ambient_c - 1.0
    t_ext_raw = enclosure.get("t_ambient_ext_c", enclosure.get("external_ambient_c"))
    t_ext_val = _finite_any(t_ext_raw)
    if t_ext_val is None:
        t_ext = t_amb_declared
    elif t_ext_val < t_amb_declared - 1.0 and not has_ext_cool_ev:
        enc_findings.append({
            "code": "THERMAL_ENCLOSURE_AMBIENT_CLAMPED",
            "severity": "warning",
            "t_ambient_ext_declared_c": round(t_ext_val, 3),
            "t_ambient_c": round(t_amb_declared, 3),
            "message": (
                f"Enclosure t_ambient_ext_c={t_ext_val:.2f} °C is below board t_ambient_c={t_amb_declared:.2f} °C "
                "without external_cooling_evidence; clamping t_ext to t_ambient_c."
            ),
        })
        t_ext = max(t_ext_val, t_amb_declared)
    else:
        t_ext = float(t_ext_val)

    # Collect wall geometry (area_m2, t_m, k_w, h_conv_ext, h_in)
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
            t_i_mm = _finite_any(w.get("thickness_mm", enclosure.get("wall_thickness_mm", 2.0)))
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
            t_m = max(0.0, float(_finite_any(enclosure.get("wall_thickness_mm", 2.0)) or 2.0)) * 1e-3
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

    # Fixed-point iteration for linearized external radiation h_rad = eps * sigma * (T_s^2 + T_inf^2) * (T_s + T_inf)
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
                "code": "THERMAL_VENT_EVIDENCE_MISSING",
                "severity": "warning",
                "message": (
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
        # Natural draft energy balance: P = rho * c_p * C_d * A_v * sqrt(2*g*H*dT/T_inf) * dT + dT / R_walls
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
            "code": "SEALED_ENCLOSURE_AMBIENT_UNDERESTIMATED",
            "severity": "warning",
            "t_ambient_declared_c": round(t_amb_declared, 3),
            "t_ambient_ext_c": round(t_ext, 3),
            "delta_t_enclosure_c": round(delta_t_enc, 3),
            "t_ambient_effective_c": round(t_amb_eff, 3),
            "r_enclosure_c_per_w": round(r_enc_eff, 4),
            "message": (
                f"Enclosure internal air rise +{delta_t_enc:.2f} °C (R_enc={r_enc_eff:.2f} °C/W, "
                f"h_in={h_in_default:.1f}, h_rad={h_rad:.2f} W/m^2K, P_total={total_power_w:.2f} W) "
                f"raises effective internal ambient to {t_amb_eff:.2f} °C "
                f"(vs declared t_ambient_c={t_amb_declared:.2f} °C); applying {t_amb_eff:.2f} °C to thermal checks."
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
        eta = eff_raw / 100.0 if eff_raw > 1.0 and eff_raw < 100.0 else eff_raw
        if 0.0 < eta < 1.0:
            p_bounds.append((p_out * (1.0 / eta - 1.0), f"P_out*(1/eta-1) ({p_out:g}*(1/{eta:g}-1))"))

    if not p_bounds:
        return 0.0, None
    best_p, best_expr = max(p_bounds, key=lambda item: item[0])
    return best_p, best_expr


EXIT_PASS = 0
EXIT_VIOLATION = 3
EXIT_INCOMPLETE = 4

K_FR4_W_MK = 0.30
K_CU_W_MK = 385.0
NATURAL_CONVECTION_WARN_LIMIT = 25.0


def _bessel_i0_as(x: float) -> float:
    ax = abs(x)
    if ax < 3.75:
        t = (ax / 3.75) ** 2
        return 1.0 + t * (3.5156229 + t * (3.0899424 + t * (1.2067492 + t * (0.2659732 + t * (0.0360768 + t * 0.0045813)))))
    t = 3.75 / ax
    return (math.exp(ax) / math.sqrt(ax)) * (
        0.39894228 + t * (0.01328592 + t * (0.00225319 + t * (-0.00157565 + t * (0.00916281 + t * (-0.02057706 + t * (0.02635537 + t * (-0.01647633 + t * 0.00392377)))))))
    )


def _bessel_k0_as(x: float) -> float:
    if x <= 0.0:
        raise ValueError("K_0(x) requires x > 0")
    if x > 700.0:
        return 0.0
    if x <= 2.0:
        t = (x / 2.0) ** 2
        return -math.log(x / 2.0) * _bessel_i0_as(x) + (
            -0.57721566 + t * (0.42278420 + t * (0.23069756 + t * (0.03488590 + t * (0.00262698 + t * (0.00010750 + t * 0.00000740)))))
        )
    t = 2.0 / x
    return (math.exp(-x) / math.sqrt(x)) * (
        1.25331414 + t * (-0.07832358 + t * (0.02189568 + t * (-0.01062446 + t * (0.00587872 + t * (-0.00251540 + t * 0.00053208)))))
    )


def _bessel_i1_as(x: float) -> float:
    ax = abs(x)
    if ax < 3.75:
        t = (ax / 3.75) ** 2
        return ax * (0.5 + t * (0.87890594 + t * (0.51498869 + t * (0.15084934 + t * (0.02658733 + t * (0.00301532 + t * 0.00032411))))))
    t = 3.75 / ax
    return (math.exp(ax) / math.sqrt(ax)) * (
        0.39894228 + t * (-0.03988024 + t * (-0.00362018 + t * (0.00163801 + t * (-0.01031555 + t * (0.02282967 + t * (-0.02895312 + t * (0.01787654 - t * 0.00420059)))))))
    )


def _bessel_k1_as(x: float) -> float:
    if x <= 0.0:
        raise ValueError("K_1(x) requires x > 0")
    if x > 700.0:
        return 0.0
    if x <= 2.0:
        t = (x / 2.0) ** 2
        return math.log(x / 2.0) * _bessel_i1_as(x) + (1.0 / x) * (
            1.0 + t * (0.15443144 + t * (-0.67278579 + t * (-0.18156897 + t * (-0.01919402 + t * (-0.00110404 - t * 0.00004686)))))
        )
    t = 2.0 / x
    return (math.exp(-x) / math.sqrt(x)) * (
        1.25331414 + t * (0.23498619 + t * (-0.03655620 + t * (0.01504268 + t * (-0.00780353 + t * (0.00325614 - t * 0.00068245)))))
    )


def _get_k0() -> tuple[Callable[[float], float], str]:
    try:
        from scipy.special import k0 as scipy_k0  # type: ignore

        return lambda v: float(scipy_k0(v)), "scipy.special.k0"
    except ImportError:
        return _bessel_k0_as, "abramowitz_stegun_fallback"


def _get_k1() -> Callable[[float], float]:
    try:
        from scipy.special import k1 as scipy_k1  # type: ignore

        return lambda v: float(scipy_k1(v))
    except ImportError:
        return _bessel_k1_as


def _disk_center_kernel(ma: float, k1_fn: Callable[[float], float]) -> float:
    """Exact 2D Green's kernel at the center of a uniform disk of radius a: (2/(ma)^2)*[1 - ma*K1(ma)]."""
    if ma <= 1e-4:
        # Smooth small-argument series limit: -(ln(ma/2) + gamma) + 1/2 - (ma^2/8)*(ln(ma/2) + gamma - 5/4)
        g = math.log(max(ma, 1e-12) * 0.5) + 0.5772156649015329
        return -g + 0.5 - (ma * ma / 8.0) * (g - 1.25)
    return (2.0 / (ma * ma)) * (1.0 - ma * k1_fn(ma))


def _finite_pos(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
        return f if (math.isfinite(f) and f > 0.0) else None
    except (TypeError, ValueError):
        return None


def _finite_any(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


DEFAULT_STACKUPS: dict[int, list[dict[str, float]]] = {
    2: [
        {"thickness_um": 35.0, "coverage": 0.40},
        {"thickness_um": 35.0, "coverage": 0.55},
    ],
    4: [
        {"thickness_um": 35.0, "coverage": 0.40},
        {"thickness_um": 35.0, "coverage": 0.85},
        {"thickness_um": 35.0, "coverage": 0.65},
        {"thickness_um": 35.0, "coverage": 0.40},
    ],
    6: [
        {"thickness_um": 35.0, "coverage": 0.40},
        {"thickness_um": 35.0, "coverage": 0.85},
        {"thickness_um": 35.0, "coverage": 0.45},
        {"thickness_um": 35.0, "coverage": 0.45},
        {"thickness_um": 35.0, "coverage": 0.85},
        {"thickness_um": 35.0, "coverage": 0.40},
    ],
}


def compute_k_eff_with_meta(board: dict[str, Any], layers_override: int | None = None) -> tuple[float, dict[str, Any]]:
    if "k_eff_W_mK" in board and layers_override is None:
        k_val = float(board["k_eff_W_mK"])
        if not (math.isfinite(k_val) and k_val > 0.0):
            raise ValueError(f"Invalid k_eff_W_mK={board['k_eff_W_mK']!r}")
        return k_val, {"stackup_source": "explicit_k_eff", "layers": board.get("layers")}

    t_total_m = float(board.get("thickness_mm", 1.6)) * 1e-3
    if "copper_layers" in board and layers_override is None:
        cu_layers = board["copper_layers"]
        if not isinstance(cu_layers, list) or not cu_layers:
            raise ValueError("board.copper_layers must be a non-empty list.")
        src_tag = "explicit_copper_layers"
        n_layers = len(cu_layers)
    else:
        n_layers = int(layers_override if layers_override is not None else board.get("layers", 4))
        if n_layers not in DEFAULT_STACKUPS:
            raise ValueError(f"Unsupported default layer count {n_layers} (use 2, 4, or 6, or pass explicit copper_layers).")
        cu_layers = DEFAULT_STACKUPS[n_layers]
        src_tag = f"default_{n_layers}L"

    k_cu = float(board.get("k_cu_W_mK", K_CU_W_MK))
    k_fr4 = float(board.get("k_fr4_W_mK", K_FR4_W_MK))
    if not (math.isfinite(k_cu) and k_cu > 0.0 and math.isfinite(k_fr4) and k_fr4 > 0.0):
        raise ValueError("k_cu_W_mK and k_fr4_W_mK must be finite positive numbers.")
    cu_eff_m = 0.0
    cu_raw_m = 0.0
    for idx, layer in enumerate(cu_layers):
        t_um = float(layer.get("thickness_um", 35.0))
        cov = float(layer.get("coverage", 0.5))
        if not (math.isfinite(t_um) and t_um >= 0.0):
            raise ValueError(f"Invalid copper_layers[{idx}].thickness_um={t_um!r}")
        if not (math.isfinite(cov) and 0.0 <= cov <= 1.0):
            raise ValueError(f"copper_layers[{idx}].coverage must be in [0.0, 1.0], got {cov!r}")
        t_cu = t_um * 1e-6
        cu_raw_m += t_cu
        cu_eff_m += t_cu * cov
    if cu_raw_m > t_total_m + 1e-9:
        raise ValueError(f"Total copper thickness ({cu_raw_m * 1e3:.3f} mm) exceeds board thickness ({t_total_m * 1e3:.3f} mm).")
    fr4_m = max(0.0, t_total_m - cu_raw_m)
    k_eff = (k_cu * cu_eff_m + k_fr4 * fr4_m) / t_total_m
    return k_eff, {"stackup_source": src_tag, "layers": n_layers, "copper_layers": cu_layers}


def compute_k_eff(board: dict[str, Any], layers_override: int | None = None) -> float:
    k_eff, _ = compute_k_eff_with_meta(board, layers_override=layers_override)
    return k_eff


def _image_coords_1d(coord: float, length: float, order: int) -> list[float]:
    imgs: list[float] = []
    for k in range(-order, order + 1):
        imgs.append(2.0 * k * length + coord)
        imgs.append(2.0 * k * length - coord)
    return imgs


def evaluate_thermal(
    spec: dict[str, Any],
    strict_cooling: bool = False,
    layers_override: int | None = None,
    pcb_path: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    pcb_sha256: str | None = None
    pcb_geom: dict[str, Any] | None = None
    if pcb_path is not None:
        if pcb_path.is_file():
            pcb_sha256 = hashlib.sha256(pcb_path.read_bytes()).hexdigest()
        pcb_geom, pcb_err = _extract_pcb_thermal_geometry(pcb_path)
        if pcb_err or pcb_geom is None:
            rep_e: dict[str, Any] = {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": pcb_err or "Failed to extract thermal geometry from --pcb.",
            }
            if pcb_sha256 is not None:
                rep_e["pcb_sha256"] = pcb_sha256
            return EXIT_INCOMPLETE, rep_e

    if not isinstance(spec, dict):
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": "Spec must be a JSON object with 'board'."}
    if spec.get("_example_template"):
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "code": "EXAMPLE_SPEC_UNMODIFIED",
            "error": (
                "Refused to run with unmodified --example-spec template (_example_template: true). "
                "Edit the thermal spec for your project and remove '_example_template'."
            ),
        }
    if not isinstance(spec.get("board"), dict):
        if pcb_geom is not None:
            spec = dict(spec)
            spec["board"] = {}
        else:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": "Spec must be a JSON object with 'board'."}

    sources_raw = spec.get("sources")
    if not isinstance(sources_raw, list) or len(sources_raw) == 0:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": "sources list is empty; refusing ambient-only fake PASS.",
        }

    image_order = spec.get("image_order", 3)
    if isinstance(image_order, bool) or not isinstance(image_order, int) or image_order < 0 or image_order > 12:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": f"image_order must be an integer in [0, 12], got {image_order!r}.",
        }

    k0_fn, k0_backend = _get_k0()
    k1_fn = _get_k1()
    board = dict(spec["board"])
    extra_findings: list[dict[str, Any]] = []
    if pcb_geom is not None:
        pb = pcb_geom["board"]
        # Cross-check explicit spec board dimensions / layer count against --pcb BEFORE filling blanks
        if board.get("width_mm") is not None and pb.get("width_mm"):
            sw = _finite_pos(board.get("width_mm"))
            if sw is not None and abs(sw - float(pb["width_mm"])) > 1.5:
                extra_findings.append({
                    "code": "THERMAL_SPEC_PCB_MISMATCH",
                    "severity": "error",
                    "field": "board.width_mm",
                    "spec_mm": round(sw, 3),
                    "pcb_mm": round(float(pb["width_mm"]), 3),
                    "message": (
                        f"Spec board.width_mm ({sw:.2f} mm) disagrees with --pcb Edge.Cuts width "
                        f"({float(pb['width_mm']):.2f} mm) by > 1.5 mm."
                    ),
                })
        if board.get("height_mm") is not None and pb.get("height_mm"):
            sh = _finite_pos(board.get("height_mm"))
            if sh is not None and abs(sh - float(pb["height_mm"])) > 1.5:
                extra_findings.append({
                    "code": "THERMAL_SPEC_PCB_MISMATCH",
                    "severity": "error",
                    "field": "board.height_mm",
                    "spec_mm": round(sh, 3),
                    "pcb_mm": round(float(pb["height_mm"]), 3),
                    "message": (
                        f"Spec board.height_mm ({sh:.2f} mm) disagrees with --pcb Edge.Cuts height "
                        f"({float(pb['height_mm']):.2f} mm) by > 1.5 mm."
                    ),
                })
        pcb_layers = pb.get("copper_layers_count")
        if pcb_layers:
            spec_layers = len(board["copper_layers"]) if isinstance(board.get("copper_layers"), list) else board.get("layers")
            if spec_layers is not None and not isinstance(spec_layers, bool):
                try:
                    if int(spec_layers) != int(pcb_layers):
                        extra_findings.append({
                            "code": "THERMAL_SPEC_PCB_MISMATCH",
                            "severity": "error",
                            "field": "board.layers",
                            "spec_layers": int(spec_layers),
                            "pcb_layers": int(pcb_layers),
                            "message": (
                                f"Spec declares {int(spec_layers)} copper layers, disagreeing with "
                                f"--pcb ({int(pcb_layers)} copper layers)."
                            ),
                        })
                except (TypeError, ValueError):
                    pass

        if board.get("width_mm") is None and pb.get("width_mm"):
            board["width_mm"] = pb["width_mm"]
        if board.get("height_mm") is None and pb.get("height_mm"):
            board["height_mm"] = pb["height_mm"]
        if "origin_x_mm" not in board and pb.get("origin_x_mm") is not None:
            board["origin_x_mm"] = pb["origin_x_mm"]
        if "origin_y_mm" not in board and pb.get("origin_y_mm") is not None:
            board["origin_y_mm"] = pb["origin_y_mm"]
        if "thickness_mm" not in board and pb.get("thickness_mm"):
            board["thickness_mm"] = pb["thickness_mm"]
        if "layers" not in board and "copper_layers" not in board and pb.get("copper_layers_count") in DEFAULT_STACKUPS:
            board["layers"] = pb["copper_layers_count"]
    def _b_or_top(*keys: str, default: Any = None) -> Any:
        for k in keys:
            if k in board and board[k] is not None:
                return board[k]
        for k in keys:
            if k in spec and spec[k] is not None:
                return spec[k]
        return default

    lx_mm = _finite_pos(board.get("width_mm"))
    ly_mm = _finite_pos(board.get("height_mm"))
    ox_mm = _finite_any(board.get("origin_x_mm", 0.0))
    oy_mm = _finite_any(board.get("origin_y_mm", 0.0))
    t_mm = _finite_pos(board.get("thickness_mm", 1.6))
    h_conv_def = _b_or_top("h_conv_W_m2K", "h_conv_w_m2k")
    h_top = _finite_pos(_b_or_top("h_top_W_m2K", "h_top_w_m2k", "h_top", default=(h_conv_def if h_conv_def is not None else 10.0)))
    h_bot = _finite_pos(_b_or_top("h_bot_W_m2K", "h_bot_w_m2k", "h_bot", default=(h_conv_def if h_conv_def is not None else 8.0)))
    if None in (lx_mm, ly_mm, t_mm, h_top, h_bot):
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": "Board dimensions, thickness, h_top_W_m2K, and h_bot_W_m2K must be finite positive numbers.",
        }
    if ox_mm is None or oy_mm is None:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": "board.origin_x_mm and board.origin_y_mm must be finite numbers.",
        }
    assert lx_mm and ly_mm and t_mm and h_top and h_bot

    lx, ly, t_m = lx_mm * 1e-3, ly_mm * 1e-3, t_mm * 1e-3
    try:
        k_eff, stackup_meta = compute_k_eff_with_meta(board, layers_override=layers_override)
    except Exception as exc:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"Invalid copper stackup: {exc}"}

    # With --pcb, constrain explicit k_eff_W_mK to realistic stackup-derived upper bound unless evidence provided
    if pcb_geom is not None and "k_eff_W_mK" in board and not (board.get("k_evidence") or board.get("stackup_evidence")):
        pb = pcb_geom["board"]
        n_cu = int(pb.get("copper_layers_count") or 4)
        t_pcb_mm = float(pb.get("thickness_mm") or t_mm)
        stack_um = pb.get("stackup_cu_um")
        if isinstance(stack_um, list) and len(stack_um) >= 1:
            cu_max_mm = sum(float(u) for u in stack_um) * 1e-3
        else:
            # Conservative upper bound assuming up to 2 oz (70 um) on every copper layer at 100% coverage
            cu_max_mm = n_cu * 0.070
        cu_max_mm = min(cu_max_mm, t_pcb_mm)
        k_eff_upper = 1.25 * (K_CU_W_MK * cu_max_mm + K_FR4_W_MK * max(0.0, t_pcb_mm - cu_max_mm)) / max(t_pcb_mm, 1e-6)
        if k_eff > k_eff_upper:
            extra_findings.append({
                "code": "THERMAL_SPEC_PCB_MISMATCH",
                "severity": "error",
                "field": "board.k_eff_W_mK",
                "spec_k_eff_W_mK": round(k_eff, 3),
                "pcb_upper_bound_W_mK": round(k_eff_upper, 3),
                "message": (
                    f"Explicit k_eff_W_mK={k_eff:.2f} W/mK exceeds realistic stackup upper bound "
                    f"{k_eff_upper:.2f} W/mK for {n_cu}-layer {t_pcb_mm:.2f} mm PCB without stackup_evidence."
                ),
            })
    h_total = h_top + h_bot
    t_amb_raw = _finite_any(_b_or_top("t_ambient_c", "ambient_c", "ambient_max_c", default=25.0))
    max_board_raw = _finite_any(_b_or_top("max_board_temp_c", "max_temp_c", default=85.0))
    if t_amb_raw is None or max_board_raw is None:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": "Non-finite ambient or max_board_temp_c."}
    t_amb = float(t_amb_raw)
    max_board_temp = float(max_board_raw)
    if not (math.isfinite(k_eff) and k_eff > 0 and math.isfinite(t_amb) and math.isfinite(max_board_temp)):
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": "Non-finite k_eff or temperature limits."}

    warnings: list[str] = []
    spec_relaxations: list[dict[str, Any]] = []
    cooling = board.get("cooling") or {}
    cooling_mode = str(cooling.get("mode", "natural")).lower()
    has_cooling_decl = cooling_mode in ("forced_air", "heatsink", "conduction_chassis") and bool(
        str(cooling.get("justification", "")).strip()
    )
    forced_airflow = bool(
        board.get("forced_airflow")
        or (isinstance(cooling, dict) and cooling.get("forced_airflow"))
        or spec.get("forced_airflow")
    )
    heatsink_attached = bool(
        board.get("heatsink_attached")
        or (isinstance(cooling, dict) and cooling.get("heatsink_attached"))
        or spec.get("heatsink_attached")
    )
    if (h_top > 10.0 + 1e-9 or h_bot > 8.0 + 1e-9) and not (forced_airflow or heatsink_attached or has_cooling_decl):
        opt_msg = (
            f"Optimistic natural convection coefficients assumed (h_top={h_top:g} W/m^2K vs 10.0 baseline, "
            f"h_bot={h_bot:g} W/m^2K vs 8.0 baseline) without forced_airflow: true, heatsink_attached: true, "
            "or justified board.cooling declaration."
        )
        spec_relaxations.append(
            {
                "code": "THERMAL_H_OPTIMISTIC",
                "h_top_W_m2K": round(h_top, 3),
                "h_bot_W_m2K": round(h_bot, 3),
                "baseline_W_m2K": {"h_top_W_m2K": 10.0, "h_bot_W_m2K": 8.0},
                "message": opt_msg,
            }
        )
    if (h_top > NATURAL_CONVECTION_WARN_LIMIT or h_bot > NATURAL_CONVECTION_WARN_LIMIT) and not has_cooling_decl:
        msg = (
            f"Unbacked high convection coefficient (h_top={h_top}, h_bot={h_bot} > {NATURAL_CONVECTION_WARN_LIMIT} W/m^2K) "
            "without explicit board.cooling {mode, justification} declaration."
        )
        warnings.append(msg)
        if strict_cooling:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": msg,
                "warnings": warnings,
                "spec_relaxations": spec_relaxations,
            }

    m = math.sqrt(h_total / (k_eff * t_m))
    prefactor_base = 1.0 / (2.0 * math.pi * k_eff * t_m)
    # Adaptive per-axis image-sum convergence: sum enough reflections along each axis independently
    # (N_axis >= ceil(6.0 / (m * L_axis)), capped at 28) so high-aspect-ratio boards (e.g. 5x40 mm)
    # converge cleanly along the narrow axis, AND compute the exact 2D continuum tail integral over
    # the complement of the included rectangular image box [-A, A] x [-B, B] via polar quadrature:
    #   tail_factor = (2/pi) * int_0^(pi/2) u(theta) * K1(u(theta)) dtheta,  u = m * min(A/cos, B/sin).
    req_order_x = math.ceil(6.0 / max(m * lx, 1e-6)) if (m * lx) < 2.5 else image_order
    req_order_y = math.ceil(6.0 / max(m * ly, 1e-6)) if (m * ly) < 2.5 else image_order
    eff_order_x = min(max(image_order, req_order_x), 28)
    eff_order_y = min(max(image_order, req_order_y), 28)
    img_half_x = (2 * eff_order_x + 1) * lx
    img_half_y = (2 * eff_order_y + 1) * ly
    _n_quad = 64
    _dth = (0.5 * math.pi) / _n_quad
    _tail_acc = 0.0
    for _qi in range(_n_quad):
        _th = (_qi + 0.5) * _dth
        _r_bnd = min(img_half_x / max(math.cos(_th), 1e-15), img_half_y / max(math.sin(_th), 1e-15))
        _u = m * _r_bnd
        if _u <= 0.0:
            _tail_acc += 1.0
        elif _u < 60.0:
            _tail_acc += _u * k1_fn(_u)
    tail_factor = (2.0 / math.pi) * _tail_acc * _dth

    sources = []
    total_power = 0.0
    pcb_fps = (pcb_geom or {}).get("footprints") or {}
    pcb_ox = float((pcb_geom or {}).get("board", {}).get("origin_x_mm") or 0.0)
    pcb_oy = float((pcb_geom or {}).get("board", {}).get("origin_y_mm") or 0.0)

    for idx, s in enumerate(sources_raw):
        if not isinstance(s, dict):
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"Source at index {idx} is not an object."}
        s_ref = str(s.get("ref", f"SRC_{idx}"))
        fp_match = pcb_fps.get(s_ref) if pcb_geom is not None else None
        if pcb_geom is not None:
            if fp_match is None:
                extra_findings.append({
                    "code": "THERMAL_SPEC_PCB_MISMATCH",
                    "severity": "error",
                    "ref": s_ref,
                    "message": f"Heat source '{s_ref}' declared in thermal spec does not exist in --pcb.",
                })
            else:
                expected_x = fp_match["x_mm"] - pcb_ox + ox_mm
                expected_y = fp_match["y_mm"] - pcb_oy + oy_mm
                if "x_mm" in s and s["x_mm"] is not None and "y_mm" in s and s["y_mm"] is not None:
                    sx_raw = _finite_any(s["x_mm"])
                    sy_raw = _finite_any(s["y_mm"])
                    if sx_raw is not None and sy_raw is not None:
                        d_err = math.hypot(sx_raw - expected_x, sy_raw - expected_y)
                        if d_err > 2.0:
                            extra_findings.append({
                                "code": "THERMAL_SPEC_PCB_MISMATCH",
                                "severity": "error",
                                "ref": s_ref,
                                "spec_xy_mm": [round(sx_raw, 3), round(sy_raw, 3)],
                                "pcb_xy_mm": [round(expected_x, 3), round(expected_y, 3)],
                                "offset_mm": round(d_err, 3),
                                "message": (
                                    f"Heat source '{s_ref}' spec coordinates ({sx_raw:.2f}, {sy_raw:.2f}) mm disagree "
                                    f"with --pcb footprint ({expected_x:.2f}, {expected_y:.2f}) mm by {d_err:.2f} mm (> 2.0 mm)."
                                ),
                            })
                decl_vias = s.get("via_count", s.get("thermal_via_count"))
                if decl_vias is not None and not isinstance(decl_vias, bool):
                    try:
                        dv = int(decl_vias)
                        av = int(fp_match["via_count"])
                        if dv > 0 and (av == 0 or dv >= 2 * av):
                            extra_findings.append({
                                "code": "THERMAL_SPEC_PCB_MISMATCH",
                                "severity": "error",
                                "ref": s_ref,
                                "declared_via_count": dv,
                                "pcb_via_count": av,
                                "message": (
                                    f"Heat source '{s_ref}' claims {dv} thermal vias, >= 2x the {av} via(s) "
                                    "actually found under this footprint in --pcb."
                                ),
                            })
                    except (TypeError, ValueError):
                        pass

        try:
            p_w = float(s.get("power_w", -1.0))
            if "x_mm" in s and s["x_mm"] is not None:
                x_mm_v = float(s["x_mm"])
            elif fp_match is not None:
                x_mm_v = float(fp_match["x_mm"] - pcb_ox + ox_mm)
            else:
                raise KeyError("x_mm")
            if "y_mm" in s and s["y_mm"] is not None:
                y_mm_v = float(s["y_mm"])
            elif fp_match is not None:
                y_mm_v = float(fp_match["y_mm"] - pcb_oy + oy_mm)
            else:
                raise KeyError("y_mm")
            max_t_v = float(s.get("max_temp_c", max_board_temp))
            if "r0_mm" in s:
                r0_mm_v = float(s["r0_mm"])
                if not (math.isfinite(r0_mm_v) and r0_mm_v > 0.0):
                    raise ValueError(f"Invalid r0_mm={r0_mm_v}")
                if fp_match is not None:
                    fp_span = max(float(fp_match.get("max_width_mm", fp_match["width_mm"])), float(fp_match.get("max_height_mm", fp_match["height_mm"])), 1.0)
                    if 2.0 * r0_mm_v > 1.25 * fp_span + 1e-6:
                        extra_findings.append({
                            "code": "THERMAL_SPEC_PCB_MISMATCH",
                            "severity": "error",
                            "ref": s_ref,
                            "field": "r0_mm",
                            "spec_diam_mm": round(2.0 * r0_mm_v, 3),
                            "pcb_bbox_max_mm": round(fp_span, 3),
                            "message": (
                                f"Heat source '{s_ref}' diameter 2*r0={2.0*r0_mm_v:.2f} mm exceeds --pcb footprint "
                                f"span {fp_span:.2f} mm by > 25%."
                            ),
                        })
                r0_m = r0_mm_v * 1e-3
            else:
                def_w = fp_match["width_mm"] if fp_match is not None else 3.0
                def_h = fp_match["height_mm"] if fp_match is not None else 3.0
                w_mm_v = float(s.get("width_mm", def_w))
                h_mm_v = float(s.get("height_mm", def_h))
                if not (math.isfinite(w_mm_v) and math.isfinite(h_mm_v) and w_mm_v > 0.0 and h_mm_v > 0.0):
                    raise ValueError(f"Invalid source width/height=({w_mm_v}, {h_mm_v})")
                if fp_match is not None:
                    fp_w_lim = max(float(fp_match.get("max_width_mm", fp_match["width_mm"])), 1.0)
                    fp_h_lim = max(float(fp_match.get("max_height_mm", fp_match["height_mm"])), 1.0)
                    if ("width_mm" in s and w_mm_v > 1.25 * fp_w_lim + 1e-6) or ("height_mm" in s and h_mm_v > 1.25 * fp_h_lim + 1e-6):
                        extra_findings.append({
                            "code": "THERMAL_SPEC_PCB_MISMATCH",
                            "severity": "error",
                            "ref": s_ref,
                            "field": "width_mm/height_mm",
                            "spec_size_mm": [round(w_mm_v, 3), round(h_mm_v, 3)],
                            "pcb_size_mm": [round(fp_w_lim, 3), round(fp_h_lim, 3)],
                            "message": (
                                f"Heat source '{s_ref}' size ({w_mm_v:.2f}x{h_mm_v:.2f} mm) exceeds --pcb footprint "
                                f"({fp_w_lim:.2f}x{fp_h_lim:.2f} mm) by > 25%."
                            ),
                        })
                r0_m = max(math.sqrt(max((w_mm_v * 1e-3) * (h_mm_v * 1e-3), 1e-8) / math.pi), 0.25e-3)
        except Exception as exc:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"Invalid source {s.get('ref', idx)}: {exc}"}

        # Electrical lower-bound power check
        p_min_elec, p_min_expr = _electrical_lower_bound_power_w(s)
        if p_min_elec > 0.0 and p_w < 0.85 * p_min_elec:
            extra_findings.append({
                "code": "THERMAL_POWER_UNDERSTATED",
                "severity": "error",
                "ref": s_ref,
                "declared_power_w": round(p_w, 5),
                "electrical_min_power_w": round(p_min_elec, 5),
                "formula": p_min_expr,
                "message": (
                    f"Heat source '{s_ref}' declared power_w={p_w:.4f} W is < 85% of electrical lower bound "
                    f"P_min={p_min_elec:.4f} W ({p_min_expr})."
                ),
            })

        if not (math.isfinite(p_w) and p_w >= 0.0 and math.isfinite(x_mm_v) and math.isfinite(y_mm_v) and math.isfinite(max_t_v)):
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"Non-finite parameter on source {s.get('ref', idx)}"}
        x_local_mm = x_mm_v - ox_mm
        y_local_mm = y_mm_v - oy_mm
        if x_local_mm < -1e-9 or x_local_mm > lx_mm + 1e-9 or y_local_mm < -1e-9 or y_local_mm > ly_mm + 1e-9:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": (
                    f"Source {s.get('ref', idx)} at ({x_mm_v}, {y_mm_v}) is outside board bounds "
                    f"[{ox_mm}..{ox_mm + lx_mm}] x [{oy_mm}..{oy_mm + ly_mm}]."
                ),
            }
        x_local_mm = min(max(x_local_mm, 0.0), lx_mm)
        y_local_mm = min(max(y_local_mm, 0.0), ly_mm)
        total_power += p_w
        x_m = x_local_mm * 1e-3
        y_m = y_local_mm * 1e-3
        sources.append(
            {
                "ref": s_ref,
                "x_mm_orig": x_mm_v,
                "y_mm_orig": y_mm_v,
                "x_m": x_m,
                "y_m": y_m,
                "r0_m": r0_m,
                "power_w": p_w,
                "max_temp_c": max_t_v,
                "pcb_via_count": fp_match["via_count"] if fp_match is not None else None,
                "img_x": _image_coords_1d(x_m, lx, eff_order_x),
                "img_y": _image_coords_1d(y_m, ly, eff_order_y),
            }
        )

    # Also cross-check optional top-level thermal_vias against --pcb if present
    if pcb_geom is not None and isinstance(spec.get("thermal_vias"), list):
        for tv in spec["thermal_vias"]:
            if not isinstance(tv, dict):
                continue
            tv_ref = str(tv.get("ref") or "").strip()
            fp_tv = pcb_fps.get(tv_ref) if tv_ref else None
            decl_vc = tv.get("via_count", tv.get("count"))
            if fp_tv is not None and decl_vc is not None and not isinstance(decl_vc, bool):
                try:
                    dv = int(decl_vc)
                    av = int(fp_tv["via_count"])
                    if dv > 0 and (av == 0 or dv >= 2 * av):
                        extra_findings.append({
                            "code": "THERMAL_SPEC_PCB_MISMATCH",
                            "severity": "error",
                            "ref": tv_ref,
                            "declared_via_count": dv,
                            "pcb_via_count": av,
                            "message": (
                                f"thermal_vias for '{tv_ref}' claims {dv} vias, >= 2x the {av} via(s) "
                                "actually found under this footprint in --pcb."
                            ),
                        })
                except (TypeError, ValueError):
                    pass

    if total_power <= 0.0:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": "Total dissipated power across all sources is 0 W; refusing zero-power fake PASS.",
        }

    # Multi-wall parallel enclosure thermal resistance & effective internal ambient
    enc_cfg = spec.get("enclosure") if isinstance(spec.get("enclosure"), dict) else board.get("enclosure")
    delta_t_enc, t_amb_eff, enc_model, enc_findings = _compute_enclosure_thermal_rise(enc_cfg, total_power, t_amb)
    if enc_findings:
        extra_findings.extend(enc_findings)

    # Exact insulated-edge steady-state mean temperature rise from integrating -k*t*laplacian(T) + h_total*(T - T_amb) = q''
    board_area_m2 = lx * ly
    dt_board_mean_exact = total_power / (h_total * board_area_m2)
    t_board_mean_exact = t_amb_eff + dt_board_mean_exact
    tail_corr_total_c = dt_board_mean_exact * tail_factor

    def delta_t_from_source(src: dict[str, Any], px: float, py: float) -> float:
        if src["power_w"] == 0.0:
            return 0.0
        r0 = src["r0_m"]
        ma = m * r0
        scale = (2.0 * _bessel_i1_as(ma) / ma) if ma > 1e-4 else 1.0
        max_dist = 40.0 / max(m, 1e-12)
        acc = 0.0
        for ix in src["img_x"]:
            dx = px - ix
            if abs(dx) >= max_dist:
                continue
            dx_sq = dx * dx
            for iy in src["img_y"]:
                dy = py - iy
                if abs(dy) >= max_dist:
                    continue
                r = math.sqrt(dx_sq + dy * dy)
                if r <= 1e-12:
                    acc += _disk_center_kernel(ma, k1_fn)
                elif r < r0:
                    # Exact continuous uniform-disk Green's kernel for r < a: (2/(ma)^2)*[1 - ma*K1(ma)*I0(mr)]
                    if ma <= 1e-4:
                        acc += _disk_center_kernel(ma, k1_fn) - 0.5 * ((r / r0) ** 2)
                    else:
                        acc += (2.0 / (ma * ma)) * (1.0 - ma * k1_fn(ma) * _bessel_i0_as(m * r))
                else:
                    arg = m * r
                    if arg < 40.0:
                        acc += scale * k0_fn(arg)
        dt_tail = (src["power_w"] / (h_total * board_area_m2)) * tail_factor
        return src["power_w"] * prefactor_base * acc + dt_tail

    comp_results = []
    any_violation = any(f.get("severity") == "error" for f in extra_findings)
    for idx, src in enumerate(sources):
        self_dt = delta_t_from_source(src, src["x_m"], src["y_m"])
        coupling_dt = sum(
            delta_t_from_source(other, src["x_m"], src["y_m"]) for j, other in enumerate(sources) if j != idx
        )
        total_dt = self_dt + coupling_dt
        t_est = t_amb_eff + total_dt
        exceeds = t_est > src["max_temp_c"]
        if exceeds:
            any_violation = True
        comp_results.append(
            {
                "ref": src["ref"],
                "x_mm": round(src["x_mm_orig"], 3),
                "y_mm": round(src["y_mm_orig"], 3),
                "power_w": src["power_w"],
                "self_delta_t_c": round(self_dt, 3),
                "coupling_delta_t_c": round(coupling_dt, 3),
                "delta_t_c": round(total_dt, 3),
                "t_board_est_c": round(t_est, 3),
                "t_est_c": round(t_est, 3),
                "max_temp_c": src["max_temp_c"],
                "margin_c": round(src["max_temp_c"] - t_est, 3),
                "exceeds_limit": exceeds,
            }
        )

    nx = max(3, int(spec.get("grid_nx", 21)))
    ny = max(3, int(spec.get("grid_ny", 15)))
    grid_samples = []
    for ix in range(nx):
        gx = lx * ix / (nx - 1)
        for iy in range(ny):
            gy = ly * iy / (ny - 1)
            dt = sum(delta_t_from_source(s, gx, gy) for s in sources)
            grid_samples.append((t_amb_eff + dt, dt, ox_mm + gx * 1e3, oy_mm + gy * 1e3))

    grid_samples.sort(key=lambda item: item[0], reverse=True)
    top_hotspots = [
        {"x_mm": round(gx, 2), "y_mm": round(gy, 2), "delta_t_c": round(dt, 3), "t_board_est_c": round(t_est, 3)}
        for t_est, dt, gx, gy in grid_samples[:5]
    ]
    peak_board_temp = max(
        [t_board_mean_exact]
        + [c["t_board_est_c"] for c in comp_results]
        + ([top_hotspots[0]["t_board_est_c"]] if top_hotspots else [t_amb_eff])
    )
    if peak_board_temp > max_board_temp:
        any_violation = True

    rc = EXIT_VIOLATION if any_violation else EXIT_PASS
    out_rep: dict[str, Any] = {
        "status": "THERMAL_LIMIT_EXCEEDED" if any_violation else "PASS",
        "exit_code": rc,
        "fidelity": "fast",
        "passed": rc == EXIT_PASS,
        "model_scope": "2d_board_surface_estimate_not_tj",
        "k0_backend": k0_backend,
        "warnings": warnings,
        "spec_relaxations": spec_relaxations,
        "extra_findings": extra_findings,
        "enclosure_model": enc_model,
        "t_ambient_effective_c": round(t_amb_eff, 3),
        "delta_t_enclosure_c": round(delta_t_enc, 3),
        "max_temp_c": round(peak_board_temp, 3),
        "board_model": {
            "width_mm": round(lx_mm, 2),
            "height_mm": round(ly_mm, 2),
            "origin_x_mm": round(ox_mm, 3),
            "origin_y_mm": round(oy_mm, 3),
            "thickness_mm": round(t_mm, 3),
            "layers": stackup_meta.get("layers"),
            "stackup_source": stackup_meta.get("stackup_source"),
            "k_eff_W_mK": round(k_eff, 3),
            "h_top_W_m2K": round(h_top, 3),
            "h_bot_W_m2K": round(h_bot, 3),
            "healing_length_mm": round((1.0 / m) * 1e3, 3),
            "t_ambient_c": t_amb,
            "t_ambient_effective_c": round(t_amb_eff, 3),
            "delta_t_enclosure_c": round(delta_t_enc, 3),
            "max_board_temp_c": max_board_temp,
            "t_board_mean_exact_c": round(t_board_mean_exact, 3),
            "image_order": image_order,
            "effective_image_order_x": eff_order_x,
            "effective_image_order_y": eff_order_y,
            "image_tail_correction_c": round(tail_corr_total_c, 4),
        },
        "peak_temp_c": round(peak_board_temp, 3),
        "components": sorted(comp_results, key=lambda c: c["t_board_est_c"], reverse=True),
        "top_hotspots": top_hotspots,
    }
    if pcb_sha256 is not None:
        out_rep["pcb_sha256"] = pcb_sha256
    return rc, out_rep


def _emit_report(
    report: dict[str, Any],
    out: Path | None,
    *,
    exit_code: int | None = None,
    spec_sha256: str | None = None,
) -> None:
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if exit_code is not None:
        report["exit_code"] = exit_code
    elif "exit_code" not in report:
        report["exit_code"] = EXIT_PASS
    if "spec_sha256" not in report:
        report["spec_sha256"] = spec_sha256
    if "spec_relaxations" not in report:
        report["spec_relaxations"] = []
    findings = [{"code": "UNBACKED_COOLING", "severity": "warning", "message": warning}
                for warning in report.get("warnings", [])]
    for ef in report.pop("extra_findings", []) or []:
        findings.append(ef)
    for relax in report.get("spec_relaxations", []):
        findings.append({
            "code": relax.get("code", "THERMAL_H_OPTIMISTIC"),
            "severity": "warning",
            "message": relax.get("message") or str(relax),
        })
    for c in report.get("components", []):
        if c["exceeds_limit"]:
            findings.append({"code": "SOURCE_TEMP_EXCEEDED", "severity": "error", "ref": c["ref"],
                             "message": f"{c['ref']} exceeds its {c['max_temp_c']:g} °C limit."})
    if "peak_temp_c" in report and report["peak_temp_c"] > report["board_model"]["max_board_temp_c"]:
        findings.append({"code": "BOARD_TEMP_EXCEEDED", "severity": "error",
                         "message": f"Peak board temperature is {report['peak_temp_c']:g} °C."})
    if "error" in report:
        findings.append({"code": report.get("code") or report["status"], "severity": "error", "message": report["error"]})
    report["findings"] = findings
    report.setdefault("passed", report.get("exit_code", EXIT_PASS) == EXIT_PASS)
    report.setdefault("fidelity", "fast")
    data = json.dumps(report, indent=2)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(data + "\n", encoding="utf-8")
    print(data)


def run_self_test(out: Path | None = None) -> int:
    base_board = {"width_mm": 60.0, "height_mm": 40.0, "thickness_mm": 1.6, "t_ambient_c": 25.0, "max_board_temp_c": 85.0}
    rc_empty, _ = evaluate_thermal({"board": base_board, "sources": []})
    rc_neg_img, _ = evaluate_thermal(
        {"board": base_board, "image_order": -1, "sources": [{"ref": "U1", "x_mm": 30, "y_mm": 20, "power_w": 1.0}]}
    )
    rc_high_h, out_high_h = evaluate_thermal(
        {
            "board": {**base_board, "h_top_W_m2K": 140.0},
            "sources": [{"ref": "U1", "x_mm": 30, "y_mm": 20, "power_w": 1.0}],
        },
        strict_cooling=False,
    )
    rc_ctr, res_ctr = evaluate_thermal(
        {"board": base_board, "sources": [{"ref": "U1", "x_mm": 30.0, "y_mm": 20.0, "width_mm": 4.0, "height_mm": 4.0, "power_w": 1.0}], "grid_nx": 9, "grid_ny": 7}
    )
    rc_crn, res_crn = evaluate_thermal(
        {"board": base_board, "sources": [{"ref": "U1", "x_mm": 3.0, "y_mm": 3.0, "width_mm": 4.0, "height_mm": 4.0, "power_w": 1.0}], "grid_nx": 9, "grid_ny": 7}
    )
    # Translated KiCad board origin (100, 100) must produce identical physics to (0, 0)!
    shifted_board = {**base_board, "origin_x_mm": 100.0, "origin_y_mm": 100.0}
    rc_shift, res_shift = evaluate_thermal(
        {"board": shifted_board, "sources": [{"ref": "U1", "x_mm": 130.0, "y_mm": 120.0, "width_mm": 4.0, "height_mm": 4.0, "power_w": 1.0}], "grid_nx": 9, "grid_ny": 7}
    )
    rc_shift_oob, _ = evaluate_thermal(
        {"board": shifted_board, "sources": [{"ref": "U1", "x_mm": 30.0, "y_mm": 20.0, "power_w": 1.0}]}
    )
    # Unmodified --example-spec poison guard
    rc_ex, out_ex = evaluate_thermal({
        "_example_template": True,
        "board": base_board,
        "sources": [{"ref": "U1", "x_mm": 10.0, "y_mm": 10.0, "power_w": 0.1}],
    })
    origin_shift_ok = (
        rc_shift == EXIT_PASS
        and abs(res_shift["components"][0]["delta_t_c"] - res_ctr["components"][0]["delta_t_c"]) < 1e-6
        and res_shift["components"][0]["x_mm"] == 130.0
        and res_shift["components"][0]["y_mm"] == 120.0
        and res_shift["board_model"]["origin_x_mm"] == 100.0
        and res_shift["board_model"]["origin_y_mm"] == 100.0
        and rc_shift_oob == EXIT_INCOMPLETE
    )
    # v6.2.0: optimistic h_top > 10 / h_bot > 8 warning in spec_relaxations (suppressed by forced_airflow / heatsink_attached)
    rc_opt, out_opt = evaluate_thermal(
        {
            "board": {**base_board, "h_top_W_m2K": 15.0, "h_bot_W_m2K": 8.0},
            "sources": [{"ref": "U1", "x_mm": 30.0, "y_mm": 20.0, "power_w": 1.0}],
        }
    )
    rc_opt_air, out_opt_air = evaluate_thermal(
        {
            "board": {**base_board, "h_top_W_m2K": 15.0, "h_bot_W_m2K": 8.0, "forced_airflow": True},
            "sources": [{"ref": "U1", "x_mm": 30.0, "y_mm": 20.0, "power_w": 1.0}],
        }
    )
    optimistic_h_ok = (
        rc_opt == EXIT_PASS
        and any(r.get("code") == "THERMAL_H_OPTIMISTIC" for r in out_opt.get("spec_relaxations", []))
        and rc_opt_air == EXIT_PASS
        and len(out_opt_air.get("spec_relaxations", [])) == 0
        and len(res_ctr.get("spec_relaxations", [])) == 0
    )
    example_guard_ok = rc_ex == EXIT_INCOMPLETE and out_ex.get("code") == "EXAMPLE_SPEC_UNMODIFIED"
    ok = (
        rc_empty == EXIT_INCOMPLETE
        and rc_neg_img == EXIT_INCOMPLETE
        and rc_high_h == EXIT_PASS
        and len(out_high_h.get("warnings", [])) >= 1
        and rc_ctr == EXIT_PASS
        and res_crn["components"][0]["delta_t_c"] > res_ctr["components"][0]["delta_t_c"] * 1.15
        and origin_shift_ok
        and example_guard_ok
        and optimistic_h_ok
    )
    _emit_report(
        {
            "self_test": "PASS" if ok else "FAIL",
            "empty_sources_rc": rc_empty,
            "neg_image_order_rc": rc_neg_img,
            "high_h_warnings": len(out_high_h.get("warnings", [])),
            "corner_hotter_ratio": round(
                res_crn["components"][0]["delta_t_c"] / res_ctr["components"][0]["delta_t_c"], 3
            ),
            "origin_shift_invariance_ok": origin_shift_ok,
            "example_spec_guard_ok": example_guard_ok,
            "optimistic_h_relaxation_ok": optimistic_h_ok,
        },
        out,
        exit_code=EXIT_PASS if ok else EXIT_INCOMPLETE,
    )
    return 0 if ok else 1


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="2D Neumann Green's function PCB board-surface thermal surrogate (v7.0).")
    parser.add_argument("--input", "--spec", dest="input", type=Path, help="Path to thermal_spec.json")
    parser.add_argument("--pcb", type=Path, default=None, help="Optional .kicad_pcb to auto-extract & cross-check coordinates, footprint size, and thermal vias")
    parser.add_argument("--fidelity", choices=("fast", "fem"), default="fast", help="Thermal solver fidelity (fast=2D Green's function, fem=dispatch to thermal_3d_fem.py)")
    parser.add_argument("--layers", type=int, choices=(2, 4, 6), default=None, help="Override default copper layer stackup (2|4|6)")
    parser.add_argument("--strict-cooling", action="store_true", help="Fail (exit 4) if h > 25 W/m^2K without cooling declaration")
    parser.add_argument("--self-test", action="store_true", help="Run built-in physics & anti-fail-open self-tests")
    parser.add_argument("--out", type=Path, help="Also write the JSON report here")
    parser.add_argument("--example-spec", action="store_true", help="Print a valid example thermal spec and exit")
    return parser.parse_args()


def _main_inner(args: argparse.Namespace) -> int:
    if args.example_spec:
        print(json.dumps({
            "_example_template": True,
            "board": {
                "width_mm": 65.0,
                "height_mm": 45.0,
                "origin_x_mm": 0.0,
                "origin_y_mm": 0.0,
                "thickness_mm": 1.6,
                "layers": 4,
                "t_ambient_c": 25.0,
                "max_board_temp_c": 85.0,
            },
            "sources": [{"ref": "U1", "x_mm": 10.0, "y_mm": 10.0, "width_mm": 4.0, "height_mm": 4.0, "power_w": 0.1}],
        }))
        return EXIT_PASS

    if args.self_test:
        return run_self_test(args.out)
    if not args.input:
        raise ValueError("--input is required")

    if args.fidelity == "fem":
        fem_script = Path(__file__).resolve().parents[2] / "pcb-verify-sim" / "scripts" / "thermal_3d_fem.py"
        if fem_script.is_file():
            cmd = [sys.executable, str(fem_script), "--spec", str(args.input)]
            if args.pcb is not None:
                cmd.extend(["--pcb", str(args.pcb)])
            if args.strict_cooling:
                cmd.append("--strict-cooling")
            if args.out is not None:
                cmd.extend(["--out", str(args.out)])
            proc = subprocess.run(cmd, check=False)
            return int(proc.returncode)

    spec_sha256: str | None = None
    try:
        spec_bytes = args.input.read_bytes()
        spec_sha256 = hashlib.sha256(spec_bytes).hexdigest()
        spec = json.loads(spec_bytes.decode("utf-8"))
    except Exception as exc:
        _emit_report(
            {"status": "VALIDATION_INCOMPLETE", "error": f"Failed to read input JSON: {exc}"},
            args.out,
            exit_code=EXIT_INCOMPLETE,
            spec_sha256=spec_sha256,
        )
        return EXIT_INCOMPLETE

    rc, result = evaluate_thermal(spec, strict_cooling=args.strict_cooling, layers_override=args.layers, pcb_path=args.pcb)
    if args.pcb is not None and args.pcb.is_file() and "pcb_sha256" not in result:
        result["pcb_sha256"] = hashlib.sha256(args.pcb.read_bytes()).hexdigest()
    _emit_report(result, args.out, exit_code=rc, spec_sha256=spec_sha256)
    return rc


def main() -> int:
    args = _parse_args()
    report_path = args.out
    try:
        return _main_inner(args)
    except Exception as exc:
        report = {"status": "ERROR", "exit_code": EXIT_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"}
        try:
            _emit_report(report, report_path)
        except OSError:
            _emit_report(report, None)
        return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

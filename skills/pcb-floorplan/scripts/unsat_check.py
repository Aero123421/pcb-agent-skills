#!/usr/bin/env python3
"""Deterministic 3-Stage EDA Placement Engine, CP-SAT Legalizer, CEGAR Polygon Verifier & Congestion Gate (v7.0.0).

Key v7.0.0 capabilities (universal physics & EDA contracts; zero project hardcoding):
1. `--from-pcb <board.kicad_pcb>` direct extraction of `Edge.Cuts`, keepouts, asymmetric courtyards
   across all 4 rotations `{0, 90, 180, 270}` (exact KiCad rotation + bottom-side mirror), exact
   non-rectangular Shapely polygons, pad coordinates, net connectivity, and inferred `edge_overhang`
   (`EDGE_OVERHANG_INFERRED`, never waiving pads/drills), cleanly merged with optional `--input` overrides.
2. Stage 1 (`--mode synthesize`): Spectral / Quadratic Laplacian + damped Force-Directed + Thermal-Repulsion
   continuous seed with role-weighted net hypergraph and fixed Dirichlet boundary anchors.
3. Stage 2 (`--mode legalize|synthesize|refine`): Exact pin-offset-aware multi-objective OR-Tools CP-SAT
   (`num_search_workers=1`, deterministic) with layer-aware `AddNoOverlap2D`, regions, windows, `near`
   pin-proximity, displacement caps, and **CEGAR Lazy Exact-Polygon Cuts** (inscribed rectangles +
   exact Shapely verification -> zero false UNSAT on circular holes AND zero false SAT!).
4. Stage 3 (`--mode refine`): Deterministic Large Neighborhood Search (LNS) over worst-HPWL net clusters.
5. Exact `sufficient_conflict_core` + soft-relaxed quantitative `relaxation_suggestions[]` on UNSAT.
6. Pre-routing Cutline Routing Channel Capacity Gate (auto-ratsnest cutlines from PCB/spec nets,
   `SKIPPED_NO_NETS` rules-only pre-flight), Escape-Ring Gate, Heavy-Copper Warning, Atomic Pose Export,
   and Lossless `.kicad_pcb` Pose Application (`--apply-pcb`).

Semantic exit codes:
    0 = SAT (feasible placement coordinates returned & routing/escape capacity within budget)
    1 = TOOL_MISSING_FAIL_CLOSED (`ortools` unavailable, or `kicad-cli` missing for `--apply-pcb`)
    3 = DESIGN_VIOLATION (UNSAT, courtyard area overflow >85%, or routing/escape congestion >100%)
    4 = VALIDATION_INCOMPLETE (invalid spec, unknown ref, solver timeout, or failed PCB reload/rollback)
    5 = UNSOUND_TAMPER (rules file tamper detected during promotion)
"""

from __future__ import annotations

import argparse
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
from collections import defaultdict
from pathlib import Path
from typing import Any


EXIT_SAT = 0
EXIT_TOOL_MISSING = 1
EXIT_UNSAT = 3
EXIT_INCOMPLETE = 4
EXIT_TAMPER = 5


def _mm_to_units_floor(val_mm: float, scale: float) -> int:
    return int(math.floor(val_mm * scale + 1e-9))


def _mm_to_units_ceil(val_mm: float, scale: float) -> int:
    return int(math.ceil(val_mm * scale - 1e-9))


def _mm_to_units_round(val_mm: float, scale: float) -> int:
    return int(round(val_mm * scale))


def _units_to_mm(val_u: int, scale: float) -> float:
    return round(val_u / scale, 12)


def _fmt_num(val: float) -> str:
    s = f"{val:.9f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _finite_float(val: Any, *, name: str = "value", lo: float | None = None, hi: float | None = None, strict_lo: bool = False) -> float:
    if isinstance(val, bool) or val is None:
        raise ValueError(f"{name} must be a finite number, got {val!r}")
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be a finite number, got {val!r}") from exc
    if not math.isfinite(f):
        raise ValueError(f"{name} must be finite, got {val!r}")
    if lo is not None:
        if (strict_lo and f <= lo) or (not strict_lo and f < lo):
            op = ">" if strict_lo else ">="
            raise ValueError(f"{name} must be {op} {lo}, got {f}")
    if hi is not None and f > hi:
        raise ValueError(f"{name} must be <= {hi}, got {f}")
    return f


def _find_nonfinite_path(obj: Any, path: str = "$") -> str | None:
    """Recursively reject NaN/Infinity anywhere in parsed JSON specs (fail closed)."""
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
        for idx, v in enumerate(obj):
            bad = _find_nonfinite_path(v, f"{path}[{idx}]")
            if bad is not None:
                return bad
    return None


def _footprint_depth(component: dict[str, Any]) -> Any:
    """Legacy intent used height_mm for the Y dimension of the footprint."""
    return component.get("depth_mm", component.get("height_mm"))


class _AmbiguousLegacyHeightError(ValueError):
    """Raised when legacy height_mm (without depth_mm) is passed alongside --height-keepouts."""


def _resolve_mount_height(component: dict[str, Any], *, ref: str, require_unambiguous: bool) -> float | None:
    """Resolve unambiguous vertical Z mounted height above PCB.

    - Explicit `mount_height_mm` is always preferred.
    - When `depth_mm` is also present, `height_mm` is accepted as mounted Z height for compatibility.
    - Under `--height-keepouts`, legacy `height_mm` WITHOUT `depth_mm` fails closed
      (`AMBIGUOUS_LEGACY_HEIGHT_MM`) so Y footprint dimensions are never silently conflated with Z height.
    - Returning None means mounted height was omitted (tracked in `height_unchecked_refs`).
    """
    if "mount_height_mm" in component:
        return _finite_float(component["mount_height_mm"], name=f"{ref}.mount_height_mm", lo=0.0)
    if "height_mm" in component:
        h_val = _finite_float(component["height_mm"], name=f"{ref}.height_mm", lo=0.0)
        if "depth_mm" in component:
            return h_val
        if require_unambiguous:
            raise _AmbiguousLegacyHeightError(
                f"Component '{ref}' specifies legacy 'height_mm' without 'depth_mm' while --height-keepouts "
                "is active (ambiguous Y footprint vs Z mounted height). Specify explicit 'mount_height_mm' "
                "(or both 'depth_mm' and 'mount_height_mm')."
            )
    return None


_MOUNTING_HOLE_REF_RE = re.compile(r"^(H|MH|MTG)\d+$", re.IGNORECASE)
_GROUND_OR_CHASSIS_NET_RE = re.compile(
    r"^(?:"
    r"(?:A|D|P|F|S|C|E|HV|ISO|SYS|PWR|SIG|REF|DIG|ANA|CASE|ENC|MTG|BOARD|CHASSIS|EARTH|SHIELD|FRAME)?_?GND(?:[0-9]+|A|D|P|S|F|_[A-Z0-9_]+)?"
    r"|[A-Z0-9_]+_GND(?:[0-9]+)?"
    r"|(?:A|D|P)?VSS(?:[0-9]+|_[A-Z0-9_]+)?"
    r"|CHASSIS(?:_[A-Z0-9_]+)?"
    r"|EARTH(?:_[A-Z0-9_]+)?"
    r"|SHIELD(?:[0-9]*|_[A-Z0-9_]+)?"
    r"|FRAME(?:_GND)?"
    r"|PE|FG|COM"
    r")$",
    re.IGNORECASE,
)
_EDGE_CONNECTOR_REF_RE = re.compile(r"^(?:CN|TB|USB|CON|J|P)(?:\d+|_|$)", re.IGNORECASE)
_EDGE_CONNECTOR_FP_TOKENS = (
    "connector",
    "conn_",
    "usb",
    "rj45",
    "jack",
    "header",
    "terminal",
    "barrel",
    "sma",
    "bnc",
    "sdcard",
    "microsd",
    "sim_card",
    "card_edge",
    "edge_launch",
    "plug",
    "socket",
    "receptacle",
)


def _is_edge_connector_comp(comp: dict[str, Any]) -> bool:
    """Return True if `comp` is an edge-mounted or connector component exempt from non-connector SMD pad edge clearance."""
    if comp.get("edge") or comp.get("allowed_edge_overhang"):
        return True
    ref = str(comp.get("ref") or "").strip()
    if _EDGE_CONNECTOR_REF_RE.match(ref):
        return True
    fp_low = str(comp.get("footprint") or comp.get("package") or "").strip().lower()
    return any(tok in fp_low for tok in _EDGE_CONNECTOR_FP_TOKENS)


def _comp_smd_pad_edge_clearance_mm(comp: dict[str, Any], copper_edge_clr_mm: float) -> float:
    """Return required pad-to-Edge.Cuts clearance for non-connector unlocked SMD components.

    Pose-locking applied internally by `--mode verify` (`_verify_pose_locked=True`) does NOT
    exempt an unlocked non-connector SMD component from `copper_edge_clearance_mm`; only
    explicit user/CAD `fixed: true` (`_user_fixed=True`), explicit `edge_clearance_mm: 0`,
    edge connectors / overhang declarations, or mechanical mounting holes are exempt.
    """
    if comp.get("edge_clearance_mm") is not None:
        return max(0.0, float(comp["edge_clearance_mm"]))
    if copper_edge_clr_mm <= 0.0:
        return 0.0
    is_user_fixed = bool(comp["_user_fixed"]) if "_user_fixed" in comp else bool(comp.get("fixed"))
    if (
        is_user_fixed
        or comp.get("edge")
        or comp.get("allowed_edge_overhang")
        or float(comp.get("edge_overhang_mm") or 0.0) > 0.0
    ):
        return 0.0
    if _is_edge_connector_comp(comp) or _is_mechanical_mounting_hole(comp):
        return 0.0
    pads = comp.get("pads")
    if not isinstance(pads, list) or not pads:
        return 0.0
    if not any(isinstance(p, dict) and str(p.get("type", "")).lower() == "smd" for p in pads):
        return 0.0
    return float(copper_edge_clr_mm)


def _is_mechanical_mounting_hole(comp: dict[str, Any], mount_h: float | None = None) -> bool:
    """Return True if `comp` is a PCB mechanical mounting hole (NPTH or grounded PTH standoff seat).

    Mechanical mounting holes physically mate with enclosure standoffs/bosses whose exported
    height keepout has `max_height_mm <= 0.0` (contacting the PCB surface). Exempting mounting
    holes from `max_height_mm <= 0.0` boss keepouts avoids false fixed-height-keepout UNSATs
    while preserving full XY body clearance against all electrical components and still checking
    positive height keepouts if a tall fastener height (`mount_h > 0.5 mm`) is explicitly declared.
    """
    ref = str(comp.get("ref") or "").strip()
    fp = str(comp.get("footprint") or comp.get("package") or "").strip()
    fp_tail = fp.split(":", 1)[-1] if ":" in fp else fp
    fp_low = fp.lower()
    fp_tail_low = fp_tail.lower()

    if re.match(r"^(FID|TP)\d*", ref, re.IGNORECASE) or "fiducial" in fp_low or "testpoint" in fp_low:
        return False
    if mount_h is not None and mount_h > 0.5:
        return False

    # Anti-cheat: NEVER exempt any component whose pads connect to non-ground electrical signal nets
    # (prevents renaming an electrical SMD capacitor/resistor to `MountingHole_*` to bypass keepouts).
    pads = comp.get("pads")
    if isinstance(pads, list) and pads:
        for p in pads:
            if not isinstance(p, dict):
                continue
            if str(p.get("type", "")).lower() == "np_thru_hole":
                continue
            raw_net = str(p.get("net") or "").strip().lstrip("/")
            if not raw_net or raw_net.lower().startswith("unconnected-"):
                continue
            leaf_net = raw_net.rsplit("/", 1)[-1].strip()
            if not _GROUND_OR_CHASSIS_NET_RE.match(leaf_net):
                return False

    if fp_low.startswith("mountinghole") or fp_tail_low.startswith("mountinghole") or "mounting_hole" in fp_low:
        return True

    if isinstance(pads, list) and pads:
        if all(isinstance(p, dict) and str(p.get("type", "")).lower() == "np_thru_hole" for p in pads):
            return True

    if _MOUNTING_HOLE_REF_RE.match(ref):
        if comp.get("pin_count") == 0:
            return True
        if isinstance(pads, list):
            elec_nets = [
                str(p.get("net") or "").strip()
                for p in pads
                if isinstance(p, dict)
                and str(p.get("type", "")).lower() != "np_thru_hole"
                and str(p.get("net") or "").strip()
                and not str(p.get("net") or "").strip().startswith("unconnected-")
            ]
            if not elec_nets:
                return True
        if mount_h is not None and mount_h <= 0.0:
            return True
        if not pads and not fp and (mount_h is None or mount_h <= 0.0):
            return True

    return False


def _kicad_rot_pt(lx: float, ly: float, rot_deg: float, mirror_y: bool = False) -> tuple[float, float]:
    """Exact KiCad board-space rotation (CCW in Y-down screen frame) with optional bottom-side Y-mirror."""
    if mirror_y:
        ly = -ly
    r = rot_deg % 360.0
    if abs(r) < 1e-9 or abs(r - 360.0) < 1e-9:
        return (lx, ly)
    if abs(r - 90.0) < 1e-9:
        return (ly, -lx)
    if abs(r - 180.0) < 1e-9:
        return (-lx, -ly)
    if abs(r - 270.0) < 1e-9:
        return (-ly, lx)
    rad = math.radians(r)
    c, s = math.cos(rad), math.sin(rad)
    return (lx * c + ly * s, -lx * s + ly * c)


def _comp_side_flipped(c: dict[str, Any]) -> bool:
    pcb_side = c.get("_pcb_side")
    if not pcb_side:
        return False
    cur_layer = str(c.get("layer", "F.Cu"))
    cur_side = "bottom" if cur_layer.startswith("B.") else "top"
    return cur_side != str(pcb_side)


class _MissingShapelyError(RuntimeError):
    """Raised when exact polygon/circle/region/board-outline validation is required but Shapely is missing."""


def _import_shapely():
    try:
        from shapely.affinity import translate  # type: ignore
        from shapely.geometry import LineString, MultiPoint, MultiPolygon, Point, Polygon, box as shapely_box  # type: ignore
        from shapely.ops import polygonize, unary_union  # type: ignore

        return {
            "translate": translate,
            "LineString": LineString,
            "MultiPoint": MultiPoint,
            "MultiPolygon": MultiPolygon,
            "Point": Point,
            "Polygon": Polygon,
            "box": shapely_box,
            "polygonize": polygonize,
            "unary_union": unary_union,
        }
    except ImportError as exc:
        raise _MissingShapelyError(
            "Shapely is required for exact non-rectangular polygon, circle, polygonal region, "
            "or concave Edge.Cuts validation (fail-closed)."
        ) from exc


class _ExactShape:
    """Exact world/local 2D geometry combining analytic circles and Shapely polygons (with holes)."""

    __slots__ = ("circles", "poly", "bounds")

    def __init__(
        self,
        circles: list[tuple[float, float, float]],
        poly: Any,
        bounds: tuple[float, float, float, float],
    ) -> None:
        self.circles = circles
        self.poly = poly
        self.bounds = bounds


def _combine_bounds(
    circles: list[tuple[float, float, float]],
    poly: Any,
) -> tuple[float, float, float, float]:
    xs_lo: list[float] = []
    ys_lo: list[float] = []
    xs_hi: list[float] = []
    ys_hi: list[float] = []
    for cx, cy, r in circles:
        xs_lo.append(cx - r)
        ys_lo.append(cy - r)
        xs_hi.append(cx + r)
        ys_hi.append(cy + r)
    if poly is not None and not poly.is_empty:
        b = poly.bounds
        xs_lo.append(float(b[0]))
        ys_lo.append(float(b[1]))
        xs_hi.append(float(b[2]))
        ys_hi.append(float(b[3]))
    if not xs_lo:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(xs_lo), min(ys_lo), max(xs_hi), max(ys_hi))


def _circle_polygon_pts(cx: float, cy: float, radius: float, n_seg: int = 24) -> list[tuple[float, float]]:
    return [
        (cx + radius * math.cos(2.0 * math.pi * k / n_seg), cy + radius * math.sin(2.0 * math.pi * k / n_seg))
        for k in range(n_seg)
    ]


def _component_local_circles_mm(c: dict[str, Any]) -> list[tuple[float, float, float]]:
    """Return exact analytic local circles `[(cx, cy, r), ...]` for component `c`."""
    out: list[tuple[float, float, float]] = []
    raw_circs = c.get("local_circles_mm")
    if isinstance(raw_circs, list):
        for item in raw_circs:
            if isinstance(item, (list, tuple)) and len(item) >= 3:
                r = float(item[2])
                if r > 1e-9:
                    out.append((float(item[0]), float(item[1]), r))
            elif isinstance(item, dict):
                r = float(item.get("radius_mm", item.get("r", 0.0)))
                if r > 1e-9:
                    out.append((float(item.get("cx_mm", item.get("x_mm", 0.0))), float(item.get("cy_mm", item.get("y_mm", 0.0))), r))
    if not out and str(c.get("shape", "")).lower() == "circle":
        rad = c.get("radius_mm")
        if rad is None and c.get("diameter_mm") is not None:
            rad = float(c["diameter_mm"]) / 2.0
        if rad is None:
            rad = min(float(c["width_mm"]), float(_footprint_depth(c))) / 2.0
        r = max(1e-6, float(rad))
        out.append((0.0, 0.0, r))
    return out


def _component_local_polygons_struct(
    c: dict[str, Any],
) -> list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]]:
    """Return list of `(exterior_ring, [hole_ring, ...])` local polygons preserving islands & holes."""
    out: list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]] = []
    raw_multi = c.get("local_polygons_mm")
    if isinstance(raw_multi, list) and raw_multi:
        for item in raw_multi:
            if isinstance(item, dict):
                raw_ext = item.get("exterior") or []
                ext = [(float(pt[0]), float(pt[1])) for pt in raw_ext if isinstance(pt, (list, tuple)) and len(pt) >= 2]
                if len(ext) >= 3:
                    holes: list[list[tuple[float, float]]] = []
                    for h in item.get("holes") or []:
                        hr = [(float(pt[0]), float(pt[1])) for pt in h if isinstance(pt, (list, tuple)) and len(pt) >= 2]
                        if len(hr) >= 3:
                            holes.append(hr)
                    out.append((ext, holes))
            elif isinstance(item, list) and len(item) >= 3:
                ext = [(float(pt[0]), float(pt[1])) for pt in item if isinstance(pt, (list, tuple)) and len(pt) >= 2]
                if len(ext) >= 3:
                    out.append((ext, []))
        if out:
            return out
    raw_poly = c.get("local_polygon_mm")
    if isinstance(raw_poly, list) and len(raw_poly) >= 3:
        pts: list[tuple[float, float]] = []
        for pt in raw_poly:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                pts.append((float(pt[0]), float(pt[1])))
        if len(pts) >= 3:
            return [(pts, [])]
    return []


def _component_local_polygon_pts(c: dict[str, Any]) -> list[tuple[float, float]] | None:
    """Backwards-compatible single exterior polygon accessor (never shrinks circles to 24-gons when analytic circles exist)."""
    structs = _component_local_polygons_struct(c)
    if structs:
        return structs[0][0]
    return None


def _component_has_custom_geometry(c: dict[str, Any]) -> bool:
    return bool(_component_local_circles_mm(c) or _component_local_polygons_struct(c))


def _component_asym_offsets_mm(c: dict[str, Any], rot_deg: float) -> tuple[float, float, float, float]:
    """Return exact asymmetric courtyard offsets `(dx_min, dy_min, dx_max, dy_max)` at `rot_deg`."""
    mirror_y = _comp_side_flipped(c)
    circs = _component_local_circles_mm(c)
    pstructs = _component_local_polygons_struct(c)
    if circs or pstructs:
        xs_lo: list[float] = []
        ys_lo: list[float] = []
        xs_hi: list[float] = []
        ys_hi: list[float] = []
        for cx, cy, r in circs:
            rcx, rcy = _kicad_rot_pt(cx, cy, rot_deg, mirror_y=mirror_y)
            xs_lo.append(rcx - r)
            ys_lo.append(rcy - r)
            xs_hi.append(rcx + r)
            ys_hi.append(rcy + r)
        for ext, _ in pstructs:
            for px, py in ext:
                rx, ry = _kicad_rot_pt(px, py, rot_deg, mirror_y=mirror_y)
                xs_lo.append(rx)
                ys_lo.append(ry)
                xs_hi.append(rx)
                ys_hi.append(ry)
        if xs_lo:
            return (min(xs_lo), min(ys_lo), max(xs_hi), max(ys_hi))
    asym_map = c.get("courtyard_asym_mm")
    r_mod = rot_deg % 360.0
    if isinstance(asym_map, dict) and not mirror_y:
        for key in (str(int(round(r_mod))) if abs(r_mod - round(r_mod)) < 1e-6 else "", str(r_mod)):
            if key and key in asym_map:
                v = asym_map[key]
                if isinstance(v, (list, tuple)) and len(v) == 4:
                    return (float(v[0]), float(v[1]), float(v[2]), float(v[3]))
                if isinstance(v, dict) and {"min_x", "min_y", "max_x", "max_y"}.issubset(v.keys()):
                    return (float(v["min_x"]), float(v["min_y"]), float(v["max_x"]), float(v["max_y"]))
    eff_w, eff_h = _rotated_bbox_wh(float(c["width_mm"]), float(_footprint_depth(c)), rot_deg)
    return (-eff_w / 2.0, -eff_h / 2.0, eff_w / 2.0, eff_h / 2.0)


def _pad_world_rot_deg(pad: dict[str, Any], fp_rot_deg: float, mirror_y: bool = False) -> float:
    lrot = float(pad.get("local_rot_deg", pad.get("rotation_deg", 0.0)) or 0.0)
    return ((-lrot + fp_rot_deg) % 360.0) if mirror_y else ((lrot + fp_rot_deg) % 360.0)


def _stadium_world_exact_shape(
    wx: float,
    wy: float,
    sx: float,
    sy: float,
    wrot_deg: float,
    sh: dict[str, Any] | None = None,
) -> _ExactShape:
    """Build exact stadium/oval (2 end analytic circles + center rect) or exact circle."""
    if abs(sx - sy) <= 1e-7:
        r = 0.5 * max(sx, sy)
        return _ExactShape([(wx, wy, r)], None, (wx - r, wy - r, wx + r, wy + r))
    if sx > sy:
        r = 0.5 * sy
        half_len = 0.5 * (sx - sy)
        local_ends = [(-half_len, 0.0), (half_len, 0.0)]
        local_rect = [(-half_len, -r), (half_len, -r), (half_len, r), (-half_len, r)]
    else:
        r = 0.5 * sx
        half_len = 0.5 * (sy - sx)
        local_ends = [(0.0, -half_len), (0.0, half_len)]
        local_rect = [(-r, -half_len), (r, -half_len), (r, half_len), (-r, half_len)]
    circles = []
    for ex, ey in local_ends:
        rx, ry = _kicad_rot_pt(ex, ey, wrot_deg, mirror_y=False)
        circles.append((wx + rx, wy + ry, r))
    poly = None
    if sh is not None:
        rpts = []
        for px, py in local_rect:
            rx, ry = _kicad_rot_pt(px, py, wrot_deg, mirror_y=False)
            rpts.append((wx + rx, wy + ry))
        poly = sh["Polygon"](rpts)
        if not poly.is_valid:
            poly = poly.buffer(0)
    bounds = _combine_bounds(circles, poly)
    if poly is None:
        # Exact analytical bbox of rotated stadium = union of rotated end circles!
        bounds = (
            min(c[0] - c[2] for c in circles),
            min(c[1] - c[2] for c in circles),
            max(c[0] + c[2] for c in circles),
            max(c[1] + c[2] for c in circles),
        )
    return _ExactShape(circles, poly, bounds)


def _pad_and_drill_world_shapes(
    pad: dict[str, Any],
    fx: float,
    fy: float,
    fp_rot_deg: float,
    mirror_y: bool = False,
    need_shapely: bool = True,
) -> list[_ExactShape]:
    """Return exact world-space `_ExactShape` objects for a pad's copper shape and its drill hole."""
    sh = _import_shapely() if need_shapely else None
    lx = float(pad.get("lx_mm", pad.get("x_mm", 0.0)))
    ly = float(pad.get("ly_mm", pad.get("y_mm", 0.0)))
    rcx, rcy = _kicad_rot_pt(lx, ly, fp_rot_deg, mirror_y=mirror_y)
    wx, wy = fx + rcx, fy + rcy
    wrot = _pad_world_rot_deg(pad, fp_rot_deg, mirror_y=mirror_y)

    sx = max(0.0, float(pad.get("size_x_mm", 0.0) or 0.0))
    sy = max(0.0, float(pad.get("size_y_mm", 0.0) or 0.0))
    pshape = str(pad.get("shape", "rect") or "rect").lower()
    shapes: list[_ExactShape] = []

    if sx > 1e-9 and sy > 1e-9:
        if pshape == "circle" and abs(sx - sy) <= 1e-7:
            r = 0.5 * sx
            shapes.append(_ExactShape([(wx, wy, r)], None, (wx - r, wy - r, wx + r, wy + r)))
        elif pshape in ("oval", "circle"):
            shapes.append(_stadium_world_exact_shape(wx, wy, sx, sy, wrot, sh=sh))
        else:
            hx, hy = 0.5 * sx, 0.5 * sy
            rdx = float(pad.get("rect_delta_x_mm", 0.0) or 0.0)
            rdy = float(pad.get("rect_delta_y_mm", 0.0) or 0.0)
            if pshape == "trapezoid" and (abs(rdx) > 1e-9 or abs(rdy) > 1e-9):
                # KiCad pad.cpp trapezoid vertex deltas: dx modifies Y edges, dy modifies X edges
                dx_half = 0.5 * rdx
                dy_half = 0.5 * rdy
                local_corners = [
                    (-hx - dy_half, -hy - dx_half),
                    (hx + dy_half, -hy + dx_half),
                    (hx - dy_half, hy - dx_half),
                    (-hx + dy_half, hy + dx_half),
                ]
            else:
                local_corners = [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]
            wpts = []
            for px, py in local_corners:
                rx, ry = _kicad_rot_pt(px, py, wrot, mirror_y=False)
                wpts.append((wx + rx, wy + ry))
            bounds = (
                min(p[0] for p in wpts),
                min(p[1] for p in wpts),
                max(p[0] for p in wpts),
                max(p[1] for p in wpts),
            )
            poly = None
            if sh is not None:
                poly = sh["Polygon"](wpts)
                if not poly.is_valid:
                    poly = poly.buffer(0)
            shapes.append(_ExactShape([], poly, bounds))

    dr_x = float(pad.get("drill_x_mm", pad.get("drill_mm", 0.0)) or 0.0)
    dr_y = float(pad.get("drill_y_mm", dr_x) or dr_x)
    if dr_x > 1e-9 or dr_y > 1e-9:
        if dr_y <= 1e-9:
            dr_y = dr_x
        if dr_x <= 1e-9:
            dr_x = dr_y
        dox = float(pad.get("drill_offset_x_mm", 0.0) or 0.0)
        doy = float(pad.get("drill_offset_y_mm", 0.0) or 0.0)
        rdox, rdoy = _kicad_rot_pt(dox, doy, wrot, mirror_y=False)
        dwx, dwy = wx + rdox, wy + rdoy
        shapes.append(_stadium_world_exact_shape(dwx, dwy, dr_x, dr_y, wrot, sh=sh))

    return shapes


def _pad_matches_copper_layers(pad: dict[str, Any], comp_layer: str, target_layers: list[str]) -> bool:
    """Return True if this pad (or its through-hole drill) exists on any layer in `target_layers`."""
    ptype = str(pad.get("type", "") or "").lower()
    if ptype in ("thru_hole", "np_thru_hole"):
        return True
    raw_layers = pad.get("layers")
    if isinstance(raw_layers, list) and raw_layers:
        for pl in raw_layers:
            pls = str(pl).strip()
            if not pls:
                continue
            up = pls.upper()
            if up in ("*.CU", "ALL", "ALL_COPPER"):
                return True
            if up == "F&B.CU" and any(l in ("F.Cu", "B.Cu") or l.upper() in ("*.CU", "F&B.CU", "ALL") for l in target_layers):
                return True
            if pls.endswith(".Cu") and _layer_matches_keepout(pls, target_layers):
                return True
        return False
    return _layer_matches_keepout(comp_layer, target_layers)


def _component_pad_asym_offsets_mm(
    c: dict[str, Any],
    rot_deg: float,
    *,
    target_layers: list[str] | None = None,
) -> tuple[float, float, float, float] | None:
    """Return exact rotated bounding offsets `(px_min, py_min, px_max, py_max)` covering pads & drills."""
    pads = c.get("pads")
    if not isinstance(pads, list) or not pads:
        return None
    mirror_y = _comp_side_flipped(c)
    comp_layer = str(c.get("layer", "F.Cu"))
    xs_lo: list[float] = []
    ys_lo: list[float] = []
    xs_hi: list[float] = []
    ys_hi: list[float] = []
    for p in pads:
        if not isinstance(p, dict):
            continue
        if target_layers is not None and not _pad_matches_copper_layers(p, comp_layer, target_layers):
            continue
        for shp in _pad_and_drill_world_shapes(p, 0.0, 0.0, rot_deg, mirror_y=mirror_y, need_shapely=False):
            b = shp.bounds
            xs_lo.append(b[0])
            ys_lo.append(b[1])
            xs_hi.append(b[2])
            ys_hi.append(b[3])
    if not xs_lo:
        return None
    return (min(xs_lo), min(ys_lo), max(xs_hi), max(ys_hi))


def _build_world_exact_shape(c: dict[str, Any], x_mm: float, y_mm: float, rot_deg: float) -> _ExactShape:
    """Build exact world-space `_ExactShape` (analytic circles + multi-polygons with holes)."""
    sh = _import_shapely()
    Polygon = sh["Polygon"]
    shapely_box = sh["box"]
    unary_union = sh["unary_union"]

    mirror_y = _comp_side_flipped(c)
    circles: list[tuple[float, float, float]] = []
    for cx, cy, r in _component_local_circles_mm(c):
        rcx, rcy = _kicad_rot_pt(cx, cy, rot_deg, mirror_y=mirror_y)
        circles.append((x_mm + rcx, y_mm + rcy, r))

    polys = []
    for ext, holes in _component_local_polygons_struct(c):
        w_ext = []
        for lx, ly in ext:
            rx, ry = _kicad_rot_pt(lx, ly, rot_deg, mirror_y=mirror_y)
            w_ext.append((x_mm + rx, y_mm + ry))
        w_holes = []
        for hring in holes:
            wh = []
            for lx, ly in hring:
                rx, ry = _kicad_rot_pt(lx, ly, rot_deg, mirror_y=mirror_y)
                wh.append((x_mm + rx, y_mm + ry))
            if len(wh) >= 3:
                w_holes.append(wh)
        p = Polygon(w_ext, w_holes)
        if not p.is_valid:
            p = p.buffer(0)
        if not p.is_empty and p.area > 1e-12:
            polys.append(p)

    poly = unary_union(polys) if polys else None
    if not circles and poly is None:
        dx0, dy0, dx1, dy1 = _component_asym_offsets_mm(c, rot_deg)
        poly = shapely_box(x_mm + dx0, y_mm + dy0, x_mm + dx1, y_mm + dy1)

    return _ExactShape(circles, poly, _combine_bounds(circles, poly))


def _build_world_shapely_polygon(c: dict[str, Any], x_mm: float, y_mm: float, rot_deg: float):
    """Backwards-compatible wrapper returning Shapely geometry (exact polygon or buffered circle)."""
    sh = _import_shapely()
    shp = _build_world_exact_shape(c, x_mm, y_mm, rot_deg)
    parts = []
    if shp.poly is not None:
        parts.append(shp.poly)
    for cx, cy, r in shp.circles:
        parts.append(sh["Point"](cx, cy).buffer(r, quad_segs=32))
    if not parts:
        dx0, dy0, dx1, dy1 = _component_asym_offsets_mm(c, rot_deg)
        return sh["box"](x_mm + dx0, y_mm + dy0, x_mm + dx1, y_mm + dy1)
    return sh["unary_union"](parts)


def _translate_exact_shape(shp: _ExactShape, dx: float, dy: float) -> _ExactShape:
    sh = _import_shapely()
    circs = [(cx + dx, cy + dy, r) for cx, cy, r in shp.circles]
    poly = sh["translate"](shp.poly, xoff=dx, yoff=dy) if shp.poly is not None else None
    b = shp.bounds
    return _ExactShape(circs, poly, (b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy))


def _exact_shapes_violate(a: _ExactShape, b: _ExactShape, clr_mm: float) -> tuple[bool, float]:
    """Exact analytic distance & overlap test between two `_ExactShape` instances.

    - Uses exact analytic Euclidean distance for all circle-circle and circle-polygon pairs.
    - At `clr_mm == 0`, NEVER discards positive polygon intersection area with a coarse threshold
      (catches sub-micron overlaps down to `1e-12 mm^2`).
    """
    ba, bb = a.bounds, b.bounds
    if (
        ba[2] + clr_mm < bb[0] - 1e-9
        or bb[2] + clr_mm < ba[0] - 1e-9
        or ba[3] + clr_mm < bb[1] - 1e-9
        or bb[3] + clr_mm < ba[1] - 1e-9
    ):
        return False, float("inf")

    min_gap = float("inf")
    violated = False
    Point = None
    if (a.circles and b.poly is not None) or (b.circles and a.poly is not None):
        Point = _import_shapely()["Point"]

    # 1. Circle vs Circle (exact analytic)
    for cx1, cy1, r1 in a.circles:
        for cx2, cy2, r2 in b.circles:
            gap = math.hypot(cx1 - cx2, cy1 - cy2) - (r1 + r2)
            if gap < min_gap:
                min_gap = gap
            if clr_mm > 0.0:
                if gap < clr_mm - 1e-9:
                    violated = True
            else:
                if gap < -1e-9:
                    violated = True

    # 2. Circle vs Polygon (exact analytic point-to-polygon Euclidean distance)
    if a.circles and b.poly is not None and Point is not None:
        for cx, cy, r in a.circles:
            d_pt = float(b.poly.distance(Point(cx, cy)))
            gap = d_pt - r
            if gap < min_gap:
                min_gap = gap
            if clr_mm > 0.0:
                if gap < clr_mm - 1e-9:
                    violated = True
            else:
                if d_pt < r - 1e-9:
                    violated = True

    if b.circles and a.poly is not None and Point is not None:
        for cx, cy, r in b.circles:
            d_pt = float(a.poly.distance(Point(cx, cy)))
            gap = d_pt - r
            if gap < min_gap:
                min_gap = gap
            if clr_mm > 0.0:
                if gap < clr_mm - 1e-9:
                    violated = True
            else:
                if d_pt < r - 1e-9:
                    violated = True

    # 3. Polygon vs Polygon
    if a.poly is not None and b.poly is not None:
        dist = float(a.poly.distance(b.poly))
        if dist < min_gap:
            min_gap = dist
        if clr_mm > 0.0:
            if dist < clr_mm - 1e-9:
                violated = True
        else:
            if dist <= 1e-9 and a.poly.intersects(b.poly):
                inter_area = float(a.poly.intersection(b.poly).area)
                if inter_area > 1e-12:
                    violated = True
                    min_gap = 0.0

    return violated, min_gap


def _is_exact_shape_convex(shp: _ExactShape) -> bool:
    """Return True iff `shp` is mathematically convex (single disk or single hole-free convex polygon)."""
    if shp.circles and shp.poly is None:
        return len(shp.circles) == 1
    if not shp.circles and shp.poly is not None:
        p = shp.poly
        if p.geom_type != "Polygon" or len(p.interiors) > 0:
            return False
        ch_area = float(p.convex_hull.area)
        return abs(ch_area - float(p.area)) <= 1e-7 * max(1.0, ch_area)
    return False


def _build_keepout_exact_shape(ko: dict[str, Any]) -> _ExactShape:
    """Build exact `_ExactShape` for a keepout or copper_keepout (polygon or rectangle)."""
    sh = _import_shapely()
    ppts = ko.get("polygon_mm")
    if isinstance(ppts, list) and len(ppts) >= 3:
        poly = sh["Polygon"]([(float(p[0]), float(p[1])) for p in ppts])
        if not poly.is_valid:
            poly = poly.buffer(0)
        if not poly.is_empty and poly.area > 1e-12:
            return _ExactShape([], poly, _combine_bounds([], poly))
    kx0 = float(ko["x_min_mm"])
    ky0 = float(ko["y_min_mm"])
    kx1 = kx0 + float(ko["width_mm"])
    ky1 = ky0 + float(ko["height_mm"])
    return _ExactShape([], sh["box"](kx0, ky0, kx1, ky1), (kx0, ky0, kx1, ky1))


def _build_board_exact_outline(
    spec: dict[str, Any],
    ox_mm: float,
    oy_mm: float,
    bw_mm: float,
    bh_mm: float,
) -> tuple[Any | None, list[tuple[float, float, float]], bool]:
    """Build exact board outline `(board_poly, hole_circles, is_nonrect_board)` including concave notches & cutouts."""
    board = spec.get("board") or {}
    raw_ext = board.get("outline_polygon_mm")
    raw_holes = board.get("outline_holes_mm") or []
    raw_hcircs = board.get("outline_hole_circles_mm") or []
    hole_circles: list[tuple[float, float, float]] = [
        (float(hc[0]), float(hc[1]), float(hc[2]))
        for hc in raw_hcircs
        if isinstance(hc, (list, tuple)) and len(hc) >= 3 and float(hc[2]) > 1e-9
    ]
    has_explicit_poly = isinstance(raw_ext, list) and len(raw_ext) >= 3
    has_holes = bool(raw_holes) or bool(hole_circles)

    if not has_explicit_poly and not has_holes:
        return None, [], False

    # Quick check whether explicit polygon is simply the axis-aligned board rectangle (no Shapely needed if so!)
    if has_explicit_poly and not has_holes and len(raw_ext) == 4:
        pts = [(float(p[0]), float(p[1])) for p in raw_ext]
        xs = sorted({round(p[0], 6) for p in pts})
        ys = sorted({round(p[1], 6) for p in pts})
        if (
            len(xs) == 2
            and len(ys) == 2
            and abs(xs[0] - ox_mm) <= 1e-5
            and abs(xs[1] - (ox_mm + bw_mm)) <= 1e-5
            and abs(ys[0] - oy_mm) <= 1e-5
            and abs(ys[1] - (oy_mm + bh_mm)) <= 1e-5
        ):
            return None, [], False

    sh = _import_shapely()
    if has_explicit_poly:
        ext = [(float(p[0]), float(p[1])) for p in raw_ext]
    else:
        ext = [(ox_mm, oy_mm), (ox_mm + bw_mm, oy_mm), (ox_mm + bw_mm, oy_mm + bh_mm), (ox_mm, oy_mm + bh_mm)]
    holes = [
        [(float(pt[0]), float(pt[1])) for pt in hr if isinstance(pt, (list, tuple)) and len(pt) >= 2]
        for hr in raw_holes
        if isinstance(hr, list) and len(hr) >= 3
    ]
    bpoly = sh["Polygon"](ext, holes)
    if not bpoly.is_valid:
        bpoly = bpoly.buffer(0)
    bbox_area = max(1e-12, bw_mm * bh_mm)
    is_nonrect = bool(holes) or bool(hole_circles) or abs(float(bpoly.area) - bbox_area) > 1e-5 * max(1.0, bbox_area)
    if not is_nonrect:
        return None, [], False
    return bpoly, hole_circles, True


def _exact_shape_contained_in_polygon(
    shp: _ExactShape,
    container_poly: Any,
    hole_circles: list[tuple[float, float, float]] | None = None,
    tol: float = 1e-6,
) -> bool:
    """Return True iff `_ExactShape` lies completely inside `container_poly` (and outside any circular holes)."""
    sh = _import_shapely()
    Point = sh["Point"]
    hcircs = hole_circles or []

    for cx, cy, r in shp.circles:
        pt = Point(cx, cy)
        if not container_poly.covers(pt):
            return False
        if r > 1e-9 and float(container_poly.boundary.distance(pt)) < r - tol:
            return False
        for hx, hy, hr in hcircs:
            if math.hypot(cx - hx, cy - hy) < r + hr - tol:
                return False

    if shp.poly is not None:
        if not container_poly.buffer(tol).covers(shp.poly):
            return False
        for hx, hy, hr in hcircs:
            if float(shp.poly.distance(Point(hx, hy))) < hr - tol:
                return False

    return True


def _exact_shape_contained_in_board(
    shp: _ExactShape,
    board_poly: Any | None,
    hole_circles: list[tuple[float, float, float]],
    bx0: float,
    by0: float,
    bx1: float,
    by1: float,
    is_nonrect_board: bool,
    tol: float = 1e-6,
) -> bool:
    b = shp.bounds
    if b[0] < bx0 - tol or b[2] > bx1 + tol or b[1] < by0 - tol or b[3] > by1 + tol:
        return False
    if not is_nonrect_board or board_poly is None:
        return True
    return _exact_shape_contained_in_polygon(shp, board_poly, hole_circles=hole_circles, tol=tol)


def _component_pads_contained_in_board(
    c: dict[str, Any],
    fx: float,
    fy: float,
    rot_deg: float,
    board_poly: Any | None,
    hole_circles: list[tuple[float, float, float]],
    bx0: float,
    by0: float,
    bx1: float,
    by1: float,
    is_nonrect_board: bool,
    tol: float = 1e-4,
    edge_clearance_mm: float = 0.0,
) -> tuple[bool, str]:
    """Verify ALL copper pads and drill holes of component `c` lie strictly inside exact `Edge.Cuts`
    (with optional `edge_clearance_mm` inset for non-connector SMD pads).
    """
    pads = c.get("pads")
    if not isinstance(pads, list) or not pads:
        return True, ""
    mirror_y = _comp_side_flipped(c)
    clr = max(0.0, float(edge_clearance_mm))
    inset_poly = None
    if clr > 0.0 and is_nonrect_board and board_poly is not None:
        inset_poly = board_poly.buffer(-clr)
        if inset_poly.is_empty:
            return False, f"copper_edge_clearance {clr:.3f} mm collapses board outline"
    inset_holes = [(hx, hy, hr + clr) for hx, hy, hr in hole_circles] if clr > 0.0 else hole_circles
    for p in pads:
        if not isinstance(p, dict):
            continue
        pnum = str(p.get("num", ""))
        apply_clr = clr > 0.0 and str(p.get("type", "")).lower() == "smd"
        p_bx0 = bx0 + clr if apply_clr else bx0
        p_by0 = by0 + clr if apply_clr else by0
        p_bx1 = bx1 - clr if apply_clr else bx1
        p_by1 = by1 - clr if apply_clr else by1
        p_poly = inset_poly if (apply_clr and inset_poly is not None) else board_poly
        p_holes = inset_holes if apply_clr else hole_circles
        for shp in _pad_and_drill_world_shapes(p, fx, fy, rot_deg, mirror_y=mirror_y, need_shapely=is_nonrect_board):
            if not _exact_shape_contained_in_board(
                shp, p_poly, p_holes, p_bx0, p_by0, p_bx1, p_by1, is_nonrect_board, tol=tol
            ):
                b = shp.bounds
                if apply_clr:
                    return (
                        False,
                        f"SMD pad '{pnum}' bounds [{b[0]:.4f}, {b[1]:.4f}, {b[2]:.4f}, {b[3]:.4f}] "
                        f"violate copper_edge_clearance ({clr:.3f} mm) from Edge.Cuts",
                    )
                return False, f"pad/drill '{pnum}' bounds [{b[0]:.4f}, {b[1]:.4f}, {b[2]:.4f}, {b[3]:.4f}] protrude outside Edge.Cuts"
    return True, ""


def _exact_pin_world_xy(
    c: dict[str, Any],
    x_mm: float,
    y_mm: float,
    rot_deg: float,
    pin_num: str | None,
) -> tuple[float, float]:
    """Return exact unrounded world `(x, y)` of pin `pin_num` (or component center if `pin_num` is None)."""
    if pin_num is not None:
        mirror_y = _comp_side_flipped(c)
        for p in c.get("pads") or []:
            if isinstance(p, dict) and str(p.get("num", "")) == str(pin_num):
                lx = float(p.get("lx_mm", p.get("x_mm", 0.0)))
                ly = float(p.get("ly_mm", p.get("y_mm", 0.0)))
                rx, ry = _kicad_rot_pt(lx, ly, rot_deg, mirror_y=mirror_y)
                return (x_mm + rx, y_mm + ry)
    return (x_mm, y_mm)


def _compute_inscribed_box_for_shape(
    c: dict[str, Any],
    rot_deg: float,
    mirror_y: bool = False,
) -> tuple[bool, float, tuple[float, float, float, float]]:
    """Return `(is_nonrect_cegar, fill_ratio, inscribed_offsets)` for component `c` at `rot_deg`.

    Removes the old 85% fill-ratio shortcut: ONLY exact axis-aligned rectangles (`fill_ratio >= 0.999999`,
    single hole-free polygon, no analytic circles) are treated as rectangular. Every circular,
    chamfered, L-shaped, U-shaped, holed, or multi-island footprint gets a strictly inscribed
    rectangle for CP-SAT + exact CEGAR verification so there are ZERO false UNSATs AND ZERO false SATs!
    """
    circs = _component_local_circles_mm(c)
    pstructs = _component_local_polygons_struct(c)
    outer = _component_asym_offsets_mm(c, rot_deg)
    if not circs and not pstructs:
        return False, 1.0, outer

    bbox_area = max(1e-12, (outer[2] - outer[0]) * (outer[3] - outer[1]))

    # Fast exact analytic path for single pure circle!
    if len(circs) == 1 and not pstructs:
        cx, cy, r = circs[0]
        rcx, rcy = _kicad_rot_pt(cx, cy, rot_deg, mirror_y=mirror_y)
        hs = (r / math.sqrt(2.0)) * 0.995
        fill_ratio = (math.pi * r * r) / bbox_area
        return True, fill_ratio, (rcx - hs, rcy - hs, rcx + hs, rcy + hs)

    sh = _import_shapely()
    Point = sh["Point"]
    shapely_box = sh["box"]
    shp = _build_world_exact_shape(c, 0.0, 0.0, rot_deg)
    outer = shp.bounds
    bbox_area = max(1e-12, (outer[2] - outer[0]) * (outer[3] - outer[1]))

    # Build combined Shapely polygon for inscribed-box search
    parts = []
    if shp.poly is not None:
        parts.append(shp.poly)
    for cx, cy, r in shp.circles:
        # Shrink buffered circle slightly by inscribed polygon sagitta so any covered box is strictly inside true circle!
        parts.append(Point(cx, cy).buffer(r * 0.998, quad_segs=32))
    if not parts:
        return False, 1.0, outer
    geom = sh["unary_union"](parts)
    if geom.is_empty or geom.area <= 1e-12:
        return False, 1.0, outer

    fill_ratio = float(geom.area) / bbox_area
    # ONLY treat as pure axis-aligned rectangle if truly rectangular (no circles, no holes, single polygon, ~100% fill)
    if (
        not shp.circles
        and shp.poly is not None
        and shp.poly.geom_type == "Polygon"
        and len(shp.poly.interiors) == 0
        and fill_ratio >= 0.999999
    ):
        return False, fill_ratio, outer

    # Collect interior candidate anchors across all component polygons (supports MultiPolygon & holes!)
    sub_polys = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
    anchors: list[tuple[float, float]] = []
    for sp in sub_polys:
        if sp.is_empty or sp.area <= 1e-12:
            continue
        c_pt = sp.centroid
        if sp.contains(c_pt):
            anchors.append((float(c_pt.x), float(c_pt.y)))
        rep_pt = sp.representative_point()
        anchors.append((float(rep_pt.x), float(rep_pt.y)))
        try:
            from shapely.ops import polylabel  # type: ignore

            pl_pt = polylabel(sp, tolerance=0.02)
            anchors.append((float(pl_pt.x), float(pl_pt.y)))
        except Exception:
            pass

    bw = outer[2] - outer[0]
    bh = outer[3] - outer[1]
    best_area = -1.0
    best_box: tuple[float, float, float, float] | None = None
    aspect_pairs = [(1.0, 1.0), (1.0, 0.5), (0.5, 1.0), (1.0, 0.25), (0.25, 1.0), (bw, bh)]

    for ax, ay in anchors:
        r_in = float(geom.boundary.distance(Point(ax, ay)))
        if r_in > 1e-4:
            hs = r_in / math.sqrt(2.0) * 0.99
            cand = (ax - hs, ay - hs, ax + hs, ay + hs)
            if geom.covers(shapely_box(*cand)):
                area = 4.0 * hs * hs
                if area > best_area:
                    best_area = area
                    best_box = cand
        for rx_w, ry_w in aspect_pairs:
            norm = max(rx_w, ry_w, 1e-9)
            ux = (rx_w / norm) * max(bw, bh) * 0.5
            uy = (ry_w / norm) * max(bw, bh) * 0.5
            lo, hi = 0.0, 1.0
            for _ in range(18):
                mid = 0.5 * (lo + hi)
                b = shapely_box(ax - mid * ux, ay - mid * uy, ax + mid * ux, ay + mid * uy)
                if geom.covers(b):
                    lo = mid
                else:
                    hi = mid
            if lo > 1e-4:
                t = lo * 0.99
                cand = (ax - t * ux, ay - t * uy, ax + t * ux, ay + t * uy)
                if geom.covers(shapely_box(*cand)):
                    area = (cand[2] - cand[0]) * (cand[3] - cand[1])
                    if area > best_area:
                        best_area = area
                        best_box = cand

    if best_box is None:
        ax, ay = anchors[0] if anchors else (0.5 * (outer[0] + outer[2]), 0.5 * (outer[1] + outer[3]))
        best_box = (ax - 1e-4, ay - 1e-4, ax + 1e-4, ay + 1e-4)
    return True, fill_ratio, best_box


def _compute_inscribed_box_for_poly(
    local_pts: list[tuple[float, float]],
    rot_deg: float,
    mirror_y: bool = False,
) -> tuple[bool, float, tuple[float, float, float, float]]:
    """Backwards-compatible wrapper around `_compute_inscribed_box_for_shape`."""
    dummy = {"local_polygon_mm": local_pts, "width_mm": 1.0, "depth_mm": 1.0}
    return _compute_inscribed_box_for_shape(dummy, rot_deg, mirror_y=mirror_y)


def _check_region_membership(spec: dict[str, Any], comps: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Map each component ref to all assigned `regions[]` entries (by region_id, refs, or prefixes)."""
    regions = spec.get("regions") or []
    if not isinstance(regions, list) or not regions:
        return {}
    by_id: dict[str, dict[str, Any]] = {}
    for idx, reg in enumerate(regions):
        if isinstance(reg, dict):
            rid = str(reg.get("id") or f"region_{idx}")
            by_id[rid] = reg
    ref_to_regions: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in comps:
        ref = str(c["ref"])
        seen_rids: set[str] = set()
        cid_reg = c.get("region_id") or c.get("region")
        if cid_reg and str(cid_reg) in by_id:
            seen_rids.add(str(cid_reg))
            ref_to_regions[ref].append(by_id[str(cid_reg)])
        for idx, reg in enumerate(regions):
            if not isinstance(reg, dict):
                continue
            rid = str(reg.get("id") or f"region_{idx}")
            if rid in seen_rids:
                continue
            refs_list = [str(r) for r in (reg.get("refs") or [])]
            prefixes = [str(p) for p in (reg.get("prefixes") or [])]
            matched = ref in refs_list or any(ref.startswith(p) for p in prefixes if p)
            if matched:
                seen_rids.add(rid)
                ref_to_regions[ref].append(reg)
    return dict(ref_to_regions)


def _region_bbox(reg: dict[str, Any]) -> tuple[float, float, float, float]:
    poly_pts = reg.get("polygon_mm")
    if isinstance(poly_pts, list) and len(poly_pts) >= 3:
        xs = [float(p[0]) for p in poly_pts]
        ys = [float(p[1]) for p in poly_pts]
        return (min(xs), min(ys), max(xs), max(ys))
    x0 = float(reg["x_min_mm"])
    y0 = float(reg["y_min_mm"])
    x1 = float(reg["x_max_mm"]) if "x_max_mm" in reg else x0 + float(reg["width_mm"])
    y1 = float(reg["y_max_mm"]) if "y_max_mm" in reg else y0 + float(reg["height_mm"])
    return (x0, y0, x1, y1)


def _effective_board_bounds_for_comp(
    c: dict[str, Any],
    bx0: float,
    by0: float,
    bx1: float,
    by1: float,
    edge_ko_mm: float,
) -> tuple[float, float, float, float, dict[str, Any] | None]:
    """Return `(min_x, min_y, max_x, max_y, overhang_dict)` for component courtyard bounds."""
    eff_ko = 0.0 if (c.get("edge") or c.get("fixed") or c.get("allowed_edge_overhang")) else edge_ko_mm
    lo_x, lo_y, hi_x, hi_y = bx0 + eff_ko, by0 + eff_ko, bx1 - eff_ko, by1 - eff_ko
    ovh = c.get("allowed_edge_overhang")
    if isinstance(ovh, dict) and ovh.get("edge"):
        edge = str(ovh["edge"]).lower()
        max_ov = max(0.0, float(ovh.get("max_overhang_mm", 0.0)))
        if edge == "left":
            lo_x = bx0 - max_ov
        elif edge == "right":
            hi_x = bx1 + max_ov
        elif edge == "bottom":
            lo_y = by0 - max_ov
        elif edge == "top":
            hi_y = by1 + max_ov
        return lo_x, lo_y, hi_x, hi_y, ovh
    return lo_x, lo_y, hi_x, hi_y, None


def _check_fixed_components_exact(
    spec: dict[str, Any],
    comps: list[dict[str, Any]],
    mount_heights: dict[str, float | None],
    height_keepouts: list[dict[str, Any]],
    *,
    ox_mm: float,
    oy_mm: float,
    bw_mm: float,
    bh_mm: float,
    default_clr_mm: float,
    mode: str | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """Exact unrounded floating-point feasibility check for fixed:true components.

    Catches sub-grid overlaps, exact analytic circle/polygon overlaps, concave Edge.Cuts pad/drill
    protrusions (NEVER waiving pads/drills even under `allowed_edge_overhang`), polygonal regions,
    layer-specific `copper_keepouts` (`pads not_allowed`), and exact unrounded `near[]` pin distances
    BEFORE CP-SAT so grid rounding can NEVER mask a real geometric violation on fixed components.
    """
    eps = 1e-9
    fixed_boxes: dict[str, dict[str, Any]] = {}
    for c in comps:
        if not c.get("fixed"):
            continue
        # In non-verify modes, if fixed position explicitly allows multiple rotations, defer to CP-SAT
        if mode != "verify":
            raw_ar = c.get("allowed_rotations") or c.get("allowed_rotations_deg")
            if isinstance(raw_ar, list) and len(raw_ar) > 1:
                continue
        ref = str(c["ref"])
        fx = float(c["x_mm"])
        fy = float(c["y_mm"])
        rot_deg = float(c.get("rotation_deg", 0.0))
        dx0, dy0, dx1, dy1 = _component_asym_offsets_mm(c, rot_deg)
        is_nonrect = False
        if _component_has_custom_geometry(c):
            is_nonrect, _, _ = _compute_inscribed_box_for_shape(c, rot_deg, mirror_y=_comp_side_flipped(c))
        fixed_boxes[ref] = {
            "comp": c,
            "ref": ref,
            "fx": fx,
            "fy": fy,
            "rot_deg": rot_deg,
            "x0": fx + dx0,
            "y0": fy + dy0,
            "x1": fx + dx1,
            "y1": fy + dy1,
            "layer": str(c.get("layer", "F.Cu")),
            "tht": bool(c.get("through_hole", False)),
            "mount_h": mount_heights.get(ref),
            "is_nonrect": is_nonrect,
            "_shape": None,
        }

    if not fixed_boxes:
        return [], []

    def _get_fb_shape(fb: dict[str, Any]) -> _ExactShape:
        if fb["_shape"] is None:
            fb["_shape"] = _build_world_exact_shape(fb["comp"], fb["fx"], fb["fy"], fb["rot_deg"])
        return fb["_shape"]

    core_map: dict[str, str] = {}
    violations: list[dict[str, Any]] = []

    def add_core(cid: str, reason: str) -> None:
        core_map.setdefault(cid, reason)

    bx0, by0, bx1, by1 = ox_mm, oy_mm, ox_mm + bw_mm, oy_mm + bh_mm
    board_poly, board_hole_circles, is_nonrect_board = _build_board_exact_outline(spec, ox_mm, oy_mm, bw_mm, bh_mm)
    ref_regions = _check_region_membership(spec, comps)
    board_cfg_fx = spec.get("board") or {}
    raw_cec_fx = board_cfg_fx.get("copper_edge_clearance_mm")
    if raw_cec_fx is None:
        raw_cec_fx = board_cfg_fx.get("edge_clearance_mm")
    if raw_cec_fx is None and isinstance(spec.get("routing_budget"), dict):
        raw_cec_fx = spec["routing_budget"].get("edge_clearance_mm")
    copper_edge_clr_fx = max(0.0, float(raw_cec_fx)) if raw_cec_fx is not None else 0.0

    # 1. Board bounds (with allowed_edge_overhang + ALWAYS strict exact pad/drill Edge.Cuts containment!) & edges & regions
    for ref, fb in fixed_boxes.items():
        c = fb["comp"]
        lo_x, lo_y, hi_x, hi_y, ovh = _effective_board_bounds_for_comp(c, bx0, by0, bx1, by1, 0.0)
        if fb["x0"] < lo_x - eps or fb["x1"] > hi_x + eps or fb["y0"] < lo_y - eps or fb["y1"] > hi_y + eps:
            add_core(f"fixed:{ref}", f"{ref} locked at ({fb['fx']}, {fb['fy']}) mm")
            add_core(f"bounds:{ref}", f"{ref} ({c['width_mm']}x{_footprint_depth(c)}mm) must lie inside board outline")
            violations.append({
                "code": "EXACT_FIXED_OUT_OF_BOUNDS",
                "ref": ref,
                "detail": f"Fixed {ref} exact rect [{fb['x0']:.4f}, {fb['y0']:.4f}, {fb['x1']:.4f}, {fb['y1']:.4f}] exceeds board [{lo_x:.4f}, {lo_y:.4f}, {hi_x:.4f}, {hi_y:.4f}].",
            })
        elif is_nonrect_board and ovh is None:
            if not _exact_shape_contained_in_board(
                _get_fb_shape(fb), board_poly, board_hole_circles, bx0, by0, bx1, by1, True
            ):
                add_core(f"fixed:{ref}", f"{ref} locked at ({fb['fx']}, {fb['fy']}) mm")
                add_core(f"bounds:{ref}", f"{ref} must lie strictly inside concave Edge.Cuts outline")
                violations.append({
                    "code": "EXACT_FIXED_CONCAVE_OUT_OF_BOUNDS",
                    "ref": ref,
                    "detail": f"Fixed {ref} courtyard extends outside concave/holed Edge.Cuts board polygon.",
                })

        if ovh is not None:
            edge_o = str(ovh.get("edge", "")).lower()
            min_inb = max(0.0, float(ovh.get("min_inboard_anchor_mm", 0.0)))
            inb_ok = (
                (edge_o == "left" and fb["x1"] >= bx0 + min_inb - eps)
                or (edge_o == "right" and fb["x0"] <= bx1 - min_inb + eps)
                or (edge_o == "bottom" and fb["y1"] >= by0 + min_inb - eps)
                or (edge_o == "top" and fb["y0"] <= by1 - min_inb + eps)
            )
            if not inb_ok:
                add_core(f"fixed:{ref}", f"{ref} locked at ({fb['fx']}, {fb['fy']}) mm")
                add_core(f"bounds:{ref}", f"{ref} fails min_inboard_anchor_mm ({min_inb} mm) on {edge_o} edge")
                violations.append({
                    "code": "EXACT_FIXED_OVERHANG_ANCHOR_INSUFFICIENT",
                    "ref": ref,
                    "detail": f"Fixed {ref} has insufficient inboard anchor (< {min_inb} mm) on '{edge_o}' edge.",
                })

        # ALWAYS enforce strict exact pad & drill containment inside Edge.Cuts (plus copper_edge_clearance_mm for unlocked non-connector SMDs!)
        pad_ec_mm = _comp_smd_pad_edge_clearance_mm(c, copper_edge_clr_fx)
        pads_ok, pads_msg = _component_pads_contained_in_board(
            c,
            fb["fx"],
            fb["fy"],
            fb["rot_deg"],
            board_poly,
            board_hole_circles,
            bx0,
            by0,
            bx1,
            by1,
            is_nonrect_board,
            edge_clearance_mm=pad_ec_mm,
        )
        if not pads_ok:
            add_core(f"fixed:{ref}", f"{ref} locked at ({fb['fx']}, {fb['fy']}) mm")
            add_core(
                f"pad_bounds:{ref}",
                f"{ref} pads/drills must remain inside Edge.Cuts (clearance >= {pad_ec_mm:g} mm)"
                if pad_ec_mm > 0.0
                else f"{ref} pads/drills must lie strictly inside Edge.Cuts",
            )
            violations.append({
                "code": "EXACT_FIXED_PADS_OUT_OF_BOUNDS",
                "ref": ref,
                "edge_clearance_mm": pad_ec_mm,
                "detail": f"Fixed {ref} {pads_msg}.",
            })

        edge = c.get("edge")
        if edge:
            em = float(c.get("edge_margin_mm", 0.0))
            edge_ok = (
                (edge == "left" and abs(fb["x0"] - (bx0 + em)) <= 1e-6)
                or (edge == "right" and abs(fb["x1"] - (bx1 - em)) <= 1e-6)
                or (edge == "bottom" and abs(fb["y0"] - (by0 + em)) <= 1e-6)
                or (edge == "top" and abs(fb["y1"] - (by1 - em)) <= 1e-6)
            )
            if not edge_ok:
                add_core(f"fixed:{ref}", f"{ref} locked at ({fb['fx']}, {fb['fy']}) mm")
                add_core(f"edge:{ref}:{edge}", f"{ref} must sit on {edge} edge")
                violations.append({
                    "code": "EXACT_FIXED_EDGE_MISMATCH",
                    "ref": ref,
                    "detail": f"Fixed {ref} does not sit on requested '{edge}' edge (margin {em} mm).",
                })

        # Regions check on fixed components (both bbox AND exact polygonal region containment!)
        for reg in ref_regions.get(ref, []):
            rid = str(reg.get("id", "region"))
            rx0, ry0, rx1, ry1 = _region_bbox(reg)
            out_of_reg = fb["x0"] < rx0 - eps or fb["x1"] > rx1 + eps or fb["y0"] < ry0 - eps or fb["y1"] > ry1 + eps
            if not out_of_reg and isinstance(reg.get("polygon_mm"), list) and len(reg["polygon_mm"]) >= 3:
                sh = _import_shapely()
                rpoly = sh["Polygon"]([(float(p[0]), float(p[1])) for p in reg["polygon_mm"]])
                if not rpoly.is_valid:
                    rpoly = rpoly.buffer(0)
                if not _exact_shape_contained_in_polygon(_get_fb_shape(fb), rpoly, tol=1e-6):
                    out_of_reg = True
            if out_of_reg:
                add_core(f"fixed:{ref}", f"{ref} locked at ({fb['fx']}, {fb['fy']}) mm")
                add_core(f"region:{ref}:{rid}", f"{ref} must lie inside region '{rid}'")
                violations.append({
                    "code": "EXACT_FIXED_REGION_VIOLATION",
                    "ref": ref,
                    "region_id": rid,
                    "detail": f"Fixed {ref} rect [{fb['x0']:.4f}, {fb['y0']:.4f}, {fb['x1']:.4f}, {fb['y1']:.4f}] lies outside region '{rid}'.",
                })

    # 2. Ordinary footprint keepouts (exact contour distance for non-rectangular footprints & polygonal keepouts!)
    for ko in spec.get("keepouts", []):
        kid = str(ko["id"])
        kx0 = float(ko["x_min_mm"])
        ky0 = float(ko["y_min_mm"])
        kx1 = kx0 + float(ko["width_mm"])
        ky1 = ky0 + float(ko["height_mm"])
        if kx1 <= kx0 or ky1 <= ky0:
            continue
        ko_layers = _normalize_layer_list(ko.get("layers"), ["F.Cu", "B.Cu"])
        ko_all = bool(ko.get("all_layers", False))
        ko_is_poly = isinstance(ko.get("polygon_mm"), list) and len(ko["polygon_mm"]) >= 3
        ko_shape: _ExactShape | None = None
        for ref, fb in fixed_boxes.items():
            if not (ko_all or fb["tht"] or _layer_matches_keepout(fb["layer"], ko_layers)):
                continue
            if not (fb["x1"] > kx0 + eps and fb["x0"] < kx1 - eps and fb["y1"] > ky0 + eps and fb["y0"] < ky1 - eps):
                continue
            if fb["is_nonrect"] or ko_is_poly:
                if ko_shape is None:
                    ko_shape = _build_keepout_exact_shape(ko)
                viol, _ = _exact_shapes_violate(_get_fb_shape(fb), ko_shape, 0.0)
                if not viol:
                    continue
            ox_ov = min(fb["x1"], kx1) - max(fb["x0"], kx0)
            oy_ov = min(fb["y1"], ky1) - max(fb["y0"], ky0)
            add_core(f"fixed:{ref}", f"{ref} locked at ({fb['fx']}, {fb['fy']}) mm")
            add_core(f"keepout:{ref}:{kid}", f"{ref} ({fb['layer']}) must not enter keepout {kid}")
            violations.append({
                "code": "EXACT_FIXED_KEEPOUT_OVERLAP",
                "ref": ref,
                "keepout_id": kid,
                "overlap_mm": [round(ox_ov, 6), round(oy_ov, 6)],
                "detail": f"Fixed {ref} overlaps keepout '{kid}' by ({ox_ov:.4f}, {oy_ov:.4f}) mm.",
            })

    # 2b. Copper keepouts with `(pads not_allowed)`: check ONLY layer-matching pads/drills (NEVER full THT courtyard!)
    for cko in spec.get("copper_keepouts", []) or []:
        if not isinstance(cko, dict) or not cko.get("pads_not_allowed"):
            continue
        kid = str(cko.get("id", "copper_ko"))
        kx0 = float(cko["x_min_mm"])
        ky0 = float(cko["y_min_mm"])
        kx1 = kx0 + float(cko["width_mm"])
        ky1 = ky0 + float(cko["height_mm"])
        if kx1 <= kx0 or ky1 <= ky0:
            continue
        cko_layers = _normalize_layer_list(cko.get("layers"), ["F.Cu", "B.Cu"])
        cko_shape: _ExactShape | None = None
        for ref, fb in fixed_boxes.items():
            c = fb["comp"]
            pads = c.get("pads")
            if not isinstance(pads, list) or not pads:
                continue
            # Quick bbox reject against component pads on matching layers
            poff = _component_pad_asym_offsets_mm(c, fb["rot_deg"], target_layers=cko_layers)
            if poff is None:
                continue
            px0, py0, px1, py1 = fb["fx"] + poff[0], fb["fy"] + poff[1], fb["fx"] + poff[2], fb["fy"] + poff[3]
            if not (px1 > kx0 + eps and px0 < kx1 - eps and py1 > ky0 + eps and py0 < ky1 - eps):
                continue
            if cko_shape is None:
                cko_shape = _build_keepout_exact_shape(cko)
            mirror_y = _comp_side_flipped(c)
            hit_pad = None
            for p in pads:
                if not isinstance(p, dict) or not _pad_matches_copper_layers(p, fb["layer"], cko_layers):
                    continue
                for pshp in _pad_and_drill_world_shapes(p, fb["fx"], fb["fy"], fb["rot_deg"], mirror_y=mirror_y, need_shapely=True):
                    viol, _ = _exact_shapes_violate(pshp, cko_shape, 0.0)
                    if viol:
                        hit_pad = str(p.get("num", ""))
                        break
                if hit_pad is not None:
                    break
            if hit_pad is not None:
                add_core(f"fixed:{ref}", f"{ref} locked at ({fb['fx']}, {fb['fy']}) mm")
                add_core(f"pad_keepout:{ref}:{kid}", f"{ref} pad '{hit_pad}' enters pads-not-allowed copper keepout {kid}")
                violations.append({
                    "code": "EXACT_FIXED_PAD_KEEPOUT_OVERLAP",
                    "ref": ref,
                    "pad": hit_pad,
                    "keepout_id": kid,
                    "detail": f"Fixed {ref} pad '{hit_pad}' overlaps pads-not-allowed copper keepout '{kid}'.",
                })

    # 3. Height keepouts (exact contour check for non-rectangular footprints!)
    for ko in height_keepouts:
        kid = str(ko["id"])
        kx0 = float(ko["x_min_mm"])
        ky0 = float(ko["y_min_mm"])
        kx1 = kx0 + float(ko["width_mm"])
        ky1 = ky0 + float(ko["height_mm"])
        max_h = float(ko["max_height_mm"])
        hk_shape: _ExactShape | None = None
        for ref, fb in fixed_boxes.items():
            mh = fb["mount_h"]
            if fb["layer"] not in ko["layers"] or mh is None or mh <= max_h + eps:
                continue
            if max_h <= 0.0 + eps and _is_mechanical_mounting_hole(fb["comp"], mh):
                continue
            if not (fb["x1"] > kx0 + eps and fb["x0"] < kx1 - eps and fb["y1"] > ky0 + eps and fb["y0"] < ky1 - eps):
                continue
            if fb["is_nonrect"]:
                if hk_shape is None:
                    hk_shape = _build_keepout_exact_shape(ko)
                viol, _ = _exact_shapes_violate(_get_fb_shape(fb), hk_shape, 0.0)
                if not viol:
                    continue
            ox_ov = min(fb["x1"], kx1) - max(fb["x0"], kx0)
            oy_ov = min(fb["y1"], ky1) - max(fb["y0"], ky0)
            add_core(f"fixed:{ref}", f"{ref} locked at ({fb['fx']}, {fb['fy']}) mm")
            add_core(f"height_keepout:{ref}:{kid}", f"{ref} ({mh:g} mm) exceeds {kid}'s {max_h:g} mm limit")
            violations.append({
                "code": "EXACT_FIXED_HEIGHT_KEEPOUT_OVERLAP",
                "ref": ref,
                "keepout_id": kid,
                "mount_height_mm": mh,
                "max_height_mm": max_h,
                "overlap_mm": [round(ox_ov, 6), round(oy_ov, 6)],
                "detail": f"Fixed {ref} (height {mh:g} mm > {max_h:g} mm) overlaps height keepout '{kid}' by ({ox_ov:.4f}, {oy_ov:.4f}) mm.",
            })

    # 4. Fixed-vs-fixed pairwise overlap (exact analytic circles + zero-threshold polygon intersection!)
    intra_block_clr: dict[tuple[str, str], float] = {}
    for blk in spec.get("rigid_blocks", []):
        int_clr = max(0.0, float(blk.get("internal_clearance_mm", 0.0)))
        block_refs = [str(blk["anchor"])] + [str(m["ref"]) for m in blk.get("members", [])]
        for i in range(len(block_refs)):
            for j in range(i + 1, len(block_refs)):
                a, b = sorted((block_refs[i], block_refs[j]))
                intra_block_clr[(a, b)] = int_clr

    fixed_list = list(fixed_boxes.values())
    for i in range(len(fixed_list)):
        fa = fixed_list[i]
        for j in range(i + 1, len(fixed_list)):
            fb = fixed_list[j]
            if fa["layer"] != fb["layer"] and not (fa["tht"] or fb["tht"]):
                continue
            r1, r2 = fa["ref"], fb["ref"]
            pair_key = (r1, r2) if r1 < r2 else (r2, r1)
            if pair_key in intra_block_clr:
                clr_mm = intra_block_clr[pair_key]
            else:
                clr_mm = max(
                    float(fa["comp"].get("clearance_mm", default_clr_mm)),
                    float(fb["comp"].get("clearance_mm", default_clr_mm)),
                )
            bbox_overlaps = (
                fa["x1"] + clr_mm > fb["x0"] + eps
                and fb["x1"] + clr_mm > fa["x0"] + eps
                and fa["y1"] + clr_mm > fb["y0"] + eps
                and fb["y1"] + clr_mm > fa["y0"] + eps
            )
            if not bbox_overlaps:
                continue
            real_overlap = True
            if fa["is_nonrect"] or fb["is_nonrect"]:
                real_overlap, _ = _exact_shapes_violate(_get_fb_shape(fa), _get_fb_shape(fb), clr_mm)
            if real_overlap:
                add_core(f"fixed:{r1}", f"{r1} locked at ({fa['fx']}, {fa['fy']}) mm")
                add_core(f"fixed:{r2}", f"{r2} locked at ({fb['fx']}, {fb['fy']}) mm")
                add_core(f"overlap:{r1}:{r2}", f"{r1} and {r2} on {fa['layer']} must not physically overlap (clearance {clr_mm} mm)")
                violations.append({
                    "code": "EXACT_FIXED_COMPONENT_OVERLAP",
                    "refs": [r1, r2],
                    "clearance_mm": clr_mm,
                    "detail": f"Fixed {r1} and {r2} violate exact non-overlap (clearance {clr_mm} mm).",
                })

    # 5. Fixed-vs-fixed group L1, near pin-proximity L1, & rigid-block offsets
    for grp in spec.get("groups", []):
        gid = str(grp["id"])
        members = [str(m) for m in grp.get("members", [])]
        max_d_mm = float(grp.get("max_l1_dist_mm", grp.get("max_center_dist_mm", 10.0)))
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                r1, r2 = members[i], members[j]
                if r1 in fixed_boxes and r2 in fixed_boxes:
                    fa, fb = fixed_boxes[r1], fixed_boxes[r2]
                    l1 = abs(fa["fx"] - fb["fx"]) + abs(fa["fy"] - fb["fy"])
                    if l1 > max_d_mm + 1e-6:
                        add_core(f"fixed:{r1}", f"{r1} locked at ({fa['fx']}, {fa['fy']}) mm")
                        add_core(f"fixed:{r2}", f"{r2} locked at ({fb['fx']}, {fb['fy']}) mm")
                        add_core(f"group_max_l1:{gid}:{r1}:{r2}", f"Group {gid}: Manhattan center distance({r1}, {r2}) <= {max_d_mm} mm")
                        violations.append({
                            "code": "EXACT_FIXED_GROUP_DIST_EXCEEDED",
                            "group_id": gid,
                            "refs": [r1, r2],
                            "l1_dist_mm": round(l1, 6),
                            "max_l1_dist_mm": max_d_mm,
                            "detail": f"Fixed {r1} and {r2} have Manhattan distance {l1:.4f} mm > {max_d_mm} mm.",
                        })

    for nidx, nr in enumerate(spec.get("near", []) or []):
        if not isinstance(nr, dict):
            continue
        r1 = str(nr.get("ref") or (nr.get("refs")[0] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
        r2 = str(nr.get("target") or (nr.get("refs")[1] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
        if r1 in fixed_boxes and r2 in fixed_boxes:
            fa, fb = fixed_boxes[r1], fixed_boxes[r2]
            max_d_mm = float(nr.get("max_l1_mm", nr.get("max_dist_mm", 5.0)))
            p1_num = str(nr["pin"]) if nr.get("pin") is not None else None
            p2_num = str(nr["target_pin"]) if nr.get("target_pin") is not None else None
            px1, py1 = _exact_pin_world_xy(fa["comp"], fa["fx"], fa["fy"], fa["rot_deg"], p1_num)
            px2, py2 = _exact_pin_world_xy(fb["comp"], fb["fx"], fb["fy"], fb["rot_deg"], p2_num)
            l1 = abs(px1 - px2) + abs(py1 - py2)
            if l1 > max_d_mm + 1e-9:
                add_core(f"fixed:{r1}", f"{r1} locked at ({fa['fx']}, {fa['fy']}) mm")
                add_core(f"fixed:{r2}", f"{r2} locked at ({fb['fx']}, {fb['fy']}) mm")
                add_core(f"near:{r1}:{r2}:{nidx}", f"Near constraint: pin L1 distance({r1}, {r2}) <= {max_d_mm} mm")
                violations.append({
                    "code": "EXACT_FIXED_NEAR_DIST_EXCEEDED",
                    "refs": [r1, r2],
                    "pin": p1_num,
                    "target_pin": p2_num,
                    "l1_dist_mm": round(l1, 6),
                    "max_l1_mm": max_d_mm,
                    "detail": f"Fixed {r1} and {r2} exact pin L1 distance {l1:.6f} mm > {max_d_mm} mm.",
                })

    for blk in spec.get("rigid_blocks", []):
        bid = str(blk["id"])
        anchor = str(blk["anchor"])
        if anchor not in fixed_boxes:
            continue
        fa = fixed_boxes[anchor]
        for m in blk.get("members", []):
            ref = str(m["ref"])
            if ref not in fixed_boxes:
                continue
            fb = fixed_boxes[ref]
            dx_mm = float(m["dx_mm"])
            dy_mm = float(m["dy_mm"])
            if abs((fb["fx"] - fa["fx"]) - dx_mm) > 1e-6 or abs((fb["fy"] - fa["fy"]) - dy_mm) > 1e-6:
                add_core(f"fixed:{anchor}", f"{anchor} locked at ({fa['fx']}, {fa['fy']}) mm")
                add_core(f"fixed:{ref}", f"{ref} locked at ({fb['fx']}, {fb['fy']}) mm")
                add_core(f"rigid_offset:{bid}:{anchor}:{ref}", f"Rigid block {bid}: {ref} locked at ({dx_mm}, {dy_mm}) mm from {anchor}")
                violations.append({
                    "code": "EXACT_FIXED_RIGID_OFFSET_MISMATCH",
                    "block_id": bid,
                    "refs": [anchor, ref],
                    "detail": f"Fixed {ref} offset from {anchor} does not match rigid block ({dx_mm}, {dy_mm}) mm.",
                })

    core = [{"id": cid, "reason": reason} for cid, reason in core_map.items()]
    return core, violations


def _rotated_bbox_wh(w: float, h: float, rot_deg: float) -> tuple[float, float]:
    """Axis-aligned bounding box (width, height) of a w x h rectangle rotated by rot_deg."""
    r = rot_deg % 360.0
    if abs(r) < 1e-6 or abs(r - 180.0) < 1e-6:
        return w, h
    if abs(r - 90.0) < 1e-6 or abs(r - 270.0) < 1e-6:
        return h, w
    rad = math.radians(r)
    c, s = abs(math.cos(rad)), abs(math.sin(rad))
    return w * c + h * s, w * s + h * c


# ---------------------------------------------------------------------------
# v7.0.0 Pure-Python KiCad S-Expression PCB Extractor & Override Merger
# ---------------------------------------------------------------------------

class _QuotedAtom(str):
    """Distinguishes quoted S-expression strings from bare atoms."""


_SEXPR_TOK_RE = re.compile(
    r"""
      (?P<ws>[ \t\r\n]+)
    | (?P<comment>;[^\n]*)
    | (?P<paren>[()])
    | (?P<str>"(?:\\.|[^"\\])*")
    | (?P<atom>[^\s()";]+)
    """,
    re.VERBOSE,
)


def _parse_sexpr_fast(text: str) -> list[Any]:
    stack: list[list[Any]] = [[]]
    for m in _SEXPR_TOK_RE.finditer(text):
        k = m.lastgroup
        if k in ("ws", "comment"):
            continue
        if k == "paren":
            if m.group(0) == "(":
                node: list[Any] = []
                stack[-1].append(node)
                stack.append(node)
            elif len(stack) > 1:
                stack.pop()
        elif k == "str":
            inner = m.group(0)[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            stack[-1].append(_QuotedAtom(inner))
        elif k == "atom":
            stack[-1].append(m.group(0))
    if len(stack) != 1 or not stack[0]:
        raise ValueError("Unbalanced or empty KiCad S-expression")
    return stack[0][0]


def _sx_find(node: list[Any], tag: str) -> list[Any] | None:
    for item in node[1:]:
        if isinstance(item, list) and item and item[0] == tag:
            return item
    return None


def _sx_find_all(node: list[Any], tag: str) -> list[list[Any]]:
    return [item for item in node[1:] if isinstance(item, list) and item and item[0] == tag]


def _sx_str(val: Any, default: str = "") -> str:
    if val is None or isinstance(val, list):
        return default
    return str(val)


def _sx_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, list):
        return default
    try:
        return float(str(val))
    except (TypeError, ValueError):
        return default


def _sx_at(node: list[Any] | None) -> tuple[float, float, float]:
    if not node or len(node) < 3:
        return 0.0, 0.0, 0.0
    x = _sx_float(node[1])
    y = _sx_float(node[2])
    a = 0.0
    if len(node) >= 4 and not isinstance(node[3], list) and str(node[3]) not in ("unlocked", "locked"):
        a = _sx_float(node[3])
    return x, y, a


def _sx_net(node: list[Any] | None) -> tuple[int | None, str]:
    if not node or len(node) < 2:
        return None, ""
    if len(node) >= 3:
        if not isinstance(node[1], _QuotedAtom):
            try:
                return int(str(node[1])), _sx_str(node[2])
            except ValueError:
                pass
        return None, _sx_str(node[2]) or _sx_str(node[1])
    arg = node[1]
    if isinstance(arg, _QuotedAtom):
        return None, str(arg)
    try:
        return int(str(arg)), ""
    except ValueError:
        return None, str(arg)


def _sample_arc_points(
    sx: float, sy: float, mx: float, my: float, ex: float, ey: float, steps: int = 8
) -> list[tuple[float, float]]:
    d = 2.0 * (sx * (my - ey) + mx * (ey - sy) + ex * (sy - my))
    if abs(d) < 1e-9:
        return [(sx, sy), (mx, my), (ex, ey)]
    ux = ((sx * sx + sy * sy) * (my - ey) + (mx * mx + my * my) * (ey - sy) + (ex * ex + ey * ey) * (sy - my)) / d
    uy = ((sx * sx + sy * sy) * (ex - mx) + (mx * mx + my * my) * (sx - ex) + (ex * ex + ey * ey) * (mx - sx)) / d
    r = math.hypot(sx - ux, sy - uy)
    a0 = math.atan2(sy - uy, sx - ux)
    am = math.atan2(my - uy, mx - ux)
    a1 = math.atan2(ey - uy, ex - ux)
    # Determine sweep direction through mid angle
    def _ccw_delta(b: float, e: float) -> float:
        return (e - b) % (2.0 * math.pi)
    if _ccw_delta(a0, am) <= _ccw_delta(a0, a1):
        sweep = _ccw_delta(a0, a1)
    else:
        sweep = -_ccw_delta(a1, a0)
    return [
        (ux + r * math.cos(a0 + sweep * k / steps), uy + r * math.sin(a0 + sweep * k / steps))
        for k in range(steps + 1)
    ]


def _extract_exact_local_geometry_from_nodes(
    nodes: list[list[Any]],
) -> tuple[list[dict[str, Any]], list[tuple[float, float, float]], list[tuple[float, float]]]:
    """Extract exact local geometry preserving ALL multi-polygon islands, interior holes, and analytic circles.

    Returns `(polygons_struct, circles_list, all_pts)` where:
    - `polygons_struct` is `[{'exterior': [[x, y], ...], 'holes': [[[x, y], ...], ...]}, ...]`
    - `circles_list` is `[(cx, cy, r), ...]` (exact analytic circles, NEVER shrunk 24-gons!)
    - `all_pts` is sample/extreme points for bounding-box computation.
    """
    all_pts: list[tuple[float, float]] = []
    poly_candidates: list[list[tuple[float, float]]] = []
    circles: list[tuple[float, float, float]] = []
    line_segments: list[tuple[tuple[float, float], tuple[float, float]]] = []

    for g in nodes:
        tag = _sx_str(g[0])
        if tag in ("fp_rect", "gr_rect"):
            st, en = _sx_find(g, "start"), _sx_find(g, "end")
            if st and en and len(st) >= 3 and len(en) >= 3:
                x1, y1 = _sx_float(st[1]), _sx_float(st[2])
                x2, y2 = _sx_float(en[1]), _sx_float(en[2])
                ring = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
                poly_candidates.append(ring)
                all_pts.extend(ring)
        elif tag in ("fp_poly", "gr_poly", "polygon"):
            pts_n = _sx_find(g, "pts")
            if pts_n:
                ring = [(_sx_float(xy[1]), _sx_float(xy[2])) for xy in _sx_find_all(pts_n, "xy") if len(xy) >= 3]
                if len(ring) >= 3:
                    poly_candidates.append(ring)
                all_pts.extend(ring)
        elif tag in ("fp_circle", "gr_circle"):
            ctr, end = _sx_find(g, "center"), _sx_find(g, "end")
            if ctr and end and len(ctr) >= 3 and len(end) >= 3:
                cx, cy = _sx_float(ctr[1]), _sx_float(ctr[2])
                ex, ey = _sx_float(end[1]), _sx_float(end[2])
                r = math.hypot(ex - cx, ey - cy)
                if r > 1e-7:
                    circles.append((cx, cy, r))
                    all_pts.extend([(cx - r, cy), (cx + r, cy), (cx, cy - r), (cx, cy + r)])
        elif tag in ("fp_line", "gr_line"):
            st, en = _sx_find(g, "start"), _sx_find(g, "end")
            if st and en and len(st) >= 3 and len(en) >= 3:
                p0 = (_sx_float(st[1]), _sx_float(st[2]))
                p1 = (_sx_float(en[1]), _sx_float(en[2]))
                line_segments.append((p0, p1))
                all_pts.extend([p0, p1])
        elif tag in ("fp_arc", "gr_arc"):
            st, md, en = _sx_find(g, "start"), _sx_find(g, "mid"), _sx_find(g, "end")
            if st and md and en and len(st) >= 3 and len(md) >= 3 and len(en) >= 3:
                apts = _sample_arc_points(
                    _sx_float(st[1]), _sx_float(st[2]),
                    _sx_float(md[1]), _sx_float(md[2]),
                    _sx_float(en[1]), _sx_float(en[2]),
                    steps=16,
                )
                for k in range(len(apts) - 1):
                    line_segments.append((apts[k], apts[k + 1]))
                all_pts.extend(apts)

    if not all_pts:
        return [], [], []

    polys_struct: list[dict[str, Any]] = []
    if poly_candidates or line_segments:
        try:
            sh = _import_shapely()
            Polygon = sh["Polygon"]
            LineString = sh["LineString"]
            MultiPoint = sh["MultiPoint"]
            polygonize = sh["polygonize"]
            unary_union = sh["unary_union"]

            polys = []
            for ring in poly_candidates:
                p = Polygon(ring)
                if not p.is_valid:
                    p = p.buffer(0)
                if not p.is_empty and p.area > 1e-12:
                    polys.append(p)
            if line_segments:
                ls = [LineString([a, b]) for a, b in line_segments if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-8]
                for p in polygonize(ls):
                    if not p.is_empty and p.area > 1e-12:
                        polys.append(p)
            if polys:
                merged = unary_union(polys)
                geom_list = list(merged.geoms) if merged.geom_type == "MultiPolygon" else (
                    [merged] if merged.geom_type == "Polygon" else [g for g in getattr(merged, "geoms", []) if g.geom_type == "Polygon"]
                )
                for pg in geom_list:
                    if pg.is_empty or pg.area <= 1e-12:
                        continue
                    ext = [[round(float(x), 7), round(float(y), 7)] for x, y in list(pg.exterior.coords)[:-1]]
                    if len(ext) < 3:
                        continue
                    holes = []
                    for interior in pg.interiors:
                        hr = [[round(float(x), 7), round(float(y), 7)] for x, y in list(interior.coords)[:-1]]
                        if len(hr) >= 3:
                            holes.append(hr)
                    polys_struct.append({"exterior": ext, "holes": holes})
            elif not circles:
                # Fallback to convex hull of unclosed polyline points when segments didn't close cleanly
                hull = MultiPoint(all_pts).convex_hull
                if hull.geom_type == "Polygon" and hull.area > 1e-12:
                    ext = [[round(float(x), 7), round(float(y), 7)] for x, y in list(hull.exterior.coords)[:-1]]
                    if len(ext) >= 3:
                        polys_struct.append({"exterior": ext, "holes": []})
        except _MissingShapelyError:
            for ring in poly_candidates:
                if len(ring) >= 3:
                    polys_struct.append({"exterior": [[round(float(x), 7), round(float(y), 7)] for x, y in ring], "holes": []})

    return polys_struct, circles, all_pts


def _extract_local_geometry_from_nodes(
    nodes: list[list[Any]],
) -> tuple[list[tuple[float, float]] | None, list[tuple[float, float]]]:
    """Backwards-compatible single exterior polygon extractor."""
    pstructs, circles, all_pts = _extract_exact_local_geometry_from_nodes(nodes)
    if pstructs:
        return [(float(p[0]), float(p[1])) for p in pstructs[0]["exterior"]], all_pts
    if len(circles) == 1:
        cx, cy, r = circles[0]
        return _circle_polygon_pts(cx, cy, r, 24), all_pts
    return None, all_pts


def _estimate_pad_pitch_mm(pads: list[dict[str, Any]]) -> float | None:
    copper_pts = [(p["lx_mm"], p["ly_mm"]) for p in pads if p.get("type") != "np_thru_hole"]
    if len(copper_pts) < 8:
        return None
    nns: list[float] = []
    for i in range(len(copper_pts)):
        x1, y1 = copper_pts[i]
        best = float("inf")
        for j in range(len(copper_pts)):
            if i == j:
                continue
            d = math.hypot(copper_pts[j][0] - x1, copper_pts[j][1] - y1)
            if d > 0.05 and d < best:
                best = d
        if math.isfinite(best):
            nns.append(best)
    if not nns:
        return None
    nns.sort()
    return round(nns[len(nns) // 4], 3)


def extract_spec_from_pcb(pcb_path: Path) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
    """Extract board outline (incl. concave notches & cutouts), keepouts (separating footprint keepouts
    from copper keepouts), footprints (with exact multi-polygon/hole courtyards, analytic circles,
    exact rotated pad/drill shapes, nets, and strict inferred edge overhang) directly from a KiCad 9/10 `.kicad_pcb`.

    Returns `(spec_dict, pcb_sha256, inferred_notices)`.
    """
    raw_bytes = pcb_path.read_bytes()
    pcb_sha = hashlib.sha256(raw_bytes).hexdigest()
    tree = _parse_sexpr_fast(raw_bytes.decode("utf-8", errors="replace"))
    if not isinstance(tree, list) or not tree or _sx_str(tree[0]) != "kicad_pcb":
        raise ValueError(f"File is not a valid KiCad PCB S-expression: {pcb_path}")

    # 1. Edge.Cuts outline (preserving concave contours, interior polygon cutouts, and circular cutouts!)
    edge_nodes: list[list[Any]] = []
    for tag in ("gr_line", "gr_rect", "gr_poly", "gr_circle", "gr_arc"):
        for g in _sx_find_all(tree, tag):
            ln = _sx_find(g, "layer")
            if ln and len(ln) >= 2 and _sx_str(ln[1]) == "Edge.Cuts":
                edge_nodes.append(g)
    edge_polys_struct, edge_circles, edge_pts = _extract_exact_local_geometry_from_nodes(edge_nodes)
    if not edge_pts:
        raise ValueError(f"No Edge.Cuts geometry found in {pcb_path}")
    ox_mm = round(min(p[0] for p in edge_pts), 7)
    oy_mm = round(min(p[1] for p in edge_pts), 7)
    bx1_mm = round(max(p[0] for p in edge_pts), 7)
    by1_mm = round(max(p[1] for p in edge_pts), 7)
    bw_mm = round(bx1_mm - ox_mm, 7)
    bh_mm = round(by1_mm - oy_mm, 7)
    if bw_mm <= 0.0 or bh_mm <= 0.0:
        raise ValueError(f"Degenerate Edge.Cuts bounding box ({bw_mm} x {bh_mm} mm) in {pcb_path}")

    edge_ext_ring: list[list[float]] | None = None
    edge_holes_rings: list[list[list[float]]] = []
    edge_hole_circles: list[list[float]] = []

    if edge_polys_struct:
        try:
            sh = _import_shapely()
            Polygon = sh["Polygon"]
            Point = sh["Point"]
            raw_sh_polys = []
            for ps in edge_polys_struct:
                p = Polygon([(pt[0], pt[1]) for pt in ps["exterior"]], [[(pt[0], pt[1]) for pt in hr] for hr in ps.get("holes", [])])
                if not p.is_valid:
                    p = p.buffer(0)
                if not p.is_empty and p.area > 1e-12:
                    raw_sh_polys.append(p)
            if raw_sh_polys:
                raw_sh_polys.sort(key=lambda g: g.area, reverse=True)
                outer_p = raw_sh_polys[0]
                for sub_p in raw_sh_polys[1:]:
                    if outer_p.contains(sub_p.representative_point()):
                        outer_p = outer_p.difference(sub_p)
                if outer_p.geom_type == "MultiPolygon":
                    outer_p = max(outer_p.geoms, key=lambda g: g.area)
                if outer_p.geom_type == "Polygon" and not outer_p.is_empty:
                    edge_ext_ring = [[round(float(x), 7), round(float(y), 7)] for x, y in list(outer_p.exterior.coords)[:-1]]
                    for intr in outer_p.interiors:
                        hr = [[round(float(x), 7), round(float(y), 7)] for x, y in list(intr.coords)[:-1]]
                        if len(hr) >= 3:
                            edge_holes_rings.append(hr)
                    for cx, cy, r in edge_circles:
                        if outer_p.covers(Point(cx, cy)):
                            edge_hole_circles.append([round(cx, 7), round(cy, 7), round(r, 7)])
        except _MissingShapelyError:
            edge_ext_ring = edge_polys_struct[0]["exterior"]
            edge_holes_rings = list(edge_polys_struct[0].get("holes", []))
    elif len(edge_circles) == 1:
        cx, cy, r = edge_circles[0]
        edge_ext_ring = [[round(x, 7), round(y, 7)] for x, y in _circle_polygon_pts(cx, cy, r, 64)]

    # 2. Copper layers count (for default routing_budget signal_layers inference)
    copper_layers: list[str] = []
    layers_node = _sx_find(tree, "layers")
    if layers_node:
        for entry in layers_node[1:]:
            if isinstance(entry, list) and len(entry) >= 3:
                lname = _sx_str(entry[1])
                if lname.endswith(".Cu"):
                    copper_layers.append(lname)

    # 3. Board net table
    net_id_to_name: dict[int, str] = {}
    for nnode in _sx_find_all(tree, "net"):
        nid, nname = _sx_net(nnode)
        if nid is not None:
            net_id_to_name[nid] = nname

    # 4. Keepout zones: STRICTLY separate footprint keepouts (`footprints not_allowed`) from copper keepouts (`footprints allowed`)!
    keepouts: list[dict[str, Any]] = []
    copper_keepouts: list[dict[str, Any]] = []
    for zidx, znode in enumerate(_sx_find_all(tree, "zone")):
        ko_n = _sx_find(znode, "keepout")
        if ko_n is None:
            continue
        fp_rule = _sx_str((_sx_find(ko_n, "footprints") or [None, ""])[1]).lower()
        tr_rule = _sx_str((_sx_find(ko_n, "tracks") or [None, ""])[1]).lower()
        vi_rule = _sx_str((_sx_find(ko_n, "vias") or [None, ""])[1]).lower()
        pd_rule = _sx_str((_sx_find(ko_n, "pads") or [None, ""])[1]).lower()
        pr_rule = _sx_str((_sx_find(ko_n, "copperpour") or [None, ""])[1]).lower()
        is_fp_ko = fp_rule == "not_allowed"
        has_any_cu_ko = "not_allowed" in (tr_rule, vi_rule, pd_rule, pr_rule)
        if not (is_fp_ko or has_any_cu_ko):
            continue
        zlayers: list[str] = []
        l1 = _sx_find(znode, "layer")
        if l1 and len(l1) >= 2:
            zlayers.append(_sx_str(l1[1]))
        lm = _sx_find(znode, "layers")
        if lm:
            zlayers.extend(_sx_str(x) for x in lm[1:])
        if not zlayers:
            zlayers = ["F.Cu", "B.Cu"]
        poly_n = _sx_find(znode, "polygon")
        if not poly_n:
            continue
        zpolys, _, zpts = _extract_exact_local_geometry_from_nodes([poly_n])
        if not zpts:
            continue
        zx0, zy0 = min(p[0] for p in zpts), min(p[1] for p in zpts)
        zx1, zy1 = max(p[0] for p in zpts), max(p[1] for p in zpts)
        if zx1 <= zx0 or zy1 <= zy0:
            continue
        ko_obj: dict[str, Any] = {
            "id": f"pcb_ko_{zidx}" if is_fp_ko else f"pcb_cko_{zidx}",
            "x_min_mm": round(zx0, 7),
            "y_min_mm": round(zy0, 7),
            "width_mm": round(zx1 - zx0, 7),
            "height_mm": round(zy1 - zy0, 7),
            "layers": zlayers,
        }
        if zpolys and len(zpolys[0]["exterior"]) >= 3:
            ext_z = zpolys[0]["exterior"]
            # Preserve exact polygon when non-rectangular
            if len(ext_z) != 4:
                ko_obj["polygon_mm"] = ext_z
        if is_fp_ko:
            keepouts.append(ko_obj)
        else:
            ko_obj["pads_not_allowed"] = pd_rule == "not_allowed"
            ko_obj["tracks_not_allowed"] = tr_rule == "not_allowed"
            ko_obj["vias_not_allowed"] = vi_rule == "not_allowed"
            ko_obj["copperpour_not_allowed"] = pr_rule == "not_allowed"
            copper_keepouts.append(ko_obj)

    # Pre-build exact board outline for strict pad/drill containment checks during EDGE_OVERHANG_INFERRED
    board_spec_preview: dict[str, Any] = {
        "board": {
            "origin_x_mm": ox_mm,
            "origin_y_mm": oy_mm,
            "width_mm": bw_mm,
            "height_mm": bh_mm,
        }
    }
    if edge_ext_ring is not None:
        board_spec_preview["board"]["outline_polygon_mm"] = edge_ext_ring
    if edge_holes_rings:
        board_spec_preview["board"]["outline_holes_mm"] = edge_holes_rings
    if edge_hole_circles:
        board_spec_preview["board"]["outline_hole_circles_mm"] = edge_hole_circles
    try:
        board_poly_ext, board_hole_circs_ext, is_nonrect_board_ext = _build_board_exact_outline(
            board_spec_preview, ox_mm, oy_mm, bw_mm, bh_mm
        )
    except _MissingShapelyError:
        board_poly_ext, board_hole_circs_ext, is_nonrect_board_ext = None, [], False

    # 5. Footprints
    components: list[dict[str, Any]] = []
    pcb_nets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    inferred_notices: list[dict[str, Any]] = []
    seen_refs: set[str] = set()

    fp_nodes = _sx_find_all(tree, "footprint") + _sx_find_all(tree, "module")
    for fp_idx, fp in enumerate(fp_nodes):
        fp_lib = _sx_str(fp[1]) if len(fp) >= 2 else ""
        layer = _sx_str((_sx_find(fp, "layer") or [None, "F.Cu"])[1], "F.Cu")
        side = "bottom" if layer.startswith("B.") else "top"
        fx, fy, frot = _sx_at(_sx_find(fp, "at"))
        locked = (_sx_find(fp, "locked") is not None) or any(
            not isinstance(x, list) and _sx_str(x) == "locked" for x in fp[1:]
        )

        # Reference & Value
        ref = ""
        val = ""
        for prop in _sx_find_all(fp, "property"):
            if len(prop) >= 3:
                pname = _sx_str(prop[1])
                if pname == "Reference" and not ref:
                    ref = _sx_str(prop[2])
                elif pname == "Value" and not val:
                    val = _sx_str(prop[2])
        if not ref:
            for fpt in _sx_find_all(fp, "fp_text"):
                if len(fpt) >= 3 and _sx_str(fpt[1]) == "reference":
                    ref = _sx_str(fpt[2])
                    break
        if not ref:
            ref = f"FP_{fp_idx}"
        if ref in seen_refs:
            ref = f"{ref}_{fp_idx}"
        seen_refs.add(ref)

        # Pads (preserving pad absolute/local angle, oval/offset drills, rect_delta, and copper layers!)
        pads: list[dict[str, Any]] = []
        pad_pts: list[tuple[float, float]] = []
        is_tht = False
        for attr_n in _sx_find_all(fp, "attr"):
            for atom in attr_n[1:]:
                if _sx_str(atom).lower() == "through_hole":
                    is_tht = True
        for pnode in _sx_find_all(fp, "pad"):
            pnum = _sx_str(pnode[1]) if len(pnode) >= 2 else ""
            ptype = _sx_str(pnode[2]) if len(pnode) >= 3 else ""
            pshape = _sx_str(pnode[3]) if len(pnode) >= 4 else ""
            if ptype in ("thru_hole", "np_thru_hole"):
                is_tht = True
            plx, ply, pad_abs_rot = _sx_at(_sx_find(pnode, "at"))
            pad_local_rot = round((pad_abs_rot - frot) % 360.0, 6)
            if abs(pad_local_rot - 360.0) < 1e-6:
                pad_local_rot = 0.0
            sz_n = _sx_find(pnode, "size")
            sx = _sx_float(sz_n[1]) if sz_n and len(sz_n) >= 2 else 0.0
            sy = _sx_float(sz_n[2]) if sz_n and len(sz_n) >= 3 else sx
            rd_n = _sx_find(pnode, "rect_delta")
            rdx = _sx_float(rd_n[1]) if rd_n and len(rd_n) >= 2 else 0.0
            rdy = _sx_float(rd_n[2]) if rd_n and len(rd_n) >= 3 else 0.0

            dr_n = _sx_find(pnode, "drill")
            drill_x = 0.0
            drill_y = 0.0
            drill_off_x = 0.0
            drill_off_y = 0.0
            if dr_n and len(dr_n) >= 2:
                off_n = _sx_find(dr_n, "offset")
                if off_n and len(off_n) >= 3:
                    drill_off_x = _sx_float(off_n[1])
                    drill_off_y = _sx_float(off_n[2])
                if _sx_str(dr_n[1]) == "oval":
                    num_args = [
                        _sx_float(tok) for tok in dr_n[2:]
                        if not isinstance(tok, list)
                    ]
                    if len(num_args) >= 2:
                        drill_x, drill_y = num_args[0], num_args[1]
                    elif len(num_args) == 1:
                        drill_x = drill_y = num_args[0]
                elif not isinstance(dr_n[1], list):
                    drill_x = drill_y = _sx_float(dr_n[1])
            drill_mm = max(drill_x, drill_y)

            pl_n = _sx_find(pnode, "layers")
            pad_layers = [_sx_str(x) for x in pl_n[1:] if not isinstance(x, list)] if pl_n else []

            pnid, pnname = _sx_net(_sx_find(pnode, "net"))
            if not pnname and pnid is not None:
                pnname = net_id_to_name.get(pnid, "")

            pad_dict: dict[str, Any] = {
                "num": pnum,
                "type": ptype,
                "shape": pshape,
                "lx_mm": round(plx, 7),
                "ly_mm": round(ply, 7),
                "local_rot_deg": pad_local_rot,
                "size_x_mm": round(sx, 7),
                "size_y_mm": round(sy, 7),
                "drill_mm": round(drill_mm, 7),
                "drill_x_mm": round(drill_x, 7),
                "drill_y_mm": round(drill_y, 7),
                "net": pnname,
            }
            if abs(drill_off_x) > 1e-9 or abs(drill_off_y) > 1e-9:
                pad_dict["drill_offset_x_mm"] = round(drill_off_x, 7)
                pad_dict["drill_offset_y_mm"] = round(drill_off_y, 7)
            if abs(rdx) > 1e-9 or abs(rdy) > 1e-9:
                pad_dict["rect_delta_x_mm"] = round(rdx, 7)
                pad_dict["rect_delta_y_mm"] = round(rdy, 7)
            if pad_layers:
                pad_dict["layers"] = pad_layers

            for pshp in _pad_and_drill_world_shapes(pad_dict, 0.0, 0.0, 0.0, mirror_y=False, need_shapely=False):
                pb = pshp.bounds
                pad_pts.extend([(pb[0], pb[1]), (pb[2], pb[1]), (pb[2], pb[3]), (pb[0], pb[3])])

            pads.append(pad_dict)
            if pnname and not pnname.startswith("unconnected-"):
                pcb_nets[pnname].append({
                    "ref": ref,
                    "pad": pnum,
                    "lx_mm": round(plx, 7),
                    "ly_mm": round(ply, 7),
                })

        # Courtyard geometry (F.CrtYd / B.CrtYd -> fallback F.Fab / B.Fab -> fallback pads)
        crtyd_nodes: list[list[Any]] = []
        fab_nodes: list[list[Any]] = []
        for gtag in ("fp_line", "fp_rect", "fp_poly", "fp_circle", "fp_arc"):
            for g in _sx_find_all(fp, gtag):
                gl = _sx_str((_sx_find(g, "layer") or [None, ""])[1])
                if gl in ("F.CrtYd", "B.CrtYd"):
                    crtyd_nodes.append(g)
                elif gl in ("F.Fab", "B.Fab"):
                    fab_nodes.append(g)

        local_polys_struct, local_circles, geom_pts = _extract_exact_local_geometry_from_nodes(crtyd_nodes)
        if not geom_pts:
            local_polys_struct, local_circles, geom_pts = _extract_exact_local_geometry_from_nodes(fab_nodes)
        if not geom_pts:
            geom_pts = pad_pts
            if pad_pts:
                # If a single circular NPTH/PTH mounting hole has no courtyard, preserve EXACT analytic circle!
                if (
                    len(pads) == 1
                    and pads[0]["shape"] in ("circle", "oval")
                    and abs(pads[0]["size_x_mm"] - pads[0]["size_y_mm"]) < 1e-5
                    and abs(pads[0].get("drill_x_mm", 0.0) - pads[0].get("drill_y_mm", 0.0)) < 1e-5
                    and abs(pads[0].get("drill_offset_x_mm", 0.0)) < 1e-7
                    and abs(pads[0].get("drill_offset_y_mm", 0.0)) < 1e-7
                ):
                    r_pad = max(pads[0]["size_x_mm"], pads[0]["drill_mm"]) / 2.0
                    if r_pad > 1e-6:
                        local_circles = [(pads[0]["lx_mm"], pads[0]["ly_mm"], r_pad)]
        if not geom_pts:
            geom_pts = [(-0.5, -0.5), (0.5, 0.5)]

        # True asymmetric courtyard offsets for all 4 rotations {0, 90, 180, 270}
        asym_map: dict[str, list[float]] = {}
        for deg in (0, 90, 180, 270):
            xs_d: list[float] = []
            ys_d: list[float] = []
            if local_circles or local_polys_struct:
                for cx, cy, r in local_circles:
                    rcx, rcy = _kicad_rot_pt(cx, cy, float(deg), mirror_y=False)
                    xs_d.extend([rcx - r, rcx + r])
                    ys_d.extend([rcy - r, rcy + r])
                for ps in local_polys_struct:
                    for pt in ps["exterior"]:
                        rx, ry = _kicad_rot_pt(float(pt[0]), float(pt[1]), float(deg), mirror_y=False)
                        xs_d.append(rx)
                        ys_d.append(ry)
            else:
                for px, py in geom_pts:
                    rx, ry = _kicad_rot_pt(px, py, float(deg), mirror_y=False)
                    xs_d.append(rx)
                    ys_d.append(ry)
            asym_map[str(deg)] = [
                round(min(xs_d), 7),
                round(min(ys_d), 7),
                round(max(xs_d), 7),
                round(max(ys_d), 7),
            ]
        w0 = max(0.05, round(asym_map["0"][2] - asym_map["0"][0], 7))
        h0 = max(0.05, round(asym_map["0"][3] - asym_map["0"][1], 7))

        copper_pad_nums = {p["num"] for p in pads if p["type"] != "np_thru_hole" and p["num"]}
        pin_count = len(copper_pad_nums)
        est_pitch = _estimate_pad_pitch_mm(pads)

        comp_entry: dict[str, Any] = {
            "ref": ref,
            "value": val,
            "footprint": fp_lib,
            "layer": layer,
            "side": side,
            "_pcb_side": side,
            "x_mm": round(fx, 7),
            "y_mm": round(fy, 7),
            "rotation_deg": round(frot % 360.0, 4),
            "fixed": bool(locked),
            "locked": bool(locked),
            "through_hole": is_tht,
            "width_mm": w0,
            "depth_mm": h0,
            "courtyard_width_mm": w0,
            "courtyard_height_mm": h0,
            "courtyard_asym_mm": asym_map,
            "pads": pads,
            "pin_count": pin_count,
        }
        if est_pitch is not None:
            comp_entry["pitch_mm"] = est_pitch
        if local_circles:
            comp_entry["local_circles_mm"] = [[round(cx, 7), round(cy, 7), round(r, 7)] for cx, cy, r in local_circles]
        if local_polys_struct:
            comp_entry["local_polygons_mm"] = local_polys_struct
            if len(local_polys_struct) == 1 and not local_polys_struct[0].get("holes"):
                comp_entry["local_polygon_mm"] = local_polys_struct[0]["exterior"]

        # Infer edge_overhang ONLY when courtyard overhangs Edge.Cuts while ALL rotated pads & drills remain STRICTLY inside exact Edge.Cuts!
        cdx0, cdy0, cdx1, cdy1 = _component_asym_offsets_mm(comp_entry, frot)
        wx0, wy0, wx1, wy1 = fx + cdx0, fy + cdy0, fx + cdx1, fy + cdy1
        overhangs: list[tuple[str, float, float]] = []
        if wx0 < ox_mm - 1e-3 and wx1 > ox_mm + 0.1:
            overhangs.append(("left", ox_mm - wx0, wx1 - ox_mm))
        if wx1 > bx1_mm + 1e-3 and wx0 < bx1_mm - 0.1:
            overhangs.append(("right", wx1 - bx1_mm, bx1_mm - wx0))
        if wy0 < oy_mm - 1e-3 and wy1 > oy_mm + 0.1:
            overhangs.append(("bottom", oy_mm - wy0, wy1 - oy_mm))
        if wy1 > by1_mm + 1e-3 and wy0 < by1_mm - 0.1:
            overhangs.append(("top", wy1 - by1_mm, by1_mm - wy0))

        if len(overhangs) == 1:
            ov_edge, ov_mm, inb_mm = overhangs[0]
            pads_inboard, _ = _component_pads_contained_in_board(
                comp_entry,
                fx,
                fy,
                frot,
                board_poly_ext,
                board_hole_circs_ext,
                ox_mm,
                oy_mm,
                bx1_mm,
                by1_mm,
                is_nonrect_board_ext,
                tol=1e-4,
            )
            if pads_inboard:
                comp_entry["allowed_edge_overhang"] = {
                    "edge": ov_edge,
                    "max_overhang_mm": round(ov_mm + 0.05, 4),
                    "min_inboard_anchor_mm": round(min(inb_mm, 1.0), 4),
                    "inferred": True,
                }
                inferred_notices.append({
                    "code": "EDGE_OVERHANG_INFERRED",
                    "severity": "info",
                    "ref": ref,
                    "edge": ov_edge,
                    "overhang_mm": round(ov_mm, 4),
                    "message": (
                        f"Inferred allowed_edge_overhang ({ov_mm:.2f} mm on {ov_edge} edge) for {ref} "
                        "(all copper pads/drills remain strictly inside Edge.Cuts)."
                    ),
                })

        components.append(comp_entry)

    # Read copper_edge_clearance from sibling .kicad_pro (default 0.30 mm per KiCad/fab standard)
    pro_copper_edge_clr = 0.30
    pro_path = pcb_path.with_suffix(".kicad_pro")
    if pro_path.is_file():
        try:
            pro_data = json.loads(pro_path.read_text(encoding="utf-8"))
            pro_rules = (pro_data.get("board") or {}).get("design_settings", {}).get("rules", {})
            if isinstance(pro_rules, dict) and pro_rules.get("min_copper_edge_clearance") is not None:
                val_ec = float(pro_rules["min_copper_edge_clearance"])
                if math.isfinite(val_ec) and val_ec >= 0.0:
                    pro_copper_edge_clr = val_ec
        except Exception:
            pass

    spec: dict[str, Any] = {
        "board": {
            "origin_x_mm": ox_mm,
            "origin_y_mm": oy_mm,
            "width_mm": bw_mm,
            "height_mm": bh_mm,
            "copper_layers": len(copper_layers) if copper_layers else 2,
            "copper_edge_clearance_mm": round(pro_copper_edge_clr, 6),
        },
        "components": components,
        "keepouts": keepouts,
        "copper_keepouts": copper_keepouts,
        "_pcb_nets": {k: v for k, v in sorted(pcb_nets.items()) if len({p["ref"] for p in v}) >= 2},
    }
    if edge_ext_ring is not None:
        spec["board"]["outline_polygon_mm"] = edge_ext_ring
    if edge_holes_rings:
        spec["board"]["outline_holes_mm"] = edge_holes_rings
    if edge_hole_circles:
        spec["board"]["outline_hole_circles_mm"] = edge_hole_circles
    return spec, pcb_sha, inferred_notices


_VERIFY_PRESERVED_BOARD_KEYS = frozenset({
    "origin_x_mm",
    "origin_y_mm",
    "width_mm",
    "height_mm",
    "copper_layers",
    "outline_polygon_mm",
    "outline_holes_mm",
    "outline_hole_circles_mm",
})

_VERIFY_PRESERVED_COMP_KEYS = frozenset({
    "x_mm",
    "y_mm",
    "rotation_deg",
    "layer",
    "side",
    "_pcb_side",
    "width_mm",
    "depth_mm",
    "courtyard_width_mm",
    "courtyard_height_mm",
    "courtyard_asym_mm",
    "pads",
    "pin_count",
    "pitch_mm",
    "through_hole",
    "local_circles_mm",
    "local_polygons_mm",
    "local_polygon_mm",
    "footprint",
})


def merge_pcb_and_intent_specs(
    pcb_spec: dict[str, Any],
    override_spec: dict[str, Any],
    *,
    allow_missing_refs: bool = False,
    mode: str | None = None,
    preserve_pcb_geometry: bool = False,
) -> dict[str, Any]:
    """Merge optional `--input` constraints/regions/overrides onto a `--from-pcb` extracted spec.

    When `mode == "verify"` (or `preserve_pcb_geometry=True`), real measured CAD board
    dimensions and component poses/geometry from `pcb_spec` are strictly preserved and NEVER
    overwritten by stale coordinates or dimensions in `override_spec`.
    """
    if not isinstance(override_spec, dict):
        raise ValueError("Override --input spec must be a JSON object.")
    merged = dict(pcb_spec)
    preserve_cad = bool(preserve_pcb_geometry or mode == "verify")

    # Merge board overrides
    if isinstance(override_spec.get("board"), dict):
        pcb_board = pcb_spec.get("board", {})
        ov_board = override_spec["board"]
        if preserve_cad:
            ov_board = {
                k: v for k, v in ov_board.items()
                if not (k in _VERIFY_PRESERVED_BOARD_KEYS and k in pcb_board)
            }
        merged["board"] = {**pcb_board, **ov_board}
        if (
            override_spec["board"].get("edge_clearance_mm") is not None
            and "copper_edge_clearance_mm" not in override_spec["board"]
        ):
            merged["board"]["copper_edge_clearance_mm"] = override_spec["board"]["edge_clearance_mm"]
    if (
        isinstance(override_spec.get("routing_budget"), dict)
        and override_spec["routing_budget"].get("edge_clearance_mm") is not None
        and not (
            isinstance(override_spec.get("board"), dict)
            and "copper_edge_clearance_mm" in override_spec["board"]
        )
    ):
        merged.setdefault("board", {})["copper_edge_clearance_mm"] = override_spec["routing_budget"]["edge_clearance_mm"]

    # Merge component overrides (matched by ref, refs[], or ref_prefix)
    comps = [dict(c) for c in pcb_spec.get("components", [])]
    by_ref = {str(c["ref"]): idx for idx, c in enumerate(comps)}
    skipped_missing_refs: set[str] = set()
    for ov in override_spec.get("components", []) or []:
        if not isinstance(ov, dict):
            continue
        ref = ov.get("ref")
        if ref and str(ref) in by_ref:
            idx = by_ref[str(ref)]
            base_c = comps[idx]
            ov_eff = (
                {k: v for k, v in ov.items() if not (k in _VERIFY_PRESERVED_COMP_KEYS and k in base_c)}
                if preserve_cad
                else ov
            )
            comps[idx] = {**base_c, **ov_eff}
            # Synchronize layer/side if override specified one (and was not preserved from CAD)
            if not preserve_cad:
                if "side" in ov_eff and "layer" not in ov_eff:
                    s = str(ov_eff["side"])
                    comps[idx]["layer"] = "B.Cu" if s in ("bottom", "B.Cu") else "F.Cu"
                elif "layer" in ov_eff and "side" not in ov_eff:
                    comps[idx]["side"] = "bottom" if str(ov_eff["layer"]).startswith("B.") else "top"
        elif ov.get("refs") or ov.get("ref_prefix"):
            target_refs = set(str(r) for r in (ov.get("refs") or []))
            pref = str(ov.get("ref_prefix") or "")
            patch = {k: v for k, v in ov.items() if k not in ("refs", "ref_prefix")}
            for idx, c in enumerate(comps):
                r = str(c["ref"])
                if r in target_refs or (pref and r.startswith(pref)):
                    patch_eff = (
                        {k: v for k, v in patch.items() if not (k in _VERIFY_PRESERVED_COMP_KEYS and k in c)}
                        if preserve_cad
                        else patch
                    )
                    comps[idx] = {**c, **patch_eff}
        elif ref:
            has_geom = ov.get("width_mm") is not None and _footprint_depth(ov) is not None
            if allow_missing_refs and not has_geom:
                skipped_missing_refs.add(str(ref))
                continue
            by_ref[str(ref)] = len(comps)
            comps.append(dict(ov))
    merged["components"] = comps

    # Append keepouts, copper_keepouts, groups, rigid_blocks, regions, near, nets
    if override_spec.get("keepouts"):
        merged["keepouts"] = list(pcb_spec.get("keepouts", [])) + list(override_spec["keepouts"])
    if override_spec.get("copper_keepouts"):
        merged["copper_keepouts"] = list(pcb_spec.get("copper_keepouts", [])) + list(override_spec["copper_keepouts"])
    for key in (
        "groups", "rigid_blocks", "regions", "near", "nets", "routing_budget",
        "design_rules", "default_clearance_mm", "max_displacement_mm",
        "allow_high_density_override", "allow_rotate", "outer_copper_oz", "_example_template",
    ):
        if key in override_spec:
            merged[key] = override_spec[key]

    if allow_missing_refs and skipped_missing_refs:
        if isinstance(merged.get("groups"), list):
            clean_groups = []
            for grp in merged["groups"]:
                if isinstance(grp, dict) and isinstance(grp.get("members"), list):
                    kept_m = [m for m in grp["members"] if str(m) not in skipped_missing_refs]
                    if len(kept_m) >= 2:
                        clean_groups.append({**grp, "members": kept_m})
                else:
                    clean_groups.append(grp)
            merged["groups"] = clean_groups
        if isinstance(merged.get("near"), list):
            clean_near = []
            for nr in merged["near"]:
                if isinstance(nr, dict):
                    r1 = str(nr.get("ref") or (nr.get("refs")[0] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
                    r2 = str(nr.get("target") or (nr.get("refs")[1] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
                    if r1 in skipped_missing_refs or r2 in skipped_missing_refs:
                        continue
                clean_near.append(nr)
            merged["near"] = clean_near
        if isinstance(merged.get("rigid_blocks"), list):
            clean_blks = []
            for blk in merged["rigid_blocks"]:
                if isinstance(blk, dict):
                    if str(blk.get("anchor")) in skipped_missing_refs:
                        continue
                    kept_m = [
                        m for m in (blk.get("members") or [])
                        if not (isinstance(m, dict) and str(m.get("ref")) in skipped_missing_refs)
                    ]
                    if kept_m:
                        clean_blks.append({**blk, "members": kept_m})
                else:
                    clean_blks.append(blk)
            merged["rigid_blocks"] = clean_blks
        if isinstance(merged.get("regions"), list):
            clean_regs = []
            for reg in merged["regions"]:
                if isinstance(reg, dict):
                    r_copy = dict(reg)
                    for rk in ("refs", "members"):
                        if isinstance(r_copy.get(rk), list):
                            r_copy[rk] = [r for r in r_copy[rk] if str(r) not in skipped_missing_refs]
                    clean_regs.append(r_copy)
                else:
                    clean_regs.append(reg)
            merged["regions"] = clean_regs
    return merged


# ---------------------------------------------------------------------------
# v7.0.0 Netlist Hypergraph, Role Weighting, Pin-Center HPWL & Stage-1 Seed
# ---------------------------------------------------------------------------

_HIGH_PRIO_NET_RE = re.compile(
    r"(^|[/_-])(clk|clock|sclk|mclk|xtal|osc|sw|switch|lx|ph|phase|boot|fb|feedback|vsns|isns|sense)([/_-]|$|\d)|"
    r"(_[pn]|_dp|_dm|_tx[pn]|_rx[pn]|d\+|d-|[+-])$",
    re.IGNORECASE,
)
_GND_NET_NAME_RE = re.compile(
    r"(^|[/_-])(gnd|gnda|agnd|dgnd|pgnd|vss|vssa|vssd|com|rtn)([/_-]|$|\d)",
    re.IGNORECASE,
)
_PWR_NET_NAME_RE = re.compile(
    r"(^|[/_-])(vcc|vdd|avdd|dvdd|pvdd|vbus|vin|vout|vbat|vsys|vref|vcore|pwr|\d+v\d+)([/_-]|$)",
    re.IGNORECASE,
)


def _is_cap_ref(ref: str) -> bool:
    return bool(re.match(r"^C\d+", ref, re.IGNORECASE))


def _is_ic_ref(ref: str) -> bool:
    return bool(re.match(r"^(U|IC)\d+", ref, re.IGNORECASE))


def _extract_placement_nets(
    spec: dict[str, Any],
    comps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Extract weighted pin-level nets (`2 <= degree <= 12`) for Stage-1/2/3 optimization & HPWL.

    Combines `--from-pcb` extracted `_pcb_nets`, component `pads[]` nets, explicit `spec["nets"]`,
    and `routing_budget["nets"]`.
    Role weights:
      - Diff-pairs / clocks / SW-loops / feedback: 8.0
      - Decoupling caps to IC power pins: 6.0
      - Normal signals: 1.0
    """
    comp_by_ref = {str(c["ref"]): c for c in comps}
    raw_nets: dict[str, list[dict[str, Any]]] = defaultdict(list)

    # 1. From component pads (works for both --from-pcb and JSON specs with pads!)
    for c in comps:
        ref = str(c["ref"])
        for p in c.get("pads") or []:
            if not isinstance(p, dict):
                continue
            nname = str(p.get("net") or p.get("net_name") or "").strip()
            if not nname or nname.startswith("unconnected-"):
                continue
            raw_nets[nname].append({
                "ref": ref,
                "pad": str(p.get("num", "")),
                "lx_mm": float(p.get("lx_mm", p.get("x_mm", 0.0))),
                "ly_mm": float(p.get("ly_mm", p.get("y_mm", 0.0))),
            })

    # 2. From _pcb_nets if pads weren't populated
    if not raw_nets and isinstance(spec.get("_pcb_nets"), dict):
        for nname, pins in spec["_pcb_nets"].items():
            for p in pins:
                if str(p.get("ref")) in comp_by_ref:
                    raw_nets[str(nname)].append({
                        "ref": str(p["ref"]),
                        "pad": str(p.get("pad", "")),
                        "lx_mm": float(p.get("lx_mm", 0.0)),
                        "ly_mm": float(p.get("ly_mm", 0.0)),
                    })

    # 3. Explicit spec["nets"] (pin-level or ref-level)
    for idx, entry in enumerate(spec.get("nets") or []):
        if isinstance(entry, dict):
            nname = str(entry.get("name") or f"spec_net_{idx}")
            if nname in raw_nets:
                continue
            pins_list = entry.get("pins")
            if isinstance(pins_list, list) and pins_list:
                for p in pins_list:
                    if isinstance(p, dict) and str(p.get("ref")) in comp_by_ref:
                        raw_nets[nname].append({
                            "ref": str(p["ref"]),
                            "pad": str(p.get("pad", "")),
                            "lx_mm": float(p.get("lx_mm", p.get("x_mm", 0.0))),
                            "ly_mm": float(p.get("ly_mm", p.get("y_mm", 0.0))),
                        })
            else:
                eps = entry.get("endpoints") or entry.get("refs") or []
                for r in eps:
                    if str(r) in comp_by_ref:
                        raw_nets[nname].append({"ref": str(r), "pad": "", "lx_mm": 0.0, "ly_mm": 0.0})

    # 4. Also fold routing_budget.nets if no other nets exist
    rb = spec.get("routing_budget")
    if isinstance(rb, dict) and not raw_nets:
        for idx, entry in enumerate(rb.get("nets") or []):
            eps = entry if isinstance(entry, (list, tuple)) else (entry.get("endpoints") or entry.get("refs") or [] if isinstance(entry, dict) else [])
            nname = entry.get("name", f"rb_net_{idx}") if isinstance(entry, dict) else f"rb_net_{idx}"
            for r in eps:
                if str(r) in comp_by_ref:
                    raw_nets[str(nname)].append({"ref": str(r), "pad": "", "lx_mm": 0.0, "ly_mm": 0.0})

    weighted_nets: list[dict[str, Any]] = []
    for nname in sorted(raw_nets.keys()):
        pins = raw_nets[nname]
        unique_refs = sorted({p["ref"] for p in pins})
        deg = len(unique_refs)
        if deg < 2 or deg > 12:
            continue
        is_gnd = bool(_GND_NET_NAME_RE.search(nname))
        is_pwr = bool(_PWR_NET_NAME_RE.search(nname))
        # Exclude wide GND/power planes (>6 pins on GND); keep small decoupling/local power nets
        if is_gnd and deg > 4:
            continue
        has_cap = any(_is_cap_ref(r) for r in unique_refs)
        has_ic = any(_is_ic_ref(r) for r in unique_refs)
        if _HIGH_PRIO_NET_RE.search(nname):
            w = 8.0
            role = "critical"
        elif (is_pwr or is_gnd) and has_cap and has_ic:
            w = 6.0
            role = "decoupling"
        elif has_cap and has_ic and deg == 2:
            w = 6.0
            role = "decoupling"
        elif is_gnd:
            continue
        else:
            w = 1.0
            role = "signal"
        weighted_nets.append({
            "name": nname,
            "weight": w,
            "role": role,
            "refs": unique_refs,
            "pins": pins,
        })
    return weighted_nets


def _compute_pin_center_hpwl(
    nets: list[dict[str, Any]],
    poses: dict[str, tuple[float, float, float]],
    comp_by_ref: dict[str, dict[str, Any]],
) -> tuple[float, dict[str, float]]:
    """Compute exact rotated pin-center HPWL (mm) across all placement nets."""
    total = 0.0
    per_net: dict[str, float] = {}
    for net in nets:
        xs: list[float] = []
        ys: list[float] = []
        for p in net["pins"]:
            ref = p["ref"]
            if ref not in poses:
                continue
            cx, cy, rot = poses[ref]
            mirror_y = _comp_side_flipped(comp_by_ref[ref]) if ref in comp_by_ref else False
            rx, ry = _kicad_rot_pt(p["lx_mm"], p["ly_mm"], rot, mirror_y=mirror_y)
            xs.append(cx + rx)
            ys.append(cy + ry)
        if len(xs) >= 2:
            h = (max(xs) - min(xs)) + (max(ys) - min(ys))
            per_net[net["name"]] = h
            total += h
    return round(total, 4), per_net


def _run_stage1_force_directed_seed(
    spec: dict[str, Any],
    comps: list[dict[str, Any]],
    nets: list[dict[str, Any]],
    ref_regions: dict[str, list[dict[str, Any]]],
    *,
    ox_mm: float,
    oy_mm: float,
    bw_mm: float,
    bh_mm: float,
) -> dict[str, tuple[float, float]]:
    """Stage 1: Spectral / Quadratic Laplacian + Damped Force-Directed + Thermal-Repulsion continuous seed.

    Anchors `fixed: true` components as exact Dirichlet boundary conditions, solves the exact
    weighted quadratic wirelength Laplacian in pure NumPy, and runs damped force-directed iterations
    with pairwise thermal repulsion (`power_w`) and region-centroid attraction (< 0.2s).
    """
    n = len(comps)
    if n == 0:
        return {}
    ref_to_idx = {str(c["ref"]): i for i, c in enumerate(comps)}
    fixed_mask = [bool(c.get("fixed", False)) for c in comps]

    # Per-component feasible domain [lo_x, lo_y, hi_x, hi_y] for clean projection
    doms: list[tuple[float, float, float, float]] = []
    pos_x = [0.0] * n
    pos_y = [0.0] * n
    reg_cx: list[float | None] = [None] * n
    reg_cy: list[float | None] = [None] * n
    powers = [0.0] * n
    radii = [1.0] * n

    for i, c in enumerate(comps):
        ref = str(c["ref"])
        rot0 = float(c.get("rotation_deg", 0.0))
        dx0, dy0, dx1, dy1 = _component_asym_offsets_mm(c, rot0)
        w_eff = max(0.2, dx1 - dx0)
        h_eff = max(0.2, dy1 - dy0)
        radii[i] = 0.5 * math.hypot(w_eff, h_eff)
        powers[i] = max(0.0, float(c.get("power_w", 0.0) or 0.0))

        lo_x = ox_mm - dx0
        hi_x = ox_mm + bw_mm - dx1
        lo_y = oy_mm - dy0
        hi_y = oy_mm + bh_mm - dy1
        for reg in ref_regions.get(ref, []):
            rx0, ry0, rx1, ry1 = _region_bbox(reg)
            lo_x = max(lo_x, rx0 - dx0)
            hi_x = min(hi_x, rx1 - dx1)
            lo_y = max(lo_y, ry0 - dy0)
            hi_y = min(hi_y, ry1 - dy1)
            reg_cx[i] = 0.5 * (rx0 + rx1)
            reg_cy[i] = 0.5 * (ry0 + ry1)
        if c.get("target_x_mm") is not None and c.get("window_mm") is not None:
            tx, win = float(c["target_x_mm"]), float(c["window_mm"])
            lo_x, hi_x = max(lo_x, tx - win), min(hi_x, tx + win)
        if c.get("target_y_mm") is not None and c.get("window_mm") is not None:
            ty, win = float(c["target_y_mm"]), float(c["window_mm"])
            lo_y, hi_y = max(lo_y, ty - win), min(hi_y, ty + win)
        if lo_x > hi_x:
            mid = 0.5 * (lo_x + hi_x)
            lo_x = hi_x = mid
        if lo_y > hi_y:
            mid = 0.5 * (lo_y + hi_y)
            lo_y = hi_y = mid
        doms.append((lo_x, lo_y, hi_x, hi_y))

        if fixed_mask[i]:
            pos_x[i] = float(c["x_mm"])
            pos_y[i] = float(c["y_mm"])
        elif c.get("target_x_mm") is not None and c.get("target_y_mm") is not None:
            pos_x[i] = min(hi_x, max(lo_x, float(c["target_x_mm"])))
            pos_y[i] = min(hi_y, max(lo_y, float(c["target_y_mm"])))
        elif reg_cx[i] is not None and reg_cy[i] is not None:
            pos_x[i] = min(hi_x, max(lo_x, reg_cx[i]))
            pos_y[i] = min(hi_y, max(lo_y, reg_cy[i]))
        elif c.get("x_mm") is not None and c.get("y_mm") is not None:
            pos_x[i] = min(hi_x, max(lo_x, float(c["x_mm"])))
            pos_y[i] = min(hi_y, max(lo_y, float(c["y_mm"])))
        else:
            # Deterministic spiral spread around domain center
            ang = 2.399963229728653 * (i + 1)
            r_j = 0.05 * min(bw_mm, bh_mm) * ((i % 7) + 1) / 7.0
            pos_x[i] = min(hi_x, max(lo_x, 0.5 * (lo_x + hi_x) + r_j * math.cos(ang)))
            pos_y[i] = min(hi_y, max(lo_y, 0.5 * (lo_y + hi_y) + r_j * math.sin(ang)))

    free_indices = [i for i in range(n) if not fixed_mask[i]]
    if not free_indices:
        return {str(comps[i]["ref"]): (pos_x[i], pos_y[i]) for i in range(n)}

    # Build weighted adjacency edges from star-expanded netlist + groups + near
    edges: dict[tuple[int, int], float] = defaultdict(float)
    for net in nets:
        u_refs = [ref_to_idx[r] for r in net["refs"] if r in ref_to_idx]
        d = len(u_refs)
        if d < 2:
            continue
        w_pair = float(net["weight"]) / float(d - 1)
        for a in range(d):
            for b in range(a + 1, d):
                u, v = (u_refs[a], u_refs[b]) if u_refs[a] < u_refs[b] else (u_refs[b], u_refs[a])
                edges[(u, v)] += w_pair

    for grp in spec.get("groups", []) or []:
        mems = [ref_to_idx[str(m)] for m in grp.get("members", []) if str(m) in ref_to_idx]
        for a in range(len(mems)):
            for b in range(a + 1, len(mems)):
                u, v = (mems[a], mems[b]) if mems[a] < mems[b] else (mems[b], mems[a])
                edges[(u, v)] += 4.0

    for nr in spec.get("near", []) or []:
        if not isinstance(nr, dict):
            continue
        r1 = str(nr.get("ref") or (nr.get("refs")[0] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
        r2 = str(nr.get("target") or (nr.get("refs")[1] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
        if r1 in ref_to_idx and r2 in ref_to_idx and r1 != r2:
            u, v = sorted((ref_to_idx[r1], ref_to_idx[r2]))
            edges[(u, v)] += 6.0

    # Step 1: Exact Quadratic Laplacian solve with Dirichlet anchors (pure NumPy!)
    try:
        import numpy as np  # type: ignore

        nf = len(free_indices)
        fpos = {gi: fi for fi, gi in enumerate(free_indices)}
        L_ff = np.zeros((nf, nf), dtype=np.float64)
        rhs_x = np.zeros(nf, dtype=np.float64)
        rhs_y = np.zeros(nf, dtype=np.float64)

        for (u, v), w in edges.items():
            u_free = not fixed_mask[u]
            v_free = not fixed_mask[v]
            if u_free and v_free:
                fu, fv = fpos[u], fpos[v]
                L_ff[fu, fu] += w
                L_ff[fv, fv] += w
                L_ff[fu, fv] -= w
                L_ff[fv, fu] -= w
            elif u_free and not v_free:
                fu = fpos[u]
                L_ff[fu, fu] += w
                rhs_x[fu] += w * pos_x[v]
                rhs_y[fu] += w * pos_y[v]
            elif v_free and not u_free:
                fv = fpos[v]
                L_ff[fv, fv] += w
                rhs_x[fv] += w * pos_x[u]
                rhs_y[fv] += w * pos_y[u]

        # Region centroid attraction + tiny Tikhonov regularization for numerical conditioning
        for fi, gi in enumerate(free_indices):
            reg_w = 0.5 if reg_cx[gi] is not None else 1e-3
            ax = reg_cx[gi] if reg_cx[gi] is not None else pos_x[gi]
            ay = reg_cy[gi] if reg_cy[gi] is not None else pos_y[gi]
            L_ff[fi, fi] += reg_w
            rhs_x[fi] += reg_w * ax
            rhs_y[fi] += reg_w * ay

        sol_x = np.linalg.solve(L_ff, rhs_x)
        sol_y = np.linalg.solve(L_ff, rhs_y)
        for fi, gi in enumerate(free_indices):
            lo_x, lo_y, hi_x, hi_y = doms[gi]
            pos_x[gi] = float(min(hi_x, max(lo_x, sol_x[fi])))
            pos_y[gi] = float(min(hi_y, max(lo_y, sol_y[fi])))
    except Exception:
        pass

    # Step 2: Damped Force-Directed Refinement with Thermal Repulsion & Overlap Spreading
    has_thermal = sum(1 for p in powers if p > 0.0) >= 2
    n_iters = 45 if (has_thermal or len(free_indices) >= 2) else 0
    edge_list = list(edges.items())
    hot_indices = [i for i in range(n) if powers[i] > 0.0]

    for it in range(n_iters):
        step = 0.14 * (1.0 - 0.85 * (it / max(1, n_iters)))
        fx_arr = [0.0] * n
        fy_arr = [0.0] * n

        # Attractive spring forces
        for (u, v), w in edge_list:
            dx = pos_x[v] - pos_x[u]
            dy = pos_y[v] - pos_y[u]
            fx_arr[u] += w * dx
            fy_arr[u] += w * dy
            fx_arr[v] -= w * dx
            fy_arr[v] -= w * dy

        # Region-centroid gentle attraction
        for gi in free_indices:
            if reg_cx[gi] is not None and reg_cy[gi] is not None:
                fx_arr[gi] += 0.35 * (reg_cx[gi] - pos_x[gi])
                fy_arr[gi] += 0.35 * (reg_cy[gi] - pos_y[gi])

        # Pairwise thermal repulsion between high-power sources
        if has_thermal:
            k_th = 25.0
            for a_idx in range(len(hot_indices)):
                u = hot_indices[a_idx]
                for b_idx in range(a_idx + 1, len(hot_indices)):
                    v = hot_indices[b_idx]
                    dx = pos_x[u] - pos_x[v]
                    dy = pos_y[u] - pos_y[v]
                    d_raw = math.hypot(dx, dy)
                    d2 = d_raw * d_raw + 1.0
                    mag = k_th * math.sqrt(powers[u] * powers[v]) / d2
                    if d_raw > 1e-6:
                        ux, uy = dx / d_raw, dy / d_raw
                    else:
                        # Deterministic equal-and-opposite symmetry breaking for exact-coincident hotspots!
                        lo_i, hi_i = (u, v) if u < v else (v, u)
                        ang = 2.399963229728653 * (lo_i * n + hi_i + 1)
                        sgn = 1.0 if u < v else -1.0
                        ux, uy = sgn * math.cos(ang), sgn * math.sin(ang)
                    fx_arr[u] += mag * ux
                    fy_arr[u] += mag * uy
                    fx_arr[v] -= mag * ux
                    fy_arr[v] -= mag * uy

        # Short-range overlap spreading (keeps free parts separated near optimal seed!)
        if n <= 150:
            for a_i in range(len(free_indices)):
                u = free_indices[a_i]
                for v in range(n):
                    if u == v:
                        continue
                    dx = pos_x[u] - pos_x[v]
                    dy = pos_y[u] - pos_y[v]
                    min_sep = 0.75 * (radii[u] + radii[v])
                    d = math.hypot(dx, dy)
                    if d < min_sep:
                        if d < 1e-4:
                            # Anti-symmetric equal-and-opposite push so coincident pairs always separate!
                            lo_i, hi_i = (u, v) if u < v else (v, u)
                            ang = 2.399963229728653 * (lo_i * n + hi_i + 1)
                            sgn = 1.0 if u < v else -1.0
                            ux, uy = sgn * math.cos(ang), sgn * math.sin(ang)
                        else:
                            ux, uy = dx / d, dy / d
                        push = 2.5 * (min_sep - d)
                        fx_arr[u] += push * ux
                        fy_arr[u] += push * uy

        # Apply damped displacement capped per iteration & project cleanly inside bounds
        max_step_mm = max(1.0, 0.12 * min(bw_mm, bh_mm))
        for gi in free_indices:
            dx = step * fx_arr[gi]
            dy = step * fy_arr[gi]
            norm = math.hypot(dx, dy)
            if norm > max_step_mm:
                dx = dx * (max_step_mm / norm)
                dy = dy * (max_step_mm / norm)
            lo_x, lo_y, hi_x, hi_y = doms[gi]
            pos_x[gi] = min(hi_x, max(lo_x, pos_x[gi] + dx))
            pos_y[gi] = min(hi_y, max(lo_y, pos_y[gi] + dy))

    return {str(comps[i]["ref"]): (round(pos_x[i], 4), round(pos_y[i], 4)) for i in range(n)}


def _normalize_layer_list(raw: Any, default_layers: list[str]) -> list[str]:
    if raw is None:
        return list(default_layers)
    if not isinstance(raw, list):
        raise ValueError(f"layers must be a JSON list of layer names, got {type(raw).__name__}")
    return [str(x).strip() for x in raw if str(x).strip()]


def _layer_matches_keepout(layer: str, ko_layers: list[str]) -> bool:
    up = {l.upper() for l in ko_layers}
    if "ALL" in up or "*.CU" in up or "ALL_COPPER" in up:
        return True
    if "F&B.CU" in up and layer in ("F.Cu", "B.Cu"):
        return True
    return layer in ko_layers


def _load_ortools():
    try:
        from ortools.sat.python import cp_model  # type: ignore

        return cp_model
    except ImportError:
        return None


def _resolve_kicad_cli(explicit: str | None = None) -> str | None:
    if explicit:
        if os.path.sep in explicit:
            p = Path(explicit)
            return str(p) if p.is_file() and os.access(p, os.X_OK) else None
        return shutil.which(explicit)
    local_bin = Path.home() / ".local" / "bin"
    for cand in (
        os.environ.get("PCB_KICAD_CLI"),
        "kicad10-cli",
        "kicad-cli",
        str(local_bin / "kicad10-cli"),
        str(local_bin / "kicad-cli"),
    ):
        if not cand:
            continue
        if os.path.sep in cand:
            p = Path(cand)
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)
        else:
            found = shutil.which(cand)
            if found:
                return found
    return None


def _union_clipped_rect_area(
    rects: list[tuple[float, float, float, float]],
    clip_box: tuple[float, float, float, float],
) -> float:
    """Exact area of the union of axis-aligned rectangles clipped to clip_box (never double-counts overlaps!)."""
    cx0, cy0, cx1, cy1 = clip_box
    if cx1 <= cx0 or cy1 <= cy0 or not rects:
        return 0.0
    clipped: list[tuple[float, float, float, float]] = []
    for x0, y0, x1, y1 in rects:
        ix0, iy0 = max(x0, cx0), max(y0, cy0)
        ix1, iy1 = min(x1, cx1), min(y1, cy1)
        if ix1 > ix0 and iy1 > iy0:
            clipped.append((ix0, iy0, ix1, iy1))
    if not clipped:
        return 0.0
    try:
        from shapely.geometry import box as shapely_box  # type: ignore
        from shapely.ops import unary_union  # type: ignore

        return float(unary_union([shapely_box(*r) for r in clipped]).area)
    except ImportError:
        xs = sorted({x for r in clipped for x in (r[0], r[2])})
        area = 0.0
        for i in range(len(xs) - 1):
            dx = xs[i + 1] - xs[i]
            if dx <= 0.0:
                continue
            xmid = 0.5 * (xs[i] + xs[i + 1])
            ys = sorted((r[1], r[3]) for r in clipped if r[0] <= xmid <= r[2])
            if not ys:
                continue
            cur_lo, cur_hi = ys[0]
            covered_y = 0.0
            for lo, hi in ys[1:]:
                if lo <= cur_hi:
                    cur_hi = max(cur_hi, hi)
                else:
                    covered_y += cur_hi - cur_lo
                    cur_lo, cur_hi = lo, hi
            covered_y += cur_hi - cur_lo
            area += dx * covered_y
        return area


def _merged_interval_length(intervals: list[tuple[float, float]], lo_clip: float, hi_clip: float) -> float:
    """Return total merged length of 1D intervals clipped to [lo_clip, hi_clip]."""
    if hi_clip <= lo_clip or not intervals:
        return 0.0
    clipped = []
    for a, b in intervals:
        ca, cb = max(a, lo_clip), min(b, hi_clip)
        if cb > ca:
            clipped.append((ca, cb))
    if not clipped:
        return 0.0
    clipped.sort()
    cur_a, cur_b = clipped[0]
    total = 0.0
    for a, b in clipped[1:]:
        if a <= cur_b:
            cur_b = max(cur_b, b)
        else:
            total += cur_b - cur_a
            cur_a, cur_b = a, b
    total += cur_b - cur_a
    return total


def check_courtyard_utilization(spec: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Compute per-layer courtyard area utilization against clipped, union-merged usable board area."""
    board = spec["board"]
    ox = float(board.get("origin_x_mm", 0.0))
    oy = float(board.get("origin_y_mm", 0.0))
    bw = float(board["width_mm"])
    bh = float(board["height_mm"])
    edge_margin = max(0.0, float(board.get("edge_keepout_mm", 0.0)))
    usable_box = (ox + edge_margin, oy + edge_margin, ox + bw - edge_margin, oy + bh - edge_margin)
    usable_base = max(0.0, (usable_box[2] - usable_box[0]) * (usable_box[3] - usable_box[1]))

    keepout_rects_by_layer: dict[str, list[tuple[float, float, float, float]]] = {}
    all_layer_keepouts: list[tuple[float, float, float, float]] = []
    for ko in spec.get("keepouts", []):
        kx0 = _finite_float(ko["x_min_mm"], name="keepout.x_min_mm")
        ky0 = _finite_float(ko["y_min_mm"], name="keepout.y_min_mm")
        kw = _finite_float(ko["width_mm"], name="keepout.width_mm")
        kh = _finite_float(ko["height_mm"], name="keepout.height_mm")
        if kw <= 0.0 or kh <= 0.0:
            continue
        rect = (kx0, ky0, kx0 + kw, ky0 + kh)
        klays = _normalize_layer_list(ko.get("layers"), ["F.Cu", "B.Cu"])
        if bool(ko.get("all_layers", False)) or _layer_matches_keepout("__ANY__", klays):
            all_layer_keepouts.append(rect)
        else:
            for lay in klays:
                if lay.upper() == "F&B.CU":
                    keepout_rects_by_layer.setdefault("F.Cu", []).append(rect)
                    keepout_rects_by_layer.setdefault("B.Cu", []).append(rect)
                else:
                    keepout_rects_by_layer.setdefault(lay, []).append(rect)

    comp_area_by_layer: dict[str, float] = {}
    for c in spec.get("components", []):
        lay = str(c.get("layer", "F.Cu"))
        cw = _finite_float(c.get("courtyard_width_mm", c["width_mm"]), name="courtyard_width_mm", lo=0.0, strict_lo=True)
        ch = _finite_float(c.get("courtyard_height_mm", _footprint_depth(c)), name="courtyard_height_mm", lo=0.0, strict_lo=True)
        comp_area_by_layer[lay] = comp_area_by_layer.get(lay, 0.0) + cw * ch

    report: dict[str, Any] = {}
    overflow = False
    warnings: list[str] = []
    for lay, used in comp_area_by_layer.items():
        layer_kos = keepout_rects_by_layer.get(lay, []) + all_layer_keepouts
        ko_union_area = _union_clipped_rect_area(layer_kos, usable_box)
        usable = max(1e-6, usable_base - ko_union_area)
        ratio = used / usable
        report[lay] = {
            "courtyard_area_mm2": round(used, 2),
            "keepout_union_area_mm2": round(ko_union_area, 2),
            "usable_area_mm2": round(usable, 2),
            "utilization": round(ratio, 4),
        }
        if ratio > 0.85:
            overflow = True
            warnings.append(f"Layer {lay} courtyard utilization {ratio:.1%} exceeds 85% hard single-side feasibility gate.")
        elif ratio > 0.70:
            warnings.append(f"Layer {lay} courtyard utilization {ratio:.1%} exceeds 70% high-congestion threshold.")

    return not overflow, {"by_layer": report, "warnings": warnings}


# ---------------------------------------------------------------------------
# Pre-Routing Cutline Routing Channel Capacity Gate (v5)
# ---------------------------------------------------------------------------

def _default_signal_layers(n_sig: int) -> list[str]:
    if n_sig <= 1:
        return ["F.Cu"]
    if n_sig == 2:
        return ["F.Cu", "B.Cu"]
    return ["F.Cu", "B.Cu"] + [f"In{i}.Cu" for i in range(1, n_sig - 1)]


def _parse_routing_nets(
    raw_nets: list[Any],
    comp_refs: set[str],
) -> tuple[list[dict[str, Any]] | None, str | None]:
    parsed: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_nets):
        if isinstance(entry, (list, tuple)):
            endpoints = [str(x).strip() for x in entry if str(x).strip()]
            name = f"net_{idx}"
            tracks = 1
        elif isinstance(entry, dict):
            raw_ep = entry.get("endpoints") or entry.get("refs") or []
            if not isinstance(raw_ep, list):
                return None, f"routing_budget.nets[{idx}] 'endpoints' must be a list."
            endpoints = [str(x).strip() for x in raw_ep if str(x).strip()]
            name = str(entry.get("name") or f"net_{idx}")
            tracks = int(entry.get("width_tracks", entry.get("tracks", 1)))
            if tracks < 1:
                return None, f"routing_budget.nets[{idx}] tracks must be >= 1, got {tracks}."
        else:
            return None, f"routing_budget.nets[{idx}] must be a [refA, refB] list or object."
        if len(endpoints) < 2:
            return None, f"routing_budget.nets[{idx}] ('{name}') requires at least 2 component endpoints."
        for ep in endpoints:
            if ep not in comp_refs:
                return None, f"routing_budget.nets[{idx}] ('{name}') references unknown component '{ep}'."
        parsed.append({"name": name, "endpoints": endpoints, "tracks": tracks})
    return parsed, None


def evaluate_cutline_capacity(
    spec: dict[str, Any],
    poses: dict[str, dict[str, Any]],
) -> tuple[int, dict[str, Any] | None]:
    """Evaluate X/Y cutline routing channel capacity against net crossing demand.

    Returns (rc, report_dict) where rc is EXIT_SAT (0), EXIT_UNSAT (3 on >100% overflow),
    or EXIT_INCOMPLETE (4 on malformed routing_budget). Returns (EXIT_SAT, None) if no
    routing_budget is declared.
    """
    rb = spec.get("routing_budget")
    if rb is None:
        return EXIT_SAT, None
    if not isinstance(rb, dict):
        return EXIT_INCOMPLETE, {"error": "routing_budget must be a JSON object."}

    try:
        sig_layers = int(rb.get("signal_layers", 2))
        if sig_layers < 1:
            raise ValueError("signal_layers must be >= 1")
        if "min_pitch_mm" in rb and rb["min_pitch_mm"] is not None:
            pitch_mm = float(rb["min_pitch_mm"])
        else:
            tw = float(rb.get("track_width_mm", 0.15))
            cl = float(rb.get("clearance_mm", 0.15))
            pitch_mm = tw + cl
        if not (math.isfinite(pitch_mm) and pitch_mm > 0.0):
            raise ValueError(f"min_pitch_mm must be finite > 0, got {pitch_mm}")
        via_eff = float(rb.get("via_blocking_factor", 1.0))
        if not (math.isfinite(via_eff) and 0.0 < via_eff <= 1.0):
            raise ValueError(f"via_blocking_factor must be in (0, 1], got {via_eff}")
        edge_clr = float(rb.get("edge_clearance_mm", spec["board"].get("edge_keepout_mm", 0.3)))
        if not (math.isfinite(edge_clr) and edge_clr >= 0.0):
            raise ValueError(f"edge_clearance_mm must be >= 0, got {edge_clr}")
        warn_thr = _finite_float(rb.get("warn_utilization", 0.85), name="warn_utilization", lo=0.0, hi=1.0, strict_lo=True)
        fail_thr = _finite_float(rb.get("fail_utilization", 1.00), name="fail_utilization", lo=0.0, hi=1.0, strict_lo=True)
        if warn_thr > fail_thr:
            raise ValueError(f"warn_utilization ({warn_thr}) must be <= fail_utilization ({fail_thr})")
        n_samples = int(rb.get("sample_cutlines", 9))
        if n_samples < 1 or n_samples > 200:
            raise ValueError("sample_cutlines must be in 1..200")
    except Exception as exc:
        return EXIT_INCOMPLETE, {"error": f"Invalid routing_budget field: {exc}"}

    raw_sig_names = rb.get("signal_layer_names")
    if isinstance(raw_sig_names, list) and raw_sig_names:
        sig_layer_names = [str(x) for x in raw_sig_names]
        sig_layers = len(sig_layer_names)
    else:
        sig_layer_names = _default_signal_layers(sig_layers)

    comp_refs = set(poses.keys())
    raw_nets = rb.get("nets") or []
    if not isinstance(raw_nets, list):
        return EXIT_INCOMPLETE, {"error": "routing_budget.nets must be a list."}
    nets, net_err = _parse_routing_nets(raw_nets, comp_refs)
    if net_err or nets is None:
        return EXIT_INCOMPLETE, {"error": net_err or "Invalid routing_budget.nets"}

    raw_crossings = rb.get("net_crossings") or []
    if not isinstance(raw_crossings, list):
        return EXIT_INCOMPLETE, {"error": "routing_budget.net_crossings must be a list."}

    # Auto-build nets from PCB/component ratsnest when routing_budget supplies rules without explicit nets/crossings
    auto_ratsnest_nets = False
    if not nets and not raw_crossings:
        extracted_nets = _extract_placement_nets(spec, spec.get("components", []))
        for enet in extracted_nets:
            eps = [r for r in enet["refs"] if r in comp_refs]
            if len(eps) >= 2:
                nets.append({"name": enet["name"], "endpoints": eps, "tracks": 1})
        if nets:
            auto_ratsnest_nets = True

    board = spec["board"]
    ox = float(board.get("origin_x_mm", 0.0))
    oy = float(board.get("origin_y_mm", 0.0))
    bw = float(board["width_mm"])
    bh = float(board["height_mm"])

    # Pre-collect keepout boxes (including copper_keepouts that forbid tracks!) and obstructing fixed/THT/large components
    keepouts = []
    routing_ko_sources = list(spec.get("keepouts", [])) + [
        cko for cko in (spec.get("copper_keepouts", []) or [])
        if isinstance(cko, dict) and cko.get("tracks_not_allowed", True)
    ]
    for ko in routing_ko_sources:
        kx0 = float(ko["x_min_mm"])
        ky0 = float(ko["y_min_mm"])
        kw = float(ko["width_mm"])
        kh = float(ko["height_mm"])
        if kw <= 0.0 or kh <= 0.0:
            continue
        raw_kl = [str(l) for l in ko.get("layers", ["F.Cu", "B.Cu"])]
        all_layers = bool(ko.get("all_layers", False)) or any(l.upper() in ("ALL", "*.CU", "ALL_COPPER") for l in raw_kl)
        # Treat isolation moats / full-stack keepouts (all default layers on 2-layer board) cleanly
        blocked_layers = set(sig_layer_names) if all_layers else (set(raw_kl) & set(sig_layer_names))
        if blocked_layers:
            keepouts.append((kx0, ky0, kx0 + kw, ky0 + kh, blocked_layers))

    comp_blocks = []
    for c in spec.get("components", []):
        ref = str(c["ref"])
        pose = poses.get(ref)
        if not pose:
            continue
        cw_raw = float(c["width_mm"])
        ch_raw = float(_footprint_depth(c))
        rot_deg = float(pose.get("rotation_deg", c.get("rotation_deg", 0.0)))
        cw, ch = _rotated_bbox_wh(cw_raw, ch_raw, rot_deg)
        is_tht = bool(c.get("through_hole", False)) or bool(c.get("block_routing_all_layers", False))
        explicit_block = c.get("block_routing")
        # Fixed or large components (>=6mm) block routing on their own layer; THT blocks all layers
        blocks = bool(explicit_block) if explicit_block is not None else (is_tht or bool(c.get("fixed", False)) or min(cw, ch) >= 6.0)
        if not blocks:
            continue
        lay = str(c.get("layer", "F.Cu"))
        blocked_layers = set(sig_layer_names) if is_tht else ({lay} & set(sig_layer_names))
        if blocked_layers:
            px, py = float(pose["x_mm"]), float(pose["y_mm"])
            comp_blocks.append((px - cw / 2.0, py - ch / 2.0, px + cw / 2.0, py + ch / 2.0, blocked_layers))

    all_obstacles = keepouts + comp_blocks

    # Pre-compute bounding X/Y spans for each net from solved component centers
    net_spans = []
    for net in nets:
        xs = [float(poses[r]["x_mm"]) for r in net["endpoints"]]
        ys = [float(poses[r]["y_mm"]) for r in net["endpoints"]]
        net_spans.append((min(xs), max(xs), min(ys), max(ys), int(net["tracks"]), net["name"]))

    def _eval_one_cutline(axis: str, pos: float, explicit_demand: int | None, label: str) -> dict[str, Any]:
        if axis == "x":
            lo_clip, hi_clip = oy + edge_clr, oy + bh - edge_clr
            full_span = max(0.0, hi_clip - lo_clip)
            per_layer_intervals: dict[str, list[tuple[float, float]]] = {l: [] for l in sig_layer_names}
            for x0, y0, x1, y1, blays in all_obstacles:
                if x0 - 1e-6 <= pos <= x1 + 1e-6:
                    for l in blays:
                        per_layer_intervals[l].append((y0, y1))
            net_demand = sum(tr for xlo, xhi, _, _, tr, _ in net_spans if xlo + 1e-6 < pos < xhi - 1e-6)
        else:
            lo_clip, hi_clip = ox + edge_clr, ox + bw - edge_clr
            full_span = max(0.0, hi_clip - lo_clip)
            per_layer_intervals = {l: [] for l in sig_layer_names}
            for x0, y0, x1, y1, blays in all_obstacles:
                if y0 - 1e-6 <= pos <= y1 + 1e-6:
                    for l in blays:
                        per_layer_intervals[l].append((x0, x1))
            net_demand = sum(tr for _, _, ylo, yhi, tr, _ in net_spans if ylo + 1e-6 < pos < yhi - 1e-6)

        passable_by_layer: dict[str, float] = {}
        raw_tracks_total = 0.0
        for l in sig_layer_names:
            blocked = _merged_interval_length(per_layer_intervals[l], lo_clip, hi_clip)
            passable = max(0.0, full_span - blocked)
            passable_by_layer[l] = round(passable, 3)
            raw_tracks_total += math.floor((passable + 1e-9) / pitch_mm)

        capacity_tracks = round(raw_tracks_total * via_eff, 2)
        demand_tracks = explicit_demand if explicit_demand is not None else net_demand
        if explicit_demand is not None and net_demand > explicit_demand:
            demand_tracks = net_demand

        if capacity_tracks <= 0.0:
            util = float("inf") if demand_tracks > 0 else 0.0
        else:
            util = demand_tracks / capacity_tracks

        avg_passable = sum(passable_by_layer.values()) / max(1, len(sig_layer_names))
        return {
            "label": label,
            "axis": axis,
            "position_mm": round(pos, 3),
            "demand_tracks": int(demand_tracks),
            "capacity_tracks": capacity_tracks,
            "avg_passable_width_mm": round(avg_passable, 3),
            "passable_width_by_layer_mm": passable_by_layer,
            "utilization": round(util, 4) if math.isfinite(util) else None,
            "utilization_infinite": not math.isfinite(util),
            "overflow": util > fail_thr + 1e-9,
            "warning": (warn_thr + 1e-9) < util <= (fail_thr + 1e-9),
        }

    evaluated: list[dict[str, Any]] = []

    # 1. Explicit user-declared cutlines in net_crossings
    for idx, nc in enumerate(raw_crossings):
        if not isinstance(nc, dict):
            return EXIT_INCOMPLETE, {"error": f"routing_budget.net_crossings[{idx}] must be an object."}
        axis = str(nc.get("axis", "")).strip().lower()
        if axis not in ("x", "y"):
            return EXIT_INCOMPLETE, {"error": f"routing_budget.net_crossings[{idx}].axis must be 'x' or 'y'."}
        try:
            pos = float(nc["position_mm"])
            req_tr = int(nc["required_tracks"])
            if not math.isfinite(pos) or req_tr < 0:
                raise ValueError("position_mm must be finite and required_tracks >= 0")
        except Exception as exc:
            return EXIT_INCOMPLETE, {"error": f"Invalid routing_budget.net_crossings[{idx}]: {exc}"}
        lbl = str(nc.get("label") or f"explicit_{axis}_{idx}")
        evaluated.append(_eval_one_cutline(axis, pos, req_tr, lbl))

    # 2. Automatic interior cutlines across X & Y (uniform samples + obstacle midpoints) when nets are given
    if net_spans:
        x_positions: list[float] = [ox + bw * (i + 1) / (n_samples + 1) for i in range(n_samples)]
        y_positions: list[float] = [oy + bh * (i + 1) / (n_samples + 1) for i in range(n_samples)]
        for x0, y0, x1, y1, _ in keepouts:
            xm = 0.5 * (x0 + x1)
            ym = 0.5 * (y0 + y1)
            if ox < xm < ox + bw:
                x_positions.append(xm)
            if oy < ym < oy + bh:
                y_positions.append(ym)

        # Deduplicate close positions (within 0.2mm)
        def _dedup(vals: list[float]) -> list[float]:
            out: list[float] = []
            for v in sorted(vals):
                if not out or abs(v - out[-1]) > 0.2:
                    out.append(v)
            return out

        for idx, xp in enumerate(_dedup(x_positions)):
            evaluated.append(_eval_one_cutline("x", xp, None, f"auto_x_{idx}"))
        for idx, yp in enumerate(_dedup(y_positions)):
            evaluated.append(_eval_one_cutline("y", yp, None, f"auto_y_{idx}"))

    if not evaluated:
        # Rules-only pre-flight (no nets/crossings declared and no PCB ratsnest nets): do NOT fail exit 4!
        # Escape-ring and heavy-copper checks still run cleanly on exit 0.
        return EXIT_SAT, {
            "status": "SKIPPED_NO_NETS",
            "signal_layers": sig_layers,
            "signal_layer_names": sig_layer_names,
            "min_pitch_mm": round(pitch_mm, 4),
            "via_blocking_factor": via_eff,
            "cutlines_evaluated": 0,
            "overflow_count": 0,
            "warning_count": 0,
            "warnings": [],
            "recommendations": [],
            "notice": {
                "code": "CUTLINE_SKIPPED_NO_NETS",
                "severity": "info",
                "message": (
                    "routing_budget supplied copper rules without explicit nets/net_crossings or PCB ratsnest nets; "
                    "cutline evaluation skipped (SKIPPED_NO_NETS) while escape-ring & heavy-copper checks continue."
                ),
            },
        }

    overflows = [c for c in evaluated if c["overflow"]]
    warns = [c for c in evaluated if c["warning"]]

    def _util_key(c: dict[str, Any]) -> float:
        return float("inf") if c["utilization_infinite"] else float(c["utilization"] or 0.0)

    worst = max(evaluated, key=_util_key) if evaluated else None
    recommendations: list[str] = []
    if overflows and worst is not None:
        next_sig = sig_layers + 2
        deficit = max(1, int(math.ceil(worst["demand_tracks"] - worst["capacity_tracks"])))
        extra_mm = round((deficit / max(1, sig_layers)) * pitch_mm / max(via_eff, 0.1), 2)
        ortho = "board height (Y)" if worst["axis"] == "x" else "board width (X)"
        recommendations = [
            f"Increase routing layers from {sig_layers} signal layer(s) to {next_sig} signal layers (e.g. 2L->4L or 4L->6L stackup).",
            f"Widen {ortho} by at least +{extra_mm} mm across cutline '{worst['label']}' ({worst['axis']}={worst['position_mm']} mm).",
            "Relocate or shrink keepouts / fixed THT obstructions intersecting the bottleneck cutline, or repartition net-crossing component groups.",
        ]

    warnings_text = [
        f"Cutline '{c['label']}' ({c['axis']}={c['position_mm']} mm) utilization {c['utilization']:.1%} > {warn_thr:.0%} ({c['demand_tracks']}/{c['capacity_tracks']} tracks)."
        for c in warns
    ]

    report = {
        "status": "CONGESTION_CUTLINE_OVERFLOW" if overflows else ("WARNING" if warns else "PASS"),
        "signal_layers": sig_layers,
        "signal_layer_names": sig_layer_names,
        "min_pitch_mm": round(pitch_mm, 4),
        "via_blocking_factor": via_eff,
        "cutlines_evaluated": len(evaluated),
        "overflow_count": len(overflows),
        "warning_count": len(warns),
        "worst_cutline": worst,
        "overflow_cutlines": overflows[:10],
        "warnings": warnings_text,
        "recommendations": recommendations,
    }
    return (EXIT_UNSAT if overflows else EXIT_SAT), report


def evaluate_escape_ring_capacity(
    spec: dict[str, Any],
    poses: dict[str, dict[str, Any]],
) -> tuple[int, dict[str, Any] | None]:
    """Fine-pitch IC local perimeter escape-ring capacity gate (ESCAPE_RING_OVERFLOW).

    Evaluates components that declare `pin_count` or `signal_pin_count` (especially fine-pitch
    <= 0.65 mm or >= 24-pin packages) to verify that the perimeter escape ring around the package
    has enough unobstructed routing channel capacity across available signal layers.
    """
    candidates = [
        c for c in spec.get("components", [])
        if c.get("pin_count") is not None or c.get("signal_pin_count") is not None
    ]
    if not candidates:
        return EXIT_SAT, None

    rb = spec.get("routing_budget") if isinstance(spec.get("routing_budget"), dict) else {}
    try:
        raw_sig_names = rb.get("signal_layer_names")
        if isinstance(raw_sig_names, list) and raw_sig_names:
            sig_layer_names = [str(x) for x in raw_sig_names]
            sig_layers = len(sig_layer_names)
        else:
            sig_layers = int(rb.get("signal_layers", 2))
            if sig_layers < 1:
                raise ValueError("signal_layers must be >= 1")
            sig_layer_names = _default_signal_layers(sig_layers)
        if rb.get("min_pitch_mm") is not None:
            pitch_mm = _finite_float(rb["min_pitch_mm"], name="min_pitch_mm", lo=0.0, strict_lo=True)
        else:
            tw = _finite_float(rb.get("track_width_mm", 0.15), name="track_width_mm", lo=0.0, strict_lo=True)
            cl = _finite_float(rb.get("clearance_mm", 0.15), name="clearance_mm", lo=0.0, strict_lo=True)
            pitch_mm = tw + cl
        via_eff = _finite_float(rb.get("via_blocking_factor", 0.85), name="via_blocking_factor", lo=0.0, hi=1.0, strict_lo=True)
        edge_clr = _finite_float(rb.get("edge_clearance_mm", spec["board"].get("edge_keepout_mm", 0.3)), name="edge_clearance_mm", lo=0.0)
        warn_thr = _finite_float(rb.get("escape_warn_utilization", rb.get("warn_utilization", 0.85)), name="escape_warn_utilization", lo=0.0, hi=1.0, strict_lo=True)
        fail_thr = _finite_float(rb.get("escape_fail_utilization", rb.get("fail_utilization", 1.00)), name="escape_fail_utilization", lo=0.0, hi=1.0, strict_lo=True)
    except Exception as exc:
        return EXIT_INCOMPLETE, {"error": f"Invalid escape-ring routing parameter: {exc}"}

    board = spec["board"]
    ox = float(board.get("origin_x_mm", 0.0))
    oy = float(board.get("origin_y_mm", 0.0))
    bw = float(board["width_mm"])
    bh = float(board["height_mm"])
    bx0, by0 = ox + edge_clr, oy + edge_clr
    bx1, by1 = ox + bw - edge_clr, oy + bh - edge_clr

    # Collect obstacles per layer (keepouts + track-forbidding copper_keepouts + other placed components)
    keepout_obs: list[tuple[float, float, float, float, set[str]]] = []
    esc_ko_sources = list(spec.get("keepouts", [])) + [
        cko for cko in (spec.get("copper_keepouts", []) or [])
        if isinstance(cko, dict) and cko.get("tracks_not_allowed", True)
    ]
    for ko in esc_ko_sources:
        kx0 = float(ko["x_min_mm"])
        ky0 = float(ko["y_min_mm"])
        kw = float(ko["width_mm"])
        kh = float(ko["height_mm"])
        if kw <= 0.0 or kh <= 0.0:
            continue
        klays = _normalize_layer_list(ko.get("layers"), ["F.Cu", "B.Cu"])
        blays = {l for l in sig_layer_names if bool(ko.get("all_layers", False)) or _layer_matches_keepout(l, klays)}
        if blays:
            keepout_obs.append((kx0, ky0, kx0 + kw, ky0 + kh, blays))

    comp_obs: list[tuple[str, float, float, float, float, set[str]]] = []
    for oc in spec.get("components", []):
        oref = str(oc["ref"])
        op = poses.get(oref)
        if not op:
            continue
        ow, oh = _rotated_bbox_wh(float(oc["width_mm"]), float(_footprint_depth(oc)), float(op.get("rotation_deg", oc.get("rotation_deg", 0.0))))
        is_tht = bool(oc.get("through_hole", False)) or bool(oc.get("block_routing_all_layers", False))
        olay = str(oc.get("layer", "F.Cu"))
        blays = set(sig_layer_names) if is_tht else ({olay} & set(sig_layer_names))
        if blays:
            px, py = float(op["x_mm"]), float(op["y_mm"])
            comp_obs.append((oref, px - ow / 2.0, py - oh / 2.0, px + ow / 2.0, py + oh / 2.0, blays))

    checked: list[dict[str, Any]] = []
    overflows: list[dict[str, Any]] = []
    warns: list[dict[str, Any]] = []

    for c in candidates:
        ref = str(c["ref"])
        pose = poses.get(ref)
        if not pose:
            continue
        try:
            raw_pc = c.get("pin_count")
            raw_spc = c.get("signal_pin_count")
            if isinstance(raw_pc, bool) or isinstance(raw_spc, bool):
                raise ValueError(f"pin_count/signal_pin_count on {ref} must be integers, not bool")
            if raw_pc is not None:
                pin_count = int(raw_pc)
                if pin_count < 0:
                    raise ValueError(f"pin_count on {ref} must be >= 0")
            else:
                pin_count = int(raw_spc)
                if pin_count < 0:
                    raise ValueError(f"signal_pin_count on {ref} must be >= 0")
            if raw_spc is not None:
                req_pins = int(raw_spc)
                if req_pins < 0:
                    raise ValueError(f"signal_pin_count on {ref} must be >= 0")
                if raw_pc is not None and pin_count == 0 and req_pins > 0:
                    raise ValueError(f"pin_count=0 conflicts with signal_pin_count={req_pins} on {ref}")
            else:
                req_pins = int(math.ceil(pin_count * 0.75)) if pin_count > 0 else 0
            # Cleanly skip 0-pin mechanical parts (mounting holes, standoffs, shields)
            if pin_count == 0 and req_pins == 0:
                continue
            pin_pitch = _finite_float(c["pitch_mm"], name=f"{ref}.pitch_mm", lo=0.0, strict_lo=True) if c.get("pitch_mm") is not None else None
            ring_mm = _finite_float(c.get("escape_ring_mm", 2.0), name=f"{ref}.escape_ring_mm", lo=0.1)
        except Exception as exc:
            return EXIT_INCOMPLETE, {"error": f"Invalid escape-ring metadata on {ref}: {exc}"}

        # Skip coarse low-pin-count packages unless signal_pin_count was explicitly specified
        if c.get("signal_pin_count") is None and pin_count < 24 and (pin_pitch is None or pin_pitch > 0.65):
            continue

        cw, ch = _rotated_bbox_wh(float(c["width_mm"]), float(_footprint_depth(c)), float(pose.get("rotation_deg", c.get("rotation_deg", 0.0))))
        px, py = float(pose["x_mm"]), float(pose["y_mm"])
        rx0, ry0 = px - cw / 2.0 - ring_mm, py - ch / 2.0 - ring_mm
        rx1, ry1 = px + cw / 2.0 + ring_mm, py + ch / 2.0 + ring_mm

        obs_for_ref = keepout_obs + [(x0, y0, x1, y1, bl) for oref, x0, y0, x1, y1, bl in comp_obs if oref != ref]
        # Evaluate 4 perimeter edges of the escape ring on each signal layer
        total_tracks = 0.0
        passable_by_layer: dict[str, float] = {}
        for lay in sig_layer_names:
            edge_passable = 0.0
            # Left & Right vertical edges (at x=rx0, x=rx1, spanning [ry0, ry1])
            for ex in (rx0, rx1):
                if bx0 <= ex <= bx1:
                    lo_e, hi_e = max(ry0, by0), min(ry1, by1)
                    if hi_e > lo_e:
                        ints = [(y0, y1) for x0, y0, x1, y1, bl in obs_for_ref if lay in bl and x0 - 1e-6 <= ex <= x1 + 1e-6]
                        blk = _merged_interval_length(ints, lo_e, hi_e)
                        edge_passable += max(0.0, (hi_e - lo_e) - blk)
            # Bottom & Top horizontal edges (at y=ry0, y=ry1, spanning [rx0, rx1])
            for ey in (ry0, ry1):
                if by0 <= ey <= by1:
                    lo_e, hi_e = max(rx0, bx0), min(rx1, bx1)
                    if hi_e > lo_e:
                        ints = [(x0, x1) for x0, y0, x1, y1, bl in obs_for_ref if lay in bl and y0 - 1e-6 <= ey <= y1 + 1e-6]
                        blk = _merged_interval_length(ints, lo_e, hi_e)
                        edge_passable += max(0.0, (hi_e - lo_e) - blk)
            passable_by_layer[lay] = round(edge_passable, 3)
            # Non-component layers require fanout vias, slightly reducing effective ring capacity
            layer_eff = 1.0 if lay == str(c.get("layer", "F.Cu")) else via_eff
            total_tracks += math.floor((edge_passable + 1e-9) / pitch_mm) * layer_eff

        cap_tracks = round(total_tracks, 2)
        if cap_tracks <= 0.0:
            util = float("inf") if req_pins > 0 else 0.0
        else:
            util = req_pins / cap_tracks
        is_ovf = util > fail_thr + 1e-9
        is_warn = (warn_thr + 1e-9) < util <= (fail_thr + 1e-9)
        entry = {
            "ref": ref,
            "pin_count": pin_count,
            "required_escape_tracks": req_pins,
            "pitch_mm": pin_pitch,
            "escape_ring_mm": ring_mm,
            "capacity_tracks": cap_tracks,
            "passable_perimeter_by_layer_mm": passable_by_layer,
            "utilization": round(util, 4) if math.isfinite(util) else None,
            "utilization_infinite": not math.isfinite(util),
            "overflow": is_ovf,
            "warning": is_warn,
            "code": "ESCAPE_RING_OVERFLOW" if is_ovf else None,
        }
        checked.append(entry)
        if is_ovf:
            overflows.append(entry)
        elif is_warn:
            warns.append(entry)

    if not checked:
        return EXIT_SAT, None

    recommendations: list[str] = []
    if overflows:
        refs = ", ".join(e["ref"] for e in overflows[:5])
        recommendations = [
            f"Clear passives/keepouts around fine-pitch IC(s) {refs} to widen the local escape ring.",
            f"Add routing layers (currently {sig_layers} signal layer(s)) or tighten trace/space pitch (< {pitch_mm} mm) within fab capability.",
            "Rotate or shift the IC away from board edges/keepouts so all 4 perimeter sides can fan out.",
        ]

    report = {
        "status": "ESCAPE_RING_OVERFLOW" if overflows else ("WARNING" if warns else "PASS"),
        "checked_count": len(checked),
        "overflow_count": len(overflows),
        "warning_count": len(warns),
        "components": checked,
        "overflows": overflows,
        "recommendations": recommendations,
    }
    return (EXIT_UNSAT if overflows else EXIT_SAT), report


def _evaluate_heavy_copper_fine_pitch_warnings(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect heavy-copper outer rules (>= 0.18 mm track or clearance, e.g. 2oz 0.20/0.20 mm)
    combined with fine-pitch (<= 0.55 mm) multi-pin QFN/LQFP/TSSOP packages.
    """
    rb = spec.get("routing_budget") if isinstance(spec.get("routing_budget"), dict) else {}
    dr = spec.get("design_rules") if isinstance(spec.get("design_rules"), dict) else {}
    board = spec.get("board") if isinstance(spec.get("board"), dict) else {}

    def _opt_pos(*vals: Any) -> float | None:
        for v in vals:
            if v is not None and not isinstance(v, bool):
                try:
                    f = float(v)
                    if math.isfinite(f) and f > 0.0:
                        return f
                except (TypeError, ValueError):
                    pass
        return None

    trace_w = _opt_pos(
        rb.get("track_width_mm"),
        rb.get("min_track_width_mm"),
        dr.get("min_track_width_mm"),
        dr.get("track_width_mm"),
        board.get("min_track_width_mm"),
    )
    clearance = _opt_pos(
        rb.get("clearance_mm"),
        rb.get("min_clearance_mm"),
        dr.get("min_clearance_mm"),
        dr.get("clearance_mm"),
        board.get("min_clearance_mm"),
    )
    outer_oz = _opt_pos(
        rb.get("outer_copper_oz"),
        dr.get("outer_copper_oz"),
        board.get("outer_copper_oz"),
        spec.get("outer_copper_oz"),
    )
    if trace_w is None and clearance is None:
        min_pitch_rule = _opt_pos(rb.get("min_pitch_mm"))
        if min_pitch_rule is not None:
            trace_w = min_pitch_rule / 2.0
            clearance = min_pitch_rule / 2.0
        elif outer_oz is not None and outer_oz >= 2.0 - 1e-9:
            trace_w = 0.20
            clearance = 0.20
    if trace_w is None and clearance is not None:
        trace_w = clearance
    if clearance is None and trace_w is not None:
        clearance = trace_w

    is_heavy = (
        (outer_oz is not None and outer_oz >= 2.0 - 1e-9)
        or (
            trace_w is not None
            and clearance is not None
            and trace_w >= 0.19 - 1e-9
            and clearance >= 0.19 - 1e-9
        )
    )
    if not is_heavy:
        return []

    eff_tw = trace_w if trace_w is not None else 0.20
    eff_cl = clearance if clearance is not None else 0.20
    via_dia = _opt_pos(
        rb.get("via_diameter_mm"),
        rb.get("min_via_diameter_mm"),
        dr.get("min_via_diameter_mm"),
        dr.get("via_diameter_mm"),
        board.get("min_via_diameter_mm"),
    ) or 0.50

    pass_through_need = eff_tw + 2.0 * eff_cl
    via_row_pitch = via_dia + eff_cl
    warnings_out: list[dict[str, Any]] = []

    for c in spec.get("components", []):
        if not isinstance(c, dict):
            continue
        ref = str(c.get("ref") or "").strip()
        if not ref:
            continue
        raw_pc = c.get("pin_count")
        raw_spc = c.get("signal_pin_count")
        if raw_pc is not None and not isinstance(raw_pc, bool):
            try:
                if int(raw_pc) == 0:
                    continue
            except (TypeError, ValueError):
                pass
        pitch_mm = _opt_pos(c.get("pitch_mm"))
        if pitch_mm is None or pitch_mm > 0.55 + 1e-9:
            continue

        # Require multi-pin package when pin_count is explicitly supplied
        pkg_hint = str(c.get("package") or c.get("footprint") or "").upper()
        is_multipin_pkg = any(k in pkg_hint for k in ("QFN", "DFN", "LQFP", "TQFP", "QFP", "TSSOP", "SSOP", "MSOP", "VQFN", "WQFN", "BGA", "SON"))
        pin_cnt_int: int | None = None
        if raw_pc is not None and not isinstance(raw_pc, bool):
            try:
                pin_cnt_int = int(raw_pc)
            except (TypeError, ValueError):
                pin_cnt_int = None
        elif raw_spc is not None and not isinstance(raw_spc, bool):
            try:
                pin_cnt_int = int(raw_spc)
            except (TypeError, ValueError):
                pin_cnt_int = None
        if pin_cnt_int is not None and pin_cnt_int < 8 and not is_multipin_pkg:
            continue

        pad_w = _opt_pos(c.get("pad_width_mm"))
        if pad_w is None:
            pad_w = 0.5 * pitch_mm
        pad_gap = pitch_mm - pad_w
        if pad_gap < pass_through_need - 1e-9:
            warnings_out.append({
                "code": "FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK",
                "ref": ref,
                "pitch_mm": round(pitch_mm, 3),
                "pad_width_mm": round(pad_w, 3),
                "pad_gap_mm": round(pad_gap, 3),
                "min_track_width_mm": round(eff_tw, 3),
                "min_clearance_mm": round(eff_cl, 3),
                "pass_through_need_mm": round(pass_through_need, 3),
                "via_row_pitch_mm": round(via_row_pitch, 3),
                "detail": (
                    f"{ref} (pitch {pitch_mm:.2f} mm, pad gap {pad_gap:.3f} mm) under heavy-copper outer rules "
                    f"(track {eff_tw:.2f} mm, clearance {eff_cl:.2f} mm) requires {pass_through_need:.3f} mm "
                    f"pass-through width (via row pitch {via_row_pitch:.3f} mm) > pad gap. "
                    "Reserve unobstructed outward fanout corridors >= 2.5 mm on ALL 4 sides of fine-pitch packages "
                    "for staggered dogbone vias, or step down to 1oz outer if current permits."
                ),
            })
    return warnings_out


# ---------------------------------------------------------------------------
# v7.0.0 3-Stage Deterministic EDA Placement Engine (CP-SAT + CEGAR + LNS)
# ---------------------------------------------------------------------------

def _resolve_allowed_rotations(
    c: dict[str, Any],
    mode: str | None,
    *,
    allow_rotate: bool = False,
) -> list[float]:
    """Determine allowed rotation set for component `c` under `mode`.

    - In `verify` mode, ALWAYS lock to exact `[rot0]` (never rotate a fixed component during verify!).
    - Explicit per-component `allowed_rotations` or `allowed_rotations_deg` is honored in non-verify modes.
    - In `legalize` mode, default free components to `[rot0]` unless `allow_rotate=True` or explicit per-component list.
    """
    rot0 = round(float(c.get("rotation_deg", 0.0)) % 360.0, 4)
    if abs(rot0 - 360.0) < 1e-6:
        rot0 = 0.0
    if mode == "verify":
        return [rot0]
    raw = c.get("allowed_rotations")
    if raw is None:
        raw = c.get("allowed_rotations_deg")
    if isinstance(raw, list) and raw:
        out: list[float] = []
        for v in raw:
            r = round(_finite_float(v, name=f"{c.get('ref')}.allowed_rotations") % 360.0, 4)
            if abs(r - 360.0) < 1e-6:
                r = 0.0
            if r not in out:
                out.append(r)
        if out:
            return out
    if c.get("fixed") or c.get("lock_rotation") or c.get("edge") or c.get("allowed_edge_overhang"):
        return [rot0]
    if mode in ("synthesize", "refine") or (mode == "legalize" and allow_rotate):
        base = [0.0, 90.0, 180.0, 270.0]
        if rot0 not in base:
            base.insert(0, rot0)
        return base
    return [rot0]


def _build_comp_rot_geometry(
    c: dict[str, Any],
    allowed_rots: list[float],
    scale: float,
) -> dict[str, Any]:
    """Precompute outer bounds, inscribed CEGAR bounds, and rotated pad offsets for every allowed rotation."""
    mirror_y = _comp_side_flipped(c)
    has_custom_geom = _component_has_custom_geometry(c)
    outer_u: list[tuple[int, int, int, int]] = []
    inner_u: list[tuple[int, int, int, int]] = []
    outer_mm: list[tuple[float, float, float, float]] = []
    is_cegar_nonrect = False
    min_fill_ratio = 1.0
    pad_bounds_u: list[tuple[int, int, int, int] | None] = []
    pad_bounds_mm: list[tuple[float, float, float, float] | None] = []

    for r_deg in allowed_rots:
        dx0, dy0, dx1, dy1 = _component_asym_offsets_mm(c, r_deg)
        outer_mm.append((dx0, dy0, dx1, dy1))
        if c.get("fixed") and len(allowed_rots) == 1:
            fx_mm = float(c["x_mm"])
            fy_mm = float(c["y_mm"])
            fx = _mm_to_units_round(fx_mm, scale)
            fy = _mm_to_units_round(fy_mm, scale)
            o_l = max(0, fx - _mm_to_units_floor(fx_mm + dx0, scale))
            o_r = max(0, _mm_to_units_ceil(fx_mm + dx1, scale) - fx)
            o_b = max(0, fy - _mm_to_units_floor(fy_mm + dy0, scale))
            o_t = max(0, _mm_to_units_ceil(fy_mm + dy1, scale) - fy)
            outer_u.append((o_l, o_r, o_b, o_t))
        else:
            o_l = _mm_to_units_ceil(-dx0, scale)
            o_r = _mm_to_units_ceil(dx1, scale)
            o_b = _mm_to_units_ceil(-dy0, scale)
            o_t = _mm_to_units_ceil(dy1, scale)
            outer_u.append((o_l, o_r, o_b, o_t))

        if has_custom_geom:
            nr, fr, ins = _compute_inscribed_box_for_shape(c, r_deg, mirror_y=mirror_y)
            if nr:
                is_cegar_nonrect = True
                min_fill_ratio = min(min_fill_ratio, fr)
                # Use floor inward so inscribed box stays strictly inside the true shape on grid!
                if c.get("fixed") and len(allowed_rots) == 1:
                    fx_mm = float(c["x_mm"])
                    fy_mm = float(c["y_mm"])
                    fx = _mm_to_units_round(fx_mm, scale)
                    fy = _mm_to_units_round(fy_mm, scale)
                    i_l = fx - _mm_to_units_ceil(fx_mm + ins[0], scale)
                    i_r = _mm_to_units_floor(fx_mm + ins[2], scale) - fx
                    i_b = fy - _mm_to_units_ceil(fy_mm + ins[1], scale)
                    i_t = _mm_to_units_floor(fy_mm + ins[3], scale) - fy
                    if i_l + i_r < 0:
                        mid_x_u = _mm_to_units_round(fx_mm + 0.5 * (ins[0] + ins[2]), scale)
                        i_l, i_r = fx - mid_x_u, mid_x_u - fx
                    if i_b + i_t < 0:
                        mid_y_u = _mm_to_units_round(fy_mm + 0.5 * (ins[1] + ins[3]), scale)
                        i_b, i_t = fy - mid_y_u, mid_y_u - fy
                else:
                    i_l = _mm_to_units_floor(-ins[0], scale)
                    i_r = _mm_to_units_floor(ins[2], scale)
                    i_b = _mm_to_units_floor(-ins[1], scale)
                    i_t = _mm_to_units_floor(ins[3], scale)
                    if i_l + i_r < 0:
                        mid_x = _mm_to_units_round(0.5 * (ins[0] + ins[2]), scale)
                        i_l, i_r = -mid_x, mid_x
                    if i_b + i_t < 0:
                        mid_y = _mm_to_units_round(0.5 * (ins[1] + ins[3]), scale)
                        i_b, i_t = -mid_y, mid_y
                inner_u.append((i_l, i_r, i_b, i_t))
            else:
                inner_u.append(outer_u[-1])
        else:
            inner_u.append(outer_u[-1])

        poff = _component_pad_asym_offsets_mm(c, r_deg)
        pad_bounds_mm.append(poff)
        if poff is not None:
            pad_bounds_u.append((
                _mm_to_units_ceil(-poff[0], scale),
                _mm_to_units_ceil(poff[2], scale),
                _mm_to_units_ceil(-poff[1], scale),
                _mm_to_units_ceil(poff[3], scale),
            ))
        else:
            pad_bounds_u.append(None)

    # Precompute rotated pad center offsets for every pad
    pads_by_num: dict[str, list[tuple[int, int]]] = {}
    for p in c.get("pads") or []:
        if not isinstance(p, dict):
            continue
        pnum = str(p.get("num", ""))
        lx = float(p.get("lx_mm", p.get("x_mm", 0.0)))
        ly = float(p.get("ly_mm", p.get("y_mm", 0.0)))
        if pnum and pnum not in pads_by_num:
            pads_by_num[pnum] = [
                tuple(_mm_to_units_round(v, scale) for v in _kicad_rot_pt(lx, ly, r_deg, mirror_y=mirror_y))
                for r_deg in allowed_rots
            ]

    return {
        "allowed_rots": allowed_rots,
        "outer_u": outer_u,
        "inner_u": inner_u,
        "outer_mm": outer_mm,
        "pad_bounds_u": pad_bounds_u,
        "pad_bounds_mm": pad_bounds_mm,
        "is_cegar_nonrect": is_cegar_nonrect,
        "fill_ratio": round(min_fill_ratio, 4),
        "pads_by_num": pads_by_num,
        "mirror_y": mirror_y,
    }


def _find_cegar_polygon_overlaps(
    spec: dict[str, Any],
    comps: list[dict[str, Any]],
    comp_geom: dict[str, dict[str, Any]],
    solved_xyr: dict[str, tuple[int, int, int]],
    intra_block_clr: dict[tuple[str, str], float],
    default_clr_mm: float,
    scale: float,
    ref_regions: dict[str, list[dict[str, Any]]],
    *,
    height_keepouts: list[dict[str, Any]] | None = None,
    mount_heights: dict[str, float | None] | None = None,
    ox_mm: float = 0.0,
    oy_mm: float = 0.0,
    bw_mm: float = 0.0,
    bh_mm: float = 0.0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Exact analytic-circle + Shapely polygon + unrounded-near + pad-containment CEGAR verifier.

    Returns `(pair_cuts, single_cuts)` where EVERY cut is 100% mathematically sound:
    - For pairs of convex shapes (e.g. circle vs rect), a discrete box cut is emitted ONLY when
      all 4 corners strictly violate clearance (convexity proves 100% of interior collides).
    - For non-convex shapes (e.g. U-shape, L-shape, multi-polygon), a box cut is emitted ONLY
      when a witness interior point's swept rectangle is strictly covered by the solid interior;
      otherwise ONLY the exact proven colliding relative displacement `(dx0_u, dy0_u)` is banned!
    - Fails closed (`_MissingShapelyError`) if Shapely is missing when exact geometry is needed.
    """
    pair_cuts: list[dict[str, Any]] = []
    single_cuts: list[dict[str, Any]] = []

    bx0, by0, bx1, by1 = ox_mm, oy_mm, ox_mm + bw_mm, oy_mm + bh_mm
    has_board_dims = bw_mm > 0.0 and bh_mm > 0.0
    board_poly: Any | None = None
    board_hole_circles: list[tuple[float, float, float]] = []
    is_nonrect_board = False
    if has_board_dims:
        board_poly, board_hole_circles, is_nonrect_board = _build_board_exact_outline(spec, ox_mm, oy_mm, bw_mm, bh_mm)

    has_any_nonrect = any(comp_geom[str(c["ref"])]["is_cegar_nonrect"] for c in comps)
    has_any_poly_region = any(
        isinstance(reg.get("polygon_mm"), list) and len(reg.get("polygon_mm", [])) >= 3
        for regs in ref_regions.values()
        for reg in regs
    )
    has_any_poly_ko = any(
        isinstance(ko.get("polygon_mm"), list) and len(ko.get("polygon_mm", [])) >= 3
        for ko in (spec.get("keepouts") or [])
    )
    pad_kos = [
        cko for cko in (spec.get("copper_keepouts") or [])
        if isinstance(cko, dict) and cko.get("pads_not_allowed")
    ]
    near_list = [nr for nr in (spec.get("near") or []) if isinstance(nr, dict)]
    has_any_pads = any(isinstance(c.get("pads"), list) and bool(c.get("pads")) for c in comps)

    need_shapely = has_any_nonrect or has_any_poly_region or has_any_poly_ko or bool(pad_kos) or is_nonrect_board
    sh = _import_shapely() if need_shapely else None

    comp_by_ref = {str(c["ref"]): c for c in comps}
    world_pos: dict[str, tuple[float, float, float]] = {}
    res_x_mm: dict[str, float] = {}
    res_y_mm: dict[str, float] = {}
    local_shapes: dict[str, _ExactShape] = {}
    world_shapes: dict[str, _ExactShape] = {}

    for c in comps:
        ref = str(c["ref"])
        xu, yu, r_idx = solved_xyr[ref]
        r_deg = comp_geom[ref]["allowed_rots"][r_idx]
        if c.get("fixed"):
            xm = float(c["x_mm"])
            ym = float(c["y_mm"])
            res_x_mm[ref] = xm - _units_to_mm(xu, scale)
            res_y_mm[ref] = ym - _units_to_mm(yu, scale)
        else:
            xm = _units_to_mm(xu, scale)
            ym = _units_to_mm(yu, scale)
            res_x_mm[ref] = 0.0
            res_y_mm[ref] = 0.0
        world_pos[ref] = (xm, ym, r_deg)
        if need_shapely:
            ls = _build_world_exact_shape(c, 0.0, 0.0, r_deg)
            local_shapes[ref] = ls
            world_shapes[ref] = _translate_exact_shape(ls, xm, ym)

    # 1. Exact pairwise non-overlap checks (pairs involving >= 1 non-rectangular CEGAR component)
    if has_any_nonrect and sh is not None:
        n = len(comps)
        Point = sh["Point"]
        shapely_box = sh["box"]
        for i in range(n):
            r1 = str(comps[i]["ref"])
            l1 = str(comps[i].get("layer", "F.Cu"))
            tht1 = bool(comps[i].get("through_hole", False))
            nr1 = comp_geom[r1]["is_cegar_nonrect"]
            for j in range(i + 1, n):
                r2 = str(comps[j]["ref"])
                nr2 = comp_geom[r2]["is_cegar_nonrect"]
                if not (nr1 or nr2):
                    continue
                l2 = str(comps[j].get("layer", "F.Cu"))
                tht2 = bool(comps[j].get("through_hole", False))
                if l1 != l2 and not (tht1 or tht2):
                    continue

                pair_key = (r1, r2) if r1 < r2 else (r2, r1)
                if pair_key in intra_block_clr:
                    clr_mm = intra_block_clr[pair_key]
                else:
                    clr_mm = max(
                        float(comps[i].get("clearance_mm", default_clr_mm)),
                        float(comps[j].get("clearance_mm", default_clr_mm)),
                    )

                s1_w, s2_w = world_shapes[r1], world_shapes[r2]
                is_ov, dist = _exact_shapes_violate(s1_w, s2_w, clr_mm)
                if not is_ov:
                    continue

                x1_u, y1_u, k1 = solved_xyr[r1]
                x2_u, y2_u, k2 = solved_xyr[r2]
                dx0_u, dy0_u = x2_u - x1_u, y2_u - y1_u
                dx0_mm = world_pos[r2][0] - world_pos[r1][0]
                dy0_mm = world_pos[r2][1] - world_pos[r1][1]
                # Exact fractional-grid residual for (r2 - r1): true world displacement for any integer
                # (dx_u, dy_u) = (x_vars[r2] - x_vars[r1], y_vars[r2] - y_vars[r1]) is (dx_u/scale + dres_x, dy_u/scale + dres_y).
                dres_x = res_x_mm[r2] - res_x_mm[r1]
                dres_y = res_y_mm[r2] - res_y_mm[r1]
                s1_loc, s2_loc = local_shapes[r1], local_shapes[r2]

                # Default to 100% sound exact relative displacement point cut
                lo_x_u = hi_x_u = dx0_u
                lo_y_u = hi_y_u = dy0_u

                both_convex = _is_exact_shape_convex(s1_loc) and _is_exact_shape_convex(s2_loc)

                def _overlaps_at(dx: float, dy: float) -> bool:
                    ov_flag, _ = _exact_shapes_violate(s1_loc, _translate_exact_shape(s2_loc, dx, dy), clr_mm)
                    return ov_flag

                if both_convex:
                    # Convex Minkowski collision set: a box is 100% colliding iff ALL 4 corners strictly collide!
                    b1, b2 = s1_w.bounds, s2_w.bounds
                    max_span = (b1[2] - b1[0]) + (b2[2] - b2[0]) + (b1[3] - b1[1]) + (b2[3] - b2[1]) + clr_mm + 1.0

                    def _ray_extent(sx: float, sy: float) -> float:
                        lo, hi = 0.0, max_span
                        for _ in range(14):
                            mid = 0.5 * (lo + hi)
                            if _overlaps_at(dx0_mm + sx * mid, dy0_mm + sy * mid):
                                lo = mid
                            else:
                                hi = mid
                        return lo

                    rx_p = _ray_extent(1.0, 0.0)
                    rx_n = _ray_extent(-1.0, 0.0)
                    ry_p = _ray_extent(0.0, 1.0)
                    ry_n = _ray_extent(0.0, -1.0)

                    cand_lx = min(dx0_u, _mm_to_units_ceil(dx0_mm - rx_n - dres_x, scale))
                    cand_hx = max(dx0_u, _mm_to_units_floor(dx0_mm + rx_p - dres_x, scale))
                    cand_ly = min(dy0_u, _mm_to_units_ceil(dy0_mm - ry_n - dres_y, scale))
                    cand_hy = max(dy0_u, _mm_to_units_floor(dy0_mm + ry_p - dres_y, scale))

                    for _ in range(16):
                        corners = [(cand_lx, cand_ly), (cand_hx, cand_ly), (cand_hx, cand_hy), (cand_lx, cand_hy)]
                        if all(_overlaps_at(cx / scale + dres_x, cy / scale + dres_y) for cx, cy in corners):
                            lo_x_u, hi_x_u, lo_y_u, hi_y_u = cand_lx, cand_hx, cand_ly, cand_hy
                            break
                        if cand_lx == dx0_u and cand_hx == dx0_u and cand_ly == dy0_u and cand_hy == dy0_u:
                            break
                        cand_lx = dx0_u - (dx0_u - cand_lx) // 2
                        cand_hx = dx0_u + (cand_hx - dx0_u) // 2
                        cand_ly = dy0_u - (dy0_u - cand_ly) // 2
                        cand_hy = dy0_u + (cand_hy - dy0_u) // 2
                else:
                    # Non-convex proven witness-sweep box cut for ANY clr_mm >= 0.0:
                    # Uses strictly-inscribed shape approximations & Euclidean round buffer (< clr_mm)
                    # so EVERY grid point in the emitted box is mathematically proven infeasible
                    # (NEVER over-prunes notches, concavities, or diagonal clearances!).
                    def _inscribed_poly(shp: _ExactShape):
                        parts = []
                        if shp.poly is not None and not shp.poly.is_empty:
                            parts.append(shp.poly)
                        for cx, cy, rad in shp.circles:
                            if rad > 1e-6:
                                parts.append(Point(cx, cy).buffer(rad * 0.998, quad_segs=24))
                        if not parts:
                            return None
                        g = sh["unary_union"](parts)
                        return None if (g.is_empty or float(g.area) <= 1e-12) else g

                    def _try_witness_sweep(g_tgt, g_prb, sign: int):
                        if g_tgt is None or g_prb is None:
                            return None
                        if clr_mm > 0.0:
                            r_safe = (clr_mm - 1e-4) if clr_mm > 2e-4 else (clr_mm * 0.5)
                            # Round join_style=1 stays strictly inside true Euclidean radius r_safe < clr_mm
                            g_tgt_in = g_tgt.buffer(r_safe, quad_segs=16, join_style=1)
                            g_prb_in = g_prb
                        else:
                            g_tgt_in = g_tgt.buffer(-1e-6)
                            g_prb_in = g_prb.buffer(-1e-6)
                        if g_tgt_in.is_empty or g_prb_in.is_empty:
                            return None
                        g_prb_sh = sh["translate"](g_prb_in, xoff=sign * dx0_mm, yoff=sign * dy0_mm)
                        inter = g_tgt_in.intersection(g_prb_sh)
                        if inter.is_empty or float(inter.area) <= 1e-12:
                            return None
                        w_pt = inter.representative_point()
                        wx_p = float(w_pt.x) - sign * dx0_mm
                        wy_p = float(w_pt.y) - sign * dy0_mm
                        if not g_prb_in.covers(Point(wx_p, wy_p)):
                            return None
                        bt = g_tgt_in.bounds
                        max_span = (bt[2] - bt[0]) + (bt[3] - bt[1]) + 1.0

                        def _ray_in_tgt(sx: float, sy: float) -> float:
                            lo, hi = 0.0, max_span
                            for _ in range(14):
                                mid = 0.5 * (lo + hi)
                                if g_tgt_in.covers(Point(float(w_pt.x) + sx * mid, float(w_pt.y) + sy * mid)):
                                    lo = mid
                                else:
                                    hi = mid
                            return lo

                        if sign > 0:
                            cand_lx = min(dx0_u, _mm_to_units_ceil(dx0_mm - _ray_in_tgt(-1.0, 0.0) - dres_x, scale))
                            cand_hx = max(dx0_u, _mm_to_units_floor(dx0_mm + _ray_in_tgt(1.0, 0.0) - dres_x, scale))
                            cand_ly = min(dy0_u, _mm_to_units_ceil(dy0_mm - _ray_in_tgt(0.0, -1.0) - dres_y, scale))
                            cand_hy = max(dy0_u, _mm_to_units_floor(dy0_mm + _ray_in_tgt(0.0, 1.0) - dres_y, scale))
                        else:
                            cand_lx = min(dx0_u, _mm_to_units_ceil(dx0_mm - _ray_in_tgt(1.0, 0.0) - dres_x, scale))
                            cand_hx = max(dx0_u, _mm_to_units_floor(dx0_mm + _ray_in_tgt(-1.0, 0.0) - dres_x, scale))
                            cand_ly = min(dy0_u, _mm_to_units_ceil(dy0_mm - _ray_in_tgt(0.0, 1.0) - dres_y, scale))
                            cand_hy = max(dy0_u, _mm_to_units_floor(dy0_mm + _ray_in_tgt(0.0, -1.0) - dres_y, scale))

                        # First try small trims (handles rounded buffer corners without halving a huge box!)
                        r_trim = max(1, _mm_to_units_ceil(clr_mm, scale)) if clr_mm > 0.0 else 1
                        trim_cands: list[tuple[int, int, int, int]] = [(cand_lx, cand_hx, cand_ly, cand_hy)]
                        for t in sorted({1, 2, r_trim, r_trim + 1}):
                            trim_cands.append((min(dx0_u, cand_lx + t), max(dx0_u, cand_hx - t), cand_ly, cand_hy))
                            trim_cands.append((cand_lx, cand_hx, min(dy0_u, cand_ly + t), max(dy0_u, cand_hy - t)))
                            trim_cands.append((min(dx0_u, cand_lx + t), max(dx0_u, cand_hx - t), min(dy0_u, cand_ly + t), max(dy0_u, cand_hy - t)))

                        def _box_valid(blx: int, bhx: int, bly: int, bhy: int) -> bool:
                            if blx == dx0_u and bhx == dx0_u and bly == dy0_u and bhy == dy0_u:
                                return False
                            if sign > 0:
                                r_sweep = shapely_box(
                                    wx_p + blx / scale + dres_x,
                                    wy_p + bly / scale + dres_y,
                                    wx_p + bhx / scale + dres_x,
                                    wy_p + bhy / scale + dres_y,
                                )
                            else:
                                r_sweep = shapely_box(
                                    wx_p - (bhx / scale + dres_x),
                                    wy_p - (bhy / scale + dres_y),
                                    wx_p - (blx / scale + dres_x),
                                    wy_p - (bly / scale + dres_y),
                                )
                            corners = [(blx, bly), (bhx, bly), (bhx, bhy), (blx, bhy)]
                            return bool(
                                g_tgt_in.covers(r_sweep)
                                and all(_overlaps_at(cx / scale + dres_x, cy / scale + dres_y) for cx, cy in corners)
                            )

                        best_trim = None
                        best_trim_area = 1
                        for tc in trim_cands:
                            ta = (tc[1] - tc[0] + 1) * (tc[3] - tc[2] + 1)
                            if ta > best_trim_area and _box_valid(*tc):
                                best_trim_area = ta
                                best_trim = tc
                        if best_trim is not None:
                            return best_trim

                        for _ in range(16):
                            cand_lx = dx0_u - (dx0_u - cand_lx) // 2
                            cand_hx = dx0_u + (cand_hx - dx0_u) // 2
                            cand_ly = dy0_u - (dy0_u - cand_ly) // 2
                            cand_hy = dy0_u + (cand_hy - dy0_u) // 2
                            if cand_lx == dx0_u and cand_hx == dx0_u and cand_ly == dy0_u and cand_hy == dy0_u:
                                break
                            if _box_valid(cand_lx, cand_hx, cand_ly, cand_hy):
                                return (cand_lx, cand_hx, cand_ly, cand_hy)
                        return None

                    g1_p = _inscribed_poly(s1_loc)
                    g2_p = _inscribed_poly(s2_loc)
                    best_box = None
                    best_area = 1
                    for box_cand in (_try_witness_sweep(g1_p, g2_p, +1), _try_witness_sweep(g2_p, g1_p, -1)):
                        if box_cand is not None:
                            b_area = (box_cand[1] - box_cand[0] + 1) * (box_cand[3] - box_cand[2] + 1)
                            if b_area > best_area:
                                best_area = b_area
                                best_box = box_cand
                    if best_box is not None:
                        lo_x_u, hi_x_u, lo_y_u, hi_y_u = best_box

                pair_cuts.append({
                    "r1": r1,
                    "k1": k1,
                    "r2": r2,
                    "k2": k2,
                    "lo_x_u": lo_x_u,
                    "hi_x_u": hi_x_u,
                    "lo_y_u": lo_y_u,
                    "hi_y_u": hi_y_u,
                    "clr_mm": clr_mm,
                    "dist_mm": round(dist, 6) if math.isfinite(dist) else 0.0,
                    "kind": "cegar_overlap",
                })

    # 2. Exact non-rectangular component vs keepouts & height_keepouts
    if (has_any_nonrect or has_any_poly_ko) and sh is not None:
        Point_s2 = sh["Point"]
        sbox_s2 = sh["box"]

        def _single_ko_sweep_box(ref_s: str, ko_shp_s: _ExactShape, xu_s: int, yu_s: int) -> tuple[int, int, int, int]:
            """Sound witness-sweep exclusion box for single-component keepout / height-keepout overlap."""
            lx_u = hx_u = xu_s
            ly_u = hy_u = yu_s
            if ko_shp_s.poly is None or ko_shp_s.poly.is_empty:
                return lx_u, hx_u, ly_u, hy_u
            ko_in = ko_shp_s.poly.buffer(-1e-6)
            if ko_in.is_empty:
                return lx_u, hx_u, ly_u, hy_u
            ls_c = local_shapes[ref_s]
            c_parts = []
            if ls_c.poly is not None and not ls_c.poly.is_empty:
                c_parts.append(ls_c.poly)
            for cx, cy, rad in ls_c.circles:
                if rad > 1e-6:
                    c_parts.append(Point_s2(cx, cy).buffer(rad * 0.998, quad_segs=24))
            if not c_parts:
                return lx_u, hx_u, ly_u, hy_u
            g_loc = sh["unary_union"](c_parts).buffer(-1e-6)
            if g_loc.is_empty:
                return lx_u, hx_u, ly_u, hy_u
            xm_s, ym_s, _ = world_pos[ref_s]
            g_w = sh["translate"](g_loc, xoff=xm_s, yoff=ym_s)
            inter = ko_in.intersection(g_w)
            if inter.is_empty or float(inter.area) <= 1e-12:
                return lx_u, hx_u, ly_u, hy_u
            w_pt = inter.representative_point()
            wx_l = float(w_pt.x) - xm_s
            wy_l = float(w_pt.y) - ym_s
            if not g_loc.covers(Point_s2(wx_l, wy_l)):
                return lx_u, hx_u, ly_u, hy_u
            bk = ko_in.bounds
            max_span = (bk[2] - bk[0]) + (bk[3] - bk[1]) + 1.0

            def _ray_ko(sx: float, sy: float) -> float:
                lo, hi = 0.0, max_span
                for _ in range(14):
                    mid = 0.5 * (lo + hi)
                    if ko_in.covers(Point_s2(float(w_pt.x) + sx * mid, float(w_pt.y) + sy * mid)):
                        lo = mid
                    else:
                        hi = mid
                return lo

            rx_s = res_x_mm[ref_s]
            ry_s = res_y_mm[ref_s]
            clx = min(xu_s, _mm_to_units_ceil(xm_s - _ray_ko(-1.0, 0.0) - rx_s, scale))
            chx = max(xu_s, _mm_to_units_floor(xm_s + _ray_ko(1.0, 0.0) - rx_s, scale))
            cly = min(yu_s, _mm_to_units_ceil(ym_s - _ray_ko(0.0, -1.0) - ry_s, scale))
            chy = max(yu_s, _mm_to_units_floor(ym_s + _ray_ko(0.0, 1.0) - ry_s, scale))
            for _ in range(16):
                if clx == xu_s and chx == xu_s and cly == yu_s and chy == yu_s:
                    break
                r_sw = sbox_s2(
                    wx_l + clx / scale + rx_s,
                    wy_l + cly / scale + ry_s,
                    wx_l + chx / scale + rx_s,
                    wy_l + chy / scale + ry_s,
                )
                if ko_in.covers(r_sw):
                    return clx, chx, cly, chy
                clx = xu_s - (xu_s - clx) // 2
                chx = xu_s + (chx - xu_s) // 2
                cly = yu_s - (yu_s - cly) // 2
                chy = yu_s + (chy - yu_s) // 2
            return lx_u, hx_u, ly_u, hy_u

        for ko in spec.get("keepouts", []) or []:
            kid = str(ko["id"])
            ko_layers = _normalize_layer_list(ko.get("layers"), ["F.Cu", "B.Cu"])
            ko_all = bool(ko.get("all_layers", False))
            ko_is_poly = isinstance(ko.get("polygon_mm"), list) and len(ko["polygon_mm"]) >= 3
            ko_shp = _build_keepout_exact_shape(ko)
            for c in comps:
                ref = str(c["ref"])
                if not (comp_geom[ref]["is_cegar_nonrect"] or ko_is_poly):
                    continue
                layer = str(c.get("layer", "F.Cu"))
                is_tht_c = bool(c.get("through_hole", False))
                if not (ko_all or is_tht_c or _layer_matches_keepout(layer, ko_layers)):
                    continue
                viol, _ = _exact_shapes_violate(world_shapes[ref], ko_shp, 0.0)
                if viol:
                    xu, yu, k_rot = solved_xyr[ref]
                    lx_u, hx_u, ly_u, hy_u = _single_ko_sweep_box(ref, ko_shp, xu, yu)
                    single_cuts.append({
                        "ref": ref,
                        "k_rot": k_rot,
                        "lo_x_u": lx_u,
                        "hi_x_u": hx_u,
                        "lo_y_u": ly_u,
                        "hi_y_u": hy_u,
                        "x_u": xu,
                        "y_u": yu,
                        "region_id": f"keepout:{kid}",
                        "kind": "cegar_keepout",
                    })
        if height_keepouts and mount_heights is not None:
            for ko in height_keepouts:
                kid = str(ko["id"])
                hk_shp = _build_keepout_exact_shape(ko)
                for c in comps:
                    ref = str(c["ref"])
                    if not comp_geom[ref]["is_cegar_nonrect"]:
                        continue
                    mh = mount_heights.get(ref)
                    if c.get("layer", "F.Cu") not in ko["layers"] or mh is None or mh <= ko["max_height_mm"]:
                        continue
                    if float(ko["max_height_mm"]) <= 0.0 + 1e-9 and _is_mechanical_mounting_hole(c, mh):
                        continue
                    viol, _ = _exact_shapes_violate(world_shapes[ref], hk_shp, 0.0)
                    if viol:
                        xu, yu, k_rot = solved_xyr[ref]
                        lx_u, hx_u, ly_u, hy_u = _single_ko_sweep_box(ref, hk_shp, xu, yu)
                        single_cuts.append({
                            "ref": ref,
                            "k_rot": k_rot,
                            "lo_x_u": lx_u,
                            "hi_x_u": hx_u,
                            "lo_y_u": ly_u,
                            "hi_y_u": hy_u,
                            "x_u": xu,
                            "y_u": yu,
                            "region_id": f"height_keepout:{kid}",
                            "kind": "cegar_height_keepout",
                        })

    # 3. Exact `copper_keepouts` with `pads_not_allowed` (ONLY layer-matching pads/drills!)
    if pad_kos and sh is not None:
        for cko in pad_kos:
            kid = str(cko.get("id", "copper_ko"))
            cko_layers = _normalize_layer_list(cko.get("layers"), ["F.Cu", "B.Cu"])
            cko_shp = _build_keepout_exact_shape(cko)
            for c in comps:
                pads = c.get("pads")
                if not isinstance(pads, list) or not pads:
                    continue
                ref = str(c["ref"])
                xm, ym, r_deg = world_pos[ref]
                comp_layer = str(c.get("layer", "F.Cu"))
                mirror_y = _comp_side_flipped(c)
                hit = False
                for p in pads:
                    if not isinstance(p, dict) or not _pad_matches_copper_layers(p, comp_layer, cko_layers):
                        continue
                    for pshp in _pad_and_drill_world_shapes(p, xm, ym, r_deg, mirror_y=mirror_y, need_shapely=True):
                        viol, _ = _exact_shapes_violate(pshp, cko_shp, 0.0)
                        if viol:
                            hit = True
                            break
                    if hit:
                        break
                if hit:
                    xu, yu, k_rot = solved_xyr[ref]
                    single_cuts.append({
                        "ref": ref,
                        "k_rot": k_rot,
                        "lo_x_u": xu,
                        "hi_x_u": xu,
                        "lo_y_u": yu,
                        "hi_y_u": yu,
                        "x_u": xu,
                        "y_u": yu,
                        "region_id": f"pad_keepout:{kid}",
                        "kind": "cegar_pad_keepout",
                    })

    # 4. Exact pad/drill & concave board Edge.Cuts containment (NEVER waive pads/drills!)
    board_cfg = spec.get("board") or {}
    raw_cec = board_cfg.get("copper_edge_clearance_mm")
    if raw_cec is None:
        raw_cec = board_cfg.get("edge_clearance_mm")
    if raw_cec is None and isinstance(spec.get("routing_budget"), dict):
        raw_cec = spec["routing_budget"].get("edge_clearance_mm")
    copper_edge_clr_mm = max(0.0, float(raw_cec)) if raw_cec is not None else 0.0
    if has_board_dims and (has_any_pads or is_nonrect_board):
        for c in comps:
            ref = str(c["ref"])
            xm, ym, r_deg = world_pos[ref]
            xu, yu, k_rot = solved_xyr[ref]
            pad_ec_mm = _comp_smd_pad_edge_clearance_mm(c, copper_edge_clr_mm)
            pads_ok, _ = _component_pads_contained_in_board(
                c,
                xm,
                ym,
                r_deg,
                board_poly,
                board_hole_circles,
                bx0,
                by0,
                bx1,
                by1,
                is_nonrect_board,
                edge_clearance_mm=pad_ec_mm,
            )
            if not pads_ok:
                single_cuts.append({
                    "ref": ref,
                    "k_rot": k_rot,
                    "lo_x_u": xu,
                    "hi_x_u": xu,
                    "lo_y_u": yu,
                    "hi_y_u": yu,
                    "x_u": xu,
                    "y_u": yu,
                    "region_id": "board_pad_bounds",
                    "kind": "cegar_pad_bounds",
                })
                continue
            if is_nonrect_board and not c.get("allowed_edge_overhang") and ref in world_shapes:
                if not _exact_shape_contained_in_board(
                    world_shapes[ref], board_poly, board_hole_circles, bx0, by0, bx1, by1, True
                ):
                    single_cuts.append({
                        "ref": ref,
                        "k_rot": k_rot,
                        "lo_x_u": xu,
                        "hi_x_u": xu,
                        "lo_y_u": yu,
                        "hi_y_u": yu,
                        "x_u": xu,
                        "y_u": yu,
                        "region_id": "board_outline",
                        "kind": "cegar_board_outline",
                    })

    # 5. Polygonal region exact containment check (with sound witness-outside box pruning!)
    if has_any_poly_region and sh is not None:
        Polygon = sh["Polygon"]
        Point = sh["Point"]
        shapely_box = sh["box"]
        for c in comps:
            ref = str(c["ref"])
            xu, yu, k_rot = solved_xyr[ref]
            xm, ym, _ = world_pos[ref]
            for reg in ref_regions.get(ref, []):
                ppts = reg.get("polygon_mm")
                if not isinstance(ppts, list) or len(ppts) < 3:
                    continue
                rpoly = Polygon([(float(p[0]), float(p[1])) for p in ppts])
                if not rpoly.is_valid:
                    rpoly = rpoly.buffer(0)
                if _exact_shape_contained_in_polygon(world_shapes[ref], rpoly, tol=1e-6):
                    continue
                lo_x_u = hi_x_u = xu
                lo_y_u = hi_y_u = yu
                # Find an exact witness point of world_shapes[ref] strictly outside rpoly for a sound box cut
                w_out: tuple[float, float] | None = None
                wshp = world_shapes[ref]
                if wshp.poly is not None:
                    diff = wshp.poly.difference(rpoly)
                    if not diff.is_empty:
                        rp = diff.representative_point()
                        if not rpoly.covers(rp):
                            w_out = (float(rp.x) - xm, float(rp.y) - ym)
                if w_out is None and wshp.circles:
                    for cx, cy, r in wshp.circles:
                        if not rpoly.covers(Point(cx, cy)):
                            w_out = (cx - xm, cy - ym)
                            break
                if w_out is not None:
                    wlx, wly = w_out
                    rb = rpoly.bounds
                    r_buf = rpoly.buffer(1e-6)
                    max_sp = max(rb[2] - rb[0], rb[3] - rb[1], 1.0)

                    def _ray_outside(sx: float, sy: float) -> float:
                        lo, hi = 0.0, max_sp
                        for _ in range(14):
                            mid = 0.5 * (lo + hi)
                            if not r_buf.covers(Point(xm + wlx + sx * mid, ym + wly + sy * mid)):
                                lo = mid
                            else:
                                hi = mid
                        return lo

                    rx_r = res_x_mm[ref]
                    ry_r = res_y_mm[ref]
                    cand_lx = min(xu, _mm_to_units_ceil(xm - _ray_outside(-1.0, 0.0) - rx_r, scale))
                    cand_hx = max(xu, _mm_to_units_floor(xm + _ray_outside(1.0, 0.0) - rx_r, scale))
                    cand_ly = min(yu, _mm_to_units_ceil(ym - _ray_outside(0.0, -1.0) - ry_r, scale))
                    cand_hy = max(yu, _mm_to_units_floor(ym + _ray_outside(0.0, 1.0) - ry_r, scale))
                    for _ in range(16):
                        if cand_lx == xu and cand_hx == xu and cand_ly == yu and cand_hy == yu:
                            break
                        r_sweep = shapely_box(
                            wlx + cand_lx / scale + rx_r,
                            wly + cand_ly / scale + ry_r,
                            wlx + cand_hx / scale + rx_r,
                            wly + cand_hy / scale + ry_r,
                        )
                        if not r_buf.intersects(r_sweep):
                            lo_x_u, hi_x_u, lo_y_u, hi_y_u = cand_lx, cand_hx, cand_ly, cand_hy
                            break
                        cand_lx = xu - (xu - cand_lx) // 2
                        cand_hx = xu + (cand_hx - xu) // 2
                        cand_ly = yu - (yu - cand_ly) // 2
                        cand_hy = yu + (cand_hy - yu) // 2

                single_cuts.append({
                    "ref": ref,
                    "k_rot": k_rot,
                    "lo_x_u": lo_x_u,
                    "hi_x_u": hi_x_u,
                    "lo_y_u": lo_y_u,
                    "hi_y_u": hi_y_u,
                    "x_u": xu,
                    "y_u": yu,
                    "region_id": str(reg.get("id", "region")),
                    "kind": "cegar_region",
                })

    # 6. Exact unrounded floating-point `near[]` pin-to-pin L1 distance verification!
    for nidx, nr in enumerate(near_list):
        r1 = str(nr.get("ref") or (nr.get("refs")[0] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
        r2 = str(nr.get("target") or (nr.get("refs")[1] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
        if r1 not in world_pos or r2 not in world_pos:
            continue
        max_d_mm = float(nr.get("max_l1_mm", nr.get("max_dist_mm", 5.0)))
        p1_num = str(nr["pin"]) if nr.get("pin") is not None else None
        p2_num = str(nr["target_pin"]) if nr.get("target_pin") is not None else None
        x1m, y1m, rot1 = world_pos[r1]
        x2m, y2m, rot2 = world_pos[r2]
        px1, py1 = _exact_pin_world_xy(comp_by_ref[r1], x1m, y1m, rot1, p1_num)
        px2, py2 = _exact_pin_world_xy(comp_by_ref[r2], x2m, y2m, rot2, p2_num)
        l1_exact = abs(px1 - px2) + abs(py1 - py2)
        if l1_exact > max_d_mm + 1e-9:
            x1_u, y1_u, k1 = solved_xyr[r1]
            x2_u, y2_u, k2 = solved_xyr[r2]
            dx0_u, dy0_u = x2_u - x1_u, y2_u - y1_u
            pair_cuts.append({
                "r1": r1,
                "k1": k1,
                "r2": r2,
                "k2": k2,
                "lo_x_u": dx0_u,
                "hi_x_u": dx0_u,
                "lo_y_u": dy0_u,
                "hi_y_u": dy0_u,
                "clr_mm": max_d_mm,
                "dist_mm": round(l1_exact, 6),
                "kind": f"near_exact:{nidx}",
            })

    return pair_cuts, single_cuts


def _compute_unsat_relaxation_suggestions(
    spec: dict[str, Any],
    comps: list[dict[str, Any]],
    comp_geom: dict[str, dict[str, Any]],
    ref_regions: dict[str, list[dict[str, Any]]],
    core: list[dict[str, str]],
    *,
    ox_mm: float,
    oy_mm: float,
    bw_mm: float,
    bh_mm: float,
    edge_ko_mm: float,
    default_clr_mm: float,
    scale: float,
    max_disp_global_mm: float | None,
    cp_model: Any,
) -> list[str]:
    """Fast soft-relaxed CP-SAT + occupancy diagnostic emitting actionable quantitative relaxation suggestions."""
    suggestions: list[str] = []

    # 1. Region courtyard capacity check
    reg_used: dict[str, float] = defaultdict(float)
    reg_meta: dict[str, dict[str, Any]] = {}
    for c in comps:
        ref = str(c["ref"])
        cw = float(c.get("courtyard_width_mm", c["width_mm"]))
        ch = float(c.get("courtyard_height_mm", _footprint_depth(c)))
        for reg in ref_regions.get(ref, []):
            rid = str(reg.get("id", "region"))
            reg_used[rid] += cw * ch
            reg_meta[rid] = reg
    for rid, used_area in reg_used.items():
        rx0, ry0, rx1, ry1 = _region_bbox(reg_meta[rid])
        reg_area = max(1e-6, (rx1 - rx0) * (ry1 - ry0))
        occ = used_area / reg_area
        if occ > 0.85:
            suggestions.append(
                f"Region {rid} courtyard occupancy {occ * 100:.0f}% exceeds capacity "
                f"({used_area:.1f} mm^2 / {reg_area:.1f} mm^2); expand region '{rid}' or move components out."
            )

    # 2. Fast soft-relaxed CP-SAT diagnostic (relaxes windows, max_displacement, regions, groups, near)
    if cp_model is not None and len(comps) <= 80:
        try:
            rm = cp_model.CpModel()
            ox = _mm_to_units_round(ox_mm, scale)
            oy = _mm_to_units_round(oy_mm, scale)
            bw = _mm_to_units_floor(bw_mm, scale)
            bh = _mm_to_units_floor(bh_mm, scale)
            edge_ko = _mm_to_units_ceil(edge_ko_mm, scale)
            margin = max(bw, bh, _mm_to_units_ceil(50.0, scale))
            min_x, max_x = ox - margin, ox + bw + margin
            min_y, max_y = oy - margin, oy + bh + margin
            max_slack = max(bw, bh, _mm_to_units_ceil(50.0, scale))

            rx: dict[str, Any] = {}
            ry: dict[str, Any] = {}
            slacks: list[tuple[str, Any]] = []

            f_ix: list[Any] = []
            f_iy: list[Any] = []
            b_ix: list[Any] = []
            b_iy: list[Any] = []

            for c in comps:
                ref = str(c["ref"])
                g = comp_geom[ref]
                o_l, o_r, o_b, o_t = g["outer_u"][0]
                i_l, i_r, i_b, i_t = g["inner_u"][0]
                rx[ref] = rm.NewIntVar(min_x, max_x, f"rx_{ref}")
                ry[ref] = rm.NewIntVar(min_y, max_y, f"ry_{ref}")

                if c.get("fixed"):
                    rm.Add(rx[ref] == _mm_to_units_round(float(c["x_mm"]), scale))
                    rm.Add(ry[ref] == _mm_to_units_round(float(c["y_mm"]), scale))
                else:
                    lo_x, lo_y, hi_x, hi_y, _ = _effective_board_bounds_for_comp(c, ox_mm, oy_mm, ox_mm + bw_mm, oy_mm + bh_mm, edge_ko_mm)
                    rm.Add(rx[ref] - o_l >= _mm_to_units_round(lo_x, scale))
                    rm.Add(rx[ref] + o_r <= _mm_to_units_round(hi_x, scale))
                    rm.Add(ry[ref] - o_b >= _mm_to_units_round(lo_y, scale))
                    rm.Add(ry[ref] + o_t <= _mm_to_units_round(hi_y, scale))

                    # Soft window slack
                    if c.get("window_mm") is not None and (c.get("target_x_mm") is not None or c.get("x_mm") is not None):
                        tx_u = _mm_to_units_round(float(c.get("target_x_mm", c.get("x_mm"))), scale)
                        ty_u = _mm_to_units_round(float(c.get("target_y_mm", c.get("y_mm"))), scale)
                        win_u = _mm_to_units_floor(float(c["window_mm"]), scale)
                        s_w = rm.NewIntVar(0, max_slack, f"sw_{ref}")
                        rm.Add(rx[ref] - tx_u <= win_u + s_w)
                        rm.Add(tx_u - rx[ref] <= win_u + s_w)
                        rm.Add(ry[ref] - ty_u <= win_u + s_w)
                        rm.Add(ty_u - ry[ref] <= win_u + s_w)
                        slacks.append((f"Expand window on {ref} by >= {{mm:.2f}} mm", s_w))

                    # Soft max_displacement slack
                    cap_mm = c.get("max_displacement_mm", max_disp_global_mm)
                    if cap_mm is not None and c.get("x_mm") is not None and c.get("y_mm") is not None:
                        x0_u = _mm_to_units_round(float(c["x_mm"]), scale)
                        y0_u = _mm_to_units_round(float(c["y_mm"]), scale)
                        cap_u = _mm_to_units_floor(float(cap_mm), scale)
                        dx_v = rm.NewIntVar(0, max_x - min_x, f"sdx_{ref}")
                        dy_v = rm.NewIntVar(0, max_y - min_y, f"sdy_{ref}")
                        rm.AddAbsEquality(dx_v, rx[ref] - x0_u)
                        rm.AddAbsEquality(dy_v, ry[ref] - y0_u)
                        s_d = rm.NewIntVar(0, max_slack, f"sd_{ref}")
                        rm.Add(dx_v + dy_v <= cap_u + s_d)
                        slacks.append((f"Increase max_displacement_mm on {ref} by >= {{mm:.2f}} mm", s_d))

                    # Soft region slack
                    for reg in ref_regions.get(ref, []):
                        rid = str(reg.get("id", "region"))
                        x0r, y0r, x1r, y1r = _region_bbox(reg)
                        s_r = rm.NewIntVar(0, max_slack, f"sr_{ref}_{rid}")
                        rm.Add(rx[ref] - o_l >= _mm_to_units_round(x0r, scale) - s_r)
                        rm.Add(rx[ref] + o_r <= _mm_to_units_round(x1r, scale) + s_r)
                        rm.Add(ry[ref] - o_b >= _mm_to_units_round(y0r, scale) - s_r)
                        rm.Add(ry[ref] + o_t <= _mm_to_units_round(y1r, scale) + s_r)
                        slacks.append((f"Expand region '{rid}' boundary for {ref} by >= {{mm:.2f}} mm", s_r))

                lay = str(c.get("layer", "F.Cu"))
                is_tht = bool(c.get("through_hole", False))
                iv_x = rm.new_fixed_size_interval_var(rx[ref] - i_l, max(1, i_l + i_r), f"rix_{ref}")
                iv_y = rm.new_fixed_size_interval_var(ry[ref] - i_b, max(1, i_b + i_t), f"riy_{ref}")
                if lay == "F.Cu" or is_tht:
                    f_ix.append(iv_x)
                    f_iy.append(iv_y)
                if lay == "B.Cu" or is_tht:
                    b_ix.append(iv_x)
                    b_iy.append(iv_y)

            if len(f_ix) >= 2:
                rm.AddNoOverlap2D(f_ix, f_iy)
            if len(b_ix) >= 2:
                rm.AddNoOverlap2D(b_ix, b_iy)

            # Soft group & near slacks
            for grp in spec.get("groups", []) or []:
                gid = str(grp["id"])
                mems = [str(m) for m in grp.get("members", [])]
                md_u = _mm_to_units_floor(float(grp.get("max_l1_dist_mm", grp.get("max_center_dist_mm", 10.0))), scale)
                for i in range(len(mems)):
                    for j in range(i + 1, len(mems)):
                        r1, r2 = mems[i], mems[j]
                        if r1 in rx and r2 in rx:
                            dx_v = rm.NewIntVar(0, max_x - min_x, f"sgx_{gid}_{r1}_{r2}")
                            dy_v = rm.NewIntVar(0, max_y - min_y, f"sgy_{gid}_{r1}_{r2}")
                            rm.AddAbsEquality(dx_v, rx[r1] - rx[r2])
                            rm.AddAbsEquality(dy_v, ry[r1] - ry[r2])
                            s_g = rm.NewIntVar(0, max_slack, f"sg_{gid}_{r1}_{r2}")
                            rm.Add(dx_v + dy_v <= md_u + s_g)
                            slacks.append((f"Relax group '{gid}' distance({r1}, {r2}) by >= {{mm:.2f}} mm", s_g))

            for nr in spec.get("near", []) or []:
                if not isinstance(nr, dict):
                    continue
                r1 = str(nr.get("ref") or (nr.get("refs")[0] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
                r2 = str(nr.get("target") or (nr.get("refs")[1] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
                if r1 in rx and r2 in rx:
                    md_u = _mm_to_units_floor(float(nr.get("max_l1_mm", nr.get("max_dist_mm", 5.0))), scale)
                    dx_v = rm.NewIntVar(0, max_x - min_x, f"snx_{r1}_{r2}")
                    dy_v = rm.NewIntVar(0, max_y - min_y, f"sny_{r1}_{r2}")
                    rm.AddAbsEquality(dx_v, rx[r1] - rx[r2])
                    rm.AddAbsEquality(dy_v, ry[r1] - ry[r2])
                    s_n = rm.NewIntVar(0, max_slack, f"sn_{r1}_{r2}")
                    rm.Add(dx_v + dy_v <= md_u + s_n)
                    slacks.append((f"Relax near distance({r1}, {r2}) by >= {{mm:.2f}} mm", s_n))

            if slacks:
                rm.Minimize(sum(sv for _, sv in slacks))
                rs = cp_model.CpSolver()
                rs.parameters.num_search_workers = 1
                rs.parameters.random_seed = 42
                rs.parameters.max_deterministic_time = 0.8
                if rs.Solve(rm) in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                    for tmpl, sv in slacks:
                        val_u = rs.Value(sv)
                        if val_u > 0:
                            suggestions.append(tmpl.format(mm=val_u / scale))
        except Exception:
            pass

    # 3. Concrete fallback hints derived from sufficient_conflict_core
    if not suggestions and core:
        core_ids = [c.get("id", "") for c in core]
        fixed_refs = [cid.split(":", 1)[1] for cid in core_ids if cid.startswith("fixed:")]
        ov_pairs = [cid.split(":", 1)[1] for cid in core_ids if cid.startswith("overlap:") or cid.startswith("cegar_overlap:")]
        hk_hits = [cid for cid in core_ids if cid.startswith("height_keepout:")]
        if ov_pairs and fixed_refs:
            suggestions.append(f"Unfix or reposition conflicting fixed component(s) {', '.join(sorted(set(fixed_refs))[:4])} to resolve overlap ({', '.join(ov_pairs[:3])}).")
        elif hk_hits:
            suggestions.append(f"Relocate tall component(s) outside enclosure height keepout(s) ({', '.join(hk_hits[:3])}) or select a lower-profile package.")
        elif core_ids:
            suggestions.append(f"Relax one or more constraints in sufficient_conflict_core: {', '.join(core_ids[:6])}.")

    # Deduplicate preserving order
    dedup: list[str] = []
    for s in suggestions:
        if s not in dedup:
            dedup.append(s)
    return dedup[:10]


def _blocking_scope_for_result(rc: int, core: list[dict[str, str]] | None = None) -> str:
    if rc == EXIT_SAT:
        return "none"
    if rc == EXIT_UNSAT and core:
        refs = set()
        for entry in core:
            cid = str(entry.get("id", ""))
            parts = cid.split(":")
            if len(parts) >= 2 and parts[0] in ("fixed", "bounds", "window", "max_disp", "edge", "region", "keepout", "height_keepout", "pad_keepout", "pad_bounds"):
                refs.add(parts[1])
            elif len(parts) >= 3 and parts[0] in ("overlap", "cegar_overlap", "near"):
                refs.add(parts[1])
                refs.add(parts[2])
        if 0 < len(refs) <= 4:
            return "block"
    return "board"


def solve_feasibility(
    spec: dict[str, Any],
    grid_mm: float | None = None,
    timeout_s: float = 15.0,
    *,
    min_grid_mm: float | None = None,
    auto_refine_grid: bool | None = None,
    height_keepouts: list[dict[str, Any]] | None = None,
    height_keepouts_meta: dict[str, Any] | None = None,
    mode: str | None = None,
    max_displacement_mm: float | None = None,
    allow_rotate: bool = False,
    pcb_sha256: str | None = None,
    inferred_notices: list[dict[str, Any]] | None = None,
) -> tuple[int, dict[str, Any]]:
    try:
        initial = _finite_float(0.1 if grid_mm is None else grid_mm, name="grid_mm", lo=0, strict_lo=True)
        minimum = _finite_float(0.02 if min_grid_mm is None else min_grid_mm, name="min_grid_mm", lo=0, strict_lo=True)
        if min_grid_mm is not None and minimum > initial:
            raise ValueError("min_grid_mm exceeds the initial grid.")
        if max_displacement_mm is not None:
            _finite_float(max_displacement_mm, name="max_displacement_mm", lo=0.0)
    except ValueError as exc:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "blocking_scope": "board", "error": str(exc)}
    if mode is not None and mode not in ("verify", "legalize", "synthesize", "refine"):
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "blocking_scope": "board", "error": f"Unknown --mode '{mode}'."}
    if auto_refine_grid is None:
        auto_refine_grid = grid_mm is None or min_grid_mm is not None
    grids = [initial]
    if auto_refine_grid:
        grids.extend(sorted({g for g in (0.05, 0.02, minimum) if minimum <= g < initial}, reverse=True))
    hk_list = height_keepouts or []
    attempts = []
    for grid in grids:
        rc, result = _solve_on_grid(
            spec,
            grid,
            timeout_s,
            hk_list,
            height_keepouts_meta=height_keepouts_meta,
            mode=mode,
            max_displacement_mm=max_displacement_mm,
            allow_rotate=allow_rotate,
            pcb_sha256=pcb_sha256,
            inferred_notices=inferred_notices,
        )
        attempts.append({"grid_mm": grid, "status": result["status"]})
        if result["status"] != "UNSAT" or result.get("solver") == "exact_fixed_precheck":
            break
    result["grid_mm_used"] = 0.0 if result.get("solver") == "exact_fixed_precheck" else grid
    result["grid_refinement_attempts"] = attempts
    result["exit_code"] = rc
    if "pcb_sha256" not in result:
        result["pcb_sha256"] = pcb_sha256
    if "blocking_scope" not in result:
        result["blocking_scope"] = _blocking_scope_for_result(rc, result.get("sufficient_conflict_core"))
    return rc, result


def _build_and_solve_cpsat_stage(
    cp_model: Any,
    spec: dict[str, Any],
    comps: list[dict[str, Any]],
    comp_geom: dict[str, dict[str, Any]],
    ref_regions: dict[str, list[dict[str, Any]]],
    placement_nets: list[dict[str, Any]],
    height_keepouts: list[dict[str, Any]],
    mount_heights: dict[str, float | None],
    intra_block_clr: dict[tuple[str, str], float],
    target_xy: dict[str, tuple[float, float]],
    initial_rot: dict[str, float],
    locked_override: dict[str, tuple[int, int, int]] | None,
    *,
    ox_mm: float,
    oy_mm: float,
    bw_mm: float,
    bh_mm: float,
    edge_ko_mm: float,
    default_clr_mm: float,
    scale: float,
    mode: str | None,
    max_disp_global_mm: float | None,
    budget_s: float,
    cegar_pair_cuts: list[dict[str, Any]],
    cegar_region_cuts: list[dict[str, Any]],
    warm_start: dict[str, tuple[int, int, int]] | None = None,
    use_no_overlap_2d: bool = True,
    use_assumptions: bool = False,
    use_outer_boxes: bool = False,
    optimize: bool = True,
    skip_phase_a: bool = False,
) -> tuple[str, dict[str, tuple[int, int, int]] | None, list[dict[str, str]], float]:
    """Build and deterministically solve one CP-SAT instance (presolve-friendly Phase A + multi-objective Phase B).

    - Runs WITHOUT `AddAssumption` literals by default (`use_assumptions=False`) so CP-SAT presolve
      operates at full strength on 76-150+ part boards; assumptions are only instantiated lazily on UNSAT!
    - Uses pure `max_deterministic_time` budgets (not wall-clock seconds!) for 100% reproducible results.
    - Tightens variable domains to board bbox + overhang/extent margin (not ±200 mm!).
    """
    ox = _mm_to_units_round(ox_mm, scale)
    oy = _mm_to_units_round(oy_mm, scale)
    bw = _mm_to_units_floor(bw_mm, scale)
    bh = _mm_to_units_floor(bh_mm, scale)
    edge_ko = _mm_to_units_ceil(edge_ko_mm, scale)
    bx0, by0, bx1, by1 = ox_mm, oy_mm, ox_mm + bw_mm, oy_mm + bh_mm

    # Tight variable domain bounds: board bbox + overhang + max component extent + small slack
    max_ovh_mm = 0.0
    max_ext_mm = 2.0
    extra_xs: list[int] = [ox, ox + bw]
    extra_ys: list[int] = [oy, oy + bh]
    for c in comps:
        ref = str(c["ref"])
        ovh = c.get("allowed_edge_overhang")
        if isinstance(ovh, dict):
            max_ovh_mm = max(max_ovh_mm, float(ovh.get("max_overhang_mm", 0.0) or 0.0))
        g = comp_geom[ref]
        for dx0, dy0, dx1, dy1 in g["outer_mm"]:
            max_ext_mm = max(max_ext_mm, abs(dx0), abs(dx1), abs(dy0), abs(dy1))
        if c.get("x_mm") is not None:
            extra_xs.append(_mm_to_units_round(float(c["x_mm"]), scale))
        if c.get("y_mm") is not None:
            extra_ys.append(_mm_to_units_round(float(c["y_mm"]), scale))
        if c.get("target_x_mm") is not None:
            extra_xs.append(_mm_to_units_round(float(c["target_x_mm"]), scale))
        if c.get("target_y_mm") is not None:
            extra_ys.append(_mm_to_units_round(float(c["target_y_mm"]), scale))
    pad_margin_u = _mm_to_units_ceil(max_ovh_mm + max_ext_mm + 5.0, scale)
    min_x = min(min(extra_xs), ox) - pad_margin_u
    max_x = max(max(extra_xs), ox + bw) + pad_margin_u
    min_y = min(min(extra_ys), oy) - pad_margin_u
    max_y = max(max(extra_ys), oy + bh) + pad_margin_u

    model = cp_model.CpModel()
    assumption_meta: dict[int, dict[str, str]] = {}
    assumption_lits: list[Any] = []

    def new_assumption(cid: str, reason: str):
        if not use_assumptions:
            return None
        lit = model.NewBoolVar(f"a__{cid}")
        model.AddAssumption(lit)
        assumption_lits.append(lit)
        assumption_meta[lit.Index()] = {"id": cid, "reason": reason}
        return lit

    def enforce(ct: Any, a_lit: Any) -> None:
        if a_lit is not None:
            ct.OnlyEnforceIf(a_lit)

    x_vars: dict[str, Any] = {}
    y_vars: dict[str, Any] = {}
    rot_b: dict[str, list[Any]] = {}
    o_left: dict[str, Any] = {}
    o_right: dict[str, Any] = {}
    o_bot: dict[str, Any] = {}
    o_top: dict[str, Any] = {}
    i_left: dict[str, Any] = {}
    i_right: dict[str, Any] = {}
    i_bot: dict[str, Any] = {}
    i_top: dict[str, Any] = {}

    f_iv_x: list[Any] = []
    f_iv_y: list[Any] = []
    b_iv_x: list[Any] = []
    b_iv_y: list[Any] = []

    def _lin_off(vals: list[int], bvars: list[Any]):
        if len(vals) == 1 or len(set(vals)) == 1:
            return vals[0]
        return sum(v * b for v, b in zip(vals, bvars))

    for c in comps:
        ref = str(c["ref"])
        g = comp_geom[ref]
        k_cnt = len(g["allowed_rots"])

        # Tighten variable domain directly when assumption-free
        v_lo_x, v_hi_x, v_lo_y, v_hi_y = min_x, max_x, min_y, max_y
        if not use_assumptions:
            lo_x_mm, lo_y_mm, hi_x_mm, hi_y_mm, ovh_d = _effective_board_bounds_for_comp(c, bx0, by0, bx1, by1, edge_ko_mm)
            if ovh_d is None:
                eff_ko_d = 0 if (c.get("edge") or c.get("fixed")) else edge_ko
                b_lx, b_hx = ox + eff_ko_d, ox + bw - eff_ko_d
                b_ly, b_hy = oy + eff_ko_d, oy + bh - eff_ko_d
            else:
                b_lx = _mm_to_units_ceil(lo_x_mm, scale) if lo_x_mm > bx0 else _mm_to_units_floor(lo_x_mm, scale)
                b_ly = _mm_to_units_ceil(lo_y_mm, scale) if lo_y_mm > by0 else _mm_to_units_floor(lo_y_mm, scale)
                b_hx = _mm_to_units_floor(hi_x_mm, scale) if hi_x_mm < bx1 else _mm_to_units_ceil(hi_x_mm, scale)
                b_hy = _mm_to_units_floor(hi_y_mm, scale) if hi_y_mm < by1 else _mm_to_units_ceil(hi_y_mm, scale)
            min_ol = min(t[0] for t in g["outer_u"])
            min_or = min(t[1] for t in g["outer_u"])
            min_ob = min(t[2] for t in g["outer_u"])
            min_ot = min(t[3] for t in g["outer_u"])
            cand_lx = b_lx + min_ol
            cand_hx = b_hx - min_or
            cand_ly = b_ly + min_ob
            cand_hy = b_hy - min_ot
            if cand_lx <= cand_hx and cand_ly <= cand_hy:
                v_lo_x, v_hi_x = max(min_x, cand_lx), min(max_x, cand_hx)
                v_lo_y, v_hi_y = max(min_y, cand_ly), min(max_y, cand_hy)
            if locked_override and ref in locked_override:
                lx_u, ly_u, _ = locked_override[ref]
                v_lo_x = min(v_lo_x, lx_u)
                v_hi_x = max(v_hi_x, lx_u)
                v_lo_y = min(v_lo_y, ly_u)
                v_hi_y = max(v_hi_y, ly_u)
            elif c.get("fixed"):
                fx_d = _mm_to_units_round(float(c["x_mm"]), scale)
                fy_d = _mm_to_units_round(float(c["y_mm"]), scale)
                v_lo_x = min(v_lo_x, fx_d)
                v_hi_x = max(v_hi_x, fx_d)
                v_lo_y = min(v_lo_y, fy_d)
                v_hi_y = max(v_hi_y, fy_d)

        x_vars[ref] = model.NewIntVar(v_lo_x, v_hi_x, f"x_{ref}")
        y_vars[ref] = model.NewIntVar(v_lo_y, v_hi_y, f"y_{ref}")

        if k_cnt > 1:
            bvars = [model.NewBoolVar(f"rot_{ref}_{k}") for k in range(k_cnt)]
            model.AddExactlyOne(bvars)
            rot_b[ref] = bvars
        else:
            rot_b[ref] = []

        o_left[ref] = _lin_off([t[0] for t in g["outer_u"]], rot_b[ref])
        o_right[ref] = _lin_off([t[1] for t in g["outer_u"]], rot_b[ref])
        o_bot[ref] = _lin_off([t[2] for t in g["outer_u"]], rot_b[ref])
        o_top[ref] = _lin_off([t[3] for t in g["outer_u"]], rot_b[ref])
        box_src = g["outer_u"] if use_outer_boxes else g["inner_u"]
        i_left[ref] = _lin_off([t[0] for t in box_src], rot_b[ref])
        i_right[ref] = _lin_off([t[1] for t in box_src], rot_b[ref])
        i_bot[ref] = _lin_off([t[2] for t in box_src], rot_b[ref])
        i_top[ref] = _lin_off([t[3] for t in box_src], rot_b[ref])

        # Fixed position (either spec fixed:true or LNS locked_override)
        if locked_override and ref in locked_override:
            lx_u, ly_u, lk = locked_override[ref]
            model.Add(x_vars[ref] == lx_u)
            model.Add(y_vars[ref] == ly_u)
            if k_cnt > 1:
                model.Add(rot_b[ref][lk] == 1)
        elif c.get("fixed"):
            fx = _mm_to_units_round(float(c["x_mm"]), scale)
            fy = _mm_to_units_round(float(c["y_mm"]), scale)
            a_fix = new_assumption(f"fixed:{ref}", f"{ref} locked at ({c['x_mm']}, {c['y_mm']}) mm")
            enforce(model.Add(x_vars[ref] == fx), a_fix)
            enforce(model.Add(y_vars[ref] == fy), a_fix)

        # Board outline bounds (with per-edge allowed_edge_overhang & ALWAYS strict inboard pad bounds!)
        a_bounds = new_assumption(
            f"bounds:{ref}",
            f"{ref} ({c['width_mm']}x{_footprint_depth(c)}mm) must lie inside board outline",
        )
        lo_x_mm, lo_y_mm, hi_x_mm, hi_y_mm, ovh = _effective_board_bounds_for_comp(c, bx0, by0, bx1, by1, edge_ko_mm)
        lo_x_u = _mm_to_units_ceil(lo_x_mm, scale) if lo_x_mm > bx0 else _mm_to_units_floor(lo_x_mm, scale)
        lo_y_u = _mm_to_units_ceil(lo_y_mm, scale) if lo_y_mm > by0 else _mm_to_units_floor(lo_y_mm, scale)
        hi_x_u = _mm_to_units_floor(hi_x_mm, scale) if hi_x_mm < bx1 else _mm_to_units_ceil(hi_x_mm, scale)
        hi_y_u = _mm_to_units_floor(hi_y_mm, scale) if hi_y_mm < by1 else _mm_to_units_ceil(hi_y_mm, scale)
        if ovh is None:
            eff_ko = 0 if (c.get("edge") or c.get("fixed")) else edge_ko
            lo_x_u, hi_x_u = ox + eff_ko, ox + bw - eff_ko
            lo_y_u, hi_y_u = oy + eff_ko, oy + bh - eff_ko
        enforce(model.Add(x_vars[ref] - o_left[ref] >= lo_x_u), a_bounds)
        enforce(model.Add(x_vars[ref] + o_right[ref] <= hi_x_u), a_bounds)
        enforce(model.Add(y_vars[ref] - o_bot[ref] >= lo_y_u), a_bounds)
        enforce(model.Add(y_vars[ref] + o_top[ref] <= hi_y_u), a_bounds)

        if ovh is not None:
            edge_o = str(ovh.get("edge", "")).lower()
            min_inb_u = _mm_to_units_ceil(max(0.0, float(ovh.get("min_inboard_anchor_mm", 0.0))), scale)
            if edge_o == "left":
                enforce(model.Add(x_vars[ref] + o_right[ref] >= ox + min_inb_u), a_bounds)
            elif edge_o == "right":
                enforce(model.Add(x_vars[ref] - o_left[ref] <= ox + bw - min_inb_u), a_bounds)
            elif edge_o == "bottom":
                enforce(model.Add(y_vars[ref] + o_top[ref] >= oy + min_inb_u), a_bounds)
            elif edge_o == "top":
                enforce(model.Add(y_vars[ref] - o_bot[ref] <= oy + bh - min_inb_u), a_bounds)

        # Pads/drills MUST ALWAYS remain strictly inside Edge.Cuts (never waived by edge_overhang!)
        # For non-connector unlocked SMD components, also enforce copper_edge_clearance_mm from .kicad_pro (default 0.30 mm).
        board_cfg_cp = spec.get("board") or {}
        raw_cec_cp = board_cfg_cp.get("copper_edge_clearance_mm")
        if raw_cec_cp is None:
            raw_cec_cp = board_cfg_cp.get("edge_clearance_mm")
        if raw_cec_cp is None and isinstance(spec.get("routing_budget"), dict):
            raw_cec_cp = spec["routing_budget"].get("edge_clearance_mm")
        copper_edge_clr_cp = max(0.0, float(raw_cec_cp)) if raw_cec_cp is not None else 0.0
        pad_ec_mm = _comp_smd_pad_edge_clearance_mm(c, copper_edge_clr_cp)
        if any(pb is not None for pb in g["pad_bounds_u"]) and not (c.get("fixed") and len(g["allowed_rots"]) == 1):
            if pad_ec_mm > 0.0 and "pad_bounds_mm" in g:
                pb_eff = [
                    (
                        _mm_to_units_ceil(-pm[0] + pad_ec_mm, scale),
                        _mm_to_units_ceil(pm[2] + pad_ec_mm, scale),
                        _mm_to_units_ceil(-pm[1] + pad_ec_mm, scale),
                        _mm_to_units_ceil(pm[3] + pad_ec_mm, scale),
                    )
                    if pm is not None
                    else None
                    for pm in g["pad_bounds_mm"]
                ]
            else:
                pb_eff = g["pad_bounds_u"]
            p_l = _lin_off([pb[0] if pb else 0 for pb in pb_eff], rot_b[ref])
            p_r = _lin_off([pb[1] if pb else 0 for pb in pb_eff], rot_b[ref])
            p_b = _lin_off([pb[2] if pb else 0 for pb in pb_eff], rot_b[ref])
            p_t = _lin_off([pb[3] if pb else 0 for pb in pb_eff], rot_b[ref])
            a_pb = new_assumption(
                f"pad_bounds:{ref}",
                f"{ref} pads/drills must remain inside Edge.Cuts (clearance >= {pad_ec_mm:g} mm)"
                if pad_ec_mm > 0.0
                else f"{ref} pads/drills must remain strictly inside Edge.Cuts",
            )
            enforce(model.Add(x_vars[ref] - p_l >= ox), a_pb)
            enforce(model.Add(x_vars[ref] + p_r <= ox + bw), a_pb)
            enforce(model.Add(y_vars[ref] - p_b >= oy), a_pb)
            enforce(model.Add(y_vars[ref] + p_t <= oy + bh), a_pb)

        edge = c.get("edge")
        if edge:
            em = _mm_to_units_ceil(float(c.get("edge_margin_mm", 0.0)), scale)
            a_edge = new_assumption(f"edge:{ref}:{edge}", f"{ref} must sit on {edge} edge")
            if edge == "left":
                enforce(model.Add(x_vars[ref] - o_left[ref] == ox + em), a_edge)
            elif edge == "right":
                enforce(model.Add(x_vars[ref] + o_right[ref] == ox + bw - em), a_edge)
            elif edge == "bottom":
                enforce(model.Add(y_vars[ref] - o_bot[ref] == oy + em), a_edge)
            elif edge == "top":
                enforce(model.Add(y_vars[ref] + o_top[ref] == oy + bh - em), a_edge)

        # Regions containment
        for reg in ref_regions.get(ref, []):
            rid = str(reg.get("id", "region"))
            rx0, ry0, rx1, ry1 = _region_bbox(reg)
            a_reg = new_assumption(f"region:{ref}:{rid}", f"{ref} must lie inside region '{rid}'")
            enforce(model.Add(x_vars[ref] - o_left[ref] >= _mm_to_units_ceil(rx0, scale)), a_reg)
            enforce(model.Add(x_vars[ref] + o_right[ref] <= _mm_to_units_floor(rx1, scale)), a_reg)
            enforce(model.Add(y_vars[ref] - o_bot[ref] >= _mm_to_units_ceil(ry0, scale)), a_reg)
            enforce(model.Add(y_vars[ref] + o_top[ref] <= _mm_to_units_floor(ry1, scale)), a_reg)

        # Target window constraint
        if not c.get("fixed") and c.get("window_mm") is not None:
            win_u = _mm_to_units_floor(float(c["window_mm"]), scale)
            tx_raw = c.get("target_x_mm", c.get("x_mm"))
            ty_raw = c.get("target_y_mm", c.get("y_mm"))
            if tx_raw is not None or ty_raw is not None:
                a_win = new_assumption(f"window:{ref}", f"{ref} must stay within ±{c['window_mm']} mm of target")
                if tx_raw is not None:
                    tx_u = _mm_to_units_round(float(tx_raw), scale)
                    enforce(model.Add(x_vars[ref] >= tx_u - win_u), a_win)
                    enforce(model.Add(x_vars[ref] <= tx_u + win_u), a_win)
                if ty_raw is not None:
                    ty_u = _mm_to_units_round(float(ty_raw), scale)
                    enforce(model.Add(y_vars[ref] >= ty_u - win_u), a_win)
                    enforce(model.Add(y_vars[ref] <= ty_u + win_u), a_win)

        # Max displacement cap (legalize mode or explicit per-component/spec cap)
        cap_mm = c.get("max_displacement_mm")
        if cap_mm is None and (mode == "legalize" or max_disp_global_mm is not None):
            cap_mm = max_disp_global_mm if max_disp_global_mm is not None else spec.get("max_displacement_mm")
        if not c.get("fixed") and not (locked_override and ref in locked_override) and cap_mm is not None:
            if c.get("x_mm") is not None and c.get("y_mm") is not None:
                x0_u = _mm_to_units_round(float(c["x_mm"]), scale)
                y0_u = _mm_to_units_round(float(c["y_mm"]), scale)
                cap_u = _mm_to_units_floor(float(cap_mm), scale)
                a_disp = new_assumption(f"max_disp:{ref}", f"{ref} displacement must be <= {cap_mm} mm")
                # Exact L1 diamond linear inequalities: |x - x0| + |y - y0| <= cap_u (zero AddAbsEquality BoolVars!)
                enforce(model.Add((x_vars[ref] - x0_u) + (y_vars[ref] - y0_u) <= cap_u), a_disp)
                enforce(model.Add((x_vars[ref] - x0_u) - (y_vars[ref] - y0_u) <= cap_u), a_disp)
                enforce(model.Add(-(x_vars[ref] - x0_u) + (y_vars[ref] - y0_u) <= cap_u), a_disp)
                enforce(model.Add(-(x_vars[ref] - x0_u) - (y_vars[ref] - y0_u) <= cap_u), a_disp)

    # Precompute mathematically sound pairwise clearance (in grid units) and safe AddNoOverlap2D half-padding!
    # - When `use_outer_boxes=True` (Stage-0 fast seed or Phase B outer-box polish): full `ceil(clr_mm * scale)` on all pairs.
    # - When `use_outer_boxes=False` (exact CEGAR): for non-rect pairs, `floor((clr_mm / sqrt(2)) * scale)` is a
    #   100% mathematically sound L_inf lower bound on Euclidean clearance (never prunes diagonal L2 clearances!),
    #   while preventing CP-SAT from packing non-rect parts at 0 mm clearance!
    def _pair_clr_units(ci: dict[str, Any], cj: dict[str, Any], r1_s: str, r2_s: str) -> tuple[float, int]:
        pk = (r1_s, r2_s) if r1_s < r2_s else (r2_s, r1_s)
        if pk in intra_block_clr:
            c_mm = intra_block_clr[pk]
        else:
            c_mm = max(
                float(ci.get("clearance_mm", default_clr_mm)),
                float(cj.get("clearance_mm", default_clr_mm)),
            )
        if c_mm <= 0.0:
            return 0.0, 0
        if use_outer_boxes or not (comp_geom[r1_s]["is_cegar_nonrect"] or comp_geom[r2_s]["is_cegar_nonrect"]):
            return c_mm, _mm_to_units_ceil(c_mm, scale)
        return c_mm, _mm_to_units_floor(c_mm / math.sqrt(2.0), scale)

    n_all = len(comps)
    iv_pad_lo: dict[str, int] = {}
    iv_pad_hi: dict[str, int] = {}
    if use_no_overlap_2d and not use_assumptions:
        # Compute per-component safe NoOverlap2D padding (floor/ceil split) while preserving full
        # rect-rect padding even when non-rect parts have smaller L_inf clearance (clr/sqrt(2))!
        min_req_rect_u: dict[str, int | None] = {str(c["ref"]): None for c in comps}
        min_req_all_u: dict[str, int | None] = {str(c["ref"]): None for c in comps}
        conflict_pairs_u: list[tuple[str, str, int]] = []
        for i in range(n_all):
            ci = comps[i]
            r1 = str(ci["ref"])
            l1 = str(ci.get("layer", "F.Cu"))
            tht1 = bool(ci.get("through_hole", False))
            nr1 = comp_geom[r1]["is_cegar_nonrect"]
            for j in range(i + 1, n_all):
                cj = comps[j]
                r2 = str(cj["ref"])
                l2 = str(cj.get("layer", "F.Cu"))
                tht2 = bool(cj.get("through_hole", False))
                if l1 != l2 and not (tht1 or tht2):
                    continue
                _, cu = _pair_clr_units(ci, cj, r1, r2)
                conflict_pairs_u.append((r1, r2, cu))
                if min_req_all_u[r1] is None or cu < min_req_all_u[r1]:
                    min_req_all_u[r1] = cu
                if min_req_all_u[r2] is None or cu < min_req_all_u[r2]:
                    min_req_all_u[r2] = cu
                if not nr1 and not comp_geom[r2]["is_cegar_nonrect"]:
                    if min_req_rect_u[r1] is None or cu < min_req_rect_u[r1]:
                        min_req_rect_u[r1] = cu
                    if min_req_rect_u[r2] is None or cu < min_req_rect_u[r2]:
                        min_req_rect_u[r2] = cu
        for c in comps:
            rf = str(c["ref"])
            is_fx = bool(c.get("fixed")) or bool(locked_override and rf in locked_override)
            if is_fx:
                iv_pad_lo[rf] = 0
                iv_pad_hi[rf] = 0
            elif not comp_geom[rf]["is_cegar_nonrect"] and min_req_rect_u[rf] is not None:
                req_c = min_req_rect_u[rf] or 0
                iv_pad_lo[rf] = req_c // 2
                iv_pad_hi[rf] = (req_c + 1) // 2
            else:
                req_c = min_req_all_u[rf] or 0
                iv_pad_lo[rf] = req_c // 2
                iv_pad_hi[rf] = (req_c + 1) // 2
        # Project pads downward until EVERY conflicting pair satisfies pad_hi[a] + pad_lo[b] <= cu
        # (preferentially reducing non-rect side first so rect-rect pairs keep full 0-BoolVar coverage!)
        for r1, r2, cu in conflict_pairs_u:
            nr1 = comp_geom[r1]["is_cegar_nonrect"]
            nr2 = comp_geom[r2]["is_cegar_nonrect"]
            while iv_pad_hi[r1] + iv_pad_lo[r2] > cu:
                if nr2 and iv_pad_lo[r2] > 0:
                    iv_pad_lo[r2] -= 1
                elif nr1 and iv_pad_hi[r1] > 0:
                    iv_pad_hi[r1] -= 1
                elif iv_pad_hi[r1] >= iv_pad_lo[r2] and iv_pad_hi[r1] > 0:
                    iv_pad_hi[r1] -= 1
                elif iv_pad_lo[r2] > 0:
                    iv_pad_lo[r2] -= 1
                else:
                    break
            while iv_pad_hi[r2] + iv_pad_lo[r1] > cu:
                if nr1 and iv_pad_lo[r1] > 0:
                    iv_pad_lo[r1] -= 1
                elif nr2 and iv_pad_hi[r2] > 0:
                    iv_pad_hi[r2] -= 1
                elif iv_pad_hi[r2] >= iv_pad_lo[r1] and iv_pad_hi[r2] > 0:
                    iv_pad_hi[r2] -= 1
                elif iv_pad_lo[r1] > 0:
                    iv_pad_lo[r1] -= 1
                else:
                    break

    if use_no_overlap_2d:
        for c in comps:
            ref = str(c["ref"])
            g = comp_geom[ref]
            k_cnt = len(g["allowed_rots"])
            lay = str(c.get("layer", "F.Cu"))
            is_tht = bool(c.get("through_hole", False))
            box_src_iv = g["outer_u"] if use_outer_boxes else g["inner_u"]
            plo = iv_pad_lo.get(ref, 0)
            phi = iv_pad_hi.get(ref, 0)
            # Group rotations sharing identical (il, ir, ib, it) geometry to cut optional intervals 2x-4x!
            geom_groups: dict[tuple[int, int, int, int], list[int]] = {}
            for k in range(k_cnt):
                geom_groups.setdefault(box_src_iv[k], []).append(k)
            if len(geom_groups) == 1:
                il, ir, ib, it = next(iter(geom_groups.keys()))
                sx_sz = max(0, il + ir + plo + phi)
                sy_sz = max(0, ib + it + plo + phi)
                if sx_sz > 0 and sy_sz > 0:
                    ivx = model.new_fixed_size_interval_var(x_vars[ref] - il - plo, sx_sz, f"no2d_x_{ref}")
                    ivy = model.new_fixed_size_interval_var(y_vars[ref] - ib - plo, sy_sz, f"no2d_y_{ref}")
                    if lay == "F.Cu" or is_tht:
                        f_iv_x.append(ivx)
                        f_iv_y.append(ivy)
                    if lay == "B.Cu" or is_tht:
                        b_iv_x.append(ivx)
                        b_iv_y.append(ivy)
            else:
                for g_idx, ((il, ir, ib, it), ks) in enumerate(geom_groups.items()):
                    sx_sz = max(0, il + ir + plo + phi)
                    sy_sz = max(0, ib + it + plo + phi)
                    if sx_sz == 0 or sy_sz == 0:
                        continue
                    if len(ks) == 1:
                        pres_b = rot_b[ref][ks[0]]
                    else:
                        pres_b = model.NewBoolVar(f"no2d_p_{ref}_{g_idx}")
                        model.Add(pres_b == sum(rot_b[ref][k] for k in ks))
                    ivx = model.new_optional_fixed_size_interval_var(x_vars[ref] - il - plo, sx_sz, pres_b, f"no2d_x_{ref}_{g_idx}")
                    ivy = model.new_optional_fixed_size_interval_var(y_vars[ref] - ib - plo, sy_sz, pres_b, f"no2d_y_{ref}_{g_idx}")
                    if lay == "F.Cu" or is_tht:
                        f_iv_x.append(ivx)
                        f_iv_y.append(ivy)
                    if lay == "B.Cu" or is_tht:
                        b_iv_x.append(ivx)
                        b_iv_y.append(ivy)
        if len(f_iv_x) >= 2:
            model.AddNoOverlap2D(f_iv_x, f_iv_y)
        if len(b_iv_x) >= 2:
            model.AddNoOverlap2D(b_iv_x, b_iv_y)

    # Footprint keepout constraints (use inscribed box for non-rectangular parts so CEGAR avoids bbox false UNSAT!)
    for ko in spec.get("keepouts", []):
        kid = str(ko["id"])
        kx0 = _mm_to_units_floor(float(ko["x_min_mm"]), scale)
        ky0 = _mm_to_units_floor(float(ko["y_min_mm"]), scale)
        kx1 = _mm_to_units_ceil(float(ko["x_min_mm"]) + float(ko["width_mm"]), scale)
        ky1 = _mm_to_units_ceil(float(ko["y_min_mm"]) + float(ko["height_mm"]), scale)
        ko_layers = _normalize_layer_list(ko.get("layers"), ["F.Cu", "B.Cu"])
        ko_all = bool(ko.get("all_layers", False))
        ko_is_poly = isinstance(ko.get("polygon_mm"), list) and len(ko["polygon_mm"]) >= 3
        if ko_is_poly:
            continue  # Non-rectangular keepout enforced exactly via CEGAR so bbox never false-UNSATs
        for c in comps:
            ref = str(c["ref"])
            layer = str(c.get("layer", "F.Cu"))
            is_tht_c = bool(c.get("through_hole", False))
            if not (ko_all or is_tht_c or _layer_matches_keepout(layer, ko_layers)):
                continue
            a_ko = new_assumption(f"keepout:{ref}:{kid}", f"{ref} ({layer}) must not enter keepout {kid}")
            left = model.NewBoolVar(f"ko_l_{ref}_{kid}")
            right = model.NewBoolVar(f"ko_r_{ref}_{kid}")
            below = model.NewBoolVar(f"ko_b_{ref}_{kid}")
            above = model.NewBoolVar(f"ko_a_{ref}_{kid}")
            use_in = comp_geom[ref]["is_cegar_nonrect"]
            rl = i_left[ref] if use_in else o_left[ref]
            rr = i_right[ref] if use_in else o_right[ref]
            rb_o = i_bot[ref] if use_in else o_bot[ref]
            rt = i_top[ref] if use_in else o_top[ref]
            model.Add(x_vars[ref] + rr <= kx0).OnlyEnforceIf(left)
            model.Add(x_vars[ref] - rl >= kx1).OnlyEnforceIf(right)
            model.Add(y_vars[ref] + rt <= ky0).OnlyEnforceIf(below)
            model.Add(y_vars[ref] - rb_o >= ky1).OnlyEnforceIf(above)
            enforce(model.AddBoolOr([left, right, below, above]), a_ko)

    # 3D Height keepouts (use inscribed box for non-rectangular parts; auto-exempt mechanical mounting holes from <= 0 boss keepouts!)
    for ko in height_keepouts:
        kx0 = _mm_to_units_floor(ko["x_min_mm"], scale)
        ky0 = _mm_to_units_floor(ko["y_min_mm"], scale)
        kx1 = _mm_to_units_ceil(ko["x_min_mm"] + ko["width_mm"], scale)
        ky1 = _mm_to_units_ceil(ko["y_min_mm"] + ko["height_mm"], scale)
        kid = ko["id"]
        ko_max_h = float(ko["max_height_mm"])
        for c in comps:
            ref = str(c["ref"])
            mh = mount_heights.get(ref)
            if c.get("layer", "F.Cu") not in ko["layers"] or mh is None or mh <= ko_max_h:
                continue
            if ko_max_h <= 0.0 + 1e-9 and _is_mechanical_mounting_hole(c, mh):
                continue
            active = new_assumption(f"height_keepout:{ref}:{kid}", f"{ref} ({mh:g} mm) exceeds {kid}'s {ko['max_height_mm']:g} mm limit")
            hl = model.NewBoolVar(f"hk_l_{ref}_{kid}")
            hr = model.NewBoolVar(f"hk_r_{ref}_{kid}")
            hb = model.NewBoolVar(f"hk_b_{ref}_{kid}")
            ha = model.NewBoolVar(f"hk_a_{ref}_{kid}")
            use_in = comp_geom[ref]["is_cegar_nonrect"]
            rl = i_left[ref] if use_in else o_left[ref]
            rr = i_right[ref] if use_in else o_right[ref]
            rb_o = i_bot[ref] if use_in else o_bot[ref]
            rt = i_top[ref] if use_in else o_top[ref]
            model.Add(x_vars[ref] + rr <= kx0).OnlyEnforceIf(hl)
            model.Add(x_vars[ref] - rl >= kx1).OnlyEnforceIf(hr)
            model.Add(y_vars[ref] + rt <= ky0).OnlyEnforceIf(hb)
            model.Add(y_vars[ref] - rb_o >= ky1).OnlyEnforceIf(ha)
            enforce(model.AddBoolOr([hl, hr, hb, ha]), active)

    # Pairwise non-overlap with exact max(clr_i, clr_j) / intra_block_clr (NEVER drops clearance on non-rect parts!)
    n = len(comps)
    for i in range(n):
        r1 = str(comps[i]["ref"])
        l1 = str(comps[i].get("layer", "F.Cu"))
        tht1 = bool(comps[i].get("through_hole", False))
        for j in range(i + 1, n):
            r2 = str(comps[j]["ref"])
            l2 = str(comps[j].get("layer", "F.Cu"))
            tht2 = bool(comps[j].get("through_hole", False))
            if l1 != l2 and not (tht1 or tht2):
                continue
            clr_mm, clr = _pair_clr_units(comps[i], comps[j], r1, r2)
            # Skip only when AddNoOverlap2D ALREADY enforces >= clr in BOTH directions (and no assumptions needed)!
            no2d_cov = min(
                iv_pad_hi.get(r1, 0) + iv_pad_lo.get(r2, 0),
                iv_pad_hi.get(r2, 0) + iv_pad_lo.get(r1, 0),
            )
            if use_no_overlap_2d and not use_assumptions and clr <= no2d_cov:
                continue
            if use_no_overlap_2d and n > 60 and clr <= 0:
                continue
            a_ov = new_assumption(
                f"overlap:{r1}:{r2}",
                f"{r1} and {r2} on {l1} must not physically overlap (clearance {clr_mm} mm)",
            )
            left = model.NewBoolVar(f"ov_l_{r1}_{r2}")
            right = model.NewBoolVar(f"ov_r_{r1}_{r2}")
            below = model.NewBoolVar(f"ov_b_{r1}_{r2}")
            above = model.NewBoolVar(f"ov_a_{r1}_{r2}")
            model.Add(x_vars[r1] + i_right[r1] + clr <= x_vars[r2] - i_left[r2]).OnlyEnforceIf(left)
            model.Add(x_vars[r2] + i_right[r2] + clr <= x_vars[r1] - i_left[r1]).OnlyEnforceIf(right)
            model.Add(y_vars[r1] + i_top[r1] + clr <= y_vars[r2] - i_bot[r2]).OnlyEnforceIf(below)
            model.Add(y_vars[r2] + i_top[r2] + clr <= y_vars[r1] - i_bot[r1]).OnlyEnforceIf(above)
            enforce(model.AddBoolOr([left, right, below, above]), a_ov)

    # CEGAR Lazy Exact-Geometry & Unrounded-Near Exclusion Cuts
    for cidx, cut in enumerate(cegar_pair_cuts):
        r1, k1 = cut["r1"], cut["k1"]
        r2, k2 = cut["r2"], cut["k2"]
        ckind = str(cut.get("kind", "cegar_overlap"))
        a_cg = new_assumption(
            f"{ckind}:{r1}:{r2}:{cidx}",
            f"Exact geometric constraint ({ckind}) between {r1} and {r2}",
        )
        cl = model.NewBoolVar(f"cg_l_{cidx}")
        cr = model.NewBoolVar(f"cg_r_{cidx}")
        cb = model.NewBoolVar(f"cg_b_{cidx}")
        ca = model.NewBoolVar(f"cg_a_{cidx}")
        model.Add(x_vars[r2] - x_vars[r1] <= cut["lo_x_u"] - 1).OnlyEnforceIf(cl)
        model.Add(x_vars[r2] - x_vars[r1] >= cut["hi_x_u"] + 1).OnlyEnforceIf(cr)
        model.Add(y_vars[r2] - y_vars[r1] <= cut["lo_y_u"] - 1).OnlyEnforceIf(cb)
        model.Add(y_vars[r2] - y_vars[r1] >= cut["hi_y_u"] + 1).OnlyEnforceIf(ca)
        conds = []
        if a_cg is not None:
            conds.append(a_cg)
        if rot_b[r1]:
            conds.append(rot_b[r1][k1])
        if rot_b[r2]:
            conds.append(rot_b[r2][k2])
        ct_or = model.AddBoolOr([cl, cr, cb, ca])
        if conds:
            ct_or.OnlyEnforceIf(conds)

    for ridx, rcut in enumerate(cegar_region_cuts):
        ref = rcut["ref"]
        rkind = str(rcut.get("kind", "cegar_region"))
        a_rc = new_assumption(f"{rkind}:{ref}:{rcut['region_id']}:{ridx}", f"Exact geometry constraint ({rkind}) for {ref}")
        lx_u = int(rcut.get("lo_x_u", rcut["x_u"]))
        hx_u = int(rcut.get("hi_x_u", rcut["x_u"]))
        ly_u = int(rcut.get("lo_y_u", rcut["y_u"]))
        hy_u = int(rcut.get("hi_y_u", rcut["y_u"]))
        conds = []
        if a_rc is not None:
            conds.append(a_rc)
        if rot_b[ref]:
            conds.append(rot_b[ref][rcut["k_rot"]])
        if lx_u == hx_u and ly_u == hy_u:
            neq_x = model.NewBoolVar(f"cgr_x_{ridx}")
            neq_y = model.NewBoolVar(f"cgr_y_{ridx}")
            model.Add(x_vars[ref] != lx_u).OnlyEnforceIf(neq_x)
            model.Add(y_vars[ref] != ly_u).OnlyEnforceIf(neq_y)
            ct_or = model.AddBoolOr([neq_x, neq_y])
        else:
            rl_b = model.NewBoolVar(f"cgr_l_{ridx}")
            rr_b = model.NewBoolVar(f"cgr_r_{ridx}")
            rb_b = model.NewBoolVar(f"cgr_b_{ridx}")
            rt_b = model.NewBoolVar(f"cgr_t_{ridx}")
            model.Add(x_vars[ref] <= lx_u - 1).OnlyEnforceIf(rl_b)
            model.Add(x_vars[ref] >= hx_u + 1).OnlyEnforceIf(rr_b)
            model.Add(y_vars[ref] <= ly_u - 1).OnlyEnforceIf(rb_b)
            model.Add(y_vars[ref] >= hy_u + 1).OnlyEnforceIf(rt_b)
            ct_or = model.AddBoolOr([rl_b, rr_b, rb_b, rt_b])
        if conds:
            ct_or.OnlyEnforceIf(conds)

    # Groups L1 proximity — exact 4 linear L1-diamond inequalities (ZERO AddAbsEquality disjunctive BoolVars!)
    group_member_lists: list[tuple[str, list[str]]] = []
    for grp in spec.get("groups", []):
        gid = str(grp["id"])
        members = [str(m) for m in grp.get("members", [])]
        max_d_mm = float(grp.get("max_l1_dist_mm", grp.get("max_center_dist_mm", 10.0)))
        max_d = _mm_to_units_floor(max_d_mm, scale)
        if len(members) >= 2:
            group_member_lists.append((gid, members))
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                r1, r2 = members[i], members[j]
                a_grp = new_assumption(
                    f"group_max_l1:{gid}:{r1}:{r2}",
                    f"Group {gid}: Manhattan center distance({r1}, {r2}) <= {max_d_mm} mm",
                )
                dx_e = x_vars[r1] - x_vars[r2]
                dy_e = y_vars[r1] - y_vars[r2]
                enforce(model.Add(dx_e + dy_e <= max_d), a_grp)
                enforce(model.Add(dx_e - dy_e <= max_d), a_grp)
                enforce(model.Add(-dx_e + dy_e <= max_d), a_grp)
                enforce(model.Add(-dx_e - dy_e <= max_d), a_grp)

    # Near pin-proximity constraints — exact 4 linear L1-diamond inequalities (ZERO AddAbsEquality BoolVars!)
    def _pin_coord_expr(ref: str, pin_num: str | None) -> tuple[Any, Any]:
        if pin_num is not None:
            offs = comp_geom[ref]["pads_by_num"][pin_num]
            dx_e = _lin_off([o[0] for o in offs], rot_b[ref])
            dy_e = _lin_off([o[1] for o in offs], rot_b[ref])
            return x_vars[ref] + dx_e, y_vars[ref] + dy_e
        return x_vars[ref], y_vars[ref]

    near_pin_pairs: list[tuple[int, Any, Any, Any, Any]] = []
    for nidx, nr in enumerate(spec.get("near", []) or []):
        if not isinstance(nr, dict):
            continue
        r1 = str(nr.get("ref") or (nr.get("refs")[0] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
        r2 = str(nr.get("target") or (nr.get("refs")[1] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
        max_d_mm = float(nr.get("max_l1_mm", nr.get("max_dist_mm", 5.0)))
        max_d = _mm_to_units_floor(max_d_mm, scale)
        p1_x, p1_y = _pin_coord_expr(r1, str(nr["pin"]) if nr.get("pin") is not None else None)
        p2_x, p2_y = _pin_coord_expr(r2, str(nr["target_pin"]) if nr.get("target_pin") is not None else None)
        a_nr = new_assumption(f"near:{r1}:{r2}:{nidx}", f"Near constraint: pin L1 distance({r1}, {r2}) <= {max_d_mm} mm")
        dx_e = p1_x - p2_x
        dy_e = p1_y - p2_y
        enforce(model.Add(dx_e + dy_e <= max_d), a_nr)
        enforce(model.Add(dx_e - dy_e <= max_d), a_nr)
        enforce(model.Add(-dx_e + dy_e <= max_d), a_nr)
        enforce(model.Add(-dx_e - dy_e <= max_d), a_nr)
        near_pin_pairs.append((nidx, p1_x, p1_y, p2_x, p2_y))

    # Rigid blocks
    for blk in spec.get("rigid_blocks", []):
        bid = str(blk["id"])
        anchor = str(blk["anchor"])
        for m in blk.get("members", []):
            ref = str(m["ref"])
            dx_u = _mm_to_units_round(float(m["dx_mm"]), scale)
            dy_u = _mm_to_units_round(float(m["dy_mm"]), scale)
            a_rig = new_assumption(
                f"rigid_offset:{bid}:{anchor}:{ref}",
                f"Rigid block {bid}: {ref} locked at ({m['dx_mm']}, {m['dy_mm']}) mm from {anchor}",
            )
            enforce(model.Add(x_vars[ref] == x_vars[anchor] + dx_u), a_rig)
            enforce(model.Add(y_vars[ref] == y_vars[anchor] + dy_u), a_rig)

    # Phase A: Pure deterministic feasibility solve (full presolve when use_assumptions=False!)
    # Calibrated so 1.0 budget_s ≈ 0.65 deterministic time units (keeps wall time cleanly <= budget_s!)
    det_total = max(0.20, float(budget_s) * 0.65)
    feas_det = det_total * 0.45 if optimize else det_total
    opt_det = min(det_total * 0.50, 1.5 if mode is None else (min(2.5, det_total * 0.45) if mode == "legalize" else det_total * 0.50))

    def _extract_sol(slv: Any) -> dict[str, tuple[int, int, int]]:
        sol: dict[str, tuple[int, int, int]] = {}
        for c in comps:
            ref = str(c["ref"])
            k_sel = 0
            if rot_b[ref]:
                for k, bv in enumerate(rot_b[ref]):
                    if slv.Value(bv) == 1:
                        k_sel = k
                        break
            sol[ref] = (slv.Value(x_vars[ref]), slv.Value(y_vars[ref]), k_sel)
        return sol

    wall_s = 0.0
    solved_xyr: dict[str, tuple[int, int, int]] | None = None

    if not skip_phase_a:
        solver = cp_model.CpSolver()
        solver.parameters.num_search_workers = 1
        solver.parameters.max_deterministic_time = float(feas_det)
        solver.parameters.max_time_in_seconds = max(60.0, float(budget_s) * 10.0)
        solver.parameters.random_seed = 42

        if warm_start:
            for ref, (wx, wy, wk) in warm_start.items():
                if ref in x_vars:
                    model.AddHint(x_vars[ref], wx)
                    model.AddHint(y_vars[ref], wy)
                    if rot_b[ref] and 0 <= wk < len(rot_b[ref]):
                        model.AddHint(rot_b[ref][wk], 1)

        status = solver.Solve(model)
        wall_s = float(solver.WallTime())

        if status == cp_model.INFEASIBLE:
            core: list[dict[str, str]] = []
            if use_assumptions:
                core_indices = list(solver.SufficientAssumptionsForInfeasibility())
                core = [
                    assumption_meta.get(idx, {"id": f"unknown:{idx}", "reason": "unknown assumption"})
                    for idx in core_indices
                ]
            return "INFEASIBLE", None, core, wall_s

        if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            return solver.StatusName(status), None, [], wall_s

        solved_xyr = _extract_sol(solver)
    else:
        solved_xyr = None

    # Phase B: Deterministic Multi-Objective Optimization (Pin-Center HPWL + Displacement + Rotation-Stability)
    if optimize and opt_det >= 0.1 and len(comps) <= 150:
        if use_assumptions:
            model.ClearAssumptions()
            for lit in assumption_lits:
                model.Add(lit == 1)

        obj_terms: list[Any] = []
        if mode == "legalize":
            w_d, w_h, w_r = 25, 4, 10
        elif mode == "synthesize":
            w_d, w_h, w_r = 2, 12, 1
        elif mode == "refine":
            w_d, w_h, w_r = 1, 20, 1
        else:
            w_d, w_h, w_r = 1, 4, 2

        # 1. Pin-center HPWL terms (uses exact rotated pad coordinates!)
        for nidx, net in enumerate(placement_nets):
            px_exprs: list[Any] = []
            py_exprs: list[Any] = []
            for p in net["pins"]:
                ref = p["ref"]
                if ref not in x_vars:
                    continue
                g = comp_geom[ref]
                offs = [
                    tuple(_mm_to_units_round(v, scale) for v in _kicad_rot_pt(p["lx_mm"], p["ly_mm"], r_deg, mirror_y=g["mirror_y"]))
                    for r_deg in g["allowed_rots"]
                ]
                px_exprs.append(x_vars[ref] + _lin_off([o[0] for o in offs], rot_b[ref]))
                py_exprs.append(y_vars[ref] + _lin_off([o[1] for o in offs], rot_b[ref]))
            if len(px_exprs) >= 2:
                nxmin = model.NewIntVar(min_x, max_x, f"nxmin_{nidx}")
                nxmax = model.NewIntVar(min_x, max_x, f"nxmax_{nidx}")
                nymin = model.NewIntVar(min_y, max_y, f"nymin_{nidx}")
                nymax = model.NewIntVar(min_y, max_y, f"nymax_{nidx}")
                for px_e in px_exprs:
                    model.Add(nxmin <= px_e)
                    model.Add(px_e <= nxmax)
                for py_e in py_exprs:
                    model.Add(nymin <= py_e)
                    model.Add(py_e <= nymax)
                w_net_int = max(1, int(round(float(net["weight"]))))
                obj_terms.append((w_h * w_net_int) * ((nxmax - nxmin) + (nymax - nymin)))

        # 2. Group & near proximity polish (linear bounding-box / upper-bound L1 — zero AddAbsEquality!)
        for gidx, (gid, members) in enumerate(group_member_lists):
            gxmin = model.NewIntVar(min_x, max_x, f"gxmin_{gidx}")
            gxmax = model.NewIntVar(min_x, max_x, f"gxmax_{gidx}")
            gymin = model.NewIntVar(min_y, max_y, f"gymin_{gidx}")
            gymax = model.NewIntVar(min_y, max_y, f"gymax_{gidx}")
            for rm in members:
                model.Add(gxmin <= x_vars[rm])
                model.Add(x_vars[rm] <= gxmax)
                model.Add(gymin <= y_vars[rm])
                model.Add(y_vars[rm] <= gymax)
            obj_terms.append(4 * ((gxmax - gxmin) + (gymax - gymin)))
        for nidx, p1_x, p1_y, p2_x, p2_y in near_pin_pairs:
            ndx = model.NewIntVar(0, max_x - min_x, f"obj_nrdx_{nidx}")
            ndy = model.NewIntVar(0, max_y - min_y, f"obj_nrdy_{nidx}")
            model.Add(ndx >= p1_x - p2_x)
            model.Add(ndx >= p2_x - p1_x)
            model.Add(ndy >= p1_y - p2_y)
            model.Add(ndy >= p2_y - p1_y)
            obj_terms.append(8 * (ndx + ndy))

        # 3. Weighted displacement to target_xy (Stage-1 seed or initial PCB pose or board center)
        cx_board = ox + bw // 2
        cy_board = oy + bh // 2
        for c in comps:
            ref = str(c["ref"])
            if locked_override and ref in locked_override:
                continue
            if c.get("fixed"):
                continue
            if ref in target_xy:
                tx_u = _mm_to_units_round(target_xy[ref][0], scale)
                ty_u = _mm_to_units_round(target_xy[ref][1], scale)
            elif not c.get("edge"):
                tx_u, ty_u = cx_board, cy_board
            else:
                continue
            dx_c = model.NewIntVar(0, max_x - min_x, f"obj_dx_{ref}")
            dy_c = model.NewIntVar(0, max_y - min_y, f"obj_dy_{ref}")
            model.AddAbsEquality(dx_c, x_vars[ref] - tx_u)
            model.AddAbsEquality(dy_c, y_vars[ref] - ty_u)
            w_i = max(1, int(round(float(c.get("displacement_weight", 1.0)))))
            obj_terms.append((w_d * w_i) * (dx_c + dy_c))

        # 4. Rotation stability penalty
        rot_unit = max(1, _mm_to_units_round(0.5, scale))
        for c in comps:
            ref = str(c["ref"])
            if not rot_b[ref] or (locked_override and ref in locked_override):
                continue
            r0 = initial_rot.get(ref, 0.0)
            arots = comp_geom[ref]["allowed_rots"]
            match_k = next((k for k, r in enumerate(arots) if abs((r - r0) % 360.0) < 1e-4), None)
            if match_k is not None:
                obj_terms.append((w_r * rot_unit) * (1 - rot_b[ref][match_k]))

        if obj_terms:
            model.ClearHints()
            hint_map = solved_xyr or warm_start
            if hint_map:
                for ref, (sx, sy, sk) in hint_map.items():
                    if ref in x_vars:
                        model.AddHint(x_vars[ref], sx)
                        model.AddHint(y_vars[ref], sy)
                        if rot_b[ref] and 0 <= sk < len(rot_b[ref]):
                            model.AddHint(rot_b[ref][sk], 1)
            model.Minimize(sum(obj_terms))
            pol_solver = cp_model.CpSolver()
            pol_solver.parameters.num_search_workers = 1
            pol_solver.parameters.max_deterministic_time = float(opt_det)
            pol_solver.parameters.max_time_in_seconds = max(60.0, float(budget_s) * 10.0)
            pol_solver.parameters.random_seed = 42
            pol_status = pol_solver.Solve(model)
            wall_s += float(pol_solver.WallTime())
            if pol_status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
                solved_xyr = _extract_sol(pol_solver)
            elif skip_phase_a:
                return pol_solver.StatusName(pol_status), None, [], wall_s

    if solved_xyr is None:
        return "UNKNOWN", None, [], wall_s
    return "SAT", solved_xyr, [], wall_s


def _run_stage3_lns_refine(
    cp_model: Any,
    spec: dict[str, Any],
    comps: list[dict[str, Any]],
    comp_geom: dict[str, dict[str, Any]],
    ref_regions: dict[str, list[dict[str, Any]]],
    placement_nets: list[dict[str, Any]],
    height_keepouts: list[dict[str, Any]],
    mount_heights: dict[str, float | None],
    intra_block_clr: dict[tuple[str, str], float],
    target_xy: dict[str, tuple[float, float]],
    initial_rot: dict[str, float],
    best_xyr: dict[str, tuple[int, int, int]],
    *,
    ox_mm: float,
    oy_mm: float,
    bw_mm: float,
    bh_mm: float,
    edge_ko_mm: float,
    default_clr_mm: float,
    scale: float,
    max_disp_global_mm: float | None,
    cegar_pair_cuts: list[dict[str, Any]],
    cegar_region_cuts: list[dict[str, Any]],
    lns_budget_s: float,
) -> tuple[dict[str, tuple[int, int, int]], int, float, int]:
    """Stage 3: 100% Deterministic Large Neighborhood Search (fixed deterministic budget per round, zero wall-clock branching)."""
    comp_by_ref = {str(c["ref"]): c for c in comps}
    free_refs = [str(c["ref"]) for c in comps if not c.get("fixed")]
    if not placement_nets or not free_refs or lns_budget_s < 0.25:
        return best_xyr, 0, 0.0, 0

    def _xyr_to_poses(xyr: dict[str, tuple[int, int, int]]) -> dict[str, tuple[float, float, float]]:
        out: dict[str, tuple[float, float, float]] = {}
        for c in comps:
            ref = str(c["ref"])
            xu, yu, kr = xyr[ref]
            r_deg = comp_geom[ref]["allowed_rots"][kr]
            xm = float(c["x_mm"]) if c.get("fixed") else _units_to_mm(xu, scale)
            ym = float(c["y_mm"]) if c.get("fixed") else _units_to_mm(yu, scale)
            out[ref] = (xm, ym, r_deg)
        return out

    adj: dict[str, set[str]] = defaultdict(set)
    for net in placement_nets:
        refs_n = net["refs"]
        for r1 in refs_n:
            for r2 in refs_n:
                if r1 != r2:
                    adj[r1].add(r2)

    cur_xyr = dict(best_xyr)
    cur_poses = _xyr_to_poses(cur_xyr)
    best_hpwl, per_net_hpwl = _compute_pin_center_hpwl(placement_nets, cur_poses, comp_by_ref)
    total_wall = 0.0
    lns_rounds = 0
    extra_cuts = 0
    used_seed_nets: set[str] = set()
    n_rounds = 3
    round_budget = max(0.3, float(lns_budget_s) / float(n_rounds))

    for _rnd in range(n_rounds):
        ranked = sorted(
            [
                (float(net["weight"]) * per_net_hpwl.get(net["name"], 0.0), net["name"], net)
                for net in placement_nets
                if net["name"] not in used_seed_nets and any(r in free_refs for r in net["refs"])
            ],
            key=lambda x: (-x[0], x[1]),
        )
        if not ranked or ranked[0][0] <= 1e-4:
            break
        _, seed_name, seed_net = ranked[0]
        used_seed_nets.add(seed_name)

        cluster: list[str] = []
        queue = [r for r in sorted(seed_net["refs"]) if r in free_refs]
        for r in queue:
            if r not in cluster and len(cluster) < 12:
                cluster.append(r)
        q_idx = 0
        while q_idx < len(cluster) and len(cluster) < 10:
            u = cluster[q_idx]
            q_idx += 1
            for v in sorted(adj.get(u, ())):
                if v in free_refs and v not in cluster and len(cluster) < 12:
                    cluster.append(v)
        if len(cluster) < min(10, len(free_refs)) and cluster:
            cx = sum(cur_poses[r][0] for r in cluster) / len(cluster)
            cy = sum(cur_poses[r][1] for r in cluster) / len(cluster)
            rem_free = sorted(
                [r for r in free_refs if r not in cluster],
                key=lambda r: (math.hypot(cur_poses[r][0] - cx, cur_poses[r][1] - cy), r),
            )
            for r in rem_free:
                if len(cluster) >= 10:
                    break
                cluster.append(r)

        if not cluster:
            break

        cluster_set = set(cluster)
        locked_ov = {ref: cur_xyr[ref] for ref in cur_xyr if ref not in cluster_set}

        lns_rounds += 1
        st, cand_xyr, _, dt = _build_and_solve_cpsat_stage(
            cp_model,
            spec,
            comps,
            comp_geom,
            ref_regions,
            placement_nets,
            height_keepouts,
            mount_heights,
            intra_block_clr,
            target_xy,
            initial_rot,
            locked_ov,
            ox_mm=ox_mm,
            oy_mm=oy_mm,
            bw_mm=bw_mm,
            bh_mm=bh_mm,
            edge_ko_mm=edge_ko_mm,
            default_clr_mm=default_clr_mm,
            scale=scale,
            mode="refine",
            max_disp_global_mm=max_disp_global_mm,
            budget_s=round_budget,
            cegar_pair_cuts=cegar_pair_cuts,
            cegar_region_cuts=cegar_region_cuts,
            warm_start=cur_xyr,
            use_no_overlap_2d=True,
            use_assumptions=False,
            optimize=True,
        )
        total_wall += dt
        if st != "SAT" or cand_xyr is None:
            continue

        # Verify exact CEGAR geometry & unrounded near legality before accepting!
        pcuts, rcuts = _find_cegar_polygon_overlaps(
            spec,
            comps,
            comp_geom,
            cand_xyr,
            intra_block_clr,
            default_clr_mm,
            scale,
            ref_regions,
            height_keepouts=height_keepouts,
            mount_heights=mount_heights,
            ox_mm=ox_mm,
            oy_mm=oy_mm,
            bw_mm=bw_mm,
            bh_mm=bh_mm,
        )
        if pcuts or rcuts:
            cegar_pair_cuts.extend(pcuts)
            cegar_region_cuts.extend(rcuts)
            extra_cuts += len(pcuts) + len(rcuts)
            continue

        cand_poses = _xyr_to_poses(cand_xyr)
        cand_hpwl, cand_per_net = _compute_pin_center_hpwl(placement_nets, cand_poses, comp_by_ref)
        if cand_hpwl < best_hpwl - 1e-4:
            cur_xyr = cand_xyr
            cur_poses = cand_poses
            best_hpwl = cand_hpwl
            per_net_hpwl = cand_per_net

    return cur_xyr, lns_rounds, total_wall, extra_cuts


def _solve_on_grid(
    spec: dict[str, Any],
    grid_mm: float,
    timeout_s: float,
    height_keepouts: list[dict[str, Any]],
    *,
    height_keepouts_meta: dict[str, Any] | None = None,
    mode: str | None = None,
    max_displacement_mm: float | None = None,
    allow_rotate: bool = False,
    pcb_sha256: str | None = None,
    inferred_notices: list[dict[str, Any]] | None = None,
) -> tuple[int, dict[str, Any]]:
    if not isinstance(spec, dict):
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": "Input spec must be a JSON object."}
    if spec.get("_example_template"):
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "code": "EXAMPLE_SPEC_UNMODIFIED",
            "error": (
                "Refused to run with unmodified --example-spec template (_example_template: true). "
                "Edit the intent for your project and remove '_example_template'."
            ),
        }
    bad_nf = _find_nonfinite_path(spec)
    if bad_nf is not None:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"Non-finite number (NaN/Inf) rejected at {bad_nf}."}
    try:
        timeout_s = _finite_float(timeout_s, name="timeout_s", lo=0.0, strict_lo=True)
    except ValueError as exc:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}

    cp_model = _load_ortools()
    if cp_model is None:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "exit_code": EXIT_TOOL_MISSING,
            "solver": "ortools_cpsat",
            "error": "ortools is not installed in the active Python environment. Use `pcb-python`.",
        }

    board = spec.get("board")
    if not isinstance(board, dict):
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": "Valid positive board width_mm/height_mm required."}
    try:
        bw_mm = _finite_float(board.get("width_mm"), name="board.width_mm", lo=0.0, strict_lo=True)
        bh_mm = _finite_float(board.get("height_mm"), name="board.height_mm", lo=0.0, strict_lo=True)
        ox_mm = _finite_float(board.get("origin_x_mm", 0.0), name="board.origin_x_mm")
        oy_mm = _finite_float(board.get("origin_y_mm", 0.0), name="board.origin_y_mm")
        edge_ko_mm = _finite_float(board.get("edge_keepout_mm", 0.0), name="board.edge_keepout_mm", lo=0.0)
    except ValueError as exc:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}

    # Verify height keepouts board_bounds_mm compatibility with intent board dimensions
    hk_meta = height_keepouts_meta or {}
    hk_bounds = hk_meta.get("board_bounds_mm")
    if height_keepouts and hk_bounds is not None:
        intent_bounds = [ox_mm, oy_mm, ox_mm + bw_mm, oy_mm + bh_mm]
        if any(abs(float(hk_bounds[i]) - intent_bounds[i]) > 0.01 for i in range(4)):
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "code": "HEIGHT_KEEPOUTS_BOUNDS_MISMATCH",
                "error": (
                    f"Height keepouts board_bounds_mm={hk_bounds} does not match intent board bounds "
                    f"{intent_bounds} (origin=({ox_mm}, {oy_mm}), size=({bw_mm}, {bh_mm})). "
                    "Verify KiCad origin and Y-sign frame."
                ),
            }

    comps = spec.get("components", [])
    if not isinstance(comps, list) or not comps:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": "components list is empty."}

    comps = [dict(c) if isinstance(c, dict) else c for c in comps]
    # In explicit `verify` mode, strictly lock EVERY component's exact (x, y, rotation_deg)!
    if mode == "verify":
        for idx, c in enumerate(comps):
            if isinstance(c, dict):
                if c.get("x_mm") is None or c.get("y_mm") is None:
                    return EXIT_INCOMPLETE, {
                        "status": "VALIDATION_INCOMPLETE",
                        "exit_code": EXIT_INCOMPLETE,
                        "code": "VERIFY_MISSING_COORDINATES",
                        "error": f"Component '{c.get('ref')}' lacks x_mm/y_mm coordinates in --mode verify.",
                    }
                rot_exact = round(float(c.get("rotation_deg", 0.0)) % 360.0, 4)
                user_fixed = bool(c.get("_user_fixed", c.get("fixed", False)))
                comps[idx] = {
                    **c,
                    "_user_fixed": user_fixed,
                    "_verify_pose_locked": True,
                    "fixed": True,
                    "allowed_rotations": [rot_exact],
                    "allowed_rotations_deg": [rot_exact],
                }
    spec = {**spec, "components": comps}
    side_layers = {"top": "F.Cu", "bottom": "B.Cu", "F.Cu": "F.Cu", "B.Cu": "B.Cu"}
    seen_refs: set[str] = set()
    mount_heights: dict[str, float | None] = {}
    height_unchecked_refs: list[str] = []
    try:
        default_clr_val = _finite_float(spec.get("default_clearance_mm", 0.0), name="default_clearance_mm", lo=0.0)
        if spec.get("max_displacement_mm") is not None:
            _finite_float(spec.get("max_displacement_mm"), name="max_displacement_mm", lo=0.0)
    except ValueError as exc:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}

    has_hk = bool(height_keepouts)
    for idx, c in enumerate(comps):
        if not isinstance(c, dict):
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"components[{idx}] must be an object."}
        if "side" in c:
            layer = side_layers.get(str(c["side"]))
            if layer is None or c.get("layer", layer) != layer:
                return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE,
                                         "error": f"Invalid or conflicting mounting side for {c.get('ref')}."}
            c = {**c, "layer": layer}
            comps[idx] = c
        ref = str(c.get("ref") or "").strip()
        if not ref:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": "Component entry missing 'ref'."}
        if ref in seen_refs:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"Duplicate component ref '{ref}'."}
        seen_refs.add(ref)
        try:
            _finite_float(c.get("width_mm"), name=f"{ref}.width_mm", lo=0.0, strict_lo=True)
            _finite_float(_footprint_depth(c), name=f"{ref}.footprint depth", lo=0.0, strict_lo=True)
            mh = _resolve_mount_height(c, ref=ref, require_unambiguous=has_hk)
            mount_heights[ref] = mh
            if has_hk and mh is None:
                height_unchecked_refs.append(ref)
            if has_hk and c.get("layer", "F.Cu") not in ("F.Cu", "B.Cu"):
                raise ValueError(f"{ref}.layer must be F.Cu or B.Cu for enclosure height checks.")
            _finite_float(c.get("clearance_mm", default_clr_val), name=f"{ref}.clearance_mm", lo=0.0)
            _finite_float(c.get("rotation_deg", 0.0), name=f"{ref}.rotation_deg")
            if c.get("fixed"):
                _finite_float(c.get("x_mm"), name=f"{ref}.x_mm")
                _finite_float(c.get("y_mm"), name=f"{ref}.y_mm")
            if c.get("edge_margin_mm") is not None:
                _finite_float(c.get("edge_margin_mm"), name=f"{ref}.edge_margin_mm", lo=0.0)
            if c.get("window_mm") is not None:
                _finite_float(c.get("window_mm"), name=f"{ref}.window_mm", lo=0.0)
            if c.get("max_displacement_mm") is not None:
                _finite_float(c.get("max_displacement_mm"), name=f"{ref}.max_displacement_mm", lo=0.0)
            if c.get("allowed_edge_overhang") is not None:
                ov = c["allowed_edge_overhang"]
                if not isinstance(ov, dict) or str(ov.get("edge", "")).lower() not in ("left", "right", "top", "bottom"):
                    raise ValueError(f"{ref}.allowed_edge_overhang must specify edge in left/right/top/bottom")
                _finite_float(ov.get("max_overhang_mm", 0.0), name=f"{ref}.allowed_edge_overhang.max_overhang_mm", lo=0.0)
                _finite_float(ov.get("min_inboard_anchor_mm", 0.0), name=f"{ref}.allowed_edge_overhang.min_inboard_anchor_mm", lo=0.0)
        except _AmbiguousLegacyHeightError as exc:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "code": "AMBIGUOUS_LEGACY_HEIGHT_MM",
                "error": str(exc),
            }
        except ValueError as exc:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}
        edge_v = c.get("edge")
        if edge_v is not None and edge_v not in ("left", "right", "top", "bottom"):
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"Unknown edge '{edge_v}' on {ref}."}

    comp_refs = seen_refs
    comp_by_ref = {str(c["ref"]): c for c in comps}
    for idx, ko in enumerate(spec.get("keepouts", [])):
        if not isinstance(ko, dict) or not str(ko.get("id") or "").strip():
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"keepouts[{idx}] missing 'id'."}
        try:
            _finite_float(ko.get("x_min_mm"), name=f"keepouts[{idx}].x_min_mm")
            _finite_float(ko.get("y_min_mm"), name=f"keepouts[{idx}].y_min_mm")
            _finite_float(ko.get("width_mm"), name=f"keepouts[{idx}].width_mm", lo=0.0)
            _finite_float(ko.get("height_mm"), name=f"keepouts[{idx}].height_mm", lo=0.0)
            _normalize_layer_list(ko.get("layers"), ["F.Cu", "B.Cu"])
        except ValueError as exc:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}
    for idx, reg in enumerate(spec.get("regions", []) or []):
        if not isinstance(reg, dict) or not str(reg.get("id") or "").strip():
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"regions[{idx}] missing 'id'."}
        try:
            rx0, ry0, rx1, ry1 = _region_bbox(reg)
            if rx1 <= rx0 or ry1 <= ry0:
                raise ValueError(f"regions[{idx}] ('{reg.get('id')}') must have positive area.")
        except Exception as exc:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}
    for idx, grp in enumerate(spec.get("groups", [])):
        if not isinstance(grp, dict) or not str(grp.get("id") or "").strip():
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"groups[{idx}] missing 'id'."}
        for m in grp.get("members", []):
            if str(m) not in comp_refs:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "error": f"Group '{grp.get('id')}' references unknown component '{m}'.",
                }
    for idx, nr in enumerate(spec.get("near", []) or []):
        if not isinstance(nr, dict):
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"near[{idx}] must be an object."}
        r1 = str(nr.get("ref") or (nr.get("refs")[0] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
        r2 = str(nr.get("target") or (nr.get("refs")[1] if isinstance(nr.get("refs"), list) and len(nr.get("refs")) >= 2 else ""))
        if r1 not in comp_refs or r2 not in comp_refs:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"near[{idx}] references unknown component '{r1}' or '{r2}'."}
        # Strictly validate that every referenced pin in `near[]` actually exists on the component!
        if nr.get("pin") is not None:
            p1_req = str(nr["pin"])
            p1_avail = {str(p.get("num", "")) for p in (comp_by_ref[r1].get("pads") or []) if isinstance(p, dict)}
            if p1_req not in p1_avail:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "code": "UNKNOWN_NEAR_PIN",
                    "error": f"near[{idx}] references nonexistent pin '{p1_req}' on component '{r1}'.",
                }
        if nr.get("target_pin") is not None:
            p2_req = str(nr["target_pin"])
            p2_avail = {str(p.get("num", "")) for p in (comp_by_ref[r2].get("pads") or []) if isinstance(p, dict)}
            if p2_req not in p2_avail:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "code": "UNKNOWN_NEAR_PIN",
                    "error": f"near[{idx}] references nonexistent target_pin '{p2_req}' on component '{r2}'.",
                }
        try:
            _finite_float(nr.get("max_l1_mm", nr.get("max_dist_mm", 5.0)), name=f"near[{idx}].max_l1_mm", lo=0.0)
        except ValueError as exc:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}
    for idx, blk in enumerate(spec.get("rigid_blocks", [])):
        if not isinstance(blk, dict) or not str(blk.get("id") or "").strip():
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"rigid_blocks[{idx}] missing 'id'."}
        if str(blk.get("anchor")) not in comp_refs:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"Rigid block '{blk.get('id')}' references unknown anchor '{blk.get('anchor')}'.",
            }
        for midx, m in enumerate(blk.get("members", [])):
            if not isinstance(m, dict) or str(m.get("ref")) not in comp_refs:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "error": f"Rigid block '{blk.get('id')}' references unknown member '{m.get('ref') if isinstance(m, dict) else m}'.",
                }
            try:
                _finite_float(m.get("dx_mm"), name=f"rigid_blocks[{idx}].members[{midx}].dx_mm")
                _finite_float(m.get("dy_mm"), name=f"rigid_blocks[{idx}].members[{midx}].dy_mm")
            except ValueError as exc:
                return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}

    # Courtyard density pre-gate
    try:
        density_ok, density_info = check_courtyard_utilization(spec)
    except ValueError as exc:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}
    if not density_ok and not spec.get("allow_high_density_override", False):
        return EXIT_UNSAT, {
            "status": "SINGLE_SIDE_AREA_OVERFLOW",
            "exit_code": EXIT_UNSAT,
            "solver": "courtyard_pregate",
            "density": density_info,
            "height_unchecked_refs": sorted(height_unchecked_refs),
            "blocking_scope": "board",
            "relaxation_suggestions": [
                "Move low-profile passives to B.Cu, enlarge the board outline, or shrink keepouts to bring single-side courtyard utilization <= 85%."
            ],
        }

    ref_regions = _check_region_membership(spec, comps)
    scale = 1.0 / grid_mm
    default_clr_mm = default_clr_val
    eff_allow_rotate = bool(allow_rotate or spec.get("allow_rotate", False))

    # Build per-component rotation geometry (fail closed EXIT_INCOMPLETE if Shapely missing for exact geometry!)
    comp_geom: dict[str, dict[str, Any]] = {}
    initial_rot: dict[str, float] = {}
    try:
        # Upfront fail-closed check if ANY exact polygon/circle/region/non-rect-keepout/non-rect-board feature is used
        needs_exact_sh = (
            any(_component_has_custom_geometry(c) for c in comps)
            or any(isinstance(reg.get("polygon_mm"), list) and len(reg.get("polygon_mm", [])) >= 3 for regs in ref_regions.values() for reg in regs)
            or any(isinstance(ko.get("polygon_mm"), list) and len(ko.get("polygon_mm", [])) >= 3 for ko in (spec.get("keepouts") or []))
            or any(isinstance(cko, dict) and cko.get("pads_not_allowed") for cko in (spec.get("copper_keepouts") or []))
        )
        if needs_exact_sh:
            _import_shapely()
        _build_board_exact_outline(spec, ox_mm, oy_mm, bw_mm, bh_mm)
        for c in comps:
            ref = str(c["ref"])
            arots = _resolve_allowed_rotations(c, mode, allow_rotate=eff_allow_rotate)
            comp_geom[ref] = _build_comp_rot_geometry(c, arots, scale)
            initial_rot[ref] = round(float(c.get("rotation_deg", 0.0)) % 360.0, 4)

        # Exact unrounded floating-point pre-check on fixed:true components BEFORE CP-SAT
        exact_core, exact_viols = _check_fixed_components_exact(
            spec,
            comps,
            mount_heights,
            height_keepouts,
            ox_mm=ox_mm,
            oy_mm=oy_mm,
            bw_mm=bw_mm,
            bh_mm=bh_mm,
            default_clr_mm=default_clr_val,
            mode=mode,
        )
    except _MissingShapelyError as exc:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "code": "SHAPELY_MISSING_EXACT_GEOMETRY",
            "error": str(exc),
            "blocking_scope": "board",
        }
    except ValueError as exc:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}

    if exact_viols:
        relax_sug = _compute_unsat_relaxation_suggestions(
            spec, comps, comp_geom, ref_regions, exact_core,
            ox_mm=ox_mm, oy_mm=oy_mm, bw_mm=bw_mm, bh_mm=bh_mm,
            edge_ko_mm=edge_ko_mm, default_clr_mm=default_clr_mm,
            scale=scale, max_disp_global_mm=max_displacement_mm, cp_model=None,
        )
        return EXIT_UNSAT, {
            "status": "UNSAT",
            "exit_code": EXIT_UNSAT,
            "solver": "exact_fixed_precheck",
            "grid_mm": 0.0,
            "wall_time_s": 0.0,
            "density": density_info,
            "height_unchecked_refs": sorted(height_unchecked_refs),
            "exact_fixed_violations": exact_viols,
            "sufficient_conflict_core": exact_core,
            "conflict_core": exact_core,
            "relaxation_suggestions": relax_sug,
            "cegar_polygon_cuts": 0,
            "lns_rounds": 0,
            "pcb_sha256": pcb_sha256,
            "blocking_scope": _blocking_scope_for_result(EXIT_UNSAT, exact_core),
        }

    # Extract netlist & compute initial pin-center HPWL (hpwl_before_mm)
    placement_nets = _extract_placement_nets(spec, comps)
    init_poses_for_hpwl: dict[str, tuple[float, float, float]] = {}
    for c in comps:
        ref = str(c["ref"])
        ix = c.get("x_mm", c.get("target_x_mm", ox_mm + bw_mm / 2.0))
        iy = c.get("y_mm", c.get("target_y_mm", oy_mm + bh_mm / 2.0))
        init_poses_for_hpwl[ref] = (float(ix), float(iy), initial_rot[ref])
    hpwl_before_mm: float | None = None
    if placement_nets:
        hpwl_before_mm, _ = _compute_pin_center_hpwl(placement_nets, init_poses_for_hpwl, comp_by_ref)

    # Intra-rigid-block clearance map
    intra_block_clr: dict[tuple[str, str], float] = {}
    for blk in spec.get("rigid_blocks", []):
        int_clr = max(0.0, float(blk.get("internal_clearance_mm", 0.0)))
        block_refs = [str(blk["anchor"])] + [str(m["ref"]) for m in blk.get("members", [])]
        for i in range(len(block_refs)):
            for j in range(i + 1, len(block_refs)):
                a, b = sorted((block_refs[i], block_refs[j]))
                intra_block_clr[(a, b)] = int_clr

    # Stage 1: Compute target_xy (Force-Directed + Thermal-Repulsion seed in synthesize mode, else initial/target poses)
    target_xy: dict[str, tuple[float, float]] = {}
    need_stage1 = mode == "synthesize" or (
        mode == "refine" and any(not c.get("fixed") and (c.get("x_mm") is None or c.get("y_mm") is None) for c in comps)
    )
    if need_stage1:
        target_xy = _run_stage1_force_directed_seed(
            spec, comps, placement_nets, ref_regions,
            ox_mm=ox_mm, oy_mm=oy_mm, bw_mm=bw_mm, bh_mm=bh_mm,
        )
    else:
        for c in comps:
            ref = str(c["ref"])
            if c.get("target_x_mm") is not None and c.get("target_y_mm") is not None:
                target_xy[ref] = (float(c["target_x_mm"]), float(c["target_y_mm"]))
            elif c.get("x_mm") is not None and c.get("y_mm") is not None:
                target_xy[ref] = (float(c["x_mm"]), float(c["y_mm"]))

    # Build initial warm-start from initial PCB/spec (x_mm, y_mm, rotation_deg) for cegar_iter == 0!
    initial_warm_start: dict[str, tuple[int, int, int]] = {}
    for c in comps:
        ref = str(c["ref"])
        wx_raw = c.get("x_mm")
        wy_raw = c.get("y_mm")
        if wx_raw is None or wy_raw is None:
            if ref in target_xy:
                wx_raw, wy_raw = target_xy[ref]
        if wx_raw is not None and wy_raw is not None:
            r0 = initial_rot[ref]
            arots = comp_geom[ref]["allowed_rots"]
            k0 = next((k for k, r in enumerate(arots) if abs((r - r0) % 360.0) < 1e-4), 0)
            initial_warm_start[ref] = (_mm_to_units_round(float(wx_raw), scale), _mm_to_units_round(float(wy_raw), scale), k0)

    # Stage 2: Presolve-enabled Deterministic CP-SAT + Sound CEGAR Lazy Exact-Geometry Cuts
    stage2_budget = float(timeout_s) * (0.65 if mode == "refine" else 1.0)
    cegar_pair_cuts: list[dict[str, Any]] = []
    cegar_region_cuts: list[dict[str, Any]] = []
    total_cegar_cuts = 0
    wall_s = 0.0
    solved_xyr: dict[str, tuple[int, int, int]] | None = None
    best_verified_xyr: dict[str, tuple[int, int, int]] | None = None
    unsat_core: list[dict[str, str]] = []
    last_status = "UNKNOWN"
    last_code: str | None = None
    max_cegar_iters = 12

    def _is_outer_bbox_disjoint(xyr: dict[str, tuple[int, int, int]]) -> bool:
        """Check whether candidate `xyr` has zero outer-bbox overlaps on grid (safe for outer-box Phase B polish)."""
        boxes: list[tuple[int, int, int, int, str, bool]] = []
        for c_i in comps:
            rf = str(c_i["ref"])
            xu, yu, kr = xyr[rf]
            ol, or_, ob, ot = comp_geom[rf]["outer_u"][kr]
            boxes.append((xu - ol, yu - ob, xu + or_, yu + ot, str(c_i.get("layer", "F.Cu")), bool(c_i.get("through_hole", False))))
        nb = len(boxes)
        for a_i in range(nb):
            ax0, ay0, ax1, ay1, al, atht = boxes[a_i]
            for b_i in range(a_i + 1, nb):
                bx0_i, by0_i, bx1_i, by1_i, bl, btht = boxes[b_i]
                if al != bl and not (atht or btht):
                    continue
                if ax1 > bx0_i and bx1_i > ax0 and ay1 > by0_i and by1_i > ay0:
                    return False
        return True

    has_any_nonrect = any(comp_geom[str(c["ref"])]["is_cegar_nonrect"] for c in comps)
    has_any_movable = any(not c.get("fixed") for c in comps)

    # Fast Stage-0 Outer-BBox Feasible Seed for multi-component boards with non-rectangular parts:
    # If outer bounding boxes are SAT and pass exact CEGAR verification, we solve in 1 pass with 0 CEGAR iterations!
    # If outer bounding boxes are tight/UNSAT, we fall through cleanly to exact inscribed-box + CEGAR (zero false UNSATs!).
    stage0_verified = False
    if has_any_nonrect and has_any_movable and mode != "verify" and len(comps) >= 8:
        s0_budget = max(0.8, stage2_budget * 0.45)
        s0_status, s0_xyr, _, s0_dt = _build_and_solve_cpsat_stage(
            cp_model,
            spec,
            comps,
            comp_geom,
            ref_regions,
            placement_nets,
            height_keepouts,
            mount_heights,
            intra_block_clr,
            target_xy,
            initial_rot,
            locked_override=None,
            ox_mm=ox_mm,
            oy_mm=oy_mm,
            bw_mm=bw_mm,
            bh_mm=bh_mm,
            edge_ko_mm=edge_ko_mm,
            default_clr_mm=default_clr_mm,
            scale=scale,
            mode=mode,
            max_disp_global_mm=max_displacement_mm,
            budget_s=s0_budget,
            cegar_pair_cuts=cegar_pair_cuts,
            cegar_region_cuts=cegar_region_cuts,
            warm_start=initial_warm_start if initial_warm_start else None,
            use_no_overlap_2d=True,
            use_assumptions=False,
            use_outer_boxes=True,
            optimize=True,
        )
        wall_s += s0_dt
        if s0_status == "SAT" and s0_xyr is not None:
            try:
                s0_pc, s0_rc = _find_cegar_polygon_overlaps(
                    spec,
                    comps,
                    comp_geom,
                    s0_xyr,
                    intra_block_clr,
                    default_clr_mm,
                    scale,
                    ref_regions,
                    height_keepouts=height_keepouts,
                    mount_heights=mount_heights,
                    ox_mm=ox_mm,
                    oy_mm=oy_mm,
                    bw_mm=bw_mm,
                    bh_mm=bh_mm,
                )
            except _MissingShapelyError as exc:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "code": "SHAPELY_MISSING_EXACT_GEOMETRY",
                    "error": str(exc),
                    "blocking_scope": "board",
                }
            if not s0_pc and not s0_rc:
                solved_xyr = s0_xyr
                best_verified_xyr = s0_xyr
                last_status = "SAT"
                stage0_verified = True
            else:
                cegar_pair_cuts.extend(s0_pc)
                cegar_region_cuts.extend(s0_rc)
                total_cegar_cuts += len(s0_pc) + len(s0_rc)
                initial_warm_start = s0_xyr

    for cegar_iter in ([] if stage0_verified else range(max_cegar_iters + 1)):
        # Pure deterministic per-iteration budget (no wall-clock branching!)
        iter_budget = stage2_budget if cegar_iter == 0 else max(0.6, stage2_budget * 0.35)
        cur_warm = initial_warm_start if (cegar_iter == 0 and initial_warm_start) else (best_verified_xyr or solved_xyr)
        # When non-rectangular parts exist, first obtain a CEGAR-verified feasible solution (or polish with outer_u when outer-bbox-disjoint!)
        run_opt_now = (not has_any_nonrect) or (cegar_iter == 0 and not initial_warm_start)
        last_status, cand_xyr, core_out, dt = _build_and_solve_cpsat_stage(
            cp_model,
            spec,
            comps,
            comp_geom,
            ref_regions,
            placement_nets,
            height_keepouts,
            mount_heights,
            intra_block_clr,
            target_xy,
            initial_rot,
            locked_override=None,
            ox_mm=ox_mm,
            oy_mm=oy_mm,
            bw_mm=bw_mm,
            bh_mm=bh_mm,
            edge_ko_mm=edge_ko_mm,
            default_clr_mm=default_clr_mm,
            scale=scale,
            mode=mode,
            max_disp_global_mm=max_displacement_mm,
            budget_s=iter_budget,
            cegar_pair_cuts=cegar_pair_cuts,
            cegar_region_cuts=cegar_region_cuts,
            warm_start=cur_warm,
            use_no_overlap_2d=True,
            use_assumptions=False,
            use_outer_boxes=False,
            optimize=run_opt_now,
        )
        wall_s += dt
        if last_status == "INFEASIBLE":
            # Lazily build assumption-instrumented model ONLY on INFEASIBLE to extract exact sufficient_conflict_core!
            unsat_core = core_out
            st_attr, _, core_attr, dt_attr = _build_and_solve_cpsat_stage(
                cp_model, spec, comps, comp_geom, ref_regions, placement_nets,
                height_keepouts, mount_heights, intra_block_clr, target_xy, initial_rot,
                locked_override=None, ox_mm=ox_mm, oy_mm=oy_mm, bw_mm=bw_mm, bh_mm=bh_mm,
                edge_ko_mm=edge_ko_mm, default_clr_mm=default_clr_mm, scale=scale, mode=mode,
                max_disp_global_mm=max_displacement_mm, budget_s=min(2.0, max(0.5, float(timeout_s) * 0.25)),
                cegar_pair_cuts=cegar_pair_cuts, cegar_region_cuts=cegar_region_cuts,
                use_no_overlap_2d=False, use_assumptions=True, optimize=False,
            )
            wall_s += dt_attr
            if st_attr == "INFEASIBLE" and core_attr:
                unsat_core = core_attr
            solved_xyr = None
            break

        if last_status != "SAT" or cand_xyr is None:
            if best_verified_xyr is not None:
                solved_xyr = best_verified_xyr
                last_status = "SAT"
            else:
                solved_xyr = None
            break

        solved_xyr = cand_xyr
        # Exact analytic-circle + Shapely polygon + unrounded-near + pad-containment CEGAR verification
        try:
            new_pcuts, new_rcuts = _find_cegar_polygon_overlaps(
                spec,
                comps,
                comp_geom,
                solved_xyr,
                intra_block_clr,
                default_clr_mm,
                scale,
                ref_regions,
                height_keepouts=height_keepouts,
                mount_heights=mount_heights,
                ox_mm=ox_mm,
                oy_mm=oy_mm,
                bw_mm=bw_mm,
                bh_mm=bh_mm,
            )
        except _MissingShapelyError as exc:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "code": "SHAPELY_MISSING_EXACT_GEOMETRY",
                "error": str(exc),
                "blocking_scope": "board",
            }

        if not new_pcuts and not new_rcuts:
            best_verified_xyr = solved_xyr
            # If we ran feasibility-only pass (due to non-rect parts), now run safe deterministic Phase B polish!
            if not run_opt_now:
                use_ob = _is_outer_bbox_disjoint(best_verified_xyr)
                pol_warm = initial_warm_start if (cegar_iter == 0 and mode == "legalize" and initial_warm_start) else best_verified_xyr
                pol_st, pol_xyr, _, pol_dt = _build_and_solve_cpsat_stage(
                    cp_model,
                    spec,
                    comps,
                    comp_geom,
                    ref_regions,
                    placement_nets,
                    height_keepouts,
                    mount_heights,
                    intra_block_clr,
                    target_xy,
                    initial_rot,
                    locked_override=None,
                    ox_mm=ox_mm,
                    oy_mm=oy_mm,
                    bw_mm=bw_mm,
                    bh_mm=bh_mm,
                    edge_ko_mm=edge_ko_mm,
                    default_clr_mm=default_clr_mm,
                    scale=scale,
                    mode=mode,
                    max_disp_global_mm=max_displacement_mm,
                    budget_s=stage2_budget * 0.65,
                    cegar_pair_cuts=cegar_pair_cuts,
                    cegar_region_cuts=cegar_region_cuts,
                    warm_start=pol_warm,
                    use_no_overlap_2d=True,
                    use_assumptions=False,
                    use_outer_boxes=use_ob,
                    optimize=True,
                    skip_phase_a=True,
                )
                wall_s += pol_dt
                if pol_st == "SAT" and pol_xyr is not None:
                    pol_pc, pol_rc = _find_cegar_polygon_overlaps(
                        spec,
                        comps,
                        comp_geom,
                        pol_xyr,
                        intra_block_clr,
                        default_clr_mm,
                        scale,
                        ref_regions,
                        height_keepouts=height_keepouts,
                        mount_heights=mount_heights,
                        ox_mm=ox_mm,
                        oy_mm=oy_mm,
                        bw_mm=bw_mm,
                        bh_mm=bh_mm,
                    )
                    if not pol_pc and not pol_rc:
                        best_verified_xyr = pol_xyr
                        solved_xyr = pol_xyr
                    else:
                        # Polish violated exact geometry; keep 100%-verified feasible solution!
                        solved_xyr = best_verified_xyr
            break  # 100% exact-geometry & unrounded-constraint legal!
        if cegar_iter >= max_cegar_iters:
            if best_verified_xyr is not None:
                solved_xyr = best_verified_xyr
                last_status = "SAT"
            else:
                # Soundness rule: NEVER convert CEGAR iteration cap into fake INFEASIBLE (exit 3)!
                last_status = "CEGAR_ITERATION_LIMIT_EXCEEDED"
                last_code = "CEGAR_ITERATION_LIMIT_EXCEEDED"
                solved_xyr = None
            break
        cegar_pair_cuts.extend(new_pcuts)
        cegar_region_cuts.extend(new_rcuts)
        total_cegar_cuts += len(new_pcuts) + len(new_rcuts)

    if last_status == "INFEASIBLE":
        relax_sug = _compute_unsat_relaxation_suggestions(
            spec, comps, comp_geom, ref_regions, unsat_core,
            ox_mm=ox_mm, oy_mm=oy_mm, bw_mm=bw_mm, bh_mm=bh_mm,
            edge_ko_mm=edge_ko_mm, default_clr_mm=default_clr_mm,
            scale=scale, max_disp_global_mm=max_displacement_mm, cp_model=cp_model,
        )
        return EXIT_UNSAT, {
            "status": "UNSAT",
            "exit_code": EXIT_UNSAT,
            "solver": "ortools_cpsat",
            "solver_mode": mode or "solve",
            "grid_mm": grid_mm,
            "wall_time_s": round(wall_s, 4),
            "density": density_info,
            "height_unchecked_refs": sorted(height_unchecked_refs),
            "sufficient_conflict_core": unsat_core,
            "conflict_core": unsat_core,
            "relaxation_suggestions": relax_sug,
            "hpwl_before_mm": hpwl_before_mm,
            "hpwl_after_mm": None,
            "max_displacement_mm_actual": 0.0,
            "cegar_polygon_cuts": total_cegar_cuts,
            "lns_rounds": 0,
            "pcb_sha256": pcb_sha256,
            "blocking_scope": _blocking_scope_for_result(EXIT_UNSAT, unsat_core),
        }

    if last_status != "SAT" or solved_xyr is None:
        inc_payload: dict[str, Any] = {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "solver": "ortools_cpsat",
            "solver_status": last_status,
            "height_unchecked_refs": sorted(height_unchecked_refs),
            "cegar_polygon_cuts": total_cegar_cuts,
            "lns_rounds": 0,
            "pcb_sha256": pcb_sha256,
            "blocking_scope": "board",
        }
        if last_code:
            inc_payload["code"] = last_code
        return EXIT_INCOMPLETE, inc_payload

    # Stage 3: 100% Deterministic Large Neighborhood Search (`--mode refine`)
    lns_rounds = 0
    if mode == "refine" and placement_nets:
        lns_det_budget = float(timeout_s) * 0.35
        solved_xyr, lns_rounds, lns_wall, lns_cuts = _run_stage3_lns_refine(
            cp_model, spec, comps, comp_geom, ref_regions, placement_nets,
            height_keepouts, mount_heights, intra_block_clr, target_xy, initial_rot,
            solved_xyr,
            ox_mm=ox_mm, oy_mm=oy_mm, bw_mm=bw_mm, bh_mm=bh_mm,
            edge_ko_mm=edge_ko_mm, default_clr_mm=default_clr_mm, scale=scale,
            max_disp_global_mm=max_displacement_mm,
            cegar_pair_cuts=cegar_pair_cuts, cegar_region_cuts=cegar_region_cuts,
            lns_budget_s=lns_det_budget,
        )
        wall_s += lns_wall
        total_cegar_cuts += lns_cuts

    # Build final placements, poses, HPWL after, and actual max displacement
    placements: list[dict[str, Any]] = []
    poses: dict[str, dict[str, Any]] = {}
    solved_poses_for_hpwl: dict[str, tuple[float, float, float]] = {}
    max_disp_actual = 0.0

    for c in comps:
        ref = str(c["ref"])
        layer = str(c.get("layer", "F.Cu"))
        side = "bottom" if layer.startswith("B.") else "top"
        xu, yu, k_rot = solved_xyr[ref]
        rot_deg = float(comp_geom[ref]["allowed_rots"][k_rot])
        is_fixed = bool(c.get("fixed", False))
        pos_fixed_only = is_fixed and len(comp_geom[ref]["allowed_rots"]) > 1
        # Preserve exact unrounded coordinates for fixed components!
        xm = float(c["x_mm"]) if is_fixed else _units_to_mm(xu, scale)
        ym = float(c["y_mm"]) if is_fixed else _units_to_mm(yu, scale)
        if not is_fixed and c.get("x_mm") is not None and c.get("y_mm") is not None:
            disp = math.hypot(xm - float(c["x_mm"]), ym - float(c["y_mm"]))
            if disp > max_disp_actual:
                max_disp_actual = disp
        solved_poses_for_hpwl[ref] = (xm, ym, rot_deg)
        placements.append({
            "ref": ref,
            "layer": layer,
            "side": side,
            "x_mm": xm,
            "y_mm": ym,
            "rotation_deg": rot_deg,
            "fixed": is_fixed and not pos_fixed_only,
            "position_fixed_only": pos_fixed_only,
        })
        poses[ref] = {
            "x_mm": xm,
            "y_mm": ym,
            "rotation_deg": rot_deg,
            "side": side,
            "fixed": is_fixed and not pos_fixed_only,
            "position_fixed_only": pos_fixed_only,
        }

    hpwl_after_mm: float | None = None
    if placement_nets:
        hpwl_after_mm, _ = _compute_pin_center_hpwl(placement_nets, solved_poses_for_hpwl, comp_by_ref)

    # Pre-routing Cutline Routing Channel Capacity Gate (when routing_budget is provided)
    cut_rc, cut_report = evaluate_cutline_capacity(spec, poses)
    if cut_rc == EXIT_INCOMPLETE:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "solver": "cutline_capacity_gate",
            "height_unchecked_refs": sorted(height_unchecked_refs),
            "error": (cut_report or {}).get("error", "Invalid routing_budget"),
            "blocking_scope": "board",
        }

    if cut_rc == EXIT_UNSAT:
        return EXIT_UNSAT, {
            "status": "CONGESTION_CUTLINE_OVERFLOW",
            "exit_code": EXIT_UNSAT,
            "solver": "ortools_cpsat+cutline_capacity",
            "grid_mm": grid_mm,
            "wall_time_s": round(wall_s, 4),
            "density": density_info,
            "height_unchecked_refs": sorted(height_unchecked_refs),
            "cutline_capacity": cut_report,
            "escape_ring_capacity": {"status": "NOT_RUN", "checked_count": 0, "reason": "stopped_after_cutline_overflow"},
            "placements": placements,
            "poses": poses,
            "hpwl_before_mm": hpwl_before_mm,
            "hpwl_after_mm": hpwl_after_mm,
            "max_displacement_mm_actual": round(max_disp_actual, 4),
            "cegar_polygon_cuts": total_cegar_cuts,
            "lns_rounds": lns_rounds,
            "pcb_sha256": pcb_sha256,
            "blocking_scope": "board",
        }

    # Fine-pitch IC local escape-ring capacity gate (ESCAPE_RING_OVERFLOW)
    esc_rc, esc_report = evaluate_escape_ring_capacity(spec, poses)
    if esc_rc == EXIT_INCOMPLETE:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "solver": "escape_ring_gate",
            "height_unchecked_refs": sorted(height_unchecked_refs),
            "error": (esc_report or {}).get("error", "Invalid escape-ring metadata"),
            "blocking_scope": "board",
        }
    if esc_report is None:
        esc_report = {
            "status": "NOT_RUN",
            "checked_count": 0,
            "overflow_count": 0,
            "warning_count": 0,
            "reason": "no_fine_pitch_or_pin_count_components_declared",
        }
    if esc_rc == EXIT_UNSAT:
        res_esc: dict[str, Any] = {
            "status": "ESCAPE_RING_OVERFLOW",
            "exit_code": EXIT_UNSAT,
            "solver": "ortools_cpsat+escape_ring",
            "grid_mm": grid_mm,
            "wall_time_s": round(wall_s, 4),
            "density": density_info,
            "height_unchecked_refs": sorted(height_unchecked_refs),
            "escape_ring_capacity": esc_report,
            "placements": placements,
            "poses": poses,
            "hpwl_before_mm": hpwl_before_mm,
            "hpwl_after_mm": hpwl_after_mm,
            "max_displacement_mm_actual": round(max_disp_actual, 4),
            "cegar_polygon_cuts": total_cegar_cuts,
            "lns_rounds": lns_rounds,
            "pcb_sha256": pcb_sha256,
            "blocking_scope": "board",
        }
        if cut_report is not None:
            res_esc["cutline_capacity"] = cut_report
        return EXIT_UNSAT, res_esc

    heavy_cu_warnings = _evaluate_heavy_copper_fine_pitch_warnings(spec)
    all_fixed_verify_only = len(comps) >= 5 and all(bool(c.get("fixed", False)) for c in comps)
    notices: list[dict[str, Any]] = list(inferred_notices or [])
    if all_fixed_verify_only and mode is None:
        notices.append({
            "code": "SOLVER_VERIFY_ONLY_ALL_FIXED",
            "severity": "info",
            "fixed_count": len(comps),
            "message": (
                f"All {len(comps)} components have fixed: true; solver ran in verification-only mode "
                "(no movable placement degrees of freedom)."
            ),
        })
    if isinstance(cut_report, dict) and isinstance(cut_report.get("notice"), dict):
        notices.append(cut_report["notice"])

    effective_solver_mode = mode if mode is not None else ("verify_only_all_fixed" if all_fixed_verify_only else "solve")
    res: dict[str, Any] = {
        "status": "SAT",
        "exit_code": EXIT_SAT,
        "solver": "ortools_cpsat",
        "solver_mode": effective_solver_mode,
        "grid_mm": grid_mm,
        "wall_time_s": round(wall_s, 4),
        "density": density_info,
        "height_unchecked_refs": sorted(height_unchecked_refs),
        "escape_ring_capacity": esc_report,
        "heavy_copper_escape_warnings": heavy_cu_warnings,
        "notices": notices,
        "hpwl_before_mm": hpwl_before_mm,
        "hpwl_after_mm": hpwl_after_mm,
        "max_displacement_mm_actual": round(max_disp_actual, 4),
        "cegar_polygon_cuts": total_cegar_cuts,
        "lns_rounds": lns_rounds,
        "pcb_sha256": pcb_sha256,
        "blocking_scope": "none",
        "placements": placements,
        "poses": poses,
    }
    if cut_report is not None:
        res["cutline_capacity"] = cut_report
    return EXIT_SAT, res


# ---------------------------------------------------------------------------
# Atomic Pose Export & Lossless .kicad_pcb Pose Application (v5)
# ---------------------------------------------------------------------------

def export_poses_file(out_path: Path, spec: dict[str, Any], result: dict[str, Any]) -> None:
    payload = {
        "schema_version": 1,
        "board": spec.get("board"),
        "grid_mm": result.get("grid_mm"),
        "poses": result.get("poses", {}),
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".poses_tmp_", suffix=".json", dir=str(out_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2) + "\n")
        os.replace(tmp_name, out_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _find_top_level_footprint_spans(text: str) -> tuple[list[tuple[int, int]], bool]:
    """Return ([(start, end), ...], balanced) of direct child (footprint ...) / (module ...) blocks."""
    spans: list[tuple[int, int]] = []
    n = len(text)
    depth = 0
    in_str = False
    esc = False
    fp_start: int | None = None
    saw_root = False
    i = 0
    while i < n:
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "(":
                depth += 1
                if depth == 1:
                    saw_root = True
                if depth == 2 and (text.startswith("(footprint", i) or text.startswith("(module", i)):
                    tag_len = 10 if text.startswith("(footprint", i) else 7
                    if i + tag_len < n and text[i + tag_len] in " \t\r\n":
                        fp_start = i
            elif ch == ")":
                if depth == 2 and fp_start is not None:
                    spans.append((fp_start, i + 1))
                    fp_start = None
                depth -= 1
                if depth < 0:
                    return [], False
        i += 1
    balanced = saw_root and depth == 0 and not in_str
    return spans, balanced


_AT_CLAUSE_RE = re.compile(
    r'^\(\s*at\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s+'
    r'([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)'
    r'(?:\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?))?'
    r'(\s+unlocked)?\s*\)$',
    re.DOTALL,
)


def _find_direct_child_at_span(block: str) -> tuple[int, int] | None:
    """Find the direct depth-2 `(at ...)` clause span inside a `(pad ...)`, `(property ...)`, or `(fp_text ...)` block."""
    n = len(block)
    depth = 0
    in_str = False
    esc = False
    child_start: int | None = None
    i = 0
    while i < n:
        ch = block[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "(":
                depth += 1
                if depth == 2:
                    child_start = i
            elif ch == ")":
                if depth == 2 and child_start is not None:
                    sub = block[child_start : i + 1]
                    if re.match(r'^\(at(?:\s|$)', sub):
                        return (child_start, i + 1)
                    child_start = None
                depth -= 1
        i += 1
    return None


def _pcb_has_copper_segments(text: str) -> bool:
    """Return True if the KiCad PCB contains any top-level `(segment ...)` routing tracks."""
    n = len(text)
    depth = 0
    in_str = False
    esc = False
    i = 0
    while i < n:
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "(":
                depth += 1
                if depth == 2 and text.startswith("(segment", i):
                    if i + 8 < n and text[i + 8] in " \t\r\n":
                        return True
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    return False
        i += 1
    return False


_JUSTIFY_CLAUSE_RE = re.compile(r'\(\s*justify\b([^()]*)\)')


def _flip_justify_clause(match: re.Match[str]) -> str:
    tokens = match.group(1).split()
    flip_map = {"left": "right", "right": "left", "top": "bottom", "bottom": "top"}
    new_toks = [flip_map.get(t, t) for t in tokens]
    return "(justify " + " ".join(new_toks) + ")" if new_toks else match.group(0)


def _parse_footprint_header_fields(
    fp_text: str,
) -> tuple[str, tuple[int, int] | None, str, float, float, float, list[tuple[int, int, str]]]:
    """Return (ref, direct_child_at_span, layer_str, old_x, old_y, old_rot_deg, child_blocks).

    `child_blocks` collects `(start, end, tag)` byte spans of every direct child `(pad ...)`,
    `(property ...)`, and `(fp_text ...)` so KiCad 9/10 child angles AND `KeepUpright` text
    angle normalization + justification flips can be updated cleanly on parent rotation.
    """
    n = len(fp_text)
    depth = 0
    in_str = False
    esc = False
    child_start: int | None = None
    ref = ""
    at_span: tuple[int, int] | None = None
    layer_str = "F.Cu"
    old_x = 0.0
    old_y = 0.0
    old_rot_deg = 0.0
    child_blocks: list[tuple[int, int, str]] = []

    i = 0
    while i < n:
        ch = fp_text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "(":
                depth += 1
                if depth == 2:
                    child_start = i
            elif ch == ")":
                if depth == 2 and child_start is not None:
                    sub = fp_text[child_start : i + 1]
                    if re.match(r'^\(at\s', sub):
                        at_span = (child_start, i + 1)
                        m_at = _AT_CLAUSE_RE.match(sub)
                        if m_at:
                            old_x = float(m_at.group(1))
                            old_y = float(m_at.group(2))
                            if m_at.group(3) is not None:
                                old_rot_deg = float(m_at.group(3))
                    elif re.match(r'^\(layer\s', sub):
                        m_l = re.match(r'\(layer\s+"?([^"\s\)]+)"?\)', sub)
                        if m_l:
                            layer_str = m_l.group(1)
                    elif re.match(r'^\(property\s', sub):
                        m_r = re.match(r'\(property\s+"Reference"\s+"([^"]*)"', sub, re.DOTALL)
                        if m_r:
                            ref = m_r.group(1)
                        child_blocks.append((child_start, i + 1, "property"))
                    elif re.match(r'^\(fp_text\s', sub):
                        if not ref:
                            m_r = re.match(r'\(fp_text\s+reference\s+"?([^"\s\)]+)"?', sub, re.DOTALL)
                            if m_r:
                                ref = m_r.group(1)
                        child_blocks.append((child_start, i + 1, "fp_text"))
                    elif re.match(r'^\(pad\s', sub):
                        child_blocks.append((child_start, i + 1, "pad"))
                    child_start = None
                depth -= 1
        i += 1
    return ref, at_span, layer_str, old_x, old_y, old_rot_deg, child_blocks


def _rewrite_child_at_angle(
    at_clause: str,
    delta_deg: float,
    *,
    keep_upright: bool = False,
) -> tuple[str | None, bool]:
    """Update board-absolute angle of a child `(at x y [angle] [unlocked])` clause by `delta_deg`.

    Returns `(rewritten_clause, upright_flipped)` where `upright_flipped` is True iff KiCad
    `KeepUpright` normalized an upside-down angle `(90°, 270°]` by `+180°` (requiring justification flip).
    """
    m = _AT_CLAUSE_RE.match(at_clause)
    if not m:
        return None, False
    x_s, y_s = m.group(1), m.group(2)
    old_a = float(m.group(3)) if m.group(3) is not None else 0.0
    unlocked = m.group(4) or ""
    new_a = (old_a + delta_deg) % 360.0
    if abs(new_a - 360.0) < 1e-6 or abs(new_a) < 1e-6:
        new_a = 0.0
    flipped = False
    if keep_upright and not unlocked and (90.0 + 1e-6 < new_a <= 270.0 + 1e-6):
        new_a = (new_a + 180.0) % 360.0
        if abs(new_a - 360.0) < 1e-6 or abs(new_a) < 1e-6:
            new_a = 0.0
        flipped = True
    return f"(at {x_s} {y_s} {_fmt_num(new_a)}{unlocked})", flipped


def _rewrite_child_block_for_rotation(block: str, tag: str, delta_deg: float) -> tuple[str, bool]:
    """Rewrite a child `(pad ...)`, `(property ...)`, or `(fp_text ...)` block for parent rotation `delta_deg`."""
    c_at = _find_direct_child_at_span(block)
    if c_at is None:
        return block, False
    old_clause = block[c_at[0] : c_at[1]]
    is_text = tag in ("property", "fp_text")
    has_unlocked_child = is_text and bool(re.search(r'\(\s*unlocked\s+yes\s*\)', block))
    keep_upright = is_text and not has_unlocked_child
    rewritten_at, flipped = _rewrite_child_at_angle(old_clause, delta_deg, keep_upright=keep_upright)
    if rewritten_at is None:
        return block, False
    new_block = block[: c_at[0]] + rewritten_at + block[c_at[1] :]
    if flipped:
        new_block = _JUSTIFY_CLAUSE_RE.sub(_flip_justify_clause, new_block)
    return new_block, (new_block != block)


def _load_board_transaction_cls():
    try:
        from pcbkit.transaction import BoardTransaction  # type: ignore

        return BoardTransaction
    except ImportError:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        xdg_home = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
        candidates = [
            Path(os.environ["PCBX_CORE_DIR"]).expanduser() if os.environ.get("PCBX_CORE_DIR") else None,
            Path(__file__).resolve().parents[3] / "core",
            xdg_home / "pcb-agent-skills" / "core",
        ]
        for core_dir in candidates:
            if core_dir and (core_dir / "pcbkit" / "transaction.py").is_file():
                s_core = str(core_dir.resolve())
                if s_core not in sys.path:
                    sys.path.insert(0, s_core)
                break
        from pcbkit.transaction import BoardTransaction  # type: ignore

        return BoardTransaction


def apply_poses_to_pcb(
    pcb_path: Path,
    poses: dict[str, dict[str, Any]],
    kicad_cli_arg: str | None = None,
    verify_reload: bool = True,
    allow_side_mismatch: bool = False,
    allow_missing_refs: bool = False,
    allow_ripup_routed: bool = False,
    fixed_refs: set[str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Atomically rewrite movable target footprint `(at x y rot)` coordinates, child absolute angles,
    and KeepUpright text justification in `pcb_path` using `BoardTransaction`.

    Fail-closed guards:
    - Refuses to move footprints on a routed PCB (containing `(segment ...)`) unless `allow_ripup_routed=True` (`exit 4`).
    - Strictly fixed components (`fixed: true` without `position_fixed_only`) are NEVER moved.
    - Promotes through `BoardTransaction` (isolated mirror, frozen-file reload check, persistent `.pcbx-tx.lock`,
      `.kicad_pro`/`.kicad_dru`/`.kicad_sch` tamper guard `exit 5`, concurrent-edit conflict guard `exit 4`, atomic `os.replace` + dir `fsync`).
    """
    if not pcb_path.is_file():
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"PCB file not found: {pcb_path}"}

    kicad_cli = _resolve_kicad_cli(kicad_cli_arg) if verify_reload else None
    if verify_reload and not kicad_cli:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "error": "kicad-cli / kicad10-cli not found for --apply-pcb reload verification (pass --skip-kicad-reload to bypass).",
        }

    BoardTransaction = _load_board_transaction_cls()
    with BoardTransaction(pcb_path.parent, pcb_path, mirror_prefix="unsat_apply_tx_") as tx:
        orig_bytes = pcb_path.read_bytes()
        orig_sha = hashlib.sha256(orig_bytes).hexdigest()
        text = orig_bytes.decode("utf-8", errors="replace")

        if "(kicad_pcb" not in text:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"File is not a valid KiCad PCB: {pcb_path}"}

        fp_spans, balanced = _find_top_level_footprint_spans(text)
        if not balanced:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "error": f"Unbalanced S-expression parentheses or unterminated string in PCB file: {pcb_path}",
            }

        has_copper_segments = _pcb_has_copper_segments(text)
        fixed_set = set(fixed_refs or ()) | {
            r for r, p in poses.items()
            if isinstance(p, dict) and p.get("fixed") and not p.get("position_fixed_only")
        }
        replacements: list[tuple[int, int, str]] = []
        applied_refs: list[str] = []
        moved_refs: list[str] = []
        skipped_fixed_refs: list[str] = []
        side_mismatches: list[str] = []
        child_angles_updated = 0

        for fp_s, fp_e in fp_spans:
            fp_chunk = text[fp_s:fp_e]
            ref, rel_at, cur_layer, old_x, old_y, old_rot, child_blocks = _parse_footprint_header_fields(fp_chunk)
            if not ref or ref not in poses or rel_at is None:
                continue
            p = poses[ref]
            pos_fixed_only = bool(isinstance(p, dict) and p.get("position_fixed_only"))
            if ref in fixed_set and not pos_fixed_only:
                skipped_fixed_refs.append(ref)
                continue
            px = old_x if pos_fixed_only else _finite_float(p.get("x_mm"), name=f"poses.{ref}.x_mm")
            py = old_y if pos_fixed_only else _finite_float(p.get("y_mm"), name=f"poses.{ref}.y_mm")
            new_rot = _finite_float(p.get("rotation_deg", 0.0), name=f"poses.{ref}.rotation_deg") % 360.0
            if abs(new_rot - 360.0) < 1e-6 or abs(new_rot) < 1e-6:
                new_rot = 0.0

            cur_side = "bottom" if cur_layer.startswith("B.") else "top"
            want_side = str(p.get("side", "top")).lower()
            if cur_side != want_side:
                side_mismatches.append(
                    f"Footprint {ref} is on {cur_side} ({cur_layer}) while pose requested {want_side}."
                )

            delta = (new_rot - (old_rot % 360.0)) % 360.0
            rot_changed = abs(delta) > 1e-4 and abs(delta - 360.0) > 1e-4
            pos_changed = abs(px - old_x) > 1e-4 or abs(py - old_y) > 1e-4
            if pos_changed or rot_changed:
                moved_refs.append(ref)

            new_at = f"(at {_fmt_num(px)} {_fmt_num(py)} {_fmt_num(new_rot)})"
            replacements.append((fp_s + rel_at[0], fp_s + rel_at[1], new_at))

            # KiCad 9/10 child pad/property/fp_text angles + KeepUpright text normalization & justification flip!
            if abs(delta) > 1e-6 and abs(delta - 360.0) > 1e-6:
                for cs, ce, ctag in child_blocks:
                    old_blk = fp_chunk[cs:ce]
                    new_blk, changed = _rewrite_child_block_for_rotation(old_blk, ctag, delta)
                    if changed:
                        replacements.append((fp_s + cs, fp_s + ce, new_blk))
                        child_angles_updated += 1

            applied_refs.append(ref)

        missing_in_pcb = sorted(set(poses.keys()) - set(applied_refs) - set(skipped_fixed_refs))

        # Fail closed on routed PCB ripup, side mismatch, or missing footprint refs BEFORE touching pcb_path
        if has_copper_segments and moved_refs and not allow_ripup_routed:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "reason": "ROUTED_PCB_RIPUP_REFUSED",
                "rolled_back": True,
                "original_sha256": orig_sha,
                "moved_refs": sorted(moved_refs),
                "error": (
                    f"Refused to move {len(moved_refs)} footprint(s) on an already-routed PCB containing "
                    f"(segment ...) tracks ({', '.join(sorted(moved_refs)[:10])}); pass --allow-ripup-routed to override."
                ),
            }
        if side_mismatches and not allow_side_mismatch:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "reason": "SIDE_MISMATCH_FAIL_CLOSED",
                "rolled_back": True,
                "original_sha256": orig_sha,
                "side_mismatches": side_mismatches,
                "error": (
                    f"Refused to apply poses with {len(side_mismatches)} board side mismatch(es) "
                    "(flip side in KiCad/kce first or pass --allow-side-mismatch)."
                ),
            }
        if missing_in_pcb and not allow_missing_refs:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "reason": "MISSING_FOOTPRINT_REFS",
                "rolled_back": True,
                "original_sha256": orig_sha,
                "missing_refs_in_pcb": missing_in_pcb,
                "error": (
                    f"Refused to apply poses because {len(missing_in_pcb)} ref(s) are missing in PCB: "
                    f"{', '.join(missing_in_pcb[:10])} (pass --allow-missing-refs to override)."
                ),
            }

        new_text = text
        for s, e, rep in sorted(replacements, key=lambda r: r[0], reverse=True):
            new_text = new_text[:s] + rep + new_text[e:]

        assert tx.mirror_dir is not None and tx.mirror_pcb_path is not None
        tx.mirror_pcb_path.write_text(new_text, encoding="utf-8")

        def _kicad_reload_check(frozen_tmp_path: Path) -> tuple[bool, str]:
            assert tx.mirror_dir is not None and kicad_cli is not None
            reload_pcb = tx.mirror_dir / pcb_path.name
            reload_pcb.write_bytes(frozen_tmp_path.read_bytes())
            reload_out = tx.mirror_dir / "reload_drc.json"
            if reload_out.exists():
                reload_out.unlink()
            env = dict(os.environ)
            env["LC_ALL"] = "C"
            try:
                proc = subprocess.run(
                    [kicad_cli, "pcb", "drc", "--format", "json", "--output", "reload_drc.json", pcb_path.name],
                    cwd=str(tx.mirror_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=60,
                )
            except subprocess.TimeoutExpired:
                return False, "kicad-cli reload verification timed out"
            if proc.returncode != 0 or not reload_out.is_file():
                return False, f"kicad-cli failed to reload updated PCB (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:300]}"
            return True, ""

        prom_res = tx.promote(
            tx.mirror_pcb_path,
            require_pro_dru_unchanged=True,
            require_sch_unchanged=True,
            reload_check_fn=_kicad_reload_check if (verify_reload and kicad_cli) else None,
        )
        if not prom_res.get("promoted"):
            rc_prom = int(prom_res.get("exit_code", EXIT_INCOMPLETE))
            return rc_prom, {
                "status": prom_res.get("status", "VALIDATION_INCOMPLETE"),
                "code": prom_res.get("code"),
                "rolled_back": True,
                "original_sha256": orig_sha,
                "transaction": prom_res,
                "error": prom_res.get("error", "BoardTransaction promotion failed; original PCB untouched."),
            }

    new_sha = prom_res.get("after_sha256") or hashlib.sha256(pcb_path.read_bytes()).hexdigest()
    return EXIT_SAT, {
        "status": "APPLIED",
        "pcb": str(pcb_path),
        "kicad_reload_verified": bool(verify_reload),
        "rolled_back": False,
        "applied_count": len(applied_refs),
        "applied_refs": sorted(applied_refs),
        "moved_refs": sorted(moved_refs),
        "skipped_fixed_refs": sorted(skipped_fixed_refs),
        "child_angles_updated": child_angles_updated,
        "missing_refs_in_pcb": missing_in_pcb,
        "side_warnings": side_mismatches,
        "original_sha256": orig_sha,
        "new_sha256": new_sha,
        "transaction": prom_res,
    }


def _read_height_keepouts(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw_bytes = path.read_bytes()
    keepouts_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    data = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("keepouts"), list):
        raise ValueError("Expected a height-keepout object containing a keepouts array.")
    if data.get("xy_frame", "kicad_board_mm") != "kicad_board_mm":
        raise ValueError("Height keepouts require KiCad board coordinates in mm.")
    if len(data["keepouts"]) == 0:
        raise ValueError("Height keepouts array is empty (EMPTY_HEIGHT_KEEPOUTS); refusing fail-open height check.")

    board_bounds: list[float] | None = None
    if data.get("board_bounds_mm") is not None:
        raw_b = data["board_bounds_mm"]
        if not isinstance(raw_b, list) or len(raw_b) != 4:
            raise ValueError("height_keepouts.board_bounds_mm must be [xmin, ymin, xmax, ymax].")
        board_bounds = [_finite_float(v, name=f"board_bounds_mm[{i}]") for i, v in enumerate(raw_b)]
        if board_bounds[2] <= board_bounds[0] or board_bounds[3] <= board_bounds[1]:
            raise ValueError("height_keepouts.board_bounds_mm must have positive width and height.")

    rects = []
    for i, rect in enumerate(data["keepouts"]):
        if not isinstance(rect, dict) or not isinstance(rect.get("id"), str) or not rect["id"].strip():
            raise ValueError(f"keepouts[{i}] requires an id.")
        layers = rect.get("layers")
        if layers not in (["F.Cu"], ["B.Cu"]):
            raise ValueError(f"keepouts[{i}].layers must identify one mounting side.")
        clean = {"id": rect["id"], "layers": layers}
        for key in ("x_min_mm", "y_min_mm", "width_mm", "height_mm", "max_height_mm"):
            size = key in ("width_mm", "height_mm")
            clean[key] = _finite_float(rect.get(key), name=f"keepouts[{i}].{key}", lo=0 if size else None, strict_lo=size)
        rects.append(clean)
    meta = {
        "keepouts_sha256": keepouts_sha256,
        "board_bounds_mm": board_bounds,
        "xy_inflation_mm": data.get("xy_inflation_mm"),
        "enclosure_sha256": data.get("enclosure_sha256"),
    }
    return rects, meta


def _emit_report(
    report: dict[str, Any],
    out: Path | None,
    *,
    exit_code: int | None = None,
    spec_sha256: str | None = None,
    keepouts_sha256: str | None = None,
) -> None:
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if exit_code is not None:
        report["exit_code"] = exit_code
    elif "exit_code" not in report:
        report["exit_code"] = EXIT_SAT
    if "spec_sha256" not in report:
        report["spec_sha256"] = spec_sha256
    if "keepouts_sha256" not in report:
        report["keepouts_sha256"] = keepouts_sha256
    if "height_unchecked_refs" not in report:
        report["height_unchecked_refs"] = []
    if "escape_ring_capacity" not in report:
        report["escape_ring_capacity"] = {
            "status": "NOT_RUN",
            "checked_count": 0,
            "overflow_count": 0,
            "warning_count": 0,
        }
    if "findings" not in report:
        findings: list[dict[str, Any]] = []
        for w in (report.get("density") or {}).get("warnings", []):
            sev = "error" if report.get("status") == "SINGLE_SIDE_AREA_OVERFLOW" else "warning"
            findings.append({"code": "COURTYARD_UTILIZATION", "severity": sev, "message": w})
        for ref in report.get("height_unchecked_refs") or []:
            findings.append({
                "code": "HEIGHT_UNCHECKED_COMPONENT",
                "severity": "warning",
                "ref": ref,
                "message": f"Component '{ref}' omitted mount_height_mm and was not checked against height keepouts.",
            })
        for w in (report.get("cutline_capacity") or {}).get("warnings", []):
            findings.append({"code": "CUTLINE_CAPACITY_WARNING", "severity": "warning", "message": w})
        if (report.get("cutline_capacity") or {}).get("status") == "CONGESTION_CUTLINE_OVERFLOW":
            findings.append({
                "code": "CONGESTION_CUTLINE_OVERFLOW",
                "severity": "error",
                "message": "Cutline routing channel capacity exceeded (>100% utilization).",
            })
        if (report.get("escape_ring_capacity") or {}).get("status") == "ESCAPE_RING_OVERFLOW":
            findings.append({
                "code": "ESCAPE_RING_OVERFLOW",
                "severity": "error",
                "message": "Fine-pitch component escape-ring routing capacity exceeded.",
            })
        for hw in report.get("heavy_copper_escape_warnings") or []:
            findings.append({
                "code": hw.get("code", "FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK"),
                "severity": "warning",
                "ref": hw.get("ref"),
                "message": hw.get("detail") or str(hw),
            })
        for note in report.get("notices") or []:
            findings.append({
                "code": note.get("code", "SOLVER_NOTICE"),
                "severity": note.get("severity", "info"),
                "message": note.get("message") or str(note),
            })
        for ev in report.get("exact_fixed_violations") or []:
            findings.append({
                "code": ev.get("code", "EXACT_FIXED_VIOLATION"),
                "severity": "error",
                "ref": ev.get("ref"),
                "message": ev.get("detail") or str(ev),
            })
        if report.get("status") == "UNSAT" and not report.get("exact_fixed_violations"):
            core_ids = [c.get("id", "") for c in (report.get("sufficient_conflict_core") or [])]
            findings.append({
                "code": "PLACEMENT_UNSAT",
                "severity": "error",
                "message": f"Placement constraints are unsatisfiable (core: {', '.join(core_ids[:10])}).",
            })
        if report.get("error"):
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
    if _load_ortools() is None:
        _emit_report(
            {
                "self_test": "TOOL_MISSING",
                "status": "TOOL_MISSING_FAIL_CLOSED",
                "exit_code": EXIT_TOOL_MISSING,
                "error": "ortools is not installed in the active Python environment. Use `pcb-python`.",
            },
            out,
        )
        return EXIT_TOOL_MISSING

    # 1. Valid tight non-overlapping rigid block (3.0 + 2.7)/2 = 2.85 <= 3.2 -> SAT + poses exported
    sat_spec = {
        "board": {"width_mm": 50.0, "height_mm": 30.0},
        "default_clearance_mm": 0.5,
        "components": [
            {"ref": "J1", "width_mm": 8.0, "height_mm": 6.0, "fixed": True, "x_mm": 4.0, "y_mm": 15.0},
            {"ref": "U1", "width_mm": 3.0, "height_mm": 3.0, "rotation_deg": 90.0},
            {"ref": "C1", "width_mm": 2.7, "height_mm": 1.6},
        ],
        "rigid_blocks": [
            {"id": "PWR_LOOP", "anchor": "U1", "internal_clearance_mm": 0.0, "members": [{"ref": "C1", "dx_mm": 3.2, "dy_mm": 0.0}]}
        ],
    }
    # 2. Same-coordinate collision INSIDE rigid_block MUST fail UNSAT (exit 3)!
    bad_rigid_spec = {
        "board": {"width_mm": 50.0, "height_mm": 30.0},
        "default_clearance_mm": 0.5,
        "components": [
            {"ref": "U1", "width_mm": 5.0, "height_mm": 5.0, "fixed": True, "x_mm": 20.0, "y_mm": 15.0},
            {"ref": "U2", "width_mm": 5.0, "height_mm": 5.0, "fixed": True, "x_mm": 20.0, "y_mm": 15.0},
        ],
        "rigid_blocks": [
            {"id": "BAD_BLK", "anchor": "U1", "members": [{"ref": "U2", "dx_mm": 0.0, "dy_mm": 0.0}]}
        ],
    }
    # 3. Single-side courtyard utilization overflow (>85%) -> early exit 3!
    overflow_spec = {
        "board": {"width_mm": 20.0, "height_mm": 20.0},
        "components": [
            {"ref": "U1", "width_mm": 15.0, "height_mm": 15.0},
            {"ref": "U2", "width_mm": 15.0, "height_mm": 15.0},
        ],
    }
    # 4. Cutline routing congestion OVERFLOW (>100%)
    cong_fail_spec = {
        "board": {"width_mm": 50.0, "height_mm": 20.0},
        "components": [
            {"ref": "U1", "width_mm": 6.0, "height_mm": 6.0, "fixed": True, "x_mm": 10.0, "y_mm": 10.0},
            {"ref": "U2", "width_mm": 6.0, "height_mm": 6.0, "fixed": True, "x_mm": 40.0, "y_mm": 10.0},
        ],
        "keepouts": [
            {"id": "ISOL_SLOT", "x_min_mm": 23.0, "y_min_mm": 3.0, "width_mm": 4.0, "height_mm": 14.0, "layers": ["ALL"]},
        ],
        "routing_budget": {
            "signal_layers": 2,
            "min_pitch_mm": 0.50,
            "edge_clearance_mm": 0.30,
            "nets": [
                {"name": "WIDE_BUS", "endpoints": ["U1", "U2"], "width_tracks": 36},
            ],
        },
    }
    # 5. Same geometry with 4 signal layers -> SAT (exit 0)!
    cong_ok_spec = {
        **cong_fail_spec,
        "routing_budget": {
            "signal_layers": 4,
            "min_pitch_mm": 0.50,
            "edge_clearance_mm": 0.30,
            "nets": [
                {"name": "WIDE_BUS", "endpoints": ["U1", "U2"], "width_tracks": 36},
            ],
        },
    }
    # 6. NaN rejection (must fail closed exit 4)
    nan_spec = {
        "board": {"width_mm": float("nan"), "height_mm": 30.0},
        "components": [{"ref": "U1", "width_mm": 4.0, "height_mm": 4.0}],
    }
    # 7. Rotated BBox bounds check: 2x8mm rotated 90deg at (1, 5) on 10x10 board -> sticks out left edge (-3mm) -> UNSAT (exit 3)!
    rot_oob_spec = {
        "board": {"width_mm": 10.0, "height_mm": 10.0},
        "components": [{"ref": "R1", "width_mm": 2.0, "height_mm": 8.0, "rotation_deg": 90.0, "fixed": True, "x_mm": 1.0, "y_mm": 5.0}],
    }
    # 8. Fine-pitch escape-ring overflow (100 signal pins on tiny 5x5mm IC on 1 signal layer at 0.5mm pitch) -> exit 3!
    esc_ovf_spec = {
        "board": {"width_mm": 30.0, "height_mm": 30.0},
        "components": [
            {"ref": "U1", "width_mm": 5.0, "height_mm": 5.0, "fixed": True, "x_mm": 15.0, "y_mm": 15.0, "pin_count": 100, "signal_pin_count": 90, "pitch_mm": 0.4},
        ],
        "routing_budget": {
            "signal_layers": 1,
            "min_pitch_mm": 0.50,
            "net_crossings": [{"axis": "x", "position_mm": 10.0, "required_tracks": 2}],
        },
    }

    rc_sat, out_sat = solve_feasibility(sat_spec)
    rc_bad_blk, out_bad_blk = solve_feasibility(bad_rigid_spec)
    rc_ovf, out_ovf = solve_feasibility(overflow_spec)
    rc_cong_fail, out_cong_fail = solve_feasibility(cong_fail_spec)
    rc_cong_ok, out_cong_ok = solve_feasibility(cong_ok_spec)
    rc_nan, _ = solve_feasibility(nan_spec)
    rc_rot_oob, _ = solve_feasibility(rot_oob_spec)
    rc_esc_ovf, out_esc_ovf = solve_feasibility(esc_ovf_spec)

    # 9. Test --export-poses AND --apply-pcb (rotated child pad/property absolute angle + fail-closed missing ref / side mismatch + rollback)
    export_ok = False
    apply_ok = False
    child_rot_ok = False
    missing_fail_ok = False
    side_fail_ok = False
    rollback_ok = False
    with tempfile.TemporaryDirectory(prefix="unsat_v5_test_") as td:
        tmp = Path(td)
        poses_path = tmp / "poses.json"
        export_poses_file(poses_path, sat_spec, out_sat)
        loaded_poses = json.loads(poses_path.read_text(encoding="utf-8"))
        export_ok = (
            "poses" in loaded_poses
            and set(loaded_poses["poses"].keys()) == {"J1", "U1", "C1"}
            and loaded_poses["poses"]["U1"]["rotation_deg"] == 90.0
            and loaded_poses["poses"]["U1"]["side"] == "top"
        )

        mini_pcb = tmp / "mini.kicad_pcb"
        mini_pcb.write_text(
            '(kicad_pcb (version 20260101)\n'
            '  (footprint "Conn:J1" (layer "F.Cu") (at 1 1 0)\n'
            '    (property "Reference" "J1" (at 0 -2 0))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))\n'
            '  )\n'
            '  (footprint "IC:U1" (layer "F.Cu") (at 2 2 0)\n'
            '    (property "Reference" "U1" (at 0 -2 0))\n'
            '    (pad "1" smd rect (at 1 2 30) (size 1 0.5) (layers "F.Cu"))\n'
            '    (pad "2" smd rect (at -1 0) (size 1 0.5) (layers "F.Cu"))\n'
            '  )\n'
            '  (footprint "Cap:C1" (layer "F.Cu") (at 5 5 0)\n'
            '    (property "Reference" "C1" (at 0 -1 0))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        mock_ok = tmp / "mock_ok.py"
        mock_ok.write_text(
            '#!/usr/bin/env python3\nimport json, sys\nfrom pathlib import Path\n'
            'a = sys.argv[1:]\nout = Path(a[a.index("--output")+1])\n'
            'out.write_text(json.dumps({"violations": []}), encoding="utf-8")\n',
            encoding="utf-8",
        )
        mock_ok.chmod(0o755)
        mock_fail = tmp / "mock_fail.py"
        mock_fail.write_text('#!/usr/bin/env python3\nimport sys\nsys.stderr.write("parse error\\n")\nsys.exit(2)\n', encoding="utf-8")
        mock_fail.chmod(0o755)

        rc_ap, ap_res = apply_poses_to_pcb(mini_pcb, out_sat["poses"], kicad_cli_arg=str(mock_ok), verify_reload=True)
        updated_txt = mini_pcb.read_text(encoding="utf-8")
        u1_p = out_sat["poses"]["U1"]
        expected_u1_at = f"(at {_fmt_num(u1_p['x_mm'])} {_fmt_num(u1_p['y_mm'])} 90)"
        child_rot_ok = (
            '(property "Reference" "U1" (at 0 -2 90))' in updated_txt
            and '(pad "1" smd rect (at 1 2 120)' in updated_txt
            and '(pad "2" smd rect (at -1 0 90)' in updated_txt
        )
        fixed_untouched_ok = (
            '(footprint "Conn:J1" (layer "F.Cu") (at 1 1 0)' in updated_txt
            and ap_res.get("skipped_fixed_refs") == ["J1"]
        )
        apply_ok = (
            rc_ap == EXIT_SAT
            and ap_res.get("applied_count") == 2
            and expected_u1_at in updated_txt
            and child_rot_ok
            and fixed_untouched_ok
        )

        # Missing ref MUST fail closed (exit 4)
        bad_missing = {**out_sat["poses"], "MISSING_99": {"x_mm": 10.0, "y_mm": 10.0, "rotation_deg": 0.0, "side": "top"}}
        rc_miss, miss_res = apply_poses_to_pcb(mini_pcb, bad_missing, kicad_cli_arg=str(mock_ok), verify_reload=True)
        missing_fail_ok = rc_miss == EXIT_INCOMPLETE and miss_res.get("reason") == "MISSING_FOOTPRINT_REFS"

        # Side mismatch MUST fail closed (exit 4)
        bad_side = {k: dict(v) for k, v in out_sat["poses"].items()}
        bad_side["C1"]["side"] = "bottom"
        rc_side, side_res = apply_poses_to_pcb(mini_pcb, bad_side, kicad_cli_arg=str(mock_ok), verify_reload=True)
        side_fail_ok = rc_side == EXIT_INCOMPLETE and side_res.get("reason") == "SIDE_MISMATCH_FAIL_CLOSED"

        sha_before_rb = hashlib.sha256(mini_pcb.read_bytes()).hexdigest()
        rc_rb, rb_res = apply_poses_to_pcb(mini_pcb, out_sat["poses"], kicad_cli_arg=str(mock_fail), verify_reload=True)
        sha_after_rb = hashlib.sha256(mini_pcb.read_bytes()).hexdigest()
        rollback_ok = rc_rb == EXIT_INCOMPLETE and rb_res.get("rolled_back") is True and sha_before_rb == sha_after_rb

        # 10. Sub-grid exact fixed overlap checks, legacy height fail-closed, bounds mismatch, & example-spec poison guard
        rib_hk = [{"id": "rib_left", "layers": ["F.Cu"], "x_min_mm": 0.0, "y_min_mm": 0.0, "width_mm": 20.0, "height_mm": 40.0, "max_height_mm": 3.9}]
        fixed_subgrid_spec = {
            "board": {"width_mm": 40.0, "height_mm": 40.0},
            "components": [{"ref": "U1", "width_mm": 2.0, "depth_mm": 2.0, "mount_height_mm": 10.0, "fixed": True, "x_mm": 20.96, "y_mm": 20.0}],
        }
        rc_subgrid, out_subgrid = solve_feasibility(fixed_subgrid_spec, height_keepouts=rib_hk)

        rib_right_hk = [{"id": "rib_right", "layers": ["F.Cu"], "x_min_mm": 22.0, "y_min_mm": 12.0, "width_mm": 26.0, "height_mm": 22.0, "max_height_mm": 5.0}]
        fixed_subgrid_r_spec = {
            "board": {"width_mm": 70.0, "height_mm": 50.0},
            "components": [{"ref": "U1", "width_mm": 4.0, "depth_mm": 2.0, "mount_height_mm": 8.0, "fixed": True, "x_mm": 20.04, "y_mm": 20.0}],
        }
        rc_subgrid_r, _ = solve_feasibility(fixed_subgrid_r_spec, height_keepouts=rib_right_hk)

        inflated_rib_hk = [{"id": "rib_inf", "layers": ["F.Cu"], "x_min_mm": 17.45, "y_min_mm": 4.45, "width_mm": 7.1, "height_mm": 31.1, "max_height_mm": 3.9}]
        rib_contact_spec = {
            "board": {"width_mm": 40.0, "height_mm": 40.0},
            "components": [{"ref": "U1", "width_mm": 2.0, "depth_mm": 2.0, "mount_height_mm": 7.5, "fixed": True, "x_mm": 17.0, "y_mm": 20.0}],
        }
        rc_rib_contact, _ = solve_feasibility(rib_contact_spec, height_keepouts=inflated_rib_hk)

        legacy_h_spec = {
            "board": {"width_mm": 40.0, "height_mm": 40.0},
            "components": [{"ref": "U_LEG", "width_mm": 10.0, "height_mm": 4.6}],
        }
        rc_legacy_h, out_legacy_h = solve_feasibility(legacy_h_spec, height_keepouts=rib_hk)

        unchecked_h_spec = {
            "board": {"width_mm": 40.0, "height_mm": 40.0},
            "components": [{"ref": "U_NO_H", "width_mm": 4.0, "depth_mm": 2.0, "fixed": True, "x_mm": 10.0, "y_mm": 20.0}],
        }
        rc_unchecked_h, out_unchecked_h = solve_feasibility(unchecked_h_spec, height_keepouts=rib_hk)

        rc_bounds_mis, out_bounds_mis = solve_feasibility(
            unchecked_h_spec,
            height_keepouts=rib_hk,
            height_keepouts_meta={"board_bounds_mm": [0.0, -40.0, 40.0, 0.0]},
        )

        # CLI check for --example-spec rejection and empty keepouts rejection
        ex_proc = subprocess.run([sys.executable, __file__, "--example-spec"], capture_output=True, text=True, check=True)
        ex_path = tmp / "example_intent.json"
        ex_path.write_text(ex_proc.stdout, encoding="utf-8")
        ex_run = subprocess.run([sys.executable, __file__, "--input", str(ex_path)], capture_output=True, text=True)
        ex_json = json.loads(ex_run.stdout) if ex_run.stdout.strip().startswith("{") else {}

        empty_hk_path = tmp / "empty_hk.json"
        empty_hk_path.write_text(json.dumps({"schema": "mcad_height_keepouts.v1", "xy_frame": "kicad_board_mm", "keepouts": []}), encoding="utf-8")
        valid_intent_path = tmp / "valid_intent.json"
        valid_intent_path.write_text(json.dumps(unchecked_h_spec), encoding="utf-8")
        empty_hk_run = subprocess.run(
            [sys.executable, __file__, "--input", str(valid_intent_path), "--height-keepouts", str(empty_hk_path)],
            capture_output=True, text=True,
        )

        hardening_ok = (
            rc_subgrid == EXIT_UNSAT
            and any("height_keepout:U1:rib_left" in c["id"] for c in out_subgrid.get("sufficient_conflict_core", []))
            and rc_subgrid_r == EXIT_UNSAT
            and rc_rib_contact == EXIT_UNSAT
            and rc_legacy_h == EXIT_INCOMPLETE
            and out_legacy_h.get("code") == "AMBIGUOUS_LEGACY_HEIGHT_MM"
            and rc_unchecked_h == EXIT_SAT
            and out_unchecked_h.get("height_unchecked_refs") == ["U_NO_H"]
            and out_unchecked_h.get("escape_ring_capacity", {}).get("status") == "NOT_RUN"
            and rc_bounds_mis == EXIT_INCOMPLETE
            and out_bounds_mis.get("code") == "HEIGHT_KEEPOUTS_BOUNDS_MISMATCH"
            and ex_run.returncode == EXIT_INCOMPLETE
            and ex_json.get("code") == "EXAMPLE_SPEC_UNMODIFIED"
            and empty_hk_run.returncode == EXIT_INCOMPLETE
        )

    fine_spec = {"board": {"width_mm": 1.04, "height_mm": 10},
                 "components": [{"ref": "R1", "width_mm": 1.04, "height_mm": 1}]}
    rc_fine, fine = solve_feasibility(fine_spec)
    rc_locked, locked = solve_feasibility(fine_spec, grid_mm=0.1)
    movable_unsat_spec = {
        "board": {"width_mm": 10.0, "height_mm": 10.0},
        "components": [{"ref": "A1", "width_mm": 6.0, "height_mm": 6.0}, {"ref": "A2", "width_mm": 6.0, "height_mm": 6.0}],
    }
    rc_mov_unsat, out_mov_unsat = solve_feasibility(movable_unsat_spec)
    # v6.2.0: pin_count: 0 mechanical part, 5+ all-fixed notice, and 2oz + fine-pitch escape risk warning
    v62_spec = {
        "board": {"width_mm": 60.0, "height_mm": 40.0},
        "components": [
            {"ref": "H1", "width_mm": 3.5, "depth_mm": 3.5, "fixed": True, "x_mm": 5.0, "y_mm": 5.0, "pin_count": 0},
            {"ref": "H2", "width_mm": 3.5, "depth_mm": 3.5, "fixed": True, "x_mm": 55.0, "y_mm": 5.0, "pin_count": 0},
            {"ref": "H3", "width_mm": 3.5, "depth_mm": 3.5, "fixed": True, "x_mm": 5.0, "y_mm": 35.0, "pin_count": 0},
            {"ref": "H4", "width_mm": 3.5, "depth_mm": 3.5, "fixed": True, "x_mm": 55.0, "y_mm": 35.0, "pin_count": 0},
            {"ref": "U1", "width_mm": 7.0, "depth_mm": 7.0, "fixed": True, "x_mm": 30.0, "y_mm": 20.0, "pin_count": 48, "pitch_mm": 0.50, "package": "LQFP-48"},
        ],
        "routing_budget": {
            "signal_layers": 4,
            "track_width_mm": 0.20,
            "clearance_mm": 0.20,
            "via_diameter_mm": 0.50,
            "net_crossings": [{"axis": "x", "position_mm": 20.0, "required_tracks": 4}],
        },
    }
    rc_v62, out_v62 = solve_feasibility(v62_spec)
    v62_ok = (
        rc_v62 == EXIT_SAT
        and any(n.get("code") == "SOLVER_VERIFY_ONLY_ALL_FIXED" for n in out_v62.get("notices", []))
        and any(
            w.get("code") == "FINE_PITCH_HEAVY_COPPER_ESCAPE_RISK" and w.get("ref") == "U1"
            for w in out_v62.get("heavy_copper_escape_warnings", [])
        )
    )

    # v7.0.0 comprehensive self-tests:
    # (a) --from-pcb --mode legalize with overlapping initial components & asymmetric courtyards -> legalizes within displacement cap (exit 0, hpwl_after <= hpwl_before)
    # (b) Circular mounting hole + nearby passive (UNSAT under bounding-square -> SAT under CEGAR; true circular overlap -> UNSAT exit 3; free passive triggers CEGAR cut -> SAT!)
    # (c) --mode synthesize (Stage-1 force-directed seed + pin-offset CP-SAT) places connected decoupling cap next to IC and rotates IC to reduce pin-center HPWL (hpwl_after < hpwl_before) + --mode refine LNS!
    # (d) Edge-overhanging connector (EDGE_OVERHANG_INFERRED) + functional regions[] + routing_budget rules-only (CUTLINE_SKIPPED_NO_NETS, exit 0) + UNSAT relaxation_suggestions!
    v7_from_pcb_legalize_ok = False
    v7_cegar_circular_hole_ok = False
    v7_synthesize_hpwl_rotation_ok = False
    v7_overhang_regions_rules_only_ok = False
    v7_unsat_relaxation_ok = False
    v7_detail: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix="unsat_v7_test_") as td7:
        t7 = Path(td7)

        # (a) --from-pcb --mode legalize with overlapping asymmetric courtyards (origin at pin 1, NOT center!)
        # Initially U1 ([14,20]x[13,17], pad1 at 14.5) and R1 ([17,21]x[14,16], pad1 at 20.5) overlap by 3mm
        # with pads facing away (hpwl_before = 6.0mm). Legalize separates them within displacement cap AND reduces HPWL!
        asym_pcb = t7 / "asym_overlap.kicad_pcb"
        asym_pcb.write_text(
            '(kicad_pcb (version 20260101)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (gr_rect (start 0 0) (end 50 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (net 1 "SIG_A")\n'
            '  (footprint "Pkg:Asym_U1" (layer "F.Cu") (at 15 15 0)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_rect (start -1 -2) (end 5 2) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG_A"))\n'
            '  )\n'
            '  (footprint "Pkg:Asym_R1" (layer "F.Cu") (at 18 15 0)\n'
            '    (property "Reference" "R1")\n'
            '    (fp_rect (start -1 -1) (end 3 1) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at 2.5 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "SIG_A"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        leg_run = subprocess.run(
            [sys.executable, __file__, "--from-pcb", str(asym_pcb), "--mode", "legalize", "--allow-rotate", "--max-displacement-mm", "6.0", "--time-budget-s", "8.0"],
            capture_output=True, text=True,
        )
        leg_norot_run = subprocess.run(
            [sys.executable, __file__, "--from-pcb", str(asym_pcb), "--mode", "legalize", "--max-displacement-mm", "6.0", "--time-budget-s", "8.0"],
            capture_output=True, text=True,
        )
        leg_norot_j = json.loads(leg_norot_run.stdout) if leg_norot_run.stdout.strip().startswith("{") else {}
        leg_norot_ok = (
            leg_norot_run.returncode == EXIT_SAT
            and "poses" in leg_norot_j
            and abs(float(leg_norot_j["poses"]["U1"]["rotation_deg"])) < 1e-4
            and abs(float(leg_norot_j["poses"]["R1"]["rotation_deg"])) < 1e-4
        )
        leg_j = json.loads(leg_run.stdout) if leg_run.stdout.strip().startswith("{") else {}
        if leg_run.returncode == EXIT_SAT and "poses" in leg_j:
            u1_p = leg_j["poses"]["U1"]
            r1_p = leg_j["poses"]["R1"]
            # Check solved asymmetric boxes do NOT overlap
            p_spec, _, _ = extract_spec_from_pcb(asym_pcb)
            c_map = {c["ref"]: c for c in p_spec["components"]}
            u1_off = _component_asym_offsets_mm(c_map["U1"], u1_p["rotation_deg"])
            r1_off = _component_asym_offsets_mm(c_map["R1"], r1_p["rotation_deg"])
            u1_box = (u1_p["x_mm"] + u1_off[0], u1_p["y_mm"] + u1_off[1], u1_p["x_mm"] + u1_off[2], u1_p["y_mm"] + u1_off[3])
            r1_box = (r1_p["x_mm"] + r1_off[0], r1_p["y_mm"] + r1_off[1], r1_p["x_mm"] + r1_off[2], r1_p["y_mm"] + r1_off[3])
            disjoint_asym = (
                u1_box[2] <= r1_box[0] + 1e-4 or r1_box[2] <= u1_box[0] + 1e-4
                or u1_box[3] <= r1_box[1] + 1e-4 or r1_box[3] <= u1_box[1] + 1e-4
            )
            hpwl_ok = (leg_j.get("hpwl_after_mm") is not None and leg_j.get("hpwl_before_mm") is not None
                       and leg_j["hpwl_after_mm"] <= leg_j["hpwl_before_mm"] + 1e-3)
            v7_from_pcb_legalize_ok = (
                disjoint_asym
                and leg_norot_ok
                and leg_j.get("solver_mode") == "legalize"
                and float(leg_j.get("max_displacement_mm_actual", 999.0)) <= 6.01
                and bool(leg_j.get("pcb_sha256"))
                and hpwl_ok
            )
        v7_detail["legalize"] = {
            "rc": leg_run.returncode,
            "hpwl_before_mm": leg_j.get("hpwl_before_mm"),
            "hpwl_after_mm": leg_j.get("hpwl_after_mm"),
            "max_disp": leg_j.get("max_displacement_mm_actual"),
        }

        # (b) Circular mounting hole (R=2.0mm at (10,10), bbox [8,8,12,12]) + nearby passive in corner:
        # Passive 2x2 centered at (12.6, 12.6) -> rect [11.6, 11.6, 13.6, 13.6]:
        #   - Overlaps bounding square [8,8,12,12] by 0.4x0.4mm!
        #   - Nearest corner (11.6, 11.6) is at Euclidean distance sqrt(1.6^2 + 1.6^2) = 2.263mm > 2.0mm!
        #   -> MUST BE SAT (exit 0) under CEGAR!
        # True circular overlap: passive at (12.2, 10.0) -> left edge 11.2 < 12.0 -> MUST BE UNSAT (exit 3)!
        # Free passive pulled to (12.4, 10.0) inside circle outer ring -> CEGAR injects >= 1 cut & legalizes to SAT!
        circ_sat_spec = {
            "board": {"width_mm": 30.0, "height_mm": 30.0},
            "components": [
                {"ref": "H1", "width_mm": 4.0, "depth_mm": 4.0, "shape": "circle", "diameter_mm": 4.0, "fixed": True, "x_mm": 10.0, "y_mm": 10.0},
                {"ref": "R1", "width_mm": 2.0, "depth_mm": 2.0, "fixed": True, "x_mm": 12.6, "y_mm": 12.6},
            ],
        }
        circ_unsat_spec = {
            "board": {"width_mm": 30.0, "height_mm": 30.0},
            "components": [
                {"ref": "H1", "width_mm": 4.0, "depth_mm": 4.0, "shape": "circle", "diameter_mm": 4.0, "fixed": True, "x_mm": 10.0, "y_mm": 10.0},
                {"ref": "R1", "width_mm": 2.0, "depth_mm": 2.0, "fixed": True, "x_mm": 12.2, "y_mm": 10.0},
            ],
        }
        circ_cegar_cut_spec = {
            "board": {"width_mm": 30.0, "height_mm": 30.0},
            "components": [
                {"ref": "H1", "width_mm": 4.0, "depth_mm": 4.0, "shape": "circle", "diameter_mm": 4.0, "fixed": True, "x_mm": 10.0, "y_mm": 10.0},
                {"ref": "R1", "width_mm": 2.0, "depth_mm": 2.0, "x_mm": 12.6, "y_mm": 10.0, "target_x_mm": 12.6, "target_y_mm": 10.0},
            ],
        }
        rc_csat, _ = solve_feasibility(circ_sat_spec)
        rc_cunsat, _ = solve_feasibility(circ_unsat_spec)
        rc_ccut, out_ccut = solve_feasibility(circ_cegar_cut_spec, mode="legalize")
        # Verify solved R1 in circ_cegar_cut_spec is truly outside the R=2.0 circle!
        cegar_disjoint_ok = False
        if rc_ccut == EXIT_SAT and "poses" in out_ccut:
            p_r1 = out_ccut["poses"]["R1"]
            dx_c = max(abs(p_r1["x_mm"] - 10.0) - 1.0, 0.0)
            dy_c = max(abs(p_r1["y_mm"] - 10.0) - 1.0, 0.0)
            cegar_disjoint_ok = math.hypot(dx_c, dy_c) >= 2.0 - 1e-3 and int(out_ccut.get("cegar_polygon_cuts", 0)) >= 1
        v7_cegar_circular_hole_ok = (rc_csat == EXIT_SAT and rc_cunsat == EXIT_UNSAT and rc_ccut == EXIT_SAT and cegar_disjoint_ok)
        v7_detail["cegar"] = {
            "corner_sat_rc": rc_csat,
            "true_overlap_unsat_rc": rc_cunsat,
            "cut_legalize_rc": rc_ccut,
            "cegar_cuts": out_ccut.get("cegar_polygon_cuts"),
        }

        # (c) --mode synthesize: Force-directed seed + pin-offset CP-SAT places decoupling cap C1 next to IC U1
        #     AND rotates U1 (from 0 -> 180 deg) so pad 1 faces J1, strictly reducing pin-center HPWL!
        synth_spec = {
            "board": {"width_mm": 60.0, "height_mm": 30.0},
            "default_clearance_mm": 0.4,
            "components": [
                {
                    "ref": "J1", "width_mm": 4.0, "depth_mm": 6.0, "fixed": True, "x_mm": 52.0, "y_mm": 15.0,
                    "pads": [{"num": "1", "lx_mm": -1.5, "ly_mm": 0.0, "net": "SW_PWR"}],
                },
                {
                    "ref": "U1", "width_mm": 6.0, "depth_mm": 6.0, "fixed": True, "x_mm": 30.0, "y_mm": 15.0,
                    "rotation_deg": 0.0, "allowed_rotations": [0, 90, 180, 270], "power_w": 1.5,
                    "pads": [
                        {"num": "1", "lx_mm": -2.5, "ly_mm": 0.0, "net": "SW_PWR"},
                        {"num": "2", "lx_mm": -2.5, "ly_mm": 1.5, "net": "VDD_DECAP"},
                    ],
                },
                {
                    "ref": "C1", "width_mm": 2.0, "depth_mm": 1.2, "x_mm": 6.0, "y_mm": 5.0, "rotation_deg": 0.0,
                    "pads": [{"num": "1", "lx_mm": -0.7, "ly_mm": 0.0, "net": "VDD_DECAP"}],
                },
            ],
        }
        rc_syn, out_syn = solve_feasibility(synth_spec, mode="synthesize", timeout_s=8.0)
        rc_ref, out_ref = solve_feasibility(synth_spec, mode="refine", timeout_s=8.0)
        if rc_syn == EXIT_SAT and "poses" in out_syn:
            u1_rot_syn = out_syn["poses"]["U1"]["rotation_deg"]
            c1_p_syn = out_syn["poses"]["C1"]
            u1_p_syn = out_syn["poses"]["U1"]
            c1_close = math.hypot(c1_p_syn["x_mm"] - u1_p_syn["x_mm"], c1_p_syn["y_mm"] - u1_p_syn["y_mm"]) <= 8.0
            hpwl_improved = (
                out_syn.get("hpwl_before_mm") is not None
                and out_syn.get("hpwl_after_mm") is not None
                and out_syn["hpwl_after_mm"] < out_syn["hpwl_before_mm"] - 5.0
            )
            v7_synthesize_hpwl_rotation_ok = (
                abs(u1_rot_syn - 180.0) < 1e-3
                and c1_close
                and hpwl_improved
                and rc_ref == EXIT_SAT
                and int(out_ref.get("lns_rounds", 0)) >= 1
            )
        v7_detail["synthesize"] = {
            "rc": rc_syn,
            "u1_rot": out_syn.get("poses", {}).get("U1", {}).get("rotation_deg"),
            "hpwl_before_mm": out_syn.get("hpwl_before_mm"),
            "hpwl_after_mm": out_syn.get("hpwl_after_mm"),
            "refine_lns_rounds": out_ref.get("lns_rounds"),
        }

        # (d) Edge-overhanging connector (EDGE_OVERHANG_INFERRED) + functional regions[] + routing_budget rules-only (CUTLINE_SKIPPED_NO_NETS, exit 0)
        ovh_pcb = t7 / "overhang_reg.kicad_pcb"
        ovh_pcb.write_text(
            '(kicad_pcb (version 20260101)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (gr_rect (start 0 0) (end 50 30) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (footprint "Connector:EdgeConn" (layer "F.Cu") (at 2.0 15.0 0) (locked)\n'
            '    (property "Reference" "J_EDGE")\n'
            '    (fp_rect (start -3.5 -4.0) (end 3.0 4.0) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at 1.0 -1.0) (size 1.0 0.8) (layers "F.Cu"))\n'
            '    (pad "2" smd rect (at 1.0 1.0) (size 1.0 0.8) (layers "F.Cu"))\n'
            '  )\n'
            '  (footprint "Analog:OpAmp" (layer "F.Cu") (at 10.0 10.0 0)\n'
            '    (property "Reference" "U_A1")\n'
            '    (fp_rect (start -2.0 -2.0) (end 2.0 2.0) (layer "F.CrtYd"))\n'
            '  )\n'
            ')\n',
            encoding="utf-8",
        )
        ovh_override = t7 / "ovh_override.json"
        ovh_override.write_text(
            json.dumps({
                "regions": [
                    {"id": "ANALOG", "x_min_mm": 30.0, "y_min_mm": 5.0, "width_mm": 18.0, "height_mm": 20.0, "prefixes": ["U_A"]},
                ],
                "routing_budget": {
                    "signal_layers": 2,
                    "track_width_mm": 0.15,
                    "clearance_mm": 0.15,
                },
            }),
            encoding="utf-8",
        )
        ovh_run = subprocess.run(
            [sys.executable, __file__, "--from-pcb", str(ovh_pcb), "--input", str(ovh_override), "--mode", "legalize"],
            capture_output=True, text=True,
        )
        ovh_j = json.loads(ovh_run.stdout) if ovh_run.stdout.strip().startswith("{") else {}
        if ovh_run.returncode == EXIT_SAT and "poses" in ovh_j:
            ua = ovh_j["poses"]["U_A1"]
            in_analog = (32.0 - 1e-3 <= ua["x_mm"] <= 46.0 + 1e-3) and (7.0 - 1e-3 <= ua["y_mm"] <= 23.0 + 1e-3)
            has_ovh_notice = any(n.get("code") == "EDGE_OVERHANG_INFERRED" and n.get("ref") == "J_EDGE" for n in ovh_j.get("notices", []))
            has_cut_skip = (
                ovh_j.get("cutline_capacity", {}).get("status") == "SKIPPED_NO_NETS"
                and any(n.get("code") == "CUTLINE_SKIPPED_NO_NETS" for n in ovh_j.get("notices", []))
            )
            v7_overhang_regions_rules_only_ok = in_analog and has_ovh_notice and has_cut_skip
        v7_detail["overhang_regions_rules_only"] = {
            "rc": ovh_run.returncode,
            "cutline_status": ovh_j.get("cutline_capacity", {}).get("status"),
            "ua1_pose": ovh_j.get("poses", {}).get("U_A1"),
        }

        # (e) UNSAT actionable relaxation_suggestions[] diagnostic
        unsat_win_spec = {
            "board": {"width_mm": 30.0, "height_mm": 30.0},
            "components": [
                {"ref": "U1", "width_mm": 6.0, "depth_mm": 6.0, "fixed": True, "x_mm": 15.0, "y_mm": 15.0},
                {"ref": "U2", "width_mm": 4.0, "depth_mm": 4.0, "target_x_mm": 16.0, "target_y_mm": 15.0, "window_mm": 0.5},
            ],
        }
        rc_uwin, out_uwin = solve_feasibility(unsat_win_spec)
        sugs = out_uwin.get("relaxation_suggestions") or []
        v7_unsat_relaxation_ok = rc_uwin == EXIT_UNSAT and any("Expand window on U2" in s for s in sugs)
        v7_detail["unsat_relaxation"] = {"rc": rc_uwin, "suggestions": sugs}

        # (f) Astra #2 & Carbon #1 hardening tests: rotated pad bounds, analytic circle sagitta,
        #     U-shape notch CEGAR soundness, verify theta-lock & near[] exact L1, copper keepouts,
        #     KeepUpright 0->180 justification flip, and routed PCB ripup guard
        ang_s = math.radians(7.5)
        rc_sag, _ = solve_feasibility({
            "board": {"width_mm": 50.0, "height_mm": 50.0},
            "components": [
                {"ref": "H1", "width_mm": 20.0, "depth_mm": 20.0, "shape": "circle", "radius_mm": 10.0, "fixed": True, "x_mm": 20.0, "y_mm": 20.0},
                {"ref": "R1", "width_mm": 0.02, "depth_mm": 0.02, "fixed": True, "x_mm": 20.0 + 9.96 * math.cos(ang_s), "y_mm": 20.0 + 9.96 * math.sin(ang_s)},
            ],
        }, mode="verify")
        rc_unotch, _ = solve_feasibility({
            "board": {"width_mm": 10.0, "height_mm": 10.0},
            "allow_high_density_override": True,
            "components": [
                {"ref": "U1", "width_mm": 10.0, "depth_mm": 10.0, "local_polygon_mm": [[0, 0], [10, 0], [10, 10], [5, 10], [5, 4], [2, 4], [2, 10], [0, 10]], "fixed": True, "x_mm": 0.0, "y_mm": 0.0},
                {"ref": "R1", "width_mm": 0.20, "depth_mm": 0.20, "target_x_mm": 3.5, "target_y_mm": 7.0, "window_mm": 3.0},
            ],
        }, grid_mm=0.1, auto_refine_grid=False)
        rc_vlock, _ = solve_feasibility({
            "board": {"width_mm": 20.0, "height_mm": 20.0},
            "components": [{"ref": "R1", "width_mm": 4.0, "depth_mm": 1.0, "fixed": True, "x_mm": 0.60, "y_mm": 10.0, "rotation_deg": 0.0, "allowed_rotations": [0, 90]}],
        }, mode="verify")
        rc_badpin, out_badpin = solve_feasibility({
            "board": {"width_mm": 20.0, "height_mm": 20.0},
            "components": [
                {"ref": "U1", "width_mm": 2.0, "depth_mm": 2.0, "x_mm": 5.0, "y_mm": 5.0, "pads": [{"num": "1", "lx_mm": 0.5, "ly_mm": 0.0}]},
                {"ref": "R1", "width_mm": 1.0, "depth_mm": 1.0, "x_mm": 8.0, "y_mm": 5.0, "pads": [{"num": "1", "lx_mm": -0.3, "ly_mm": 0.0}]},
            ],
            "near": [{"ref": "U1", "pin": "99", "target": "R1", "target_pin": "1", "max_l1_mm": 2.0}],
        })
        ku_p = t7 / "keep_upright.kicad_pcb"
        ku_p.write_text(
            '(kicad_pcb (version 20260101)\n'
            '  (footprint "Pkg:R1" (layer "F.Cu") (at 10 10 0)\n'
            '    (property "Reference" "R1" (at 0 -2 0) (effects (font (size 1 1)) (justify left)))\n'
            '    (pad "1" smd rect (at -1 0 0) (size 1 1) (layers "F.Cu"))\n'
            '  )\n'
            ')\n', encoding="utf-8",
        )
        rc_ku_t, _ = apply_poses_to_pcb(ku_p, {"R1": {"x_mm": 12.0, "y_mm": 10.0, "rotation_deg": 180.0, "side": "top"}}, verify_reload=False)
        ku_ok_t = rc_ku_t == EXIT_SAT and '(property "Reference" "R1" (at 0 -2 0) (effects (font (size 1 1)) (justify right)))' in ku_p.read_text(encoding="utf-8")
        rt_p = t7 / "routed_guard.kicad_pcb"
        rt_p.write_text(
            '(kicad_pcb (version 20260101)\n'
            '  (footprint "Pkg:R1" (layer "F.Cu") (at 10 10 0)\n'
            '    (property "Reference" "R1" (at 0 -2 0))\n'
            '    (pad "1" smd rect (at 0 0 0) (size 1 1) (layers "F.Cu"))\n'
            '  )\n'
            '  (segment (start 10 10) (end 20 10) (width 0.2) (layer "F.Cu") (net 1))\n'
            ')\n', encoding="utf-8",
        )
        rc_rt_t, out_rt_t = apply_poses_to_pcb(rt_p, {"R1": {"x_mm": 15.0, "y_mm": 10.0, "rotation_deg": 0.0, "side": "top"}}, verify_reload=False)
        v7_p7b_audit_hardening_ok = (
            rc_sag == EXIT_UNSAT
            and rc_unotch == EXIT_SAT
            and rc_vlock == EXIT_UNSAT
            and rc_badpin == EXIT_INCOMPLETE
            and out_badpin.get("code") == "UNKNOWN_NEAR_PIN"
            and ku_ok_t
            and rc_rt_t == EXIT_INCOMPLETE
            and out_rt_t.get("reason") == "ROUTED_PCB_RIPUP_REFUSED"
        )
        v7_detail["p7b_audit_hardening"] = {
            "circle_sagitta_rc": rc_sag,
            "u_notch_sat_rc": rc_unotch,
            "verify_theta_lock_rc": rc_vlock,
            "near_unknown_pin_rc": rc_badpin,
            "keep_upright_flip_ok": ku_ok_t,
            "routed_ripup_refused_rc": rc_rt_t,
        }

    ok = (
        rc_fine == EXIT_SAT and fine["grid_mm_used"] == 0.02
        and [a["status"] for a in fine["grid_refinement_attempts"]] == ["UNSAT", "UNSAT", "SAT"]
        and rc_locked == EXIT_UNSAT and len(locked["grid_refinement_attempts"]) == 1
        and rc_mov_unsat == EXIT_UNSAT
        and [a["grid_mm"] for a in out_mov_unsat["grid_refinement_attempts"]] == [0.1, 0.05, 0.02]
        and rc_sat == EXIT_SAT
        and rc_bad_blk == EXIT_UNSAT
        and any("overlap:U1:U2" in c["id"] for c in out_bad_blk.get("sufficient_conflict_core", []))
        and rc_ovf == EXIT_UNSAT
        and out_ovf.get("status") == "SINGLE_SIDE_AREA_OVERFLOW"
        and rc_cong_fail == EXIT_UNSAT
        and out_cong_fail.get("status") == "CONGESTION_CUTLINE_OVERFLOW"
        and bool(out_cong_fail.get("cutline_capacity", {}).get("recommendations"))
        and rc_cong_ok == EXIT_SAT
        and out_cong_ok.get("cutline_capacity", {}).get("status") in ("PASS", "WARNING")
        and rc_nan == EXIT_INCOMPLETE
        and rc_rot_oob == EXIT_UNSAT
        and rc_esc_ovf == EXIT_UNSAT
        and out_esc_ovf.get("status") == "ESCAPE_RING_OVERFLOW"
        and export_ok
        and apply_ok
        and child_rot_ok
        and missing_fail_ok
        and side_fail_ok
        and rollback_ok
        and hardening_ok
        and v62_ok
        and v7_from_pcb_legalize_ok
        and v7_cegar_circular_hole_ok
        and v7_synthesize_hpwl_rotation_ok
        and v7_overhang_regions_rules_only_ok
        and v7_unsat_relaxation_ok
        and v7_p7b_audit_hardening_ok
    )
    _emit_report(
        {
            "self_test": "PASS" if ok else "FAIL",
            "sat_tight_rigid_rc": rc_sat,
            "v62_pin0_allfixed_heavycu_ok": v62_ok,
            "v7_from_pcb_legalize_ok": v7_from_pcb_legalize_ok,
            "v7_cegar_circular_hole_ok": v7_cegar_circular_hole_ok,
            "v7_synthesize_hpwl_rotation_ok": v7_synthesize_hpwl_rotation_ok,
            "v7_overhang_regions_rules_only_ok": v7_overhang_regions_rules_only_ok,
            "v7_unsat_relaxation_ok": v7_unsat_relaxation_ok,
            "v7_p7b_audit_hardening_ok": v7_p7b_audit_hardening_ok,
            "v7_detail": v7_detail,
            "grid_refinement_attempts": fine["grid_refinement_attempts"],
            "locked_grid_rc": rc_locked,
            "same_coord_rigid_overlap_rc": rc_bad_blk,
            "courtyard_overflow_rc": rc_ovf,
            "cutline_congestion_overflow_rc": rc_cong_fail,
            "cutline_congestion_pass_4l_rc": rc_cong_ok,
            "nan_rejected_rc": rc_nan,
            "rotated_bbox_oob_rc": rc_rot_oob,
            "escape_ring_overflow_rc": rc_esc_ovf,
            "export_poses_ok": export_ok,
            "apply_pcb_ok": apply_ok,
            "apply_child_angles_ok": child_rot_ok,
            "apply_missing_ref_fail_closed_ok": missing_fail_ok,
            "apply_side_mismatch_fail_closed_ok": side_fail_ok,
            "apply_pcb_rollback_ok": rollback_ok,
            "fixed_subgrid_20_96_rc": rc_subgrid,
            "legacy_height_rejected_rc": rc_legacy_h,
            "rib_contact_rc": rc_rib_contact,
            "example_spec_rejected_rc": ex_run.returncode,
            "hardening_ok": hardening_ok,
        },
        out,
        exit_code=EXIT_SAT if ok else EXIT_INCOMPLETE,
    )
    return 0 if ok else EXIT_INCOMPLETE


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deterministic 3-Stage EDA Placement Engine, CP-SAT Legalizer, CEGAR Verifier & Congestion Gate (v7.0.0)."
    )
    parser.add_argument("--input", type=Path, default=None, help="Path to intent.json constraint/override file")
    parser.add_argument("--from-pcb", dest="from_pcb", type=Path, default=None, help="Extract outline, keepouts, asymmetric courtyards, polygons & nets directly from .kicad_pcb")
    parser.add_argument("--mode", choices=["verify", "legalize", "synthesize", "refine"], default=None,
                        help="Placement solver mode (default: backwards-compatible solve, or legalize when --from-pcb has free parts)")
    parser.add_argument("--max-displacement-mm", dest="max_displacement_mm", type=float, default=None,
                        help="Optional global displacement cap in mm for legalize mode")
    parser.add_argument("--allow-rotate", dest="allow_rotate", action="store_true",
                        help="Allow free components to rotate {0,90,180,270} during --mode legalize (default keeps current orientation)")
    parser.add_argument("--time-budget-s", dest="time_budget_s", type=float, default=None,
                        help="Deterministic time budget in seconds for CP-SAT + LNS (default: 15.0)")
    parser.add_argument("--grid-mm", type=float, help="Discretization grid in mm (default: 0.1)")
    parser.add_argument("--timeout", type=float, default=15.0, help="Solver timeout in seconds (alias when --time-budget-s omitted)")
    parser.add_argument("--export-poses", type=Path, default=None, help="Optional output JSON path for SAT component poses")
    parser.add_argument("--apply-pcb", type=Path, default=None, help="Optional .kicad_pcb file to atomically apply SAT poses into")
    parser.add_argument("--allow-side-mismatch", action="store_true", help="Allow --apply-pcb when pose side differs from PCB layer")
    parser.add_argument("--allow-missing-refs", action="store_true", help="Allow --apply-pcb when some pose refs are absent from PCB")
    parser.add_argument("--allow-ripup-routed", dest="allow_ripup_routed", action="store_true",
                        help="Allow --apply-pcb to move footprints on an already-routed PCB containing copper (segment ...)")
    parser.add_argument("--kicad-cli", dest="kicad_cli", default=None, help="Explicit kicad-cli / kicad10-cli binary for --apply-pcb reload check")
    parser.add_argument("--skip-kicad-reload", action="store_true", help="Skip kicad-cli reload check during --apply-pcb")
    parser.add_argument("--self-test", action="store_true", help="Run built-in SAT/UNSAT/overflow/cutline/escape-ring/export/apply/v7 self-tests")
    parser.add_argument("--auto-refine-grid", action=argparse.BooleanOptionalAction, default=None,
                        help="Retry geometric UNSAT on finer grids (default on with an unlocked grid)")
    parser.add_argument("--min-grid-mm", type=float, help="Finest retry grid in mm (default 0.02)")
    parser.add_argument("--height-keepouts", type=Path, help="MCAD height-keepout JSON in KiCad coordinates")
    parser.add_argument("--out", type=Path, help="Also write the JSON report here")
    parser.add_argument("--example-spec", action="store_true", help="Print a valid example intent and exit")
    return parser.parse_args()


def _main_inner(args: argparse.Namespace) -> int:
    if args.example_spec:
        print(json.dumps({
            "_example_template": True,
            "board": {"width_mm": 65.0, "height_mm": 45.0, "origin_x_mm": 0.0, "origin_y_mm": 0.0},
            "components": [
                {"ref": "U1", "width_mm": 4.0, "depth_mm": 3.0, "mount_height_mm": 1.2, "layer": "F.Cu"}
            ],
        }))
        return EXIT_SAT
    if _load_ortools() is None and not os.environ.get("_UNSAT_PCB_REEXEC"):
        fallback = shutil.which("pcb-python")
        if fallback:
            os.execve(fallback, [fallback, *sys.argv], {**os.environ, "_UNSAT_PCB_REEXEC": "1"})

    if args.self_test:
        return run_self_test(args.out)
    if not args.input and not args.from_pcb:
        raise ValueError("--input or --from-pcb is required")
    spec_sha256: str | None = None
    pcb_sha256: str | None = None
    keepouts_sha256: str | None = None
    hk_meta: dict[str, Any] = {}
    inferred_notices: list[dict[str, Any]] = []
    try:
        if args.from_pcb:
            pcb_spec, pcb_sha256, inferred_notices = extract_spec_from_pcb(args.from_pcb)
            if args.input:
                spec_bytes = args.input.read_bytes()
                spec_sha256 = hashlib.sha256(spec_bytes).hexdigest()
                override_spec = json.loads(spec_bytes.decode("utf-8"))
                spec = merge_pcb_and_intent_specs(
                    pcb_spec,
                    override_spec,
                    allow_missing_refs=args.allow_missing_refs,
                    mode=args.mode,
                )
            else:
                spec = pcb_spec
                spec_sha256 = pcb_sha256
        else:
            spec_bytes = args.input.read_bytes()
            spec_sha256 = hashlib.sha256(spec_bytes).hexdigest()
            spec = json.loads(spec_bytes.decode("utf-8"))
        if args.height_keepouts:
            rects, hk_meta = _read_height_keepouts(args.height_keepouts)
            keepouts_sha256 = hk_meta.get("keepouts_sha256")
        else:
            rects = []
    except (ValueError, OSError) as exc:
        _emit_report(
            {"status": "VALIDATION_INCOMPLETE", "error": str(exc), "pcb_sha256": pcb_sha256, "blocking_scope": "board"},
            args.out,
            exit_code=EXIT_INCOMPLETE,
            spec_sha256=spec_sha256,
            keepouts_sha256=keepouts_sha256,
        )
        return EXIT_INCOMPLETE

    effective_mode = args.mode
    if effective_mode is None and args.from_pcb is not None:
        comps_raw = spec.get("components") if isinstance(spec, dict) else []
        has_free = any(isinstance(c, dict) and not c.get("fixed", False) for c in (comps_raw or []))
        effective_mode = "legalize" if has_free else "verify"
        if effective_mode == "verify" and args.input:
            spec = merge_pcb_and_intent_specs(
                pcb_spec,
                override_spec,
                allow_missing_refs=args.allow_missing_refs,
                mode="verify",
            )

    effective_budget = float(args.time_budget_s) if args.time_budget_s is not None else float(args.timeout)

    rc, result = solve_feasibility(
        spec,
        grid_mm=args.grid_mm,
        timeout_s=effective_budget,
        min_grid_mm=args.min_grid_mm,
        auto_refine_grid=args.auto_refine_grid,
        height_keepouts=rects,
        height_keepouts_meta=hk_meta,
        mode=effective_mode,
        max_displacement_mm=args.max_displacement_mm,
        allow_rotate=args.allow_rotate,
        pcb_sha256=pcb_sha256,
        inferred_notices=inferred_notices,
    )

    if rc == EXIT_SAT and "poses" in result:
        if args.export_poses:
            try:
                export_poses_file(args.export_poses, spec, result)
                result["exported_poses_path"] = str(args.export_poses)
            except Exception as exc:
                _emit_report(
                    {"status": "VALIDATION_INCOMPLETE", "error": f"Failed to export poses: {exc}"},
                    args.out,
                    exit_code=EXIT_INCOMPLETE,
                    spec_sha256=spec_sha256,
                    keepouts_sha256=keepouts_sha256,
                )
                return EXIT_INCOMPLETE
        if args.apply_pcb:
            fixed_refs = {
                str(c["ref"]) for c in spec.get("components", [])
                if isinstance(c, dict) and c.get("fixed") and c.get("ref")
            }
            ap_rc, ap_res = apply_poses_to_pcb(
                args.apply_pcb,
                result["poses"],
                kicad_cli_arg=args.kicad_cli,
                verify_reload=not args.skip_kicad_reload,
                allow_side_mismatch=args.allow_side_mismatch,
                allow_missing_refs=args.allow_missing_refs,
                allow_ripup_routed=args.allow_ripup_routed,
                fixed_refs=fixed_refs,
            )
            result["pcb_apply"] = ap_res
            if ap_rc != EXIT_SAT:
                result["status"] = ap_res.get("status", "VALIDATION_INCOMPLETE")
                _emit_report(
                    result,
                    args.out,
                    exit_code=ap_rc,
                    spec_sha256=spec_sha256,
                    keepouts_sha256=keepouts_sha256,
                )
                return ap_rc

    _emit_report(
        result,
        args.out,
        exit_code=rc,
        spec_sha256=spec_sha256,
        keepouts_sha256=keepouts_sha256,
    )
    return rc


def main() -> int:
    args = _parse_args()
    try:
        return _main_inner(args)
    except SystemExit:
        raise
    except Exception as exc:
        report = {"status": "ERROR", "exit_code": EXIT_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"}
        try:
            _emit_report(report, args.out)
        except OSError:
            _emit_report(report, None)
        return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

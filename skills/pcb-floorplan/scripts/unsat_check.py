#!/usr/bin/env python3
"""Deterministic CP-SAT feasibility checker, pose exporter, atomic PCB applier & cutline congestion gate (v6.2.0).

Key v5 capabilities (universal physics & EDA contracts; zero project hardcoding):
1. Pure-feasibility OR-Tools CP-SAT (`num_search_workers=1`, conservative `ceil` bounds) with exact
   `sufficient_conflict_core` on UNSAT (`SufficientAssumptionsForInfeasibility`) and optional Stage-2
   deterministic pose polish on SAT.
2. Physical body non-overlap ALWAYS enforced even inside the same `rigid_block` (`internal_clearance_mm >= 0`).
3. Clipped union-merged single-sided courtyard utilization pre-gate (`>70%` warning, `>85%` exit 3).
4. Structured pose export (`poses` dict in stdout JSON + atomic `--export-poses <poses.json>`).
5. Lossless, atomic `.kicad_pcb` footprint `(at x y rot)` rewrite (`--apply-pcb <board.kicad_pcb>`)
   with `kicad-cli`/`kicad10-cli` reload verification and automatic rollback on failure.
6. Pre-routing Cutline Routing Channel Capacity Gate (`routing_budget` in `intent.json`):
   evaluates net passable channel width across X/Y cutlines (subtracting keepouts, moats, and
   obstructing fixed/THT bodies per layer), warns at >85% utilization, and exits 3
   (`CONGESTION_CUTLINE_OVERFLOW`) at >100% with actionable stackup/geometry recommendations.

Semantic exit codes:
    0 = SAT (feasible placement coordinates returned & cutline routing capacity within budget)
    1 = TOOL_MISSING_FAIL_CLOSED (`ortools` unavailable, or `kicad-cli` missing for `--apply-pcb`)
    3 = DESIGN_VIOLATION (UNSAT, courtyard area overflow >85%, or cutline routing congestion >100%)
    4 = VALIDATION_INCOMPLETE (invalid spec, unknown ref, solver timeout, or failed PCB reload/rollback)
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
from pathlib import Path
from typing import Any


EXIT_SAT = 0
EXIT_TOOL_MISSING = 1
EXIT_UNSAT = 3
EXIT_INCOMPLETE = 4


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
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """Exact unrounded floating-point feasibility check for fixed:true components.

    Catches sub-grid overlaps (e.g. 0.04 mm rib overlap on a 0.1 mm grid) BEFORE CP-SAT
    so grid rounding can NEVER mask a real geometric violation on fixed components.
    """
    eps = 1e-9
    fixed_boxes: dict[str, dict[str, Any]] = {}
    for c in comps:
        if not c.get("fixed"):
            continue
        ref = str(c["ref"])
        fx = float(c["x_mm"])
        fy = float(c["y_mm"])
        rot_deg = float(c.get("rotation_deg", 0.0))
        eff_w, eff_h = _rotated_bbox_wh(float(c["width_mm"]), float(_footprint_depth(c)), rot_deg)
        fixed_boxes[ref] = {
            "comp": c,
            "ref": ref,
            "fx": fx,
            "fy": fy,
            "x0": fx - eff_w / 2.0,
            "y0": fy - eff_h / 2.0,
            "x1": fx + eff_w / 2.0,
            "y1": fy + eff_h / 2.0,
            "layer": str(c.get("layer", "F.Cu")),
            "tht": bool(c.get("through_hole", False)),
            "mount_h": mount_heights.get(ref),
        }

    if not fixed_boxes:
        return [], []

    core_map: dict[str, str] = {}
    violations: list[dict[str, Any]] = []

    def add_core(cid: str, reason: str) -> None:
        core_map.setdefault(cid, reason)

    bx0, by0, bx1, by1 = ox_mm, oy_mm, ox_mm + bw_mm, oy_mm + bh_mm

    # 1. Board bounds & edge constraints
    for ref, fb in fixed_boxes.items():
        c = fb["comp"]
        if fb["x0"] < bx0 - eps or fb["x1"] > bx1 + eps or fb["y0"] < by0 - eps or fb["y1"] > by1 + eps:
            add_core(f"fixed:{ref}", f"{ref} locked at ({fb['fx']}, {fb['fy']}) mm")
            add_core(f"bounds:{ref}", f"{ref} ({c['width_mm']}x{_footprint_depth(c)}mm) must lie inside board outline")
            violations.append({
                "code": "EXACT_FIXED_OUT_OF_BOUNDS",
                "ref": ref,
                "detail": f"Fixed {ref} exact rect [{fb['x0']:.4f}, {fb['y0']:.4f}, {fb['x1']:.4f}, {fb['y1']:.4f}] exceeds board [{bx0:.4f}, {by0:.4f}, {bx1:.4f}, {by1:.4f}].",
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

    # 2. Ordinary keepouts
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
        for ref, fb in fixed_boxes.items():
            if not (ko_all or fb["tht"] or _layer_matches_keepout(fb["layer"], ko_layers)):
                continue
            if fb["x1"] > kx0 + eps and fb["x0"] < kx1 - eps and fb["y1"] > ky0 + eps and fb["y0"] < ky1 - eps:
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

    # 3. Height keepouts
    for ko in height_keepouts:
        kid = str(ko["id"])
        kx0 = float(ko["x_min_mm"])
        ky0 = float(ko["y_min_mm"])
        kx1 = kx0 + float(ko["width_mm"])
        ky1 = ky0 + float(ko["height_mm"])
        max_h = float(ko["max_height_mm"])
        for ref, fb in fixed_boxes.items():
            mh = fb["mount_h"]
            if fb["layer"] not in ko["layers"] or mh is None or mh <= max_h + eps:
                continue
            if fb["x1"] > kx0 + eps and fb["x0"] < kx1 - eps and fb["y1"] > ky0 + eps and fb["y0"] < ky1 - eps:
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

    # 4. Fixed-vs-fixed pairwise overlap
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
            if (
                fa["x1"] + clr_mm > fb["x0"] + eps
                and fb["x1"] + clr_mm > fa["x0"] + eps
                and fa["y1"] + clr_mm > fb["y0"] + eps
                and fb["y1"] + clr_mm > fa["y0"] + eps
            ):
                add_core(f"fixed:{r1}", f"{r1} locked at ({fa['fx']}, {fa['fy']}) mm")
                add_core(f"fixed:{r2}", f"{r2} locked at ({fb['fx']}, {fb['fy']}) mm")
                add_core(f"overlap:{r1}:{r2}", f"{r1} and {r2} on {fa['layer']} must not physically overlap (clearance {clr_mm} mm)")
                violations.append({
                    "code": "EXACT_FIXED_COMPONENT_OVERLAP",
                    "refs": [r1, r2],
                    "clearance_mm": clr_mm,
                    "detail": f"Fixed {r1} and {r2} violate exact non-overlap (clearance {clr_mm} mm).",
                })

    # 5. Fixed-vs-fixed group L1 & rigid-block offsets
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

    board = spec["board"]
    ox = float(board.get("origin_x_mm", 0.0))
    oy = float(board.get("origin_y_mm", 0.0))
    bw = float(board["width_mm"])
    bh = float(board["height_mm"])

    # Pre-collect keepout boxes and obstructing fixed/THT/large components
    keepouts = []
    for ko in spec.get("keepouts", []):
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
        return EXIT_INCOMPLETE, {
            "error": "routing_budget declared but neither 'nets' nor 'net_crossings' produced any cutlines to evaluate (NO_CUTLINES_EVALUATED).",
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

    # Collect obstacles per layer (keepouts + other placed components)
    keepout_obs: list[tuple[float, float, float, float, set[str]]] = []
    for ko in spec.get("keepouts", []):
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
# CP-SAT Feasibility Solver + Stage-2 Deterministic Pose Polish
# ---------------------------------------------------------------------------

def solve_feasibility(
    spec: dict[str, Any],
    grid_mm: float | None = None,
    timeout_s: float = 15.0,
    *,
    min_grid_mm: float | None = None,
    auto_refine_grid: bool | None = None,
    height_keepouts: list[dict[str, Any]] | None = None,
    height_keepouts_meta: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    try:
        initial = _finite_float(0.1 if grid_mm is None else grid_mm, name="grid_mm", lo=0, strict_lo=True)
        minimum = _finite_float(0.02 if min_grid_mm is None else min_grid_mm, name="min_grid_mm", lo=0, strict_lo=True)
        if min_grid_mm is not None and minimum > initial:
            raise ValueError("min_grid_mm exceeds the initial grid.")
    except ValueError as exc:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}
    if auto_refine_grid is None:
        auto_refine_grid = grid_mm is None or min_grid_mm is not None
    grids = [initial]
    if auto_refine_grid:
        grids.extend(sorted({g for g in (0.05, 0.02, minimum) if minimum <= g < initial}, reverse=True))
    hk_list = height_keepouts or []
    attempts = []
    for grid in grids:
        rc, result = _solve_on_grid(spec, grid, timeout_s, hk_list, height_keepouts_meta=height_keepouts_meta)
        attempts.append({"grid_mm": grid, "status": result["status"]})
        if result["status"] != "UNSAT" or result.get("solver") == "exact_fixed_precheck":
            break
    result["grid_mm_used"] = 0.0 if result.get("solver") == "exact_fixed_precheck" else grid
    result["grid_refinement_attempts"] = attempts
    result["exit_code"] = rc
    return rc, result


def _solve_on_grid(
    spec: dict[str, Any],
    grid_mm: float,
    timeout_s: float,
    height_keepouts: list[dict[str, Any]],
    *,
    height_keepouts_meta: dict[str, Any] | None = None,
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

    comps = list(comps)
    spec = {**spec, "components": comps}
    side_layers = {"top": "F.Cu", "bottom": "B.Cu", "F.Cu": "F.Cu", "B.Cu": "B.Cu"}
    seen_refs: set[str] = set()
    mount_heights: dict[str, float | None] = {}
    height_unchecked_refs: list[str] = []
    try:
        default_clr_val = _finite_float(spec.get("default_clearance_mm", 0.0), name="default_clearance_mm", lo=0.0)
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
        }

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
    )
    if exact_viols:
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
        }

    scale = 1.0 / grid_mm
    ox = _mm_to_units_round(ox_mm, scale)
    oy = _mm_to_units_round(oy_mm, scale)
    bw = _mm_to_units_floor(bw_mm, scale)
    bh = _mm_to_units_floor(bh_mm, scale)
    edge_ko = _mm_to_units_ceil(edge_ko_mm, scale)
    default_clr_mm = default_clr_val

    margin = max(bw, bh, _mm_to_units_ceil(100.0, scale)) * 2
    min_x, max_x = ox - margin, ox + bw + margin
    min_y, max_y = oy - margin, oy + bh + margin

    model = cp_model.CpModel()
    assumption_meta: dict[int, dict[str, str]] = {}
    assumption_lits: list[Any] = []

    def new_assumption(cid: str, reason: str):
        lit = model.NewBoolVar(f"a__{cid}")
        model.AddAssumption(lit)
        assumption_lits.append(lit)
        assumption_meta[lit.Index()] = {"id": cid, "reason": reason}
        return lit

    x_vars: dict[str, Any] = {}
    y_vars: dict[str, Any] = {}
    left_w: dict[str, int] = {}
    right_w: dict[str, int] = {}
    bot_h: dict[str, int] = {}
    top_h: dict[str, int] = {}

    for c in comps:
        ref = str(c["ref"])
        rot_deg = float(c.get("rotation_deg", 0.0))
        eff_w, eff_h = _rotated_bbox_wh(float(c["width_mm"]), float(_footprint_depth(c)), rot_deg)
        hw = _mm_to_units_ceil(eff_w / 2.0, scale)
        hh = _mm_to_units_ceil(eff_h / 2.0, scale)
        x_vars[ref] = model.NewIntVar(min_x, max_x, f"x_{ref}")
        y_vars[ref] = model.NewIntVar(min_y, max_y, f"y_{ref}")

        if c.get("fixed"):
            fx_mm = float(c["x_mm"])
            fy_mm = float(c["y_mm"])
            fx = _mm_to_units_round(fx_mm, scale)
            fy = _mm_to_units_round(fy_mm, scale)
            # Conservatively expand fixed component quantized bounds outward (floor/ceil)
            fx0_u = _mm_to_units_floor(fx_mm - eff_w / 2.0, scale)
            fx1_u = _mm_to_units_ceil(fx_mm + eff_w / 2.0, scale)
            fy0_u = _mm_to_units_floor(fy_mm - eff_h / 2.0, scale)
            fy1_u = _mm_to_units_ceil(fy_mm + eff_h / 2.0, scale)
            left_w[ref] = max(0, fx - fx0_u)
            right_w[ref] = max(0, fx1_u - fx)
            bot_h[ref] = max(0, fy - fy0_u)
            top_h[ref] = max(0, fy1_u - fy)
            a_fix = new_assumption(f"fixed:{ref}", f"{ref} locked at ({c['x_mm']}, {c['y_mm']}) mm")
            model.Add(x_vars[ref] == fx).OnlyEnforceIf(a_fix)
            model.Add(y_vars[ref] == fy).OnlyEnforceIf(a_fix)
        else:
            left_w[ref] = hw
            right_w[ref] = hw
            bot_h[ref] = hh
            top_h[ref] = hh

        a_bounds = new_assumption(
            f"bounds:{ref}",
            f"{ref} ({c['width_mm']}x{_footprint_depth(c)}mm) must lie inside board outline",
        )
        eff_ko = 0 if (c.get("edge") or c.get("fixed")) else edge_ko
        model.Add(x_vars[ref] - left_w[ref] >= ox + eff_ko).OnlyEnforceIf(a_bounds)
        model.Add(x_vars[ref] + right_w[ref] <= ox + bw - eff_ko).OnlyEnforceIf(a_bounds)
        model.Add(y_vars[ref] - bot_h[ref] >= oy + eff_ko).OnlyEnforceIf(a_bounds)
        model.Add(y_vars[ref] + top_h[ref] <= oy + bh - eff_ko).OnlyEnforceIf(a_bounds)

        edge = c.get("edge")
        if edge:
            em = _mm_to_units_ceil(float(c.get("edge_margin_mm", 0.0)), scale)
            a_edge = new_assumption(f"edge:{ref}:{edge}", f"{ref} must sit on {edge} edge")
            if edge == "left":
                model.Add(x_vars[ref] - left_w[ref] == ox + em).OnlyEnforceIf(a_edge)
            elif edge == "right":
                model.Add(x_vars[ref] + right_w[ref] == ox + bw - em).OnlyEnforceIf(a_edge)
            elif edge == "bottom":
                model.Add(y_vars[ref] - bot_h[ref] == oy + em).OnlyEnforceIf(a_edge)
            elif edge == "top":
                model.Add(y_vars[ref] + top_h[ref] == oy + bh - em).OnlyEnforceIf(a_edge)

    # Keepout constraints
    for ko in spec.get("keepouts", []):
        kid = str(ko["id"])
        kx0 = _mm_to_units_floor(float(ko["x_min_mm"]), scale)
        ky0 = _mm_to_units_floor(float(ko["y_min_mm"]), scale)
        kx1 = _mm_to_units_ceil(float(ko["x_min_mm"]) + float(ko["width_mm"]), scale)
        ky1 = _mm_to_units_ceil(float(ko["y_min_mm"]) + float(ko["height_mm"]), scale)
        ko_layers = _normalize_layer_list(ko.get("layers"), ["F.Cu", "B.Cu"])
        ko_all = bool(ko.get("all_layers", False))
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
            model.Add(x_vars[ref] + right_w[ref] <= kx0).OnlyEnforceIf(left)
            model.Add(x_vars[ref] - left_w[ref] >= kx1).OnlyEnforceIf(right)
            model.Add(y_vars[ref] + top_h[ref] <= ky0).OnlyEnforceIf(below)
            model.Add(y_vars[ref] - bot_h[ref] >= ky1).OnlyEnforceIf(above)
            model.AddBoolOr([left, right, below, above]).OnlyEnforceIf(a_ko)

    # Rectangles may overlap each other and low parts may occupy the entire region.
    # Each independent two-box constraint applies to one over-height part on one side.
    for ko in height_keepouts:
        kx = _mm_to_units_floor(ko["x_min_mm"], scale)
        ky = _mm_to_units_floor(ko["y_min_mm"], scale)
        kw = _mm_to_units_ceil(ko["x_min_mm"] + ko["width_mm"], scale) - kx
        kh = _mm_to_units_ceil(ko["y_min_mm"] + ko["height_mm"], scale) - ky
        kid = ko["id"]
        rib_x = model.new_fixed_size_interval_var(kx, kw, f"rib_x_{kid}")
        rib_y = model.new_fixed_size_interval_var(ky, kh, f"rib_y_{kid}")
        for c in comps:
            ref = str(c["ref"])
            mh = mount_heights.get(ref)
            if c.get("layer", "F.Cu") not in ko["layers"] or mh is None:
                continue
            if mh <= ko["max_height_mm"]:
                continue
            active = new_assumption(f"height_keepout:{ref}:{kid}", f"{ref} ({mh:g} mm) exceeds {kid}'s {ko['max_height_mm']:g} mm limit")
            part_x = model.new_optional_fixed_size_interval_var(
                x_vars[ref] - left_w[ref], left_w[ref] + right_w[ref], active, f"height_x_{ref}_{kid}")
            part_y = model.new_optional_fixed_size_interval_var(
                y_vars[ref] - bot_h[ref], bot_h[ref] + top_h[ref], active, f"height_y_{ref}_{kid}")
            model.AddNoOverlap2D([part_x, rib_x], [part_y, rib_y])

    intra_block_clr: dict[tuple[str, str], float] = {}
    for blk in spec.get("rigid_blocks", []):
        int_clr = max(0.0, float(blk.get("internal_clearance_mm", 0.0)))
        block_refs = [str(blk["anchor"])] + [str(m["ref"]) for m in blk.get("members", [])]
        for i in range(len(block_refs)):
            for j in range(i + 1, len(block_refs)):
                a, b = sorted((block_refs[i], block_refs[j]))
                intra_block_clr[(a, b)] = int_clr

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
            pair_key = (r1, r2) if r1 < r2 else (r2, r1)
            if pair_key in intra_block_clr:
                clr_mm = intra_block_clr[pair_key]
            else:
                clr_mm = max(
                    float(comps[i].get("clearance_mm", default_clr_mm)),
                    float(comps[j].get("clearance_mm", default_clr_mm)),
                )
            clr = _mm_to_units_ceil(clr_mm, scale)
            a_ov = new_assumption(
                f"overlap:{r1}:{r2}",
                f"{r1} and {r2} on {l1} must not physically overlap (clearance {clr_mm} mm)",
            )
            left = model.NewBoolVar(f"ov_l_{r1}_{r2}")
            right = model.NewBoolVar(f"ov_r_{r1}_{r2}")
            below = model.NewBoolVar(f"ov_b_{r1}_{r2}")
            above = model.NewBoolVar(f"ov_a_{r1}_{r2}")
            model.Add(x_vars[r1] + right_w[r1] + clr <= x_vars[r2] - left_w[r2]).OnlyEnforceIf(left)
            model.Add(x_vars[r2] + right_w[r2] + clr <= x_vars[r1] - left_w[r1]).OnlyEnforceIf(right)
            model.Add(y_vars[r1] + top_h[r1] + clr <= y_vars[r2] - bot_h[r2]).OnlyEnforceIf(below)
            model.Add(y_vars[r2] + top_h[r2] + clr <= y_vars[r1] - bot_h[r1]).OnlyEnforceIf(above)
            model.AddBoolOr([left, right, below, above]).OnlyEnforceIf(a_ov)

    group_dist_terms: list[Any] = []
    for grp in spec.get("groups", []):
        gid = str(grp["id"])
        members = [str(m) for m in grp.get("members", [])]
        max_d_mm = float(grp.get("max_l1_dist_mm", grp.get("max_center_dist_mm", 10.0)))
        max_d = _mm_to_units_floor(max_d_mm, scale)
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                r1, r2 = members[i], members[j]
                a_grp = new_assumption(
                    f"group_max_l1:{gid}:{r1}:{r2}",
                    f"Group {gid}: Manhattan center distance({r1}, {r2}) <= {max_d_mm} mm",
                )
                dx = model.NewIntVar(0, max_x - min_x, f"dx_{gid}_{r1}_{r2}")
                dy = model.NewIntVar(0, max_y - min_y, f"dy_{gid}_{r1}_{r2}")
                model.AddAbsEquality(dx, x_vars[r1] - x_vars[r2])
                model.AddAbsEquality(dy, y_vars[r1] - y_vars[r2])
                model.Add(dx + dy <= max_d).OnlyEnforceIf(a_grp)
                group_dist_terms.append(dx + dy)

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
            model.Add(x_vars[ref] == x_vars[anchor] + dx_u).OnlyEnforceIf(a_rig)
            model.Add(y_vars[ref] == y_vars[anchor] + dy_u).OnlyEnforceIf(a_rig)

    # Stage 1: Pure feasibility solve (NO objective -> exact sufficient UNSAT conflict core!)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = float(timeout_s)
    solver.parameters.random_seed = 42

    status = solver.Solve(model)
    wall_s = float(solver.WallTime())

    if status == cp_model.INFEASIBLE:
        core_indices = list(solver.SufficientAssumptionsForInfeasibility())
        core = [
            assumption_meta.get(idx, {"id": f"unknown:{idx}", "reason": "unknown assumption"})
            for idx in core_indices
        ]
        return EXIT_UNSAT, {
            "status": "UNSAT",
            "exit_code": EXIT_UNSAT,
            "solver": "ortools_cpsat",
            "grid_mm": grid_mm,
            "wall_time_s": round(wall_s, 4),
            "density": density_info,
            "height_unchecked_refs": sorted(height_unchecked_refs),
            "sufficient_conflict_core": core,
            "conflict_core": core,
        }

    if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "solver": "ortools_cpsat",
            "solver_status": solver.StatusName(status),
            "height_unchecked_refs": sorted(height_unchecked_refs),
        }

    # Capture Stage-1 guaranteed feasible solution
    solved_xy: dict[str, tuple[int, int]] = {
        str(c["ref"]): (solver.Value(x_vars[str(c["ref"])]), solver.Value(y_vars[str(c["ref"])]))
        for c in comps
    }

    # Stage 2 (post-SAT polish): tighten group/anchor proximity & center unconstrained parts deterministically
    polish_budget = min(2.0, max(0.25, float(timeout_s) - wall_s))
    if polish_budget >= 0.25 and len(comps) <= 120:
        model.ClearAssumptions()
        for lit in assumption_lits:
            model.Add(lit == 1)
        obj_terms: list[Any] = [4 * t for t in group_dist_terms]
        cx_board = ox + bw // 2
        cy_board = oy + bh // 2
        for c in comps:
            if c.get("fixed") or c.get("edge"):
                continue
            ref = str(c["ref"])
            dx_c = model.NewIntVar(0, max_x - min_x, f"pol_dx_{ref}")
            dy_c = model.NewIntVar(0, max_y - min_y, f"pol_dy_{ref}")
            model.AddAbsEquality(dx_c, x_vars[ref] - cx_board)
            model.AddAbsEquality(dy_c, y_vars[ref] - cy_board)
            obj_terms.append(dx_c + dy_c)
        if obj_terms:
            for ref, (sx, sy) in solved_xy.items():
                model.AddHint(x_vars[ref], sx)
                model.AddHint(y_vars[ref], sy)
            model.Minimize(sum(obj_terms))
            pol_solver = cp_model.CpSolver()
            pol_solver.parameters.num_search_workers = 1
            pol_solver.parameters.max_time_in_seconds = polish_budget
            pol_solver.parameters.random_seed = 42
            pol_status = pol_solver.Solve(model)
            wall_s += float(pol_solver.WallTime())
            if pol_status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
                solved_xy = {
                    str(c["ref"]): (pol_solver.Value(x_vars[str(c["ref"])]), pol_solver.Value(y_vars[str(c["ref"])]))
                    for c in comps
                }

    placements: list[dict[str, Any]] = []
    poses: dict[str, dict[str, Any]] = {}
    for c in comps:
        ref = str(c["ref"])
        layer = str(c.get("layer", "F.Cu"))
        side = "bottom" if layer.startswith("B.") else "top"
        rot_deg = float(c.get("rotation_deg", 0.0))
        is_fixed = bool(c.get("fixed", False))
        # Preserve exact unrounded coordinates for fixed components!
        xm = float(c["x_mm"]) if is_fixed else _units_to_mm(solved_xy[ref][0], scale)
        ym = float(c["y_mm"]) if is_fixed else _units_to_mm(solved_xy[ref][1], scale)
        placements.append(
            {
                "ref": ref,
                "layer": layer,
                "side": side,
                "x_mm": xm,
                "y_mm": ym,
                "rotation_deg": rot_deg,
                "fixed": is_fixed,
            }
        )
        poses[ref] = {
            "x_mm": xm,
            "y_mm": ym,
            "rotation_deg": rot_deg,
            "side": side,
            "fixed": is_fixed,
        }

    # Pre-routing Cutline Routing Channel Capacity Gate (when routing_budget is provided)
    cut_rc, cut_report = evaluate_cutline_capacity(spec, poses)
    if cut_rc == EXIT_INCOMPLETE:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "solver": "cutline_capacity_gate",
            "height_unchecked_refs": sorted(height_unchecked_refs),
            "error": (cut_report or {}).get("error", "Invalid routing_budget"),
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
        }
        if cut_report is not None:
            res_esc["cutline_capacity"] = cut_report
        return EXIT_UNSAT, res_esc

    heavy_cu_warnings = _evaluate_heavy_copper_fine_pitch_warnings(spec)
    all_fixed_verify_only = len(comps) >= 5 and all(bool(c.get("fixed", False)) for c in comps)
    notices: list[dict[str, Any]] = []
    if all_fixed_verify_only:
        notices.append({
            "code": "SOLVER_VERIFY_ONLY_ALL_FIXED",
            "severity": "info",
            "fixed_count": len(comps),
            "message": (
                f"All {len(comps)} components have fixed: true; solver ran in verification-only mode "
                "(no movable placement degrees of freedom)."
            ),
        })

    res: dict[str, Any] = {
        "status": "SAT",
        "exit_code": EXIT_SAT,
        "solver": "ortools_cpsat",
        "solver_mode": "verify_only_all_fixed" if all_fixed_verify_only else "solve",
        "grid_mm": grid_mm,
        "wall_time_s": round(wall_s, 4),
        "density": density_info,
        "height_unchecked_refs": sorted(height_unchecked_refs),
        "escape_ring_capacity": esc_report,
        "heavy_copper_escape_warnings": heavy_cu_warnings,
        "notices": notices,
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


def _parse_footprint_header_fields(
    fp_text: str,
) -> tuple[str, tuple[int, int] | None, str, float, list[tuple[int, int]]]:
    """Return (ref, direct_child_at_span, layer_str, old_rot_deg, child_elem_at_spans_relative).

    `child_elem_at_spans_relative` collects `(start, end)` byte spans of `(at ...)` inside every
    direct child `(pad ...)`, `(property ...)`, and `(fp_text ...)` so board-absolute KiCad 9/10
    child angles can be rotated cleanly by `(new_rot - old_rot) % 360` when parent rotation changes.
    """
    n = len(fp_text)
    depth = 0
    in_str = False
    esc = False
    child_start: int | None = None
    ref = ""
    at_span: tuple[int, int] | None = None
    layer_str = "F.Cu"
    old_rot_deg = 0.0
    child_at_spans: list[tuple[int, int]] = []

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
                        if m_at and m_at.group(3) is not None:
                            old_rot_deg = float(m_at.group(3))
                    elif re.match(r'^\(layer\s', sub):
                        m_l = re.match(r'\(layer\s+"?([^"\s\)]+)"?\)', sub)
                        if m_l:
                            layer_str = m_l.group(1)
                    elif re.match(r'^\(property\s', sub):
                        m_r = re.match(r'\(property\s+"Reference"\s+"([^"]*)"', sub, re.DOTALL)
                        if m_r:
                            ref = m_r.group(1)
                        c_at = _find_direct_child_at_span(sub)
                        if c_at is not None:
                            child_at_spans.append((child_start + c_at[0], child_start + c_at[1]))
                    elif re.match(r'^\(fp_text\s', sub):
                        if not ref:
                            m_r = re.match(r'\(fp_text\s+reference\s+"?([^"\s\)]+)"?', sub, re.DOTALL)
                            if m_r:
                                ref = m_r.group(1)
                        c_at = _find_direct_child_at_span(sub)
                        if c_at is not None:
                            child_at_spans.append((child_start + c_at[0], child_start + c_at[1]))
                    elif re.match(r'^\(pad\s', sub):
                        c_at = _find_direct_child_at_span(sub)
                        if c_at is not None:
                            child_at_spans.append((child_start + c_at[0], child_start + c_at[1]))
                    child_start = None
                depth -= 1
        i += 1
    return ref, at_span, layer_str, old_rot_deg, child_at_spans


def _rewrite_child_at_angle(at_clause: str, delta_deg: float) -> str | None:
    """Update board-absolute angle of a child (at x y [angle] [unlocked]) clause by delta_deg."""
    m = _AT_CLAUSE_RE.match(at_clause)
    if not m:
        return None
    x_s, y_s = m.group(1), m.group(2)
    old_a = float(m.group(3)) if m.group(3) is not None else 0.0
    unlocked = m.group(4) or ""
    new_a = (old_a + delta_deg) % 360.0
    if abs(new_a - 360.0) < 1e-6 or abs(new_a) < 1e-6:
        new_a = 0.0
    return f"(at {x_s} {y_s} {_fmt_num(new_a)}{unlocked})"


def apply_poses_to_pcb(
    pcb_path: Path,
    poses: dict[str, dict[str, Any]],
    kicad_cli_arg: str | None = None,
    verify_reload: bool = True,
    allow_side_mismatch: bool = False,
    allow_missing_refs: bool = False,
    fixed_refs: set[str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Atomically rewrite movable target footprint (at x y rot) coordinates AND child absolute angles in pcb_path.

    Components marked `fixed: true` (in `poses[ref]` or `fixed_refs`) are NEVER moved during `--apply-pcb`.
    """
    if not pcb_path.is_file():
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"PCB file not found: {pcb_path}"}

    kicad_cli = _resolve_kicad_cli(kicad_cli_arg) if verify_reload else None
    if verify_reload and not kicad_cli:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "error": "kicad-cli / kicad10-cli not found for --apply-pcb reload verification (pass --skip-kicad-reload to bypass).",
        }

    orig_bytes = pcb_path.read_bytes()
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()
    orig_mode = pcb_path.stat().st_mode
    text = orig_bytes.decode("utf-8", errors="replace")

    if "(kicad_pcb" not in text:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"File is not a valid KiCad PCB: {pcb_path}"}

    fp_spans, balanced = _find_top_level_footprint_spans(text)
    if not balanced:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": f"Unbalanced S-expression parentheses or unterminated string in PCB file: {pcb_path}",
        }

    fixed_set = set(fixed_refs or ()) | {r for r, p in poses.items() if isinstance(p, dict) and p.get("fixed")}
    replacements: list[tuple[int, int, str]] = []
    applied_refs: list[str] = []
    skipped_fixed_refs: list[str] = []
    side_mismatches: list[str] = []
    child_angles_updated = 0

    for fp_s, fp_e in fp_spans:
        fp_chunk = text[fp_s:fp_e]
        ref, rel_at, cur_layer, old_rot, child_at_spans = _parse_footprint_header_fields(fp_chunk)
        if not ref or ref not in poses or rel_at is None:
            continue
        if ref in fixed_set:
            skipped_fixed_refs.append(ref)
            continue
        p = poses[ref]
        px = _finite_float(p.get("x_mm"), name=f"poses.{ref}.x_mm")
        py = _finite_float(p.get("y_mm"), name=f"poses.{ref}.y_mm")
        new_rot = _finite_float(p.get("rotation_deg", 0.0), name=f"poses.{ref}.rotation_deg") % 360.0
        if abs(new_rot - 360.0) < 1e-6 or abs(new_rot) < 1e-6:
            new_rot = 0.0

        cur_side = "bottom" if cur_layer.startswith("B.") else "top"
        want_side = str(p.get("side", "top")).lower()
        if cur_side != want_side:
            side_mismatches.append(
                f"Footprint {ref} is on {cur_side} ({cur_layer}) while pose requested {want_side}."
            )

        new_at = f"(at {_fmt_num(px)} {_fmt_num(py)} {_fmt_num(new_rot)})"
        replacements.append((fp_s + rel_at[0], fp_s + rel_at[1], new_at))

        # KiCad 9/10 child pad/property/fp_text angles are board-absolute: rotate by delta!
        delta = (new_rot - (old_rot % 360.0)) % 360.0
        if abs(delta) > 1e-6 and abs(delta - 360.0) > 1e-6:
            for cs, ce in child_at_spans:
                old_clause = fp_chunk[cs:ce]
                rewritten = _rewrite_child_at_angle(old_clause, delta)
                if rewritten is not None and rewritten != old_clause:
                    replacements.append((fp_s + cs, fp_s + ce, rewritten))
                    child_angles_updated += 1

        applied_refs.append(ref)

    missing_in_pcb = sorted(set(poses.keys()) - set(applied_refs) - set(skipped_fixed_refs))

    # Fail closed on side mismatch or missing footprint refs BEFORE touching pcb_path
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

    # Reload verification inside an isolated temp copy BEFORE touching pcb_path (never leaks .kicad_prl!)
    if verify_reload and kicad_cli:
        with tempfile.TemporaryDirectory(prefix="unsat_reload_") as td:
            tdir = Path(td)
            test_pcb = tdir / pcb_path.name
            test_pcb.write_text(new_text, encoding="utf-8")
            for ext in (".kicad_pro", ".kicad_dru"):
                sib = pcb_path.with_suffix(ext)
                if sib.is_file():
                    shutil.copy2(sib, tdir / sib.name)
            env = dict(os.environ)
            env["LC_ALL"] = "C"
            try:
                proc = subprocess.run(
                    [kicad_cli, "pcb", "drc", "--format", "json", "--output", "reload_drc.json", pcb_path.name],
                    cwd=str(tdir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=60,
                )
            except subprocess.TimeoutExpired:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "rolled_back": True,
                    "original_sha256": orig_sha,
                    "error": "kicad-cli reload verification timed out; original PCB untouched.",
                }
            if proc.returncode != 0 or not (tdir / "reload_drc.json").is_file():
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "rolled_back": True,
                    "original_sha256": orig_sha,
                    "error": f"kicad-cli failed to reload updated PCB (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:300]}",
                }

    # Atomic replace preserving file mode (original file stays intact on any write error!)
    fd, tmp_name = tempfile.mkstemp(prefix=".unsat_apply_", suffix=".kicad_pcb", dir=str(pcb_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new_text)
        os.chmod(tmp_name, orig_mode)
        os.replace(tmp_name, pcb_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)

    new_sha = hashlib.sha256(pcb_path.read_bytes()).hexdigest()
    return EXIT_SAT, {
        "status": "APPLIED",
        "pcb": str(pcb_path),
        "kicad_reload_verified": bool(verify_reload),
        "rolled_back": False,
        "applied_count": len(applied_refs),
        "applied_refs": sorted(applied_refs),
        "skipped_fixed_refs": sorted(skipped_fixed_refs),
        "child_angles_updated": child_angles_updated,
        "missing_refs_in_pcb": missing_in_pcb,
        "side_warnings": side_mismatches,
        "original_sha256": orig_sha,
        "new_sha256": new_sha,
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
    )
    _emit_report(
        {
            "self_test": "PASS" if ok else "FAIL",
            "sat_tight_rigid_rc": rc_sat,
            "v62_pin0_allfixed_heavycu_ok": v62_ok,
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
        description="OR-Tools CP-SAT feasibility, pose exporter, atomic PCB applier, cutline & escape-ring gate (v6.2.0)."
    )
    parser.add_argument("--input", type=Path, help="Path to intent.json constraint file")
    parser.add_argument("--grid-mm", type=float, help="Discretization grid in mm (default: 0.1)")
    parser.add_argument("--timeout", type=float, default=15.0, help="Solver timeout in seconds")
    parser.add_argument("--export-poses", type=Path, default=None, help="Optional output JSON path for SAT component poses")
    parser.add_argument("--apply-pcb", type=Path, default=None, help="Optional .kicad_pcb file to atomically apply SAT poses into")
    parser.add_argument("--allow-side-mismatch", action="store_true", help="Allow --apply-pcb when pose side differs from PCB layer")
    parser.add_argument("--allow-missing-refs", action="store_true", help="Allow --apply-pcb when some pose refs are absent from PCB")
    parser.add_argument("--kicad-cli", dest="kicad_cli", default=None, help="Explicit kicad-cli / kicad10-cli binary for --apply-pcb reload check")
    parser.add_argument("--skip-kicad-reload", action="store_true", help="Skip kicad-cli reload check during --apply-pcb")
    parser.add_argument("--self-test", action="store_true", help="Run built-in SAT/UNSAT/overflow/cutline/escape-ring/export/apply self-tests")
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
    if not args.input:
        raise ValueError("--input is required")
    spec_sha256: str | None = None
    keepouts_sha256: str | None = None
    hk_meta: dict[str, Any] = {}
    try:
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
            {"status": "VALIDATION_INCOMPLETE", "error": str(exc)},
            args.out,
            exit_code=EXIT_INCOMPLETE,
            spec_sha256=spec_sha256,
            keepouts_sha256=keepouts_sha256,
        )
        return EXIT_INCOMPLETE

    rc, result = solve_feasibility(
        spec,
        grid_mm=args.grid_mm,
        timeout_s=args.timeout,
        min_grid_mm=args.min_grid_mm,
        auto_refine_grid=args.auto_refine_grid,
        height_keepouts=rects,
        height_keepouts_meta=hk_meta,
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

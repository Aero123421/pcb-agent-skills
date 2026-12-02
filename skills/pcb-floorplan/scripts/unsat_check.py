#!/usr/bin/env python3
"""Deterministic CP-SAT feasibility checker, pose exporter, atomic PCB applier & cutline congestion gate (v5.0.0).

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


def _mm_to_units_floor(val_mm: float, scale: int) -> int:
    return int(math.floor(val_mm * scale + 1e-9))


def _mm_to_units_ceil(val_mm: float, scale: int) -> int:
    return int(math.ceil(val_mm * scale - 1e-9))


def _mm_to_units_round(val_mm: float, scale: int) -> int:
    return int(round(val_mm * scale))


def _units_to_mm(val_u: int, scale: int) -> float:
    return round(val_u / scale, 4)


def _fmt_num(val: float) -> str:
    s = f"{val:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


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
    for ko in spec.get("keepouts", []):
        kx0 = float(ko["x_min_mm"])
        ky0 = float(ko["y_min_mm"])
        kw = float(ko["width_mm"])
        kh = float(ko["height_mm"])
        if kw <= 0.0 or kh <= 0.0:
            continue
        rect = (kx0, ky0, kx0 + kw, ky0 + kh)
        for lay in ko.get("layers", ["F.Cu", "B.Cu"]):
            keepout_rects_by_layer.setdefault(str(lay), []).append(rect)

    comp_area_by_layer: dict[str, float] = {}
    for c in spec.get("components", []):
        lay = str(c.get("layer", "F.Cu"))
        cw = float(c.get("courtyard_width_mm", c["width_mm"]))
        ch = float(c.get("courtyard_height_mm", c["height_mm"]))
        comp_area_by_layer[lay] = comp_area_by_layer.get(lay, 0.0) + cw * ch

    report: dict[str, Any] = {}
    overflow = False
    warnings: list[str] = []
    for lay, used in comp_area_by_layer.items():
        ko_union_area = _union_clipped_rect_area(keepout_rects_by_layer.get(lay, []), usable_box)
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
        warn_thr = float(rb.get("warn_utilization", 0.85))
        fail_thr = float(rb.get("fail_utilization", 1.00))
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
        cw = float(c["width_mm"])
        ch = float(c["height_mm"])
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


# ---------------------------------------------------------------------------
# CP-SAT Feasibility Solver + Stage-2 Deterministic Pose Polish
# ---------------------------------------------------------------------------

def solve_feasibility(
    spec: dict[str, Any],
    grid_mm: float = 0.1,
    timeout_s: float = 15.0,
) -> tuple[int, dict[str, Any]]:
    cp_model = _load_ortools()
    if cp_model is None:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "solver": "ortools_cpsat",
            "error": "ortools is not installed in the active Python environment. Use `pcb-python`.",
        }

    board = spec.get("board")
    if not isinstance(board, dict) or float(board.get("width_mm", 0)) <= 0 or float(board.get("height_mm", 0)) <= 0:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Valid positive board width_mm/height_mm required."}

    comps = spec.get("components", [])
    if not comps:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "components list is empty."}

    seen_refs: set[str] = set()
    default_clr_val = float(spec.get("default_clearance_mm", 0.0))
    if not math.isfinite(default_clr_val) or default_clr_val < 0.0:
        return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"Invalid default_clearance_mm={default_clr_val}"}
    for c in comps:
        ref = str(c.get("ref") or "").strip()
        if not ref:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": "Component entry missing 'ref'."}
        if ref in seen_refs:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"Duplicate component ref '{ref}'."}
        seen_refs.add(ref)
        cw_v, ch_v = float(c.get("width_mm", 0)), float(c.get("height_mm", 0))
        if not (math.isfinite(cw_v) and math.isfinite(ch_v) and cw_v > 0 and ch_v > 0):
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"Invalid width/height on {ref}."}
        clr_c = float(c.get("clearance_mm", default_clr_val))
        if not (math.isfinite(clr_c) and clr_c >= 0.0):
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"Invalid clearance_mm={clr_c} on {ref}."}
        edge_v = c.get("edge")
        if edge_v is not None and edge_v not in ("left", "right", "top", "bottom"):
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "error": f"Unknown edge '{edge_v}' on {ref}."}

    comp_refs = seen_refs
    for grp in spec.get("groups", []):
        for m in grp.get("members", []):
            if str(m) not in comp_refs:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "error": f"Group '{grp.get('id')}' references unknown component '{m}'.",
                }
    for blk in spec.get("rigid_blocks", []):
        if str(blk.get("anchor")) not in comp_refs:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "error": f"Rigid block '{blk.get('id')}' references unknown anchor '{blk.get('anchor')}'.",
            }
        for m in blk.get("members", []):
            if str(m.get("ref")) not in comp_refs:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "error": f"Rigid block '{blk.get('id')}' references unknown member '{m.get('ref')}'.",
                }

    # Courtyard density pre-gate
    density_ok, density_info = check_courtyard_utilization(spec)
    if not density_ok and not spec.get("allow_high_density_override", False):
        return EXIT_UNSAT, {
            "status": "SINGLE_SIDE_AREA_OVERFLOW",
            "solver": "courtyard_pregate",
            "density": density_info,
        }

    scale = max(1, int(round(1.0 / grid_mm)))
    ox = _mm_to_units_round(float(board.get("origin_x_mm", 0.0)), scale)
    oy = _mm_to_units_round(float(board.get("origin_y_mm", 0.0)), scale)
    bw = _mm_to_units_floor(float(board["width_mm"]), scale)
    bh = _mm_to_units_floor(float(board["height_mm"]), scale)
    edge_ko = _mm_to_units_ceil(max(0.0, float(board.get("edge_keepout_mm", 0.0))), scale)
    default_clr_mm = float(spec.get("default_clearance_mm", 0.0))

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
    half_w: dict[str, int] = {}
    half_h: dict[str, int] = {}

    for c in comps:
        ref = str(c["ref"])
        hw = _mm_to_units_ceil(float(c["width_mm"]) / 2.0, scale)
        hh = _mm_to_units_ceil(float(c["height_mm"]) / 2.0, scale)
        half_w[ref] = hw
        half_h[ref] = hh
        x_vars[ref] = model.NewIntVar(min_x, max_x, f"x_{ref}")
        y_vars[ref] = model.NewIntVar(min_y, max_y, f"y_{ref}")

        a_bounds = new_assumption(
            f"bounds:{ref}",
            f"{ref} ({c['width_mm']}x{c['height_mm']}mm) must lie inside board outline",
        )
        eff_ko = 0 if (c.get("edge") or c.get("fixed")) else edge_ko
        model.Add(x_vars[ref] - hw >= ox + eff_ko).OnlyEnforceIf(a_bounds)
        model.Add(x_vars[ref] + hw <= ox + bw - eff_ko).OnlyEnforceIf(a_bounds)
        model.Add(y_vars[ref] - hh >= oy + eff_ko).OnlyEnforceIf(a_bounds)
        model.Add(y_vars[ref] + hh <= oy + bh - eff_ko).OnlyEnforceIf(a_bounds)

        if c.get("fixed"):
            fx = _mm_to_units_round(float(c["x_mm"]), scale)
            fy = _mm_to_units_round(float(c["y_mm"]), scale)
            a_fix = new_assumption(f"fixed:{ref}", f"{ref} locked at ({c['x_mm']}, {c['y_mm']}) mm")
            model.Add(x_vars[ref] == fx).OnlyEnforceIf(a_fix)
            model.Add(y_vars[ref] == fy).OnlyEnforceIf(a_fix)

        edge = c.get("edge")
        if edge:
            em = _mm_to_units_ceil(float(c.get("edge_margin_mm", 0.0)), scale)
            a_edge = new_assumption(f"edge:{ref}:{edge}", f"{ref} must sit on {edge} edge")
            if edge == "left":
                model.Add(x_vars[ref] - hw == ox + em).OnlyEnforceIf(a_edge)
            elif edge == "right":
                model.Add(x_vars[ref] + hw == ox + bw - em).OnlyEnforceIf(a_edge)
            elif edge == "bottom":
                model.Add(y_vars[ref] - hh == oy + em).OnlyEnforceIf(a_edge)
            elif edge == "top":
                model.Add(y_vars[ref] + hh == oy + bh - em).OnlyEnforceIf(a_edge)

    # Keepout constraints
    for ko in spec.get("keepouts", []):
        kid = str(ko["id"])
        kx0 = _mm_to_units_floor(float(ko["x_min_mm"]), scale)
        ky0 = _mm_to_units_floor(float(ko["y_min_mm"]), scale)
        kx1 = _mm_to_units_ceil(float(ko["x_min_mm"]) + float(ko["width_mm"]), scale)
        ky1 = _mm_to_units_ceil(float(ko["y_min_mm"]) + float(ko["height_mm"]), scale)
        ko_layers = set(ko.get("layers", ["F.Cu", "B.Cu"]))
        for c in comps:
            ref = str(c["ref"])
            layer = str(c.get("layer", "F.Cu"))
            if layer not in ko_layers and "ALL" not in ko_layers:
                continue
            a_ko = new_assumption(f"keepout:{ref}:{kid}", f"{ref} ({layer}) must not enter keepout {kid}")
            left = model.NewBoolVar(f"ko_l_{ref}_{kid}")
            right = model.NewBoolVar(f"ko_r_{ref}_{kid}")
            below = model.NewBoolVar(f"ko_b_{ref}_{kid}")
            above = model.NewBoolVar(f"ko_a_{ref}_{kid}")
            model.Add(x_vars[ref] + half_w[ref] <= kx0).OnlyEnforceIf(left)
            model.Add(x_vars[ref] - half_w[ref] >= kx1).OnlyEnforceIf(right)
            model.Add(y_vars[ref] + half_h[ref] <= ky0).OnlyEnforceIf(below)
            model.Add(y_vars[ref] - half_h[ref] >= ky1).OnlyEnforceIf(above)
            model.AddBoolOr([left, right, below, above]).OnlyEnforceIf(a_ko)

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
        for j in range(i + 1, n):
            r2 = str(comps[j]["ref"])
            l2 = str(comps[j].get("layer", "F.Cu"))
            if l1 != l2:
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
            model.Add(x_vars[r1] + half_w[r1] + clr <= x_vars[r2] - half_w[r2]).OnlyEnforceIf(left)
            model.Add(x_vars[r2] + half_w[r2] + clr <= x_vars[r1] - half_w[r1]).OnlyEnforceIf(right)
            model.Add(y_vars[r1] + half_h[r1] + clr <= y_vars[r2] - half_h[r2]).OnlyEnforceIf(below)
            model.Add(y_vars[r2] + half_h[r2] + clr <= y_vars[r1] - half_h[r1]).OnlyEnforceIf(above)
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
            "solver": "ortools_cpsat",
            "grid_mm": grid_mm,
            "wall_time_s": round(wall_s, 4),
            "density": density_info,
            "sufficient_conflict_core": core,
            "conflict_core": core,
        }

    if status not in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "solver": "ortools_cpsat",
            "solver_status": solver.StatusName(status),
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
        xm = _units_to_mm(solved_xy[ref][0], scale)
        ym = _units_to_mm(solved_xy[ref][1], scale)
        placements.append(
            {
                "ref": ref,
                "layer": layer,
                "side": side,
                "x_mm": xm,
                "y_mm": ym,
                "rotation_deg": rot_deg,
            }
        )
        poses[ref] = {
            "x_mm": xm,
            "y_mm": ym,
            "rotation_deg": rot_deg,
            "side": side,
        }

    # Pre-routing Cutline Routing Channel Capacity Gate (when routing_budget is provided)
    cut_rc, cut_report = evaluate_cutline_capacity(spec, poses)
    if cut_rc == EXIT_INCOMPLETE:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "solver": "cutline_capacity_gate",
            "error": (cut_report or {}).get("error", "Invalid routing_budget"),
        }

    if cut_rc == EXIT_UNSAT:
        return EXIT_UNSAT, {
            "status": "CONGESTION_CUTLINE_OVERFLOW",
            "solver": "ortools_cpsat+cutline_capacity",
            "grid_mm": grid_mm,
            "wall_time_s": round(wall_s, 4),
            "density": density_info,
            "cutline_capacity": cut_report,
            "placements": placements,
            "poses": poses,
        }

    res: dict[str, Any] = {
        "status": "SAT",
        "solver": "ortools_cpsat",
        "grid_mm": grid_mm,
        "wall_time_s": round(wall_s, 4),
        "density": density_info,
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


def _find_top_level_footprint_spans(text: str) -> list[tuple[int, int]]:
    """Return [(start, end), ...] byte offsets of direct child (footprint ...) / (module ...) blocks inside (kicad_pcb ...)."""
    spans: list[tuple[int, int]] = []
    n = len(text)
    depth = 0
    in_str = False
    esc = False
    fp_start: int | None = None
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
                if depth == 2 and (text.startswith("(footprint", i) or text.startswith("(module", i)):
                    tag_len = 10 if text.startswith("(footprint", i) else 7
                    if i + tag_len < n and text[i + tag_len] in " \t\r\n":
                        fp_start = i
            elif ch == ")":
                if depth == 2 and fp_start is not None:
                    spans.append((fp_start, i + 1))
                    fp_start = None
                depth -= 1
        i += 1
    return spans


def _parse_footprint_header_fields(fp_text: str) -> tuple[str, tuple[int, int] | None, str]:
    """Return (ref, direct_child_at_span_relative, layer_str) inside a single footprint block."""
    n = len(fp_text)
    depth = 0
    in_str = False
    esc = False
    child_start: int | None = None
    ref = ""
    at_span: tuple[int, int] | None = None
    layer_str = "F.Cu"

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
                    if sub.startswith("(at ") or sub.startswith("(at\t") or sub.startswith("(at\n"):
                        at_span = (child_start, i + 1)
                    elif sub.startswith("(layer "):
                        m_l = re.match(r'\(layer\s+"?([^"\s\)]+)"?\)', sub)
                        if m_l:
                            layer_str = m_l.group(1)
                    elif sub.startswith('(property "Reference"'):
                        m_r = re.match(r'\(property\s+"Reference"\s+"([^"]*)"', sub)
                        if m_r:
                            ref = m_r.group(1)
                    elif not ref and sub.startswith("(fp_text reference"):
                        m_r = re.match(r'\(fp_text\s+reference\s+"?([^"\s\)]+)"?', sub)
                        if m_r:
                            ref = m_r.group(1)
                    child_start = None
                depth -= 1
        i += 1
    return ref, at_span, layer_str


def apply_poses_to_pcb(
    pcb_path: Path,
    poses: dict[str, dict[str, Any]],
    kicad_cli_arg: str | None = None,
    verify_reload: bool = True,
) -> tuple[int, dict[str, Any]]:
    """Atomically rewrite target footprint (at x y rot) coordinates in pcb_path with KiCad reload verification."""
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

    replacements: list[tuple[int, int, str]] = []
    applied_refs: list[str] = []
    side_warnings: list[str] = []

    for fp_s, fp_e in _find_top_level_footprint_spans(text):
        fp_chunk = text[fp_s:fp_e]
        ref, rel_at, cur_layer = _parse_footprint_header_fields(fp_chunk)
        if not ref or ref not in poses or rel_at is None:
            continue
        p = poses[ref]
        new_at = f"(at {_fmt_num(float(p['x_mm']))} {_fmt_num(float(p['y_mm']))} {_fmt_num(float(p.get('rotation_deg', 0.0)))})"
        replacements.append((fp_s + rel_at[0], fp_s + rel_at[1], new_at))
        applied_refs.append(ref)
        cur_side = "bottom" if cur_layer.startswith("B.") else "top"
        want_side = str(p.get("side", "top")).lower()
        if cur_side != want_side:
            side_warnings.append(
                f"Footprint {ref} is currently on {cur_side} ({cur_layer}) while pose requested {want_side}; "
                "updated (at ...) only — flip side in KiCad/kce so pad/silk layers stay consistent."
            )

    missing_in_pcb = sorted(set(poses.keys()) - set(applied_refs))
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
        "missing_refs_in_pcb": missing_in_pcb,
        "side_warnings": side_warnings,
        "original_sha256": orig_sha,
        "new_sha256": new_sha,
    }


def run_self_test() -> int:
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
    # 4. Cutline routing congestion OVERFLOW (>100%): 20mm tall board with 14mm all-layer keepout leaving
    #    ~5.4mm passable height * 2 signal layers / 0.5mm pitch = 20 tracks capacity, vs 36 crossing tracks -> exit 3!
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
    # 5. Same geometry with 4 signal layers (capacity ~40 tracks >= 36) -> SAT (exit 0)!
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

    rc_sat, out_sat = solve_feasibility(sat_spec)
    rc_bad_blk, out_bad_blk = solve_feasibility(bad_rigid_spec)
    rc_ovf, out_ovf = solve_feasibility(overflow_spec)
    rc_cong_fail, out_cong_fail = solve_feasibility(cong_fail_spec)
    rc_cong_ok, out_cong_ok = solve_feasibility(cong_ok_spec)

    # 6. Test --export-poses AND --apply-pcb (with synthetic PCB + mock kicad-cli reload check & rollback check)
    export_ok = False
    apply_ok = False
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
        apply_ok = (
            rc_ap == EXIT_SAT
            and ap_res.get("applied_count") == 2
            and expected_u1_at in updated_txt
            and ap_res.get("missing_refs_in_pcb") == ["C1"]
        )

        sha_before_rb = hashlib.sha256(mini_pcb.read_bytes()).hexdigest()
        rc_rb, rb_res = apply_poses_to_pcb(mini_pcb, out_sat["poses"], kicad_cli_arg=str(mock_fail), verify_reload=True)
        sha_after_rb = hashlib.sha256(mini_pcb.read_bytes()).hexdigest()
        rollback_ok = rc_rb == EXIT_INCOMPLETE and rb_res.get("rolled_back") is True and sha_before_rb == sha_after_rb

    ok = (
        rc_sat == EXIT_SAT
        and rc_bad_blk == EXIT_UNSAT
        and any("overlap:U1:U2" in c["id"] for c in out_bad_blk.get("sufficient_conflict_core", []))
        and rc_ovf == EXIT_UNSAT
        and out_ovf.get("status") == "SINGLE_SIDE_AREA_OVERFLOW"
        and rc_cong_fail == EXIT_UNSAT
        and out_cong_fail.get("status") == "CONGESTION_CUTLINE_OVERFLOW"
        and bool(out_cong_fail.get("cutline_capacity", {}).get("recommendations"))
        and rc_cong_ok == EXIT_SAT
        and out_cong_ok.get("cutline_capacity", {}).get("status") in ("PASS", "WARNING")
        and export_ok
        and apply_ok
        and rollback_ok
    )
    print(
        json.dumps(
            {
                "self_test": "PASS" if ok else "FAIL",
                "sat_tight_rigid_rc": rc_sat,
                "same_coord_rigid_overlap_rc": rc_bad_blk,
                "courtyard_overflow_rc": rc_ovf,
                "cutline_congestion_overflow_rc": rc_cong_fail,
                "cutline_congestion_pass_4l_rc": rc_cong_ok,
                "export_poses_ok": export_ok,
                "apply_pcb_ok": apply_ok,
                "apply_pcb_rollback_ok": rollback_ok,
            },
            indent=2,
        )
    )
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="OR-Tools CP-SAT feasibility, pose exporter, atomic PCB applier & cutline congestion gate (v5)."
    )
    parser.add_argument("--input", type=Path, help="Path to intent.json constraint file")
    parser.add_argument("--grid-mm", type=float, default=0.1, help="Discretization grid in mm (default: 0.1)")
    parser.add_argument("--timeout", type=float, default=15.0, help="Solver timeout in seconds")
    parser.add_argument("--export-poses", type=Path, default=None, help="Optional output JSON path for SAT component poses")
    parser.add_argument("--apply-pcb", type=Path, default=None, help="Optional .kicad_pcb file to atomically apply SAT poses into")
    parser.add_argument("--kicad-cli", dest="kicad_cli", default=None, help="Explicit kicad-cli / kicad10-cli binary for --apply-pcb reload check")
    parser.add_argument("--skip-kicad-reload", action="store_true", help="Skip kicad-cli reload check during --apply-pcb")
    parser.add_argument("--self-test", action="store_true", help="Run built-in v5 SAT/UNSAT/overflow/cutline/export/apply self-tests")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()
    if not args.input:
        parser.error("--input is required unless --self-test is specified")
    try:
        spec = json.loads(args.input.read_text(encoding="utf-8"))
    except Exception as exc:
        print(json.dumps({"status": "VALIDATION_INCOMPLETE", "error": f"Failed to read input JSON: {exc}"}))
        return EXIT_INCOMPLETE

    rc, result = solve_feasibility(spec, grid_mm=args.grid_mm, timeout_s=args.timeout)

    if rc == EXIT_SAT and "poses" in result:
        if args.export_poses:
            try:
                export_poses_file(args.export_poses, spec, result)
                result["exported_poses_path"] = str(args.export_poses)
            except Exception as exc:
                print(json.dumps({"status": "VALIDATION_INCOMPLETE", "error": f"Failed to export poses: {exc}"}))
                return EXIT_INCOMPLETE
        if args.apply_pcb:
            ap_rc, ap_res = apply_poses_to_pcb(
                args.apply_pcb,
                result["poses"],
                kicad_cli_arg=args.kicad_cli,
                verify_reload=not args.skip_kicad_reload,
            )
            result["pcb_apply"] = ap_res
            if ap_rc != EXIT_SAT:
                result["status"] = ap_res.get("status", "VALIDATION_INCOMPLETE")
                print(json.dumps(result, indent=2))
                return ap_rc

    print(json.dumps(result, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

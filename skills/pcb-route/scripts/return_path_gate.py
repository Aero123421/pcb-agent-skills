#!/usr/bin/env python3
"""Real-Copper Connected-Component Return-Path Continuity Gate (v6.2.1).

Imports `em_geometry_ir` (shared layer-by-layer, net-by-net, connected-component
copper IR) and mechanically audits return-path continuity for declared signals:

  1. Continuous Single-Component Reference Plane Coverage:
     - `RETURN_PLANE_SPLIT_CROSSING` (exit 3): Signal trace/chain crosses between
       two distinct disconnected copper components on the adjacent reference
       layer (even when both share the same net name, e.g., `"GND"`).
     - `RETURN_VOID_EXCEEDED` (exit 3): Uncovered void over adjacent reference
       plane exceeds `max_void_mm`.
     - `MISSING_ADJACENT_REFERENCE` (exit 3): Signal has NO adjacent reference
       copper plane (NEVER silently skipped!).
  2. Layer-Transition Stitch-Via Continuity:
     - `RETURN_STITCH_VIA_MISSING` (exit 3): No same-reference-net stitch via
       within `max_stitch_via_mm` of a signal layer-transition via.
     - `RETURN_STITCH_VIA_DISCONNECTED` (exit 3): Nearby stitch via exists but
       is blind/wrong-span or contacts a disconnected island rather than the
       exact `(layer, component_id)` pairs under the incoming/outgoing trace.
  3. Cross-Net Reference Transition Decoupling Cap Bridge:
     - `RETURN_CAP_BRIDGE_MISSING` (exit 3): Transition between different
       reference nets (e.g., `GND` <-> `VCC_3V3`) lacks a verified decoupling
       capacitor physically connected to both reference components within
       `max_stitch_via_mm`.

Unified Semantic Exit Codes (precedence: 5 > 1 > 4 > 3 > 6 > 0):
    0 = PASS
    1 = TOOL_MISSING
    3 = DESIGN_VIOLATION
    4 = VALIDATION_INCOMPLETE
    5 = UNSOUND_TAMPER
    6 = EXTERNAL_CONFIRMATION
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import subprocess
import sys
import tempfile
import time
import traceback
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

EXAMPLE_SPEC = {
    "_example_template": True,
    "signals": [{"net": "CLK"}], "reference_nets": ["GND"],
    "max_void_mm": 0.5, "max_stitch_via_mm": 2.0,
    "launch_pad_exclusion_mm": 0.75,
}
DEFAULT_LAUNCH_PAD_EXCLUSION_MM = 0.75
MAX_LAUNCH_PAD_EXCLUSION_MM = 2.5
RELAXATION_DEFAULTS: dict[str, float] = {
    "max_void_mm": 0.60,
    "max_return_detour_mm": 2.5,
    "max_cumulative_void_mm": 2.0,
    "stitch_via_radius_mm": 2.5,
    "max_stitch_via_mm": 2.5,
    "max_stitch_mm": 2.5,
    "launch_pad_exclusion_mm": DEFAULT_LAUNCH_PAD_EXCLUSION_MM,
}
TOOL_SHA256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

# Relative import of sibling skill's em_geometry_ir (no hardcoded paths)
_VERIFY_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "pcb-verify-sim" / "scripts"
if str(_VERIFY_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_VERIFY_SCRIPTS_DIR))

dependency_error = None
try:
    import shapely
    from shapely.geometry import LineString, MultiLineString, Point
    import em_geometry_ir as em_ir
    from em_geometry_ir import (
        BoardIR,
        CopperComponent,
        EXIT_DESIGN_VIOLATION,
        EXIT_EXTERNAL_CONFIRMATION,
        EXIT_PASS,
        EXIT_STATUS_NAMES,
        EXIT_TOOL_MISSING,
        EXIT_UNSOUND_TAMPER,
        EXIT_VALIDATION_INCOMPLETE,
        SCHEMA_VERSION,
        SegmentRecord,
        ViaRecord,
        build_component_connectivity_graph,
        combine_exit_codes,
        extract_board_ir,
        load_board_ir,
        peak_rss_bytes,
    )
except ImportError as exc:
    if __name__ != "__main__":
        raise
    dependency_error = f"Failed to import return-path geometry dependencies: {exc}"


# ---------------------------------------------------------------------------
# Strict Spec Schema Allowlists (Fail-Closed on Typos -> exit 4)
# ---------------------------------------------------------------------------

ALLOWED_TOP_KEYS: set[str] = {
    "_example_template",
    "schema_version",
    "description",
    "notes",
    "signals",
    "reference_nets",
    "allow_cap_bridge_nets",
    "max_void_mm",
    "max_cumulative_void_mm",
    "max_return_detour_mm",
    "max_stitch_via_mm",
    "max_stitch_mm",
    "stitch_via_radius_mm",
    "launch_pad_exclusion_mm",
    "cap_bridges",
    "require_filled_zones",
}

ALLOWED_SIGNAL_KEYS: set[str] = {
    "net",
    "reference_nets",
    "allow_cap_bridge_nets",
    "max_void_mm",
    "max_cumulative_void_mm",
    "max_return_detour_mm",
    "max_stitch_via_mm",
    "max_stitch_mm",
    "stitch_via_radius_mm",
    "launch_pad_exclusion_mm",
    "notes",
}

ALLOWED_CAP_BRIDGE_KEYS: set[str] = {
    "ref",
    "net_a",
    "net_b",
    "pad_a",
    "pad_b",
    "notes",
}


def _stitch_limit(settings: dict[str, Any], default: float) -> float:
    for k in ("max_stitch_via_mm", "max_stitch_mm", "stitch_via_radius_mm"):
        if k in settings and settings[k] is not None:
            return settings[k]
    return default


def _is_valid_nonneg(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) >= 0.0


def _is_valid_pos(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) > 0.0


def validate_return_spec(ir: BoardIR, spec: dict[str, Any], *, unavailable: dict[str, str] | None = None) -> list[str]:
    """Fail-closed validation of return_spec.json against BoardIR."""
    errors: list[str] = []
    if not isinstance(spec, dict):
        return [f"return_spec root must be a JSON object, got {type(spec).__name__}"]

    if "_example_template" in spec:
        if spec["_example_template"] is True:
            return [
                "EXAMPLE_SPEC_UNMODIFIED: return_spec contains '_example_template': true; "
                "customize for your board and remove '_example_template'."
            ]
        if not isinstance(spec["_example_template"], bool):
            errors.append("return_spec key '_example_template' must be a boolean (or omitted)")

    unk_top = sorted(set(spec.keys()) - ALLOWED_TOP_KEYS)
    if unk_top:
        errors.append(f"Unknown top-level key(s) in return_spec: {unk_top}")

    if len(ir.copper_layers) < 2:
        errors.append(f"Need at least 2 copper layers in stackup for return-path adjacency; found {len(ir.copper_layers)}")

    signals = spec.get("signals")
    if not isinstance(signals, list) or len(signals) == 0:
        errors.append("return_spec must declare a non-empty 'signals' list")
        return errors

    global_refs = spec.get("reference_nets", [])
    if global_refs is not None and not isinstance(global_refs, list):
        errors.append("'reference_nets' must be a list of net names")
        global_refs = []

    global_cap_nets = spec.get("allow_cap_bridge_nets", [])
    if global_cap_nets is not None and not isinstance(global_cap_nets, list):
        errors.append("'allow_cap_bridge_nets' must be a list of net names")
        global_cap_nets = []

    if "cap_bridges" in spec:
        cb = spec["cap_bridges"]
        if not isinstance(cb, list):
            errors.append("'cap_bridges' must be a list of objects")
        else:
            for idx, item in enumerate(cb):
                if not isinstance(item, dict):
                    errors.append(f"cap_bridges[{idx}] must be an object")
                    continue
                unk = sorted(set(item.keys()) - ALLOWED_CAP_BRIDGE_KEYS)
                if unk:
                    errors.append(f"Unknown key(s) in cap_bridges[{idx}]: {unk}")

    seg_by_net: dict[str, int] = defaultdict(int)
    for seg in ir.segments:
        seg_by_net[seg.net] += 1

    all_referenced_ref_nets: set[str] = set()
    for idx, sig in enumerate(signals):
        if not isinstance(sig, dict):
            errors.append(f"signals[{idx}] must be an object")
            continue
        unk = sorted(set(sig.keys()) - ALLOWED_SIGNAL_KEYS)
        if unk:
            errors.append(f"Unknown key(s) in signals[{idx}]: {unk}")
        net = sig.get("net")
        if not isinstance(net, str) or not net.strip():
            errors.append(f"signals[{idx}] missing valid 'net' string")
            continue
        if net not in ir.all_nets or not seg_by_net[net]:
            reason = "not found in PCB nets" if net not in ir.all_nets else "has zero routed segments/arcs on PCB"
            message = f"Declared signal net '{net}' {reason}"
            if unavailable is None:
                errors.append(message)
            else:
                unavailable[net] = message

        ref_nets = sig.get("reference_nets", global_refs)
        if not isinstance(ref_nets, list) or len(ref_nets) == 0:
            errors.append(f"signals[{idx}] ('{net}') must declare non-empty 'reference_nets'")
            continue
        for rn in ref_nets:
            if not isinstance(rn, str) or not rn.strip():
                errors.append(f"signals[{idx}] ('{net}') has invalid reference net entry: {rn!r}")
            elif rn not in ir.all_nets:
                errors.append(f"Declared reference net '{rn}' for signal '{net}' not found in PCB nets")
            else:
                all_referenced_ref_nets.add(rn)

        cap_nets = sig.get("allow_cap_bridge_nets", global_cap_nets)
        if cap_nets is not None:
            if not isinstance(cap_nets, list):
                errors.append(f"signals[{idx}] ('{net}') 'allow_cap_bridge_nets' must be a list")
            else:
                for cn in cap_nets:
                    if not isinstance(cn, str) or cn not in ir.all_nets:
                        errors.append(
                            f"Declared allow_cap_bridge_net '{cn}' for signal '{net}' not found in PCB nets"
                        )
                    else:
                        all_referenced_ref_nets.add(cn)

        mv = sig.get("max_void_mm", spec.get("max_void_mm", 0.5))
        ms = _stitch_limit(sig, _stitch_limit(spec, 2.0))
        lpe = sig.get("launch_pad_exclusion_mm", spec.get("launch_pad_exclusion_mm", DEFAULT_LAUNCH_PAD_EXCLUSION_MM))
        if not _is_valid_nonneg(mv):
            errors.append(f"signals[{idx}] ('{net}') has invalid max_void_mm: {mv!r}")
        if not _is_valid_pos(ms):
            errors.append(f"signals[{idx}] ('{net}') has invalid max_stitch_via_mm: {ms!r}")
        if not _is_valid_nonneg(lpe):
            errors.append(f"signals[{idx}] ('{net}') has invalid launch_pad_exclusion_mm: {lpe!r}")
        for opt_k in ("max_cumulative_void_mm", "max_return_detour_mm"):
            ov = sig.get(opt_k, spec.get(opt_k))
            if ov is not None and not _is_valid_nonneg(ov):
                errors.append(f"signals[{idx}] ('{net}') has invalid {opt_k}: {ov!r}")

    if spec.get("require_filled_zones", True):
        for uz in ir.unfilled_copper_zones:
            if uz.get("net") in all_referenced_ref_nets:
                errors.append(
                    f"Reference net '{uz.get('net')}' has unfilled copper zone ({uz.get('context')}) on {uz.get('declared_layers')}"
                )

    return errors


# ---------------------------------------------------------------------------
# Component-Level Connectivity Graph (for Cap Bridge & Same-Net Continuity)
# ---------------------------------------------------------------------------


def _components_connected(adj: dict[str, set[str]], cid_a: str, cid_b: str) -> bool:
    if cid_a == cid_b:
        return True
    visited = {cid_a}
    q = deque([cid_a])
    while q:
        cur = q.popleft()
        for nxt in adj.get(cur, ()):
            if nxt == cid_b:
                return True
            if nxt not in visited:
                visited.add(nxt)
                q.append(nxt)
    return False


# ---------------------------------------------------------------------------
# Geometry Analysis Helpers
# ---------------------------------------------------------------------------


def _extract_linestrings(geom: Any) -> list[LineString]:
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, LineString):
        return [geom] if geom.length > 1e-9 else []
    if isinstance(geom, MultiLineString):
        return [g for g in geom.geoms if g.length > 1e-9]
    return [g for g in getattr(geom, "geoms", []) if isinstance(g, LineString) and g.length > 1e-9]


def _build_launch_exclusion_geom(ir: BoardIR, sig_net: str, exclusion_mm: float) -> Any | None:
    """Build union of launch-pad exclusion zones around same-net terminal PTH/THT/SMD pads."""
    if exclusion_mm <= 1e-9:
        return None
    zones: list[Any] = []
    for p in ir.pads:
        if p.net != sig_net:
            continue
        base = p.polygon if p.polygon is not None and not p.polygon.is_empty else Point(p.center_mm)
        zones.append(base.buffer(exclusion_mm, quad_segs=16))
    if not zones:
        return None
    return shapely.union_all(zones)


def _max_gap_and_witness(
    line: LineString,
    cover_poly: Any,
    launch_excl_geom: Any | None = None,
) -> tuple[float, float, tuple[float, float], int]:
    """Return (total_uncovered_mm, max_contiguous_gap_mm, witness_xy, launch_voids_excluded) for line vs polygon."""
    raw_diff = shapely.line_merge(line.difference(cover_poly))
    if raw_diff.is_empty:
        mid = line.interpolate(0.5, normalized=True)
        return 0.0, 0.0, (float(mid.x), float(mid.y)), 0

    raw_parts = _extract_linestrings(raw_diff)
    excluded_count = 0
    if launch_excl_geom is not None and raw_parts:
        for part in raw_parts:
            if part.intersects(launch_excl_geom):
                rem = part.difference(launch_excl_geom)
                if rem.length < part.length - 1e-6:
                    excluded_count += 1
        eff_diff = shapely.line_merge(raw_diff.difference(launch_excl_geom))
        parts = _extract_linestrings(eff_diff)
    else:
        parts = raw_parts

    if not parts:
        mid = line.interpolate(0.5, normalized=True)
        return 0.0, 0.0, (float(mid.x), float(mid.y)), excluded_count
    total_uncov = sum(float(p.length) for p in parts)
    worst = max(parts, key=lambda p: p.length)
    w_mid = worst.interpolate(0.5, normalized=True)
    return total_uncov, float(worst.length), (float(w_mid.x), float(w_mid.y)), excluded_count


def _evaluate_line_against_layer(
    ir: BoardIR,
    line: LineString,
    ref_layer: str,
    ref_nets: list[str],
    max_void_mm: float,
    launch_excl_geom: Any | None = None,
) -> dict[str, Any]:
    """Evaluate a trace centerline against all connected components of ref_nets on ref_layer."""
    line_len = float(line.length)
    touched: list[tuple[CopperComponent, float]] = []
    for rn in ref_nets:
        for comp in ir.conductors.get(ref_layer, {}).get(rn, []):
            if not line.intersects(comp.polygon):
                continue
            inter = line.intersection(comp.polygon)
            cov_len = float(inter.length)
            if cov_len > 1e-4 or (line_len <= 1e-4 and not inter.is_empty):
                touched.append((comp, cov_len))

    if not touched:
        mid = line.interpolate(0.5, normalized=True)
        return {
            "ref_layer": ref_layer,
            "status": "NO_COVERAGE",
            "covered_single_component": False,
            "touched_components": [],
            "best_component": None,
            "uncovered_mm": line_len,
            "max_gap_mm": line_len,
            "witness_xy": (float(mid.x), float(mid.y)),
            "launch_voids_excluded": 0,
        }

    # Sort by coverage descending
    touched.sort(key=lambda t: t[1], reverse=True)
    best_comp, best_cov = touched[0]
    total_uncov, max_gap, witness_xy, launch_excl_cnt = _max_gap_and_witness(
        line, best_comp.polygon, launch_excl_geom=launch_excl_geom
    )

    # Split crossing: trace meaningfully overlaps >= 2 distinct disconnected components
    significant_touched = [t for t in touched if t[1] > 0.01]
    if len(significant_touched) >= 2:
        # Compute witness right in the gap between the two largest touched components
        c_a = significant_touched[0][0]
        c_b = significant_touched[1][0]
        gap_geom = line.difference(c_a.polygon).difference(c_b.polygon)
        if not gap_geom.is_empty:
            if isinstance(gap_geom, LineString):
                gp = gap_geom.interpolate(0.5, normalized=True)
                witness_xy = (float(gp.x), float(gp.y))
            elif hasattr(gap_geom, "geoms"):
                gparts = [g for g in gap_geom.geoms if isinstance(g, LineString) and g.length > 0]
                if gparts:
                    gp = max(gparts, key=lambda g: g.length).interpolate(0.5, normalized=True)
                    witness_xy = (float(gp.x), float(gp.y))
        return {
            "ref_layer": ref_layer,
            "status": "SPLIT_CROSSING",
            "covered_single_component": False,
            "touched_components": [
                {
                    "component_id": c.component_id,
                    "net": c.net,
                    "covered_mm": round(clen, 4),
                }
                for c, clen in significant_touched
            ],
            "best_component": best_comp,
            "uncovered_mm": total_uncov,
            "max_gap_mm": max_gap,
            "witness_xy": witness_xy,
            "launch_voids_excluded": launch_excl_cnt,
        }

    if max_gap <= max_void_mm + 1e-6:
        return {
            "ref_layer": ref_layer,
            "status": "CONTINUOUS",
            "covered_single_component": True,
            "touched_components": [
                {"component_id": best_comp.component_id, "net": best_comp.net, "covered_mm": round(best_cov, 4)}
            ],
            "best_component": best_comp,
            "uncovered_mm": total_uncov,
            "max_gap_mm": max_gap,
            "witness_xy": witness_xy,
            "launch_voids_excluded": launch_excl_cnt,
        }

    return {
        "ref_layer": ref_layer,
        "status": "VOID_EXCEEDED",
        "covered_single_component": False,
        "touched_components": [
            {"component_id": c.component_id, "net": c.net, "covered_mm": round(clen, 4)} for c, clen in touched
        ],
        "best_component": best_comp,
        "uncovered_mm": total_uncov,
        "max_gap_mm": max_gap,
        "witness_xy": witness_xy,
        "launch_voids_excluded": launch_excl_cnt,
    }


def _branched_voids(
    ir: BoardIR,
    layer: str,
    segments: list[SegmentRecord],
    ref_nets: list[str],
    max_void_mm: float,
    launch_excl_geom: Any | None = None,
) -> list[dict[str, Any]]:
    """Measure uninterrupted unbacked paths through same-layer trace junctions."""
    if len(segments) < 2:
        return []
    lines = [s.centerline() for s in segments]
    route = shapely.union_all(lines)  # Nodes branches and dissolves duplicate tracks.
    adjacent = ir.adjacent_copper_layers(layer)
    cover = [c.polygon for lyr in adjacent for net in ref_nets
             for c in ir.conductors.get(lyr, {}).get(net, []) if route.intersects(c.polygon)]
    if not cover:
        return []  # Already reported as missing adjacent reference on each segment.
    raw_gaps = route.difference(shapely.union_all(cover))
    if launch_excl_geom is not None:
        raw_gaps = raw_gaps.difference(launch_excl_geom)
    gaps = shapely.line_merge(raw_gaps)
    if gaps.length <= max_void_mm + 1e-6:
        return []
    arms = list(shapely.get_parts(gaps))
    junctions = defaultdict(list)
    for idx, arm in enumerate(arms):
        if not arm.is_empty:
            junctions[arm.coords[0]].append((idx, False))
            junctions[arm.coords[-1]].append((idx, True))

    # line_merge stops at branches. Follow each unbacked arm across those junctions
    # until the limit is exceeded or a supported portion of the trace is reached.
    findings = []
    reported = set()
    for idx, arm in enumerate(arms):
        if arm.is_empty:
            continue
        for reverse in (False, True):
            points = list(arm.coords)
            if reverse:
                points.reverse()
            pending = [(points, frozenset([idx]), arm.length)]
            while pending:
                path, used, length = pending.pop()
                if length > max_void_mm + 1e-6:
                    if used in reported:
                        continue
                    reported.add(used)
                    gap = LineString(path)
                    ids = [s.segment_id for s, line in zip(segments, lines)
                           if line.intersection(gap).length > 0]
                    if len(used) > 1 and len(ids) > 1:
                        mid = gap.interpolate(0.5, normalized=True)
                        findings.append({
                            "code": "RETURN_VOID_EXCEEDED", "severity": "error",
                            "net": segments[0].net, "signal_layer": layer, "segment_ids": ids,
                            "adjacent_layers_checked": adjacent, "witness_mm": [round(mid.x, 4), round(mid.y, 4)],
                            "max_gap_mm": round(length, 4), "uncovered_mm": round(length, 4),
                            "max_void_mm": max_void_mm,
                            "message": f"Connected traces on {layer} cross a continuous {length:.3f} mm reference void",
                        })
                    continue
                for nxt, flip in junctions[path[-1]]:
                    if nxt in used:
                        continue
                    coords = list(arms[nxt].coords)
                    if flip:
                        coords.reverse()
                    pending.append((path + coords[1:], used | {nxt}, length + arms[nxt].length))
    return findings


def _find_reference_at_point_on_layer(
    ir: BoardIR,
    sig_layer: str,
    x: float,
    y: float,
    ref_nets: list[str],
    search_radius_mm: float,
) -> list[CopperComponent]:
    """Find adjacent reference copper component(s) under signal layer at (x, y) (handling antipad near via)."""
    adj_layers = ir.adjacent_copper_layers(sig_layer)
    pt = Point(x, y)
    found: list[CopperComponent] = []

    # 1. Direct vertical projection hit
    for r_lyr in adj_layers:
        for rn in ref_nets:
            for comp in ir.conductors.get(r_lyr, {}).get(rn, []):
                if comp.polygon.covers(pt) or comp.polygon.distance(pt) <= 1e-4:
                    found.append(comp)
    if found:
        return found

    # 2. If signal via has an antipad cutout directly under (x, y), probe ring around (x, y)
    probe = pt.buffer(search_radius_mm, quad_segs=12)
    candidates: list[tuple[float, CopperComponent]] = []
    for r_lyr in adj_layers:
        for rn in ref_nets:
            for comp in ir.conductors.get(r_lyr, {}).get(rn, []):
                if comp.polygon.intersects(probe):
                    d = float(comp.polygon.distance(pt))
                    candidates.append((d, comp))
    if candidates:
        candidates.sort(key=lambda t: t[0])
        min_d = candidates[0][0]
        return [c for d, c in candidates if d <= min_d + 0.05]
    return []


def _discover_cap_bridges(ir: BoardIR, spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect explicit + auto-discovered 2-net decoupling capacitors from BoardIR."""
    bridges: list[dict[str, Any]] = []
    explicit_refs: set[str] = set()

    for cb in spec.get("cap_bridges", []):
        ref = cb.get("ref", "")
        if ref:
            explicit_refs.add(ref)
        fp = ir.footprints.get(ref) if ref else None
        pad_a_id = cb.get("pad_a")
        pad_b_id = cb.get("pad_b")
        pad_a = ir.get_pads_by_id(pad_a_id)[0] if pad_a_id and ir.get_pads_by_id(pad_a_id) else None
        pad_b = ir.get_pads_by_id(pad_b_id)[0] if pad_b_id and ir.get_pads_by_id(pad_b_id) else None
        if fp and (pad_a is None or pad_b is None):
            fp_pads = [p for p in ir.pads if p.ref == ref and p.net]
            net_a = cb.get("net_a")
            net_b = cb.get("net_b")
            for p in fp_pads:
                if pad_a is None and (not net_a or p.net == net_a):
                    pad_a = p
                elif pad_b is None and p is not pad_a and (not net_b or p.net == net_b):
                    pad_b = p
        if pad_a and pad_b and pad_a.net != pad_b.net:
            cx = (pad_a.center_mm[0] + pad_b.center_mm[0]) / 2.0
            cy = (pad_a.center_mm[1] + pad_b.center_mm[1]) / 2.0
            bridges.append(
                {
                    "ref": ref or f"{pad_a.pad_id}<->{pad_b.pad_id}",
                    "center_mm": (cx, cy),
                    "pad_a": pad_a,
                    "pad_b": pad_b,
                    "source": "explicit",
                }
            )

    # Auto-discover 2-terminal capacitors (Ref starting with C and digit) bridging two distinct nets
    for ref, fp in ir.footprints.items():
        if ref in explicit_refs:
            continue
        if not (len(ref) >= 2 and ref[0].upper() == "C" and ref[1].isdigit()):
            continue
        fp_pads = [p for p in ir.pads if p.ref == ref and p.net]
        distinct_nets = sorted({p.net for p in fp_pads})
        if len(distinct_nets) != 2:
            continue
        pa = next(p for p in fp_pads if p.net == distinct_nets[0])
        pb = next(p for p in fp_pads if p.net == distinct_nets[1])
        bridges.append(
            {
                "ref": ref,
                "center_mm": fp.center_mm,
                "pad_a": pa,
                "pad_b": pb,
                "source": "auto_discovered",
            }
        )
    return bridges


# ---------------------------------------------------------------------------
# Core Audit Engine
# ---------------------------------------------------------------------------


def run_return_path_audit(
    ir: BoardIR,
    spec: dict[str, Any],
    *,
    spec_sha256: str | None = None,
) -> dict[str, Any]:
    """Execute real-copper connected-component return-path audit on BoardIR."""
    t0 = time.perf_counter()
    computed_spec_sha = spec_sha256
    if computed_spec_sha is None and spec is not None:
        try:
            computed_spec_sha = hashlib.sha256(json.dumps(spec, sort_keys=True).encode("utf-8")).hexdigest()
        except Exception:
            computed_spec_sha = None
    input_hashes: dict[str, Any] = {"pcb_sha256": ir.source_sha256}
    if computed_spec_sha is not None:
        input_hashes["spec_sha256"] = computed_spec_sha

    if isinstance(spec, dict) and spec.get("_example_template") is True:
        msg = (
            "EXAMPLE_SPEC_UNMODIFIED: return_spec contains '_example_template': true; "
            "customize for your board and remove '_example_template'."
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "spec_sha256": computed_spec_sha,
            "input_hashes": input_hashes,
            "solver_version": {"return_path_gate": "v6.1.0", "em_geometry_ir": SCHEMA_VERSION},
            "expected_scope": {"signals": len(spec.get("signals", [])) if isinstance(spec.get("signals"), list) else 0},
            "executed_scope": {"signals": 0},
            "validity_band_hz": [0.0, 0.0],
            "convergence": {},
            "validation_errors": [msg],
            "findings": [{"code": "EXAMPLE_SPEC_UNMODIFIED", "severity": "error", "detail": msg}],
            "summary": {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "signals_expected": len(spec.get("signals", [])) if isinstance(spec.get("signals"), list) else 0,
                "signals_executed": 0,
                "finding_count": 1,
                "validation_error_count": 1,
            },
            "artifacts": {},
            "wall_s": round(time.perf_counter() - t0, 4),
            "peak_rss_bytes": peak_rss_bytes(),
        }

    unavailable: dict[str, str] = {}
    errors = validate_return_spec(ir, spec, unavailable=unavailable)
    if errors:
        val_errs = errors + list(unavailable.values())
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "spec_sha256": computed_spec_sha,
            "input_hashes": input_hashes,
            "solver_version": {"return_path_gate": "v6.1.0", "em_geometry_ir": SCHEMA_VERSION},
            "expected_scope": {"signals": len(spec.get("signals", [])) if isinstance(spec, dict) else 0},
            "executed_scope": {"signals": 0},
            "validity_band_hz": [0.0, 0.0],
            "convergence": {},
            "validation_errors": val_errs,
            "findings": [],
            "summary": {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "signals_expected": len(spec.get("signals", [])) if isinstance(spec, dict) and isinstance(spec.get("signals"), list) else 0,
                "signals_executed": 0,
                "finding_count": len(val_errs),
                "validation_error_count": len(val_errs),
            },
            "artifacts": {},
            "wall_s": round(time.perf_counter() - t0, 4),
            "peak_rss_bytes": peak_rss_bytes(),
        }

    comp_adj = build_component_connectivity_graph(ir)
    cap_bridges = _discover_cap_bridges(ir, spec)
    findings: list[dict[str, Any]] = []
    signal_reports: list[dict[str, Any]] = []

    global_refs = spec.get("reference_nets", [])
    global_cap_nets = spec.get("allow_cap_bridge_nets", [])
    global_max_void = float(spec.get("max_void_mm", 0.5))
    global_max_stitch = float(_stitch_limit(spec, 2.0))
    global_launch_excl = float(spec.get("launch_pad_exclusion_mm", DEFAULT_LAUNCH_PAD_EXCLUSION_MM))
    global_max_cum_void = float(spec["max_cumulative_void_mm"]) if spec.get("max_cumulative_void_mm") is not None else None

    total_launch_voids_excluded = 0
    worst_void_global = 0.0
    worst_cum_void_global = 0.0
    worst_stitch_global = 0.0
    worst_void_by_sig: dict[str, float] = {}
    worst_cum_void_by_sig: dict[str, float] = {}
    worst_stitch_by_sig: dict[str, float] = {}

    for sig in spec["signals"]:
        sig_net = sig["net"]
        if sig_net in unavailable:
            continue
        primary_refs = list(sig.get("reference_nets", global_refs))
        cap_nets = list(sig.get("allow_cap_bridge_nets", global_cap_nets))
        all_refs = primary_refs + [n for n in cap_nets if n not in primary_refs]
        max_void_mm = float(sig.get("max_void_mm", global_max_void))
        max_stitch_mm = float(_stitch_limit(sig, global_max_stitch))
        launch_excl_mm = float(sig.get("launch_pad_exclusion_mm", global_launch_excl))
        max_cum_void_mm = (
            float(sig["max_cumulative_void_mm"])
            if sig.get("max_cumulative_void_mm") is not None
            else global_max_cum_void
        )
        launch_excl_geom = _build_launch_exclusion_geom(ir, sig_net, launch_excl_mm)
        sig_launch_voids_excluded = 0
        sig_worst_void = 0.0
        sig_cum_void = 0.0
        sig_worst_stitch = 0.0

        sig_segs = [s for s in ir.segments if s.net == sig_net]
        sig_vias = [v for v in ir.vias if v.net == sig_net]
        sig_findings_start = len(findings)

        # Track per-segment dominant reference component for same-layer chain continuity check
        seg_ref_choice: dict[str, CopperComponent | None] = {}

        segs_by_layer: dict[str, list[SegmentRecord]] = defaultdict(list)
        for seg in sig_segs:
            segs_by_layer[seg.layer].append(seg)

        # Evaluate each continuous chain against each candidate adjacent plane.
        # Disconnected tracks and branches remain separate LineStrings.
        chains = []
        for layer, segments in segs_by_layer.items():
            lines = [seg.centerline() for seg in segments]
            index = shapely.STRtree(lines)
            merged = shapely.get_parts(shapely.line_merge(shapely.union_all(lines)))
            for line in merged:
                members = sorted(i for i in index.query(line, predicate="intersects")
                                 if line.intersection(lines[i]).length > 0)
                if members:
                    chains.append((layer, line, [segments[i].segment_id for i in members]))
            if len(merged) > 1:
                bf = _branched_voids(ir, layer, segments, all_refs, max_void_mm, launch_excl_geom=launch_excl_geom)
                for b_item in bf:
                    sig_worst_void = max(sig_worst_void, float(b_item.get("max_gap_mm", 0.0)))
                findings.extend(bf)

        for layer, line, ids in chains:
            adj_layers = ir.adjacent_copper_layers(layer)
            evals = [
                _evaluate_line_against_layer(
                    ir, line, r_lyr, all_refs, max_void_mm, launch_excl_geom=launch_excl_geom
                )
                for r_lyr in adj_layers
            ]
            passing = [ev for ev in evals if ev["covered_single_component"]]
            if passing:
                # Prefer primary reference net if multiple adjacent layers pass
                passing.sort(
                    key=lambda ev: (
                        0 if ev["best_component"].net in primary_refs else 1,
                        ev["uncovered_mm"],
                    )
                )
                win_ev = passing[0]
                sig_launch_voids_excluded += int(win_ev.get("launch_voids_excluded", 0))
                sig_worst_void = max(sig_worst_void, float(win_ev.get("max_gap_mm", 0.0)))
                sig_cum_void += float(win_ev.get("uncovered_mm", 0.0))
                for sid in ids:
                    seg_ref_choice[sid] = win_ev["best_component"]
                continue

            # Classify worst/most-informative failure across adjacent layers
            split_evals = [ev for ev in evals if ev["status"] == "SPLIT_CROSSING"]
            void_evals = [ev for ev in evals if ev["status"] == "VOID_EXCEEDED"]

            if split_evals:
                ev = split_evals[0]
                sig_launch_voids_excluded += int(ev.get("launch_voids_excluded", 0))
                sig_worst_void = max(sig_worst_void, float(ev.get("max_gap_mm", 0.0)))
                sig_cum_void += float(ev.get("uncovered_mm", 0.0))
                wx, wy = ev["witness_xy"]
                findings.append(
                    {
                        "code": "RETURN_PLANE_SPLIT_CROSSING",
                        "severity": "error",
                        "net": sig_net,
                        "segment_id": ids[0],
                        "segment_ids": ids,
                        "signal_layer": layer,
                        "reference_layer": ev["ref_layer"],
                        "witness_mm": [round(wx, 4), round(wy, 4)],
                        "uncovered_mm": round(ev["uncovered_mm"], 4),
                        "max_void_mm": max_void_mm,
                        "touched_components": ev["touched_components"],
                        "message": (
                            f"Signal '{sig_net}' on {layer} crosses reference split on {ev['ref_layer']} "
                            f"between disconnected components {[c['component_id'] for c in ev['touched_components']]} "
                            f"near ({wx:.3f}, {wy:.3f}) mm"
                        ),
                    }
                )
            elif void_evals:
                ev = min(void_evals, key=lambda e: e["uncovered_mm"])
                sig_launch_voids_excluded += int(ev.get("launch_voids_excluded", 0))
                sig_worst_void = max(sig_worst_void, float(ev.get("max_gap_mm", 0.0)))
                sig_cum_void += float(ev.get("uncovered_mm", 0.0))
                wx, wy = ev["witness_xy"]
                findings.append(
                    {
                        "code": "RETURN_VOID_EXCEEDED",
                        "severity": "error",
                        "net": sig_net,
                        "segment_id": ids[0],
                        "segment_ids": ids,
                        "signal_layer": layer,
                        "reference_layer": ev["ref_layer"],
                        "witness_mm": [round(wx, 4), round(wy, 4)],
                        "uncovered_mm": round(ev["uncovered_mm"], 4),
                        "max_gap_mm": round(ev["max_gap_mm"], 4),
                        "max_void_mm": max_void_mm,
                        "touched_components": ev["touched_components"],
                        "message": (
                            f"Signal '{sig_net}' on {layer} has a {ev['max_gap_mm']:.3f} mm continuous gap over "
                            f"{ev['ref_layer']} (limit {max_void_mm:.3f} mm) near ({wx:.3f}, {wy:.3f}) mm"
                        ),
                    }
                )
            else:
                mid = line.interpolate(0.5, normalized=True)
                findings.append(
                    {
                        "code": "MISSING_ADJACENT_REFERENCE",
                        "severity": "error",
                        "net": sig_net,
                        "segment_id": ids[0],
                        "segment_ids": ids,
                        "signal_layer": layer,
                        "adjacent_layers_checked": adj_layers,
                        "reference_nets": all_refs,
                        "witness_mm": [round(float(mid.x), 4), round(float(mid.y), 4)],
                        "uncovered_mm": round(float(line.length), 4),
                        "message": (
                            f"Signal '{sig_net}' on {layer} has NO adjacent reference copper plane "
                            f"({all_refs}) on {adj_layers} near ({mid.x:.3f}, {mid.y:.3f}) mm"
                        ),
                    }
                )

        if max_cum_void_mm is not None and sig_cum_void > max_cum_void_mm + 1e-6:
            findings.append(
                {
                    "code": "RETURN_VOID_EXCEEDED",
                    "severity": "error",
                    "net": sig_net,
                    "cumulative_uncovered_mm": round(sig_cum_void, 4),
                    "max_cumulative_void_mm": max_cum_void_mm,
                    "message": (
                        f"Signal '{sig_net}' cumulative reference void {sig_cum_void:.3f} mm exceeds "
                        f"max_cumulative_void_mm={max_cum_void_mm:.3f} mm"
                    ),
                }
            )

        # 2. Same-layer segment-to-segment chain split check (prevents splitting a trace at the slot edge!)
        for lyr, lsegs in segs_by_layer.items():
            for i in range(len(lsegs)):
                sa = lsegs[i]
                ca = seg_ref_choice.get(sa.segment_id)
                if ca is None:
                    continue
                for j in range(i + 1, len(lsegs)):
                    sb = lsegs[j]
                    cb = seg_ref_choice.get(sb.segment_id)
                    if cb is None or ca.component_id == cb.component_id:
                        continue
                    # Check if segments physically meet at an endpoint
                    la, lb = sa.centerline(), sb.centerline()
                    if la.distance(lb) > max(sa.width_mm, sb.width_mm):
                        continue
                    # Find junction coordinate
                    pts_a = [(sa.x1, sa.y1), (sa.x2, sa.y2)]
                    pts_b = [(sb.x1, sb.y1), (sb.x2, sb.y2)]
                    best_pair = min(
                        ((pa, pb, math.hypot(pa[0] - pb[0], pa[1] - pb[1])) for pa in pts_a for pb in pts_b),
                        key=lambda t: t[2],
                    )
                    jx = (best_pair[0][0] + best_pair[1][0]) / 2.0
                    jy = (best_pair[0][1] + best_pair[1][1]) / 2.0
                    # If same layer reference components differ and are disconnected, that's a split crossing!
                    if ca.layer == cb.layer:
                        findings.append(
                            {
                                "code": "RETURN_PLANE_SPLIT_CROSSING",
                                "severity": "error",
                                "net": sig_net,
                                "segment_ids": [sa.segment_id, sb.segment_id],
                                "signal_layer": lyr,
                                "reference_layer": ca.layer,
                                "witness_mm": [round(jx, 4), round(jy, 4)],
                                "touched_components": [
                                    {"component_id": ca.component_id, "net": ca.net},
                                    {"component_id": cb.component_id, "net": cb.net},
                                ],
                                "message": (
                                    f"Connected segments {sa.segment_id}->{sb.segment_id} of '{sig_net}' on {lyr} "
                                    f"jump across split on {ca.layer} ({ca.component_id} -> {cb.component_id}) "
                                    f"at ({jx:.3f}, {jy:.3f}) mm"
                                ),
                            }
                        )

        # 3. Layer-transition signal via stitch-via & cap-bridge continuity check
        transitions_checked = 0
        for v in sig_vias:
            vpt = Point(v.x_mm, v.y_mm)
            # Determine which copper layers actually have signal segments touching this via
            active_layers: list[str] = []
            for lyr in v.span_layers:
                if lyr not in v.contacts:
                    continue
                for s in segs_by_layer.get(lyr, []):
                    if s.centerline().distance(vpt) <= max(v.size_mm / 2.0 + s.width_mm / 2.0, 0.2):
                        if lyr not in active_layers:
                            active_layers.append(lyr)
                        break
            if len(active_layers) < 2:
                continue

            probe_r = max(v.size_mm + 0.5, 1.0)
            for idx_a in range(len(active_layers)):
                for idx_b in range(idx_a + 1, len(active_layers)):
                    l1, l2 = active_layers[idx_a], active_layers[idx_b]
                    transitions_checked += 1

                    refs_l1 = _find_reference_at_point_on_layer(ir, l1, v.x_mm, v.y_mm, all_refs, probe_r)
                    refs_l2 = _find_reference_at_point_on_layer(ir, l2, v.x_mm, v.y_mm, all_refs, probe_r)

                    if not refs_l1 or not refs_l2:
                        findings.append(
                            {
                                "code": "MISSING_ADJACENT_REFERENCE",
                                "severity": "error",
                                "net": sig_net,
                                "via_id": v.via_id,
                                "transition_layers": [l1, l2],
                                "witness_mm": [round(v.x_mm, 4), round(v.y_mm, 4)],
                                "refs_on_l1": [c.component_id for c in refs_l1],
                                "refs_on_l2": [c.component_id for c in refs_l2],
                                "message": (
                                    f"Signal via {v.via_id} ({sig_net}: {l1}->{l2}) at ({v.x_mm:.3f}, {v.y_mm:.3f}) mm "
                                    f"lacks adjacent reference copper on one or both sides"
                                ),
                            }
                        )
                        continue

                    # Check if ANY valid pair (r1 in refs_l1, r2 in refs_l2) is continuously bridged!
                    bridged = False
                    same_net_pair_exists = False
                    nearby_wrong_vias: list[dict[str, Any]] = []

                    # Fast check: shared exact component_id (same reference plane on both sides!)
                    for r1 in refs_l1:
                        for r2 in refs_l2:
                            if r1.component_id == r2.component_id:
                                bridged = True
                                break
                        if bridged:
                            break
                    if bridged:
                        continue

                    # Check same-net stitch vias / PTH pads within max_stitch_mm
                    best_bridge_dist: float | None = None
                    for r1 in refs_l1:
                        for r2 in refs_l2:
                            if r1.net != r2.net:
                                continue
                            same_net_pair_exists = True
                            # Check vias of net r1.net within max_stitch_mm
                            for sv in ir.vias:
                                if sv.net != r1.net:
                                    continue
                                dist = math.hypot(sv.x_mm - v.x_mm, sv.y_mm - v.y_mm)
                                if dist > max_stitch_mm + 1e-9:
                                    continue
                                spans_both = (r1.layer in sv.span_layers) and (r2.layer in sv.span_layers)
                                touches_r1 = sv.contacts.get(r1.layer) == r1.component_id
                                touches_r2 = sv.contacts.get(r2.layer) == r2.component_id
                                if spans_both and touches_r1 and touches_r2:
                                    bridged = True
                                    best_bridge_dist = dist if best_bridge_dist is None else min(best_bridge_dist, dist)
                                    break
                                nearby_wrong_vias.append(
                                    {
                                        "via_id": sv.via_id,
                                        "distance_mm": round(dist, 4),
                                        "span_layers": sv.span_layers,
                                        "contacts": sv.contacts,
                                        "required": {r1.layer: r1.component_id, r2.layer: r2.component_id},
                                    }
                                )
                            if bridged:
                                break
                            # Also check plated through-hole pads of net r1.net within max_stitch_mm
                            for p in ir.pads:
                                if not p.is_thru or p.net != r1.net:
                                    continue
                                dist = math.hypot(p.center_mm[0] - v.x_mm, p.center_mm[1] - v.y_mm)
                                if dist > max_stitch_mm + 1e-9:
                                    continue
                                if (
                                    p.component_ids.get(r1.layer) == r1.component_id
                                    and p.component_ids.get(r2.layer) == r2.component_id
                                ):
                                    bridged = True
                                    best_bridge_dist = dist if best_bridge_dist is None else min(best_bridge_dist, dist)
                                    break
                            if bridged:
                                break
                        if bridged:
                            break

                    if bridged:
                        if best_bridge_dist is not None:
                            sig_worst_stitch = max(sig_worst_stitch, best_bridge_dist)
                        continue

                    # Check different-net decoupling capacitor bridge within max_stitch_mm
                    diff_net_pair_exists = any(r1.net != r2.net for r1 in refs_l1 for r2 in refs_l2)
                    if diff_net_pair_exists:
                        for r1 in refs_l1:
                            for r2 in refs_l2:
                                if r1.net == r2.net:
                                    continue
                                for cb in cap_bridges:
                                    cx, cy = cb["center_mm"]
                                    dist = math.hypot(cx - v.x_mm, cy - v.y_mm)
                                    if dist > max_stitch_mm + 1e-9:
                                        continue
                                    pa, pb = cb["pad_a"], cb["pad_b"]
                                    # Match (pa -> r1, pb -> r2) or (pa -> r2, pb -> r1)
                                    for p_r1, p_r2 in ((pa, pb), (pb, pa)):
                                        if p_r1.net != r1.net or p_r2.net != r2.net:
                                            continue
                                        c1_ok = any(
                                            _components_connected(comp_adj, cid, r1.component_id)
                                            for cid in p_r1.component_ids.values()
                                        )
                                        c2_ok = any(
                                            _components_connected(comp_adj, cid, r2.component_id)
                                            for cid in p_r2.component_ids.values()
                                        )
                                        if c1_ok and c2_ok:
                                            bridged = True
                                            best_bridge_dist = dist if best_bridge_dist is None else min(best_bridge_dist, dist)
                                            break
                                    if bridged:
                                        break
                                if bridged:
                                    break
                            if bridged:
                                break

                    if bridged:
                        if best_bridge_dist is not None:
                            sig_worst_stitch = max(sig_worst_stitch, best_bridge_dist)
                        continue

                    if same_net_pair_exists:
                        code = "RETURN_STITCH_VIA_DISCONNECTED" if nearby_wrong_vias else "RETURN_STITCH_VIA_MISSING"
                        findings.append(
                            {
                                "code": code,
                                "severity": "error",
                                "net": sig_net,
                                "via_id": v.via_id,
                                "transition_layers": [l1, l2],
                                "witness_mm": [round(v.x_mm, 4), round(v.y_mm, 4)],
                                "max_stitch_via_mm": max_stitch_mm,
                                "required_reference_components": {
                                    l1: [{"layer": r.layer, "net": r.net, "component_id": r.component_id} for r in refs_l1],
                                    l2: [{"layer": r.layer, "net": r.net, "component_id": r.component_id} for r in refs_l2],
                                },
                                "rejected_nearby_vias": nearby_wrong_vias,
                                "message": (
                                    f"Signal via {v.via_id} ({sig_net}: {l1}->{l2}) at ({v.x_mm:.3f}, {v.y_mm:.3f}) mm "
                                    + (
                                        "has nearby reference via(s) that do NOT bridge both required copper components/layers"
                                        if nearby_wrong_vias
                                        else f"has no reference stitch via within {max_stitch_mm:.2f} mm"
                                    )
                                ),
                            }
                        )
                    else:
                        findings.append(
                            {
                                "code": "RETURN_CAP_BRIDGE_MISSING",
                                "severity": "error",
                                "net": sig_net,
                                "via_id": v.via_id,
                                "transition_layers": [l1, l2],
                                "witness_mm": [round(v.x_mm, 4), round(v.y_mm, 4)],
                                "max_stitch_via_mm": max_stitch_mm,
                                "required_reference_components": {
                                    l1: [{"layer": r.layer, "net": r.net, "component_id": r.component_id} for r in refs_l1],
                                    l2: [{"layer": r.layer, "net": r.net, "component_id": r.component_id} for r in refs_l2],
                                },
                                "message": (
                                    f"Cross-net reference transition at via {v.via_id} ({sig_net}: {l1}->{l2}) "
                                    f"at ({v.x_mm:.3f}, {v.y_mm:.3f}) mm lacks a connected decoupling capacitor bridge "
                                    f"within {max_stitch_mm:.2f} mm"
                                ),
                            }
                        )

        total_launch_voids_excluded += sig_launch_voids_excluded
        worst_void_global = max(worst_void_global, sig_worst_void)
        worst_cum_void_global = max(worst_cum_void_global, sig_cum_void)
        worst_stitch_global = max(worst_stitch_global, sig_worst_stitch)
        worst_void_by_sig[sig_net] = sig_worst_void
        worst_cum_void_by_sig[sig_net] = sig_cum_void
        worst_stitch_by_sig[sig_net] = sig_worst_stitch

        sig_error_count = sum(1 for f in findings[sig_findings_start:] if f.get("severity", "error") == "error")
        signal_reports.append(
            {
                "net": sig_net,
                "reference_nets": primary_refs,
                "allow_cap_bridge_nets": cap_nets,
                "segments_checked": len(sig_segs),
                "transitions_checked": transitions_checked,
                "launch_pad_exclusion_mm": launch_excl_mm,
                "launch_voids_excluded_count": sig_launch_voids_excluded,
                "worst_void_mm": round(sig_worst_void, 4),
                "cumulative_void_mm": round(sig_cum_void, 4),
                "violation_count": sig_error_count,
                "pass": sig_error_count == 0,
            }
        )

    # Spec relaxation & threshold-fit-to-measurement audit
    spec_relaxations: list[dict[str, Any]] = []

    def _audit_relaxation(key: str, val: float, scope: str, measured: float | None) -> None:
        default_val = RELAXATION_DEFAULTS[key]
        if val > default_val + 1e-9:
            reason = f"{scope} sets {key}={val} > engineering default {default_val}"
            spec_relaxations.append(
                {
                    "key": key,
                    "scope": scope,
                    "spec_value": val,
                    "default_value": default_val,
                    "reason": reason,
                }
            )
            advice = (
                f"keep launch_pad_exclusion_mm <= {DEFAULT_LAUNCH_PAD_EXCLUSION_MM:g} mm "
                f"(hard ceiling {MAX_LAUNCH_PAD_EXCLUSION_MM:g} mm) so only immediate pad antipads are excluded."
                if key == "launch_pad_exclusion_mm"
                else "keep strict defaults or use launch_pad_exclusion_mm instead of widening return-path tolerances."
            )
            findings.append(
                {
                    "code": "SPEC_RELAXED",
                    "severity": "warning",
                    "key": key,
                    "scope": scope,
                    "spec_value": val,
                    "default_value": default_val,
                    "message": f"Spec threshold relaxed ({reason}); {advice}",
                }
            )
            if (
                measured is not None
                and measured > default_val + 1e-9
                and measured - 1e-9 <= val <= measured * 1.15 + 1e-9
            ):
                findings.append(
                    {
                        "code": "THRESHOLD_FIT_TO_MEASUREMENT",
                        "severity": "warning",
                        "key": key,
                        "scope": scope,
                        "spec_value": val,
                        "worst_measured": round(measured, 4),
                        "default_value": default_val,
                        "message": (
                            f"Relaxed threshold {key}={val} ({scope}) sits within +15% of worst measured "
                            f"{measured:.4f} (> default {default_val}); appears fit to board defect rather than spec."
                        ),
                    }
                )

    for top_k, meas_val in (
        ("max_void_mm", worst_void_global),
        ("max_return_detour_mm", worst_stitch_global),
        ("max_cumulative_void_mm", worst_cum_void_global),
        ("stitch_via_radius_mm", worst_stitch_global),
        ("max_stitch_via_mm", worst_stitch_global),
        ("max_stitch_mm", worst_stitch_global),
        ("launch_pad_exclusion_mm", None),
    ):
        if top_k in spec and spec[top_k] is not None:
            val_f = float(spec[top_k])
            _audit_relaxation(top_k, val_f, "global", meas_val)
            if top_k == "launch_pad_exclusion_mm" and val_f > MAX_LAUNCH_PAD_EXCLUSION_MM + 1e-9:
                findings.append(
                    {
                        "code": "LAUNCH_EXCLUSION_EXCESSIVE",
                        "severity": "error",
                        "key": "launch_pad_exclusion_mm",
                        "scope": "global",
                        "spec_value": val_f,
                        "max_allowed_mm": MAX_LAUNCH_PAD_EXCLUSION_MM,
                        "default_value": DEFAULT_LAUNCH_PAD_EXCLUSION_MM,
                        "message": (
                            f"global launch_pad_exclusion_mm={val_f:g} mm exceeds hard ceiling "
                            f"{MAX_LAUNCH_PAD_EXCLUSION_MM:g} mm (default {DEFAULT_LAUNCH_PAD_EXCLUSION_MM:g} mm); "
                            "cannot silently bypass return-path checking with excessive pad exclusion."
                        ),
                    }
                )

    for sig in spec["signals"]:
        sn = sig["net"]
        if sn in unavailable:
            continue
        for sig_k, meas_val in (
            ("max_void_mm", worst_void_by_sig.get(sn)),
            ("max_return_detour_mm", worst_stitch_by_sig.get(sn)),
            ("max_cumulative_void_mm", worst_cum_void_by_sig.get(sn)),
            ("stitch_via_radius_mm", worst_stitch_by_sig.get(sn)),
            ("max_stitch_via_mm", worst_stitch_by_sig.get(sn)),
            ("max_stitch_mm", worst_stitch_by_sig.get(sn)),
            ("launch_pad_exclusion_mm", None),
        ):
            if sig_k in sig and sig[sig_k] is not None:
                val_f = float(sig[sig_k])
                _audit_relaxation(sig_k, val_f, f"signal:{sn}", meas_val)
                if sig_k == "launch_pad_exclusion_mm" and val_f > MAX_LAUNCH_PAD_EXCLUSION_MM + 1e-9:
                    findings.append(
                        {
                            "code": "LAUNCH_EXCLUSION_EXCESSIVE",
                            "severity": "error",
                            "net": sn,
                            "key": "launch_pad_exclusion_mm",
                            "scope": f"signal:{sn}",
                            "spec_value": val_f,
                            "max_allowed_mm": MAX_LAUNCH_PAD_EXCLUSION_MM,
                            "default_value": DEFAULT_LAUNCH_PAD_EXCLUSION_MM,
                            "message": (
                                f"signal:{sn} launch_pad_exclusion_mm={val_f:g} mm exceeds hard ceiling "
                                f"{MAX_LAUNCH_PAD_EXCLUSION_MM:g} mm (default {DEFAULT_LAUNCH_PAD_EXCLUSION_MM:g} mm); "
                                "cannot silently bypass return-path checking with excessive pad exclusion."
                            ),
                        }
                    )

    error_findings = [f for f in findings if f.get("severity", "error") == "error"]
    exit_code = combine_exit_codes([EXIT_VALIDATION_INCOMPLETE if unavailable else EXIT_PASS,
                                    EXIT_DESIGN_VIOLATION if error_findings else EXIT_PASS])
    status_name = EXIT_STATUS_NAMES[exit_code]
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status_name,
        "exit_code": exit_code,
        "spec_sha256": computed_spec_sha,
        "input_hashes": input_hashes,
        "solver_version": {
            "return_path_gate": "v6.2.1",
            "em_geometry_ir": SCHEMA_VERSION,
            "shapely": shapely.__version__,
        },
        "launch_pad_exclusion_mm": global_launch_excl,
        "launch_voids_excluded_count": total_launch_voids_excluded,
        "spec_relaxations": spec_relaxations,
        "expected_scope": {"signals": [s["net"] for s in spec["signals"]]},
        "executed_scope": {
            "signals": [r["net"] for r in signal_reports],
            "total_segments_checked": sum(r["segments_checked"] for r in signal_reports),
            "total_transitions_checked": sum(r["transitions_checked"] for r in signal_reports),
            "launch_pad_exclusion_mm": global_launch_excl,
            "launch_voids_excluded_count": total_launch_voids_excluded,
            "cap_bridges_available": [cb["ref"] for cb in cap_bridges],
        },
        "validity_band_hz": [0.0, 0.0],
        "convergence": {"component_based_exact": True},
        "signals": signal_reports,
        "validation_errors": list(unavailable.values()),
        "findings": findings,
        "summary": {
            "status": status_name,
            "exit_code": exit_code,
            "signals_expected": len(spec["signals"]),
            "signals_executed": len(signal_reports),
            "finding_count": len(findings),
            "error_count": len(error_findings),
            "warning_count": len(findings) - len(error_findings),
            "spec_relaxation_count": len(spec_relaxations),
            "launch_voids_excluded_count": total_launch_voids_excluded,
            "validation_error_count": len(unavailable),
        },
        "artifacts": {},
        "wall_s": round(time.perf_counter() - t0, 4),
        "peak_rss_bytes": peak_rss_bytes(),
    }


# ---------------------------------------------------------------------------
# Self-Test Suite
# ---------------------------------------------------------------------------


def _make_4l_pcb(
    *,
    split_in1: bool = False,
    bridge_in1: bool = False,
    in1_present: bool = True,
    in2_net: str = "GND",
    stitch_via_layers: tuple[str, str] | None = ("F.Cu", "B.Cu"),
    include_cap_bridge: bool = False,
) -> str:
    """Generate minimal deterministic 4-layer KiCad PCB for return-path self-tests."""
    in1_zone = ""
    if in1_present:
        if split_in1 and not bridge_in1:
            in1_zone = """
  (zone (net 1) (net_name "GND") (layer "In1.Cu")
    (filled_polygon (layer "In1.Cu")
      (pts (xy 0 0) (xy 9.8 0) (xy 9.8 20) (xy 0 20))
    )
    (filled_polygon (layer "In1.Cu")
      (pts (xy 10.2 0) (xy 20 0) (xy 20 20) (xy 10.2 20))
    )
  )"""
        elif split_in1 and bridge_in1:
            # Same split, but with an actual real copper bridge connecting left & right halves
            in1_zone = """
  (zone (net 1) (net_name "GND") (layer "In1.Cu")
    (filled_polygon (layer "In1.Cu")
      (pts (xy 0 0) (xy 9.8 0) (xy 9.8 20) (xy 0 20))
    )
    (filled_polygon (layer "In1.Cu")
      (pts (xy 10.2 0) (xy 20 0) (xy 20 20) (xy 10.2 20))
    )
  )
  (segment (start 9.5 10) (end 10.5 10) (width 1.0) (layer "In1.Cu") (net 1))"""
        else:
            in1_zone = """
  (zone (net 1) (net_name "GND") (layer "In1.Cu")
    (filled_polygon (layer "In1.Cu")
      (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))
    )
  )"""

    in2_net_id = 1 if in2_net == "GND" else 3
    in2_zone = f"""
  (zone (net {in2_net_id}) (net_name "{in2_net}") (layer "In2.Cu")
    (filled_polygon (layer "In2.Cu")
      (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))
    )
  )"""

    stitch_via = ""
    if stitch_via_layers is not None:
        l1, l2 = stitch_via_layers
        blind_tok = " blind" if (l1, l2) != ("F.Cu", "B.Cu") else ""
        stitch_via = f'\n  (via{blind_tok} (at 15 11.0) (size 0.5) (drill 0.25) (layers "{l1}" "{l2}") (net 1))'

    cap_fp = ""
    if include_cap_bridge:
        cap_fp = """
  (footprint "C_0402" (layer "F.Cu") (at 15 11.0)
    (property "Reference" "C1")
    (property "Value" "100nF")
    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "GND"))
    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "VCC_3V3"))
  )
  (via (at 14.5 11.0) (size 0.45) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1))
  (via (at 15.5 11.0) (size 0.45) (drill 0.2) (layers "F.Cu" "B.Cu") (net 3))"""

    return f"""(kicad_pcb
  (version 20241229)
  (generator "selftest")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (1 "In1.Cu" power)
    (2 "In2.Cu" power)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup
    (stackup
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "prepreg") (thickness 0.2))
      (layer "In1.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 2" (type "core") (thickness 1.06))
      (layer "In2.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 3" (type "prepreg") (thickness 0.2))
      (layer "B.Cu" (type "copper") (thickness 0.035))
    )
  )
  (net 0 "")
  (net 1 "GND")
  (net 2 "CLK")
  (net 3 "VCC_3V3")
  (gr_rect (start 0 0) (end 20 20) (layer "Edge.Cuts")){in1_zone}{in2_zone}
  (segment (start 2 10) (end 15 10) (width 0.15) (layer "F.Cu") (net 2))
  (via (at 15 10) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 2))
  (segment (start 15 10) (end 18 10) (width 0.15) (layer "B.Cu") (net 2)){stitch_via}{cap_fp}
)
"""


def _run_self_test() -> dict[str, Any]:
    t0 = time.perf_counter()
    checks: list[dict[str, Any]] = []
    all_ok = True

    base_spec = {
        "signals": [
            {
                "net": "CLK",
                "reference_nets": ["GND"],
                "max_void_mm": 0.5,
                "max_stitch_via_mm": 2.0,
            }
        ]
    }

    with tempfile.TemporaryDirectory(prefix="return_path_selftest_") as td:
        tmp = Path(td)

        # Case 1: Clean 4L clock over continuous In1.Cu GND + valid full-span stitch via -> exit 0
        p1 = tmp / "clean.kicad_pcb"
        p1.write_text(_make_4l_pcb(split_in1=False, stitch_via_layers=("F.Cu", "B.Cu")), encoding="utf-8")
        ir1 = extract_board_ir(p1)
        example = subprocess.check_output([sys.executable, __file__, "--example-spec"], text=True)
        example_parsed = json.loads(example)
        r_ex = run_return_path_audit(ir1, example_parsed)
        ex_codes = {f.get("code") for f in r_ex.get("findings", [])}
        ok_ex_rej = (
            example_parsed.get("_example_template") is True
            and r_ex["exit_code"] == EXIT_VALIDATION_INCOMPLETE
            and "EXAMPLE_SPEC_UNMODIFIED" in ex_codes
            and isinstance(r_ex.get("spec_sha256"), str)
            and len(r_ex["spec_sha256"]) == 64
            and isinstance(r_ex.get("summary"), dict)
        )
        checks.append({"name": "unmodified_example_spec_rejected_exit4", "pass": ok_ex_rej, "exit_code": r_ex["exit_code"]})
        all_ok = all_ok and ok_ex_rej

        custom_example = {k: v for k, v in example_parsed.items() if k != "_example_template"}
        errors = validate_return_spec(ir1, custom_example)
        checks.append({"name": "example_spec_passes_strict_validator", "pass": not errors})
        all_ok = all_ok and not errors
        r1 = run_return_path_audit(ir1, base_spec)
        ok1 = (
            r1["exit_code"] == EXIT_PASS
            and len(r1["findings"]) == 0
            and isinstance(r1.get("spec_sha256"), str)
            and len(r1["spec_sha256"]) == 64
            and isinstance(r1.get("summary"), dict)
            and r1["summary"].get("status") == "PASS"
        )
        checks.append({"name": "clean_4l_continuous_and_valid_stitch", "pass": ok1, "exit_code": r1["exit_code"]})
        all_ok = all_ok and ok1

        # A window in one connected plane crosses the join of two collinear tracks.
        coupon = p1.read_text().replace(
            "(segment (start 2 10) (end 15 10)",
            '(segment (start 2 10) (end 10 10) (width 0.15) (layer "F.Cu") (net 2))'
            " (segment (start 10 10) (end 15 10)",
        ).replace("(pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))",
                  "(pts (xy 0 0) (xy 9.6 0) (xy 9.6 12) (xy 10.4 12) (xy 10.4 0)"
                  " (xy 20 0) (xy 20 20) (xy 0 20))", 1)
        gap_board = tmp / "chain.kicad_pcb"
        gap_board.write_text(coupon)
        gaps = run_return_path_audit(extract_board_ir(gap_board), base_spec)["findings"]
        ok = any(f["code"] == "RETURN_VOID_EXCEEDED" and f["max_gap_mm"] == 0.8
                 and len(f.get("segment_ids", [])) == 2 for f in gaps)
        checks.append({"name": "void_across_track_junction", "pass": ok})
        all_ok = all_ok and ok

        # Case 2: Clock crossing real In1.Cu GND split (0.4 mm gap < 0.5 mm max_void!) -> exit 3 SPLIT_CROSSING
        p2 = tmp / "split.kicad_pcb"
        p2.write_text(_make_4l_pcb(split_in1=True, bridge_in1=False, stitch_via_layers=("F.Cu", "B.Cu")), encoding="utf-8")
        r2 = run_return_path_audit(extract_board_ir(p2), base_spec)
        split_f = [f for f in r2["findings"] if f["code"] == "RETURN_PLANE_SPLIT_CROSSING"]
        ok2 = (
            r2["exit_code"] == EXIT_DESIGN_VIOLATION
            and len(split_f) >= 1
            and 9.7 <= split_f[0]["witness_mm"][0] <= 10.3
        )
        checks.append(
            {
                "name": "plane_split_crossing_detected",
                "pass": ok2,
                "exit_code": r2["exit_code"],
                "witness_mm": split_f[0]["witness_mm"] if split_f else None,
                "touched_components": split_f[0]["touched_components"] if split_f else None,
            }
        )
        all_ok = all_ok and ok2

        mixed = run_return_path_audit(extract_board_ir(p2), {
            "reference_nets": ["GND"], "max_stitch_mm": 2.0,
            "signals": [{"net": "CLK", "max_stitch_mm": 1.5}, {"net": "GND"}, {"net": "MISSING"}],
        })
        ok = (mixed["exit_code"] == EXIT_VALIDATION_INCOMPLETE
              and mixed["executed_scope"]["signals"] == ["CLK"]
              and len(mixed["validation_errors"]) == 2
              and any(f["code"] == "RETURN_PLANE_SPLIT_CROSSING" for f in mixed["findings"]))
        checks.append({"name": "routed_findings_preserved_with_unavailable_signals", "pass": ok})
        all_ok = all_ok and ok

        # Case 3: Signal layer transition with blind stitch via touching ONLY F.Cu..In1.Cu -> exit 3 DISCONNECTED
        p3 = tmp / "blind_stitch.kicad_pcb"
        p3.write_text(_make_4l_pcb(split_in1=False, stitch_via_layers=("F.Cu", "In1.Cu")), encoding="utf-8")
        r3 = run_return_path_audit(extract_board_ir(p3), base_spec)
        disc_f = [f for f in r3["findings"] if f["code"] == "RETURN_STITCH_VIA_DISCONNECTED"]
        ok3 = r3["exit_code"] == EXIT_DESIGN_VIOLATION and len(disc_f) == 1
        checks.append(
            {
                "name": "blind_stitch_via_disconnected_detected",
                "pass": ok3,
                "exit_code": r3["exit_code"],
                "finding_code": disc_f[0]["code"] if disc_f else None,
            }
        )
        all_ok = all_ok and ok3

        # Case 4: Signal with NO adjacent reference plane -> exit 3 MISSING_ADJACENT_REFERENCE (NOT exit 0!)
        p4 = tmp / "no_ref.kicad_pcb"
        p4.write_text(_make_4l_pcb(in1_present=False, stitch_via_layers=("F.Cu", "B.Cu")), encoding="utf-8")
        r4 = run_return_path_audit(extract_board_ir(p4), base_spec)
        miss_f = [f for f in r4["findings"] if f["code"] == "MISSING_ADJACENT_REFERENCE"]
        ok4 = r4["exit_code"] == EXIT_DESIGN_VIOLATION and len(miss_f) >= 1
        checks.append(
            {
                "name": "missing_adjacent_reference_fails_closed",
                "pass": ok4,
                "exit_code": r4["exit_code"],
                "finding_codes": sorted({f["code"] for f in r4["findings"]}),
            }
        )
        all_ok = all_ok and ok4

        # Case 5: Adding a real copper bridge across the In1.Cu split + valid stitch via clears violation -> exit 0
        p5 = tmp / "bridged.kicad_pcb"
        p5.write_text(_make_4l_pcb(split_in1=True, bridge_in1=True, stitch_via_layers=("F.Cu", "B.Cu")), encoding="utf-8")
        r5 = run_return_path_audit(extract_board_ir(p5), base_spec)
        ok5 = r5["exit_code"] == EXIT_PASS and len(r5["findings"]) == 0
        checks.append({"name": "real_copper_bridge_clears_split", "pass": ok5, "exit_code": r5["exit_code"]})
        all_ok = all_ok and ok5

        # Case 6: Different-net transition (In1.Cu=GND -> In2.Cu=VCC_3V3): fails without cap, passes with cap
        cap_spec = {
            "signals": [
                {
                    "net": "CLK",
                    "reference_nets": ["GND"],
                    "allow_cap_bridge_nets": ["VCC_3V3"],
                    "max_void_mm": 0.5,
                    "max_stitch_via_mm": 2.0,
                }
            ]
        }
        p6a = tmp / "diff_ref_nocap.kicad_pcb"
        p6a.write_text(
            _make_4l_pcb(in2_net="VCC_3V3", stitch_via_layers=None, include_cap_bridge=False), encoding="utf-8"
        )
        r6a = run_return_path_audit(extract_board_ir(p6a), cap_spec)
        p6b = tmp / "diff_ref_withcap.kicad_pcb"
        p6b.write_text(
            _make_4l_pcb(in2_net="VCC_3V3", stitch_via_layers=None, include_cap_bridge=True), encoding="utf-8"
        )
        r6b = run_return_path_audit(extract_board_ir(p6b), cap_spec)
        ok6 = (
            r6a["exit_code"] == EXIT_DESIGN_VIOLATION
            and any(f["code"] == "RETURN_CAP_BRIDGE_MISSING" for f in r6a["findings"])
            and r6b["exit_code"] == EXIT_PASS
        )
        checks.append(
            {
                "name": "cross_net_cap_bridge_required_and_verified",
                "pass": ok6,
                "without_cap_exit": r6a["exit_code"],
                "with_cap_exit": r6b["exit_code"],
            }
        )
        all_ok = all_ok and ok6

        # Case 7: Missing declared net & unknown spec key -> exit 4
        ir_clean = extract_board_ir(p1)
        r7a = run_return_path_audit(
            ir_clean, {"signals": [{"net": "NONEXISTENT_NET", "reference_nets": ["GND"]}]}
        )
        r7b = run_return_path_audit(
            ir_clean, {"signals": [{"net": "CLK", "reference_nets": ["GND"]}], "bogus_typo_key": 1}
        )
        ok7 = r7a["exit_code"] == EXIT_VALIDATION_INCOMPLETE and r7b["exit_code"] == EXIT_VALIDATION_INCOMPLETE
        checks.append(
            {
                "name": "missing_net_and_unknown_key_fail_closed",
                "pass": ok7,
                "missing_net_exit": r7a["exit_code"],
                "unknown_key_exit": r7b["exit_code"],
            }
        )
        all_ok = all_ok and ok7

        # Case 8 (v6.2): THT launch pad antipad void excluded by default launch_pad_exclusion_mm=0.75, fails at 0.0
        p8 = tmp / "tht_launch.kicad_pcb"
        tht_pcb = _make_4l_pcb(split_in1=False, stitch_via_layers=("F.Cu", "B.Cu")).replace(
            "(pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))",
            "(pts (xy 0 0) (xy 1.0 0) (xy 1.0 11.2) (xy 3.0 11.2) (xy 3.0 0) (xy 20 0) (xy 20 20) (xy 0 20))",
            1,
        ).replace(
            '  (segment (start 2 10) (end 15 10)',
            '  (footprint "Conn:Pin1" (layer "F.Cu") (at 2 10)\n'
            '    (property "Reference" "J1")\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 1.4 1.4) (drill 0.8) (layers "*.Cu") (net 2 "CLK"))\n'
            '  )\n'
            '  (segment (start 2 10) (end 15 10)',
        )
        p8.write_text(tht_pcb, encoding="utf-8")
        ir8 = extract_board_ir(p8)
        r8_excl = run_return_path_audit(ir8, base_spec)
        r8_noexcl = run_return_path_audit(ir8, {**base_spec, "launch_pad_exclusion_mm": 0.0})
        ok8 = (
            r8_excl["exit_code"] == EXIT_PASS
            and r8_excl.get("launch_voids_excluded_count", 0) >= 1
            and r8_noexcl["exit_code"] == EXIT_DESIGN_VIOLATION
            and any(f["code"] == "RETURN_VOID_EXCEEDED" for f in r8_noexcl["findings"])
        )
        checks.append(
            {
                "name": "tht_launch_pad_exclusion_v62",
                "pass": ok8,
                "with_exclusion_rc": r8_excl["exit_code"],
                "excluded_count": r8_excl.get("launch_voids_excluded_count"),
                "without_exclusion_rc": r8_noexcl["exit_code"],
            }
        )
        all_ok = all_ok and ok8

        # Case 9 (v6.2): Spec relaxation & threshold-fit-to-measurement audit (0.80 mm void with max_void_mm=0.85)
        r9 = run_return_path_audit(
            extract_board_ir(gap_board),
            {"signals": [{"net": "CLK", "reference_nets": ["GND"]}], "max_void_mm": 0.85, "max_stitch_via_mm": 2.0},
        )
        r9_codes = {f["code"] for f in r9["findings"]}
        ok9 = (
            r9["exit_code"] == EXIT_PASS
            and len(r9.get("spec_relaxations", [])) == 1
            and "SPEC_RELAXED" in r9_codes
            and "THRESHOLD_FIT_TO_MEASUREMENT" in r9_codes
        )
        checks.append(
            {
                "name": "spec_relaxation_and_fit_to_measurement_audit_v62",
                "pass": ok9,
                "exit_code": r9["exit_code"],
                "finding_codes": sorted(r9_codes),
            }
        )
        all_ok = all_ok and ok9

    exit_code = EXIT_PASS if all_ok else EXIT_VALIDATION_INCOMPLETE
    return {
        "schema_version": SCHEMA_VERSION,
        "status": EXIT_STATUS_NAMES[exit_code],
        "exit_code": exit_code,
        "mode": "self_test",
        "solver_version": {
            "return_path_gate": "v6.2.1",
            "em_geometry_ir": SCHEMA_VERSION,
            "shapely": shapely.__version__,
        },
        "expected_scope": {"checks": len(checks)},
        "executed_scope": {"checks": len(checks)},
        "validity_band_hz": [0.0, 0.0],
        "convergence": {},
        "checks": checks,
        "findings": [c for c in checks if not c["pass"]],
        "summary": {
            "status": EXIT_STATUS_NAMES[exit_code],
            "exit_code": exit_code,
            "checks_passed": sum(1 for c in checks if c["pass"]),
            "checks_total": len(checks),
        },
        "artifacts": {},
        "wall_s": round(time.perf_counter() - t0, 4),
        "peak_rss_bytes": peak_rss_bytes(),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    t0 = time.perf_counter()
    parser = argparse.ArgumentParser(description="Real-Copper Connected-Component Return-Path Continuity Gate (v6.2.0)")
    parser.add_argument("--pcb", type=Path, help="Input KiCad 9/10 .kicad_pcb file")
    parser.add_argument("--ir", type=Path, help="Pre-extracted em_geometry_ir JSON file")
    parser.add_argument("--spec", type=Path, help="Return-path intent specification JSON (return_spec.json)")
    parser.add_argument("--out", type=Path, help="Optional output JSON report path")
    parser.add_argument("--example-spec", action="store_true", help="Print an example return-path spec as JSON")
    parser.add_argument("--self-test", action="store_true", help="Run built-in verification self-tests")
    args = parser.parse_args(argv)

    if args.example_spec:
        print(json.dumps(EXAMPLE_SPEC))
        return 0
    try:
        if dependency_error:
            res = {"schema_version": "v6.0.0", "status": "TOOL_MISSING", "exit_code": 1, "error": dependency_error}
        elif args.self_test:
            res = _run_self_test()
        else:
            if not args.spec or not args.spec.is_file():
                raise ValueError(f"Missing or unreadable --spec file: {args.spec}")
            if not args.pcb and not args.ir:
                raise ValueError("Provide either --pcb <board.kicad_pcb> or --ir <ir.json>")
            spec_raw = args.spec.read_bytes()
            spec_sha = hashlib.sha256(spec_raw).hexdigest()
            spec = json.loads(spec_raw.decode("utf-8"))
            ir = load_board_ir(args.ir) if args.ir else extract_board_ir(args.pcb)
            res = run_return_path_audit(ir, spec, spec_sha256=spec_sha)
            res["spec_sha256"] = spec_sha
            res.setdefault("input_hashes", {})["spec_sha256"] = spec_sha
    except Exception as exc:
        res = {
            "schema_version": SCHEMA_VERSION, "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc().splitlines()[-6:],
            "wall_s": round(time.perf_counter() - t0, 4), "peak_rss_bytes": peak_rss_bytes(),
        }
    res["tool_sha256"] = TOOL_SHA256
    res.setdefault("findings", [])
    if res["exit_code"] and not res["findings"]:
        details = res.get("validation_errors") or [res.get("error", res["status"])]
        res["findings"].extend({"code": res["status"], "detail": detail} for detail in details)
    res.setdefault(
        "summary",
        {
            "status": res.get("status"),
            "exit_code": res.get("exit_code"),
            "finding_count": len(res["findings"]),
        },
    )
    if args.out:
        res.setdefault("artifacts", {})["report_json"] = str(args.out)
    output = json.dumps(res, indent=2)
    if args.out:
        try:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(output + "\n", encoding="utf-8")
        except OSError as exc:
            res["artifacts"].pop("report_json")
            if res["exit_code"] not in (1, 5):
                res.update(status="VALIDATION_INCOMPLETE", exit_code=4)
            res["error"] = f"Failed to write report: {exc}"
            res["findings"].append({"code": "REPORT_WRITE_FAILED", "detail": res["error"]})
            output = json.dumps(res, indent=2)
    print(output)
    return int(res["exit_code"])


if __name__ == "__main__":
    sys.exit(main())

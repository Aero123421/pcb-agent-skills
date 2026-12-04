#!/usr/bin/env python3
"""Real-Copper Multi-Layer 2D Sheet Conduction + Hollow Via Barrel DC IR-Drop Gate (v7.0.0).

Solves exact per-layer 2D DC sheet conduction:
    -div(sigma(T) * t_layer * grad(V)) = j_inj
on BOTH supply (`VDD`/power) AND return (`GND`) real copper geometries, PLUS
global multi-net series commutation loops (`series_bridges` & `commutation_paths`)
coupled across intermediate nets (MOSFET switches, shunts, inductors, fuses, loads)
and hollow plated via/PTH barrels:
    R_barrel = rho(T) * L / A_plated
For round and slotted drills, A_plated is the difference between the outer
and inner capsule cross-sections at the specified plating thickness, and
rho(T) = rho_20 * (1 + alpha * (T - 20 C)).

v7.0.0 additions:
  - Multi-net series commutation path solver (`series_bridges` + `commutation_paths`):
    assembles ONE global coupled sparse conductance system G*v = i across all
    participating nets, separately reporting `total_loop_drop_mv`, `device_drop_mv`,
    `copper_only_drop_mv`, `copper_loss_w`, and per-via currents on ALL intermediate nets.
  - Zero-config static power-graph audit using `scipy.sparse.csgraph.maximum_flow`:
    detects single-via series bottlenecks (`drill_mm <= 0.40`, min-cut = 1 via) and
    unaudited power-path nets (`UNAUDITED_POWER_PATH_NET`, strict mode via
    `--strict-power-coverage`).
  - CLI `--plan` tool mode (exit 0) reporting derived `power_path_nets`, candidate
    `series_bridges`, and static `single_via_bottlenecks` without requiring a spec.

Numerical guarantees:
  - Per-connected-component sparse cut-cell finite-volume discretization with
    exact boundary face-overlap weighting and slit-safe edge validation (neither
    plane splits nor interior slots can ever be bridged).
  - Finite-area pad current injection and equipotential terminal voltage sensing
    (no point singularities).
  - Solves BOTH supply and return networks so every load reports true
    terminal-to-terminal drop:
        dV_load = (V_VRM+ - V_VRM-) - (V_load_VDD - V_load_GND) = vdd_drop + gnd_rise.
  - Verifies KCL current conservation (< 1e-4 relative error) and Tellegen
    power balance (< 1e-3 relative error); fails closed (exit 4) on numerical
    conservation violation, NaN/Inf, missing pad, or missing copper thickness.
  - Physical 0.5 mm x 0.5 mm patch-averaged hotspot power density (W/mm²) to
    avoid mesh-dependent corner singularities.

Unified Semantic Exit Codes (precedence: 5 > 1 > 4 > 3 > 6 > 0):
    0 = PASS
    1 = TOOL_MISSING
    3 = DESIGN_VIOLATION (IR drop exceeded, via overcurrent, single-via bottleneck, open rail, hotspot)
    4 = VALIDATION_INCOMPLETE (missing stackup/pad/spec, unknown key, NaN, KCL fail, unaudited power net in strict mode)
    5 = UNSOUND_TAMPER
    6 = EXTERNAL_CONFIRMATION
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import tempfile
import time
import traceback
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DC_IR_GATE_VERSION = "v7.0.0"


EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "v_nom": 3.3,
  "vrm_pos": "J1.1",
  "vrm_gnd": "J1.2",
  "loads": [{
    "ref": "U1",
    "vdd_pad": "U1.1",
    "gnd_pad": "U1.2",
    "current_a": 0.4,
    "max_drop_mv": 30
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

# The standalone template is also available without the numeric solver stack.
if __name__ == "__main__" and sys.argv[1:] == ["--example-spec"]:
    print(EXAMPLE_SPEC)
    sys.exit(0)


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


# Sibling import of em_geometry_ir (same scripts directory)
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

try:
    import numpy as np
    import scipy
    import scipy.sparse as sp
    import scipy.sparse.linalg as spla
    from scipy.sparse.csgraph import (
        breadth_first_order as csgraph_breadth_first_order,
        maximum_flow as csgraph_maximum_flow,
    )
    import shapely
    from shapely.geometry import LineString, Point, Polygon, box as shp_box
    from shapely.prepared import prep
except ImportError as exc:
    print(
        _report_json(
            {
                "schema_version": DC_IR_GATE_VERSION,
                "status": "TOOL_MISSING",
                "exit_code": 1,
                "error": f"Required numeric/geometry dependency missing: {exc}",
            },
            1,
        )
    )
    sys.exit(1)

try:
    from em_geometry_ir import (
        BoardIR,
        CopperComponent,
        COPPER_QUAD_SEGS,
        EXIT_DESIGN_VIOLATION,
        EXIT_EXTERNAL_CONFIRMATION,
        EXIT_PASS,
        EXIT_STATUS_NAMES,
        EXIT_TOOL_MISSING,
        EXIT_UNSOUND_TAMPER,
        EXIT_VALIDATION_INCOMPLETE,
        PadRecord,
        SCHEMA_VERSION,
        ViaRecord,
        _clean_polygons,
        build_component_connectivity_graph,
        combine_exit_codes,
        extract_board_ir,
        load_board_ir,
        peak_rss_bytes,
    )
except ImportError as exc:
    print(
        _report_json(
            {
                "schema_version": DC_IR_GATE_VERSION,
                "status": "TOOL_MISSING",
                "exit_code": 1,
                "error": f"Failed to import em_geometry_ir: {exc}",
            },
            1,
        )
    )
    sys.exit(1)


# ---------------------------------------------------------------------------
# Physical Constants & Spec Schema Allowlists
# ---------------------------------------------------------------------------

DEFAULT_RHO_20C_OHM_M = 1.724e-8  # IACS 100% annealed copper
DEFAULT_ALPHA_PER_K = 0.00393
DEFAULT_TEMP_C = 20.0
DEFAULT_VIA_PLATING_MM = 0.025
DEFAULT_MAX_VIA_CURRENT_A = 1.0
PTH_PIN_POWER_MIN_DRILL_MM = 0.9
DEFAULT_HOTSPOT_PATCH_MM = 0.5
SMALL_VIA_BOTTLENECK_MAX_DRILL_MM = 0.40
POWER_TRACK_MIN_WIDTH_MM = 0.50

ALLOWED_TOP_KEYS: set[str] = {
    "schema_version",
    "description",
    "notes",
    "rails",
    "series_bridges",
    "commutation_paths",
    "exempt_nets",
    "strict_power_coverage",
    "operating_mode",
    "vrm_pos",
    "vrm_gnd",
    "vrm_pos_layer",
    "vrm_gnd_layer",
    "vdd_net",
    "gnd_net",
    "v_nom",
    "loads",
    "ambient_temp_c",
    "rho_20c_ohm_m",
    "alpha_per_k",
    "via_plating_mm",
    "max_via_current_a",
    "max_pth_pin_current_a",
    "grid_mm",
    "hotspot_patch_mm",
    "max_hotspot_w_per_mm2",
    "stackup_override",
    "require_filled_zones",
}

ALLOWED_RAIL_KEYS: set[str] = {
    "name",
    "vrm_pos",
    "vrm_gnd",
    "vrm_pos_layer",
    "vrm_gnd_layer",
    "vdd_net",
    "gnd_net",
    "v_nom",
    "loads",
    "ambient_temp_c",
    "max_via_current_a",
    "max_pth_pin_current_a",
    "grid_mm",
    "max_hotspot_w_per_mm2",
    "notes",
}

ALLOWED_LOAD_KEYS: set[str] = {
    "ref",
    "vdd_pad",
    "gnd_pad",
    "vdd_layer",
    "gnd_layer",
    "current_a",
    "max_drop_mv",
    "notes",
}

ALLOWED_BRIDGE_KEYS: set[str] = {
    "id",
    "ref",
    "from_pad",
    "to_pad",
    "from_layer",
    "to_layer",
    "r_device_mohm",
    "kind",
    "notes",
}

ALLOWED_BRIDGE_KINDS: set[str] = {"switch", "shunt", "inductor", "fuse", "load"}

ALLOWED_COMMUTATION_PATH_KEYS: set[str] = {
    "name",
    "current_a",
    "max_copper_drop_mv",
    "max_via_current_a",
    "max_pth_pin_current_a",
    "source_pad",
    "return_pad",
    "source_layer",
    "return_layer",
    "conducting_bridges",
    "series_bridges",
    "ambient_temp_c",
    "grid_mm",
    "max_hotspot_w_per_mm2",
    "notes",
}


def _is_component_pth_entry(vc: dict[str, Any]) -> bool:
    """Return True if barrel entry belongs to a soldered through-hole component pad (`PTH:<ref>.<pin>`)."""
    return str(vc.get("kind", "")) == "pth_pad" or str(vc.get("via_id", "")).startswith("PTH:")


def _effective_pth_pin_limit_a(
    vc: dict[str, Any],
    spec_max_pth_pin_current_a: float | None = None,
) -> float:
    """Effective current limit for a soldered PTH component terminal pin.

    - Explicit spec `max_pth_pin_current_a` overrides automatic sizing when provided.
    - Power/terminal PTH pins (`drill_mm >= 0.9 mm`, solid soldered metal terminal pin):
      `max(10.0, 10.0 * drill_mm)` A (e.g., 12–15 A for 1.2–1.5 mm screw terminals).
    - Smaller header/signal PTH pins (`drill_mm < 0.9 mm`):
      linearly derated `<= 6.0 A` (`min(6.0, max(1.0, 6.0 * drill_mm / 0.9))`).
    """
    if spec_max_pth_pin_current_a is not None:
        return round(float(spec_max_pth_pin_current_a), 4)
    drill_mm = float(vc.get("drill_mm", 0.0) or 0.0)
    if drill_mm >= PTH_PIN_POWER_MIN_DRILL_MM:
        return round(max(10.0, 10.0 * drill_mm), 4)
    return round(min(6.0, max(1.0, 6.0 * (drill_mm / PTH_PIN_POWER_MIN_DRILL_MM))), 4)


def copper_resistivity_ohm_m(
    temp_c: float = DEFAULT_TEMP_C,
    rho_20c: float = DEFAULT_RHO_20C_OHM_M,
    alpha_per_k: float = DEFAULT_ALPHA_PER_K,
) -> float:
    return float(rho_20c * (1.0 + alpha_per_k * (temp_c - 20.0)))


def hollow_via_barrel_resistance_ohm(
    drill_mm: float,
    length_mm: float,
    plating_mm: float = DEFAULT_VIA_PLATING_MM,
    rho_ohm_m: float = DEFAULT_RHO_20C_OHM_M,
    drill_y_mm: float | None = None,
) -> float:
    """Resistance of a plated circular or capsule bore with the given outer drill dimensions."""
    minor, major = sorted((drill_mm, drill_mm if drill_y_mm is None else drill_y_mm))
    if minor <= 0 or length_mm <= 0 or plating_mm <= 0:
        raise ValueError("Barrel drill dimensions, length and plating must be positive")
    t = min(plating_mm, minor / 2)
    area_mm2 = math.pi * t * (minor - t) + 2 * t * (major - minor)
    return rho_ohm_m * length_mm * 1e3 / area_mm2


# ---------------------------------------------------------------------------
# Spec Normalization & Fail-Closed Validation
# ---------------------------------------------------------------------------


def _is_finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _normalize_pad_list(val: Any) -> list[str]:
    if isinstance(val, str):
        return [val.split("@", 1)[0]]
    if isinstance(val, dict) and isinstance(val.get("pad"), str):
        return [val["pad"].split("@", 1)[0]]
    if isinstance(val, list):
        out: list[str] = []
        for x in val:
            if isinstance(x, str):
                out.append(x.split("@", 1)[0])
            elif isinstance(x, dict) and isinstance(x.get("pad"), str):
                out.append(x["pad"].split("@", 1)[0])
            else:
                return []
        return out
    return []


def _normalize_pad_refs(
    val: Any,
    default_layer: Any,
    valid_layers: set[str],
    label: str,
    errors: list[str],
) -> tuple[list[str], dict[str, str | None]]:
    """Parse pad reference(s) with optional contact layer specification.

    Accepts:
      - "J1.1" (plain pad id)
      - "J1.1@F.Cu" (inline contact layer, or "@all" / "@*.Cu" for all layers)
      - {"pad": "J1.1", "layer": "F.Cu"} (structured terminal object)
      - A list of any of the above.
    """
    def _validate_layer_spec(lyr: Any, ctx: str) -> str | None:
        if lyr is None:
            return None
        if not isinstance(lyr, str) or not lyr.strip():
            errors.append(f"{ctx} has invalid contact layer: {lyr!r}")
            return None
        ls = lyr.strip()
        if ls in ("all", "*.Cu", "*"):
            return "*"
        if valid_layers and ls not in valid_layers:
            errors.append(f"{ctx} references unknown copper layer '{ls}' (valid: {sorted(valid_layers)})")
            return None
        return ls

    def_lyr = _validate_layer_spec(default_layer, f"{label}_layer")
    items: list[Any]
    if isinstance(val, (str, dict)):
        items = [val]
    elif isinstance(val, list):
        items = list(val)
    else:
        return [], {}

    pad_ids: list[str] = []
    pad_layers: dict[str, str | None] = {}
    for idx, item in enumerate(items):
        if isinstance(item, str):
            if "@" in item:
                pid_raw, lyr_raw = item.split("@", 1)
                pid = pid_raw.strip()
                lyr = _validate_layer_spec(lyr_raw, f"{label}[{idx}] ('{item}')")
            else:
                pid = item.strip()
                lyr = def_lyr
            if not pid:
                errors.append(f"{label}[{idx}] has empty pad id")
                continue
            pad_ids.append(pid)
            pad_layers[pid] = lyr
        elif isinstance(item, dict):
            unk = sorted(set(item.keys()) - {"pad", "layer"})
            if unk:
                errors.append(f"Unknown key(s) in {label}[{idx}]: {unk}")
            p_raw = item.get("pad")
            if not isinstance(p_raw, str) or not p_raw.strip():
                errors.append(f"{label}[{idx}] missing valid 'pad' string")
                continue
            if "@" in p_raw and "layer" not in item:
                pid_raw, lyr_raw = p_raw.split("@", 1)
                pid = pid_raw.strip()
                lyr = _validate_layer_spec(lyr_raw, f"{label}[{idx}] ('{p_raw}')")
            else:
                pid = p_raw.split("@", 1)[0].strip()
                lyr = _validate_layer_spec(item.get("layer", default_layer), f"{label}[{idx}].layer")
            pad_ids.append(pid)
            pad_layers[pid] = lyr
        else:
            errors.append(f"{label}[{idx}] must be a pad string or {{'pad': ..., 'layer': ...}} object")
            return [], {}
    return pad_ids, pad_layers


def _select_pad_contact_layers(
    ir: BoardIR,
    pad: PadRecord,
    req_layer: str | None,
    layer_names: list[str],
) -> list[str]:
    """Return the copper layer(s) on which an electrode contacts `pad`.

    - If `req_layer` is explicitly specified: restrict strictly to that layer (or all
      copper layers when `req_layer == '*'`).
    - If `req_layer` is omitted on a through-hole pad (`pad.is_thru` with >= 2 copper
      layers): contact ONLY the footprint's mounting layer (or top-most present layer)
      so a single-sided probe/connection cannot artificially short opposite copper layers
      through an infinite-conductance electrode node and bypass the finite-resistance
      plated PTH barrel.
    """
    present = [l for l in layer_names if l in pad.component_ids]
    if not present:
        return []
    if req_layer == "*":
        return present
    if req_layer is not None:
        return [req_layer] if req_layer in pad.component_ids else []
    if pad.is_thru and len(present) >= 2:
        fp = ir.footprints.get(pad.ref)
        if fp is not None and fp.layer in pad.component_ids:
            return [fp.layer]
        return [present[0]]
    return present


def _validate_bridge_obj(
    b: Any,
    label: str,
    pad_index: dict[str, list[PadRecord]],
    errors: list[str],
    valid_layers: set[str] | None = None,
) -> dict[str, Any] | None:
    if not isinstance(b, dict):
        errors.append(f"{label} must be an object")
        return None
    unk = sorted(set(b.keys()) - ALLOWED_BRIDGE_KEYS)
    if unk:
        errors.append(f"Unknown key(s) in {label}: {unk}")
    bid = str(b.get("id") or "").strip()
    ref = str(b.get("ref") or bid).strip()
    if not bid:
        errors.append(f"{label} missing non-empty 'id'")
    if not ref:
        errors.append(f"{label} missing non-empty 'ref'")
    kind = str(b.get("kind") or "").strip().lower()
    if kind not in ALLOWED_BRIDGE_KINDS:
        errors.append(f"{label} ('{bid}') invalid kind {b.get('kind')!r}; expected one of {sorted(ALLOWED_BRIDGE_KINDS)}")
    r_mohm = b.get("r_device_mohm")
    if not _is_finite_num(r_mohm) or float(r_mohm) < 0.0:
        errors.append(f"{label} ('{bid}') has invalid r_device_mohm: {r_mohm!r} (must be finite >= 0)")
        r_mohm = 0.0
    v_lyrs = valid_layers if valid_layers is not None else set()
    from_pads, from_layers = _normalize_pad_refs(b.get("from_pad"), b.get("from_layer"), v_lyrs, f"{label}('{bid}').from_pad", errors)
    to_pads, to_layers = _normalize_pad_refs(b.get("to_pad"), b.get("to_layer"), v_lyrs, f"{label}('{bid}').to_pad", errors)
    if not from_pads:
        errors.append(f"{label} ('{bid}') missing valid 'from_pad' pad ID(s)")
    if not to_pads:
        errors.append(f"{label} ('{bid}') missing valid 'to_pad' pad ID(s)")
    from_nets: set[str] = set()
    to_nets: set[str] = set()
    for pid in from_pads:
        if pid not in pad_index:
            errors.append(f"{label} ('{bid}') from_pad '{pid}' not found in PCB")
        else:
            for p in pad_index[pid]:
                if p.net:
                    from_nets.add(p.net)
    for pid in to_pads:
        if pid not in pad_index:
            errors.append(f"{label} ('{bid}') to_pad '{pid}' not found in PCB")
        else:
            for p in pad_index[pid]:
                if p.net:
                    to_nets.add(p.net)
    if len(from_nets) > 1:
        errors.append(f"{label} ('{bid}') from_pad spans multiple nets {sorted(from_nets)}")
    if len(to_nets) > 1:
        errors.append(f"{label} ('{bid}') to_pad spans multiple nets {sorted(to_nets)}")
    from_net = next(iter(from_nets), "")
    to_net = next(iter(to_nets), "")
    if from_pads and all(pid in pad_index for pid in from_pads) and not from_net:
        errors.append(f"{label} ('{bid}') from_pad {from_pads} has no assigned net")
    if to_pads and all(pid in pad_index for pid in to_pads) and not to_net:
        errors.append(f"{label} ('{bid}') to_pad {to_pads} has no assigned net")
    return {
        "id": bid or label,
        "ref": ref or bid or label,
        "from_pads": from_pads,
        "to_pads": to_pads,
        "from_layers": from_layers,
        "to_layers": to_layers,
        "from_net": from_net,
        "to_net": to_net,
        "r_device_mohm": float(r_mohm),
        "kind": kind or "switch",
    }


def _validate_dc_ir_spec_full(
    ir: BoardIR,
    spec: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Validate dc_ir_spec.json strictly; return (norm_rails, norm_bridges, norm_comm_paths, errors)."""
    errors: list[str] = []
    if not isinstance(spec, dict):
        return [], [], [], [f"dc_ir_spec root must be a JSON object, got {type(spec).__name__}"]

    unk_top = sorted(set(spec.keys()) - ALLOWED_TOP_KEYS)
    if unk_top:
        errors.append(f"Unknown top-level key(s) in dc_ir_spec: {unk_top}")

    for num_key in ("ambient_temp_c", "rho_20c_ohm_m", "alpha_per_k", "via_plating_mm", "max_via_current_a", "hotspot_patch_mm"):
        if num_key in spec:
            v = spec[num_key]
            if not _is_finite_num(v):
                errors.append(f"Spec '{num_key}' must be a finite number, got {v!r}")
            elif num_key != "ambient_temp_c" and float(v) <= 0:
                errors.append(f"Spec '{num_key}' must be > 0, got {v!r}")

    if "max_pth_pin_current_a" in spec and spec["max_pth_pin_current_a"] is not None:
        if not _is_finite_num(spec["max_pth_pin_current_a"]) or float(spec["max_pth_pin_current_a"]) <= 0:
            errors.append(
                f"Spec 'max_pth_pin_current_a' must be a finite positive number, got {spec['max_pth_pin_current_a']!r}"
            )

    if "grid_mm" in spec and spec["grid_mm"] is not None:
        if not _is_finite_num(spec["grid_mm"]) or float(spec["grid_mm"]) <= 0:
            errors.append(f"Spec 'grid_mm' must be a finite positive number, got {spec['grid_mm']!r}")

    if "max_hotspot_w_per_mm2" in spec and spec["max_hotspot_w_per_mm2"] is not None:
        if not _is_finite_num(spec["max_hotspot_w_per_mm2"]) or float(spec["max_hotspot_w_per_mm2"]) <= 0:
            errors.append(f"Spec 'max_hotspot_w_per_mm2' must be > 0, got {spec['max_hotspot_w_per_mm2']!r}")

    if "exempt_nets" in spec and spec["exempt_nets"] is not None:
        if not isinstance(spec["exempt_nets"], list) or not all(isinstance(x, str) for x in spec["exempt_nets"]):
            errors.append("Spec 'exempt_nets' must be a list of net name strings")

    if "strict_power_coverage" in spec and not isinstance(spec["strict_power_coverage"], bool):
        errors.append("Spec 'strict_power_coverage' must be a boolean")

    # Stackup thickness check: NEVER silently fake 1 oz copper!
    missing_cu = [l.name for l in ir.copper_layers if l.copper_thickness_mm is None or l.copper_thickness_mm <= 0]
    if missing_cu:
        errors.append(
            f"Missing copper thickness in PCB stackup for layers {missing_cu} "
            f"(stackup_provenance='{ir.stackup_provenance}'). Provide explicit stackup in PCB or stackup_override."
        )

    valid_layers = set(ir.copper_layer_names())
    pad_index: dict[str, list[PadRecord]] = defaultdict(list)
    for p in ir.pads:
        pad_index[p.pad_id].append(p)

    # Validate top-level series_bridges (optional)
    norm_bridges: list[dict[str, Any]] = []
    bridge_map: dict[str, dict[str, Any]] = {}
    if "series_bridges" in spec and spec["series_bridges"] is not None:
        if not isinstance(spec["series_bridges"], list):
            errors.append("'series_bridges' must be a list")
        else:
            for b_idx, b in enumerate(spec["series_bridges"]):
                nb = _validate_bridge_obj(b, f"series_bridges[{b_idx}]", pad_index, errors, valid_layers=valid_layers)
                if nb is not None:
                    if nb["id"] in bridge_map:
                        errors.append(f"Duplicate series_bridges id '{nb['id']}'")
                    bridge_map[nb["id"]] = nb
                    norm_bridges.append(nb)

    has_comm_paths = "commutation_paths" in spec and spec["commutation_paths"] is not None
    has_flat_rail = any(k in spec for k in ("vrm_pos", "vrm_gnd", "loads"))

    raw_rails: list[dict[str, Any]] = []
    if "rails" in spec:
        if not isinstance(spec["rails"], list):
            errors.append("'rails' must be a list")
        elif len(spec["rails"]) == 0 and not has_comm_paths:
            errors.append("'rails' must be a non-empty list")
        else:
            for idx, r in enumerate(spec["rails"]):
                if not isinstance(r, dict):
                    errors.append(f"rails[{idx}] must be an object")
                    continue
                unk = sorted(set(r.keys()) - ALLOWED_RAIL_KEYS)
                if unk:
                    errors.append(f"Unknown key(s) in rails[{idx}]: {unk}")
                raw_rails.append(r)
    elif has_flat_rail or not has_comm_paths:
        raw_rails.append(
            {
                "name": spec.get("vdd_net") or "RAIL_0",
                "vrm_pos": spec.get("vrm_pos"),
                "vrm_gnd": spec.get("vrm_gnd"),
                "vrm_pos_layer": spec.get("vrm_pos_layer"),
                "vrm_gnd_layer": spec.get("vrm_gnd_layer"),
                "vdd_net": spec.get("vdd_net"),
                "gnd_net": spec.get("gnd_net"),
                "v_nom": spec.get("v_nom", 3.3),
                "loads": spec.get("loads"),
            }
        )

    norm_rails: list[dict[str, Any]] = []

    for r_idx, r in enumerate(raw_rails):
        rname = str(r.get("name") or f"RAIL_{r_idx}")
        vrm_pos_ids, vrm_pos_layers = _normalize_pad_refs(
            r.get("vrm_pos"), r.get("vrm_pos_layer"), valid_layers, f"Rail '{rname}'.vrm_pos", errors
        )
        vrm_gnd_ids, vrm_gnd_layers = _normalize_pad_refs(
            r.get("vrm_gnd"), r.get("vrm_gnd_layer"), valid_layers, f"Rail '{rname}'.vrm_gnd", errors
        )
        if not vrm_pos_ids:
            errors.append(f"Rail '{rname}' missing valid 'vrm_pos' pad ID(s)")
        if not vrm_gnd_ids:
            errors.append(f"Rail '{rname}' missing valid 'vrm_gnd' pad ID(s)")

        v_nom = r.get("v_nom", spec.get("v_nom", 3.3))
        if not _is_finite_num(v_nom) or float(v_nom) <= 0:
            errors.append(f"Rail '{rname}' has invalid v_nom: {v_nom!r}")
            v_nom = 3.3

        for pid in vrm_pos_ids:
            if pid not in pad_index:
                errors.append(f"Rail '{rname}' vrm_pos pad '{pid}' not found in PCB")
        for pid in vrm_gnd_ids:
            if pid not in pad_index:
                errors.append(f"Rail '{rname}' vrm_gnd pad '{pid}' not found in PCB")

        vdd_net = r.get("vdd_net")
        if not vdd_net and vrm_pos_ids and vrm_pos_ids[0] in pad_index:
            vdd_net = pad_index[vrm_pos_ids[0]][0].net
        gnd_net = r.get("gnd_net")
        if not gnd_net and vrm_gnd_ids and vrm_gnd_ids[0] in pad_index:
            gnd_net = pad_index[vrm_gnd_ids[0]][0].net

        if not vdd_net or vdd_net not in ir.all_nets:
            errors.append(f"Rail '{rname}' supply net '{vdd_net}' missing or not found in PCB")
        if not gnd_net or gnd_net not in ir.all_nets:
            errors.append(f"Rail '{rname}' ground net '{gnd_net}' missing or not found in PCB")
        if vdd_net and gnd_net and vdd_net == gnd_net:
            errors.append(f"Rail '{rname}' supply net and ground net are identical ('{vdd_net}')")

        loads = r.get("loads")
        if not isinstance(loads, list) or len(loads) == 0:
            errors.append(f"Rail '{rname}' must declare a non-empty 'loads' list")
            loads = []

        norm_loads: list[dict[str, Any]] = []
        for l_idx, ld in enumerate(loads):
            if not isinstance(ld, dict):
                errors.append(f"Rail '{rname}' loads[{l_idx}] must be an object")
                continue
            unk = sorted(set(ld.keys()) - ALLOWED_LOAD_KEYS)
            if unk:
                errors.append(f"Unknown key(s) in rail '{rname}' loads[{l_idx}]: {unk}")
            lref = str(ld.get("ref") or f"LOAD_{l_idx}")
            vp_ids, vp_layers = _normalize_pad_refs(
                ld.get("vdd_pad"), ld.get("vdd_layer"), valid_layers, f"Rail '{rname}' load '{lref}'.vdd_pad", errors
            )
            gp_ids, gp_layers = _normalize_pad_refs(
                ld.get("gnd_pad"), ld.get("gnd_layer"), valid_layers, f"Rail '{rname}' load '{lref}'.gnd_pad", errors
            )
            if not vp_ids:
                errors.append(f"Rail '{rname}' load '{lref}' missing 'vdd_pad'")
            if not gp_ids:
                errors.append(f"Rail '{rname}' load '{lref}' missing 'gnd_pad'")
            for pid in vp_ids:
                if pid not in pad_index:
                    errors.append(f"Rail '{rname}' load '{lref}' vdd_pad '{pid}' not found in PCB")
                elif vdd_net and pad_index[pid][0].net != vdd_net:
                    errors.append(
                        f"Rail '{rname}' load '{lref}' vdd_pad '{pid}' belongs to net '{pad_index[pid][0].net}', expected '{vdd_net}'"
                    )
            for pid in gp_ids:
                if pid not in pad_index:
                    errors.append(f"Rail '{rname}' load '{lref}' gnd_pad '{pid}' not found in PCB")
                elif gnd_net and pad_index[pid][0].net != gnd_net:
                    errors.append(
                        f"Rail '{rname}' load '{lref}' gnd_pad '{pid}' belongs to net '{pad_index[pid][0].net}', expected '{gnd_net}'"
                    )

            curr = ld.get("current_a")
            mdrop = ld.get("max_drop_mv")
            if not _is_finite_num(curr) or float(curr) <= 0:
                errors.append(f"Rail '{rname}' load '{lref}' has invalid current_a: {curr!r}")
            if not _is_finite_num(mdrop) or float(mdrop) <= 0:
                errors.append(f"Rail '{rname}' load '{lref}' has invalid max_drop_mv: {mdrop!r}")

            norm_loads.append(
                {
                    "ref": lref,
                    "key": (r_idx, l_idx, lref, tuple(vp_ids), tuple(gp_ids)),
                    "vdd_pads": vp_ids,
                    "gnd_pads": gp_ids,
                    "vdd_layers": vp_layers,
                    "gnd_layers": gp_layers,
                    "current_a": float(curr) if _is_finite_num(curr) else 0.0,
                    "max_drop_mv": float(mdrop) if _is_finite_num(mdrop) else 0.0,
                }
            )

        if spec.get("require_filled_zones", True):
            for uz in ir.unfilled_copper_zones:
                if uz.get("net") in (vdd_net, gnd_net):
                    errors.append(
                        f"Rail '{rname}' net '{uz.get('net')}' has unfilled copper zone ({uz.get('context')})"
                    )

        # Check vertical z availability if any via/PTH connects multiple layers on vdd_net or gnd_net
        for net_check in (vdd_net, gnd_net):
            if not net_check:
                continue
            for v in ir.vias:
                if v.net == net_check and len(v.contacts) >= 2:
                    c_lyrs = sorted(v.contacts.keys(), key=lambda l: ir.copper_layer_names().index(l))
                    for la, lb in zip(c_lyrs[:-1], c_lyrs[1:]):
                        if ir.layer_z_span_mm(la, lb) is None:
                            errors.append(
                                f"Missing stackup z_mm/board_thickness_mm needed for via {v.via_id} span ({la}->{lb}) on net '{net_check}'"
                            )
                            break

        raw_rail_pth_lim = r.get("max_pth_pin_current_a", spec.get("max_pth_pin_current_a", None))
        if raw_rail_pth_lim is not None:
            if not _is_finite_num(raw_rail_pth_lim) or float(raw_rail_pth_lim) <= 0:
                errors.append(f"Rail '{rname}' has invalid max_pth_pin_current_a: {raw_rail_pth_lim!r}")
                raw_rail_pth_lim = None
            else:
                raw_rail_pth_lim = float(raw_rail_pth_lim)

        norm_rails.append(
            {
                "name": rname,
                "vrm_pos": vrm_pos_ids,
                "vrm_gnd": vrm_gnd_ids,
                "vrm_pos_layers": vrm_pos_layers,
                "vrm_gnd_layers": vrm_gnd_layers,
                "vdd_net": vdd_net,
                "gnd_net": gnd_net,
                "v_nom": float(v_nom),
                "loads": norm_loads,
                "ambient_temp_c": float(r.get("ambient_temp_c", spec.get("ambient_temp_c", DEFAULT_TEMP_C))),
                "max_via_current_a": float(
                    r.get("max_via_current_a", spec.get("max_via_current_a", DEFAULT_MAX_VIA_CURRENT_A))
                ),
                "max_pth_pin_current_a": raw_rail_pth_lim,
                "grid_mm": r.get("grid_mm", spec.get("grid_mm", None)),
                "max_hotspot_w_per_mm2": r.get("max_hotspot_w_per_mm2", spec.get("max_hotspot_w_per_mm2", None)),
            }
        )

    # Validate commutation_paths (optional v7 multi-net series paths)
    norm_comm_paths: list[dict[str, Any]] = []
    if has_comm_paths:
        raw_cps = spec["commutation_paths"]
        if not isinstance(raw_cps, list) or len(raw_cps) == 0:
            errors.append("'commutation_paths' must be a non-empty list when provided")
        else:
            for cp_idx, cp in enumerate(raw_cps):
                if not isinstance(cp, dict):
                    errors.append(f"commutation_paths[{cp_idx}] must be an object")
                    continue
                unk = sorted(set(cp.keys()) - ALLOWED_COMMUTATION_PATH_KEYS)
                if unk:
                    errors.append(f"Unknown key(s) in commutation_paths[{cp_idx}]: {unk}")
                cp_name = str(cp.get("name") or f"COMM_PATH_{cp_idx}")
                curr = cp.get("current_a")
                max_cu_mv = cp.get("max_copper_drop_mv")
                max_via_a = cp.get("max_via_current_a", spec.get("max_via_current_a", DEFAULT_MAX_VIA_CURRENT_A))
                raw_cp_pth_lim = cp.get("max_pth_pin_current_a", spec.get("max_pth_pin_current_a", None))
                if raw_cp_pth_lim is not None:
                    if not _is_finite_num(raw_cp_pth_lim) or float(raw_cp_pth_lim) <= 0:
                        errors.append(
                            f"Commutation path '{cp_name}' has invalid max_pth_pin_current_a: {raw_cp_pth_lim!r}"
                        )
                        raw_cp_pth_lim = None
                    else:
                        raw_cp_pth_lim = float(raw_cp_pth_lim)
                if not _is_finite_num(curr) or float(curr) <= 0:
                    errors.append(f"Commutation path '{cp_name}' has invalid current_a: {curr!r}")
                if not _is_finite_num(max_cu_mv) or float(max_cu_mv) <= 0:
                    errors.append(f"Commutation path '{cp_name}' has invalid max_copper_drop_mv: {max_cu_mv!r}")
                if not _is_finite_num(max_via_a) or float(max_via_a) <= 0:
                    errors.append(f"Commutation path '{cp_name}' has invalid max_via_current_a: {max_via_a!r}")
                    max_via_a = DEFAULT_MAX_VIA_CURRENT_A

                src_pads, src_layers = _normalize_pad_refs(
                    cp.get("source_pad"), cp.get("source_layer"), valid_layers, f"Commutation path '{cp_name}'.source_pad", errors
                )
                ret_pads, ret_layers = _normalize_pad_refs(
                    cp.get("return_pad"), cp.get("return_layer"), valid_layers, f"Commutation path '{cp_name}'.return_pad", errors
                )
                if not src_pads:
                    errors.append(f"Commutation path '{cp_name}' missing valid 'source_pad'")
                if not ret_pads:
                    errors.append(f"Commutation path '{cp_name}' missing valid 'return_pad'")
                src_nets: set[str] = set()
                ret_nets: set[str] = set()
                for pid in src_pads:
                    if pid not in pad_index:
                        errors.append(f"Commutation path '{cp_name}' source_pad '{pid}' not found in PCB")
                    else:
                        for p in pad_index[pid]:
                            if p.net:
                                src_nets.add(p.net)
                for pid in ret_pads:
                    if pid not in pad_index:
                        errors.append(f"Commutation path '{cp_name}' return_pad '{pid}' not found in PCB")
                    else:
                        for p in pad_index[pid]:
                            if p.net:
                                ret_nets.add(p.net)
                if len(src_nets) > 1:
                    errors.append(f"Commutation path '{cp_name}' source_pad spans multiple nets {sorted(src_nets)}")
                if len(ret_nets) > 1:
                    errors.append(f"Commutation path '{cp_name}' return_pad spans multiple nets {sorted(ret_nets)}")

                active_bridges: list[dict[str, Any]] = []
                seen_cp_bridge_ids: set[str] = set()

                def _register_cp_bridge(nb_obj: dict[str, Any]) -> None:
                    bid = str(nb_obj["id"])
                    if bid in seen_cp_bridge_ids:
                        errors.append(
                            f"Commutation path '{cp_name}' lists duplicate conducting bridge id '{bid}'"
                        )
                    else:
                        seen_cp_bridge_ids.add(bid)
                        active_bridges.append(nb_obj)

                if "conducting_bridges" in cp and cp["conducting_bridges"] is not None:
                    if not isinstance(cp["conducting_bridges"], list):
                        errors.append(f"Commutation path '{cp_name}' 'conducting_bridges' must be a list")
                    else:
                        for cb in cp["conducting_bridges"]:
                            if isinstance(cb, str):
                                if cb not in bridge_map:
                                    errors.append(
                                        f"Commutation path '{cp_name}' references unknown bridge id '{cb}' not in top-level 'series_bridges'"
                                    )
                                else:
                                    _register_cp_bridge(bridge_map[cb])
                            elif isinstance(cb, dict):
                                nb = _validate_bridge_obj(
                                    cb,
                                    f"commutation_paths[{cp_idx}].conducting_bridges",
                                    pad_index,
                                    errors,
                                    valid_layers=valid_layers,
                                )
                                if nb is not None:
                                    _register_cp_bridge(nb)
                            else:
                                errors.append(f"Commutation path '{cp_name}' conducting_bridges entry must be string id or object")

                if "series_bridges" in cp and cp["series_bridges"] is not None:
                    if not isinstance(cp["series_bridges"], list):
                        errors.append(f"Commutation path '{cp_name}' inline 'series_bridges' must be a list")
                    else:
                        for ib_idx, ib in enumerate(cp["series_bridges"]):
                            if isinstance(ib, str):
                                if ib not in bridge_map:
                                    errors.append(
                                        f"Commutation path '{cp_name}' references unknown bridge id '{ib}'"
                                    )
                                else:
                                    _register_cp_bridge(bridge_map[ib])
                            else:
                                nb = _validate_bridge_obj(
                                    ib,
                                    f"commutation_paths[{cp_idx}].series_bridges[{ib_idx}]",
                                    pad_index,
                                    errors,
                                    valid_layers=valid_layers,
                                )
                                if nb is not None:
                                    _register_cp_bridge(nb)

                part_nets: set[str] = set(src_nets) | set(ret_nets)
                for ab in active_bridges:
                    if ab["from_net"]:
                        part_nets.add(ab["from_net"])
                    if ab["to_net"]:
                        part_nets.add(ab["to_net"])

                if spec.get("require_filled_zones", True):
                    for uz in ir.unfilled_copper_zones:
                        if uz.get("net") in part_nets:
                            errors.append(
                                f"Commutation path '{cp_name}' net '{uz.get('net')}' has unfilled copper zone ({uz.get('context')})"
                            )

                for net_check in sorted(part_nets):
                    for v in ir.vias:
                        if v.net == net_check and len(v.contacts) >= 2:
                            c_lyrs = sorted(v.contacts.keys(), key=lambda l: ir.copper_layer_names().index(l))
                            for la, lb in zip(c_lyrs[:-1], c_lyrs[1:]):
                                if ir.layer_z_span_mm(la, lb) is None:
                                    errors.append(
                                        f"Missing stackup z_mm/board_thickness_mm needed for via {v.via_id} span ({la}->{lb}) on net '{net_check}'"
                                    )
                                    break

                norm_comm_paths.append(
                    {
                        "name": cp_name,
                        "current_a": float(curr) if _is_finite_num(curr) else 0.0,
                        "max_copper_drop_mv": float(max_cu_mv) if _is_finite_num(max_cu_mv) else 0.0,
                        "max_via_current_a": float(max_via_a),
                        "source_pads": src_pads,
                        "return_pads": ret_pads,
                        "source_layers": src_layers,
                        "return_layers": ret_layers,
                        "source_net": next(iter(src_nets), ""),
                        "return_net": next(iter(ret_nets), ""),
                        "bridges": active_bridges,
                        "participating_nets": sorted(part_nets),
                        "ambient_temp_c": float(cp.get("ambient_temp_c", spec.get("ambient_temp_c", DEFAULT_TEMP_C))),
                        "max_pth_pin_current_a": raw_cp_pth_lim,
                        "grid_mm": cp.get("grid_mm", spec.get("grid_mm", None)),
                        "max_hotspot_w_per_mm2": cp.get("max_hotspot_w_per_mm2", spec.get("max_hotspot_w_per_mm2", None)),
                    }
                )

    mode = spec.get("operating_mode", "simultaneous")
    if mode not in ("simultaneous", "independent"):
        errors.append("operating_mode must be simultaneous or independent")
    if mode == "simultaneous":
        temperatures: dict[str, float] = {}
        for rail in norm_rails:
            temp = rail["ambient_temp_c"]
            if temperatures.setdefault(rail["gnd_net"], temp) != temp:
                errors.append(f"Conflicting temperatures for shared ground {rail['gnd_net']}")
        cp_temps: dict[str, float] = {}
        cp_bridge_defs: dict[str, tuple[Any, ...]] = {}
        for cp in norm_comm_paths:
            temp = cp["ambient_temp_c"]
            for pn in cp["participating_nets"]:
                if cp_temps.setdefault(pn, temp) != temp:
                    errors.append(f"Conflicting temperatures for shared commutation net '{pn}' in simultaneous mode")
            for ab in cp["bridges"]:
                sig = (
                    tuple(ab["from_pads"]),
                    tuple(ab["to_pads"]),
                    float(ab["r_device_mohm"]),
                    ab["kind"],
                )
                prev_sig = cp_bridge_defs.get(ab["id"])
                if prev_sig is not None and prev_sig != sig:
                    errors.append(
                        f"Conflicting definitions for bridge id '{ab['id']}' across simultaneous commutation_paths"
                    )
                cp_bridge_defs[ab["id"]] = sig
    return norm_rails, norm_bridges, norm_comm_paths, errors


def validate_dc_ir_spec(ir: BoardIR, spec: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate dc_ir_spec.json strictly; return (normalized_rails, validation_errors)."""
    norm_rails, _bridges, _comm_paths, errors = _validate_dc_ir_spec_full(ir, spec)
    return norm_rails, errors


# ---------------------------------------------------------------------------
# Cut-Cell Finite-Volume 2D Sheet + Hollow Barrel Network Solver
# ---------------------------------------------------------------------------


@dataclass
class _BaseComponentMesh:
    """Reusable unit-conductance (`g_sheet_s = 1.0`) cut-cell mesh with local 0-based node IDs."""
    h_mm: float
    x0: float
    y0: float
    nx: int
    ny: int
    gx: np.ndarray
    gy: np.ndarray
    n_nodes: int
    full_grid: np.ndarray          # (nx, ny) int64; -1 if empty/cut, else local node id
    cut_cells: dict[tuple[int, int], list[int]]  # (ix, iy) -> list of local node ids
    cut_pieces: dict[int, Polygon]  # local node id -> Polygon
    electrode_nodes_local: set[int]
    node_areas: np.ndarray         # float64[n_nodes]
    edge_u: np.ndarray             # int64[m]
    edge_v: np.ndarray             # int64[m]
    edge_g_unit: np.ndarray        # float64[m]
    edge_heat: np.ndarray          # int64[m]; -1 if 50/50 split, else local node id


@dataclass
class ComponentMesh:
    comp: CopperComponent
    h_mm: float
    x0: float
    y0: float
    nx: int
    ny: int
    gx: np.ndarray
    gy: np.ndarray
    node_offset: int
    n_nodes: int
    full_grid: np.ndarray          # (nx, ny) int64; -1 or local node id (global = node_offset + local)
    cut_cells: dict[tuple[int, int], list[int]]  # (ix, iy) -> local node ids
    cut_pieces: dict[int, Polygon]  # local node id -> Polygon
    electrode_nodes: set[int]      # GLOBAL node ids
    node_areas: np.ndarray         # float64[n_nodes]
    sheet_u: np.ndarray            # int64[m] GLOBAL
    sheet_v: np.ndarray            # int64[m] GLOBAL
    sheet_g: np.ndarray            # float64[m] scaled by g_sheet_s
    sheet_heat: np.ndarray         # int64[m] GLOBAL or -1


def _choose_component_pitch_mm(
    ir: BoardIR,
    comp: CopperComponent,
    explicit_grid_mm: float | None,
    max_cells_per_comp: int = 45000,
) -> float:
    """Choose adaptive grid pitch h_mm resolving thin necks while keeping solve < 1-2 s."""
    if explicit_grid_mm is not None:
        h = float(explicit_grid_mm)
    else:
        # Inspect minimum routed trace width belonging to this (layer, net)
        seg_widths = [
            s.width_mm
            for s in ir.segments
            if s.layer == comp.layer and s.net == comp.net and s.width_mm > 0
        ]
        min_w = min(seg_widths) if seg_widths else 0.75
        # Aim for >= 3 cells across narrow necks, capped at 0.25 mm default
        h = min(0.25, max(0.04, min_w / 3.0))

    # Enforce memory/runtime cell cap based on actual copper area (not bbox!)
    min_h_for_cap = math.sqrt(max(comp.area_mm2, 1e-6) / float(max_cells_per_comp))
    if h < min_h_for_cap:
        h = min_h_for_cap
    # Ensure at least 2 cells across smallest bounding dimension if feasible
    minx, miny, maxx, maxy = comp.bounds_mm
    min_dim = min(maxx - minx, maxy - miny)
    if min_dim > 1e-4 and h > min_dim / 2.0 and explicit_grid_mm is None:
        h = max(min_dim / 3.0, min_h_for_cap)
    return float(h)


def _build_base_component_mesh(
    comp: CopperComponent,
    h_mm: float,
    electrodes: list[Polygon] | None = None,
) -> _BaseComponentMesh:
    """Build exact-face cut-cell FVM unit-conductance graph with vectorized full-cell & face ops."""
    precision_mm = 1e-10
    poly = shapely.set_precision(comp.polygon, precision_mm)
    shapely.prepare(poly)
    minx, miny, maxx, maxy = comp.bounds_mm
    nx = max(1, int(math.ceil((maxx - minx) / h_mm)))
    ny = max(1, int(math.ceil((maxy - miny) / h_mm)))
    x0 = minx
    y0 = miny

    gx = np.round(x0 + np.arange(nx + 1) * h_mm, 10)
    gy = np.round(y0 + np.arange(ny + 1) * h_mm, 10)
    full_grid = np.full((nx, ny), -1, dtype=np.int64)
    cut_cells: dict[tuple[int, int], list[int]] = defaultdict(list)
    cut_pieces: dict[int, Polygon] = {}
    electrode_nodes: set[int] = set()

    node_x_chunks: list[np.ndarray] = []
    node_y_chunks: list[np.ndarray] = []
    node_a_chunks: list[np.ndarray] = []
    next_local = 0

    el_list = electrodes or []
    has_el = len(el_list) > 0
    electrode = shapely.set_precision(shapely.union_all(el_list), precision_mm) if has_el else Polygon()
    if has_el:
        shapely.prepare(electrode)
    prepared = prep(poly)

    cell_area_full = float(h_mm * h_mm)
    tile_size = 32
    for i in range(0, nx, tile_size):
        for j in range(0, ny, tile_size):
            im, jm = min(i + tile_size, nx), min(j + tile_size, ny)
            tile = shp_box(gx[i], gy[j], gx[im], gy[jm])
            if not prepared.intersects(tile):
                continue
            local = poly.intersection(tile)
            ix, iy = np.mgrid[i:im, j:jm].reshape(2, -1)
            boxes = shapely.box(gx[ix], gy[iy], gx[ix + 1], gy[iy + 1])
            shapely.prepare(local)
            full = shapely.covers(local, boxes)
            tile_has_el = has_el and electrode.intersects(tile)
            if tile_has_el:
                full &= ~shapely.intersects(electrode, boxes)
            if np.any(full):
                fx = ix[full]
                fy = iy[full]
                n_f = int(len(fx))
                f_ids = np.arange(next_local, next_local + n_f, dtype=np.int64)
                full_grid[fx, fy] = f_ids
                node_x_chunks.append((gx[fx] + gx[fx + 1]) * 0.5)
                node_y_chunks.append((gy[fy] + gy[fy + 1]) * 0.5)
                node_a_chunks.append(np.full(n_f, cell_area_full, dtype=np.float64))
                next_local += n_f

            cut = ~full & shapely.intersects(local, boxes)
            if np.any(cut):
                cut_xs: list[float] = []
                cut_ys: list[float] = []
                cut_as: list[float] = []
                for x, y, clipped in zip(ix[cut], iy[cut], shapely.intersection(local, boxes[cut])):
                    x_i, y_i = int(x), int(y)
                    if tile_has_el and electrode.intersects(clipped):
                        regions = ((clipped.intersection(electrode), True), (clipped.difference(electrode), False))
                    else:
                        regions = ((clipped, False),)
                    for region, is_electrode in regions:
                        for piece in _clean_polygons(region):
                            point = piece.centroid
                            if not piece.contains(point):
                                point = piece.representative_point()
                            cut_cells[(x_i, y_i)].append(next_local)
                            cut_xs.append(point.x)
                            cut_ys.append(point.y)
                            cut_as.append(piece.area)
                            cut_pieces[next_local] = piece
                            if is_electrode:
                                electrode_nodes.add(next_local)
                            next_local += 1
                if cut_xs:
                    node_x_chunks.append(np.array(cut_xs, dtype=np.float64))
                    node_y_chunks.append(np.array(cut_ys, dtype=np.float64))
                    node_a_chunks.append(np.array(cut_as, dtype=np.float64))

    if node_x_chunks:
        node_x = np.concatenate(node_x_chunks)
        node_y = np.concatenate(node_y_chunks)
        node_a = np.concatenate(node_a_chunks)
    else:
        node_x = np.empty(0, dtype=np.float64)
        node_y = np.empty(0, dtype=np.float64)
        node_a = np.empty(0, dtype=np.float64)

    # 1. Vectorized full-to-full interior edges (O(1) NumPy ops, zero Python loops)
    u_parts: list[np.ndarray] = []
    v_parts: list[np.ndarray] = []
    g_parts: list[np.ndarray] = []
    h_parts: list[np.ndarray] = []

    if nx > 1:
        mx = (full_grid[:-1, :] >= 0) & (full_grid[1:, :] >= 0)
        if np.any(mx):
            ux = full_grid[:-1, :][mx]
            vx = full_grid[1:, :][mx]
            u_parts.append(ux)
            v_parts.append(vx)
            g_parts.append(np.ones(len(ux), dtype=np.float64))
            h_parts.append(np.full(len(ux), -1, dtype=np.int64))
    if ny > 1:
        my = (full_grid[:, :-1] >= 0) & (full_grid[:, 1:] >= 0)
        if np.any(my):
            uy = full_grid[:, :-1][my]
            vy = full_grid[:, 1:][my]
            u_parts.append(uy)
            v_parts.append(vy)
            g_parts.append(np.ones(len(uy), dtype=np.float64))
            h_parts.append(np.full(len(uy), -1, dtype=np.int64))

    # 2. Cut-cell edges (internal subcell interfaces + vectorized grid-face intersections)
    cand_u: list[int] = []
    cand_v: list[int] = []
    cand_axis: list[int | None] = []
    cand_iface: list[Any] = []

    # Collect grid-face pairs involving cut cells for batch Shapely intersection
    gf_u: list[int] = []
    gf_v: list[int] = []
    gf_axis: list[int] = []
    gf_coords: list[tuple[tuple[float, float], tuple[float, float]]] = []
    gf_u_piece: list[Polygon] = []
    gf_v_piece: list[Polygon | None] = []

    for (x, y), nodes in cut_cells.items():
        # Internal subcells within the same cut cell
        if len(nodes) > 1:
            for idx_i, u in enumerate(nodes):
                pu = cut_pieces[u]
                for v in nodes[idx_i + 1:]:
                    iface = pu.intersection(cut_pieces[v])
                    if iface.length > 1e-6:
                        cand_u.append(u)
                        cand_v.append(v)
                        cand_axis.append(None)
                        cand_iface.append(iface)

        # +X neighbor (cut or full)
        if x + 1 < nx:
            fc_r = ((float(gx[x + 1]), float(gy[y])), (float(gx[x + 1]), float(gy[y + 1])))
            nbr_cut = cut_cells.get((x + 1, y))
            if nbr_cut:
                for u in nodes:
                    pu = cut_pieces[u]
                    for v in nbr_cut:
                        gf_u.append(u)
                        gf_v.append(v)
                        gf_axis.append(0)
                        gf_coords.append(fc_r)
                        gf_u_piece.append(pu)
                        gf_v_piece.append(cut_pieces[v])
            else:
                fv = int(full_grid[x + 1, y])
                if fv >= 0:
                    for u in nodes:
                        gf_u.append(u)
                        gf_v.append(fv)
                        gf_axis.append(0)
                        gf_coords.append(fc_r)
                        gf_u_piece.append(cut_pieces[u])
                        gf_v_piece.append(None)

        # +Y neighbor (cut or full)
        if y + 1 < ny:
            fc_t = ((float(gx[x]), float(gy[y + 1])), (float(gx[x + 1]), float(gy[y + 1])))
            nbr_cut = cut_cells.get((x, y + 1))
            if nbr_cut:
                for u in nodes:
                    pu = cut_pieces[u]
                    for v in nbr_cut:
                        gf_u.append(u)
                        gf_v.append(v)
                        gf_axis.append(1)
                        gf_coords.append(fc_t)
                        gf_u_piece.append(pu)
                        gf_v_piece.append(cut_pieces[v])
            else:
                fv = int(full_grid[x, y + 1])
                if fv >= 0:
                    for u in nodes:
                        gf_u.append(u)
                        gf_v.append(fv)
                        gf_axis.append(1)
                        gf_coords.append(fc_t)
                        gf_u_piece.append(cut_pieces[u])
                        gf_v_piece.append(None)

        # -X neighbor (ONLY full; cut-to-cut handled from x-1)
        if x > 0:
            fv = int(full_grid[x - 1, y])
            if fv >= 0:
                fc_l = ((float(gx[x]), float(gy[y])), (float(gx[x]), float(gy[y + 1])))
                for u in nodes:
                    gf_u.append(u)
                    gf_v.append(fv)
                    gf_axis.append(0)
                    gf_coords.append(fc_l)
                    gf_u_piece.append(cut_pieces[u])
                    gf_v_piece.append(None)

        # -Y neighbor (ONLY full; cut-to-cut handled from y-1)
        if y > 0:
            fv = int(full_grid[x, y - 1])
            if fv >= 0:
                fc_b = ((float(gx[x]), float(gy[y])), (float(gx[x + 1]), float(gy[y])))
                for u in nodes:
                    gf_u.append(u)
                    gf_v.append(fv)
                    gf_axis.append(1)
                    gf_coords.append(fc_b)
                    gf_u_piece.append(cut_pieces[u])
                    gf_v_piece.append(None)

    if gf_u:
        faces_arr = shapely.linestrings(np.array(gf_coords, dtype=np.float64))
        faces_arr = shapely.intersection(faces_arr, np.array(gf_u_piece, dtype=object))
        both_idx = [k for k, vp in enumerate(gf_v_piece) if vp is not None]
        if both_idx:
            b_idx_arr = np.array(both_idx, dtype=np.int64)
            v_p_arr = np.array([gf_v_piece[k] for k in both_idx], dtype=object)
            faces_arr[b_idx_arr] = shapely.intersection(faces_arr[b_idx_arr], v_p_arr)
        lens = shapely.length(faces_arr)
        keep_idx = np.flatnonzero(lens > 1e-6)
        for k in keep_idx:
            cand_u.append(gf_u[int(k)])
            cand_v.append(gf_v[int(k)])
            cand_axis.append(gf_axis[int(k)])
            cand_iface.append(faces_arr[int(k)])

    if cand_u:
        # Compute conductances & batch-check polygon cover for corner turns
        surv_u: list[int] = []
        surv_v: list[int] = []
        surv_g: list[float] = []
        surv_iface: list[Any] = []
        seg_coords: list[tuple[tuple[float, float], tuple[float, float]]] = []

        for u, v, axis, iface in zip(cand_u, cand_v, cand_axis, cand_iface):
            ux, uy = float(node_x[u]), float(node_y[u])
            vx, vy = float(node_x[v]), float(node_y[v])
            if (u in electrode_nodes) != (v in electrode_nodes):
                free = v if u in electrode_nodes else u
                dist = Point(float(node_x[free]), float(node_y[free])).distance(iface)
            elif axis is None:
                dist = math.hypot(vx - ux, vy - uy)
            else:
                dist = abs(vx - ux) if axis == 0 else abs(vy - uy)
            if dist <= 0.0:
                continue
            surv_u.append(u)
            surv_v.append(v)
            surv_g.append(float(iface.length) / dist)
            surv_iface.append(iface)
            seg_coords.append(((ux, uy), (vx, vy)))

        if surv_u:
            seg_lines = shapely.linestrings(np.array(seg_coords, dtype=np.float64))
            covered_mask = shapely.covers(poly, seg_lines)

            cut_eu: list[int] = []
            cut_ev: list[int] = []
            cut_eg: list[float] = []
            cut_eh: list[int] = []
            mid_extra = 0
            for idx_s, is_cov in enumerate(covered_mask):
                u = surv_u[idx_s]
                v = surv_v[idx_s]
                g_u = surv_g[idx_s]
                if is_cov:
                    cut_eu.append(u)
                    cut_ev.append(v)
                    cut_eg.append(g_u)
                    cut_eh.append(-1)
                else:
                    mid = next_local
                    next_local += 1
                    mid_extra += 1
                    cut_eu.extend((u, mid))
                    cut_ev.extend((mid, v))
                    cut_eg.extend((2.0 * g_u, 2.0 * g_u))
                    cut_eh.extend((u, v))
            if mid_extra > 0:
                node_a = np.concatenate([node_a, np.zeros(mid_extra, dtype=np.float64)])
            if cut_eu:
                u_parts.append(np.array(cut_eu, dtype=np.int64))
                v_parts.append(np.array(cut_ev, dtype=np.int64))
                g_parts.append(np.array(cut_eg, dtype=np.float64))
                h_parts.append(np.array(cut_eh, dtype=np.int64))

    if u_parts:
        edge_u = np.concatenate(u_parts)
        edge_v = np.concatenate(v_parts)
        edge_g_unit = np.concatenate(g_parts)
        edge_heat = np.concatenate(h_parts)
    else:
        edge_u = np.empty(0, dtype=np.int64)
        edge_v = np.empty(0, dtype=np.int64)
        edge_g_unit = np.empty(0, dtype=np.float64)
        edge_heat = np.empty(0, dtype=np.int64)

    return _BaseComponentMesh(
        h_mm=h_mm,
        x0=x0,
        y0=y0,
        nx=nx,
        ny=ny,
        gx=gx,
        gy=gy,
        n_nodes=next_local,
        full_grid=full_grid,
        cut_cells=dict(cut_cells),
        cut_pieces=cut_pieces,
        electrode_nodes_local=electrode_nodes,
        node_areas=node_a,
        edge_u=edge_u,
        edge_v=edge_v,
        edge_g_unit=edge_g_unit,
        edge_heat=edge_heat,
    )


def _mesh_component_cutcell(
    comp: CopperComponent,
    h_mm: float,
    g_sheet_s: float,
    next_node_id: int,
    electrodes: list[Polygon] | None = None,
    mesh_cache: dict[tuple[Any, ...], _BaseComponentMesh] | None = None,
) -> tuple[ComponentMesh, int]:
    """Instantiate a ComponentMesh (with optional per-component base mesh caching)."""
    el_list = electrodes or []
    cache_key: tuple[Any, ...] | None = None
    if mesh_cache is not None:
        el_key = tuple(sorted(shapely.to_wkb(e) for e in el_list)) if el_list else ()
        cache_key = (comp.component_id, round(float(h_mm), 8), el_key)
        base = mesh_cache.get(cache_key)
        if base is None:
            base = _build_base_component_mesh(comp, h_mm, el_list)
            mesh_cache[cache_key] = base
    else:
        base = _build_base_component_mesh(comp, h_mm, el_list)

    offset = int(next_node_id)
    sheet_u = base.edge_u + offset
    sheet_v = base.edge_v + offset
    sheet_g = base.edge_g_unit * float(g_sheet_s)
    sheet_heat = np.where(base.edge_heat >= 0, base.edge_heat + offset, -1)
    el_global = {offset + n for n in base.electrode_nodes_local}

    cmesh = ComponentMesh(
        comp=comp,
        h_mm=base.h_mm,
        x0=base.x0,
        y0=base.y0,
        nx=base.nx,
        ny=base.ny,
        gx=base.gx,
        gy=base.gy,
        node_offset=offset,
        n_nodes=base.n_nodes,
        full_grid=base.full_grid,
        cut_cells=base.cut_cells,
        cut_pieces=base.cut_pieces,
        electrode_nodes=el_global,
        node_areas=base.node_areas,
        sheet_u=sheet_u,
        sheet_v=sheet_v,
        sheet_g=sheet_g,
        sheet_heat=sheet_heat,
    )
    return cmesh, offset + base.n_nodes


def _nodes_overlapping_region(cmesh: ComponentMesh, region: Polygon, fallback_xy: tuple[float, float]) -> list[int]:
    """Select only cell pieces with positive physical contact area (vectorized Shapely)."""
    xmin, ymin, xmax, ymax = region.bounds
    h = cmesh.h_mm
    hits: list[int] = []
    i0 = max(0, math.floor((xmin - cmesh.x0) / h) - 1)
    i1 = min(cmesh.nx, math.ceil((xmax - cmesh.x0) / h) + 1)
    j0 = max(0, math.floor((ymin - cmesh.y0) / h) - 1)
    j1 = min(cmesh.ny, math.ceil((ymax - cmesh.y0) / h) + 1)
    if i0 >= i1 or j0 >= j1:
        return hits

    offset = cmesh.node_offset
    shapely.prepare(region)

    # 1. Vectorized full-cell overlap check
    sub = cmesh.full_grid[i0:i1, j0:j1]
    rfx, rfy = np.nonzero(sub >= 0)
    if len(rfx) > 0:
        fx = rfx + i0
        fy = rfy + j0
        boxes = shapely.box(cmesh.gx[fx], cmesh.gy[fy], cmesh.gx[fx + 1], cmesh.gy[fy + 1])
        m_int = shapely.intersects(region, boxes)
        if np.any(m_int):
            cand_boxes = boxes[m_int]
            cand_nodes = sub[rfx[m_int], rfy[m_int]]
            m_area = shapely.area(shapely.intersection(region, cand_boxes)) > 0.0
            if np.any(m_area):
                hits.extend((offset + cand_nodes[m_area]).tolist())

    # 2. Vectorized cut-cell overlap check
    if cmesh.cut_cells:
        cut_nids: list[int] = []
        cut_geoms: list[Polygon] = []
        for x in range(i0, i1):
            for y in range(j0, j1):
                lnodes = cmesh.cut_cells.get((x, y))
                if lnodes:
                    for ln in lnodes:
                        cut_nids.append(offset + ln)
                        cut_geoms.append(cmesh.cut_pieces[ln])
        if cut_geoms:
            g_arr = np.array(cut_geoms, dtype=object)
            m_int = shapely.intersects(region, g_arr)
            if np.any(m_int):
                idx_int = np.flatnonzero(m_int)
                m_area = shapely.area(shapely.intersection(region, g_arr[idx_int])) > 0.0
                for k in idx_int[m_area]:
                    hits.append(cut_nids[int(k)])
    return hits


def _solve_single_net_dc(
    ir: BoardIR,
    net_name: str,
    vrm_pad_ids: list[str],
    vrm_voltage_v: float,
    load_terminals: list[dict[str, Any]],  # [{"ref", "pad_ids", "inject_current_a", "pad_layers"?}] (+ into net, - out of net)
    *,
    rho_ohm_m: float,
    via_plating_mm: float,
    explicit_grid_mm: float | None,
    hotspot_patch_mm: float,
    vrm_pad_layers: dict[str, str | None] | None = None,
    mesh_cache: dict[tuple[Any, ...], _BaseComponentMesh] | None = None,
) -> dict[str, Any]:
    """Assemble and solve full multi-layer DC conduction network for one net (VDD or GND)."""
    layer_names = ir.copper_layer_names()
    layer_sheet_g: dict[str, float] = {}
    for linfo in ir.copper_layers:
        assert linfo.copper_thickness_mm is not None and linfo.copper_thickness_mm > 0
        layer_sheet_g[linfo.name] = (linfo.copper_thickness_mm * 1e-3) / rho_ohm_m

    # 1. Mesh every CopperComponent of net_name on every copper layer
    next_nid = 0
    comp_meshes: dict[str, ComponentMesh] = {}
    u_chunks: list[np.ndarray] = []
    v_chunks: list[np.ndarray] = []
    g_chunks: list[np.ndarray] = []
    kind_chunks: list[np.ndarray] = []  # 0=sheet, 1=barrel, 2=via_tie, 3=term_tie
    heat_chunks: list[np.ndarray] = []

    pad_lookup: dict[str, list[PadRecord]] = defaultdict(list)
    for p in ir.pads:
        pad_lookup[p.pad_id].append(p)

    # Collect electrode polygons ONLY on the active contact layer(s) of each terminal pad
    electrode_polys = defaultdict(list)
    vrm_lmap = vrm_pad_layers or {}
    all_term_specs: list[tuple[list[str], dict[str, str | None]]] = [(vrm_pad_ids, vrm_lmap)]
    for load in load_terminals:
        all_term_specs.append((load["pad_ids"], load.get("pad_layers") or {}))
    for pids, lmap in all_term_specs:
        for pid in pids:
            req_lyr = lmap.get(pid)
            for pad in pad_lookup.get(pid, []):
                if pad.net != net_name:
                    continue
                if pad.polygon is None:
                    raise ValueError(f"Missing terminal copper polygon for {pad.pad_id}")
                for lyr in _select_pad_contact_layers(ir, pad, req_lyr, layer_names):
                    cid = pad.component_ids.get(lyr)
                    if cid is not None:
                        electrode_polys[cid].append(pad.polygon)

    for lyr in layer_names:
        g_sq = layer_sheet_g[lyr]
        for comp in ir.conductors.get(lyr, {}).get(net_name, []):
            h_mm = _choose_component_pitch_mm(ir, comp, explicit_grid_mm)
            cmesh, next_nid = _mesh_component_cutcell(
                comp, h_mm, g_sq, next_nid, electrode_polys[comp.component_id], mesh_cache=mesh_cache
            )
            comp_meshes[comp.component_id] = cmesh
            if len(cmesh.sheet_u) > 0:
                u_chunks.append(cmesh.sheet_u)
                v_chunks.append(cmesh.sheet_v)
                g_chunks.append(cmesh.sheet_g)
                kind_chunks.append(np.zeros(len(cmesh.sheet_u), dtype=np.int8))
                heat_chunks.append(cmesh.sheet_heat)

    # High contact conductance scaling (equipotential pad/via interface without ill-conditioning)
    ref_g_sq = max(layer_sheet_g.values()) if layer_sheet_g else 2000.0
    tie_total_g = ref_g_sq * 1.0e5

    # 2. Couple layers via hollow plated via barrels AND plated through-hole pad barrels
    extra_u: list[int] = []
    extra_v: list[int] = []
    extra_g: list[float] = []
    extra_kind: list[int] = []
    via_barrel_edges: list[dict[str, Any]] = []

    def _add_barrel_chain(
        barrel_id: str,
        kind: str,
        x_mm: float,
        y_mm: float,
        land: Polygon,
        drill_mm: float,
        plating_mm: float,
        contacts: dict[str, str],
        drill_y_mm: float | None = None,
    ) -> None:
        nonlocal next_nid
        active_lyrs = [l for l in layer_names if l in contacts and contacts[l] in comp_meshes]
        if len(active_lyrs) < 2:
            return
        layer_via_nodes: list[tuple[str, int]] = []
        for lyr in active_lyrs:
            cmesh = comp_meshes[contacts[lyr]]
            v_nid = next_nid
            next_nid += 1
            hit_nodes = _nodes_overlapping_region(cmesh, land, (x_mm, y_mm))
            if not hit_nodes:
                raise ValueError(f"No sheet contact for {barrel_id} on {lyr}")
            g_per = tie_total_g / float(len(hit_nodes))
            for hn in hit_nodes:
                extra_u.append(v_nid)
                extra_v.append(hn)
                extra_g.append(g_per)
                extra_kind.append(2)  # via_tie
            layer_via_nodes.append((lyr, v_nid))

        for (la, na), (lb, nb) in zip(layer_via_nodes[:-1], layer_via_nodes[1:]):
            z_len = ir.layer_z_span_mm(la, lb)
            if z_len is None or z_len <= 0:
                raise ValueError(f"Cannot compute barrel z-span between {la} and {lb} for {barrel_id}")
            r_bar = hollow_via_barrel_resistance_ohm(
                drill_mm=drill_mm,
                drill_y_mm=drill_y_mm,
                length_mm=z_len,
                plating_mm=plating_mm,
                rho_ohm_m=rho_ohm_m,
            )
            g_bar = 1.0 / r_bar
            extra_u.append(na)
            extra_v.append(nb)
            extra_g.append(g_bar)
            extra_kind.append(1)  # barrel
            via_barrel_edges.append(
                {
                    "barrel_id": barrel_id,
                    "kind": kind,
                    "u": na,
                    "v": nb,
                    "g_s": g_bar,
                    "r_mohm": r_bar * 1e3,
                    "layers": [la, lb],
                    "x_mm": x_mm,
                    "y_mm": y_mm,
                    "drill_mm": drill_mm,
                    "drill_y_mm": drill_y_mm or drill_mm,
                    "length_mm": z_len,
                }
            )

    for v in ir.vias:
        if v.net == net_name and len(v.contacts) >= 2:
            _add_barrel_chain(
                barrel_id=v.via_id,
                kind="via",
                x_mm=v.x_mm,
                y_mm=v.y_mm,
                land=Point(v.x_mm, v.y_mm).buffer(v.size_mm / 2, quad_segs=COPPER_QUAD_SEGS),
                drill_mm=v.drill_mm,
                drill_y_mm=v.drill_y_mm,
                plating_mm=via_plating_mm if via_plating_mm > 0 else v.plating_thickness_mm,
                contacts=v.contacts,
            )

    pth_counts = defaultdict(int)
    for p in ir.pads:
        if p.net == net_name and p.is_thru and p.drill_mm > 0 and len(p.component_ids) >= 2:
            pth_counts[p.pad_id] += 1
            suffix = f"#{pth_counts[p.pad_id]}" if pth_counts[p.pad_id] > 1 else ""
            _add_barrel_chain(
                barrel_id=f"PTH:{p.pad_id}{suffix}",
                kind="pth_pad",
                x_mm=p.center_mm[0],
                y_mm=p.center_mm[1],
                land=p.polygon,
                drill_y_mm=p.drill_y_mm,
                drill_mm=p.drill_mm,
                plating_mm=via_plating_mm if via_plating_mm > 0 else p.plating_thickness_mm,
                contacts=p.component_ids,
            )

    # 3. Create VRM terminal node & load terminal nodes tied over exact contact-layer pad areas
    def _tie_terminal(
        pad_ids: list[str],
        term_label: str,
        pad_layers: dict[str, str | None] | None = None,
    ) -> tuple[int, list[int]]:
        nonlocal next_nid
        t_nid = next_nid
        next_nid += 1
        tied_sheet_nodes: list[int] = []
        lmap = pad_layers or {}
        for pid in pad_ids:
            req_lyr = lmap.get(pid)
            for p in pad_lookup.get(pid, []):
                if p.net != net_name:
                    continue
                for lyr in _select_pad_contact_layers(ir, p, req_lyr, layer_names):
                    cid = p.component_ids.get(lyr)
                    cmesh = comp_meshes.get(cid) if cid is not None else None
                    if cmesh is None:
                        continue
                    hits = _nodes_overlapping_region(cmesh, p.polygon, p.center_mm)
                    tied_sheet_nodes.extend(n for n in hits if n in cmesh.electrode_nodes)
        tied_sheet_nodes = list(dict.fromkeys(tied_sheet_nodes))
        if tied_sheet_nodes:
            g_per = tie_total_g / float(len(tied_sheet_nodes))
            for sn in tied_sheet_nodes:
                extra_u.append(t_nid)
                extra_v.append(sn)
                extra_g.append(g_per)
                extra_kind.append(3)  # term_tie
        return t_nid, tied_sheet_nodes

    vrm_nid, vrm_sheet_nodes = _tie_terminal(vrm_pad_ids, "VRM", vrm_lmap)
    load_term_nodes = {}
    for lt in load_terminals:
        lnid, lsnodes = _tie_terminal(lt["pad_ids"], lt["ref"], lt.get("pad_layers"))
        key = lt.get("key", lt["ref"])
        if key in load_term_nodes:
            raise ValueError(f"Duplicate load terminal key: {key}")
        load_term_nodes[key] = {
            "nid": lnid,
            "sheet_nodes": lsnodes,
            "inject_current_a": float(lt["inject_current_a"]),
        }

    total_nodes = next_nid
    if extra_u:
        u_chunks.append(np.array(extra_u, dtype=np.int64))
        v_chunks.append(np.array(extra_v, dtype=np.int64))
        g_chunks.append(np.array(extra_g, dtype=np.float64))
        kind_chunks.append(np.array(extra_kind, dtype=np.int8))
        heat_chunks.append(np.full(len(extra_u), -1, dtype=np.int64))

    if u_chunks:
        u_all = np.concatenate(u_chunks)
        v_all = np.concatenate(v_chunks)
        g_all = np.concatenate(g_chunks)
        kind_all = np.concatenate(kind_chunks)
        heat_all = np.concatenate(heat_chunks)
    else:
        u_all = np.empty(0, dtype=np.int64)
        v_all = np.empty(0, dtype=np.int64)
        g_all = np.empty(0, dtype=np.float64)
        kind_all = np.empty(0, dtype=np.int8)
        heat_all = np.empty(0, dtype=np.int64)

    # 4. C-level graph reachability from VRM terminal node (detects open circuits cleanly!)
    reach_mask = np.zeros(total_nodes, dtype=bool)
    if vrm_sheet_nodes and len(u_all) > 0:
        adj_r = np.concatenate([u_all, v_all])
        adj_c = np.concatenate([v_all, u_all])
        adj_csr = sp.coo_matrix(
            (np.ones(len(adj_r), dtype=np.int8), (adj_r, adj_c)),
            shape=(total_nodes, total_nodes),
        ).tocsr()
        reach_order = csgraph_breadth_first_order(adj_csr, vrm_nid, directed=False, return_predecessors=False)
        reach_mask[reach_order] = True
    elif vrm_sheet_nodes:
        reach_mask[vrm_nid] = True
    active_node_count = int(np.count_nonzero(reach_mask))

    disconnected_loads = []
    connected_loads = []
    for ref, info in load_term_nodes.items():
        if bool(reach_mask[info["nid"]]) and len(info["sheet_nodes"]) > 0:
            connected_loads.append(ref)
        else:
            disconnected_loads.append(ref)

    mesh_disconnected = []
    if disconnected_loads:
        def terminal_components(pad_ids):
            return {cid for pid in pad_ids for pad in pad_lookup[pid] if pad.net == net_name
                    for cid in pad.component_ids.values()}

        copper_graph = build_component_connectivity_graph(ir)
        physical = terminal_components(vrm_pad_ids)
        pending = list(physical)
        while pending:
            neighbors = copper_graph.get(pending.pop(), set()) - physical
            physical.update(neighbors)
            pending.extend(neighbors)
        for load in load_terminals:
            key = load.get("key", load["ref"])
            if key in disconnected_loads and physical.intersection(terminal_components(load["pad_ids"])):
                mesh_disconnected.append(key)

    if not connected_loads:
        return {
            "net": net_name,
            "total_nodes": total_nodes,
            "active_nodes": active_node_count,
            "vrm_voltage_v": vrm_voltage_v,
            "load_voltages_v": {},
            "disconnected_loads": disconnected_loads,
            "mesh_disconnected_loads": mesh_disconnected,
            "via_currents": [],
            "max_via_current_a": 0.0,
            "total_i2r_loss_w": 0.0,
            "kcl_error_rel": 0.0,
            "power_balance_error_rel": 0.0,
            "hotspot_power_density_w_per_mm2": 0.0,
            "hotspot_location_mm": None,
            "hotspot_layer": None,
            "grid_pitches_mm": {cid: round(cm.h_mm, 5) for cid, cm in comp_meshes.items()},
        }

    # 5. Vectorized sparse SPD nodal conductance matrix assembly on VRM-connected component
    free_mask = reach_mask.copy()
    free_mask[vrm_nid] = False
    free_nodes = np.flatnonzero(free_mask)
    n_free = len(free_nodes)
    g2r = np.full(total_nodes, -1, dtype=np.int64)
    g2r[free_nodes] = np.arange(n_free, dtype=np.int64)

    rhs = np.zeros(n_free, dtype=np.float64)
    for ref in connected_loads:
        info = load_term_nodes[ref]
        rhs[g2r[info["nid"]]] += info["inject_current_a"]

    requested = math.fsum(lt["inject_current_a"] for lt in load_terminals)
    unserved = math.fsum(load_term_nodes[key]["inject_current_a"] for key in disconnected_loads)
    if not math.isclose(float(rhs.sum()) + unserved, requested, rel_tol=1e-12, abs_tol=1e-15):
        raise ValueError(f"Requested and assembled currents disagree on {net_name}")

    active_m = reach_mask[u_all] & reach_mask[v_all] & (u_all != v_all)
    ua = u_all[active_m]
    va = v_all[active_m]
    ga = g_all[active_m]
    ka = kind_all[active_m]
    ha = heat_all[active_m]

    m_u_vrm = ua == vrm_nid
    m_v_vrm = va == vrm_nid
    m_ff = ~(m_u_vrm | m_v_vrm)

    ru_ff = g2r[ua[m_ff]]
    rv_ff = g2r[va[m_ff]]
    g_ff = ga[m_ff]
    r_v1 = g2r[va[m_u_vrm]]
    g_v1 = ga[m_u_vrm]
    r_v2 = g2r[ua[m_v_vrm]]
    g_v2 = ga[m_v_vrm]

    rows = np.concatenate([ru_ff, rv_ff, ru_ff, rv_ff, r_v1, r_v2])
    cols = np.concatenate([ru_ff, rv_ff, rv_ff, ru_ff, r_v1, r_v2])
    vals = np.concatenate([g_ff, g_ff, -g_ff, -g_ff, g_v1, g_v2])

    A = sp.coo_matrix((vals, (rows, cols)), shape=(n_free, n_free), dtype=np.float64).tocsc()
    lu = spla.splu(A)
    u_free = lu.solve(rhs)

    if not np.all(np.isfinite(u_free)):
        raise RuntimeError(f"Non-finite nodal voltage encountered when solving DC network '{net_name}'")

    U_arr = np.zeros(total_nodes, dtype=np.float64)
    U_arr[free_nodes] = u_free

    # 6. Exact KCL conservation check at VRM node + max free-node residual
    i_vrm_out = float(np.sum(g_v1 * (-U_arr[va[m_u_vrm]])) + np.sum(g_v2 * (-U_arr[ua[m_v_vrm]])))
    expected_i_vrm_out = -(requested - unserved)
    i_scale = max(abs(expected_i_vrm_out), 1e-12)
    clamp_kcl_err_rel = abs(i_vrm_out - expected_i_vrm_out) / i_scale
    free_kcl_res = float(np.max(np.abs(A.dot(u_free) - rhs))) if n_free > 0 else 0.0
    kcl_err_rel = max(clamp_kcl_err_rel, free_kcl_res / i_scale)

    # 7. Exact Tellegen power balance + per-via currents + vectorized sheet loss map
    p_supplied = 0.0
    load_voltages = {}
    for ref in connected_loads:
        info = load_term_nodes[ref]
        u_ld = float(U_arr[info["nid"]])
        load_voltages[ref] = vrm_voltage_v + u_ld
        p_supplied += u_ld * info["inject_current_a"]

    dv_all = U_arr[ua] - U_arr[va]
    pe_all = ga * dv_all * dv_all
    p_dissipated_total = float(np.sum(pe_all))
    m_sheet = ka == 0
    p_dissipated_sheet = float(np.sum(pe_all[m_sheet]))
    p_dissipated_barrels = float(np.sum(pe_all[ka == 1]))

    node_power_arr = np.zeros(total_nodes, dtype=np.float64)
    m_s_heat = m_sheet & (ha >= 0)
    m_s_split = m_sheet & (ha < 0)
    if np.any(m_s_heat):
        np.add.at(node_power_arr, ha[m_s_heat], pe_all[m_s_heat])
    if np.any(m_s_split):
        half_pe = 0.5 * pe_all[m_s_split]
        np.add.at(node_power_arr, ua[m_s_split], half_pe)
        np.add.at(node_power_arr, va[m_s_split], half_pe)

    p_scale = max(abs(p_supplied), 1e-15)
    power_err_rel = abs(p_supplied - p_dissipated_total) / p_scale

    # Aggregate barrel currents & full-barrel total losses per via/PTH across all layer spans
    barrel_summary: dict[str, dict[str, Any]] = {}
    barrel_total_loss_w: dict[str, float] = defaultdict(float)
    for vb in via_barrel_edges:
        if not (reach_mask[vb["u"]] and reach_mask[vb["v"]]):
            continue
        dv = float(U_arr[vb["u"]] - U_arr[vb["v"]])
        curr_a = abs(vb["g_s"] * dv)
        loss_w = vb["g_s"] * dv * dv
        bid = vb["barrel_id"]
        barrel_total_loss_w[bid] += loss_w
        if bid not in barrel_summary or curr_a > barrel_summary[bid]["max_segment_current_a"]:
            barrel_summary[bid] = {
                "via_id": bid,
                "kind": vb["kind"],
                "net": net_name,
                "x_mm": round(vb["x_mm"], 4),
                "y_mm": round(vb["y_mm"], 4),
                "layers": vb["layers"],
                "drill_mm": round(vb["drill_mm"], 4),
                "drill_y_mm": round(vb["drill_y_mm"], 4),
                "barrel_r_mohm": round(vb["r_mohm"], 5),
                "barrel_dv_mv": round(abs(dv) * 1e3, 5),
                "current_a": round(curr_a, 6),
                "max_segment_current_a": round(curr_a, 6),
                "segment_loss_mw": round(loss_w * 1e3, 6),
                "total_barrel_loss_mw": 0.0,
                "loss_mw": 0.0,
            }
    for bid, rec in barrel_summary.items():
        tot_mw = round(barrel_total_loss_w[bid] * 1e3, 6)
        rec["total_barrel_loss_mw"] = tot_mw
        rec["loss_mw"] = tot_mw

    via_currents = sorted(barrel_summary.values(), key=lambda x: x["current_a"], reverse=True)
    max_via_i = via_currents[0]["current_a"] if via_currents else 0.0

    # 8. Physical patch-averaged hotspot power density (default 0.5 x 0.5 mm patch)
    best_density = 0.0
    best_loc: list[float] | None = None
    best_layer: str | None = None

    for cmesh in comp_meshes.values():
        p_grid = np.zeros((cmesh.nx, cmesh.ny), dtype=np.float64)
        a_grid = np.zeros((cmesh.nx, cmesh.ny), dtype=np.float64)
        fmask = cmesh.full_grid >= 0
        if np.any(fmask):
            f_gids = cmesh.node_offset + cmesh.full_grid[fmask]
            p_grid[fmask] = node_power_arr[f_gids]
            a_grid[fmask] = cmesh.h_mm * cmesh.h_mm
        for (ix, iy), lnodes in cmesh.cut_cells.items():
            pw = 0.0
            aw = 0.0
            for ln in lnodes:
                pw += float(node_power_arr[cmesh.node_offset + ln])
                aw += float(cmesh.node_areas[ln])
            p_grid[ix, iy] = pw
            a_grid[ix, iy] = aw
        if not np.any(p_grid > 0.0):
            continue
        k = max(1, int(round(hotspot_patch_mm / cmesh.h_mm)))
        kx = min(k, cmesh.nx)
        ky = min(k, cmesh.ny)
        ps_p = np.pad(p_grid, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
        ps_a = np.pad(a_grid, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
        win_p = ps_p[kx:, ky:] - ps_p[:-kx, ky:] - ps_p[kx:, :-ky] + ps_p[:-kx, :-ky]
        win_a = ps_a[kx:, ky:] - ps_a[:-kx, ky:] - ps_a[kx:, :-ky] + ps_a[:-kx, :-ky]
        patch_area = max(kx * cmesh.h_mm * ky * cmesh.h_mm, 1e-6)
        denom = np.maximum(win_a, 0.25 * patch_area)
        dens = np.where(win_a > 1e-8, win_p / denom, 0.0)
        flat_idx = int(np.argmax(dens))
        peak_d = float(dens.flat[flat_idx])
        if peak_d > best_density:
            bi, bj = np.unravel_index(flat_idx, dens.shape)
            best_density = peak_d
            best_loc = [
                round(cmesh.x0 + (bi + 0.5 * kx) * cmesh.h_mm, 4),
                round(cmesh.y0 + (bj + 0.5 * ky) * cmesh.h_mm, 4),
            ]
            best_layer = cmesh.comp.layer

    return {
        "net": net_name,
        "total_nodes": total_nodes,
        "active_nodes": active_node_count,
        "vrm_voltage_v": vrm_voltage_v,
        "load_voltages_v": load_voltages,
        "disconnected_loads": disconnected_loads,
        "mesh_disconnected_loads": mesh_disconnected,
        "via_currents": via_currents,
        "max_via_current_a": max_via_i,
        "total_i2r_loss_w": p_dissipated_total,
        "sheet_loss_w": p_dissipated_sheet,
        "barrel_loss_w": p_dissipated_barrels,
        "kcl_error_rel": kcl_err_rel,
        "power_balance_error_rel": power_err_rel,
        "hotspot_power_density_w_per_mm2": best_density,
        "hotspot_location_mm": best_loc,
        "hotspot_layer": best_layer,
        "grid_pitches_mm": {cid: round(cm.h_mm, 5) for cid, cm in comp_meshes.items()},
    }


# ---------------------------------------------------------------------------
# Multi-Net Coupled Series Commutation Path Solver (v7.0.0)
# ---------------------------------------------------------------------------


def _solve_commutation_group_dc(
    ir: BoardIR,
    group_paths: list[dict[str, Any]],
    *,
    rho_ohm_m: float,
    via_plating_mm: float,
    hotspot_patch_mm: float,
    mesh_cache: dict[tuple[Any, ...], _BaseComponentMesh] | None = None,
) -> list[dict[str, Any]]:
    """Assemble and solve ONE global coupled sparse conductance system G*v = i across
    all simultaneously conducting commutation paths in `group_paths`, all their shared
    and intermediate nets, plated via/PTH barrels, and deduplicated series device bridges.

    - Supports single-side PTH contact layers via `_select_pad_contact_layers`.
    - Handles ideal 0 Ohm bridges via exact node contraction (zero fake voltage drop/loss).
    - Enforces a single Dirichlet reference clamp per connected component (no artificial
      shorting of shared PGND return copper) with combined signed RHS across all paths.
    - Detects isolated / dangling conducting bridges and reports them explicitly.
    - Reports full multi-layer barrel `max_segment_current_a` and `total_barrel_loss_mw`.
    """
    layer_names = ir.copper_layer_names()
    layer_sheet_g: dict[str, float] = {}
    for linfo in ir.copper_layers:
        assert linfo.copper_thickness_mm is not None and linfo.copper_thickness_mm > 0
        layer_sheet_g[linfo.name] = (linfo.copper_thickness_mm * 1e-3) / rho_ohm_m

    pad_lookup: dict[str, list[PadRecord]] = defaultdict(list)
    for p in ir.pads:
        pad_lookup[p.pad_id].append(p)

    # Union of participating nets and deduplicated physical bridges across the group
    part_net_set: set[str] = set()
    dedup_bridges: dict[str, dict[str, Any]] = {}
    grids: list[float] = []
    for cp in group_paths:
        part_net_set.update(cp["participating_nets"])
        if cp.get("grid_mm") is not None:
            grids.append(float(cp["grid_mm"]))
        for b in cp["bridges"]:
            if b["id"] not in dedup_bridges:
                dedup_bridges[b["id"]] = b
    participating_nets = sorted(part_net_set)
    explicit_grid_mm = min(grids) if grids else None

    # Collect electrode polygons ONLY on the active contact layer(s) of each terminal pad
    electrode_polys: dict[str, list[Polygon]] = defaultdict(list)

    def _register_term_polys(pad_ids: list[str], pad_layers: dict[str, str | None] | None) -> None:
        lmap = pad_layers or {}
        for pid in pad_ids:
            req_lyr = lmap.get(pid)
            for pad in pad_lookup.get(pid, []):
                if pad.net not in part_net_set:
                    continue
                if pad.polygon is None:
                    raise ValueError(f"Missing terminal copper polygon for {pad.pad_id}")
                for lyr in _select_pad_contact_layers(ir, pad, req_lyr, layer_names):
                    cid = pad.component_ids.get(lyr)
                    if cid is not None:
                        electrode_polys[cid].append(pad.polygon)

    for cp in group_paths:
        _register_term_polys(cp["source_pads"], cp.get("source_layers"))
        _register_term_polys(cp["return_pads"], cp.get("return_layers"))
    for b in dedup_bridges.values():
        _register_term_polys(b["from_pads"], b.get("from_layers"))
        _register_term_polys(b["to_pads"], b.get("to_layers"))

    # 1. Mesh every CopperComponent of every participating net into ONE global node space
    next_nid = 0
    edges_u: list[int] = []
    edges_v: list[int] = []
    edges_g: list[float] = []
    edge_meta: list[dict[str, Any]] = []
    comp_meshes: dict[str, ComponentMesh] = {}

    for net_name in participating_nets:
        for lyr in layer_names:
            g_sq = layer_sheet_g[lyr]
            for comp in ir.conductors.get(lyr, {}).get(net_name, []):
                h_mm = _choose_component_pitch_mm(ir, comp, explicit_grid_mm)
                cmesh, next_nid = _mesh_component_cutcell(
                    comp,
                    h_mm,
                    g_sq,
                    next_nid,
                    electrode_polys[comp.component_id],
                    mesh_cache=mesh_cache,
                )
                if len(cmesh.sheet_u) > 0:
                    edges_u.extend(cmesh.sheet_u.tolist())
                    edges_v.extend(cmesh.sheet_v.tolist())
                    edges_g.extend(cmesh.sheet_g.tolist())
                    base_meta = {"kind": "sheet", "net": net_name}
                    for hn in cmesh.sheet_heat.tolist():
                        if hn >= 0:
                            edge_meta.append({"kind": "sheet", "net": net_name, "heat_node": hn})
                        else:
                            edge_meta.append(base_meta)
                comp_meshes[comp.component_id] = cmesh

    ref_g_sq = max(layer_sheet_g.values()) if layer_sheet_g else 2000.0
    tie_total_g = ref_g_sq * 1.0e5

    # 2. Couple layers via hollow plated via barrels AND PTH pad barrels on all participating nets
    via_barrel_edges: list[dict[str, Any]] = []

    def _add_barrel_chain(
        net_name: str,
        barrel_id: str,
        kind: str,
        x_mm: float,
        y_mm: float,
        land: Polygon,
        drill_mm: float,
        plating_mm: float,
        contacts: dict[str, str],
        drill_y_mm: float | None = None,
    ) -> None:
        nonlocal next_nid
        active_lyrs = [l for l in layer_names if l in contacts and contacts[l] in comp_meshes]
        if len(active_lyrs) < 2:
            return
        layer_via_nodes: list[tuple[str, int]] = []
        for lyr in active_lyrs:
            cmesh = comp_meshes[contacts[lyr]]
            v_nid = next_nid
            next_nid += 1
            hit_nodes = _nodes_overlapping_region(cmesh, land, (x_mm, y_mm))
            if not hit_nodes:
                raise ValueError(f"No sheet contact for {barrel_id} on {lyr} (net '{net_name}')")
            g_per = tie_total_g / float(len(hit_nodes))
            for hn in hit_nodes:
                edges_u.append(v_nid)
                edges_v.append(hn)
                edges_g.append(g_per)
                edge_meta.append({"kind": "via_tie", "net": net_name, "layer": lyr, "x": x_mm, "y": y_mm})
            layer_via_nodes.append((lyr, v_nid))

        for (la, na), (lb, nb) in zip(layer_via_nodes[:-1], layer_via_nodes[1:]):
            z_len = ir.layer_z_span_mm(la, lb)
            if z_len is None or z_len <= 0:
                raise ValueError(f"Cannot compute barrel z-span between {la} and {lb} for {barrel_id}")
            r_bar = hollow_via_barrel_resistance_ohm(
                drill_mm=drill_mm,
                drill_y_mm=drill_y_mm,
                length_mm=z_len,
                plating_mm=plating_mm,
                rho_ohm_m=rho_ohm_m,
            )
            g_bar = 1.0 / r_bar
            e_idx = len(edges_u)
            edges_u.append(na)
            edges_v.append(nb)
            edges_g.append(g_bar)
            edge_meta.append({"kind": "barrel", "net": net_name, "layer": f"{la}->{lb}", "x": x_mm, "y": y_mm})
            via_barrel_edges.append(
                {
                    "barrel_id": barrel_id,
                    "kind": kind,
                    "net": net_name,
                    "edge_index": e_idx,
                    "u": na,
                    "v": nb,
                    "g_s": g_bar,
                    "r_mohm": r_bar * 1e3,
                    "layers": [la, lb],
                    "x_mm": x_mm,
                    "y_mm": y_mm,
                    "drill_mm": drill_mm,
                    "drill_y_mm": drill_y_mm or drill_mm,
                    "length_mm": z_len,
                }
            )

    for v in ir.vias:
        if v.net in part_net_set and len(v.contacts) >= 2:
            _add_barrel_chain(
                net_name=v.net,
                barrel_id=v.via_id,
                kind="via",
                x_mm=v.x_mm,
                y_mm=v.y_mm,
                land=Point(v.x_mm, v.y_mm).buffer(v.size_mm / 2, quad_segs=COPPER_QUAD_SEGS),
                drill_mm=v.drill_mm,
                drill_y_mm=v.drill_y_mm,
                plating_mm=via_plating_mm if via_plating_mm > 0 else v.plating_thickness_mm,
                contacts=v.contacts,
            )

    pth_counts: dict[str, int] = defaultdict(int)
    for p in ir.pads:
        if p.net in part_net_set and p.is_thru and p.drill_mm > 0 and len(p.component_ids) >= 2:
            pth_counts[p.pad_id] += 1
            suffix = f"#{pth_counts[p.pad_id]}" if pth_counts[p.pad_id] > 1 else ""
            _add_barrel_chain(
                net_name=p.net,
                barrel_id=f"PTH:{p.pad_id}{suffix}",
                kind="pth_pad",
                x_mm=p.center_mm[0],
                y_mm=p.center_mm[1],
                land=p.polygon,
                drill_mm=p.drill_mm,
                drill_y_mm=p.drill_y_mm,
                plating_mm=via_plating_mm if via_plating_mm > 0 else p.plating_thickness_mm,
                contacts=p.component_ids,
            )

    # 3. Tie source, return, and series bridge electrodes ONLY on their active contact layers
    def _tie_terminal(
        pad_ids: list[str],
        term_label: str,
        pad_layers: dict[str, str | None] | None = None,
    ) -> tuple[int, list[int], list[tuple[int, float]]]:
        nonlocal next_nid
        t_nid = next_nid
        next_nid += 1
        tied_sheet_nodes: list[int] = []
        lmap = pad_layers or {}
        for pid in pad_ids:
            req_lyr = lmap.get(pid)
            for p in pad_lookup.get(pid, []):
                if p.net not in part_net_set:
                    continue
                for lyr in _select_pad_contact_layers(ir, p, req_lyr, layer_names):
                    cid = p.component_ids.get(lyr)
                    cmesh = comp_meshes.get(cid) if cid is not None else None
                    if cmesh is None:
                        continue
                    hits = _nodes_overlapping_region(cmesh, p.polygon, p.center_mm)
                    tied_sheet_nodes.extend(n for n in hits if n in cmesh.electrode_nodes)
        tied_sheet_nodes = list(dict.fromkeys(tied_sheet_nodes))
        tie_edges: list[tuple[int, float]] = []
        if tied_sheet_nodes:
            g_per = tie_total_g / float(len(tied_sheet_nodes))
            for sn in tied_sheet_nodes:
                edges_u.append(t_nid)
                edges_v.append(sn)
                edges_g.append(g_per)
                edge_meta.append({"kind": "term_tie", "net": "", "layer": term_label, "x": 0.0, "y": 0.0})
                tie_edges.append((sn, g_per))
        return t_nid, tied_sheet_nodes, tie_edges

    def _term_key(pad_ids: list[str], pad_layers: dict[str, str | None] | None) -> tuple[Any, ...]:
        lmap = pad_layers or {}
        return tuple(sorted((pid, lmap.get(pid)) for pid in pad_ids))

    port_term_cache: dict[tuple[str, tuple[Any, ...]], tuple[int, list[int]]] = {}
    path_ports: list[dict[str, Any]] = []
    for idx, cp in enumerate(group_paths):
        sk = ("SRC", _term_key(cp["source_pads"], cp.get("source_layers")))
        if sk in port_term_cache:
            src_nid, src_sn = port_term_cache[sk]
        else:
            src_nid, src_sn, _ = _tie_terminal(cp["source_pads"], f"SOURCE:{cp['name']}", cp.get("source_layers"))
            port_term_cache[sk] = (src_nid, src_sn)
        rk = ("RET", _term_key(cp["return_pads"], cp.get("return_layers")))
        if rk in port_term_cache:
            ret_nid, ret_sn = port_term_cache[rk]
        else:
            ret_nid, ret_sn, _ = _tie_terminal(cp["return_pads"], f"RETURN:{cp['name']}", cp.get("return_layers"))
            port_term_cache[rk] = (ret_nid, ret_sn)
        path_ports.append(
            {
                "idx": idx,
                "cp": cp,
                "src_nid": src_nid,
                "src_sheet_nodes": src_sn,
                "ret_nid": ret_nid,
                "ret_sheet_nodes": ret_sn,
            }
        )

    bridge_edges: list[dict[str, Any]] = []
    bridge_by_id: dict[str, dict[str, Any]] = {}
    ideal_short_pairs: list[tuple[int, int, str]] = []
    for b in dedup_bridges.values():
        fnid, from_sn, from_ties = _tie_terminal(b["from_pads"], f"BRIDGE:{b['id']}:FROM", b.get("from_layers"))
        tnid, to_sn, to_ties = _tie_terminal(b["to_pads"], f"BRIDGE:{b['id']}:TO", b.get("to_layers"))
        r_mohm = float(b["r_device_mohm"])
        is_ideal_short = r_mohm == 0.0
        if is_ideal_short:
            ideal_short_pairs.append((fnid, tnid, b["id"]))
            be = {
                "id": b["id"],
                "ref": b["ref"],
                "kind": b["kind"],
                "from_net": b["from_net"],
                "to_net": b["to_net"],
                "u": fnid,
                "v": tnid,
                "from_sheet_nodes": from_sn,
                "to_sheet_nodes": to_sn,
                "from_tie_edges": from_ties,
                "to_tie_edges": to_ties,
                "is_ideal_short": True,
                "g_s": None,
                "r_device_mohm": 0.0,
                "edge_index": None,
            }
        else:
            r_dev_ohm = r_mohm * 1e-3
            g_dev = 1.0 / r_dev_ohm
            e_idx = len(edges_u)
            edges_u.append(fnid)
            edges_v.append(tnid)
            edges_g.append(g_dev)
            edge_meta.append(
                {
                    "kind": "device_bridge",
                    "net": "",
                    "bridge_id": b["id"],
                    "ref": b["ref"],
                    "bridge_kind": b["kind"],
                    "r_device_ohm": r_dev_ohm,
                    "r_device_mohm": r_mohm,
                }
            )
            be = {
                "id": b["id"],
                "ref": b["ref"],
                "kind": b["kind"],
                "from_net": b["from_net"],
                "to_net": b["to_net"],
                "u": fnid,
                "v": tnid,
                "from_sheet_nodes": from_sn,
                "to_sheet_nodes": to_sn,
                "from_tie_edges": from_ties,
                "to_tie_edges": to_ties,
                "is_ideal_short": False,
                "g_s": g_dev,
                "r_device_mohm": r_mohm,
                "edge_index": e_idx,
            }
        bridge_edges.append(be)
        bridge_by_id[b["id"]] = be

    total_nodes = next_nid

    # 4. Pre-merge connectivity graph (includes both resistive & 0-Ohm bridges as edges)
    pre_adj: dict[int, list[tuple[int, int]]] = defaultdict(list)
    pre_eid = 0
    for idx_e, (u, v) in enumerate(zip(edges_u, edges_v)):
        pre_adj[u].append((v, pre_eid))
        pre_adj[v].append((u, pre_eid))
        pre_eid += 1
    for be in bridge_edges:
        if be["is_ideal_short"]:
            be["pre_eid"] = pre_eid
            pre_adj[be["u"]].append((be["v"], pre_eid))
            pre_adj[be["v"]].append((be["u"], pre_eid))
            pre_eid += 1
        else:
            be["pre_eid"] = int(be["edge_index"])

    def _bfs_nodes(starts: list[int], skip_eid: int = -1) -> set[int]:
        seen: set[int] = set()
        q: deque[int] = deque()
        for s in starts:
            if s not in seen:
                seen.add(s)
                q.append(s)
        while q:
            cur = q.popleft()
            for nxt, eid in pre_adj.get(cur, ()):
                if eid == skip_eid:
                    continue
                if nxt not in seen:
                    seen.add(nxt)
                    q.append(nxt)
        return seen

    # Helper for physical copper+bridge connectivity (to separate physical opens vs mesh disconnects)
    copper_graph_cache: dict[str, set[str]] | None = None

    def _pad_comps_for_layers(pids: list[str], lmap: dict[str, str | None] | None) -> set[str]:
        lm = lmap or {}
        out_c: set[str] = set()
        for pid in pids:
            req_l = lm.get(pid)
            for pad in pad_lookup.get(pid, []):
                if pad.net not in part_net_set:
                    continue
                for lyr in _select_pad_contact_layers(ir, pad, req_l, layer_names):
                    cid = pad.component_ids.get(lyr)
                    if cid is not None:
                        out_c.add(cid)
        return out_c

    def _check_phys_connected(cp_spec: dict[str, Any], check_bridge: dict[str, Any] | None = None) -> bool:
        nonlocal copper_graph_cache
        if copper_graph_cache is None:
            copper_graph_cache = build_component_connectivity_graph(ir)
        aug_graph: dict[str, set[str]] = defaultdict(set)
        for k, nbrs in copper_graph_cache.items():
            aug_graph[k].update(nbrs)
        for b in dedup_bridges.values():
            if check_bridge is not None and b["id"] == check_bridge["id"]:
                continue
            fc = _pad_comps_for_layers(b["from_pads"], b.get("from_layers"))
            tc = _pad_comps_for_layers(b["to_pads"], b.get("to_layers"))
            for c1 in fc:
                for c2 in tc:
                    aug_graph[c1].add(c2)
                    aug_graph[c2].add(c1)
        if check_bridge is None:
            phys_reach = _pad_comps_for_layers(cp_spec["return_pads"], cp_spec.get("return_layers"))
            pending = list(phys_reach)
            while pending:
                nxt_set = aug_graph.get(pending.pop(), set()) - phys_reach
                phys_reach.update(nxt_set)
                pending.extend(nxt_set)
            return bool(phys_reach.intersection(_pad_comps_for_layers(cp_spec["source_pads"], cp_spec.get("source_layers"))))
        # Check if BOTH ends of check_bridge physically reach {source, return} without check_bridge
        seeds = _pad_comps_for_layers(cp_spec["return_pads"], cp_spec.get("return_layers")) | _pad_comps_for_layers(
            cp_spec["source_pads"], cp_spec.get("source_layers")
        )
        phys_reach = set(seeds)
        pending = list(phys_reach)
        while pending:
            nxt_set = aug_graph.get(pending.pop(), set()) - phys_reach
            phys_reach.update(nxt_set)
            pending.extend(nxt_set)
        fc = _pad_comps_for_layers(check_bridge["from_pads"], check_bridge.get("from_layers"))
        tc = _pad_comps_for_layers(check_bridge["to_pads"], check_bridge.get("to_layers"))
        return bool(fc and tc and phys_reach.intersection(fc) and phys_reach.intersection(tc))

    # Classify each path's connectivity & check every required conducting bridge
    connected_ports: list[dict[str, Any]] = []
    results_by_idx: dict[int, dict[str, Any]] = {}
    for pinfo in path_ports:
        cp = pinfo["cp"]
        ret_reach = _bfs_nodes([pinfo["ret_nid"]]) if pinfo["ret_sheet_nodes"] else set()
        if pinfo["src_nid"] not in ret_reach or not pinfo["src_sheet_nodes"] or not pinfo["ret_sheet_nodes"]:
            mesh_disc = _check_phys_connected(cp, check_bridge=None)
            results_by_idx[pinfo["idx"]] = {
                "name": cp["name"],
                "connected": False,
                "mesh_disconnected": mesh_disc,
                "disconnected_bridges": [],
                "mesh_disconnected_bridges": [],
                "participating_nets": cp["participating_nets"],
                "current_a": float(cp["current_a"]),
                "total_nodes": total_nodes,
                "active_nodes": len(ret_reach),
                "total_loop_drop_mv": None,
                "device_drop_mv": None,
                "copper_only_drop_mv": None,
                "copper_loss_w": 0.0,
                "sheet_loss_w": 0.0,
                "barrel_loss_w": 0.0,
                "device_loss_w": 0.0,
                "total_loss_w": 0.0,
                "net_losses_w": {},
                "bridge_currents": [],
                "via_currents": [],
                "max_via_current_a": 0.0,
                "kcl_error_rel": 0.0,
                "power_balance_error_rel": 0.0,
                "hotspot_power_density_w_per_mm2": 0.0,
                "hotspot_location_mm": None,
                "hotspot_layer": None,
                "hotspot_net": None,
            }
            continue

        # Check every required conducting bridge of this path is neither isolated nor dangling
        disc_bridges: list[str] = []
        mesh_disc_bridges: list[str] = []
        for b in cp["bridges"]:
            be = bridge_by_id[b["id"]]
            u_b, v_b = be["u"], be["v"]
            ok_b = False
            if be["from_sheet_nodes"] and be["to_sheet_nodes"] and (u_b in ret_reach) and (v_b in ret_reach):
                wo_reach = _bfs_nodes([pinfo["src_nid"], pinfo["ret_nid"]], skip_eid=be["pre_eid"])
                if (u_b in wo_reach) and (v_b in wo_reach):
                    ok_b = True
            if not ok_b:
                disc_bridges.append(b["id"])
                if _check_phys_connected(cp, check_bridge=b):
                    mesh_disc_bridges.append(b["id"])
        pinfo["disconnected_bridges"] = disc_bridges
        pinfo["mesh_disconnected_bridges"] = mesh_disc_bridges
        pinfo["ret_reach"] = ret_reach
        connected_ports.append(pinfo)

    if not connected_ports:
        return [results_by_idx[i] for i in range(len(group_paths))]

    # 5. Exact node contraction (Union-Find) for ideal 0 Ohm bridges
    uf_parent = list(range(total_nodes))

    def _uf_find(x: int) -> int:
        while uf_parent[x] != x:
            uf_parent[x] = uf_parent[uf_parent[x]]
            x = uf_parent[x]
        return x

    def _uf_union(a: int, b: int) -> None:
        ra, rb = _uf_find(a), _uf_find(b)
        if ra != rb:
            if ra < rb:
                uf_parent[rb] = ra
            else:
                uf_parent[ra] = rb

    for fnid, tnid, _bid in ideal_short_pairs:
        _uf_union(fnid, tnid)

    # Contracted graph adjacency for component partitioning
    c_adj: dict[int, list[int]] = defaultdict(list)
    for u, v in zip(edges_u, edges_v):
        ru, rv = _uf_find(u), _uf_find(v)
        if ru != rv:
            c_adj[ru].append(rv)
            c_adj[rv].append(ru)

    # Partition connected_ports by contracted connected component
    comp_groups: list[tuple[set[int], list[dict[str, Any]]]] = []
    assigned_ports: set[int] = set()
    for pinfo in connected_ports:
        if pinfo["idx"] in assigned_ports:
            continue
        r_ret = _uf_find(pinfo["ret_nid"])
        c_nodes: set[int] = {r_ret}
        q_c: deque[int] = deque([r_ret])
        while q_c:
            cur = q_c.popleft()
            for nxt in c_adj.get(cur, ()):
                if nxt not in c_nodes:
                    c_nodes.add(nxt)
                    q_c.append(nxt)
        members: list[dict[str, Any]] = []
        for other in connected_ports:
            if other["idx"] not in assigned_ports and _uf_find(other["ret_nid"]) in c_nodes:
                members.append(other)
                assigned_ports.add(other["idx"])
        comp_groups.append((c_nodes, members))

    # 6. Solve ONE coupled SPD matrix per connected component with ONE Dirichlet clamp
    for c_nodes, members in comp_groups:
        clamp_nid = _uf_find(members[0]["ret_nid"])
        free_nodes = sorted(n for n in c_nodes if n != clamp_nid)
        n_free = len(free_nodes)
        g2r = {gn: idx for idx, gn in enumerate(free_nodes)}

        rows: list[int] = []
        cols: list[int] = []
        vals: list[float] = []
        rhs = np.zeros(n_free, dtype=np.float64)

        expected_clamp_sink = 0.0
        total_group_i = 0.0
        for pinfo in members:
            i_p = float(pinfo["cp"]["current_a"])
            total_group_i += i_p
            r_src = _uf_find(pinfo["src_nid"])
            r_ret = _uf_find(pinfo["ret_nid"])
            if r_src != clamp_nid:
                rhs[g2r[r_src]] += i_p
            if r_ret != clamp_nid:
                rhs[g2r[r_ret]] -= i_p
            else:
                expected_clamp_sink += i_p

        clamp_incident_edges: list[tuple[int, float]] = []
        active_edges: list[tuple[int, int, float, dict[str, Any]]] = []
        for u, v, g, meta in zip(edges_u, edges_v, edges_g, edge_meta):
            ru, rv = _uf_find(u), _uf_find(v)
            if ru not in c_nodes or rv not in c_nodes or ru == rv:
                continue
            active_edges.append((ru, rv, g, meta))
            if ru == clamp_nid:
                r_idx = g2r[rv]
                rows.append(r_idx)
                cols.append(r_idx)
                vals.append(g)
                clamp_incident_edges.append((rv, g))
            elif rv == clamp_nid:
                r_idx = g2r[ru]
                rows.append(r_idx)
                cols.append(r_idx)
                vals.append(g)
                clamp_incident_edges.append((ru, g))
            else:
                idx_u, idx_v = g2r[ru], g2r[rv]
                rows.extend((idx_u, idx_v, idx_u, idx_v))
                cols.extend((idx_u, idx_v, idx_v, idx_u))
                vals.extend((g, g, -g, -g))

        if n_free == 0:
            V_rep: dict[int, float] = {clamp_nid: 0.0}
            u_free = np.zeros(0, dtype=np.float64)
            lu = None
            kcl_err_rel = 0.0
        else:
            A = sp.coo_matrix((vals, (rows, cols)), shape=(n_free, n_free), dtype=np.float64).tocsc()
            lu = spla.splu(A)
            u_free = lu.solve(rhs)
            if not np.all(np.isfinite(u_free)):
                names = [m["cp"]["name"] for m in members]
                raise RuntimeError(f"Non-finite nodal voltage in commutation group {names}")

            V_rep = {clamp_nid: 0.0}
            for gn, idx in g2r.items():
                V_rep[gn] = float(u_free[idx])

            i_clamp_in = sum(g * V_rep[nbr] for nbr, g in clamp_incident_edges)
            i_scale = max(total_group_i, 1e-12)
            clamp_kcl_rel = abs(i_clamp_in - expected_clamp_sink) / i_scale
            free_kcl_res = float(np.max(np.abs(A.dot(u_free) - rhs)))
            kcl_err_rel = max(clamp_kcl_rel, free_kcl_res / i_scale)

        # Tellegen power balance & copper/device losses across the simultaneous network
        p_supplied = 0.0
        for pinfo in members:
            i_p = float(pinfo["cp"]["current_a"])
            p_supplied += i_p * (V_rep[_uf_find(pinfo["src_nid"])] - V_rep[_uf_find(pinfo["ret_nid"])])

        p_dissipated_total = 0.0
        p_sheet = 0.0
        p_barrel = 0.0
        p_device = 0.0
        net_losses_w: dict[str, float] = defaultdict(float)
        node_power_w: dict[int, float] = defaultdict(float)

        for ru, rv, g, meta in active_edges:
            dv = V_rep[ru] - V_rep[rv]
            pe = g * dv * dv
            p_dissipated_total += pe
            ekind = meta["kind"]
            if ekind == "sheet":
                p_sheet += pe
                net_losses_w[meta["net"]] += pe
                if "heat_node" in meta:
                    node_power_w[meta["heat_node"]] += pe
                else:
                    node_power_w[ru] += 0.5 * pe
                    node_power_w[rv] += 0.5 * pe
            elif ekind == "barrel":
                p_barrel += pe
                net_losses_w[meta["net"]] += pe
            elif ekind == "device_bridge":
                p_device += pe

        p_copper = p_sheet + p_barrel
        power_err_rel = abs(p_supplied - p_dissipated_total) / max(abs(p_supplied), 1e-15)

        # Per-bridge current & drop telemetry (including ideal 0-Ohm bridges)
        bridge_telemetry: dict[str, dict[str, Any]] = {}
        for be in bridge_edges:
            ru, rv = _uf_find(be["u"]), _uf_find(be["v"])
            if ru not in V_rep or rv not in V_rep:
                continue
            if be["is_ideal_short"]:
                # Exact KCL current entering from_node through its pad tie edges
                i_from = sum(
                    g_t * (V_rep[_uf_find(sn)] - V_rep[ru])
                    for sn, g_t in be["from_tie_edges"]
                    if _uf_find(sn) in V_rep
                )
                curr_b = abs(i_from)
                dv_mv = 0.0
                loss_b = 0.0
            else:
                dv = V_rep[ru] - V_rep[rv]
                curr_b = abs(be["g_s"] * dv)
                dv_mv = abs(dv) * 1e3
                loss_b = be["g_s"] * dv * dv
            bridge_telemetry[be["id"]] = {
                "id": be["id"],
                "ref": be["ref"],
                "kind": be["kind"],
                "from_net": be["from_net"],
                "to_net": be["to_net"],
                "r_device_mohm": be["r_device_mohm"],
                "current_a": round(curr_b, 6),
                "dv_mv": round(dv_mv, 5),
                "loss_w": round(loss_b, 6),
            }

        # Per-via current & full-barrel total loss across ALL participating nets in this component
        barrel_summary: dict[tuple[str, str], dict[str, Any]] = {}
        barrel_total_loss_w: dict[tuple[str, str], float] = defaultdict(float)
        for vb in via_barrel_edges:
            ru, rv = _uf_find(vb["u"]), _uf_find(vb["v"])
            if ru not in V_rep or rv not in V_rep:
                continue
            dv = V_rep[ru] - V_rep[rv]
            curr_v = abs(vb["g_s"] * dv)
            loss_v = vb["g_s"] * dv * dv
            bkey = (vb["barrel_id"], vb["net"])
            barrel_total_loss_w[bkey] += loss_v
            if bkey not in barrel_summary or curr_v > barrel_summary[bkey]["max_segment_current_a"]:
                barrel_summary[bkey] = {
                    "via_id": vb["barrel_id"],
                    "kind": vb["kind"],
                    "net": vb["net"],
                    "x_mm": round(vb["x_mm"], 4),
                    "y_mm": round(vb["y_mm"], 4),
                    "layers": vb["layers"],
                    "drill_mm": round(vb["drill_mm"], 4),
                    "drill_y_mm": round(vb["drill_y_mm"], 4),
                    "barrel_r_mohm": round(vb["r_mohm"], 5),
                    "barrel_dv_mv": round(abs(dv) * 1e3, 5),
                    "current_a": round(curr_v, 6),
                    "max_segment_current_a": round(curr_v, 6),
                    "segment_loss_mw": round(loss_v * 1e3, 6),
                    "total_barrel_loss_mw": 0.0,
                    "loss_mw": 0.0,
                }
        for bkey, rec in barrel_summary.items():
            tot_mw = round(barrel_total_loss_w[bkey] * 1e3, 6)
            rec["total_barrel_loss_mw"] = tot_mw
            rec["loss_mw"] = tot_mw

        comp_via_currents = sorted(barrel_summary.values(), key=lambda x: x["current_a"], reverse=True)

        # Hotspot map per net across the simultaneous component
        net_hotspot: dict[str, tuple[float, list[float] | None, str | None]] = {}
        for cmesh in comp_meshes.values():
            p_grid = np.zeros((cmesh.nx, cmesh.ny), dtype=np.float64)
            a_grid = np.zeros((cmesh.nx, cmesh.ny), dtype=np.float64)
            has_p = False
            fmask = cmesh.full_grid >= 0
            if np.any(fmask):
                a_grid[fmask] = cmesh.h_mm * cmesh.h_mm
                fx_arr, fy_arr = np.nonzero(fmask)
                f_gids = cmesh.node_offset + cmesh.full_grid[fx_arr, fy_arr]
                for xi, yi, gid in zip(fx_arr.tolist(), fy_arr.tolist(), f_gids.tolist()):
                    pw = node_power_w.get(gid, 0.0)
                    if pw > 0.0:
                        p_grid[xi, yi] = pw
                        has_p = True
            for (ix, iy), lnodes in cmesh.cut_cells.items():
                pw = sum(node_power_w.get(cmesh.node_offset + ln, 0.0) for ln in lnodes)
                a_grid[ix, iy] = sum(float(cmesh.node_areas[ln]) for ln in lnodes)
                if pw > 0.0:
                    p_grid[ix, iy] = pw
                    has_p = True
            if not has_p:
                continue
            k = max(1, int(round(hotspot_patch_mm / cmesh.h_mm)))
            kx = min(k, cmesh.nx)
            ky = min(k, cmesh.ny)
            ps_p = np.pad(p_grid, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
            ps_a = np.pad(a_grid, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
            win_p = ps_p[kx:, ky:] - ps_p[:-kx, ky:] - ps_p[kx:, :-ky] + ps_p[:-kx, :-ky]
            win_a = ps_a[kx:, ky:] - ps_a[:-kx, ky:] - ps_a[kx:, :-ky] + ps_a[kx:, :-ky]
            patch_area = max(kx * cmesh.h_mm * ky * cmesh.h_mm, 1e-6)
            denom = np.maximum(win_a, 0.25 * patch_area)
            dens = np.where(win_a > 1e-8, win_p / denom, 0.0)
            flat_idx = int(np.argmax(dens))
            peak_d = float(dens.flat[flat_idx])
            prev_hs = net_hotspot.get(cmesh.comp.net)
            if prev_hs is None or peak_d > prev_hs[0]:
                bi, bj = np.unravel_index(flat_idx, dens.shape)
                loc = [
                    round(cmesh.x0 + (bi + 0.5 * kx) * cmesh.h_mm, 4),
                    round(cmesh.y0 + (bj + 0.5 * ky) * cmesh.h_mm, 4),
                ]
                net_hotspot[cmesh.comp.net] = (peak_d, loc, cmesh.comp.layer)

        # Precompute vectorized edge arrays if >= 2 simultaneous paths need exact adjoint drop split
        if len(members) >= 2 and lu is not None:
            # Map contracted node -> dense array index [0..n_free] where clamp_nid -> n_free
            c_idx_map = dict(g2r)
            c_idx_map[clamp_nid] = n_free
            v_vec = np.zeros(n_free + 1, dtype=np.float64)
            v_vec[:n_free] = u_free
            cu_u_l, cu_v_l, cu_i_l = [], [], []
            dv_u_l, dv_v_l, dv_i_l = [], [], []
            for ru, rv, g, meta in active_edges:
                iu, iv = c_idx_map[ru], c_idx_map[rv]
                i_e = g * (v_vec[iu] - v_vec[iv])
                ek = meta["kind"]
                if ek in ("sheet", "barrel"):
                    cu_u_l.append(iu)
                    cu_v_l.append(iv)
                    cu_i_l.append(i_e)
                elif ek == "device_bridge":
                    dv_u_l.append(iu)
                    dv_v_l.append(iv)
                    dv_i_l.append(i_e)
            cu_u_arr = np.asarray(cu_u_l, dtype=np.int64)
            cu_v_arr = np.asarray(cu_v_l, dtype=np.int64)
            cu_i_arr = np.asarray(cu_i_l, dtype=np.float64)
            dv_u_arr = np.asarray(dv_u_l, dtype=np.int64)
            dv_v_arr = np.asarray(dv_v_l, dtype=np.int64)
            dv_i_arr = np.asarray(dv_i_l, dtype=np.float64)

        for pinfo in members:
            cp = pinfo["cp"]
            i_p = float(cp["current_a"])
            r_src = _uf_find(pinfo["src_nid"])
            r_ret = _uf_find(pinfo["ret_nid"])
            tot_drop_mv = (V_rep[r_src] - V_rep[r_ret]) * 1e3

            if len(members) == 1:
                dev_drop_mv = (p_device / i_p) * 1e3 if i_p > 0 else 0.0
                cu_drop_mv = (p_copper / i_p) * 1e3 if i_p > 0 else 0.0
            elif lu is not None:
                # Exact Tellegen adjoint decomposition: V[src]-V[ret] = sum_e I_e * dV_hat_e
                rhs_hat = np.zeros(n_free, dtype=np.float64)
                if r_src != clamp_nid:
                    rhs_hat[g2r[r_src]] += 1.0
                if r_ret != clamp_nid:
                    rhs_hat[g2r[r_ret]] -= 1.0
                vh_vec = np.zeros(n_free + 1, dtype=np.float64)
                vh_vec[:n_free] = lu.solve(rhs_hat)
                cu_drop_mv = (
                    float(np.sum(cu_i_arr * (vh_vec[cu_u_arr] - vh_vec[cu_v_arr]))) * 1e3
                    if len(cu_i_arr) > 0
                    else 0.0
                )
                dev_drop_mv = (
                    float(np.sum(dv_i_arr * (vh_vec[dv_u_arr] - vh_vec[dv_v_arr]))) * 1e3
                    if len(dv_i_arr) > 0
                    else 0.0
                )
            else:
                dev_drop_mv = 0.0
                cu_drop_mv = 0.0

            cp_net_set = set(cp["participating_nets"])
            cp_vias = [vc for vc in comp_via_currents if vc["net"] in cp_net_set]
            cp_max_via_i = cp_vias[0]["current_a"] if cp_vias else 0.0

            cp_bridge_ids = [b["id"] for b in cp["bridges"]]
            cp_bridge_currents = [
                bridge_telemetry[bid] for bid in cp_bridge_ids if bid in bridge_telemetry
            ]

            best_d = 0.0
            best_loc: list[float] | None = None
            best_lyr: str | None = None
            best_net: str | None = None
            for pn in cp["participating_nets"]:
                hs_info = net_hotspot.get(pn)
                if hs_info is not None and hs_info[0] > best_d:
                    best_d, best_loc, best_lyr = hs_info
                    best_net = pn

            results_by_idx[pinfo["idx"]] = {
                "name": cp["name"],
                "connected": True,
                "mesh_disconnected": False,
                "disconnected_bridges": pinfo["disconnected_bridges"],
                "mesh_disconnected_bridges": pinfo["mesh_disconnected_bridges"],
                "participating_nets": cp["participating_nets"],
                "simultaneous_group_paths": [m["cp"]["name"] for m in members],
                "current_a": i_p,
                "total_nodes": total_nodes,
                "active_nodes": len(c_nodes),
                "total_loop_drop_mv": round(tot_drop_mv, 5),
                "device_drop_mv": round(dev_drop_mv, 5),
                "copper_only_drop_mv": round(cu_drop_mv, 5),
                "copper_loss_w": round(p_copper, 6),
                "sheet_loss_w": round(p_sheet, 6),
                "barrel_loss_w": round(p_barrel, 6),
                "device_loss_w": round(p_device, 6),
                "total_loss_w": round(p_dissipated_total, 6),
                "net_losses_w": {k: round(v, 6) for k, v in sorted(net_losses_w.items()) if k in cp_net_set},
                "bridge_currents": cp_bridge_currents,
                "via_currents": cp_vias,
                "max_via_current_a": cp_max_via_i,
                "kcl_error_rel": kcl_err_rel,
                "power_balance_error_rel": power_err_rel,
                "hotspot_power_density_w_per_mm2": round(best_d, 6),
                "hotspot_location_mm": best_loc,
                "hotspot_layer": best_lyr,
                "hotspot_net": best_net,
            }

    return [results_by_idx[i] for i in range(len(group_paths))]


def _solve_commutation_path_dc(
    ir: BoardIR,
    path_spec: dict[str, Any],
    *,
    rho_ohm_m: float,
    via_plating_mm: float,
    hotspot_patch_mm: float,
) -> dict[str, Any]:
    """Single-path wrapper around `_solve_commutation_group_dc`."""
    return _solve_commutation_group_dc(
        ir,
        [path_spec],
        rho_ohm_m=rho_ohm_m,
        via_plating_mm=via_plating_mm,
        hotspot_patch_mm=hotspot_patch_mm,
    )[0]


# ---------------------------------------------------------------------------
# Zero-Config Static Power-Graph Audit & Max-Flow Min-Cut Bottleneck Detector
# ---------------------------------------------------------------------------

_POWER_REF_PREFIX_RE = re.compile(r"^(?:Q|M|L|F|RS|RSH|J|P|K|D|CR|FB|T|VR|PS|BT|BAT|BATT)(?:\d|$|_)", re.IGNORECASE)
_CAP_REF_RE = re.compile(r"^C(?:\d|$|_)", re.IGNORECASE)
_IC_REF_RE = re.compile(r"^(?:U|IC)(?:\d|$|_)", re.IGNORECASE)
_RES_REF_RE = re.compile(r"^R(?:\d|$|_)", re.IGNORECASE)
_SHUNT_VAL_RE = re.compile(r"(?:\b0?[.,]0\d+|\bm[rR]\b|\bmohm\b|shunt)", re.IGNORECASE)
_SIGNAL_NET_HINT_RE = re.compile(
    r"^(?:CLK|SCK|SCLK|MOSI|MISO|CS|NCS|SS|SDA|SCL|TX|RX|UART|SPI|I2C|SWD|SWDIO|SWCLK|"
    r"NRST|RST|RESET|GPIO|ADC|DAC|CAN_?[HL]|USB_?D[PM]|ETH_|MDIO|MDC|PWM|INT|IRQ|"
    r"ENABLE|FAULT|NFAULT|PGOOD|GATE|VREF)(?:$|[_0-9])",
    re.IGNORECASE,
)


def _infer_bridge_kind(ref: str, value: str = "") -> str | None:
    r = ref.strip().upper()
    if _CAP_REF_RE.match(r):
        return None  # Capacitors block DC
    if re.match(r"^(?:Q|M|D|CR)(?:\d|$|_)", r):
        return "switch"
    if re.match(r"^(?:RS|RSH)(?:\d|$|_)", r) or (_RES_REF_RE.match(r) and _SHUNT_VAL_RE.search(value or "")):
        return "shunt"
    if re.match(r"^(?:L|FB|T)(?:\d|$|_)", r):
        return "inductor"
    if re.match(r"^F(?:\d|$|_)", r):
        return "fuse"
    if re.match(r"^(?:J|P|K|MTR|LOAD)(?:\d|$|_)", r):
        return "load"
    return None


def _analyze_net_via_bottlenecks(
    ir: BoardIR,
    net_name: str,
    power_refs: list[str],
    via_cap_a: float = DEFAULT_MAX_VIA_CURRENT_A,
) -> list[dict[str, Any]]:
    """Construct copper-component + individual physical via-barrel multigraph for `net_name`
    and use `scipy.sparse.csgraph.maximum_flow` to detect exact single-via bridges
    (min-cut = 1 small-drill via <= 0.40 mm) separating distinct power component terminals."""
    layer_names = ir.copper_layer_names()
    layer_idx = {l: i for i, l in enumerate(layer_names)}

    comp_ids: list[str] = []
    for lyr in layer_names:
        for c in ir.conductors.get(lyr, {}).get(net_name, []):
            comp_ids.append(c.component_id)
    if len(comp_ids) < 2:
        return []

    c2i = {cid: i for i, cid in enumerate(comp_ids)}
    n_comp = len(comp_ids)

    # Group pads by (ref, frozenset(component_indices)) so distinct non-shorted pins on
    # opposite layers (e.g. an unused connector pin on B.Cu) never mask a real 1-via cut.
    term_groups: dict[tuple[str, frozenset[int]], str] = {}
    power_ref_set = set(power_refs)
    for p in ir.pads:
        if p.net == net_name and p.ref in power_ref_set:
            pcids = frozenset(c2i[cid] for cid in p.component_ids.values() if cid in c2i)
            if pcids:
                term_groups[(p.ref, pcids)] = p.ref

    active_terms = sorted(term_groups.keys(), key=lambda x: (x[0], sorted(x[1])))
    if len({t[0] for t in active_terms}) < 2:
        return []

    via_cap_ma = max(1, int(round(via_cap_a * 1000.0)))
    # Collect individual physical barrel edges between component indices
    phys_edges: list[dict[str, Any]] = []
    cap_map: dict[tuple[int, int], int] = defaultdict(int)

    for v in ir.vias:
        if v.net != net_name or len(v.contacts) < 2:
            continue
        c_lyrs = sorted(
            (l for l in v.contacts if l in layer_idx and v.contacts[l] in c2i),
            key=lambda l: layer_idx[l],
        )
        is_small = float(v.drill_mm) <= SMALL_VIA_BOTTLENECK_MAX_DRILL_MM + 1e-6
        # Scale larger drill vias proportionally; keep small-drill vias at exact via_cap_ma
        edge_cap_ma = via_cap_ma if is_small else max(via_cap_ma, int(round(via_cap_ma * (v.drill_mm / 0.30))))
        for la, lb in zip(c_lyrs[:-1], c_lyrs[1:]):
            u = c2i[v.contacts[la]]
            w = c2i[v.contacts[lb]]
            if u == w:
                continue
            cap_map[(u, w)] += edge_cap_ma
            cap_map[(w, u)] += edge_cap_ma
            phys_edges.append(
                {
                    "u": u,
                    "v": w,
                    "via_id": v.via_id,
                    "kind": "via",
                    "x_mm": float(v.x_mm),
                    "y_mm": float(v.y_mm),
                    "drill_mm": float(v.drill_mm),
                    "layers": [la, lb],
                    "cap_ma": edge_cap_ma,
                    "is_small_via": is_small,
                }
            )

    for p in ir.pads:
        if p.net != net_name or not p.is_thru or p.drill_mm <= 0 or len(p.component_ids) < 2:
            continue
        c_lyrs = sorted(
            (l for l in p.component_ids if l in layer_idx and p.component_ids[l] in c2i),
            key=lambda l: layer_idx[l],
        )
        is_small = float(p.drill_mm) <= SMALL_VIA_BOTTLENECK_MAX_DRILL_MM + 1e-6
        edge_cap_ma = via_cap_ma if is_small else max(via_cap_ma * 2, int(round(via_cap_ma * (p.drill_mm / 0.30))))
        for la, lb in zip(c_lyrs[:-1], c_lyrs[1:]):
            u = c2i[p.component_ids[la]]
            w = c2i[p.component_ids[lb]]
            if u == w:
                continue
            cap_map[(u, w)] += edge_cap_ma
            cap_map[(w, u)] += edge_cap_ma
            phys_edges.append(
                {
                    "u": u,
                    "v": w,
                    "via_id": f"PTH:{p.pad_id}",
                    "kind": "pth_pad",
                    "x_mm": float(p.center_mm[0]),
                    "y_mm": float(p.center_mm[1]),
                    "drill_mm": float(p.drill_mm),
                    "layers": [la, lb],
                    "cap_ma": edge_cap_ma,
                    "is_small_via": False,  # Only vias are flagged as small-drill via bottlenecks
                }
            )

    if not phys_edges:
        return []

    inf_cap = max(via_cap_ma * (len(phys_edges) + 10), 10_000_000)

    # Helper to test if removing one physical edge index disconnects src_set from dst_set
    def _is_cut_edge(drop_idx: int, src_set: set[int], dst_set: set[int]) -> bool:
        adj_l: dict[int, list[int]] = defaultdict(list)
        for ei, pe in enumerate(phys_edges):
            if ei == drop_idx:
                continue
            adj_l[pe["u"]].append(pe["v"])
            adj_l[pe["v"]].append(pe["u"])
        seen = set(src_set)
        q = deque(src_set)
        while q:
            cur = q.popleft()
            if cur in dst_set:
                return False
            for nxt in adj_l.get(cur, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    q.append(nxt)
        return True

    # Evaluate max-flow between every disjoint pair of distinct power terminals
    bottlenecks_by_via: dict[str, dict[str, Any]] = {}
    s_node = n_comp
    t_node = n_comp + 1
    n_tot = n_comp + 2

    base_rows: list[int] = []
    base_cols: list[int] = []
    base_vals: list[int] = []
    for (u, w), cval in cap_map.items():
        base_rows.append(u)
        base_cols.append(w)
        base_vals.append(cval)

    for i_a in range(len(active_terms)):
        ref_a, comps_a_fs = active_terms[i_a]
        comps_a = set(comps_a_fs)
        for i_b in range(i_a + 1, len(active_terms)):
            ref_b, comps_b_fs = active_terms[i_b]
            if ref_a == ref_b:
                continue
            comps_b = set(comps_b_fs)
            if comps_a & comps_b:
                # Directly connected on the same copper component (no via transition required)
                continue
            rows = list(base_rows)
            cols = list(base_cols)
            vals = list(base_vals)
            for ca in comps_a:
                rows.append(s_node)
                cols.append(ca)
                vals.append(inf_cap)
            for cb in comps_b:
                rows.append(cb)
                cols.append(t_node)
                vals.append(inf_cap)
            cap_mat = sp.csr_matrix((vals, (rows, cols)), shape=(n_tot, n_tot), dtype=np.int64)
            mf = csgraph_maximum_flow(cap_mat, s_node, t_node)
            flow_ma = int(mf.flow_value)
            if flow_ma <= 0 or flow_ma > via_cap_ma:
                continue
            # Min-cut <= 1 small via capacity! Identify every small-drill via bridge separating comps_a and comps_b
            for ei, pe in enumerate(phys_edges):
                if not pe["is_small_via"]:
                    continue
                if pe["cap_ma"] == flow_ma and _is_cut_edge(ei, comps_a, comps_b):
                    vid = pe["via_id"]
                    rec = bottlenecks_by_via.get(vid)
                    if rec is None:
                        rec = {
                            "net": net_name,
                            "via_id": vid,
                            "x_mm": round(pe["x_mm"], 4),
                            "y_mm": round(pe["y_mm"], 4),
                            "drill_mm": round(pe["drill_mm"], 4),
                            "layers": pe["layers"],
                            "max_flow_a": round(flow_ma / 1000.0, 4),
                            "separated_pairs": [],
                            "separated_refs": set(),
                        }
                        bottlenecks_by_via[vid] = rec
                    rec["separated_pairs"].append([ref_a, ref_b])
                    rec["separated_refs"].add(ref_a)
                    rec["separated_refs"].add(ref_b)

    out: list[dict[str, Any]] = []
    for rec in sorted(bottlenecks_by_via.values(), key=lambda x: (x["net"], x["via_id"])):
        rec["separated_refs"] = sorted(rec["separated_refs"])
        out.append(rec)
    return out


_GND_NET_HINT_RE = re.compile(r"^(?:P?GND|AGND|DGND|SGND|VSS|0V|COM|RTN|RETURN)(?:$|[_0-9])", re.IGNORECASE)
_SUPPLY_NET_HINT_RE = re.compile(
    r"^(?:\+?\d+(?:V\d*|\.\d+V?)|VBAT|V_?BAT|VIN|V_?IN|VBUS|V_?BUS|VSYS|V_?SYS|VDD|V_?DD|VCC|V_?CC|VMOT|V_?MOT|VPWR|PWR_?IN)(?:$|[_0-9])",
    re.IGNORECASE,
)


def _parse_shunt_mohm(value: str) -> float | None:
    s = (value or "").strip()
    m_mr = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:m[rR]\b|m[oO]hm\b)", s)
    if m_mr:
        try:
            v = float(m_mr.group(1).replace(",", "."))
            if v > 0:
                return v
        except ValueError:
            pass
    m_dec = re.search(r"\b(0[.,]0\d+)\s*(?:[rR]|ohm)?\b", s, re.IGNORECASE)
    if m_dec:
        try:
            v = float(m_dec.group(1).replace(",", ".")) * 1e3
            if v > 0:
                return v
        except ValueError:
            pass
    return None


def _component_effective_width_mm(comp: CopperComponent) -> float:
    """Estimate characteristic width w_eff = 2 * Area / Perimeter (mm).

    A thin 0.20 mm x 25 mm signal trace has area 5.0 mm^2 but w_eff ~ 0.20 mm, whereas a
    true power pour/bus has w_eff >= 0.45 mm. This prevents long thin signal traces from
    being misclassified as wide power pours based on area alone.
    """
    if comp.polygon is None or comp.polygon.is_empty:
        return 0.0
    perim = float(comp.polygon.length)
    if perim <= 1e-9:
        return 0.0
    return float(2.0 * comp.area_mm2 / perim)


def _discover_power_topology(
    ir: BoardIR,
    default_max_via_current_a: float = DEFAULT_MAX_VIA_CURRENT_A,
    extra_nets: set[str] | None = None,
) -> dict[str, Any]:
    """Zero-config static power-graph discovery from extracted BoardIR.

    1. Direct power-net identification (wide tracks >= 0.50 mm or true wide copper pours
       with area >= 4.0 mm^2 AND effective width >= 0.45 mm, never promoting long thin
       <= 0.25 mm signal traces by area alone).
    2. Outward BFS traversal from seed power nets (direct-discovered + declared `extra_nets`)
       through series power footprints (MOSFET/switch, shunt, inductor, fuse) so short
       intermediate phase/shunt nets (e.g. 0.40 mm trace, 0.85 mm^2) are ALWAYS discovered.
    """
    pads_by_net_ref: dict[str, dict[str, list[PadRecord]]] = defaultdict(lambda: defaultdict(list))
    nets_by_ref: dict[str, dict[str, list[PadRecord]]] = defaultdict(lambda: defaultdict(list))
    for p in ir.pads:
        if p.net:
            pads_by_net_ref[p.net][p.ref].append(p)
            nets_by_ref[p.ref][p.net].append(p)

    segs_by_net: dict[str, list[Any]] = defaultdict(list)
    for s in ir.segments:
        if s.net:
            segs_by_net[s.net].append(s)

    vias_by_net: dict[str, list[ViaRecord]] = defaultdict(list)
    for v in ir.vias:
        if v.net:
            vias_by_net[v.net].append(v)

    comps_by_net: dict[str, list[CopperComponent]] = defaultdict(list)
    for layer_map in ir.conductors.values():
        for net_name, clist in layer_map.items():
            if net_name:
                comps_by_net[net_name].extend(clist)

    def _net_copper_metrics(net_name: str) -> tuple[float, float, bool]:
        segs = segs_by_net.get(net_name, [])
        comps = comps_by_net.get(net_name, [])
        max_track_w = max((float(s.width_mm) for s in segs), default=0.0)
        total_area = sum(float(c.area_mm2) for c in comps)
        has_wide_pour = any(
            float(c.area_mm2) >= 4.0 and _component_effective_width_mm(c) >= POWER_TRACK_MIN_WIDTH_MM - 0.05
            for c in comps
        )
        has_wide_copper = (max_track_w >= POWER_TRACK_MIN_WIDTH_MM - 1e-6) or has_wide_pour
        return max_track_w, total_area, has_wide_copper

    def _ref_is_power_candidate(ref: str, plist: list[PadRecord], has_wide_copper: bool, force_series: bool = False) -> bool:
        if _CAP_REF_RE.match(ref):
            return False
        max_pad_area = max(
            (float(p.polygon.area) if p.polygon is not None else float(p.size_mm[0] * p.size_mm[1]) for p in plist),
            default=0.0,
        )
        is_multi_pad = len(plist) >= 2
        is_large_pad = max_pad_area >= 1.5
        is_power_prefix = bool(_POWER_REF_PREFIX_RE.match(ref))
        fp_val = ir.footprints[ref].value if ref in ir.footprints else (plist[0].value if plist else "")
        is_shunt_res = bool(_RES_REF_RE.match(ref)) and (
            is_large_pad or is_multi_pad or bool(_SHUNT_VAL_RE.search(fp_val or ""))
        )
        is_power_ic = bool(_IC_REF_RE.match(ref)) and (is_multi_pad or is_large_pad or has_wide_copper)
        if force_series and (is_power_prefix or is_shunt_res or is_large_pad or is_multi_pad):
            return True
        return bool(
            (is_multi_pad and (has_wide_copper or is_power_prefix or max_pad_area >= 0.5))
            or is_large_pad
            or is_shunt_res
            or (is_power_prefix and has_wide_copper)
            or (is_power_ic and has_wide_copper)
        )

    power_net_names: set[str] = set()
    net_power_refs: dict[str, list[str]] = {}
    discovery_reason: dict[str, str] = {}

    # Pass 1: Direct wide-copper / power-terminal net discovery
    for net_name in sorted(ir.all_nets):
        if not net_name:
            continue
        ref_map = pads_by_net_ref.get(net_name, {})
        if len(ref_map) < 2:
            continue
        max_track_w, _total_area, has_wide_copper = _net_copper_metrics(net_name)
        is_signal_hint = bool(_SIGNAL_NET_HINT_RE.match(net_name)) and not has_wide_copper
        if is_signal_hint:
            continue

        p_refs = [
            ref
            for ref, plist in sorted(ref_map.items())
            if _ref_is_power_candidate(ref, plist, has_wide_copper, force_series=False)
        ]
        if len(p_refs) >= 2:
            power_net_names.add(net_name)
            net_power_refs[net_name] = p_refs
            discovery_reason[net_name] = "direct_copper_or_terminals"

    # Pass 2: Outward BFS traversal from seed power nets (direct + declared extra_nets)
    # through series power components (MOSFETs/switches, shunts, inductors, fuses)
    # so short/narrow intermediate phase nets (e.g. 0.40 mm, 0.852 mm^2) are ALWAYS found.
    seed_nets: set[str] = set(power_net_names) | {n for n in (extra_nets or set()) if n in ir.all_nets}
    # Also seed any net explicitly named like a supply/ground rail with >= 2 non-cap refs
    for net_name in sorted(ir.all_nets):
        if not net_name or net_name in seed_nets:
            continue
        ref_map = pads_by_net_ref.get(net_name, {})
        non_cap = [r for r in ref_map if not _CAP_REF_RE.match(r)]
        if len(non_cap) >= 2 and (_SUPPLY_NET_HINT_RE.match(net_name) or _GND_NET_HINT_RE.match(net_name)):
            seed_nets.add(net_name)

    bfs_q: deque[str] = deque(sorted(seed_nets))
    visited_power: set[str] = set(seed_nets)
    while bfs_q:
        cur_net = bfs_q.popleft()
        ref_map = pads_by_net_ref.get(cur_net, {})
        for ref in sorted(ref_map.keys()):
            fp = ir.footprints.get(ref)
            fp_val = fp.value if fp is not None else ""
            kind = _infer_bridge_kind(ref, fp_val)
            if kind not in ("switch", "shunt", "inductor", "fuse"):
                continue
            ref_nets = nets_by_ref.get(ref, {})
            for nxt_net, nxt_pads_on_ref in sorted(ref_nets.items()):
                if not nxt_net or nxt_net == cur_net or nxt_net in visited_power:
                    continue
                if _SIGNAL_NET_HINT_RE.match(nxt_net):
                    continue
                nxt_ref_map = pads_by_net_ref.get(nxt_net, {})
                non_cap_refs = [r for r in sorted(nxt_ref_map.keys()) if not _CAP_REF_RE.match(r)]
                if len(non_cap_refs) < 2:
                    continue
                _mtw, _ta, nxt_wide = _net_copper_metrics(nxt_net)
                # For 2-terminal series devices (shunt, inductor, fuse), the opposite terminal is always force path.
                # For 3+ net switches (MOSFETs), avoid following gate control lines to small single-pin ICs/resistors.
                is_force_branch = kind in ("shunt", "inductor", "fuse")
                if not is_force_branch:
                    other_refs = [r for r in non_cap_refs if r != ref]
                    has_other_power_part = any(
                        _ref_is_power_candidate(r, nxt_ref_map[r], nxt_wide, force_series=True)
                        for r in other_refs
                    )
                    is_force_branch = (
                        len(ref_nets) <= 2
                        or len(nxt_pads_on_ref) >= 2
                        or nxt_wide
                        or has_other_power_part
                    )
                if is_force_branch:
                    visited_power.add(nxt_net)
                    bfs_q.append(nxt_net)
                    power_net_names.add(nxt_net)
                    p_refs_nxt = [
                        r
                        for r in non_cap_refs
                        if r == ref or _ref_is_power_candidate(r, nxt_ref_map[r], nxt_wide, force_series=True)
                    ]
                    if len(p_refs_nxt) < 2:
                        p_refs_nxt = non_cap_refs
                    net_power_refs[nxt_net] = p_refs_nxt
                    discovery_reason.setdefault(nxt_net, f"power_series_traversal_via_{ref}")

    power_path_nets: list[dict[str, Any]] = []
    for net_name in sorted(power_net_names):
        max_track_w, total_area, _hwc = _net_copper_metrics(net_name)
        comps = comps_by_net.get(net_name, [])
        power_path_nets.append(
            {
                "net": net_name,
                "power_refs": net_power_refs.get(net_name, []),
                "max_track_width_mm": round(max_track_w, 4),
                "total_copper_area_mm2": round(total_area, 3),
                "copper_components": len(comps),
                "via_count": len(vias_by_net.get(net_name, [])),
                "discovery": discovery_reason.get(net_name, "direct_copper_or_terminals"),
            }
        )

    # Also ensure any explicitly audited nets get their terminal refs populated for bottleneck scanning
    scan_nets = set(power_net_names) | (extra_nets or set())
    for net_name in sorted(scan_nets - power_net_names):
        ref_map = pads_by_net_ref.get(net_name, {})
        all_non_cap = sorted(r for r in ref_map if not _CAP_REF_RE.match(r))
        if len(all_non_cap) >= 2:
            net_power_refs[net_name] = all_non_cap

    # Auto-detect candidate series bridges connecting >= 2 power-candidate nets.
    # Keep `series_bridges[]` strictly within ALLOWED_BRIDGE_KEYS so entries can be copied
    # directly into a spec without unknown-key rejection; emit topology metadata separately
    # in `series_bridge_meta` and supply-to-ground connectors in `power_port_candidates`.
    series_bridges: list[dict[str, Any]] = []
    series_bridge_meta: list[dict[str, Any]] = []
    power_port_candidates: list[dict[str, Any]] = []
    for ref, fp in sorted(ir.footprints.items()):
        kind = _infer_bridge_kind(ref, fp.value)
        if kind is None:
            continue
        net_to_pads: dict[str, list[str]] = defaultdict(list)
        for p in ir.pads:
            if p.ref == ref and p.net in power_net_names:
                if p.pad_id not in net_to_pads[p.net]:
                    net_to_pads[p.net].append(p.pad_id)
        if len(net_to_pads) == 2:
            n_a, n_b = sorted(net_to_pads.keys())
            f_pad = net_to_pads[n_a] if len(net_to_pads[n_a]) > 1 else net_to_pads[n_a][0]
            t_pad = net_to_pads[n_b] if len(net_to_pads[n_b]) > 1 else net_to_pads[n_b][0]
            if kind == "load" and (
                (_SUPPLY_NET_HINT_RE.match(n_a) and _GND_NET_HINT_RE.match(n_b))
                or (_SUPPLY_NET_HINT_RE.match(n_b) and _GND_NET_HINT_RE.match(n_a))
            ):
                power_port_candidates.append(
                    {
                        "ref": ref,
                        "role": "power_supply_port_candidate",
                        "nets": [n_a, n_b],
                        "pads": {n_a: f_pad, n_b: t_pad},
                        "notes": "Connector bridges supply rail and ground; likely power input/source port rather than a load bridge.",
                    }
                )
                continue
            r_val: float | None
            r_status: str
            note_txt: str
            if kind == "shunt":
                parsed_r = _parse_shunt_mohm(fp.value)
                if parsed_r is not None:
                    r_val = parsed_r
                    r_status = "parsed_from_value"
                    note_txt = f"Shunt resistance parsed from footprint value '{fp.value}' ({n_a} <-> {n_b})."
                else:
                    r_val = 2.0
                    r_status = "estimated_default"
                    note_txt = f"Estimated shunt resistance ({n_a} <-> {n_b}); replace with datasheet value."
            elif kind == "load":
                r_val = None
                r_status = "undetermined"
                note_txt = f"Connector/load resistance undetermined ({n_a} <-> {n_b}); set r_device_mohm before running audit."
            else:
                r_val = {"switch": 5.0, "inductor": 10.0, "fuse": 5.0}.get(kind, 5.0)
                r_status = "estimated_default"
                note_txt = f"Estimated {kind} resistance ({n_a} <-> {n_b}); replace with datasheet value."

            bid = f"{ref}_BRIDGE"
            series_bridges.append(
                {
                    "id": bid,
                    "ref": ref,
                    "kind": kind,
                    "from_pad": f_pad,
                    "to_pad": t_pad,
                    "r_device_mohm": r_val,
                    "notes": note_txt,
                }
            )
            series_bridge_meta.append(
                {
                    "id": bid,
                    "ref": ref,
                    "kind": kind,
                    "from_net": n_a,
                    "to_net": n_b,
                    "r_device_mohm_status": r_status,
                }
            )

    # Run static max-flow single-via bottleneck analysis on all scanned power nets
    single_via_bottlenecks: list[dict[str, Any]] = []
    for net_name in sorted(scan_nets):
        prefs = net_power_refs.get(net_name, [])
        if len(prefs) < 2:
            continue
        bns = _analyze_net_via_bottlenecks(ir, net_name, prefs, via_cap_a=default_max_via_current_a)
        single_via_bottlenecks.extend(bns)

    return {
        "power_path_nets": power_path_nets,
        "power_net_names": sorted(power_net_names),
        "series_bridges": series_bridges,
        "series_bridge_meta": series_bridge_meta,
        "power_port_candidates": power_port_candidates,
        "single_via_bottlenecks": single_via_bottlenecks,
    }


def run_dc_ir_plan(ir: BoardIR, max_via_current_a: float = DEFAULT_MAX_VIA_CURRENT_A) -> dict[str, Any]:
    """Zero-config `--plan` tool mode (exit 0): discover power topology, series bridges & via bottlenecks."""
    t0 = time.perf_counter()
    topo = _discover_power_topology(ir, default_max_via_current_a=max_via_current_a)
    bottlenecks_out: list[dict[str, Any]] = []
    for bn in topo["single_via_bottlenecks"]:
        rec = dict(bn)
        rec["repair"] = {
            "cmd": f"pcbx route via-bank --net {bn['net']} --target-a {max(2.0, 2.0 * max_via_current_a):g}"
        }
        bottlenecks_out.append(rec)

    return {
        "schema_version": DC_IR_GATE_VERSION,
        "status": "PASS",
        "exit_code": EXIT_PASS,
        "mode": "plan",
        "pcb_sha256": ir.source_sha256,
        "blocking_scope": {
            "mode": "plan",
            "power_path_nets": topo["power_net_names"],
        },
        "input_hashes": {"pcb_sha256": ir.source_sha256},
        "solver_version": {
            "dc_ir_gate": DC_IR_GATE_VERSION,
            "em_geometry_ir": SCHEMA_VERSION,
            "scipy": scipy.__version__,
            "numpy": np.__version__,
            "shapely": shapely.__version__,
        },
        "power_path_nets": topo["power_path_nets"],
        "series_bridges": topo["series_bridges"],
        "series_bridge_meta": topo["series_bridge_meta"],
        "power_port_candidates": topo["power_port_candidates"],
        "single_via_bottlenecks": bottlenecks_out,
        "summary": {
            "finding_count": 0,
            "power_path_net_count": len(topo["power_path_nets"]),
            "series_bridge_count": len(topo["series_bridges"]),
            "power_port_candidate_count": len(topo["power_port_candidates"]),
            "single_via_bottleneck_count": len(bottlenecks_out),
        },
        "findings": [],
        "artifacts": {},
        "wall_s": round(time.perf_counter() - t0, 4),
        "peak_rss_bytes": peak_rss_bytes(),
    }


# ---------------------------------------------------------------------------
# Top-Level DC-IR Audit Orchestrator
# ---------------------------------------------------------------------------


def run_dc_ir_audit(
    ir: BoardIR,
    spec: dict[str, Any],
    *,
    strict_power_coverage: bool = False,
) -> dict[str, Any]:
    """Execute full VDD + GND + multi-net commutation DC IR-drop, via current & power-graph audit."""
    t0 = time.perf_counter()
    if _has_example_template_flag(spec):
        msg = "Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'."
        return {
            "schema_version": DC_IR_GATE_VERSION,
            "status": "VALIDATION_INCOMPLETE",
            "reason": "EXAMPLE_SPEC_UNMODIFIED",
            "code": "EXAMPLE_SPEC_UNMODIFIED",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": msg,
            "pcb_sha256": ir.source_sha256,
            "blocking_scope": {"rails": [], "commutation_paths": [], "strict_power_coverage": bool(strict_power_coverage)},
            "input_hashes": {"pcb_sha256": ir.source_sha256},
            "expected_scope": {"rails": 0, "commutation_paths": 0},
            "executed_scope": {"rails": 0, "commutation_paths": 0},
            "findings": [{"code": "EXAMPLE_SPEC_UNMODIFIED", "detail": msg}],
            "artifacts": {},
            "wall_s": round(time.perf_counter() - t0, 4),
            "peak_rss_bytes": peak_rss_bytes(),
        }
    rails, _bridges, comm_paths, val_errors = _validate_dc_ir_spec_full(ir, spec)
    strict_cov = bool(strict_power_coverage or (isinstance(spec, dict) and spec.get("strict_power_coverage") is True))
    if val_errors:
        return {
            "schema_version": DC_IR_GATE_VERSION,
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "pcb_sha256": ir.source_sha256,
            "blocking_scope": {
                "rails": [r["name"] for r in rails],
                "commutation_paths": [cp["name"] for cp in comm_paths],
                "strict_power_coverage": strict_cov,
            },
            "input_hashes": {"pcb_sha256": ir.source_sha256},
            "solver_version": {
                "dc_ir_gate": DC_IR_GATE_VERSION,
                "em_geometry_ir": SCHEMA_VERSION,
                "scipy": scipy.__version__,
                "numpy": np.__version__,
            },
            "expected_scope": {"rails": len(rails), "commutation_paths": len(comm_paths)},
            "executed_scope": {"rails": 0, "commutation_paths": 0},
            "validity_band_hz": [0.0, 0.0],
            "convergence": {},
            "validation_errors": val_errors,
            "findings": [{"code": "INVALID_DC_IR_SPEC", "detail": error} for error in val_errors],
            "artifacts": {},
            "wall_s": round(time.perf_counter() - t0, 4),
            "peak_rss_bytes": peak_rss_bytes(),
        }

    rho_20 = float(spec.get("rho_20c_ohm_m", DEFAULT_RHO_20C_OHM_M))
    alpha_k = float(spec.get("alpha_per_k", DEFAULT_ALPHA_PER_K))
    via_plating = float(spec.get("via_plating_mm", DEFAULT_VIA_PLATING_MM))
    hotspot_patch_mm = float(spec.get("hotspot_patch_mm", DEFAULT_HOTSPOT_PATCH_MM))
    default_via_limit = float(spec.get("max_via_current_a", DEFAULT_MAX_VIA_CURRENT_A))
    exempt_nets: set[str] = set(spec.get("exempt_nets") or [])

    findings: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    spec_relaxations: list[dict[str, Any]] = []
    codes: list[int] = [EXIT_PASS]
    rail_reports: list[dict[str, Any]] = []
    max_kcl_err = 0.0
    max_pwr_err = 0.0

    for rail in rails:
        if float(rail["max_via_current_a"]) > 1.2 + 1e-9:
            spec_relaxations.append(
                {
                    "code": "RELAXED_MAX_VIA_CURRENT",
                    "rail": rail["name"],
                    "field": "max_via_current_a",
                    "value": float(rail["max_via_current_a"]),
                    "default_threshold": 1.2,
                    "detail": (
                        f"Rail '{rail['name']}' relaxed max_via_current_a="
                        f"{float(rail['max_via_current_a']):g} A (> 1.2 A standard threshold)."
                    ),
                }
            )
        for ld in rail["loads"]:
            if float(ld["max_drop_mv"]) > 100.0 + 1e-9:
                spec_relaxations.append(
                    {
                        "code": "RELAXED_MAX_DROP_MV",
                        "rail": rail["name"],
                        "load_ref": ld["ref"],
                        "field": "max_drop_mv",
                        "value": float(ld["max_drop_mv"]),
                        "default_threshold": 100.0,
                        "detail": (
                            f"Rail '{rail['name']}' load '{ld['ref']}' relaxed max_drop_mv="
                            f"{float(ld['max_drop_mv']):g} mV (> 100.0 mV standard threshold)."
                        ),
                    }
                )

    simultaneous = spec.get("operating_mode", "simultaneous") == "simultaneous"
    mesh_cache: dict[tuple[Any, ...], _BaseComponentMesh] = {}
    single_net_cache: dict[tuple[Any, ...], dict[str, Any]] = {}

    def _solve_single_net_cached(
        net_name: str,
        vrm_pad_ids: list[str],
        vrm_voltage_v: float,
        load_terminals: list[dict[str, Any]],
        *,
        rho_ohm_m: float,
        via_plating_mm: float,
        explicit_grid_mm: float | None,
        hotspot_patch_mm: float,
        vrm_pad_layers: dict[str, str | None] | None = None,
    ) -> dict[str, Any]:
        vlmap = vrm_pad_layers or {}
        vrm_sig = tuple(sorted((pid, vlmap.get(pid)) for pid in vrm_pad_ids))
        # Canonicalize load specs independent of rail index / key so identical independent solves reuse exact result
        term_sigs = tuple(
            (
                tuple(sorted((pid, (lt.get("pad_layers") or {}).get(pid)) for pid in lt["pad_ids"])),
                round(float(lt["inject_current_a"]), 12),
            )
            for lt in load_terminals
        )
        cache_key = (
            net_name,
            vrm_sig,
            term_sigs,
            round(float(rho_ohm_m), 15),
            round(float(via_plating_mm), 9),
            None if explicit_grid_mm is None else round(float(explicit_grid_mm), 9),
            round(float(hotspot_patch_mm), 9),
        )
        cached = single_net_cache.get(cache_key)
        if cached is not None:
            src_keys = cached["_term_keys"]
            dst_keys = [lt.get("key", lt["ref"]) for lt in load_terminals]
            v_shift = float(vrm_voltage_v) - float(cached["vrm_voltage_v"])
            key_map = dict(zip(src_keys, dst_keys))
            remapped = dict(cached)
            remapped["vrm_voltage_v"] = vrm_voltage_v
            remapped["load_voltages_v"] = {
                key_map[k]: val + v_shift for k, val in cached["load_voltages_v"].items() if k in key_map
            }
            remapped["disconnected_loads"] = [key_map[k] for k in cached["disconnected_loads"] if k in key_map]
            remapped["mesh_disconnected_loads"] = [
                key_map[k] for k in cached["mesh_disconnected_loads"] if k in key_map
            ]
            remapped["via_currents"] = [dict(vc) for vc in cached["via_currents"]]
            return remapped

        res = _solve_single_net_dc(
            ir,
            net_name,
            vrm_pad_ids,
            vrm_voltage_v,
            load_terminals,
            rho_ohm_m=rho_ohm_m,
            via_plating_mm=via_plating_mm,
            explicit_grid_mm=explicit_grid_mm,
            hotspot_patch_mm=hotspot_patch_mm,
            vrm_pad_layers=vrm_pad_layers,
            mesh_cache=mesh_cache,
        )
        stored = dict(res)
        stored["_term_keys"] = [lt.get("key", lt["ref"]) for lt in load_terminals]
        single_net_cache[cache_key] = stored
        return res

    ground_groups = defaultdict(list)
    for i, rail in enumerate(rails):
        group = rail["gnd_net"] if simultaneous else i
        ground_groups[group].append(rail)
    grounds = {}
    ground_clamp_meta: dict[Any, dict[str, Any]] = {}
    for group, members in ground_groups.items():
        terms = [
            {
                "key": ld["key"],
                "ref": ld["ref"],
                "pad_ids": ld["gnd_pads"],
                "pad_layers": ld.get("gnd_layers"),
                "inject_current_a": ld["current_a"],
            }
            for rail in members
            for ld in rail["loads"]
        ]
        # Single-reference shared GND clamp: clamp ONLY the primary (first) rail's vrm_gnd
        # per unique gnd_net so distant VRM GND pins do NOT artificially short the return plane!
        primary_rail = members[0]
        primary_sources = list(dict.fromkeys(primary_rail["vrm_gnd"]))
        primary_source_layers = primary_rail.get("vrm_gnd_layers")
        extra_clamps: list[dict[str, Any]] = []
        if simultaneous and len(members) > 1:
            primary_set = set(primary_sources)
            for other in members[1:]:
                other_pads = list(dict.fromkeys(other["vrm_gnd"]))
                if set(other_pads) != primary_set:
                    extra_clamps.append({"rail": other["name"], "vrm_gnd": other_pads})
            if extra_clamps:
                warn_obj = {
                    "code": "MULTIPLE_GND_DIRICHLET_CLAMPS",
                    "severity": "warning",
                    "gnd_net": primary_rail["gnd_net"],
                    "clamped_primary_rail": primary_rail["name"],
                    "clamped_vrm_gnd": primary_sources,
                    "ignored_additional_vrm_gnd": extra_clamps,
                    "detail": (
                        f"Multiple rails share gnd_net '{primary_rail['gnd_net']}' with distinct vrm_gnd pads in "
                        f"simultaneous mode; clamping ONLY primary rail '{primary_rail['name']}' ({primary_sources}) "
                        f"to 0 V to avoid artificially shorting GND return paths."
                    ),
                }
                warnings.append(warn_obj)
                findings.append(warn_obj)
        ground_clamp_meta[group] = {
            "primary_rail": primary_rail["name"],
            "clamped_vrm_gnd": primary_sources,
        }
        grids = [rail["grid_mm"] for rail in members if rail["grid_mm"] is not None]
        grounds[group] = _solve_single_net_cached(
            members[0]["gnd_net"], primary_sources, 0.0, terms,
            rho_ohm_m=copper_resistivity_ohm_m(members[0]["ambient_temp_c"], rho_20, alpha_k),
            via_plating_mm=via_plating, explicit_grid_mm=min(grids, default=None),
            hotspot_patch_mm=hotspot_patch_mm,
            vrm_pad_layers=primary_source_layers,
        )

    solved_via_current_map: dict[tuple[str, str], float] = {}
    for res_g in grounds.values():
        for vc in res_g.get("via_currents", []):
            vk = (str(vc["via_id"]), str(vc["net"]))
            solved_via_current_map[vk] = max(solved_via_current_map.get(vk, 0.0), float(vc["current_a"]))

    for i, rail in enumerate(rails):
        temp_c = float(rail["ambient_temp_c"])
        rho_t = copper_resistivity_ohm_m(temp_c=temp_c, rho_20c=rho_20, alpha_per_k=alpha_k)
        v_nom = float(rail["v_nom"])
        max_via_i_limit = float(rail["max_via_current_a"])
        grid_mm = rail["grid_mm"]
        max_hotspot_lim = rail["max_hotspot_w_per_mm2"]

        vdd_terms = [
            {
                "key": ld["key"],
                "ref": ld["ref"],
                "pad_ids": ld["vdd_pads"],
                "pad_layers": ld.get("vdd_layers"),
                "inject_current_a": -ld["current_a"],
            }
            for ld in rail["loads"]
        ]
        res_vdd = _solve_single_net_cached(
            rail["vdd_net"],
            rail["vrm_pos"],
            v_nom,
            vdd_terms,
            rho_ohm_m=rho_t,
            via_plating_mm=via_plating,
            explicit_grid_mm=grid_mm,
            hotspot_patch_mm=hotspot_patch_mm,
            vrm_pad_layers=rail.get("vrm_pos_layers"),
        )
        for vc in res_vdd.get("via_currents", []):
            vk = (str(vc["via_id"]), str(vc["net"]))
            solved_via_current_map[vk] = max(solved_via_current_map.get(vk, 0.0), float(vc["current_a"]))
        res_gnd = grounds[rail["gnd_net"] if simultaneous else i]

        # Fail-closed conservation checks
        kcl_err = max(res_vdd["kcl_error_rel"], res_gnd["kcl_error_rel"])
        pwr_err = max(res_vdd["power_balance_error_rel"], res_gnd["power_balance_error_rel"])
        max_kcl_err = max(max_kcl_err, kcl_err)
        max_pwr_err = max(max_pwr_err, pwr_err)

        if (not math.isfinite(kcl_err)) or kcl_err >= 1e-4:
            codes.append(EXIT_VALIDATION_INCOMPLETE)
            findings.append(
                {
                    "code": "DC_IR_KCL_CONSERVATION_FAILED",
                    "severity": "error",
                    "rail": rail["name"],
                    "kcl_error_rel": kcl_err,
                    "limit": 1e-4,
                }
            )
        if (not math.isfinite(pwr_err)) or pwr_err >= 1e-3:
            codes.append(EXIT_VALIDATION_INCOMPLETE)
            findings.append(
                {
                    "code": "DC_IR_POWER_BALANCE_FAILED",
                    "severity": "error",
                    "rail": rail["name"],
                    "power_balance_error_rel": pwr_err,
                    "limit": 1e-3,
                }
            )

        # Per-load terminal-to-terminal drop & open-path check
        load_reports: list[dict[str, Any]] = []
        for ld in rail["loads"]:
            lref = ld["ref"]
            vdd_open = ld["key"] in res_vdd["disconnected_loads"]
            gnd_open = ld["key"] in res_gnd["disconnected_loads"]
            if vdd_open or gnd_open:
                which = "both" if vdd_open and gnd_open else ("vdd" if vdd_open else "gnd")
                for mesh_error in (False, True):
                    affected = [side for side, result in (("vdd", res_vdd), ("gnd", res_gnd))
                                if ld["key"] in result["disconnected_loads"]
                                and (ld["key"] in result["mesh_disconnected_loads"]) == mesh_error]
                    if not affected:
                        continue
                    codes.append(EXIT_VALIDATION_INCOMPLETE if mesh_error else EXIT_DESIGN_VIOLATION)
                    findings.append({
                        "code": "DC_IR_MESH_RESOLUTION_DISCONNECTED" if mesh_error else "DC_IR_OPEN_PATH",
                        "severity": "error",
                        "rail": rail["name"],
                        "load_ref": lref,
                        "open_side": "both" if len(affected) == 2 else affected[0],
                        "vdd_net": rail["vdd_net"],
                        "gnd_net": rail["gnd_net"],
                        "message": ("Physically connected copper is disconnected in the solver mesh"
                                    if mesh_error else "No physical copper path from source to load"),
                    })
                load_reports.append(
                    {
                        "ref": lref,
                        "vdd_pads": ld["vdd_pads"], "gnd_pads": ld["gnd_pads"],
                        "current_a": ld["current_a"],
                        "connected": False,
                        "open_side": which,
                        "vdd_drop_mv": None,
                        "gnd_rise_mv": None,
                        "total_drop_mv": None,
                        "max_drop_mv": ld["max_drop_mv"],
                        "pass": False,
                    }
                )
                continue

            v_load_vdd = res_vdd["load_voltages_v"][ld["key"]]
            v_load_gnd = res_gnd["load_voltages_v"][ld["key"]]
            vdd_drop_mv = (v_nom - v_load_vdd) * 1e3
            gnd_rise_mv = (v_load_gnd - 0.0) * 1e3
            total_drop_mv = ((v_nom - 0.0) - (v_load_vdd - v_load_gnd)) * 1e3
            ld_pass = total_drop_mv <= ld["max_drop_mv"] + 1e-9
            if not ld_pass:
                codes.append(EXIT_DESIGN_VIOLATION)
                findings.append(
                    {
                        "code": "DC_IR_DROP_EXCEEDED",
                        "severity": "error",
                        "rail": rail["name"],
                        "load_ref": lref,
                        "vdd_drop_mv": round(vdd_drop_mv, 4),
                        "gnd_rise_mv": round(gnd_rise_mv, 4),
                        "total_drop_mv": round(total_drop_mv, 4),
                        "max_drop_mv": ld["max_drop_mv"],
                        "current_a": ld["current_a"],
                        "message": (
                            f"Load '{lref}' total DC IR drop {total_drop_mv:.3f} mV "
                            f"(VDD {vdd_drop_mv:.3f} mV + GND {gnd_rise_mv:.3f} mV) exceeds limit {ld['max_drop_mv']:.3f} mV"
                        ),
                    }
                )
            load_reports.append(
                {
                    "ref": lref,
                    "vdd_pads": ld["vdd_pads"], "gnd_pads": ld["gnd_pads"],
                    "current_a": ld["current_a"],
                    "connected": True,
                    "vdd_drop_mv": round(vdd_drop_mv, 5),
                    "gnd_rise_mv": round(gnd_rise_mv, 5),
                    "total_drop_mv": round(total_drop_mv, 5),
                    "max_drop_mv": ld["max_drop_mv"],
                    "v_load_terminal_v": round(v_load_vdd - v_load_gnd, 6),
                    "pass": ld_pass,
                }
            )

        # Via & soldered PTH component-pin current check across both VDD & GND networks
        rail_max_pth_lim = rail.get("max_pth_pin_current_a")
        all_via_currents = sorted(
            [dict(vc) for vc in (res_vdd["via_currents"] + res_gnd["via_currents"])],
            key=lambda x: x["current_a"],
            reverse=True,
        )
        board_via_currents: list[dict[str, Any]] = []
        pth_pin_currents: list[dict[str, Any]] = []
        via_violations: list[dict[str, Any]] = []
        for vc in all_via_currents:
            if _is_component_pth_entry(vc):
                eff_pth_lim = _effective_pth_pin_limit_a(vc, rail_max_pth_lim)
                vc["is_component_pth"] = True
                vc["max_pth_pin_current_a"] = eff_pth_lim
                pth_pin_currents.append(vc)
                if vc["current_a"] > eff_pth_lim + 1e-9:
                    via_violations.append(vc)
            else:
                vc["is_component_pth"] = False
                board_via_currents.append(vc)
                if vc["current_a"] > max_via_i_limit + 1e-9:
                    via_violations.append(vc)

        for vv in via_violations:
            codes.append(EXIT_DESIGN_VIOLATION)
            if vv.get("is_component_pth"):
                eff_lim = float(vv["max_pth_pin_current_a"])
                findings.append(
                    {
                        "code": "DC_IR_VIA_OVERCURRENT",
                        "severity": "error",
                        "rail": rail["name"],
                        "via_id": vv["via_id"],
                        "is_component_pth": True,
                        "net": vv["net"],
                        "witness_mm": [vv["x_mm"], vv["y_mm"]],
                        "current_a": vv["current_a"],
                        "max_via_current_a": max_via_i_limit,
                        "max_pth_pin_current_a": eff_lim,
                        "barrel_r_mohm": vv["barrel_r_mohm"],
                        "message": (
                            f"Soldered PTH pin {vv['via_id']} on net '{vv['net']}' at ({vv['x_mm']:.3f}, {vv['y_mm']:.3f}) mm "
                            f"carries {vv['current_a']:.3f} A (PTH pin limit {eff_lim:.3f} A)"
                        ),
                    }
                )
            else:
                findings.append(
                    {
                        "code": "DC_IR_VIA_OVERCURRENT",
                        "severity": "error",
                        "rail": rail["name"],
                        "via_id": vv["via_id"],
                        "is_component_pth": False,
                        "net": vv["net"],
                        "witness_mm": [vv["x_mm"], vv["y_mm"]],
                        "current_a": vv["current_a"],
                        "max_via_current_a": max_via_i_limit,
                        "barrel_r_mohm": vv["barrel_r_mohm"],
                        "message": (
                            f"Via {vv['via_id']} on net '{vv['net']}' at ({vv['x_mm']:.3f}, {vv['y_mm']:.3f}) mm "
                            f"carries {vv['current_a']:.3f} A (limit {max_via_i_limit:.3f} A)"
                        ),
                    }
                )

        # Worst hotspot across VDD & GND
        if res_vdd["hotspot_power_density_w_per_mm2"] >= res_gnd["hotspot_power_density_w_per_mm2"]:
            hs_dens = res_vdd["hotspot_power_density_w_per_mm2"]
            hs_loc = res_vdd["hotspot_location_mm"]
            hs_lyr = res_vdd["hotspot_layer"]
            hs_net = rail["vdd_net"]
        else:
            hs_dens = res_gnd["hotspot_power_density_w_per_mm2"]
            hs_loc = res_gnd["hotspot_location_mm"]
            hs_lyr = res_gnd["hotspot_layer"]
            hs_net = rail["gnd_net"]

        if max_hotspot_lim is not None and hs_dens > float(max_hotspot_lim) + 1e-12:
            codes.append(EXIT_DESIGN_VIOLATION)
            findings.append(
                {
                    "code": "DC_IR_HOTSPOT_EXCEEDED",
                    "severity": "error",
                    "rail": rail["name"],
                    "net": hs_net,
                    "layer": hs_lyr,
                    "witness_mm": hs_loc,
                    "hotspot_power_density_w_per_mm2": round(hs_dens, 6),
                    "max_hotspot_w_per_mm2": float(max_hotspot_lim),
                    "patch_mm": hotspot_patch_mm,
                }
            )

        group = rail["gnd_net"] if simultaneous else i
        # Attribute the shared sheet/barrel loss by terminal power. The sum over
        # the simultaneous rails equals the common return network dissipation.
        gnd_loss = res_gnd["total_i2r_loss_w"]
        if len(ground_groups[group]) > 1:
            gnd_loss = math.fsum(ld["current_a"] * res_gnd["load_voltages_v"].get(ld["key"], 0.0)
                                 for ld in rail["loads"])

        rail_reports.append(
            {
                "name": rail["name"],
                "vdd_net": rail["vdd_net"],
                "gnd_net": rail["gnd_net"],
                "v_nom": v_nom,
                "ambient_temp_c": temp_c,
                "rho_ohm_m": rho_t,
                "loads": load_reports,
                "max_via_current_a": round(
                    board_via_currents[0]["current_a"]
                    if board_via_currents
                    else (all_via_currents[0]["current_a"] if all_via_currents else 0.0),
                    6,
                ),
                "via_current_limit_a": max_via_i_limit,
                "max_pth_pin_current_a": rail_max_pth_lim,
                "via_current_violations": via_violations,
                "top_vias": all_via_currents[:10],
                "pth_pin_currents": pth_pin_currents,
                "hotspot_power_density_w_per_mm2": round(hs_dens, 6),
                "hotspot_location_mm": hs_loc,
                "hotspot_layer": hs_lyr,
                "hotspot_net": hs_net,
                "hotspot_patch_mm": hotspot_patch_mm,
                "total_i2r_loss_w": round(res_vdd["total_i2r_loss_w"] + gnd_loss, 6),
                "vdd_loss_w": round(res_vdd["total_i2r_loss_w"], 6),
                "gnd_loss_w": round(gnd_loss, 6),
                "gnd_network_loss_w": round(res_gnd["total_i2r_loss_w"], 6),
                "gnd_solve_rails": [r["name"] for r in ground_groups[group]],
                "gnd_primary_rail": ground_clamp_meta[group]["primary_rail"],
                "gnd_clamped_vrm_gnd": ground_clamp_meta[group]["clamped_vrm_gnd"],
                "kcl_error_rel": float(f"{kcl_err:.3e}"),
                "power_balance_error_rel": float(f"{pwr_err:.3e}"),
                "vdd_active_nodes": res_vdd["active_nodes"],
                "gnd_active_nodes": res_gnd["active_nodes"],
            }
        )

    # ------------------------------------------------------------------
    # Multi-Net Series Commutation Paths (v7.0.0)
    # In `simultaneous` mode, partition paths by shared participating nets
    # and assemble ONE joint coupled matrix + combined RHS per net-sharing group!
    # ------------------------------------------------------------------
    commutation_reports: list[dict[str, Any]] = []
    solved_cp_results: dict[int, dict[str, Any]] = {}
    if comm_paths:
        if simultaneous and len(comm_paths) > 1:
            cp_parent = list(range(len(comm_paths)))

            def _cp_find(x: int) -> int:
                while cp_parent[x] != x:
                    cp_parent[x] = cp_parent[cp_parent[x]]
                    x = cp_parent[x]
                return x

            net_owner: dict[str, int] = {}
            for ci, cp in enumerate(comm_paths):
                for pn in cp["participating_nets"]:
                    if pn in net_owner:
                        ra, rb = _cp_find(net_owner[pn]), _cp_find(ci)
                        if ra != rb:
                            cp_parent[max(ra, rb)] = min(ra, rb)
                    else:
                        net_owner[pn] = ci
            cp_groups_map: dict[int, list[int]] = defaultdict(list)
            for ci in range(len(comm_paths)):
                cp_groups_map[_cp_find(ci)].append(ci)
            cp_index_groups = [cp_groups_map[k] for k in sorted(cp_groups_map.keys())]
        else:
            cp_index_groups = [[ci] for ci in range(len(comm_paths))]

        for idxs in cp_index_groups:
            grp_paths = [comm_paths[ci] for ci in idxs]
            grp_temp = float(grp_paths[0]["ambient_temp_c"])
            grp_rho = copper_resistivity_ohm_m(temp_c=grp_temp, rho_20c=rho_20, alpha_per_k=alpha_k)
            grp_results = _solve_commutation_group_dc(
                ir,
                grp_paths,
                rho_ohm_m=grp_rho,
                via_plating_mm=via_plating,
                hotspot_patch_mm=hotspot_patch_mm,
                mesh_cache=mesh_cache,
            )
            for ci, res_item in zip(idxs, grp_results):
                solved_cp_results[ci] = res_item
                for vc in res_item.get("via_currents", []):
                    vk = (str(vc["via_id"]), str(vc["net"]))
                    solved_via_current_map[vk] = max(solved_via_current_map.get(vk, 0.0), float(vc["current_a"]))

    for cp_idx, cp in enumerate(comm_paths):
        cp_name = cp["name"]
        cp_temp = float(cp["ambient_temp_c"])
        cp_rho = copper_resistivity_ohm_m(temp_c=cp_temp, rho_20c=rho_20, alpha_per_k=alpha_k)
        cp_max_via_a = float(cp["max_via_current_a"])
        cp_max_drop_mv = float(cp["max_copper_drop_mv"])
        cp_max_hs = cp.get("max_hotspot_w_per_mm2")

        if cp_max_via_a > 1.2 + 1e-9:
            spec_relaxations.append(
                {
                    "code": "RELAXED_MAX_VIA_CURRENT",
                    "commutation_path": cp_name,
                    "field": "max_via_current_a",
                    "value": cp_max_via_a,
                    "default_threshold": 1.2,
                    "detail": (
                        f"Commutation path '{cp_name}' relaxed max_via_current_a="
                        f"{cp_max_via_a:g} A (> 1.2 A standard threshold)."
                    ),
                }
            )
        if cp_max_drop_mv > 100.0 + 1e-9:
            spec_relaxations.append(
                {
                    "code": "RELAXED_MAX_DROP_MV",
                    "commutation_path": cp_name,
                    "field": "max_copper_drop_mv",
                    "value": cp_max_drop_mv,
                    "default_threshold": 100.0,
                    "detail": (
                        f"Commutation path '{cp_name}' relaxed max_copper_drop_mv="
                        f"{cp_max_drop_mv:g} mV (> 100.0 mV standard threshold)."
                    ),
                }
            )

        res_cp = solved_cp_results[cp_idx]

        if not res_cp["connected"]:
            mesh_err = bool(res_cp["mesh_disconnected"])
            codes.append(EXIT_VALIDATION_INCOMPLETE if mesh_err else EXIT_DESIGN_VIOLATION)
            findings.append(
                {
                    "code": "DC_IR_MESH_RESOLUTION_DISCONNECTED" if mesh_err else "DC_IR_OPEN_PATH",
                    "severity": "error",
                    "commutation_path": cp_name,
                    "participating_nets": cp["participating_nets"],
                    "message": (
                        "Physically connected commutation loop copper is disconnected in the solver mesh"
                        if mesh_err
                        else f"Commutation path '{cp_name}' has no continuous copper+bridge path from source_pad to return_pad"
                    ),
                }
            )
            commutation_reports.append(
                {
                    "name": cp_name,
                    "connected": False,
                    "current_a": cp["current_a"],
                    "participating_nets": cp["participating_nets"],
                    "total_loop_drop_mv": None,
                    "device_drop_mv": None,
                    "copper_only_drop_mv": None,
                    "max_copper_drop_mv": cp_max_drop_mv,
                    "copper_loss_w": 0.0,
                    "via_current_limit_a": cp_max_via_a,
                    "max_via_current_a": 0.0,
                    "via_current_violations": [],
                    "top_vias": [],
                    "disconnected_bridges": [],
                    "pass": False,
                }
            )
            continue

        disc_bridges = list(res_cp.get("disconnected_bridges") or [])
        mesh_disc_bridges = list(res_cp.get("mesh_disconnected_bridges") or [])
        bridges_ok = len(disc_bridges) == 0
        if not bridges_ok:
            phys_disc_bridges = [b for b in disc_bridges if b not in set(mesh_disc_bridges)]
            if phys_disc_bridges:
                codes.append(EXIT_DESIGN_VIOLATION)
                findings.append(
                    {
                        "code": "DC_IR_OPEN_PATH",
                        "severity": "error",
                        "commutation_path": cp_name,
                        "disconnected_bridges": phys_disc_bridges,
                        "participating_nets": cp["participating_nets"],
                        "message": (
                            f"Commutation path '{cp_name}' declared conducting bridge(s) {phys_disc_bridges} "
                            f"isolated/disconnected from the active source-to-return path"
                        ),
                    }
                )
            if mesh_disc_bridges:
                codes.append(EXIT_VALIDATION_INCOMPLETE)
                findings.append(
                    {
                        "code": "DC_IR_MESH_RESOLUTION_DISCONNECTED",
                        "severity": "error",
                        "commutation_path": cp_name,
                        "disconnected_bridges": mesh_disc_bridges,
                        "participating_nets": cp["participating_nets"],
                        "message": (
                            f"Commutation path '{cp_name}' physically connected bridge(s) {mesh_disc_bridges} "
                            f"are disconnected in the solver mesh"
                        ),
                    }
                )

        cp_kcl = res_cp["kcl_error_rel"]
        cp_pwr = res_cp["power_balance_error_rel"]
        max_kcl_err = max(max_kcl_err, cp_kcl)
        max_pwr_err = max(max_pwr_err, cp_pwr)

        kcl_ok = math.isfinite(cp_kcl) and cp_kcl < 1e-4
        pwr_ok = math.isfinite(cp_pwr) and cp_pwr < 1e-3
        if not kcl_ok:
            codes.append(EXIT_VALIDATION_INCOMPLETE)
            findings.append(
                {
                    "code": "DC_IR_KCL_CONSERVATION_FAILED",
                    "severity": "error",
                    "commutation_path": cp_name,
                    "kcl_error_rel": cp_kcl,
                    "limit": 1e-4,
                }
            )
        if not pwr_ok:
            codes.append(EXIT_VALIDATION_INCOMPLETE)
            findings.append(
                {
                    "code": "DC_IR_POWER_BALANCE_FAILED",
                    "severity": "error",
                    "commutation_path": cp_name,
                    "power_balance_error_rel": cp_pwr,
                    "limit": 1e-3,
                }
            )

        cu_drop_mv = float(res_cp["copper_only_drop_mv"])
        cu_pass = cu_drop_mv <= cp_max_drop_mv + 1e-9
        if not cu_pass:
            codes.append(EXIT_DESIGN_VIOLATION)
            findings.append(
                {
                    "code": "DC_IR_DROP_EXCEEDED",
                    "severity": "error",
                    "commutation_path": cp_name,
                    "copper_only_drop_mv": round(cu_drop_mv, 4),
                    "device_drop_mv": res_cp["device_drop_mv"],
                    "total_loop_drop_mv": res_cp["total_loop_drop_mv"],
                    "max_copper_drop_mv": cp_max_drop_mv,
                    "current_a": cp["current_a"],
                    "message": (
                        f"Commutation path '{cp_name}' copper-only drop {cu_drop_mv:.3f} mV "
                        f"(device {res_cp['device_drop_mv']:.3f} mV, total {res_cp['total_loop_drop_mv']:.3f} mV) "
                        f"exceeds max_copper_drop_mv {cp_max_drop_mv:.3f} mV"
                    ),
                }
            )

        cp_max_pth_lim = cp.get("max_pth_pin_current_a")
        cp_vias = [dict(vc) for vc in res_cp["via_currents"]]
        cp_board_vias: list[dict[str, Any]] = []
        cp_pth_pins: list[dict[str, Any]] = []
        cp_via_viols: list[dict[str, Any]] = []
        for vc in cp_vias:
            if _is_component_pth_entry(vc):
                eff_pth_lim = _effective_pth_pin_limit_a(vc, cp_max_pth_lim)
                vc["is_component_pth"] = True
                vc["max_pth_pin_current_a"] = eff_pth_lim
                cp_pth_pins.append(vc)
                if vc["current_a"] > eff_pth_lim + 1e-9:
                    cp_via_viols.append(vc)
            else:
                vc["is_component_pth"] = False
                cp_board_vias.append(vc)
                if vc["current_a"] > cp_max_via_a + 1e-9:
                    cp_via_viols.append(vc)

        for vv in cp_via_viols:
            codes.append(EXIT_DESIGN_VIOLATION)
            if vv.get("is_component_pth"):
                eff_lim = float(vv["max_pth_pin_current_a"])
                findings.append(
                    {
                        "code": "DC_IR_VIA_OVERCURRENT",
                        "severity": "error",
                        "commutation_path": cp_name,
                        "via_id": vv["via_id"],
                        "is_component_pth": True,
                        "net": vv["net"],
                        "witness_mm": [vv["x_mm"], vv["y_mm"]],
                        "current_a": vv["current_a"],
                        "max_via_current_a": cp_max_via_a,
                        "max_pth_pin_current_a": eff_lim,
                        "barrel_r_mohm": vv["barrel_r_mohm"],
                        "message": (
                            f"Soldered PTH pin {vv['via_id']} on intermediate/path net '{vv['net']}' at "
                            f"({vv['x_mm']:.3f}, {vv['y_mm']:.3f}) mm carries {vv['current_a']:.3f} A in "
                            f"commutation path '{cp_name}' (PTH pin limit {eff_lim:.3f} A)"
                        ),
                    }
                )
            else:
                findings.append(
                    {
                        "code": "DC_IR_VIA_OVERCURRENT",
                        "severity": "error",
                        "commutation_path": cp_name,
                        "via_id": vv["via_id"],
                        "is_component_pth": False,
                        "net": vv["net"],
                        "witness_mm": [vv["x_mm"], vv["y_mm"]],
                        "current_a": vv["current_a"],
                        "max_via_current_a": cp_max_via_a,
                        "barrel_r_mohm": vv["barrel_r_mohm"],
                        "message": (
                            f"Via {vv['via_id']} on intermediate/path net '{vv['net']}' at ({vv['x_mm']:.3f}, {vv['y_mm']:.3f}) mm "
                            f"carries {vv['current_a']:.3f} A in commutation path '{cp_name}' (limit {cp_max_via_a:.3f} A)"
                        ),
                    }
                )

        cp_hs_dens = float(res_cp["hotspot_power_density_w_per_mm2"])
        hs_ok = (cp_max_hs is None) or (cp_hs_dens <= float(cp_max_hs) + 1e-12)
        if not hs_ok:
            codes.append(EXIT_DESIGN_VIOLATION)
            findings.append(
                {
                    "code": "DC_IR_HOTSPOT_EXCEEDED",
                    "severity": "error",
                    "commutation_path": cp_name,
                    "net": res_cp["hotspot_net"],
                    "layer": res_cp["hotspot_layer"],
                    "witness_mm": res_cp["hotspot_location_mm"],
                    "hotspot_power_density_w_per_mm2": round(cp_hs_dens, 6),
                    "max_hotspot_w_per_mm2": float(cp_max_hs),
                    "patch_mm": hotspot_patch_mm,
                }
            )

        commutation_reports.append(
            {
                "name": cp_name,
                "connected": True,
                "current_a": cp["current_a"],
                "ambient_temp_c": cp_temp,
                "rho_ohm_m": cp_rho,
                "source_pads": cp["source_pads"],
                "return_pads": cp["return_pads"],
                "participating_nets": res_cp["participating_nets"],
                "simultaneous_group_paths": res_cp.get("simultaneous_group_paths", [cp_name]),
                "disconnected_bridges": disc_bridges,
                "total_loop_drop_mv": res_cp["total_loop_drop_mv"],
                "device_drop_mv": res_cp["device_drop_mv"],
                "copper_only_drop_mv": res_cp["copper_only_drop_mv"],
                "max_copper_drop_mv": cp_max_drop_mv,
                "copper_loss_w": res_cp["copper_loss_w"],
                "sheet_loss_w": res_cp["sheet_loss_w"],
                "barrel_loss_w": res_cp["barrel_loss_w"],
                "device_loss_w": res_cp["device_loss_w"],
                "total_loss_w": res_cp["total_loss_w"],
                "net_losses_w": res_cp["net_losses_w"],
                "bridge_currents": res_cp["bridge_currents"],
                "max_via_current_a": round(
                    cp_board_vias[0]["current_a"] if cp_board_vias else float(res_cp["max_via_current_a"]),
                    6,
                ),
                "via_current_limit_a": cp_max_via_a,
                "max_pth_pin_current_a": cp_max_pth_lim,
                "via_current_violations": cp_via_viols,
                "top_vias": cp_vias[:10],
                "pth_pin_currents": cp_pth_pins,
                "hotspot_power_density_w_per_mm2": cp_hs_dens,
                "hotspot_location_mm": res_cp["hotspot_location_mm"],
                "hotspot_layer": res_cp["hotspot_layer"],
                "hotspot_net": res_cp["hotspot_net"],
                "kcl_error_rel": float(f"{cp_kcl:.3e}"),
                "power_balance_error_rel": float(f"{cp_pwr:.3e}"),
                "active_nodes": res_cp["active_nodes"],
                "pass": bool(cu_pass and not cp_via_viols and kcl_ok and pwr_ok and hs_ok and bridges_ok),
            }
        )

    # ------------------------------------------------------------------
    # Zero-Config Static Power-Graph Audit (v7.0.0)
    # ------------------------------------------------------------------
    audited_nets: set[str] = set()
    known_net_current_a: dict[str, float] = {}
    known_net_via_limit_a: dict[str, float] = {}

    for rail in rails:
        rail_tot_i = math.fsum(ld["current_a"] for ld in rail["loads"])
        r_lim = float(rail["max_via_current_a"])
        for rn in (rail["vdd_net"], rail["gnd_net"]):
            if not rn:
                continue
            audited_nets.add(rn)
            if rn == rail["gnd_net"] and simultaneous:
                known_net_current_a[rn] = known_net_current_a.get(rn, 0.0) + rail_tot_i
            else:
                known_net_current_a[rn] = max(known_net_current_a.get(rn, 0.0), rail_tot_i)
            known_net_via_limit_a[rn] = (
                min(known_net_via_limit_a[rn], r_lim) if rn in known_net_via_limit_a else r_lim
            )

    for cp in comm_paths:
        cp_i = float(cp["current_a"])
        cp_lim = float(cp["max_via_current_a"])
        for pn in cp["participating_nets"]:
            audited_nets.add(pn)
            if simultaneous:
                known_net_current_a[pn] = known_net_current_a.get(pn, 0.0) + cp_i
            else:
                known_net_current_a[pn] = max(known_net_current_a.get(pn, 0.0), cp_i)
            known_net_via_limit_a[pn] = (
                min(known_net_via_limit_a[pn], cp_lim) if pn in known_net_via_limit_a else cp_lim
            )

    power_topo = _discover_power_topology(
        ir,
        default_max_via_current_a=default_via_limit,
        extra_nets=audited_nets,
    )

    unaudited_power_nets: list[dict[str, Any]] = []
    for pnet in power_topo["power_path_nets"]:
        nname = pnet["net"]
        if nname not in audited_nets and nname not in exempt_nets:
            unaudited_power_nets.append(pnet)
            if strict_cov:
                codes.append(EXIT_VALIDATION_INCOMPLETE)
                findings.append(
                    {
                        "code": "UNAUDITED_POWER_PATH_NET",
                        "severity": "error",
                        "net": nname,
                        "power_refs": pnet["power_refs"],
                        "max_track_width_mm": pnet["max_track_width_mm"],
                        "via_count": pnet["via_count"],
                        "detail": (
                            f"Power-path net '{nname}' connecting {pnet['power_refs']} is absent from both "
                            f"rails[] and commutation_paths[] (--strict-power-coverage)."
                        ),
                    }
                )
            else:
                warn_u = {
                    "code": "UNAUDITED_POWER_PATH_NET",
                    "severity": "warning",
                    "net": nname,
                    "power_refs": pnet["power_refs"],
                    "max_track_width_mm": pnet["max_track_width_mm"],
                    "via_count": pnet["via_count"],
                    "detail": (
                        f"Power-path net '{nname}' connecting {pnet['power_refs']} is absent from both "
                        f"rails[] and commutation_paths[]. Add it to commutation_paths[]/rails[] or exempt_nets[]."
                    ),
                }
                warnings.append(warn_u)
                findings.append(warn_u)

    static_bottlenecks_reported: list[dict[str, Any]] = []
    for bn in power_topo["single_via_bottlenecks"]:
        nname = bn["net"]
        if nname in exempt_nets:
            continue
        vkey = (str(bn["via_id"]), nname)
        if nname in audited_nets:
            # Use the exact solved current through this specific cut via when available
            # so unloaded 0.000 A sense stubs on a 6 A rail are NOT falsely flagged as 6 A!
            if vkey in solved_via_current_map:
                req_a: float | None = solved_via_current_map[vkey]
            else:
                req_a = known_net_current_a.get(nname)
        else:
            req_a = None
        lim_a = known_net_via_limit_a.get(nname, default_via_limit)
        # Single small-drill via capacity equals lim_a on that net
        max_flow_a = round(lim_a, 4)
        target_a = req_a if req_a is not None else max(2.0, 2.0 * lim_a)
        repair_obj = {"cmd": f"pcbx route via-bank --net {nname} --target-a {target_a:g}"}
        bn_rec = {
            "net": nname,
            "via_id": bn["via_id"],
            "x_mm": bn["x_mm"],
            "y_mm": bn["y_mm"],
            "witness_mm": [bn["x_mm"], bn["y_mm"]],
            "drill_mm": bn["drill_mm"],
            "layers": bn["layers"],
            "max_flow_a": max_flow_a,
            "required_a": round(req_a, 4) if req_a is not None else None,
            "separated_refs": bn["separated_refs"],
            "repair": repair_obj,
        }
        if req_a is not None and req_a > lim_a + 1e-9:
            static_bottlenecks_reported.append(bn_rec)
            codes.append(EXIT_DESIGN_VIOLATION)
            findings.append(
                {
                    "code": "SINGLE_VIA_SERIES_BOTTLENECK",
                    "severity": "error",
                    **bn_rec,
                    "message": (
                        f"Single small-drill via {bn['via_id']} (drill {bn['drill_mm']:.2f} mm) at "
                        f"({bn['x_mm']:.3f}, {bn['y_mm']:.3f}) mm is a 1-via min-cut bottleneck on net '{nname}' "
                        f"separating {bn['separated_refs']} (max_flow={max_flow_a:.2f} A < required={req_a:.2f} A)."
                    ),
                }
            )
        elif req_a is None:
            static_bottlenecks_reported.append(bn_rec)
            if strict_cov:
                codes.append(EXIT_DESIGN_VIOLATION)
                findings.append(
                    {
                        "code": "SINGLE_VIA_SERIES_BOTTLENECK",
                        "severity": "error",
                        **bn_rec,
                        "message": (
                            f"Single small-drill via {bn['via_id']} (drill {bn['drill_mm']:.2f} mm) at "
                            f"({bn['x_mm']:.3f}, {bn['y_mm']:.3f}) mm is a 1-via cut-edge separating power terminals "
                            f"{bn['separated_refs']} on unaudited power net '{nname}' (--strict-power-coverage)."
                        ),
                    }
                )
            else:
                warn_sv = {
                    "code": "SERIES_PATH_SINGLE_VIA",
                    "severity": "warning",
                    **bn_rec,
                    "message": (
                        f"Single small-drill via {bn['via_id']} (drill {bn['drill_mm']:.2f} mm) at "
                        f"({bn['x_mm']:.3f}, {bn['y_mm']:.3f}) mm is a 1-via bridge separating power terminals "
                        f"{bn['separated_refs']} on unaudited power net '{nname}'."
                    ),
                }
                warnings.append(warn_sv)
                findings.append(warn_sv)

    # Aggregate top 5 highest-current vias across all rails and commutation paths
    via_peak_map: dict[tuple[str, str], dict[str, Any]] = {}
    for rr in rail_reports:
        lim_a = float(rr["via_current_limit_a"])
        for vc in rr.get("top_vias", []):
            vkey = (str(vc["via_id"]), str(vc["net"]))
            cand_entry = {
                "via_id": vc["via_id"],
                "net": vc["net"],
                "x_mm": vc["x_mm"],
                "y_mm": vc["y_mm"],
                "current_a": vc["current_a"],
                "limit_a": lim_a,
            }
            prev = via_peak_map.get(vkey)
            if prev is None or cand_entry["current_a"] > prev["current_a"]:
                via_peak_map[vkey] = cand_entry
    for cr in commutation_reports:
        lim_a = float(cr["via_current_limit_a"])
        for vc in cr.get("top_vias", []):
            vkey = (str(vc["via_id"]), str(vc["net"]))
            cand_entry = {
                "via_id": vc["via_id"],
                "net": vc["net"],
                "x_mm": vc["x_mm"],
                "y_mm": vc["y_mm"],
                "current_a": vc["current_a"],
                "limit_a": lim_a,
            }
            prev = via_peak_map.get(vkey)
            if prev is None or cand_entry["current_a"] > prev["current_a"]:
                via_peak_map[vkey] = cand_entry
    top_via_currents = sorted(via_peak_map.values(), key=lambda x: x["current_a"], reverse=True)[:5]

    pth_peak_map: dict[tuple[str, str], dict[str, Any]] = {}
    for rr in rail_reports:
        for pc in rr.get("pth_pin_currents", []):
            pkey = (str(pc["via_id"]), str(pc["net"]))
            prev = pth_peak_map.get(pkey)
            if prev is None or float(pc["current_a"]) > float(prev["current_a"]):
                pth_peak_map[pkey] = dict(pc)
    for cr in commutation_reports:
        for pc in cr.get("pth_pin_currents", []):
            pkey = (str(pc["via_id"]), str(pc["net"]))
            prev = pth_peak_map.get(pkey)
            if prev is None or float(pc["current_a"]) > float(prev["current_a"]):
                pth_peak_map[pkey] = dict(pc)
    all_pth_pin_currents = sorted(pth_peak_map.values(), key=lambda x: x["current_a"], reverse=True)

    exit_code = combine_exit_codes(codes)
    return {
        "schema_version": DC_IR_GATE_VERSION,
        "status": EXIT_STATUS_NAMES[exit_code],
        "exit_code": exit_code,
        "pcb_sha256": ir.source_sha256,
        "blocking_scope": {
            "rails": [r["name"] for r in rails],
            "commutation_paths": [cp["name"] for cp in comm_paths],
            "audited_nets": sorted(audited_nets),
            "strict_power_coverage": strict_cov,
        },
        "input_hashes": {"pcb_sha256": ir.source_sha256},
        "solver_version": {
            "dc_ir_gate": DC_IR_GATE_VERSION,
            "em_geometry_ir": SCHEMA_VERSION,
            "scipy": scipy.__version__,
            "numpy": np.__version__,
            "shapely": shapely.__version__,
        },
        "expected_scope": {
            "rails": [r["name"] for r in rails],
            "commutation_paths": [cp["name"] for cp in comm_paths],
        },
        "executed_scope": {
            "rails": [r["name"] for r in rail_reports],
            "commutation_paths": [c["name"] for c in commutation_reports],
            "total_loads": sum(len(r["loads"]) for r in rail_reports),
        },
        "summary": {
            "finding_count": len(findings),
            "rail_count": len(rail_reports),
            "commutation_path_count": len(commutation_reports),
            "unaudited_power_net_count": len(unaudited_power_nets),
            "single_via_bottleneck_count": len(static_bottlenecks_reported),
            "top_via_currents": top_via_currents,
            "spec_relaxations_count": len(spec_relaxations),
        },
        "validity_band_hz": [0.0, 0.0],
        "convergence": {
            "max_kcl_error_rel": float(f"{max_kcl_err:.3e}"),
            "max_power_balance_error_rel": float(f"{max_pwr_err:.3e}"),
            "kcl_limit": 1e-4,
            "power_balance_limit": 1e-3,
            "hotspot_patch_mm": hotspot_patch_mm,
        },
        "rails": rail_reports,
        "commutation_paths": commutation_reports,
        "pth_pin_currents": all_pth_pin_currents,
        "power_graph_audit": {
            "power_path_nets": power_topo["power_path_nets"],
            "unaudited_power_nets": [p["net"] for p in unaudited_power_nets],
            "single_via_bottlenecks": static_bottlenecks_reported,
            "strict_power_coverage": strict_cov,
        },
        "operating_mode": spec.get("operating_mode", "simultaneous"),
        "spec_relaxations": spec_relaxations,
        "warnings": warnings,
        "findings": findings,
        "artifacts": {},
        "wall_s": round(time.perf_counter() - t0, 4),
        "peak_rss_bytes": peak_rss_bytes(),
    }


# ---------------------------------------------------------------------------
# Analytical & Failure-Mode Self-Test Suite
# ---------------------------------------------------------------------------


def _run_self_test() -> dict[str, Any]:
    t0 = time.perf_counter()
    checks: list[dict[str, Any]] = []
    all_ok = True

    with tempfile.TemporaryDirectory(prefix="dc_ir_selftest_") as td:
        tmp = Path(td)

        # ------------------------------------------------------------------
        # Test 1: Analytical Rectangular 4-Terminal Sheet Resistance
        # 20 mm x 4 mm, 1 oz (35 um) Cu at 20 C carrying 1 A
        # Theory: R = 1.724e-8 * (20 / 4) / 35e-6 = 2.462857 mOhm -> dV = 2.4629 mV
        # ------------------------------------------------------------------
        pcb1 = tmp / "rect_bar.kicad_pcb"
        pcb1.write_text(
            """(kicad_pcb
  (version 20241229)
  (generator "selftest")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup
    (stackup
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "core") (thickness 1.53))
      (layer "B.Cu" (type "copper") (thickness 0.035))
    )
  )
  (net 0 "")
  (net 1 "VDD")
  (net 2 "GND")
  (gr_rect (start -2 -2) (end 22 10) (layer "Edge.Cuts"))
  (zone (net 1) (net_name "VDD") (layer "F.Cu")
    (filled_polygon (layer "F.Cu")
      (pts (xy 0 0) (xy 20 0) (xy 20 4) (xy 0 4))
    )
  )
  (zone (net 2) (net_name "GND") (layer "B.Cu")
    (filled_polygon (layer "B.Cu")
      (pts (xy 0 0) (xy 20 0) (xy 20 4) (xy 0 4))
    )
  )
  (footprint "VRM" (layer "F.Cu") (at 0 2)
    (property "Reference" "J1")
    (pad "1" smd rect (at -0.05 0) (size 0.1 4.0) (layers "F.Cu") (net 1 "VDD"))
    (pad "2" smd rect (at -0.05 0) (size 0.1 4.0) (layers "B.Cu") (net 2 "GND"))
  )
  (footprint "LOAD" (layer "F.Cu") (at 20 2)
    (property "Reference" "U1")
    (pad "1" smd rect (at 0.05 0) (size 0.1 4.0) (layers "F.Cu") (net 1 "VDD"))
    (pad "2" smd rect (at 0.05 0) (size 0.1 4.0) (layers "B.Cu") (net 2 "GND"))
  )
)
""",
            encoding="utf-8",
        )
        spec1 = {
            "vrm_pos": "J1.1",
            "vrm_gnd": "J1.2",
            "v_nom": 3.3,
            "ambient_temp_c": 20.0,
            "grid_mm": 0.2,
            "loads": [{"ref": "U1", "vdd_pad": "U1.1", "gnd_pad": "U1.2", "current_a": 1.0, "max_drop_mv": 10.0}],
        }
        r1 = run_dc_ir_audit(extract_board_ir(pcb1), spec1)
        theo_sheet_mv = (DEFAULT_RHO_20C_OHM_M * (20.0 / 4.0) / 35e-6) * 1e3  # 2.462857 mV
        ld1 = r1["rails"][0]["loads"][0]
        err1_pct = abs(ld1["vdd_drop_mv"] - theo_sheet_mv) / theo_sheet_mv * 100.0
        err1_gnd_pct = abs(ld1["gnd_rise_mv"] - theo_sheet_mv) / theo_sheet_mv * 100.0
        ok1 = (
            r1["exit_code"] == EXIT_PASS
            and err1_pct < 2.0
            and err1_gnd_pct < 2.0
            and r1["convergence"]["max_kcl_error_rel"] < 1e-4
            and r1["convergence"]["max_power_balance_error_rel"] < 1e-3
        )
        checks.append(
            {
                "name": "analytical_rect_4term_sheet_resistance",
                "pass": ok1,
                "solved_vdd_drop_mv": ld1["vdd_drop_mv"],
                "solved_gnd_rise_mv": ld1["gnd_rise_mv"],
                "theoretical_mv": round(theo_sheet_mv, 5),
                "rel_error_pct": round(err1_pct, 4),
                "kcl_error_rel": r1["convergence"]["max_kcl_error_rel"],
                "power_balance_error_rel": r1["convergence"]["max_power_balance_error_rel"],
            }
        )
        all_ok = all_ok and ok1

        # ------------------------------------------------------------------
        # Test 2: Analytical Hollow Plated Via Barrel Resistance
        # 2-layer copper link through 0.30 mm drill, 25 um plating, 1.6 mm length
        # carrying 1 A -> matches R_via + R_sheet within < 3%
        # ------------------------------------------------------------------
        pcb2 = tmp / "via_link.kicad_pcb"
        pcb2.write_text(
            """(kicad_pcb
  (version 20241229)
  (generator "selftest")
  (general (thickness 1.635))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup
    (stackup
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "core") (thickness 1.565))
      (layer "B.Cu" (type "copper") (thickness 0.035))
    )
  )
  (net 0 "")
  (net 1 "VDD")
  (net 2 "GND")
  (gr_rect (start -2 -2) (end 14 10) (layer "Edge.Cuts"))
  (zone (net 1) (net_name "VDD") (layer "F.Cu")
    (filled_polygon (layer "F.Cu")
      (pts (xy 0 0) (xy 5.3 0) (xy 5.3 0.6) (xy 0 0.6))
    )
  )
  (zone (net 1) (net_name "VDD") (layer "B.Cu")
    (filled_polygon (layer "B.Cu")
      (pts (xy 4.7 0) (xy 10.0 0) (xy 10.0 0.6) (xy 4.7 0.6))
    )
  )
  (via (at 5.0 0.3) (size 0.6) (drill 0.30) (layers "F.Cu" "B.Cu") (net 1))
  (zone (net 2) (net_name "GND") (layer "B.Cu")
    (filled_polygon (layer "B.Cu")
      (pts (xy 0 3) (xy 10 3) (xy 10 7) (xy 0 7))
    )
  )
  (footprint "VRM" (layer "F.Cu") (at 0 0.3)
    (property "Reference" "J1")
    (pad "1" smd rect (at -0.05 0) (size 0.1 0.6) (layers "F.Cu") (net 1 "VDD"))
    (pad "2" smd rect (at 0 4.7) (size 0.2 4.0) (layers "B.Cu") (net 2 "GND"))
  )
  (footprint "LOAD" (layer "B.Cu") (at 10 0.3)
    (property "Reference" "U1")
    (pad "1" smd rect (at 0.05 0) (size 0.1 0.6) (layers "B.Cu") (net 1 "VDD"))
    (pad "2" smd rect (at 0 4.7) (size 0.2 4.0) (layers "B.Cu") (net 2 "GND"))
  )
)
""",
            encoding="utf-8",
        )
        spec2 = {
            "vrm_pos": "J1.1",
            "vrm_gnd": "J1.2",
            "v_nom": 3.3,
            "ambient_temp_c": 20.0,
            "via_plating_mm": 0.025,
            "max_via_current_a": 2.0,
            "grid_mm": 0.1,
            "loads": [{"ref": "U1", "vdd_pad": "U1.1", "gnd_pad": "U1.2", "current_a": 1.0, "max_drop_mv": 20.0}],
        }
        r2 = run_dc_ir_audit(extract_board_ir(pcb2), spec2)
        theo_via_mohm = hollow_via_barrel_resistance_ohm(0.30, 1.60, 0.025, DEFAULT_RHO_20C_OHM_M) * 1e3  # 1.27713 mOhm
        # Each side runs from pad edge (0.0 -> 4.7 on F.Cu, 5.3 -> 10.0 on B.Cu) = 4.7 mm x 0.6 mm (equipotential via disk r=0.3)
        r_sq_mohm = (DEFAULT_RHO_20C_OHM_M / 35e-6) * 1e3
        theo_sheet_2 = 2.0 * r_sq_mohm * (4.7 / 0.6)
        theo_total_vdd_mv = theo_via_mohm + theo_sheet_2
        ld2 = r2["rails"][0]["loads"][0]
        via2 = r2["rails"][0]["top_vias"][0]
        err2_total_pct = abs(ld2["vdd_drop_mv"] - theo_total_vdd_mv) / theo_total_vdd_mv * 100.0
        err2_barrel_pct = abs(via2["barrel_dv_mv"] - theo_via_mohm) / theo_via_mohm * 100.0
        ok2 = (
            r2["exit_code"] == EXIT_PASS
            and err2_total_pct < 3.0
            and err2_barrel_pct < 0.1
            and abs(via2["current_a"] - 1.0) < 1e-4
        )
        checks.append(
            {
                "name": "analytical_hollow_via_barrel_resistance",
                "pass": ok2,
                "solved_vdd_drop_mv": ld2["vdd_drop_mv"],
                "theoretical_r_via_plus_sheet_mv": round(theo_total_vdd_mv, 5),
                "total_rel_error_pct": round(err2_total_pct, 4),
                "solved_barrel_dv_mv": via2["barrel_dv_mv"],
                "theoretical_barrel_mv": round(theo_via_mohm, 5),
                "barrel_rel_error_pct": round(err2_barrel_pct, 6),
                "via_current_a": via2["current_a"],
            }
        )
        all_ok = all_ok and ok2

        # ------------------------------------------------------------------
        # Drive current between opposite sheets through a rotated slotted pad.
        slot_board = tmp / "slotted_barrel.kicad_pcb"
        slot_board.write_text(pcb2.read_text().replace(
            '(via (at 5.0 0.3) (size 0.6) (drill 0.30) (layers "F.Cu" "B.Cu") (net 1))',
            '(footprint "slot" (layer "F.Cu") (at 5 0.3) (property "Reference" "P1")'
            ' (pad "1" thru_hole oval (at 0 0 90) (size 0.6 1.2) (drill oval 0.3 0.9)'
            ' (layers "*.Cu") (net 1 "VDD")))',
        ))
        slot_ir = extract_board_ir(slot_board)
        slot_result = run_dc_ir_audit(slot_ir, spec2)
        barrel = slot_result["rails"][0]["top_vias"][0]
        area = math.pi * 0.025 * (0.30 - 0.025) + 2 * 0.025 * (0.90 - 0.30)
        expected = DEFAULT_RHO_20C_OHM_M * 1.60 * 1e6 / area
        ok = (slot_result["exit_code"] == EXIT_PASS and barrel["kind"] == "pth_pad"
              and abs(barrel["current_a"] - 1.0) < 1e-4
              and abs(barrel["barrel_r_mohm"] - expected) < 1e-5)
        checks.append({"name": "plated_slot_barrel", "pass": ok, "barrel_r_mohm": barrel["barrel_r_mohm"]})
        all_ok = all_ok and ok

        # Test 3: Thin-Neck Violation (0.2 mm neck) + Narrow GND Return Drop
        # ------------------------------------------------------------------
        pcb3 = tmp / "thin_neck.kicad_pcb"
        pcb3.write_text(
            """(kicad_pcb
  (version 20241229)
  (generator "selftest")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup
    (stackup
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "core") (thickness 1.53))
      (layer "B.Cu" (type "copper") (thickness 0.035))
    )
  )
  (net 0 "")
  (net 1 "VDD")
  (net 2 "GND")
  (gr_rect (start 0 0) (end 30 10) (layer "Edge.Cuts"))
  (segment (start 2 2) (end 22 2) (width 0.2) (layer "F.Cu") (net 1))
  (segment (start 2 6) (end 22 6) (width 0.3) (layer "B.Cu") (net 2))
  (footprint "VRM" (layer "F.Cu") (at 2 2)
    (property "Reference" "J1")
    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "VDD"))
    (pad "2" smd rect (at 0 4) (size 1.0 1.0) (layers "B.Cu") (net 2 "GND"))
  )
  (footprint "LOAD" (layer "F.Cu") (at 22 2)
    (property "Reference" "U1")
    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "VDD"))
    (pad "2" smd rect (at 0 4) (size 1.0 1.0) (layers "B.Cu") (net 2 "GND"))
  )
)
""",
            encoding="utf-8",
        )
        spec3 = {
            "vrm_pos": "J1.1",
            "vrm_gnd": "J1.2",
            "v_nom": 3.3,
            "ambient_temp_c": 25.0,
            "loads": [{"ref": "U1", "vdd_pad": "U1.1", "gnd_pad": "U1.2", "current_a": 1.0, "max_drop_mv": 50.0}],
        }
        r3 = run_dc_ir_audit(extract_board_ir(pcb3), spec3)
        ld3 = r3["rails"][0]["loads"][0]
        ok3 = (
            r3["exit_code"] == EXIT_DESIGN_VIOLATION
            and any(f["code"] == "DC_IR_DROP_EXCEEDED" for f in r3["findings"])
            and ld3["vdd_drop_mv"] > 35.0
            and ld3["gnd_rise_mv"] > 20.0
            and ld3["total_drop_mv"] > 50.0
            and r3["rails"][0]["hotspot_power_density_w_per_mm2"] > 0.0
        )
        checks.append(
            {
                "name": "thin_neck_and_gnd_rise_violation",
                "pass": ok3,
                "exit_code": r3["exit_code"],
                "vdd_drop_mv": ld3["vdd_drop_mv"],
                "gnd_rise_mv": ld3["gnd_rise_mv"],
                "total_drop_mv": ld3["total_drop_mv"],
                "hotspot_w_per_mm2": r3["rails"][0]["hotspot_power_density_w_per_mm2"],
            }
        )
        all_ok = all_ok and ok3

        # ------------------------------------------------------------------
        # Test 4: Via Current Overload (2.5 A through 1 via, limit 1.0 A) -> exit 3
        # ------------------------------------------------------------------
        spec4 = {
            "vrm_pos": "J1.1",
            "vrm_gnd": "J1.2",
            "v_nom": 3.3,
            "max_via_current_a": 1.0,
            "grid_mm": 0.1,
            "loads": [{"ref": "U1", "vdd_pad": "U1.1", "gnd_pad": "U1.2", "current_a": 2.5, "max_drop_mv": 100.0}],
        }
        r4 = run_dc_ir_audit(extract_board_ir(pcb2), spec4)
        ok4 = (
            r4["exit_code"] == EXIT_DESIGN_VIOLATION
            and any(f["code"] == "DC_IR_VIA_OVERCURRENT" for f in r4["findings"])
            and abs(r4["rails"][0]["max_via_current_a"] - 2.5) < 1e-3
        )
        checks.append(
            {
                "name": "via_current_overload_detected",
                "pass": ok4,
                "exit_code": r4["exit_code"],
                "max_via_current_a": r4["rails"][0]["max_via_current_a"],
                "limit_a": 1.0,
            }
        )
        all_ok = all_ok and ok4

        # ------------------------------------------------------------------
        # Test 5: Open / Split Power Rail -> exit 3 (DC_IR_OPEN_PATH)
        # ------------------------------------------------------------------
        pcb5 = tmp / "open_rail.kicad_pcb"
        pcb5.write_text(
            """(kicad_pcb
  (version 20241229)
  (generator "selftest")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (setup
    (stackup
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "core") (thickness 1.53))
      (layer "B.Cu" (type "copper") (thickness 0.035))
    )
  )
  (net 0 "")
  (net 1 "VDD")
  (net 2 "GND")
  (gr_rect (start 0 0) (end 20 10) (layer "Edge.Cuts"))
  (zone (net 1) (net_name "VDD") (layer "F.Cu")
    (filled_polygon (layer "F.Cu")
      (pts (xy 0 0) (xy 9 0) (xy 9 4) (xy 0 4))
    )
    (filled_polygon (layer "F.Cu")
      (pts (xy 11 0) (xy 20 0) (xy 20 4) (xy 11 4))
    )
  )
  (zone (net 2) (net_name "GND") (layer "B.Cu")
    (filled_polygon (layer "B.Cu")
      (pts (xy 0 0) (xy 20 0) (xy 20 4) (xy 0 4))
    )
  )
  (footprint "VRM" (layer "F.Cu") (at 1 2)
    (property "Reference" "J1")
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VDD"))
    (pad "2" smd rect (at 0 0) (size 1 1) (layers "B.Cu") (net 2 "GND"))
  )
  (footprint "LOAD" (layer "F.Cu") (at 19 2)
    (property "Reference" "U1")
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VDD"))
    (pad "2" smd rect (at 0 0) (size 1 1) (layers "B.Cu") (net 2 "GND"))
  )
)
""",
            encoding="utf-8",
        )
        r5 = run_dc_ir_audit(extract_board_ir(pcb5), spec1)
        ok5 = r5["exit_code"] == EXIT_DESIGN_VIOLATION and any(f["code"] == "DC_IR_OPEN_PATH" for f in r5["findings"])
        checks.append(
            {
                "name": "open_split_power_rail_detected",
                "pass": ok5,
                "exit_code": r5["exit_code"],
                "finding_codes": [f["code"] for f in r5["findings"]],
            }
        )
        all_ok = all_ok and ok5

        # A sub-resolution neck joins both islands in the polygon graph.
        narrow = tmp / "narrow_neck.kicad_pcb"
        narrow.write_text(pcb5.read_text().replace(
            '(filled_polygon (layer "F.Cu")',
            '(filled_polygon (layer "F.Cu") (pts (xy 8 2) (xy 12 2)'
            ' (xy 12 2.0000005) (xy 8 2.0000005))) (filled_polygon (layer "F.Cu")', 1))
        unresolved = run_dc_ir_audit(extract_board_ir(narrow), spec1)
        codes = {f["code"] for f in unresolved["findings"]}
        ok = unresolved["exit_code"] == EXIT_VALIDATION_INCOMPLETE and codes == {"DC_IR_MESH_RESOLUTION_DISCONNECTED"}
        checks.append({"name": "sub_resolution_neck_is_incomplete", "pass": ok})
        all_ok = all_ok and ok

        # ------------------------------------------------------------------
        # Test 6: Missing pad / NaN input / Missing stackup thickness -> exit 4
        # ------------------------------------------------------------------
        ir1 = extract_board_ir(pcb1)
        r6a = run_dc_ir_audit(
            ir1,
            {
                "vrm_pos": "J1.1",
                "vrm_gnd": "J1.2",
                "loads": [{"ref": "U1", "vdd_pad": "MISSING.99", "gnd_pad": "U1.2", "current_a": 1.0, "max_drop_mv": 50.0}],
            },
        )
        r6b = run_dc_ir_audit(
            ir1,
            {
                "vrm_pos": "J1.1",
                "vrm_gnd": "J1.2",
                "loads": [{"ref": "U1", "vdd_pad": "U1.1", "gnd_pad": "U1.2", "current_a": float("nan"), "max_drop_mv": 50.0}],
            },
        )
        pcb_nostack = tmp / "nostack.kicad_pcb"
        pcb_nostack.write_text(
            """(kicad_pcb
  (version 20241229)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 1 "VDD") (net 2 "GND")
  (footprint "VRM" (layer "F.Cu") (at 0 0) (property "Reference" "J1")
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VDD"))
    (pad "2" smd rect (at 0 0) (size 1 1) (layers "B.Cu") (net 2 "GND"))
  )
  (footprint "LOAD" (layer "F.Cu") (at 5 0) (property "Reference" "U1")
    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VDD"))
    (pad "2" smd rect (at 0 0) (size 1 1) (layers "B.Cu") (net 2 "GND"))
  )
)""",
            encoding="utf-8",
        )
        r6c = run_dc_ir_audit(extract_board_ir(pcb_nostack), spec1)
        ok6 = (
            r6a["exit_code"] == EXIT_VALIDATION_INCOMPLETE
            and r6b["exit_code"] == EXIT_VALIDATION_INCOMPLETE
            and r6c["exit_code"] == EXIT_VALIDATION_INCOMPLETE
        )
        checks.append(
            {
                "name": "missing_pad_nan_and_missing_stackup_fail_closed",
                "pass": ok6,
                "missing_pad_exit": r6a["exit_code"],
                "nan_current_exit": r6b["exit_code"],
                "missing_stackup_exit": r6c["exit_code"],
            }
        )
        all_ok = all_ok and ok6

        # Test 7: Unmodified --example-spec template MUST fail closed with exit 4 (EXAMPLE_SPEC_UNMODIFIED)
        res_ex = run_dc_ir_audit(ir1, json.loads(EXAMPLE_SPEC))
        ok7 = res_ex["exit_code"] == EXIT_VALIDATION_INCOMPLETE and res_ex.get("reason") == "EXAMPLE_SPEC_UNMODIFIED"
        checks.append({"name": "example_spec_poison_guard", "pass": ok7, "exit_code": res_ex["exit_code"], "reason": res_ex.get("reason")})
        all_ok = all_ok and ok7

        # Test 8: Single-reference shared GND clamp + MULTIPLE_GND_DIRICHLET_CLAMPS + top_via_currents + spec_relaxations
        pcb8 = tmp / "shared_gnd.kicad_pcb"
        pcb8.write_text(
            """(kicad_pcb
  (version 20241229)
  (generator "selftest")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup
    (stackup
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "core") (thickness 1.53))
      (layer "B.Cu" (type "copper") (thickness 0.035))
    )
  )
  (net 0 "") (net 1 "VDD1") (net 2 "VDD2") (net 3 "GND")
  (gr_rect (start -2 -2) (end 24 12) (layer "Edge.Cuts"))
  (zone (net 1) (net_name "VDD1") (layer "F.Cu")
    (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 20 0) (xy 20 3) (xy 0 3)))
  )
  (zone (net 2) (net_name "VDD2") (layer "F.Cu")
    (filled_polygon (layer "F.Cu") (pts (xy 0 5) (xy 20 5) (xy 20 8) (xy 0 8)))
  )
  (zone (net 3) (net_name "GND") (layer "B.Cu")
    (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 20 0) (xy 20 8) (xy 0 8)))
  )
  (footprint "VRM1" (layer "F.Cu") (at 0 1.5)
    (property "Reference" "J1")
    (pad "1" smd rect (at 0.05 0) (size 0.2 3.0) (layers "F.Cu") (net 1 "VDD1"))
    (pad "2" smd rect (at 0.05 0) (size 0.2 3.0) (layers "B.Cu") (net 3 "GND"))
  )
  (footprint "VRM2" (layer "F.Cu") (at 20 6.5)
    (property "Reference" "J2")
    (pad "1" smd rect (at -0.05 0) (size 0.2 3.0) (layers "F.Cu") (net 2 "VDD2"))
    (pad "2" smd rect (at -0.05 0) (size 0.2 3.0) (layers "B.Cu") (net 3 "GND"))
  )
  (footprint "LOAD1" (layer "F.Cu") (at 19 1.5)
    (property "Reference" "U1")
    (pad "1" smd rect (at 0 0) (size 0.4 2.0) (layers "F.Cu") (net 1 "VDD1"))
    (pad "2" smd rect (at 0 0) (size 0.4 2.0) (layers "B.Cu") (net 3 "GND"))
  )
  (footprint "LOAD2" (layer "F.Cu") (at 19 6.5)
    (property "Reference" "U2")
    (pad "1" smd rect (at 0 0) (size 0.4 2.0) (layers "F.Cu") (net 2 "VDD2"))
    (pad "2" smd rect (at 0 0) (size 0.4 2.0) (layers "B.Cu") (net 3 "GND"))
  )
)
""",
            encoding="utf-8",
        )
        spec8 = {
            "operating_mode": "simultaneous",
            "max_via_current_a": 1.5,
            "grid_mm": 0.5,
            "rails": [
                {
                    "name": "RAIL1",
                    "v_nom": 3.3,
                    "vrm_pos": "J1.1",
                    "vrm_gnd": "J1.2",
                    "loads": [{"ref": "U1", "vdd_pad": "U1.1", "gnd_pad": "U1.2", "current_a": 1.0, "max_drop_mv": 150.0}],
                },
                {
                    "name": "RAIL2",
                    "v_nom": 5.0,
                    "vrm_pos": "J2.1",
                    "vrm_gnd": "J2.2",
                    "loads": [{"ref": "U2", "vdd_pad": "U2.1", "gnd_pad": "U2.2", "current_a": 1.0, "max_drop_mv": 50.0}],
                },
            ],
        }
        r8 = run_dc_ir_audit(extract_board_ir(pcb8), spec8)
        gnd_rise_u2 = r8["rails"][1]["loads"][0]["gnd_rise_mv"]
        ok8 = (
            r8["exit_code"] == EXIT_PASS
            and any(w["code"] == "MULTIPLE_GND_DIRICHLET_CLAMPS" for w in r8.get("warnings", []))
            and r8["rails"][1]["gnd_clamped_vrm_gnd"] == ["J1.2"]
            and gnd_rise_u2 > 1.5  # J2.2 was NOT clamped to 0V, so U2 sees real return rise to J1.2
            and len(r8.get("spec_relaxations", [])) >= 2
            and isinstance(r2.get("summary", {}).get("top_via_currents"), list)
            and len(r2["summary"]["top_via_currents"]) == 1
        )
        checks.append(
            {
                "name": "single_ref_shared_gnd_and_relaxations",
                "pass": ok8,
                "u2_gnd_rise_mv": gnd_rise_u2,
                "relaxation_count": len(r8.get("spec_relaxations", [])),
            }
        )
        all_ok = all_ok and ok8

        # ------------------------------------------------------------------
        # Test 9 (v7.0.0): Multi-Net Series H-Bridge Commutation Path Analytical Check (< 2%)
        # 4 coupled nets in series carrying I = 5.0 A on 1 oz (35 um) Cu at 20 C:
        #   VBAT    (10 x 4 mm) -> Q1 switch (5 mOhm, multi-pad drain/source)
        #   PHASE_A (10 x 4 mm) -> J2 load   (50 mOhm)
        #   SHUNT_N (10 x 4 mm) -> RS1 shunt (2 mOhm)
        #   PGND    (10 x 4 mm) -> J1.2 return (V = 0 V)
        # Theory: 4 x (R_sq * 10/4) = 4 x 1.23143 mOhm = 4.92571 mOhm -> copper drop = 24.6286 mV
        #         device drop = (5 + 50 + 2) mOhm * 5 A = 285.0 mV
        # ------------------------------------------------------------------
        pcb9 = tmp / "hbridge_comm.kicad_pcb"
        pcb9.write_text(
            """(kicad_pcb
  (version 20241229)
  (generator "selftest")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup
    (stackup
      (layer "F.Cu" (type "copper") (thickness 0.035))
      (layer "dielectric 1" (type "core") (thickness 1.53))
      (layer "B.Cu" (type "copper") (thickness 0.035))
    )
  )
  (net 0 "") (net 1 "VBAT") (net 2 "PHASE_A") (net 3 "SHUNT_N") (net 4 "PGND")
  (gr_rect (start -2 -2) (end 48 10) (layer "Edge.Cuts"))
  (zone (net 1) (net_name "VBAT") (layer "F.Cu")
    (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 10 0) (xy 10 4) (xy 0 4)))
  )
  (zone (net 2) (net_name "PHASE_A") (layer "F.Cu")
    (filled_polygon (layer "F.Cu") (pts (xy 12 0) (xy 22 0) (xy 22 4) (xy 12 4)))
  )
  (zone (net 3) (net_name "SHUNT_N") (layer "F.Cu")
    (filled_polygon (layer "F.Cu") (pts (xy 24 0) (xy 34 0) (xy 34 4) (xy 24 4)))
  )
  (zone (net 4) (net_name "PGND") (layer "F.Cu")
    (filled_polygon (layer "F.Cu") (pts (xy 36 0) (xy 46 0) (xy 46 4) (xy 36 4)))
  )
  (footprint "PWR_IN" (layer "F.Cu") (at 0 2)
    (property "Reference" "J1")
    (pad "1" smd rect (at -0.05 0) (size 0.1 4.0) (layers "F.Cu") (net 1 "VBAT"))
    (pad "2" smd rect (at 46.05 0) (size 0.1 4.0) (layers "F.Cu") (net 4 "PGND"))
  )
  (footprint "MOSFET" (layer "F.Cu") (at 11 2)
    (property "Reference" "Q1")
    (pad "5" smd rect (at -0.95 -1.0) (size 0.1 2.0) (layers "F.Cu") (net 1 "VBAT"))
    (pad "6" smd rect (at -0.95 1.0) (size 0.1 2.0) (layers "F.Cu") (net 1 "VBAT"))
    (pad "1" smd rect (at 0.95 -1.0) (size 0.1 2.0) (layers "F.Cu") (net 2 "PHASE_A"))
    (pad "2" smd rect (at 0.95 1.0) (size 0.1 2.0) (layers "F.Cu") (net 2 "PHASE_A"))
  )
  (footprint "LOAD_CONN" (layer "F.Cu") (at 23 2)
    (property "Reference" "J2")
    (pad "1" smd rect (at -0.95 0) (size 0.1 4.0) (layers "F.Cu") (net 2 "PHASE_A"))
    (pad "2" smd rect (at 0.95 0) (size 0.1 4.0) (layers "F.Cu") (net 3 "SHUNT_N"))
  )
  (footprint "SHUNT" (layer "F.Cu") (at 35 2)
    (property "Reference" "RS1")
    (pad "1" smd rect (at -0.95 0) (size 0.1 4.0) (layers "F.Cu") (net 3 "SHUNT_N"))
    (pad "2" smd rect (at 0.95 0) (size 0.1 4.0) (layers "F.Cu") (net 4 "PGND"))
  )
)
""",
            encoding="utf-8",
        )
        spec9 = {
            "ambient_temp_c": 20.0,
            "grid_mm": 0.25,
            "series_bridges": [
                {"id": "Q1_HS", "ref": "Q1", "from_pad": ["Q1.5", "Q1.6"], "to_pad": ["Q1.1", "Q1.2"], "r_device_mohm": 5.0, "kind": "switch"},
                {"id": "MOTOR_LOAD", "ref": "J2", "from_pad": "J2.1", "to_pad": "J2.2", "r_device_mohm": 50.0, "kind": "load"},
                {"id": "RS1_SHUNT", "ref": "RS1", "from_pad": "RS1.1", "to_pad": "RS1.2", "r_device_mohm": 2.0, "kind": "shunt"},
            ],
            "commutation_paths": [
                {
                    "name": "HBRIDGE_FWD",
                    "current_a": 5.0,
                    "max_copper_drop_mv": 40.0,
                    "max_via_current_a": 1.0,
                    "source_pad": "J1.1",
                    "return_pad": "J1.2",
                    "conducting_bridges": ["Q1_HS", "MOTOR_LOAD", "RS1_SHUNT"],
                }
            ],
        }
        r9 = run_dc_ir_audit(extract_board_ir(pcb9), spec9)
        cp9 = r9["commutation_paths"][0]
        theo_cu_9 = 5.0 * 4.0 * (DEFAULT_RHO_20C_OHM_M * (10.0 / 4.0) / 35e-6) * 1e3  # 24.62857 mV
        theo_dev_9 = 5.0 * (5.0 + 50.0 + 2.0)  # 285.0 mV
        err9_cu_pct = abs(cp9["copper_only_drop_mv"] - theo_cu_9) / theo_cu_9 * 100.0
        err9_dev_pct = abs(cp9["device_drop_mv"] - theo_dev_9) / theo_dev_9 * 100.0
        ok9 = (
            r9["exit_code"] == EXIT_PASS
            and err9_cu_pct < 2.0
            and err9_dev_pct < 0.5
            and abs(cp9["total_loop_drop_mv"] - (cp9["copper_only_drop_mv"] + cp9["device_drop_mv"])) < 0.5
            and r9["convergence"]["max_kcl_error_rel"] < 1e-4
            and r9["convergence"]["max_power_balance_error_rel"] < 1e-3
            and bool(r9.get("pcb_sha256"))
            and isinstance(r9.get("blocking_scope"), dict)
        )
        checks.append(
            {
                "name": "v7_multinet_hbridge_analytical",
                "pass": ok9,
                "copper_only_drop_mv": cp9["copper_only_drop_mv"],
                "theoretical_copper_mv": round(theo_cu_9, 5),
                "copper_rel_error_pct": round(err9_cu_pct, 4),
                "device_drop_mv": cp9["device_drop_mv"],
                "theoretical_device_mv": theo_dev_9,
                "total_loop_drop_mv": cp9["total_loop_drop_mv"],
            }
        )
        all_ok = all_ok and ok9

        # ------------------------------------------------------------------
        # Test 10 (v7.0.0): Single-Via 6A Bottleneck Caught on Intermediate SHUNT_N Net
        # ------------------------------------------------------------------
        pcb10 = tmp / "shunt_single_via_6a.kicad_pcb"
        pcb10.write_text(
            pcb9.read_text(encoding="utf-8").replace(
                '(zone (net 3) (net_name "SHUNT_N") (layer "F.Cu")\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 24 0) (xy 34 0) (xy 34 4) (xy 24 4)))\n'
                '  )',
                '(zone (net 3) (net_name "SHUNT_N") (layer "F.Cu")\n'
                '    (filled_polygon (layer "F.Cu") (pts (xy 24 0) (xy 29.4 0) (xy 29.4 4) (xy 24 4)))\n'
                '  )\n'
                '  (zone (net 3) (net_name "SHUNT_N") (layer "B.Cu")\n'
                '    (filled_polygon (layer "B.Cu") (pts (xy 28.6 0) (xy 34 0) (xy 34 4) (xy 28.6 4)))\n'
                '  )\n'
                '  (via (at 29.0 2.0) (size 0.6) (drill 0.30) (layers "F.Cu" "B.Cu") (net 3))',
            ).replace(
                '(pad "1" smd rect (at -0.95 0) (size 0.1 4.0) (layers "F.Cu") (net 3 "SHUNT_N"))',
                '(pad "1" smd rect (at -0.95 0) (size 0.1 4.0) (layers "B.Cu") (net 3 "SHUNT_N"))',
            ),
            encoding="utf-8",
        )
        spec10 = dict(spec9)
        spec10["commutation_paths"] = [
            {
                "name": "HBRIDGE_6A",
                "current_a": 6.0,
                "max_copper_drop_mv": 100.0,
                "max_via_current_a": 1.0,
                "source_pad": "J1.1",
                "return_pad": "J1.2",
                "conducting_bridges": ["Q1_HS", "MOTOR_LOAD", "RS1_SHUNT"],
            }
        ]
        r10 = run_dc_ir_audit(extract_board_ir(pcb10), spec10)
        f10_via = [f for f in r10["findings"] if f.get("code") == "DC_IR_VIA_OVERCURRENT" and f.get("net") == "SHUNT_N"]
        f10_bn = [f for f in r10["findings"] if f.get("code") == "SINGLE_VIA_SERIES_BOTTLENECK" and f.get("net") == "SHUNT_N"]
        ok10 = (
            r10["exit_code"] == EXIT_DESIGN_VIOLATION
            and len(f10_via) >= 1
            and abs(float(f10_via[0]["current_a"]) - 6.0) < 1e-2
            and len(f10_bn) >= 1
            and abs(float(f10_bn[0]["x_mm"]) - 29.0) < 1e-2
            and abs(float(f10_bn[0]["y_mm"]) - 2.0) < 1e-2
            and "pcbx route via-bank" in str(f10_bn[0].get("repair", {}).get("cmd", ""))
        )
        checks.append(
            {
                "name": "v7_single_via_6a_shunt_bottleneck",
                "pass": ok10,
                "exit_code": r10["exit_code"],
                "shunt_via_current_a": f10_via[0]["current_a"] if f10_via else None,
                "bottleneck_codes": [f.get("code") for f in r10["findings"]],
            }
        )
        all_ok = all_ok and ok10

        # ------------------------------------------------------------------
        # Test 11 (v7.0.0): Unaudited Power-Path Net Detection + --strict-power-coverage + --plan
        # Audit ONLY VBAT/PGND on pcb10 (leaving PHASE_A & SHUNT_N unaudited!):
        #   - Default mode: warnings UNAUDITED_POWER_PATH_NET & SERIES_PATH_SINGLE_VIA, exit 0
        #   - Strict mode:  exit 4 (UNAUDITED_POWER_PATH_NET) + SINGLE_VIA_SERIES_BOTTLENECK
        #   - Plan mode:    exit 0 with power_path_nets, series_bridges, single_via_bottlenecks
        # ------------------------------------------------------------------
        ir10 = extract_board_ir(pcb10)
        spec11_partial = {
            "vrm_pos": "J1.1",
            "vrm_gnd": "J1.2",
            "v_nom": 24.0,
            "grid_mm": 0.5,
            "loads": [{"ref": "Q1_PGND_REF", "vdd_pad": ["Q1.5", "Q1.6"], "gnd_pad": "RS1.2", "current_a": 1.0, "max_drop_mv": 50.0}],
        }
        r11_warn = run_dc_ir_audit(ir10, spec11_partial, strict_power_coverage=False)
        r11_strict = run_dc_ir_audit(ir10, spec11_partial, strict_power_coverage=True)
        r11_plan = run_dc_ir_plan(ir10)

        warn11_codes = {w["code"] for w in r11_warn.get("warnings", [])}
        strict11_codes = {f["code"] for f in r11_strict.get("findings", [])}
        plan_nets = {p["net"] for p in r11_plan.get("power_path_nets", [])}
        plan_bns = {b["net"] for b in r11_plan.get("single_via_bottlenecks", [])}
        ok11 = (
            r11_warn["exit_code"] == EXIT_PASS
            and "UNAUDITED_POWER_PATH_NET" in warn11_codes
            and "SERIES_PATH_SINGLE_VIA" in warn11_codes
            and r11_strict["exit_code"] == EXIT_VALIDATION_INCOMPLETE
            and "UNAUDITED_POWER_PATH_NET" in strict11_codes
            and "SINGLE_VIA_SERIES_BOTTLENECK" in strict11_codes
            and r11_plan["exit_code"] == EXIT_PASS
            and {"VBAT", "PHASE_A", "SHUNT_N", "PGND"}.issubset(plan_nets)
            and len(r11_plan.get("series_bridges", [])) >= 3
            and "SHUNT_N" in plan_bns
            and bool(r11_plan.get("pcb_sha256"))
            and isinstance(r11_plan.get("blocking_scope"), dict)
        )
        checks.append(
            {
                "name": "v7_unaudited_power_net_and_plan_mode",
                "pass": ok11,
                "warn_exit_code": r11_warn["exit_code"],
                "strict_exit_code": r11_strict["exit_code"],
                "plan_exit_code": r11_plan["exit_code"],
                "plan_power_nets": sorted(plan_nets),
                "plan_bridge_count": len(r11_plan.get("series_bridges", [])),
            }
        )
        all_ok = all_ok and ok11

        # ------------------------------------------------------------------
        # Test 12 (P0-1): Simultaneous 6 x 1 A Commutation Paths Sharing One 0.30 mm PGND Via -> 6.0 A (exit 3)
        # ------------------------------------------------------------------
        nets_12 = ['(net 0 "")', '(net 1 "PGND")']
        zones_12 = [
            '  (zone (net 1) (net_name "PGND") (layer "F.Cu") (filled_polygon (layer "F.Cu") (pts (xy 10 0) (xy 14 0) (xy 14 26) (xy 10 26))))',
            '  (zone (net 1) (net_name "PGND") (layer "B.Cu") (filled_polygon (layer "B.Cu") (pts (xy 13 0) (xy 18 0) (xy 18 26) (xy 13 26))))',
            '  (via (at 13.5 13.0) (size 0.6) (drill 0.30) (layers "F.Cu" "B.Cu") (net 1))',
        ]
        fps_12 = [
            '  (footprint "RET" (layer "B.Cu") (at 17.5 13.0) (property "Reference" "J1") '
            '(pad "2" smd rect (at 0 0) (size 0.5 4.0) (layers "B.Cu") (net 1 "PGND")))'
        ]
        bridges_12 = []
        paths_12 = []
        for ch in range(1, 7):
            yc = 2.0 + (ch - 1) * 4.0
            nid = ch + 1
            nname = f"SRC_{ch}"
            nets_12.append(f'(net {nid} "{nname}")')
            zones_12.append(
                f'  (zone (net {nid}) (net_name "{nname}") (layer "F.Cu") '
                f'(filled_polygon (layer "F.Cu") (pts (xy 0 {yc - 1.0}) (xy 8 {yc - 1.0}) (xy 8 {yc + 1.0}) (xy 0 {yc + 1.0}))))'
            )
            fps_12.append(
                f'  (footprint "SRC" (layer "F.Cu") (at 0.5 {yc}) (property "Reference" "P{ch}") '
                f'(pad "1" smd rect (at 0 0) (size 0.5 1.8) (layers "F.Cu") (net {nid} "{nname}")))'
            )
            fps_12.append(
                f'  (footprint "LD" (layer "F.Cu") (at 9.0 {yc}) (property "Reference" "R{ch}") (property "Value" "50mR") '
                f'(pad "1" smd rect (at -1.2 0) (size 0.5 1.8) (layers "F.Cu") (net {nid} "{nname}")) '
                f'(pad "2" smd rect (at 1.2 0) (size 0.5 1.8) (layers "F.Cu") (net 1 "PGND")))'
            )
            bridges_12.append(
                {"id": f"LD_{ch}", "ref": f"R{ch}", "from_pad": f"R{ch}.1", "to_pad": f"R{ch}.2", "r_device_mohm": 50.0, "kind": "load"}
            )
            paths_12.append(
                {
                    "name": f"CH_{ch}",
                    "current_a": 1.0,
                    "max_copper_drop_mv": 100.0,
                    "max_via_current_a": 1.0,
                    "source_pad": f"P{ch}.1",
                    "return_pad": "J1.2",
                    "conducting_bridges": [f"LD_{ch}"],
                }
            )
        pcb12 = tmp / "sim_6x1a_pgnd.kicad_pcb"
        pcb12.write_text(
            "(kicad_pcb (version 20241229) (generator \"selftest\") (general (thickness 1.6))\n"
            "  (layers (0 \"F.Cu\" signal) (31 \"B.Cu\" signal) (44 \"Edge.Cuts\" user))\n"
            "  (setup (stackup (layer \"F.Cu\" (type \"copper\") (thickness 0.035)) "
            "(layer \"dielectric 1\" (type \"core\") (thickness 1.53)) "
            "(layer \"B.Cu\" (type \"copper\") (thickness 0.035))))\n"
            f"  {' '.join(nets_12)}\n"
            "  (gr_rect (start -1 -1) (end 20 28) (layer \"Edge.Cuts\"))\n"
            + "\n".join(zones_12) + "\n" + "\n".join(fps_12) + "\n)\n",
            encoding="utf-8",
        )
        ir12 = extract_board_ir(pcb12)
        spec12_sim = {
            "ambient_temp_c": 20.0,
            "grid_mm": 0.5,
            "operating_mode": "simultaneous",
            "series_bridges": bridges_12,
            "commutation_paths": paths_12,
        }
        r12_sim = run_dc_ir_audit(ir12, spec12_sim, strict_power_coverage=True)
        f12_via = [f for f in r12_sim["findings"] if f.get("code") == "DC_IR_VIA_OVERCURRENT" and f.get("net") == "PGND"]
        spec12_ind = dict(spec12_sim, operating_mode="independent")
        r12_ind = run_dc_ir_audit(ir12, spec12_ind)
        ok12 = (
            r12_sim["exit_code"] == EXIT_DESIGN_VIOLATION
            and len(f12_via) >= 1
            and abs(float(f12_via[0]["current_a"]) - 6.0) < 0.02
            and r12_sim["convergence"]["max_kcl_error_rel"] < 1e-4
            and r12_sim["convergence"]["max_power_balance_error_rel"] < 1e-3
            and r12_ind["exit_code"] == EXIT_PASS
            and abs(float(r12_ind["commutation_paths"][0]["max_via_current_a"]) - 1.0) < 0.02
        )
        checks.append(
            {
                "name": "v7_simultaneous_6x1a_shared_pgnd_via",
                "pass": ok12,
                "sim_exit_code": r12_sim["exit_code"],
                "sim_pgnd_via_a": f12_via[0]["current_a"] if f12_via else None,
                "ind_exit_code": r12_ind["exit_code"],
            }
        )
        all_ok = all_ok and ok12

        # ------------------------------------------------------------------
        # Test 13 (P0-2 + P1-1): Short 0.40 mm MOSFET-to-Shunt PHASE_A Discovered,
        #                        Long 0.20 mm x 25 mm SCK Signal Trace NOT False-Flagged,
        #                        and exempt_nets Applies Consistently to Static Bottlenecks
        # ------------------------------------------------------------------
        pcb13 = tmp / "short_phase_and_signal.kicad_pcb"
        pcb13.write_text(
            """(kicad_pcb (version 20241229) (generator "selftest") (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (stackup
    (layer "F.Cu" (type "copper") (thickness 0.035))
    (layer "dielectric 1" (type "core") (thickness 1.53))
    (layer "B.Cu" (type "copper") (thickness 0.035))
  ))
  (net 0 "") (net 1 "VBAT") (net 2 "PHASE_A") (net 3 "PGND") (net 4 "SCK")
  (gr_rect (start -2 -2) (end 40 20) (layer "Edge.Cuts"))
  (zone (net 1) (net_name "VBAT") (layer "F.Cu") (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 10 0) (xy 10 4) (xy 0 4))))
  (zone (net 3) (net_name "PGND") (layer "F.Cu") (filled_polygon (layer "F.Cu") (pts (xy 18 0) (xy 28 0) (xy 28 4) (xy 18 4))))
  (segment (start 12.0 2.0) (end 13.5 2.0) (width 0.40) (layer "F.Cu") (net 2))
  (segment (start 13.5 2.0) (end 15.0 2.0) (width 0.40) (layer "B.Cu") (net 2))
  (via (at 13.5 2.0) (size 0.6) (drill 0.30) (layers "F.Cu" "B.Cu") (net 2))
  (segment (start 2.0 12.0) (end 27.0 12.0) (width 0.20) (layer "F.Cu") (net 4))
  (segment (start 27.0 12.0) (end 2.0 14.0) (width 0.20) (layer "B.Cu") (net 4))
  (via (at 27.0 12.0) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 4))
  (footprint "PWR" (layer "F.Cu") (at 0 2) (property "Reference" "J1")
    (pad "1" smd rect (at 0.5 0) (size 1.0 3.0) (layers "F.Cu") (net 1 "VBAT"))
    (pad "2" smd rect (at 27.5 0) (size 1.0 3.0) (layers "F.Cu") (net 3 "PGND"))
  )
  (footprint "FET" (layer "F.Cu") (at 11 2) (property "Reference" "Q1")
    (pad "1" smd rect (at -1.5 0) (size 1.0 1.2) (layers "F.Cu") (net 1 "VBAT"))
    (pad "2" smd rect (at 1.0 0) (size 0.6 0.6) (layers "F.Cu") (net 2 "PHASE_A"))
  )
  (footprint "SHUNT" (layer "B.Cu") (at 16 2) (property "Reference" "RS1") (property "Value" "2mR")
    (pad "1" smd rect (at -1.0 0) (size 0.6 0.6) (layers "B.Cu") (net 2 "PHASE_A"))
    (pad "2" smd rect (at 2.5 0) (size 1.0 1.2) (layers "F.Cu") (net 3 "PGND"))
  )
  (footprint "MCU" (layer "F.Cu") (at 2 12) (property "Reference" "U1")
    (pad "1" smd rect (at 0 0) (size 0.4 0.4) (layers "F.Cu") (net 4 "SCK"))
  )
  (footprint "FLASH" (layer "B.Cu") (at 2 14) (property "Reference" "U2")
    (pad "1" smd rect (at 0 0) (size 0.4 0.4) (layers "B.Cu") (net 4 "SCK"))
  )
)
""",
            encoding="utf-8",
        )
        ir13 = extract_board_ir(pcb13)
        r13_plan = run_dc_ir_plan(ir13)
        p13_nets = {p["net"] for p in r13_plan["power_path_nets"]}
        p13_bns = {b["net"] for b in r13_plan["single_via_bottlenecks"]}
        spec13_rail = {
            "vrm_pos": "J1.1",
            "vrm_gnd": "J1.2",
            "v_nom": 24.0,
            "grid_mm": 0.5,
            "loads": [{"ref": "Q1", "vdd_pad": "Q1.1", "gnd_pad": "RS1.2", "current_a": 1.0, "max_drop_mv": 50.0}],
        }
        r13_strict = run_dc_ir_audit(ir13, spec13_rail, strict_power_coverage=True)
        r13_strict_codes = {(f.get("code"), f.get("net")) for f in r13_strict["findings"]}
        spec13_exempt = dict(spec13_rail, exempt_nets=["PHASE_A"])
        r13_exempt = run_dc_ir_audit(ir13, spec13_exempt, strict_power_coverage=True)
        ok13 = (
            "PHASE_A" in p13_nets
            and "PHASE_A" in p13_bns
            and "SCK" not in p13_nets
            and "SCK" not in p13_bns
            and r13_strict["exit_code"] == EXIT_VALIDATION_INCOMPLETE
            and ("UNAUDITED_POWER_PATH_NET", "PHASE_A") in r13_strict_codes
            and ("SINGLE_VIA_SERIES_BOTTLENECK", "PHASE_A") in r13_strict_codes
            and r13_exempt["exit_code"] == EXIT_PASS
            and len(r13_exempt["findings"]) == 0
        )
        checks.append(
            {
                "name": "v7_short_phase_discovered_sck_not_flagged_and_exempt_consistent",
                "pass": ok13,
                "plan_nets": sorted(p13_nets),
                "plan_bottlenecks": sorted(p13_bns),
                "strict_exit_code": r13_strict["exit_code"],
                "exempt_exit_code": r13_exempt["exit_code"],
            }
        )
        all_ok = all_ok and ok13

        # ------------------------------------------------------------------
        # Test 14 (P0-3 + P1-2 + P1-3): Single-Side PTH Barrel Contact, Duplicate/Isolated
        #                               Bridge Rejection, Ideal 0 Ohm Bridge & Clean --plan Schema
        # ------------------------------------------------------------------
        pcb14 = tmp / "pth_probe_bot.kicad_pcb"
        pcb14.write_text(
            """(kicad_pcb (version 20241229) (generator "selftest") (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (stackup
    (layer "F.Cu" (type "copper") (thickness 0.035))
    (layer "dielectric 1" (type "core") (thickness 1.53))
    (layer "B.Cu" (type "copper") (thickness 0.035))
  ))
  (net 0 "") (net 1 "VDD") (net 2 "GND")
  (gr_rect (start -2 -2) (end 16 10) (layer "Edge.Cuts"))
  (zone (net 1) (net_name "VDD") (layer "B.Cu") (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 10 0) (xy 10 4) (xy 0 4))))
  (zone (net 2) (net_name "GND") (layer "B.Cu") (filled_polygon (layer "B.Cu") (pts (xy 0 5) (xy 10 5) (xy 10 9) (xy 0 9))))
  (footprint "PROBE" (layer "F.Cu") (at 1 2) (property "Reference" "P1")
    (pad "1" thru_hole circle (at 0 0) (size 0.8 0.8) (drill 0.30) (layers "*.Cu") (net 1 "VDD"))
    (pad "2" smd rect (at 0 5) (size 0.8 0.8) (layers "B.Cu") (net 2 "GND"))
  )
  (footprint "LOAD" (layer "B.Cu") (at 9 2) (property "Reference" "U1")
    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "B.Cu") (net 1 "VDD"))
    (pad "2" smd rect (at 0 5) (size 0.8 0.8) (layers "B.Cu") (net 2 "GND"))
  )
)
""",
            encoding="utf-8",
        )
        ir14 = extract_board_ir(pcb14)
        spec14_top = {
            "vrm_pos": {"pad": "P1.1", "layer": "F.Cu"},
            "vrm_gnd": "P1.2",
            "v_nom": 12.0,
            "grid_mm": 0.5,
            "max_via_current_a": 1.0,
            "loads": [{"ref": "U1", "vdd_pad": "U1.1", "gnd_pad": "U1.2", "current_a": 6.0, "max_drop_mv": 200.0}],
        }
        r14_top = run_dc_ir_audit(ir14, spec14_top)
        spec14_bot = dict(spec14_top, vrm_pos={"pad": "P1.1", "layer": "B.Cu"})
        r14_bot = run_dc_ir_audit(ir14, spec14_bot)

        # Duplicate bridge ID -> exit 4
        spec14_dup = json.loads(json.dumps(spec9))
        spec14_dup["commutation_paths"][0]["conducting_bridges"] = ["Q1_HS", "Q1_HS", "MOTOR_LOAD", "RS1_SHUNT"]
        r14_dup = run_dc_ir_audit(extract_board_ir(pcb9), spec14_dup)

        # Ideal 0 Ohm bridges -> exact 0.0 mV device drop & 0.0 W device loss
        spec14_zero = json.loads(json.dumps(spec9))
        for sb in spec14_zero["series_bridges"]:
            sb["r_device_mohm"] = 0.0
        r14_zero = run_dc_ir_audit(extract_board_ir(pcb9), spec14_zero)
        cp14_zero = r14_zero["commutation_paths"][0]

        # Isolated bridge -> exit 3 DC_IR_OPEN_PATH, pass=False
        pcb14_iso = tmp / "iso_bridge.kicad_pcb"
        pcb14_iso.write_text(
            pcb9.read_text(encoding="utf-8").replace(
                ")\n",
                '  (footprint "ISO_SW" (layer "F.Cu") (at 20 8) (property "Reference" "Q9")\n'
                '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "VBAT"))\n'
                '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "PHASE_A"))\n'
                '  )\n)\n',
                1,
            )
            if False
            else pcb9.read_text(encoding="utf-8")[:-2]
            + '  (footprint "ISO_SW" (layer "F.Cu") (at 20 8) (property "Reference" "Q9")\n'
            + '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "VBAT"))\n'
            + '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "PHASE_A"))\n'
            + '  )\n)\n',
            encoding="utf-8",
        )
        spec14_iso = json.loads(json.dumps(spec9))
        spec14_iso["series_bridges"].append(
            {"id": "Q9_ISO", "ref": "Q9", "from_pad": "Q9.1", "to_pad": "Q9.2", "r_device_mohm": 5.0, "kind": "switch"}
        )
        spec14_iso["commutation_paths"][0]["conducting_bridges"].append("Q9_ISO")
        r14_iso = run_dc_ir_audit(extract_board_ir(pcb14_iso), spec14_iso)

        # Clean --plan bridge schema check (all keys in ALLOWED_BRIDGE_KEYS, J2 load r_device_mohm is None)
        plan_bridges_clean = all(
            set(b.keys()).issubset(ALLOWED_BRIDGE_KEYS) for b in r11_plan.get("series_bridges", [])
        )
        j2_plan_b = next((b for b in r11_plan.get("series_bridges", []) if b.get("ref") == "J2"), {})
        j1_in_ports = any(p.get("ref") == "J1" for p in r11_plan.get("power_port_candidates", []))

        ok14 = (
            r14_top["exit_code"] == EXIT_DESIGN_VIOLATION
            and abs(float(r14_top["rails"][0]["max_via_current_a"]) - 6.0) < 0.02
            and r14_bot["exit_code"] == EXIT_PASS
            and float(r14_bot["rails"][0]["max_via_current_a"]) < 0.01
            and r14_dup["exit_code"] == EXIT_VALIDATION_INCOMPLETE
            and r14_zero["exit_code"] == EXIT_PASS
            and abs(float(cp14_zero["device_drop_mv"])) < 1e-6
            and abs(float(cp14_zero["device_loss_w"])) < 1e-6
            and r14_iso["exit_code"] == EXIT_DESIGN_VIOLATION
            and r14_iso["commutation_paths"][0]["pass"] is False
            and "Q9_ISO" in r14_iso["commutation_paths"][0].get("disconnected_bridges", [])
            and plan_bridges_clean
            and j2_plan_b.get("r_device_mohm") is None
            and j1_in_ports
        )
        checks.append(
            {
                "name": "v7_pth_contact_dup_isolated_zero_ohm_and_plan_schema",
                "pass": ok14,
                "pth_top_exit": r14_top["exit_code"],
                "pth_top_via_a": r14_top["rails"][0]["max_via_current_a"],
                "pth_bot_exit": r14_bot["exit_code"],
                "dup_bridge_exit": r14_dup["exit_code"],
                "zero_ohm_device_mv": cp14_zero["device_drop_mv"],
                "iso_bridge_exit": r14_iso["exit_code"],
                "plan_bridges_clean": plan_bridges_clean,
            }
        )
        all_ok = all_ok and ok14

        # ------------------------------------------------------------------
        # Test 15 (v7.2.0 Bug B8): Soldered PTH connector terminal pin (drill >= 0.9 mm)
        #   vs inter-layer board via (VIA_*) current classification & pth_pin_currents[]
        # ------------------------------------------------------------------
        pcb15 = tmp / "pth_terminal_vs_via.kicad_pcb"
        pcb15.write_text(
            """(kicad_pcb (version 20241229) (generator "selftest") (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (stackup
    (layer "F.Cu" (type "copper") (thickness 0.070))
    (layer "dielectric 1" (type "core") (thickness 1.46))
    (layer "B.Cu" (type "copper") (thickness 0.070))
  ))
  (net 0 "") (net 1 "VBUS") (net 2 "PGND")
  (gr_rect (start -2 -2) (end 24 16) (layer "Edge.Cuts"))
  (zone (net 1) (net_name "VBUS") (layer "B.Cu") (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 22 0) (xy 22 6) (xy 0 6))))
  (zone (net 2) (net_name "PGND") (layer "F.Cu") (filled_polygon (layer "F.Cu") (pts (xy 0 8) (xy 10 8) (xy 10 14) (xy 0 14))))
  (zone (net 2) (net_name "PGND") (layer "B.Cu") (filled_polygon (layer "B.Cu") (pts (xy 8 8) (xy 22 8) (xy 22 14) (xy 8 14))))
  (via (at 9 11) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2))
  (footprint "CONN_SCREW" (layer "F.Cu") (at 2 3) (property "Reference" "J1")
    (pad "1" thru_hole circle (at 0 0) (size 2.4 2.4) (drill 1.30) (layers "*.Cu") (net 1 "VBUS"))
    (pad "2" thru_hole circle (at 0 8) (size 2.4 2.4) (drill 1.30) (layers "*.Cu") (net 2 "PGND"))
  )
  (footprint "LOAD_PWR" (layer "B.Cu") (at 20 3) (property "Reference" "U1")
    (pad "1" smd rect (at 0 0) (size 2.0 2.0) (layers "B.Cu") (net 1 "VBUS"))
    (pad "2" smd rect (at 0 8) (size 2.0 2.0) (layers "B.Cu") (net 2 "PGND"))
  )
)
""",
            encoding="utf-8",
        )
        ir15 = extract_board_ir(pcb15)
        # 9.0 A through J1.1 (1.3mm PTH -> limit 13.0 A -> OK!) and through VIA_0 on PGND (limit 0.8 A -> FLAGGED!)
        spec15 = {
            "vrm_pos": {"pad": "J1.1", "layer": "F.Cu"},
            "vrm_gnd": {"pad": "J1.2", "layer": "F.Cu"},
            "v_nom": 24.0,
            "grid_mm": 0.5,
            "max_via_current_a": 0.8,
            "loads": [{"ref": "U1", "vdd_pad": "U1.1", "gnd_pad": "U1.2", "current_a": 9.0, "max_drop_mv": 500.0}],
        }
        r15 = run_dc_ir_audit(ir15, spec15)
        r15_via_ids = {f.get("via_id") for f in r15["findings"] if f.get("code") == "DC_IR_VIA_OVERCURRENT"}
        r15_pths = r15.get("pth_pin_currents") or []
        j1_pth = next((p for p in r15_pths if p.get("via_id") == "PTH:J1.1"), None)
        # With explicit max_pth_pin_current_a=5.0, PTH:J1.1 at 9.0 A MUST be flagged!
        spec15_strict_pth = dict(spec15, max_pth_pin_current_a=5.0)
        r15_strict = run_dc_ir_audit(ir15, spec15_strict_pth)
        r15_strict_ids = {f.get("via_id") for f in r15_strict["findings"] if f.get("code") == "DC_IR_VIA_OVERCURRENT"}
        ok15 = (
            r15["exit_code"] == EXIT_DESIGN_VIOLATION
            and "PTH:J1.1" not in r15_via_ids
            and any(vid.startswith("VIA_") for vid in r15_via_ids)
            and j1_pth is not None
            and abs(float(j1_pth["current_a"]) - 9.0) < 0.05
            and abs(float(j1_pth["max_pth_pin_current_a"]) - 13.0) < 1e-4
            and "PTH:J1.1" in r15_strict_ids
        )
        checks.append(
            {
                "name": "v72_soldered_pth_pin_classification_and_override",
                "pass": ok15,
                "flagged_default": sorted(str(x) for x in r15_via_ids),
                "flagged_strict_pth": sorted(str(x) for x in r15_strict_ids),
                "pth_pin_entry": j1_pth,
            }
        )
        all_ok = all_ok and ok15

    exit_code = EXIT_PASS if all_ok else EXIT_VALIDATION_INCOMPLETE
    return {
        "schema_version": DC_IR_GATE_VERSION,
        "status": EXIT_STATUS_NAMES[exit_code],
        "exit_code": exit_code,
        "mode": "self_test",
        "blocking_scope": {"mode": "self_test", "checks": len(checks)},
        "solver_version": {
            "dc_ir_gate": DC_IR_GATE_VERSION,
            "em_geometry_ir": SCHEMA_VERSION,
            "scipy": scipy.__version__,
            "numpy": np.__version__,
            "shapely": shapely.__version__,
        },
        "expected_scope": {"checks": len(checks)},
        "executed_scope": {"checks": len(checks)},
        "validity_band_hz": [0.0, 0.0],
        "convergence": {"kcl_limit": 1e-4, "power_balance_limit": 1e-3},
        "checks": checks,
        "findings": [c for c in checks if not c["pass"]],
        "artifacts": {},
        "wall_s": round(time.perf_counter() - t0, 4),
        "peak_rss_bytes": peak_rss_bytes(),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    t0 = time.perf_counter()
    parser = argparse.ArgumentParser(description="Real-Copper Multi-Layer DC IR-Drop, Commutation & Via Bottleneck Gate (v7.0.0)")
    parser.add_argument("--pcb", type=Path, help="Input KiCad 9/10 .kicad_pcb file")
    parser.add_argument("--ir", type=Path, help="Pre-extracted em_geometry_ir JSON file")
    parser.add_argument("--spec", type=Path, help="DC IR specification JSON (dc_ir_spec.json)")
    parser.add_argument("--out", type=Path, help="Optional output JSON report path")
    parser.add_argument("--plan", action="store_true", help="Tool mode (exit 0): discover power_path_nets, series_bridges & single_via_bottlenecks without a spec")
    parser.add_argument("--strict-power-coverage", action="store_true", help="Fail closed on unaudited power-path nets (exit 4) and unaudited single-via bottlenecks (exit 3)")
    parser.add_argument("--example-spec", action="store_true", help="Print a minimal JSON specification and exit")
    parser.add_argument("--self-test", action="store_true", help="Run built-in analytical & failure-mode self-tests")
    args = parser.parse_args(argv)

    if args.example_spec:
        print(EXAMPLE_SPEC)
        return 0

    if args.self_test:
        res = _run_self_test()
        payload = _report_json(res, int(res["exit_code"]))
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(payload + "\n", encoding="utf-8")
        print(payload)
        return int(res["exit_code"])

    def _emit_and_return(rep: dict[str, Any], code: int) -> int:
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            rep.setdefault("artifacts", {})["report_json"] = str(args.out)
            payload = _report_json(rep, code)
            args.out.write_text(payload + "\n", encoding="utf-8")
        else:
            payload = _report_json(rep, code)
        print(payload)
        return code

    if args.plan:
        if not args.pcb and not args.ir:
            return _emit_and_return(
                {
                    "schema_version": DC_IR_GATE_VERSION,
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_VALIDATION_INCOMPLETE,
                    "blocking_scope": {"mode": "plan"},
                    "error": "Provide either --pcb <board.kicad_pcb> or --ir <ir.json> with --plan",
                    "wall_s": round(time.perf_counter() - t0, 4),
                    "peak_rss_bytes": peak_rss_bytes(),
                },
                EXIT_VALIDATION_INCOMPLETE,
            )
        ir = load_board_ir(args.ir) if args.ir else extract_board_ir(args.pcb)
        res_plan = run_dc_ir_plan(ir)
        return _emit_and_return(res_plan, int(res_plan["exit_code"]))

    if not args.spec or not args.spec.is_file():
        return _emit_and_return(
            {
                "schema_version": DC_IR_GATE_VERSION,
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "blocking_scope": {"rails": [], "commutation_paths": []},
                "error": f"Missing or unreadable --spec file: {args.spec}",
                "wall_s": round(time.perf_counter() - t0, 4),
                "peak_rss_bytes": peak_rss_bytes(),
            },
            EXIT_VALIDATION_INCOMPLETE,
        )

    spec_raw = args.spec.read_bytes()
    spec_sha = hashlib.sha256(spec_raw).hexdigest()
    try:
        spec = json.loads(spec_raw.decode("utf-8"))
    except Exception as exc:
        return _emit_and_return(
            {
                "schema_version": DC_IR_GATE_VERSION,
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "blocking_scope": {"rails": [], "commutation_paths": []},
                "spec_sha256": spec_sha,
                "error": f"Invalid --spec JSON: {exc}",
                "wall_s": round(time.perf_counter() - t0, 4),
                "peak_rss_bytes": peak_rss_bytes(),
            },
            EXIT_VALIDATION_INCOMPLETE,
        )

    if _has_example_template_flag(spec):
        msg = "Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'."
        return _emit_and_return(
            {
                "schema_version": DC_IR_GATE_VERSION,
                "status": "VALIDATION_INCOMPLETE",
                "reason": "EXAMPLE_SPEC_UNMODIFIED",
                "code": "EXAMPLE_SPEC_UNMODIFIED",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "blocking_scope": {"rails": [], "commutation_paths": []},
                "spec_sha256": spec_sha,
                "input_hashes": {"spec_sha256": spec_sha},
                "error": msg,
                "findings": [{"code": "EXAMPLE_SPEC_UNMODIFIED", "detail": msg}],
                "wall_s": round(time.perf_counter() - t0, 4),
                "peak_rss_bytes": peak_rss_bytes(),
            },
            EXIT_VALIDATION_INCOMPLETE,
        )

    if not args.pcb and not args.ir:
        return _emit_and_return(
            {
                "schema_version": DC_IR_GATE_VERSION,
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "blocking_scope": {"rails": [], "commutation_paths": []},
                "spec_sha256": spec_sha,
                "error": "Provide either --pcb <board.kicad_pcb> or --ir <ir.json>",
                "wall_s": round(time.perf_counter() - t0, 4),
                "peak_rss_bytes": peak_rss_bytes(),
            },
            EXIT_VALIDATION_INCOMPLETE,
        )

    stackup_override = spec.get("stackup_override") if isinstance(spec, dict) else None
    ir = load_board_ir(args.ir) if args.ir else extract_board_ir(args.pcb, stackup_override=stackup_override)
    res = run_dc_ir_audit(ir, spec, strict_power_coverage=bool(args.strict_power_coverage))
    res["spec_sha256"] = spec_sha
    res.setdefault("input_hashes", {})["spec_sha256"] = spec_sha
    return _emit_and_return(res, int(res["exit_code"]))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(
            _report_json(
                {
                    "schema_version": DC_IR_GATE_VERSION,
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_VALIDATION_INCOMPLETE,
                    "error": f"{type(exc).__name__}: {exc}",
                    "traceback": traceback.format_exc().splitlines()[-6:],
                    "peak_rss_bytes": peak_rss_bytes(),
                },
                EXIT_VALIDATION_INCOMPLETE,
            )
        )
        sys.exit(EXIT_VALIDATION_INCOMPLETE)

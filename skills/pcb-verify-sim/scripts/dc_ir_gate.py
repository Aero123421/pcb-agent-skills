#!/usr/bin/env python3
"""Real-Copper Multi-Layer 2D Sheet Conduction + Hollow Via Barrel DC IR-Drop Gate (v6.1.0).

Solves exact per-layer 2D DC sheet conduction:
    -div(sigma(T) * t_layer * grad(V)) = j_inj
on BOTH supply (`VDD`/power) AND return (`GND`) real copper geometries extracted
by `em_geometry_ir.py`, coupled across layers by exact hollow plated via/PTH
barrels:
    R_barrel = rho(T) * L / A_plated
For round and slotted drills, A_plated is the difference between the outer
and inner capsule cross-sections at the specified plating thickness, and
rho(T) = rho_20 * (1 + alpha * (T - 20 C)).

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
    3 = DESIGN_VIOLATION (IR drop exceeded, via overcurrent, open rail, hotspot)
    4 = VALIDATION_INCOMPLETE (missing stackup/pad/spec, unknown key, NaN, KCL fail)
    5 = UNSOUND_TAMPER
    6 = EXTERNAL_CONFIRMATION
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import tempfile
import time
import traceback
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any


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
    import shapely
    from shapely.geometry import LineString, Point, Polygon, box as shp_box
    from shapely.prepared import prep
except ImportError as exc:
    print(
        _report_json(
            {
                "schema_version": "v6.1.0",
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
                "schema_version": "v6.1.0",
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
DEFAULT_HOTSPOT_PATCH_MM = 0.5

ALLOWED_TOP_KEYS: set[str] = {
    "schema_version",
    "description",
    "notes",
    "rails",
    "operating_mode",
    "vrm_pos",
    "vrm_gnd",
    "vdd_net",
    "gnd_net",
    "v_nom",
    "loads",
    "ambient_temp_c",
    "rho_20c_ohm_m",
    "alpha_per_k",
    "via_plating_mm",
    "max_via_current_a",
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
    "vdd_net",
    "gnd_net",
    "v_nom",
    "loads",
    "ambient_temp_c",
    "max_via_current_a",
    "grid_mm",
    "max_hotspot_w_per_mm2",
    "notes",
}

ALLOWED_LOAD_KEYS: set[str] = {
    "ref",
    "vdd_pad",
    "gnd_pad",
    "current_a",
    "max_drop_mv",
    "notes",
}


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
        return [val]
    if isinstance(val, list) and all(isinstance(x, str) for x in val):
        return list(val)
    return []


def validate_dc_ir_spec(ir: BoardIR, spec: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate dc_ir_spec.json strictly; return (normalized_rails, validation_errors)."""
    errors: list[str] = []
    if not isinstance(spec, dict):
        return [], [f"dc_ir_spec root must be a JSON object, got {type(spec).__name__}"]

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

    if "grid_mm" in spec and spec["grid_mm"] is not None:
        if not _is_finite_num(spec["grid_mm"]) or float(spec["grid_mm"]) <= 0:
            errors.append(f"Spec 'grid_mm' must be a finite positive number, got {spec['grid_mm']!r}")

    if "max_hotspot_w_per_mm2" in spec and spec["max_hotspot_w_per_mm2"] is not None:
        if not _is_finite_num(spec["max_hotspot_w_per_mm2"]) or float(spec["max_hotspot_w_per_mm2"]) <= 0:
            errors.append(f"Spec 'max_hotspot_w_per_mm2' must be > 0, got {spec['max_hotspot_w_per_mm2']!r}")

    # Stackup thickness check: NEVER silently fake 1 oz copper!
    missing_cu = [l.name for l in ir.copper_layers if l.copper_thickness_mm is None or l.copper_thickness_mm <= 0]
    if missing_cu:
        errors.append(
            f"Missing copper thickness in PCB stackup for layers {missing_cu} "
            f"(stackup_provenance='{ir.stackup_provenance}'). Provide explicit stackup in PCB or stackup_override."
        )

    raw_rails: list[dict[str, Any]] = []
    if "rails" in spec:
        if not isinstance(spec["rails"], list) or len(spec["rails"]) == 0:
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
    else:
        raw_rails.append(
            {
                "name": spec.get("vdd_net") or "RAIL_0",
                "vrm_pos": spec.get("vrm_pos"),
                "vrm_gnd": spec.get("vrm_gnd"),
                "vdd_net": spec.get("vdd_net"),
                "gnd_net": spec.get("gnd_net"),
                "v_nom": spec.get("v_nom", 3.3),
                "loads": spec.get("loads"),
            }
        )

    norm_rails: list[dict[str, Any]] = []
    pad_index: dict[str, list[PadRecord]] = defaultdict(list)
    for p in ir.pads:
        pad_index[p.pad_id].append(p)

    for r_idx, r in enumerate(raw_rails):
        rname = str(r.get("name") or f"RAIL_{r_idx}")
        vrm_pos_ids = _normalize_pad_list(r.get("vrm_pos"))
        vrm_gnd_ids = _normalize_pad_list(r.get("vrm_gnd"))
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
            vp_ids = _normalize_pad_list(ld.get("vdd_pad"))
            gp_ids = _normalize_pad_list(ld.get("gnd_pad"))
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

        norm_rails.append(
            {
                "name": rname,
                "vrm_pos": vrm_pos_ids,
                "vrm_gnd": vrm_gnd_ids,
                "vdd_net": vdd_net,
                "gnd_net": gnd_net,
                "v_nom": float(v_nom),
                "loads": norm_loads,
                "ambient_temp_c": float(r.get("ambient_temp_c", spec.get("ambient_temp_c", DEFAULT_TEMP_C))),
                "max_via_current_a": float(
                    r.get("max_via_current_a", spec.get("max_via_current_a", DEFAULT_MAX_VIA_CURRENT_A))
                ),
                "grid_mm": r.get("grid_mm", spec.get("grid_mm", None)),
                "max_hotspot_w_per_mm2": r.get("max_hotspot_w_per_mm2", spec.get("max_hotspot_w_per_mm2", None)),
            }
        )

    mode = spec.get("operating_mode", "simultaneous")
    if mode not in ("simultaneous", "independent"):
        errors.append("operating_mode must be simultaneous or independent")
    if mode == "simultaneous":
        temperatures = {}
        for rail in norm_rails:
            temp = rail["ambient_temp_c"]
            if temperatures.setdefault(rail["gnd_net"], temp) != temp:
                errors.append(f"Conflicting temperatures for shared ground {rail['gnd_net']}")
    return norm_rails, errors


# ---------------------------------------------------------------------------
# Cut-Cell Finite-Volume 2D Sheet + Hollow Barrel Network Solver
# ---------------------------------------------------------------------------


@dataclass
class ComponentMesh:
    comp: CopperComponent
    h_mm: float
    x0: float
    y0: float
    nx: int
    ny: int
    cell_nodes: dict[tuple[int, int], list[int]]
    cut_pieces: dict[int, Polygon]
    electrode_nodes: set[int]
    # Global node id -> (cx_mm, cy_mm, area_mm2)
    node_coords: dict[int, tuple[float, float, float]]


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


def _mesh_component_cutcell(
    comp: CopperComponent,
    h_mm: float,
    g_sheet_s: float,
    next_node_id: int,
    edges_u: list[int],
    edges_v: list[int],
    edges_g: list[float],
    edge_meta: list[dict[str, Any]],
    electrodes: list[Polygon] | None = None,
) -> tuple[ComponentMesh, int]:
    """Build exact-face cut-cell FVM conductance graph for one CopperComponent (slit-safe!)."""
    # Use one coordinate lattice for clipping and shared faces. At a pad edge,
    # equivalent KiCad and grid coordinates can otherwise differ by one ULP.
    precision_mm = 1e-10
    poly = shapely.set_precision(comp.polygon, precision_mm)
    minx, miny, maxx, maxy = comp.bounds_mm
    nx = max(1, int(math.ceil((maxx - minx) / h_mm)))
    ny = max(1, int(math.ceil((maxy - miny) / h_mm)))
    # Adjust slightly so domain spans [minx, minx + nx*h] covering [minx, maxx]
    x0 = minx
    y0 = miny

    gx = np.round(x0 + np.arange(nx + 1) * h_mm, 10)
    gy = np.round(y0 + np.arange(ny + 1) * h_mm, 10)
    cells: dict[tuple[int, int], list[int]] = defaultdict(list)
    pieces: dict[int, Polygon] = {}
    coords: dict[int, tuple[float, float, float]] = {}
    electrode = shapely.set_precision(shapely.union_all(electrodes or []), precision_mm)
    electrode_nodes: set[int] = set()
    prepared = prep(poly)
    # Clip in tiles to bound the cost of intersecting a large perforated plane.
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
            if electrode.intersects(tile):
                full &= ~shapely.intersects(electrode, boxes)
            for x, y in zip(ix[full], iy[full]):
                cells[x, y].append(next_node_id)
                coords[next_node_id] = ((gx[x] + gx[x + 1]) / 2, (gy[y] + gy[y + 1]) / 2, h_mm**2)
                next_node_id += 1
            cut = ~full & shapely.intersects(local, boxes)
            for x, y, clipped in zip(ix[cut], iy[cut], shapely.intersection(local, boxes[cut])):
                # Fit equipotential contact boundaries, even inside a single grid cell.
                if electrode.intersects(clipped):
                    regions = ((clipped.intersection(electrode), True), (clipped.difference(electrode), False))
                else:
                    regions = ((clipped, False),)
                for region, is_electrode in regions:
                    for piece in _clean_polygons(region):
                        point = piece.centroid
                        if not piece.contains(point):
                            point = piece.representative_point()
                        cells[x, y].append(next_node_id)
                        coords[next_node_id] = (point.x, point.y, piece.area)
                        pieces[next_node_id] = piece
                        if is_electrode:
                            electrode_nodes.add(next_node_id)
                        next_node_id += 1

    def connect(u: int, v: int, interface: Any = None, axis: int | None = None) -> None:
        nonlocal next_node_id
        ux, uy, _ = coords[u]
        vx, vy, _ = coords[v]
        g = g_sheet_s
        if interface is not None:
            if interface.length <= 1e-6:
                return
            if (u in electrode_nodes) != (v in electrode_nodes):
                # The voltage boundary is on the electrode face. Only the free
                # copper between that face and its cell centre has sheet resistance.
                free = v if u in electrode_nodes else u
                distance = Point(coords[free][:2]).distance(interface)
            elif axis is None:
                distance = math.hypot(vx - ux, vy - uy)
            else:
                distance = abs(coords[u][axis] - coords[v][axis])
            if distance <= 0:
                return
            g *= interface.length / distance
        meta = {"kind": "sheet", "layer": comp.layer, "x": (ux + vx) / 2, "y": (uy + vy) / 2}
        if interface is not None and not prepared.covers(LineString([(ux, uy), (vx, vy)])):
            # Copper can turn a corner at the face. Represent that turn with a
            # zero-area face node and two series resistors of the same total R.
            face_line = max(shapely.get_parts(interface), key=lambda geom: geom.length)
            point = face_line.interpolate(0.5, normalized=True)
            mid = next_node_id
            next_node_id += 1
            coords[mid] = (point.x, point.y, 0.0)
            edges_u.extend((u, mid))
            edges_v.extend((mid, v))
            edges_g.extend((2 * g, 2 * g))
            edge_meta.extend(({**meta, "heat_node": u}, {**meta, "heat_node": v}))
        else:
            edges_u.append(u)
            edges_v.append(v)
            edges_g.append(g)
            edge_meta.append(meta)

    for (x, y), nodes in cells.items():
        for i, u in enumerate(nodes):
            for v in nodes[i + 1:]:
                # Contact and free subcells may share an internal interface.
                connect(u, v, pieces[u].intersection(pieces[v]))
        for dx, dy in ((1, 0), (0, 1)):
            neighbors = cells.get((x + dx, y + dy), ())
            for u in nodes:
                for v in neighbors:
                    # Two fully covered adjacent boxes contain their entire link.
                    if u not in pieces and v not in pieces:
                        connect(u, v)
                        continue
                    face = LineString([(gx[x + dx], gy[y + dy]), (gx[x + 1], gy[y + 1])])
                    for node in (u, v):
                        if node in pieces:
                            face = face.intersection(pieces[node])
                    connect(u, v, face, 0 if dx else 1)

    return ComponentMesh(comp, h_mm, x0, y0, nx, ny, cells, pieces, electrode_nodes, coords), next_node_id


def _nodes_overlapping_region(cmesh: ComponentMesh, region: Polygon, fallback_xy: tuple[float, float]) -> list[int]:
    """Select only cell pieces with positive physical contact area."""
    xmin, ymin, xmax, ymax = region.bounds
    h = cmesh.h_mm
    hits = []
    i0 = max(0, math.floor((xmin - cmesh.x0) / h) - 1)
    i1 = min(cmesh.nx, math.ceil((xmax - cmesh.x0) / h) + 1)
    j0 = max(0, math.floor((ymin - cmesh.y0) / h) - 1)
    j1 = min(cmesh.ny, math.ceil((ymax - cmesh.y0) / h) + 1)
    for x in range(i0, i1):
        for y in range(j0, j1):
            for node in cmesh.cell_nodes.get((x, y), ()):
                piece = cmesh.cut_pieces.get(node)
                if piece is None:
                    piece = shp_box(cmesh.x0 + x * h, cmesh.y0 + y * h,
                                    cmesh.x0 + (x + 1) * h, cmesh.y0 + (y + 1) * h)
                if piece.intersection(region).area > 0:
                    hits.append(node)
    return hits


def _solve_single_net_dc(
    ir: BoardIR,
    net_name: str,
    vrm_pad_ids: list[str],
    vrm_voltage_v: float,
    load_terminals: list[dict[str, Any]],  # [{"ref", "pad_ids", "inject_current_a"}] (+ into net, - out of net)
    *,
    rho_ohm_m: float,
    via_plating_mm: float,
    explicit_grid_mm: float | None,
    hotspot_patch_mm: float,
) -> dict[str, Any]:
    """Assemble and solve full multi-layer DC conduction network for one net (VDD or GND)."""
    layer_names = ir.copper_layer_names()
    layer_sheet_g: dict[str, float] = {}
    for linfo in ir.copper_layers:
        assert linfo.copper_thickness_mm is not None and linfo.copper_thickness_mm > 0
        layer_sheet_g[linfo.name] = (linfo.copper_thickness_mm * 1e-3) / rho_ohm_m

    # 1. Mesh every CopperComponent of net_name on every copper layer
    next_nid = 0
    edges_u: list[int] = []
    edges_v: list[int] = []
    edges_g: list[float] = []
    edge_meta: list[dict[str, Any]] = []
    comp_meshes: dict[str, ComponentMesh] = {}

    terminal_ids = set(vrm_pad_ids)
    for load in load_terminals:
        terminal_ids.update(load["pad_ids"])
    electrode_polys = defaultdict(list)
    for pad in ir.pads:
        if pad.pad_id in terminal_ids and pad.net == net_name:
            for cid in pad.component_ids.values():
                if pad.polygon is None:
                    raise ValueError(f"Missing terminal copper polygon for {pad.pad_id}")
                electrode_polys[cid].append(pad.polygon)

    for lyr in layer_names:
        g_sq = layer_sheet_g[lyr]
        for comp in ir.conductors.get(lyr, {}).get(net_name, []):
            h_mm = _choose_component_pitch_mm(ir, comp, explicit_grid_mm)
            cmesh, next_nid = _mesh_component_cutcell(
                comp, h_mm, g_sq, next_nid, edges_u, edges_v, edges_g, edge_meta, electrode_polys[comp.component_id]
            )
            comp_meshes[comp.component_id] = cmesh

    # High contact conductance scaling (equipotential pad/via interface without ill-conditioning)
    ref_g_sq = max(layer_sheet_g.values()) if layer_sheet_g else 2000.0
    tie_total_g = ref_g_sq * 1.0e5

    # 2. Couple layers via hollow plated via barrels AND plated through-hole pad barrels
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
                edges_u.append(v_nid)
                edges_v.append(hn)
                edges_g.append(g_per)
                edge_meta.append({"kind": "via_tie", "layer": lyr, "x": x_mm, "y": y_mm})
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
            edge_meta.append({"kind": "barrel", "layer": f"{la}->{lb}", "x": x_mm, "y": y_mm})
            via_barrel_edges.append(
                {
                    "barrel_id": barrel_id,
                    "kind": kind,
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

    # 3. Create VRM terminal node & load terminal nodes tied over exact pad areas
    pad_lookup: dict[str, list[PadRecord]] = defaultdict(list)
    for p in ir.pads:
        pad_lookup[p.pad_id].append(p)

    def _tie_terminal(pad_ids: list[str], term_label: str) -> tuple[int, list[int]]:
        nonlocal next_nid
        t_nid = next_nid
        next_nid += 1
        tied_sheet_nodes: list[int] = []
        for pid in pad_ids:
            for p in pad_lookup.get(pid, []):
                for lyr, cid in p.component_ids.items():
                    cmesh = comp_meshes.get(cid)
                    if cmesh is None:
                        continue
                    hits = _nodes_overlapping_region(cmesh, p.polygon, p.center_mm)
                    tied_sheet_nodes.extend(n for n in hits if n in cmesh.electrode_nodes)
        # Deduplicate preserving order
        tied_sheet_nodes = list(dict.fromkeys(tied_sheet_nodes))
        if tied_sheet_nodes:
            g_per = tie_total_g / float(len(tied_sheet_nodes))
            for sn in tied_sheet_nodes:
                edges_u.append(t_nid)
                edges_v.append(sn)
                edges_g.append(g_per)
                edge_meta.append({"kind": "term_tie", "layer": term_label, "x": 0.0, "y": 0.0})
        return t_nid, tied_sheet_nodes

    vrm_nid, vrm_sheet_nodes = _tie_terminal(vrm_pad_ids, "VRM")
    load_term_nodes = {}
    for lt in load_terminals:
        lnid, lsnodes = _tie_terminal(lt["pad_ids"], lt["ref"])
        key = lt.get("key", lt["ref"])
        if key in load_term_nodes:
            raise ValueError(f"Duplicate load terminal key: {key}")
        load_term_nodes[key] = {
            "nid": lnid,
            "sheet_nodes": lsnodes,
            "inject_current_a": float(lt["inject_current_a"]),
        }

    total_nodes = next_nid

    # 4. Graph reachability from VRM terminal node (detects open circuits cleanly!)
    adj: dict[int, list[int]] = defaultdict(list)
    for u, v in zip(edges_u, edges_v):
        adj[u].append(v)
        adj[v].append(u)

    reachable: set[int] = set()
    if vrm_sheet_nodes:
        q = deque([vrm_nid])
        reachable.add(vrm_nid)
        while q:
            cur = q.popleft()
            for nxt in adj.get(cur, ()):
                if nxt not in reachable:
                    reachable.add(nxt)
                    q.append(nxt)

    disconnected_loads = []
    connected_loads = []
    for ref, info in load_term_nodes.items():
        if info["nid"] in reachable and len(info["sheet_nodes"]) > 0:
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
            "active_nodes": len(reachable),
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

    # 5. Assemble sparse SPD nodal conductance matrix strictly on the VRM-connected component
    #    Map global node -> reduced index (excluding Dirichlet VRM node)
    free_nodes = sorted(n for n in reachable if n != vrm_nid)
    n_free = len(free_nodes)
    g2r = {gn: idx for idx, gn in enumerate(free_nodes)}

    rows: list[int] = []
    cols: list[int] = []
    vals: list[float] = []
    rhs = np.zeros(n_free, dtype=np.float64)

    # Current injections at connected load terminal nodes
    for ref in connected_loads:
        info = load_term_nodes[ref]
        r_idx = g2r[info["nid"]]
        rhs[r_idx] += info["inject_current_a"]

    # Every requested ampere must be assembled or attributed to a reported open.
    requested = math.fsum(lt["inject_current_a"] for lt in load_terminals)
    unserved = math.fsum(load_term_nodes[key]["inject_current_a"] for key in disconnected_loads)
    if not math.isclose(float(rhs.sum()) + unserved, requested, rel_tol=1e-12, abs_tol=1e-15):
        raise ValueError(f"Requested and assembled currents disagree on {net_name}")

    # Solve in shifted potential u = V - vrm_voltage_v (so u_vrm = 0.0 exactly).
    # This eliminates floating-point cancellation on high-voltage rails (e.g. 12V/48V)
    # when computing millivolt drops, KCL currents, and Tellegen power balance.
    vrm_incident_edges: list[tuple[int, float]] = []
    for u, v, g in zip(edges_u, edges_v, edges_g):
        if u not in reachable or v not in reachable:
            continue
        if u == vrm_nid and v != vrm_nid:
            rv = g2r[v]
            rows.append(rv)
            cols.append(rv)
            vals.append(g)
            vrm_incident_edges.append((v, g))
        elif v == vrm_nid and u != vrm_nid:
            ru = g2r[u]
            rows.append(ru)
            cols.append(ru)
            vals.append(g)
            vrm_incident_edges.append((u, g))
        elif u != vrm_nid and v != vrm_nid:
            ru, rv = g2r[u], g2r[v]
            rows.extend((ru, rv, ru, rv))
            cols.extend((ru, rv, rv, ru))
            vals.extend((g, g, -g, -g))

    A = sp.coo_matrix((vals, (rows, cols)), shape=(n_free, n_free), dtype=np.float64).tocsc()
    lu = spla.splu(A)
    u_free = lu.solve(rhs)

    if not np.all(np.isfinite(u_free)):
        raise RuntimeError(f"Non-finite nodal voltage encountered when solving DC network '{net_name}'")

    # Shifted potential U (relative to VRM) and absolute voltage V = vrm_voltage_v + U
    U: dict[int, float] = {vrm_nid: 0.0}
    V: dict[int, float] = {vrm_nid: vrm_voltage_v}
    for gn, idx in g2r.items():
        ug = float(u_free[idx])
        U[gn] = ug
        V[gn] = vrm_voltage_v + ug

    # 6. Exact KCL conservation check at VRM node
    #    Current leaving VRM into network: I_vrm = sum(g * (0 - U_nbr))
    #    By KCL, I_vrm + sum(inject_current_a) == 0 -> I_vrm == -total_load_inj
    i_vrm_out = sum(g * (-U[nbr]) for nbr, g in vrm_incident_edges)
    expected_i_vrm_out = -(requested - unserved)
    i_scale = max(abs(expected_i_vrm_out), 1e-12)
    kcl_err_rel = abs(i_vrm_out - expected_i_vrm_out) / i_scale

    # 7. Exact Tellegen power balance + per-via currents + sheet loss map
    #    In shifted potential (u_vrm = 0): P_supplied = sum(U_load * I_load_inj)
    p_supplied = 0.0
    load_voltages = {}
    for ref in connected_loads:
        info = load_term_nodes[ref]
        load_voltages[ref] = V[info["nid"]]
        p_supplied += U[info["nid"]] * info["inject_current_a"]

    p_dissipated_total = 0.0
    p_dissipated_sheet = 0.0
    p_dissipated_barrels = 0.0
    node_power_w: dict[int, float] = defaultdict(float)

    for u, v, g, meta in zip(edges_u, edges_v, edges_g, edge_meta):
        if u not in U or v not in U:
            continue
        dv = U[u] - U[v]
        pe = g * dv * dv
        p_dissipated_total += pe
        if meta["kind"] == "sheet":
            p_dissipated_sheet += pe
            if "heat_node" in meta:
                node_power_w[meta["heat_node"]] += pe
            else:
                node_power_w[u] += 0.5 * pe
                node_power_w[v] += 0.5 * pe
        elif meta["kind"] == "barrel":
            p_dissipated_barrels += pe

    p_scale = max(abs(p_supplied), 1e-15)
    power_err_rel = abs(p_supplied - p_dissipated_total) / p_scale

    # Aggregate barrel currents per via/PTH
    barrel_summary: dict[str, dict[str, Any]] = {}
    for vb in via_barrel_edges:
        if vb["u"] not in U or vb["v"] not in U:
            continue
        dv = U[vb["u"]] - U[vb["v"]]
        curr_a = abs(vb["g_s"] * dv)
        loss_w = vb["g_s"] * dv * dv
        bid = vb["barrel_id"]
        if bid not in barrel_summary or curr_a > barrel_summary[bid]["current_a"]:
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
                "loss_mw": round(loss_w * 1e3, 6),
            }

    via_currents = sorted(barrel_summary.values(), key=lambda x: x["current_a"], reverse=True)
    max_via_i = via_currents[0]["current_a"] if via_currents else 0.0

    # 8. Physical patch-averaged hotspot power density (default 0.5 x 0.5 mm patch)
    best_density = 0.0
    best_loc: list[float] | None = None
    best_layer: str | None = None

    for cmesh in comp_meshes.values():
        p_grid = np.zeros((cmesh.nx, cmesh.ny), dtype=np.float64)
        a_grid = np.zeros((cmesh.nx, cmesh.ny), dtype=np.float64)
        has_p = False
        for (ix, iy), nodes in cmesh.cell_nodes.items():
            pw = sum(node_power_w.get(n, 0.0) for n in nodes)
            a_grid[ix, iy] = sum(cmesh.node_coords[n][2] for n in nodes)
            if pw > 0:
                p_grid[ix, iy] = pw
                has_p = True
        if not has_p:
            continue
        # Sliding window of size k x k covering physical hotspot_patch_mm x hotspot_patch_mm
        k = max(1, int(round(hotspot_patch_mm / cmesh.h_mm)))
        kx = min(k, cmesh.nx)
        ky = min(k, cmesh.ny)
        # 2D prefix sums for O(nx * ny) exact box averaging
        ps_p = np.pad(p_grid, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
        ps_a = np.pad(a_grid, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
        win_p = ps_p[kx:, ky:] - ps_p[:-kx, ky:] - ps_p[kx:, :-ky] + ps_p[:-kx, :-ky]
        win_a = ps_a[kx:, ky:] - ps_a[:-kx, ky:] - ps_a[kx:, :-ky] + ps_a[:-kx, :-ky]
        # Normalize by patch physical area (or max(win_a, 0.25 * patch_area)) to avoid sliver blowup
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
        "active_nodes": len(reachable),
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
# Top-Level DC-IR Audit Orchestrator
# ---------------------------------------------------------------------------


def run_dc_ir_audit(ir: BoardIR, spec: dict[str, Any]) -> dict[str, Any]:
    """Execute full VDD + GND real-copper DC IR-drop & via current audit."""
    t0 = time.perf_counter()
    if _has_example_template_flag(spec):
        msg = "Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'."
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "VALIDATION_INCOMPLETE",
            "reason": "EXAMPLE_SPEC_UNMODIFIED",
            "code": "EXAMPLE_SPEC_UNMODIFIED",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "error": msg,
            "input_hashes": {"pcb_sha256": ir.source_sha256},
            "expected_scope": {"rails": 0},
            "executed_scope": {"rails": 0},
            "findings": [{"code": "EXAMPLE_SPEC_UNMODIFIED", "detail": msg}],
            "artifacts": {},
            "wall_s": round(time.perf_counter() - t0, 4),
            "peak_rss_bytes": peak_rss_bytes(),
        }
    rails, val_errors = validate_dc_ir_spec(ir, spec)
    if val_errors:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_VALIDATION_INCOMPLETE,
            "input_hashes": {"pcb_sha256": ir.source_sha256},
            "solver_version": {
                "dc_ir_gate": SCHEMA_VERSION,
                "em_geometry_ir": SCHEMA_VERSION,
                "scipy": scipy.__version__,
                "numpy": np.__version__,
            },
            "expected_scope": {"rails": len(rails)},
            "executed_scope": {"rails": 0},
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
    ground_groups = defaultdict(list)
    for i, rail in enumerate(rails):
        group = rail["gnd_net"] if simultaneous else i
        ground_groups[group].append(rail)
    grounds = {}
    ground_clamp_meta: dict[Any, dict[str, Any]] = {}
    for group, members in ground_groups.items():
        terms = [{"key": ld["key"], "ref": ld["ref"], "pad_ids": ld["gnd_pads"],
                  "inject_current_a": ld["current_a"]} for rail in members for ld in rail["loads"]]
        # Single-reference shared GND clamp: clamp ONLY the primary (first) rail's vrm_gnd
        # per unique gnd_net so distant VRM GND pins do NOT artificially short the return plane!
        primary_rail = members[0]
        primary_sources = list(dict.fromkeys(primary_rail["vrm_gnd"]))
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
        grounds[group] = _solve_single_net_dc(
            ir, members[0]["gnd_net"], primary_sources, 0.0, terms,
            rho_ohm_m=copper_resistivity_ohm_m(members[0]["ambient_temp_c"], rho_20, alpha_k),
            via_plating_mm=via_plating, explicit_grid_mm=min(grids, default=None),
            hotspot_patch_mm=hotspot_patch_mm,
        )

    for i, rail in enumerate(rails):
        temp_c = float(rail["ambient_temp_c"])
        rho_t = copper_resistivity_ohm_m(temp_c=temp_c, rho_20c=rho_20, alpha_per_k=alpha_k)
        v_nom = float(rail["v_nom"])
        max_via_i_limit = float(rail["max_via_current_a"])
        grid_mm = rail["grid_mm"]
        max_hotspot_lim = rail["max_hotspot_w_per_mm2"]

        vdd_terms = [
            {"key": ld["key"], "ref": ld["ref"], "pad_ids": ld["vdd_pads"], "inject_current_a": -ld["current_a"]}
            for ld in rail["loads"]
        ]
        res_vdd = _solve_single_net_dc(
            ir,
            rail["vdd_net"],
            rail["vrm_pos"],
            v_nom,
            vdd_terms,
            rho_ohm_m=rho_t,
            via_plating_mm=via_plating,
            explicit_grid_mm=grid_mm,
            hotspot_patch_mm=hotspot_patch_mm,
        )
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

        # Via current overload check across both VDD & GND networks
        all_via_currents = sorted(
            res_vdd["via_currents"] + res_gnd["via_currents"],
            key=lambda x: x["current_a"],
            reverse=True,
        )
        via_violations = [vc for vc in all_via_currents if vc["current_a"] > max_via_i_limit + 1e-9]
        for vv in via_violations:
            codes.append(EXIT_DESIGN_VIOLATION)
            findings.append(
                {
                    "code": "DC_IR_VIA_OVERCURRENT",
                    "severity": "error",
                    "rail": rail["name"],
                    "via_id": vv["via_id"],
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
                "max_via_current_a": round(all_via_currents[0]["current_a"], 6) if all_via_currents else 0.0,
                "via_current_limit_a": max_via_i_limit,
                "via_current_violations": via_violations,
                "top_vias": all_via_currents[:10],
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

    # Aggregate top 5 highest-current vias across all rails for quick reinforcement targeting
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
    top_via_currents = sorted(via_peak_map.values(), key=lambda x: x["current_a"], reverse=True)[:5]

    exit_code = combine_exit_codes(codes)
    return {
        "schema_version": SCHEMA_VERSION,
        "status": EXIT_STATUS_NAMES[exit_code],
        "exit_code": exit_code,
        "input_hashes": {"pcb_sha256": ir.source_sha256},
        "solver_version": {
            "dc_ir_gate": SCHEMA_VERSION,
            "em_geometry_ir": SCHEMA_VERSION,
            "scipy": scipy.__version__,
            "numpy": np.__version__,
            "shapely": shapely.__version__,
        },
        "expected_scope": {"rails": [r["name"] for r in rails]},
        "executed_scope": {
            "rails": [r["name"] for r in rail_reports],
            "total_loads": sum(len(r["loads"]) for r in rail_reports),
        },
        "summary": {
            "finding_count": len(findings),
            "rail_count": len(rail_reports),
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

    exit_code = EXIT_PASS if all_ok else EXIT_VALIDATION_INCOMPLETE
    return {
        "schema_version": SCHEMA_VERSION,
        "status": EXIT_STATUS_NAMES[exit_code],
        "exit_code": exit_code,
        "mode": "self_test",
        "solver_version": {
            "dc_ir_gate": SCHEMA_VERSION,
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
    parser = argparse.ArgumentParser(description="Real-Copper Multi-Layer DC IR-Drop & Via Current Gate (v6.1.0)")
    parser.add_argument("--pcb", type=Path, help="Input KiCad 9/10 .kicad_pcb file")
    parser.add_argument("--ir", type=Path, help="Pre-extracted em_geometry_ir JSON file")
    parser.add_argument("--spec", type=Path, help="DC IR specification JSON (dc_ir_spec.json)")
    parser.add_argument("--out", type=Path, help="Optional output JSON report path")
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

    if not args.spec or not args.spec.is_file():
        return _emit_and_return(
            {
                "schema_version": SCHEMA_VERSION,
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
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
                "schema_version": SCHEMA_VERSION,
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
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
                "schema_version": SCHEMA_VERSION,
                "status": "VALIDATION_INCOMPLETE",
                "reason": "EXAMPLE_SPEC_UNMODIFIED",
                "code": "EXAMPLE_SPEC_UNMODIFIED",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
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
                "schema_version": SCHEMA_VERSION,
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_VALIDATION_INCOMPLETE,
                "spec_sha256": spec_sha,
                "error": "Provide either --pcb <board.kicad_pcb> or --ir <ir.json>",
                "wall_s": round(time.perf_counter() - t0, 4),
                "peak_rss_bytes": peak_rss_bytes(),
            },
            EXIT_VALIDATION_INCOMPLETE,
        )

    stackup_override = spec.get("stackup_override") if isinstance(spec, dict) else None
    ir = load_board_ir(args.ir) if args.ir else extract_board_ir(args.pcb, stackup_override=stackup_override)
    res = run_dc_ir_audit(ir, spec)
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
                    "schema_version": SCHEMA_VERSION,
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

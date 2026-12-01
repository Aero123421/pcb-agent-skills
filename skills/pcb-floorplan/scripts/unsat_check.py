#!/usr/bin/env python3
"""Deterministic CP-SAT feasibility checker with sufficient UNSAT conflict core & density pre-gate (v3).

Key v3 anti-fail-open hardening:
- Conservative integer rounding (ceil for half-dimensions & clearances so 0.25mm never shrinks to 0.20mm).
- Physical body non-overlap is ALWAYS enforced even inside the same rigid_block (blocks same-coordinate
  physical collisions while allowing controlled intra-block clearance >= 0.0mm).
- Single-sided courtyard utilization pre-gate: warns at > 0.70 usable area, early exits 3 at > 0.85.
- Rejects unknown component references in groups / rigid_blocks with exit 4 (VALIDATION_INCOMPLETE).
- Reports `sufficient_conflict_core` accurately (per OR-Tools CP-SAT SufficientAssumptionsForInfeasibility).

Semantic exit codes:
    0 = SAT (feasible placement coordinates returned)
    1 = TOOL_MISSING_FAIL_CLOSED (ortools unavailable and --fallback-basic not set)
    3 = DESIGN_VIOLATION (UNSAT or single-side courtyard area overflow > 85%)
    4 = VALIDATION_INCOMPLETE (invalid spec, unknown ref, solver timeout, or incomplete fallback)
"""

from __future__ import annotations

import argparse
import json
import math
import sys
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


def _load_ortools():
    try:
        from ortools.sat.python import cp_model  # type: ignore

        return cp_model
    except ImportError:
        return None


def check_courtyard_utilization(spec: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Compute per-layer courtyard area utilization against usable board area."""
    board = spec["board"]
    bw = float(board["width_mm"])
    bh = float(board["height_mm"])
    edge_margin = float(board.get("edge_keepout_mm", 0.0))
    usable_base = max(0.0, (bw - 2.0 * edge_margin) * (bh - 2.0 * edge_margin))

    keepout_area_by_layer: dict[str, float] = {}
    for ko in spec.get("keepouts", []):
        ka = float(ko["width_mm"]) * float(ko["height_mm"])
        for lay in ko.get("layers", ["F.Cu", "B.Cu"]):
            keepout_area_by_layer[str(lay)] = keepout_area_by_layer.get(str(lay), 0.0) + ka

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
        usable = max(1e-6, usable_base - keepout_area_by_layer.get(lay, 0.0))
        ratio = used / usable
        report[lay] = {
            "courtyard_area_mm2": round(used, 2),
            "usable_area_mm2": round(usable, 2),
            "utilization": round(ratio, 4),
        }
        if ratio > 0.85:
            overflow = True
            warnings.append(f"Layer {lay} courtyard utilization {ratio:.1%} exceeds 85% hard single-side feasibility gate.")
        elif ratio > 0.70:
            warnings.append(f"Layer {lay} courtyard utilization {ratio:.1%} exceeds 70% high-congestion threshold.")

    return not overflow, {"by_layer": report, "warnings": warnings}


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

    comp_refs = {str(c["ref"]) for c in comps}
    # Validate all referenced refs exist (no silent ignoring of typos!)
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
    default_clr_mm = float(spec.get("default_clearance_mm", 0.0))

    margin = max(bw, bh, _mm_to_units_ceil(100.0, scale)) * 2
    min_x, max_x = ox - margin, ox + bw + margin
    min_y, max_y = oy - margin, oy + bh + margin

    model = cp_model.CpModel()
    assumption_meta: dict[int, dict[str, str]] = {}

    def new_assumption(cid: str, reason: str):
        lit = model.NewBoolVar(f"a__{cid}")
        model.AddAssumption(lit)
        assumption_meta[lit.Index()] = {"id": cid, "reason": reason}
        return lit

    x_vars: dict[str, Any] = {}
    y_vars: dict[str, Any] = {}
    half_w: dict[str, int] = {}
    half_h: dict[str, int] = {}

    for c in comps:
        ref = str(c["ref"])
        # Conservative CEIL rounding on half-dimensions so bodies NEVER shrink on coarse grids!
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
        model.Add(x_vars[ref] - hw >= ox).OnlyEnforceIf(a_bounds)
        model.Add(x_vars[ref] + hw <= ox + bw).OnlyEnforceIf(a_bounds)
        model.Add(y_vars[ref] - hh >= oy).OnlyEnforceIf(a_bounds)
        model.Add(y_vars[ref] + hh <= oy + bh).OnlyEnforceIf(a_bounds)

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
            if layer not in ko_layers:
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

    # Map intra-rigid_block pairs to their explicit internal clearance (minimum 0.0mm physical non-overlap!)
    intra_block_clr: dict[tuple[str, str], float] = {}
    for blk in spec.get("rigid_blocks", []):
        int_clr = max(0.0, float(blk.get("internal_clearance_mm", 0.0)))
        block_refs = [str(blk["anchor"])] + [str(m["ref"]) for m in blk.get("members", [])]
        for i in range(len(block_refs)):
            for j in range(i + 1, len(block_refs)):
                a, b = sorted((block_refs[i], block_refs[j]))
                intra_block_clr[(a, b)] = int_clr

    # Pairwise non-overlap ALWAYS enforced (including inside rigid_blocks with physical clr >= 0.0!)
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

    # Proximity group constraints (L1 Manhattan bound explicitly named)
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

    # Rigid subcircuit block offsets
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

    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = float(timeout_s)
    solver.parameters.random_seed = 42

    status = solver.Solve(model)
    if status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        placements = [
            {
                "ref": str(c["ref"]),
                "layer": str(c.get("layer", "F.Cu")),
                "x_mm": _units_to_mm(solver.Value(x_vars[str(c["ref"])]), scale),
                "y_mm": _units_to_mm(solver.Value(y_vars[str(c["ref"])]), scale),
            }
            for c in comps
        ]
        return EXIT_SAT, {
            "status": "SAT",
            "solver": "ortools_cpsat",
            "grid_mm": grid_mm,
            "wall_time_s": round(solver.WallTime(), 4),
            "density": density_info,
            "placements": placements,
        }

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
            "wall_time_s": round(solver.WallTime(), 4),
            "density": density_info,
            "sufficient_conflict_core": core,
            "conflict_core": core,
        }

    return EXIT_INCOMPLETE, {
        "status": "VALIDATION_INCOMPLETE",
        "solver": "ortools_cpsat",
        "solver_status": solver.StatusName(status),
    }


def run_self_test() -> int:
    # 1. Valid tight non-overlapping rigid block (3.0 + 2.7)/2 = 2.85 <= 3.2 -> SAT
    sat_spec = {
        "board": {"width_mm": 50.0, "height_mm": 30.0},
        "default_clearance_mm": 0.5,
        "components": [
            {"ref": "J1", "width_mm": 8.0, "height_mm": 6.0, "fixed": True, "x_mm": 4.0, "y_mm": 15.0},
            {"ref": "U1", "width_mm": 3.0, "height_mm": 3.0},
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

    rc_sat, out_sat = solve_feasibility(sat_spec)
    rc_bad_blk, out_bad_blk = solve_feasibility(bad_rigid_spec)
    rc_ovf, out_ovf = solve_feasibility(overflow_spec)
    ok = (
        rc_sat == EXIT_SAT
        and rc_bad_blk == EXIT_UNSAT
        and any("overlap:U1:U2" in c["id"] for c in out_bad_blk.get("sufficient_conflict_core", []))
        and rc_ovf == EXIT_UNSAT
        and out_ovf.get("status") == "SINGLE_SIDE_AREA_OVERFLOW"
    )
    print(
        json.dumps(
            {
                "self_test": "PASS" if ok else "FAIL",
                "sat_tight_rigid_rc": rc_sat,
                "same_coord_rigid_overlap_rc": rc_bad_blk,
                "courtyard_overflow_rc": rc_ovf,
            },
            indent=2,
        )
    )
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="OR-Tools CP-SAT feasibility, UNSAT core & courtyard density gate (v3).")
    parser.add_argument("--input", type=Path, help="Path to intent.json constraint file")
    parser.add_argument("--grid-mm", type=float, default=0.1, help="Discretization grid in mm (default: 0.1)")
    parser.add_argument("--timeout", type=float, default=15.0, help="Solver timeout in seconds")
    parser.add_argument("--self-test", action="store_true", help="Run built-in SAT/UNSAT/overflow self-tests")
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
    print(json.dumps(result, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

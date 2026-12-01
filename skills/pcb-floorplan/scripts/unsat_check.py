#!/usr/bin/env python3
"""Deterministic CP-SAT pure feasibility checker with minimal UNSAT conflict core extraction.

Neuro-symbolic PCB floorplan gate:
- Pure feasibility model (NO objective function)
- num_search_workers = 1 (required for SufficientAssumptionsForInfeasibility)
- Every geometric/relational constraint carries a named Boolean assumption literal
- Outputs pure JSON to stdout with semantic exit codes:
    0 = SAT (feasible placement coordinates returned)
    1 = TOOL_MISSING_FAIL_CLOSED (ortools unavailable and --fallback-basic not set)
    3 = UNSAT (infeasible; conflict_core lists minimal conflicting constraint IDs)
    4 = VALIDATION_INCOMPLETE (timeout / unknown / incomplete fallback)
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


def _mm_to_units(val_mm: float, scale: int) -> int:
    return int(round(val_mm * scale))


def _units_to_mm(val_u: int, scale: int) -> float:
    return round(val_u / scale, 4)


def _load_ortools():
    try:
        from ortools.sat.python import cp_model  # type: ignore

        return cp_model
    except ImportError:
        return None


def _basic_fallback_check(spec: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Lightweight deterministic fallback when OR-Tools is unavailable.

    Only checks explicit/fixed conflicts, single-part bounds, rigid-block fixed conflicts,
    and area packing lower bound. Cannot prove full 2D non-overlap SAT for free parts,
    so non-UNSAT results exit with EXIT_INCOMPLETE (4) to remain fail-closed.
    """
    board = spec["board"]
    ox = float(board.get("origin_x_mm", 0.0))
    oy = float(board.get("origin_y_mm", 0.0))
    bw = float(board["width_mm"])
    bh = float(board["height_mm"])
    default_clr = float(spec.get("default_clearance_mm", 0.0))
    comps = {c["ref"]: c for c in spec.get("components", [])}
    keepouts = spec.get("keepouts", [])

    conflicts: list[dict[str, str]] = []

    # 1. Board area packing check per layer
    area_by_layer: dict[str, float] = {}
    for ref, c in comps.items():
        w = float(c["width_mm"])
        h = float(c["height_mm"])
        layer = str(c.get("layer", "F.Cu"))
        area_by_layer[layer] = area_by_layer.get(layer, 0.0) + w * h
        if w > bw or h > bh:
            conflicts.append(
                {
                    "id": f"bounds:{ref}",
                    "reason": f"{ref} ({w}x{h}mm) exceeds board ({bw}x{bh}mm)",
                }
            )
        if c.get("fixed"):
            x = float(c["x_mm"])
            y = float(c["y_mm"])
            if (
                x - w / 2 < ox - 1e-6
                or x + w / 2 > ox + bw + 1e-6
                or y - h / 2 < oy - 1e-6
                or y + h / 2 > oy + bh + 1e-6
            ):
                conflicts.append(
                    {
                        "id": f"fixed:{ref}",
                        "reason": f"Fixed {ref} at ({x},{y}) violates board bounds",
                    }
                )
                conflicts.append(
                    {
                        "id": f"bounds:{ref}",
                        "reason": f"{ref} must stay within board [{ox},{ox+bw}]x[{oy},{oy+bh}]",
                    }
                )
            for ko in keepouts:
                ko_layers = ko.get("layers", [layer])
                if layer not in ko_layers:
                    continue
                kx0 = float(ko["x_min_mm"])
                ky0 = float(ko["y_min_mm"])
                kx1 = kx0 + float(ko["width_mm"])
                ky1 = ky0 + float(ko["height_mm"])
                if not (
                    x + w / 2 <= kx0 + 1e-6
                    or x - w / 2 >= kx1 - 1e-6
                    or y + h / 2 <= ky0 + 1e-6
                    or y - h / 2 >= ky1 - 1e-6
                ):
                    conflicts.append(
                        {
                            "id": f"keepout:{ref}:{ko['id']}",
                            "reason": f"Fixed {ref} overlaps keepout {ko['id']}",
                        }
                    )

    for layer, used in area_by_layer.items():
        if used > bw * bh + 1e-6:
            conflicts.append(
                {
                    "id": f"area:{layer}",
                    "reason": f"Total component area {used:.2f}mm^2 exceeds board area {bw*bh:.2f}mm^2 on {layer}",
                }
            )

    # 2. Pairwise fixed overlap check
    refs = list(comps.keys())
    for i in range(len(refs)):
        c1 = comps[refs[i]]
        if not c1.get("fixed"):
            continue
        for j in range(i + 1, len(refs)):
            c2 = comps[refs[j]]
            if not c2.get("fixed"):
                continue
            if str(c1.get("layer", "F.Cu")) != str(c2.get("layer", "F.Cu")):
                continue
            clr = max(
                float(c1.get("clearance_mm", default_clr)),
                float(c2.get("clearance_mm", default_clr)),
            )
            dx = abs(float(c1["x_mm"]) - float(c2["x_mm"]))
            dy = abs(float(c1["y_mm"]) - float(c2["y_mm"]))
            min_dx = (float(c1["width_mm"]) + float(c2["width_mm"])) / 2.0 + clr
            min_dy = (float(c1["height_mm"]) + float(c2["height_mm"])) / 2.0 + clr
            if dx < min_dx - 1e-6 and dy < min_dy - 1e-6:
                conflicts.append(
                    {
                        "id": f"overlap:{refs[i]}:{refs[j]}",
                        "reason": f"Fixed components {refs[i]} and {refs[j]} overlap (clr={clr}mm)",
                    }
                )

    if conflicts:
        return EXIT_UNSAT, {
            "status": "UNSAT",
            "solver": "python_basic_fallback",
            "complete": False,
            "conflict_core": conflicts,
            "note": "Detected by basic fallback; install ortools for complete CP-SAT UNSAT core extraction.",
        }

    return EXIT_INCOMPLETE, {
        "status": "VALIDATION_INCOMPLETE",
        "solver": "python_basic_fallback",
        "complete": False,
        "conflict_core": [],
        "note": "No trivial fixed/area conflict found, but OR-Tools CP-SAT is required for full 2D feasibility proof.",
    }


def solve_feasibility(
    spec: dict[str, Any],
    grid_mm: float = 0.1,
    timeout_s: float = 15.0,
    allow_fallback: bool = False,
) -> tuple[int, dict[str, Any]]:
    cp_model = _load_ortools()
    if cp_model is None:
        if allow_fallback:
            return _basic_fallback_check(spec)
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "solver": "ortools_cpsat",
            "error": "ortools is not installed in the active Python environment. Use PCB_TOOLS_PYTHON or `uv run --with ortools` (or pass --fallback-basic for incomplete checks).",
        }

    scale = max(1, int(round(1.0 / grid_mm)))
    board = spec["board"]
    ox = _mm_to_units(float(board.get("origin_x_mm", 0.0)), scale)
    oy = _mm_to_units(float(board.get("origin_y_mm", 0.0)), scale)
    bw = _mm_to_units(float(board["width_mm"]), scale)
    bh = _mm_to_units(float(board["height_mm"]), scale)
    default_clr_mm = float(spec.get("default_clearance_mm", 0.0))

    # Give variables an expanded domain so fixed/bounds violations trigger clean UNSAT assumptions
    # rather than model-build domain errors.
    margin = max(bw, bh, _mm_to_units(100.0, scale)) * 2
    min_x, max_x = ox - margin, ox + bw + margin
    min_y, max_y = oy - margin, oy + bh + margin

    model = cp_model.CpModel()
    assumption_meta: dict[int, dict[str, str]] = {}

    def new_assumption(cid: str, reason: str):
        lit = model.NewBoolVar(f"a__{cid}")
        model.AddAssumption(lit)
        assumption_meta[lit.Index()] = {"id": cid, "reason": reason}
        return lit

    comps = spec.get("components", [])
    comp_map: dict[str, dict[str, Any]] = {}
    x_vars: dict[str, Any] = {}
    y_vars: dict[str, Any] = {}
    half_w: dict[str, int] = {}
    half_h: dict[str, int] = {}

    for c in comps:
        ref = str(c["ref"])
        comp_map[ref] = c
        hw = _mm_to_units(float(c["width_mm"]) / 2.0, scale)
        hh = _mm_to_units(float(c["height_mm"]) / 2.0, scale)
        half_w[ref] = hw
        half_h[ref] = hh
        x_vars[ref] = model.NewIntVar(min_x, max_x, f"x_{ref}")
        y_vars[ref] = model.NewIntVar(min_y, max_y, f"y_{ref}")

        # Board bounds constraint
        a_bounds = new_assumption(
            f"bounds:{ref}",
            f"{ref} ({c['width_mm']}x{c['height_mm']}mm) must lie inside board [{board.get('origin_x_mm', 0.0)},{board.get('origin_x_mm', 0.0)+board['width_mm']}]x[{board.get('origin_y_mm', 0.0)},{board.get('origin_y_mm', 0.0)+board['height_mm']}]mm",
        )
        model.Add(x_vars[ref] - hw >= ox).OnlyEnforceIf(a_bounds)
        model.Add(x_vars[ref] + hw <= ox + bw).OnlyEnforceIf(a_bounds)
        model.Add(y_vars[ref] - hh >= oy).OnlyEnforceIf(a_bounds)
        model.Add(y_vars[ref] + hh <= oy + bh).OnlyEnforceIf(a_bounds)

        # Fixed position constraint
        if c.get("fixed"):
            fx = _mm_to_units(float(c["x_mm"]), scale)
            fy = _mm_to_units(float(c["y_mm"]), scale)
            a_fix = new_assumption(
                f"fixed:{ref}",
                f"{ref} is locked at ({c['x_mm']}, {c['y_mm']}) mm",
            )
            model.Add(x_vars[ref] == fx).OnlyEnforceIf(a_fix)
            model.Add(y_vars[ref] == fy).OnlyEnforceIf(a_fix)

        # Board-edge affinity constraint
        edge = c.get("edge")
        if edge:
            em = _mm_to_units(float(c.get("edge_margin_mm", 0.0)), scale)
            a_edge = new_assumption(
                f"edge:{ref}:{edge}",
                f"{ref} must sit on {edge} edge (margin {c.get('edge_margin_mm', 0.0)} mm)",
            )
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
        kx0 = _mm_to_units(float(ko["x_min_mm"]), scale)
        ky0 = _mm_to_units(float(ko["y_min_mm"]), scale)
        kx1 = kx0 + _mm_to_units(float(ko["width_mm"]), scale)
        ky1 = ky0 + _mm_to_units(float(ko["height_mm"]), scale)
        ko_layers = set(ko.get("layers", ["F.Cu", "B.Cu"]))

        for c in comps:
            ref = str(c["ref"])
            layer = str(c.get("layer", "F.Cu"))
            if layer not in ko_layers:
                continue
            a_ko = new_assumption(
                f"keepout:{ref}:{kid}",
                f"{ref} ({layer}) must not enter keepout {kid}",
            )
            left = model.NewBoolVar(f"ko_l_{ref}_{kid}")
            right = model.NewBoolVar(f"ko_r_{ref}_{kid}")
            below = model.NewBoolVar(f"ko_b_{ref}_{kid}")
            above = model.NewBoolVar(f"ko_a_{ref}_{kid}")
            model.Add(x_vars[ref] + half_w[ref] <= kx0).OnlyEnforceIf(left)
            model.Add(x_vars[ref] - half_w[ref] >= kx1).OnlyEnforceIf(right)
            model.Add(y_vars[ref] + half_h[ref] <= ky0).OnlyEnforceIf(below)
            model.Add(y_vars[ref] - half_h[ref] >= ky1).OnlyEnforceIf(above)
            model.AddBoolOr([left, right, below, above]).OnlyEnforceIf(a_ko)

    # Collect unordered pairs belonging to the same rigid_block so tightly coupled subcircuits
    # (e.g., buck hot-loops) are not falsely rejected by global default_clearance_mm.
    same_rigid_block_pairs: set[tuple[str, str]] = set()
    for blk in spec.get("rigid_blocks", []):
        block_refs = [str(blk["anchor"])] + [str(m["ref"]) for m in blk.get("members", [])]
        for i in range(len(block_refs)):
            for j in range(i + 1, len(block_refs)):
                a, b = sorted((block_refs[i], block_refs[j]))
                same_rigid_block_pairs.add((a, b))

    # Pairwise non-overlap constraints (same layer, excluding intra-rigid_block pairs)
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
            if pair_key in same_rigid_block_pairs:
                continue
            clr_mm = max(
                float(comps[i].get("clearance_mm", default_clr_mm)),
                float(comps[j].get("clearance_mm", default_clr_mm)),
            )
            clr = _mm_to_units(clr_mm, scale)
            a_ov = new_assumption(
                f"overlap:{r1}:{r2}",
                f"{r1} and {r2} on {l1} must not overlap (clearance {clr_mm} mm)",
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

    # Proximity group constraints (L1 Manhattan bound for linear exactness)
    for grp in spec.get("groups", []):
        gid = str(grp["id"])
        members = [str(m) for m in grp.get("members", []) if str(m) in x_vars]
        max_d_mm = float(grp["max_center_dist_mm"])
        max_d = _mm_to_units(max_d_mm, scale)
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                r1, r2 = members[i], members[j]
                a_grp = new_assumption(
                    f"group_max_dist:{gid}:{r1}:{r2}",
                    f"Group {gid}: Manhattan center distance({r1}, {r2}) <= {max_d_mm} mm",
                )
                dx = model.NewIntVar(0, max_x - min_x, f"dx_{gid}_{r1}_{r2}")
                dy = model.NewIntVar(0, max_y - min_y, f"dy_{gid}_{r1}_{r2}")
                model.AddAbsEquality(dx, x_vars[r1] - x_vars[r2])
                model.AddAbsEquality(dy, y_vars[r1] - y_vars[r2])
                model.Add(dx + dy <= max_d).OnlyEnforceIf(a_grp)

    # Rigid subcircuit block offset constraints
    for blk in spec.get("rigid_blocks", []):
        bid = str(blk["id"])
        anchor = str(blk["anchor"])
        if anchor not in x_vars:
            continue
        for m in blk.get("members", []):
            ref = str(m["ref"])
            if ref not in x_vars:
                continue
            dx_u = _mm_to_units(float(m["dx_mm"]), scale)
            dy_u = _mm_to_units(float(m["dy_mm"]), scale)
            a_rig = new_assumption(
                f"rigid_offset:{bid}:{anchor}:{ref}",
                f"Rigid block {bid}: {ref} locked at offset ({m['dx_mm']}, {m['dy_mm']}) mm from {anchor}",
            )
            model.Add(x_vars[ref] == x_vars[anchor] + dx_u).OnlyEnforceIf(a_rig)
            model.Add(y_vars[ref] == y_vars[anchor] + dy_u).OnlyEnforceIf(a_rig)

    # Pure feasibility: NO objective function!
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1  # Mandatory for SufficientAssumptionsForInfeasibility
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
            "complete": True,
            "grid_mm": grid_mm,
            "wall_time_s": round(solver.WallTime(), 4),
            "placements": placements,
        }

    if status == cp_model.INFEASIBLE:
        core_indices = list(solver.SufficientAssumptionsForInfeasibility())
        conflict_core = [
            assumption_meta.get(idx, {"id": f"unknown:{idx}", "reason": "unknown assumption"})
            for idx in core_indices
        ]
        return EXIT_UNSAT, {
            "status": "UNSAT",
            "solver": "ortools_cpsat",
            "complete": True,
            "grid_mm": grid_mm,
            "wall_time_s": round(solver.WallTime(), 4),
            "conflict_core": conflict_core,
        }

    return EXIT_INCOMPLETE, {
        "status": "VALIDATION_INCOMPLETE",
        "solver": "ortools_cpsat",
        "complete": False,
        "solver_status": solver.StatusName(status),
        "wall_time_s": round(solver.WallTime(), 4),
    }


def run_self_test() -> int:
    sat_spec = {
        "board": {"width_mm": 50.0, "height_mm": 30.0},
        "default_clearance_mm": 0.5,
        "components": [
            {"ref": "J1", "width_mm": 8.0, "height_mm": 6.0, "fixed": True, "x_mm": 4.0, "y_mm": 15.0},
            {"ref": "U1", "width_mm": 10.0, "height_mm": 10.0},
            {"ref": "Y1", "width_mm": 3.2, "height_mm": 2.5},
            {"ref": "U13", "width_mm": 3.0, "height_mm": 3.0},
            {"ref": "C108", "width_mm": 2.7, "height_mm": 1.6},
        ],
        "keepouts": [
            {"id": "KO1", "x_min_mm": 40.0, "y_min_mm": 0.0, "width_mm": 10.0, "height_mm": 30.0}
        ],
        "groups": [{"id": "CLK", "members": ["U1", "Y1"], "max_center_dist_mm": 10.0}],
        # Tight 3.2mm buck hot-loop pitch (< 0.5*(3.0+2.7)+0.5=3.35mm) MUST pass via intra-block exemption
        "rigid_blocks": [
            {"id": "BUCK_HOT_LOOP", "anchor": "U13", "members": [{"ref": "C108", "dx_mm": 3.2, "dy_mm": 0.0}]}
        ],
    }
    unsat_spec = {
        "board": {"width_mm": 40.0, "height_mm": 30.0},
        "default_clearance_mm": 0.5,
        "components": [
            {"ref": "J1", "width_mm": 10.0, "height_mm": 10.0, "fixed": True, "x_mm": 10.0, "y_mm": 15.0},
            {"ref": "U1", "width_mm": 10.0, "height_mm": 10.0, "fixed": True, "x_mm": 15.0, "y_mm": 15.0},
            {"ref": "C1", "width_mm": 2.0, "height_mm": 1.0},
        ],
    }

    has_ortools = _load_ortools() is not None
    if has_ortools:
        rc_sat, out_sat = solve_feasibility(sat_spec)
        rc_unsat, out_unsat = solve_feasibility(unsat_spec)
        ok = (
            rc_sat == EXIT_SAT
            and rc_unsat == EXIT_UNSAT
            and any("overlap:J1:U1" in item["id"] for item in out_unsat.get("conflict_core", []))
        )
        print(
            json.dumps(
                {
                    "self_test": "PASS" if ok else "FAIL",
                    "ortools_available": True,
                    "sat_case": {"exit_code": rc_sat, "status": out_sat.get("status")},
                    "unsat_case": {
                        "exit_code": rc_unsat,
                        "status": out_unsat.get("status"),
                        "conflict_core": out_unsat.get("conflict_core", []),
                    },
                },
                indent=2,
            )
        )
        return 0 if ok else 1

    # Verify fail-closed behavior AND basic fallback when ortools is absent
    rc_closed, out_closed = solve_feasibility(sat_spec, allow_fallback=False)
    rc_fb_unsat, out_fb_unsat = solve_feasibility(unsat_spec, allow_fallback=True)
    ok = (
        rc_closed == EXIT_TOOL_MISSING
        and rc_fb_unsat == EXIT_UNSAT
        and any("overlap:J1:U1" in item["id"] for item in out_fb_unsat.get("conflict_core", []))
    )
    print(
        json.dumps(
            {
                "self_test": "PASS" if ok else "FAIL",
                "ortools_available": False,
                "fail_closed_case": {"exit_code": rc_closed, "status": out_closed.get("status")},
                "fallback_unsat_case": {
                    "exit_code": rc_fb_unsat,
                    "status": out_fb_unsat.get("status"),
                    "conflict_core": out_fb_unsat.get("conflict_core", []),
                },
            },
            indent=2,
        )
    )
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="OR-Tools CP-SAT pure feasibility & minimal UNSAT conflict core checker for PCB floorplans."
    )
    parser.add_argument("--input", type=Path, help="Path to intent.json constraint file")
    parser.add_argument("--grid-mm", type=float, default=0.1, help="Discretization grid in mm (default: 0.1)")
    parser.add_argument("--timeout", type=float, default=15.0, help="Solver timeout in seconds (default: 15.0)")
    parser.add_argument(
        "--fallback-basic",
        action="store_true",
        help="Allow incomplete pure-Python basic conflict check if ortools is missing (never reports SAT)",
    )
    parser.add_argument("--self-test", action="store_true", help="Run built-in SAT/UNSAT self-tests")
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

    rc, result = solve_feasibility(
        spec,
        grid_mm=args.grid_mm,
        timeout_s=args.timeout,
        allow_fallback=args.fallback_basic,
    )
    print(json.dumps(result, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

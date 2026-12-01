#!/usr/bin/env python3
"""Closed-form 2D Neumann Green's function PCB thermal surrogate.

Solves steady-state thin-plate heat spreading with top/bottom convection on a rectangular PCB:
    (-nabla^2 + m^2) dT = q'' / (k_eff * t),   m = sqrt(h_total / (k_eff * t))
using modified Bessel function K_0(m * r_eff) and the method of images for insulated (Neumann)
board edges. Automatically uses scipy.special.k0 when SciPy is installed, with an exact
Abramowitz & Stegun polynomial/asymptotic fallback (|err| < 1e-7) otherwise.

Outputs pure JSON with per-component delta-T, estimated temperatures, and hotspot grid.
Semantic exit codes:
    0 = PASS (all sources and board hotspots within thermal limits)
    3 = DESIGN_VIOLATION (one or more sources/hotspots exceed thermal limit)
    4 = VALIDATION_INCOMPLETE (invalid input)
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Callable


EXIT_PASS = 0
EXIT_VIOLATION = 3
EXIT_INCOMPLETE = 4

K_FR4_W_MK = 0.30
K_CU_W_MK = 385.0


def _bessel_i0_as(x: float) -> float:
    """Abramowitz & Stegun 9.8.1 / 9.8.2 polynomial approximation for I_0(x)."""
    ax = abs(x)
    if ax < 3.75:
        t = (ax / 3.75) ** 2
        return (
            1.0
            + t
            * (
                3.5156229
                + t
                * (
                    3.0899424
                    + t
                    * (
                        1.2067492
                        + t * (0.2659732 + t * (0.0360768 + t * 0.0045813))
                    )
                )
            )
        )
    t = 3.75 / ax
    return (math.exp(ax) / math.sqrt(ax)) * (
        0.39894228
        + t
        * (
            0.01328592
            + t
            * (
                0.00225319
                + t
                * (
                    -0.00157565
                    + t
                    * (
                        0.00916281
                        + t
                        * (
                            -0.02057706
                            + t
                            * (0.02635537 + t * (-0.01647633 + t * 0.00392377))
                        )
                    )
                )
            )
        )
    )


def _bessel_k0_as(x: float) -> float:
    """Abramowitz & Stegun 9.8.5 / 9.8.6 polynomial approximation for K_0(x), x > 0."""
    if x <= 0.0:
        raise ValueError("K_0(x) requires x > 0")
    if x > 700.0:
        return 0.0
    if x <= 2.0:
        t = (x / 2.0) ** 2
        return -math.log(x / 2.0) * _bessel_i0_as(x) + (
            -0.57721566
            + t
            * (
                0.42278420
                + t
                * (
                    0.23069756
                    + t
                    * (
                        0.03488590
                        + t * (0.00262698 + t * (0.00010750 + t * 0.00000740))
                    )
                )
            )
        )
    t = 2.0 / x
    return (math.exp(-x) / math.sqrt(x)) * (
        1.25331414
        + t
        * (
            -0.07832358
            + t
            * (
                0.02189568
                + t
                * (
                    -0.01062446
                    + t * (0.00587872 + t * (-0.00251540 + t * 0.00053208))
                )
            )
        )
    )


def _get_k0() -> tuple[Callable[[float], float], str]:
    try:
        from scipy.special import k0 as scipy_k0  # type: ignore

        return lambda v: float(scipy_k0(v)), "scipy.special.k0"
    except ImportError:
        return _bessel_k0_as, "abramowitz_stegun_fallback"


def compute_k_eff(board: dict[str, Any]) -> float:
    """Compute planar effective thermal conductivity k_eff [W/(m*K)] of an FR-4 + Cu stackup."""
    if "k_eff_W_mK" in board:
        return float(board["k_eff_W_mK"])
    t_total_m = float(board.get("thickness_mm", 1.6)) * 1e-3
    cu_layers = board.get(
        "copper_layers",
        [
            {"thickness_um": 35.0, "coverage": 0.4},
            {"thickness_um": 35.0, "coverage": 0.85},
            {"thickness_um": 35.0, "coverage": 0.65},
            {"thickness_um": 35.0, "coverage": 0.4},
        ],
    )
    k_cu = float(board.get("k_cu_W_mK", K_CU_W_MK))
    k_fr4 = float(board.get("k_fr4_W_mK", K_FR4_W_MK))
    cu_eff_thickness_m = 0.0
    cu_raw_thickness_m = 0.0
    for layer in cu_layers:
        t_cu = float(layer.get("thickness_um", 35.0)) * 1e-6
        cov = max(0.0, min(1.0, float(layer.get("coverage", 0.5))))
        cu_raw_thickness_m += t_cu
        cu_eff_thickness_m += t_cu * cov
    fr4_thickness_m = max(0.0, t_total_m - cu_raw_thickness_m)
    return (k_cu * cu_eff_thickness_m + k_fr4 * fr4_thickness_m) / t_total_m


def _image_coords_1d(coord: float, length: float, order: int) -> list[float]:
    """Neumann (adiabatic) boundary image positions for a 1D interval [0, length]."""
    imgs: list[float] = []
    for k in range(-order, order + 1):
        imgs.append(2.0 * k * length + coord)
        imgs.append(2.0 * k * length - coord)
    return imgs


def evaluate_thermal(spec: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    k0_fn, k0_backend = _get_k0()
    board = spec["board"]
    lx = float(board["width_mm"]) * 1e-3
    ly = float(board["height_mm"]) * 1e-3
    t_m = float(board.get("thickness_mm", 1.6)) * 1e-3
    k_eff = compute_k_eff(board)
    h_top = float(board.get("h_top_W_m2K", 10.0))
    h_bot = float(board.get("h_bot_W_m2K", 8.0))
    h_total = h_top + h_bot
    t_amb = float(board.get("t_ambient_c", 25.0))
    max_board_temp = float(board.get("max_board_temp_c", 85.0))
    image_order = int(spec.get("image_order", 3))

    if lx <= 0 or ly <= 0 or t_m <= 0 or k_eff <= 0 or h_total <= 0:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": "Board dimensions, thickness, k_eff, and convection h_total must be strictly positive.",
        }

    m = math.sqrt(h_total / (k_eff * t_m))  # inverse thermal healing length [1/m]
    prefactor_base = 1.0 / (2.0 * math.pi * k_eff * t_m)

    # Precompute image tables for each heat source
    sources_raw = spec.get("sources", [])
    sources = []
    for s in sources_raw:
        x_m = float(s["x_mm"]) * 1e-3
        y_m = float(s["y_mm"]) * 1e-3
        p_w = float(s["power_w"])
        if "r0_mm" in s:
            r0_m = float(s["r0_mm"]) * 1e-3
        else:
            w_m = float(s.get("width_mm", 3.0)) * 1e-3
            h_m = float(s.get("height_mm", 3.0)) * 1e-3
            # Equivalent disk radius r0 = sqrt(A / pi) (regularizes self-heating)
            r0_m = max(math.sqrt(max(w_m * h_m, 1e-8) / math.pi), 0.25e-3)
        sources.append(
            {
                "ref": str(s["ref"]),
                "x_m": x_m,
                "y_m": y_m,
                "r0_m": r0_m,
                "power_w": p_w,
                "max_temp_c": float(s.get("max_temp_c", max_board_temp)),
                "img_x": _image_coords_1d(x_m, lx, image_order),
                "img_y": _image_coords_1d(y_m, ly, image_order),
            }
        )

    def delta_t_from_source(src: dict[str, Any], px: float, py: float) -> float:
        if src["power_w"] == 0.0:
            return 0.0
        r0_sq = src["r0_m"] ** 2
        acc = 0.0
        for ix in src["img_x"]:
            dx_sq = (px - ix) ** 2
            for iy in src["img_y"]:
                r_eff = math.sqrt(dx_sq + (py - iy) ** 2 + r0_sq)
                arg = m * r_eff
                if arg < 40.0:
                    acc += k0_fn(arg)
        return src["power_w"] * prefactor_base * acc

    comp_results = []
    any_violation = False
    for idx, src in enumerate(sources):
        self_dt = delta_t_from_source(src, src["x_m"], src["y_m"])
        coupling_dt = sum(
            delta_t_from_source(other, src["x_m"], src["y_m"])
            for j, other in enumerate(sources)
            if j != idx
        )
        total_dt = self_dt + coupling_dt
        t_est = t_amb + total_dt
        margin = src["max_temp_c"] - t_est
        exceeds = t_est > src["max_temp_c"]
        if exceeds:
            any_violation = True
        comp_results.append(
            {
                "ref": src["ref"],
                "x_mm": round(src["x_m"] * 1e3, 3),
                "y_mm": round(src["y_m"] * 1e3, 3),
                "power_w": src["power_w"],
                "self_delta_t_c": round(self_dt, 3),
                "coupling_delta_t_c": round(coupling_dt, 3),
                "delta_t_c": round(total_dt, 3),
                "t_est_c": round(t_est, 3),
                "max_temp_c": src["max_temp_c"],
                "margin_c": round(margin, 3),
                "exceeds_limit": exceeds,
            }
        )

    # Sample board grid to report top hotspots
    nx = max(3, int(spec.get("grid_nx", 21)))
    ny = max(3, int(spec.get("grid_ny", 15)))
    grid_samples = []
    for ix in range(nx):
        gx = lx * ix / (nx - 1)
        for iy in range(ny):
            gy = ly * iy / (ny - 1)
            dt = sum(delta_t_from_source(s, gx, gy) for s in sources)
            grid_samples.append((t_amb + dt, dt, gx * 1e3, gy * 1e3))

    grid_samples.sort(key=lambda item: item[0], reverse=True)
    top_hotspots = [
        {
            "x_mm": round(gx, 2),
            "y_mm": round(gy, 2),
            "delta_t_c": round(dt, 3),
            "t_est_c": round(t_est, 3),
        }
        for t_est, dt, gx, gy in grid_samples[:5]
    ]
    peak_board_temp = max(
        [c["t_est_c"] for c in comp_results] + ([top_hotspots[0]["t_est_c"]] if top_hotspots else [t_amb])
    )
    if peak_board_temp > max_board_temp:
        any_violation = True

    rc = EXIT_VIOLATION if any_violation else EXIT_PASS
    return rc, {
        "status": "THERMAL_LIMIT_EXCEEDED" if any_violation else "PASS",
        "k0_backend": k0_backend,
        "board_model": {
            "width_mm": round(lx * 1e3, 2),
            "height_mm": round(ly * 1e3, 2),
            "thickness_mm": round(t_m * 1e3, 3),
            "k_eff_W_mK": round(k_eff, 3),
            "h_total_W_m2K": round(h_total, 3),
            "healing_length_mm": round((1.0 / m) * 1e3, 3),
            "t_ambient_c": t_amb,
            "max_board_temp_c": max_board_temp,
            "image_order": image_order,
        },
        "peak_temp_c": round(peak_board_temp, 3),
        "components": sorted(comp_results, key=lambda c: c["t_est_c"], reverse=True),
        "top_hotspots": top_hotspots,
    }


def run_self_test() -> int:
    # 1. Verify K0 accuracy at known reference points:
    # K_0(0.5) ≈ 0.92441907, K_0(1.0) ≈ 0.42102444, K_0(2.0) ≈ 0.11389387, K_0(5.0) ≈ 0.00369110
    refs = [(0.5, 0.92441907), (1.0, 0.42102444), (2.0, 0.11389387), (5.0, 0.00369110)]
    k0_fn, backend = _get_k0()
    max_err = max(abs(k0_fn(x) - exact) for x, exact in refs)

    # 2. Verify Neumann boundary physics: corner source MUST be hotter than center source
    base_board = {
        "width_mm": 60.0,
        "height_mm": 40.0,
        "thickness_mm": 1.6,
        "t_ambient_c": 25.0,
        "max_board_temp_c": 85.0,
    }
    rc_center, res_center = evaluate_thermal(
        {
            "board": base_board,
            "sources": [{"ref": "U_CTR", "x_mm": 30.0, "y_mm": 20.0, "width_mm": 4.0, "height_mm": 4.0, "power_w": 1.0}],
            "grid_nx": 9,
            "grid_ny": 7,
        }
    )
    rc_corner, res_corner = evaluate_thermal(
        {
            "board": base_board,
            "sources": [{"ref": "U_CRN", "x_mm": 3.0, "y_mm": 3.0, "width_mm": 4.0, "height_mm": 4.0, "power_w": 1.0}],
            "grid_nx": 9,
            "grid_ny": 7,
        }
    )
    t_center = res_center["components"][0]["delta_t_c"]
    t_corner = res_corner["components"][0]["delta_t_c"]

    # 3. Verify violation trigger
    rc_hot, res_hot = evaluate_thermal(
        {
            "board": base_board,
            "sources": [
                {"ref": "U_HOT", "x_mm": 3.0, "y_mm": 3.0, "width_mm": 3.0, "height_mm": 3.0, "power_w": 8.0, "max_temp_c": 85.0}
            ],
            "grid_nx": 7,
            "grid_ny": 5,
        }
    )

    ok = (
        max_err < 1e-6
        and t_corner > t_center * 1.15
        and rc_center == EXIT_PASS
        and rc_hot == EXIT_VIOLATION
    )
    print(
        json.dumps(
            {
                "self_test": "PASS" if ok else "FAIL",
                "k0_backend": backend,
                "k0_max_abs_error": round(max_err, 9),
                "center_delta_t_c": t_center,
                "corner_delta_t_c": t_corner,
                "corner_hotter_ratio": round(t_corner / t_center, 3),
                "overtemp_exit_code": rc_hot,
                "overtemp_peak_c": res_hot["peak_temp_c"],
            },
            indent=2,
        )
    )
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fast 2D Neumann Green's function thermal surrogate for PCB floorplans."
    )
    parser.add_argument("--input", type=Path, help="Path to thermal_spec.json")
    parser.add_argument("--self-test", action="store_true", help="Run built-in physics & Bessel K0 self-tests")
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

    rc, result = evaluate_thermal(spec)
    print(json.dumps(result, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

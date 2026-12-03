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
import sys
from pathlib import Path
from typing import Any, Callable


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


def _get_k0() -> tuple[Callable[[float], float], str]:
    try:
        from scipy.special import k0 as scipy_k0  # type: ignore

        return lambda v: float(scipy_k0(v)), "scipy.special.k0"
    except ImportError:
        return _bessel_k0_as, "abramowitz_stegun_fallback"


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
) -> tuple[int, dict[str, Any]]:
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
    board = spec["board"]
    lx_mm = _finite_pos(board.get("width_mm"))
    ly_mm = _finite_pos(board.get("height_mm"))
    ox_mm = _finite_any(board.get("origin_x_mm", 0.0))
    oy_mm = _finite_any(board.get("origin_y_mm", 0.0))
    t_mm = _finite_pos(board.get("thickness_mm", 1.6))
    h_top = _finite_pos(board.get("h_top_W_m2K", 10.0))
    h_bot = _finite_pos(board.get("h_bot_W_m2K", 8.0))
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
    h_total = h_top + h_bot
    t_amb = float(board.get("t_ambient_c", 25.0))
    max_board_temp = float(board.get("max_board_temp_c", 85.0))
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

    sources = []
    total_power = 0.0
    for idx, s in enumerate(sources_raw):
        if not isinstance(s, dict):
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"Source at index {idx} is not an object."}
        try:
            p_w = float(s.get("power_w", -1.0))
            x_mm_v = float(s["x_mm"])
            y_mm_v = float(s["y_mm"])
            max_t_v = float(s.get("max_temp_c", max_board_temp))
            if "r0_mm" in s:
                r0_mm_v = float(s["r0_mm"])
                if not (math.isfinite(r0_mm_v) and r0_mm_v > 0.0):
                    raise ValueError(f"Invalid r0_mm={r0_mm_v}")
                r0_m = r0_mm_v * 1e-3
            else:
                w_mm_v = float(s.get("width_mm", 3.0))
                h_mm_v = float(s.get("height_mm", 3.0))
                if not (math.isfinite(w_mm_v) and math.isfinite(h_mm_v) and w_mm_v > 0.0 and h_mm_v > 0.0):
                    raise ValueError(f"Invalid source width/height=({w_mm_v}, {h_mm_v})")
                r0_m = max(math.sqrt(max((w_mm_v * 1e-3) * (h_mm_v * 1e-3), 1e-8) / math.pi), 0.25e-3)
        except Exception as exc:
            return EXIT_INCOMPLETE, {"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"Invalid source {s.get('ref', idx)}: {exc}"}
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
                "ref": str(s.get("ref", f"SRC_{idx}")),
                "x_mm_orig": x_mm_v,
                "y_mm_orig": y_mm_v,
                "x_m": x_m,
                "y_m": y_m,
                "r0_m": r0_m,
                "power_w": p_w,
                "max_temp_c": max_t_v,
                "img_x": _image_coords_1d(x_m, lx, image_order),
                "img_y": _image_coords_1d(y_m, ly, image_order),
            }
        )

    if total_power <= 0.0:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": "Total dissipated power across all sources is 0 W; refusing zero-power fake PASS.",
        }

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
            delta_t_from_source(other, src["x_m"], src["y_m"]) for j, other in enumerate(sources) if j != idx
        )
        total_dt = self_dt + coupling_dt
        t_est = t_amb + total_dt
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
            grid_samples.append((t_amb + dt, dt, ox_mm + gx * 1e3, oy_mm + gy * 1e3))

    grid_samples.sort(key=lambda item: item[0], reverse=True)
    top_hotspots = [
        {"x_mm": round(gx, 2), "y_mm": round(gy, 2), "delta_t_c": round(dt, 3), "t_board_est_c": round(t_est, 3)}
        for t_est, dt, gx, gy in grid_samples[:5]
    ]
    peak_board_temp = max(
        [c["t_board_est_c"] for c in comp_results] + ([top_hotspots[0]["t_board_est_c"]] if top_hotspots else [t_amb])
    )
    if peak_board_temp > max_board_temp:
        any_violation = True

    rc = EXIT_VIOLATION if any_violation else EXIT_PASS
    return rc, {
        "status": "THERMAL_LIMIT_EXCEEDED" if any_violation else "PASS",
        "exit_code": rc,
        "model_scope": "2d_board_surface_estimate_not_tj",
        "k0_backend": k0_backend,
        "warnings": warnings,
        "spec_relaxations": spec_relaxations,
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
            "max_board_temp_c": max_board_temp,
            "image_order": image_order,
        },
        "peak_temp_c": round(peak_board_temp, 3),
        "components": sorted(comp_results, key=lambda c: c["t_board_est_c"], reverse=True),
        "top_hotspots": top_hotspots,
    }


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
    parser = argparse.ArgumentParser(description="2D Neumann Green's function PCB board-surface thermal surrogate (v6.2.0).")
    parser.add_argument("--input", type=Path, help="Path to thermal_spec.json")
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

    rc, result = evaluate_thermal(spec, strict_cooling=args.strict_cooling, layers_override=args.layers)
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

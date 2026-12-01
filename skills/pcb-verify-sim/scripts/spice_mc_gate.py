#!/usr/bin/env python3
"""Deterministic ngspice Monte Carlo verification gate for dsh-kicad compatible .sim.json specs.

Executes seeded Monte Carlo + optional worst-case corner sweeps in ngspice batch mode, parses
`.meas` outputs, evaluates numeric min/max + yield_min_pct assertions, and emits pure JSON.

Semantic exit codes:
    0 = PASS (all assertions meet yield_min_pct)
    1 = TOOL_MISSING_FAIL_CLOSED (`ngspice` not found)
    3 = DESIGN_VIOLATION (one or more assertions failed yield/limit)
    4 = VALIDATION_INCOMPLETE (invalid spec, simulation failure, or unparseable measurement)
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_VALIDATION_INCOMPLETE = 4


def _sample_param(rng: random.Random, pdef: dict[str, Any]) -> float:
    dist = str(pdef.get("dist", "uniform")).lower()
    if "min" in pdef and "max" in pdef:
        lo, hi = float(pdef["min"]), float(pdef["max"])
        if dist == "gaussian":
            mu = 0.5 * (lo + hi)
            sigma = (hi - lo) / 6.0
            return max(lo, min(hi, rng.gauss(mu, sigma)))
        return rng.uniform(lo, hi)

    nom = float(pdef["nominal"])
    tol_pct = float(pdef.get("tol_pct", 0.0))
    span = abs(nom) * (tol_pct / 100.0)
    if span == 0.0:
        return nom
    if dist == "gaussian":
        return rng.gauss(nom, span / 3.0)
    return rng.uniform(nom - span, nom + span)


def _param_corners(pdef: dict[str, Any]) -> tuple[float, float, float]:
    if "min" in pdef and "max" in pdef:
        lo, hi = float(pdef["min"]), float(pdef["max"])
        return lo, 0.5 * (lo + hi), hi
    nom = float(pdef["nominal"])
    tol_pct = float(pdef.get("tol_pct", 0.0))
    span = abs(nom) * (tol_pct / 100.0)
    return nom - span, nom, nom + span


def _build_analysis_cmd(analysis: dict[str, Any]) -> str:
    atype = str(analysis.get("type", "tran")).lower()
    if atype == "tran":
        step = analysis.get("step", "10u")
        stop = analysis.get("stop", "10m")
        start = analysis.get("start", "0")
        tmax = analysis.get("tmax")
        uic = " uic" if analysis.get("uic", False) else ""
        if tmax:
            return f"tran {step} {stop} {start} {tmax}{uic}"
        return f"tran {step} {stop} {start}{uic}"
    if atype == "op":
        return "op"
    if atype == "ac":
        var = analysis.get("variation", "dec")
        pts = analysis.get("points", 20)
        fstart = analysis.get("fstart", "10")
        fstop = analysis.get("fstop", "10Meg")
        return f"ac {var} {pts} {fstart} {fstop}"
    raise ValueError(f"Unsupported analysis type: {atype}")


def _build_cir(spec: dict[str, Any], param_values: dict[str, float]) -> str:
    netlist = str(spec["netlist"])
    for key, val in param_values.items():
        netlist = netlist.replace("{" + key + "}", f"{val:.10g}")

    analysis_cmd = _build_analysis_cmd(spec.get("analysis", {"type": "tran"}))
    meas_lines = []
    for m in spec.get("measurements", []):
        if "spice_meas" in m:
            meas_lines.append(str(m["spice_meas"]).strip())
        else:
            raise ValueError(f"Measurement {m} missing 'spice_meas'")

    control = [
        ".control",
        "set noaskquit",
        analysis_cmd,
        *meas_lines,
        "quit",
        ".endc",
    ]
    return f"* {spec.get('name', 'spice_mc_gate')}\n{netlist.strip()}\n\n" + "\n".join(control) + "\n.end\n"


def _parse_measurements(stdout: str, names: list[str]) -> dict[str, float | None]:
    found: dict[str, float | None] = {n: None for n in names}
    # ngspice `.meas` prints lines like: `v_therm_final       =  3.300000e+00`
    num_re = r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
    for name in names:
        pat = re.compile(rf"^\s*{re.escape(name)}\s*=\s*{num_re}", re.IGNORECASE | re.MULTILINE)
        matches = pat.findall(stdout)
        if matches:
            try:
                val = float(matches[-1])
                if not math.isnan(val) and not math.isinf(val):
                    found[name] = val
            except ValueError:
                pass
    return found


def run_monte_carlo(spec: dict[str, Any], ngspice_bin: str | None = None, timeout_s: int = 30) -> tuple[int, dict[str, Any]]:
    ngspice = ngspice_bin or shutil.which("ngspice")
    if not ngspice:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "error": "ngspice not found in PATH.",
        }

    mc = spec.get("monte_carlo", {}) or {}
    runs = max(1, int(mc.get("runs", 1)))
    seed = int(mc.get("seed", 42))
    params_cfg: dict[str, dict[str, Any]] = mc.get("params", {}) or {}
    include_corners = bool(mc.get("include_corners", False))

    measurements = spec.get("measurements", [])
    meas_names = [str(m["name"]) for m in measurements]
    assertions = spec.get("assertions", [])
    if not meas_names or not assertions:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": "Spec must define non-empty 'measurements' and 'assertions'.",
        }

    rng = random.Random(seed)
    run_param_sets: list[tuple[str, dict[str, float]]] = []

    if include_corners and params_cfg:
        run_param_sets.append(("corner_min", {k: _param_corners(v)[0] for k, v in params_cfg.items()}))
        run_param_sets.append(("corner_nom", {k: _param_corners(v)[1] for k, v in params_cfg.items()}))
        run_param_sets.append(("corner_max", {k: _param_corners(v)[2] for k, v in params_cfg.items()}))

    for i in range(runs):
        run_param_sets.append((f"mc_{i:03d}", {k: _sample_param(rng, v) for k, v in params_cfg.items()}))

    metric_samples: dict[str, list[float]] = {n: [] for n in meas_names}
    run_errors: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="spice_mc_") as td:
        tdir = Path(td)
        for label, pvals in run_param_sets:
            cir_path = tdir / f"{label}.cir"
            try:
                cir_text = _build_cir(spec, pvals)
            except Exception as exc:
                return EXIT_VALIDATION_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "error": f"Failed to build netlist: {exc}",
                }
            cir_path.write_text(cir_text, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [ngspice, "-b", str(cir_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=timeout_s,
                )
            except subprocess.TimeoutExpired:
                run_errors.append({"run": label, "error": f"ngspice timed out after {timeout_s}s"})
                continue

            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            parsed = _parse_measurements(combined, meas_names)
            missing = [k for k, v in parsed.items() if v is None]
            if proc.returncode != 0 or missing:
                run_errors.append(
                    {
                        "run": label,
                        "returncode": proc.returncode,
                        "missing_metrics": missing,
                        "tail": combined.strip()[-300:],
                    }
                )
                continue

            for k, v in parsed.items():
                assert v is not None
                metric_samples[k].append(v)

    total_runs = len(run_param_sets)
    valid_runs = total_runs - len(run_errors)
    if valid_runs == 0:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "name": spec.get("name", "unnamed"),
            "ngspice": ngspice,
            "total_runs": total_runs,
            "valid_runs": 0,
            "errors_sample": run_errors[:3],
        }

    metrics_summary: dict[str, Any] = {}
    for name, vals in metric_samples.items():
        if not vals:
            continue
        svals = sorted(vals)
        p05 = svals[max(0, int(0.05 * (len(svals) - 1)))]
        p95 = svals[min(len(svals) - 1, int(0.95 * (len(svals) - 1)))]
        metrics_summary[name] = {
            "min": round(min(svals), 6),
            "max": round(max(svals), 6),
            "mean": round(statistics.fmean(svals), 6),
            "p05": round(p05, 6),
            "p95": round(p95, 6),
            "samples": len(svals),
        }

    assertion_results = []
    any_failed = False
    for a in assertions:
        metric = str(a["metric"])
        lo = float(a["min"]) if "min" in a and a["min"] is not None else None
        hi = float(a["max"]) if "max" in a and a["max"] is not None else None
        yield_min = float(a.get("yield_min_pct", 100.0))
        vals = metric_samples.get(metric, [])
        pass_cnt = 0
        for v in vals:
            ok_lo = True if lo is None else (v >= lo)
            ok_hi = True if hi is None else (v <= hi)
            if ok_lo and ok_hi:
                pass_cnt += 1
        # Failed simulation runs count as failures toward yield
        yield_pct = round(100.0 * pass_cnt / total_runs, 2)
        passed = yield_pct >= yield_min - 1e-9
        if not passed:
            any_failed = True
        assertion_results.append(
            {
                "metric": metric,
                "description": a.get("description", ""),
                "min": lo,
                "max": hi,
                "yield_min_pct": yield_min,
                "pass_count": pass_cnt,
                "total_runs": total_runs,
                "yield_pct": yield_pct,
                "passed": passed,
            }
        )

    rc = EXIT_DESIGN_VIOLATION if any_failed else EXIT_PASS
    return rc, {
        "status": "DESIGN_VIOLATION" if any_failed else "PASS",
        "name": spec.get("name", "unnamed"),
        "ngspice": ngspice,
        "seed": seed,
        "total_runs": total_runs,
        "valid_runs": valid_runs,
        "failed_sim_runs": len(run_errors),
        "metrics": metrics_summary,
        "assertions": assertion_results,
    }


def _p0_1_spec(name: str, r210: float, c204: float) -> dict[str, Any]:
    """KGuard P0-1 thermal-latch startup race behavioral SPICE model.

    Models LOGIC_PG rising at t=1ms, R124+R210 charging C204 into Schmitt threshold VT_POS
    generating THERM_START_CLK, CPU EN releasing at 14.66ms with a 60us active-low boot glitch
    at t=15.36ms. A behavioral latch integrates clear vs clock ordering: if THERM_START_CLK fires
    before the 15.36ms glitch, the glitch clears THERM_Q permanently to 0V; if THERM_START_CLK
    fires strictly after the glitch, THERM_Q arms cleanly to 3.3V!
    """
    netlist = """
Vdd vdd 0 3.3
* LOGIC_PG releases at t=1ms (10u rise)
Vlogic_pg logic_pg 0 PULSE(0 3.3 1m 10u 10u 100m 200m)
* R124 (10k) + R210 charging C204
R124 logic_pg n_mid 10k
R210 n_mid n_rc {R210}
C204 n_rc 0 {C204} IC=0

* THERM_START_CLK rises crisply once n_rc crosses Schmitt threshold VT_POS
Bclk therm_clk 0 V = 3.3 * (0.5 + 0.5 * tanh((V(n_rc) - {VT_POS}) / 0.002))

* Active-low 60us ESP32-S3 GPIO1 startup glitch on /CLR at t=15.36ms (after 14.66ms CPU_EN release)
Vclr_glitch clr_n 0 PULSE(3.3 0 15.36m 2u 2u 60u 200m)

* Rising-edge one-shot via RC-delayed clock (~1.4ms smooth set pulse)
Rdel therm_clk clk_del 20k
Cdel clk_del 0 100n IC=0
Bset set_i 0 V = 3.3 * (0.5 + 0.5 * tanh((V(therm_clk) - 1.65) / 0.1)) * (0.5 + 0.5 * tanh((1.65 - V(clk_del)) / 0.1))

* Smooth C-infinity behavioral RS latch for U21 THERM_Q (tau_set=100us, tau_clr=10us, well-resolved by tmax=50u)
Clatch therm_q 0 100n IC=0
Rleak therm_q 0 100Meg
Bset_drv 0 therm_q I = ((3.3 - V(therm_q)) / 1000) * (0.5 + 0.5 * tanh((V(set_i) - 1.65) / 0.1)) * (0.5 + 0.5 * tanh((V(clr_n) - 1.65) / 0.1))
Bclr_drv therm_q 0 I = (V(therm_q) / 100) * (0.5 + 0.5 * tanh((1.65 - V(clr_n)) / 0.1))
"""
    return {
        "name": name,
        "analysis": {"type": "tran", "step": "20u", "stop": "80m", "tmax": "50u", "uic": True},
        "netlist": netlist,
        "monte_carlo": {
            "runs": 8,
            "seed": 42,
            "include_corners": True,
            "params": {
                "R210": {"nominal": r210, "tol_pct": 1.0, "dist": "uniform"},
                "C204": {"nominal": c204, "tol_pct": 20.0, "dist": "uniform"},
                "VT_POS": {"min": 1.65, "max": 2.15, "dist": "uniform"},
            },
        },
        "measurements": [
            {"name": "t_clk", "spice_meas": "meas tran t_clk WHEN v(therm_clk)=1.65 RISE=1"},
            {"name": "v_therm_final", "spice_meas": "meas tran v_therm_final FIND v(therm_q) AT=78m"},
        ],
        "assertions": [
            {
                "metric": "v_therm_final",
                "min": 2.5,
                "yield_min_pct": 100.0,
                "description": "U21 THERM_Q must remain HIGH (>=2.5V) after 15.36ms ESP32 startup glitch",
            },
            {
                "metric": "t_clk",
                "min": 0.020,
                "max": 0.075,
                "yield_min_pct": 100.0,
                "description": "THERM_START_CLK must arm cleanly between 20ms and 75ms (strictly after glitch)",
            },
        ],
    }


def run_self_test() -> int:
    if not shutil.which("ngspice"):
        print(json.dumps({"self_test": "FAIL", "error": "ngspice not found in PATH"}))
        return EXIT_TOOL_MISSING

    rc_base, out_base = run_monte_carlo(_p0_1_spec("kguard_p0_1_revc_baseline", r210=47e3, c204=100e-9))
    rc_fix, out_fix = run_monte_carlo(_p0_1_spec("kguard_p0_1_revd_fix", r210=100e3, c204=470e-9))

    ok = (
        rc_base == EXIT_DESIGN_VIOLATION
        and out_base["assertions"][0]["yield_pct"] == 0.0
        and rc_fix == EXIT_PASS
        and out_fix["assertions"][0]["yield_pct"] == 100.0
        and out_fix["assertions"][1]["yield_pct"] == 100.0
    )
    print(
        json.dumps(
            {
                "self_test": "PASS" if ok else "FAIL",
                "revc_baseline_case": {
                    "exit_code": rc_base,
                    "status": out_base["status"],
                    "t_clk_range_ms": [
                        round(out_base["metrics"]["t_clk"]["min"] * 1e3, 2),
                        round(out_base["metrics"]["t_clk"]["max"] * 1e3, 2),
                    ],
                    "v_therm_yield_pct": out_base["assertions"][0]["yield_pct"],
                },
                "revd_fix_case": {
                    "exit_code": rc_fix,
                    "status": out_fix["status"],
                    "t_clk_range_ms": [
                        round(out_fix["metrics"]["t_clk"]["min"] * 1e3, 2),
                        round(out_fix["metrics"]["t_clk"]["max"] * 1e3, 2),
                    ],
                    "v_therm_yield_pct": out_fix["assertions"][0]["yield_pct"],
                },
            },
            indent=2,
        )
    )
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Seeded ngspice Monte Carlo verification gate for .sim.json specs."
    )
    parser.add_argument("--input", type=Path, help="Path to .sim.json specification")
    parser.add_argument("--ngspice", help="Optional explicit ngspice binary path")
    parser.add_argument("--timeout", type=int, default=30, help="Per-run ngspice timeout in seconds (default: 30)")
    parser.add_argument("--self-test", action="store_true", help="Run live ngspice KGuard P0-1 baseline vs fix self-test")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    if not args.input:
        parser.error("--input is required unless --self-test is specified")

    try:
        spec = json.loads(args.input.read_text(encoding="utf-8"))
    except Exception as exc:
        print(json.dumps({"status": "VALIDATION_INCOMPLETE", "error": f"Failed to read spec JSON: {exc}"}))
        return EXIT_VALIDATION_INCOMPLETE

    rc, result = run_monte_carlo(spec, ngspice_bin=args.ngspice, timeout_s=args.timeout)
    print(json.dumps(result, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

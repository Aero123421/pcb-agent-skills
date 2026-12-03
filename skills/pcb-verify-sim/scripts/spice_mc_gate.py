#!/usr/bin/env python3
"""Deterministic ngspice Monte Carlo & extreme-corner verification gate for .sim.json specs.

Executes seeded Monte Carlo + full opposite-direction extreme corner sweeps in ngspice batch mode,
parses `.meas` outputs, evaluates BOTH per-assertion yield AND run-level simultaneous joint yield
across all assertions, and emits pure JSON.

Key v3 guarantees:
  - When `include_corners: true`:
      * For k <= 5 parameters: enumerates ALL 2^k Cartesian min/max corners + nominal, catching
        opposite-direction worst cases (e.g. R_top=max & R_bot=min in a voltage divider or
        R=min & VT=max in a timing circuit) that naive all-min/all-max corners miss.
      * For k > 5 parameters: runs nominal, all-min, all-max, plus every one-at-a-time min/max
        corner (2k + 3 runs).
  - Computes run-level `joint_yield` (fraction of runs passing ALL assertions simultaneously).
    Split failures across different runs cannot hide behind individual assertion yields.

Semantic exit codes:
    0 = PASS (all per-assertion yields and joint yield meet required thresholds)
    1 = TOOL_MISSING_FAIL_CLOSED (`ngspice` not found)
    3 = DESIGN_VIOLATION (one or more assertions or joint yield failed)
    4 = VALIDATION_INCOMPLETE (invalid spec, simulation failure, or unparseable measurement)
"""

from __future__ import annotations

import argparse
import itertools
import hashlib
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


EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "name": "resistive_divider",
  "netlist": "Vin in 0 DC 3.3\nR1 in out {R_TOP}\nR2 out 0 10k",
  "analysis": {"type": "tran", "step": "1u", "stop": "10u"},
  "monte_carlo": {
    "runs": 4, "seed": 1, "include_corners": true,
    "params": {"R_TOP": {"nominal": 10000, "tol_pct": 1}}
  },
  "measurements": [
    {"name": "vout", "spice_meas": "meas tran vout FIND v(out) AT=5u"}
  ],
  "assertions": [{"metric": "vout", "min": 1.62, "max": 1.68}]
}"""


def _has_example_template_flag(obj: Any) -> bool:
    if isinstance(obj, dict):
        if obj.get("_example_template") is True:
            return True
        return any(_has_example_template_flag(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_example_template_flag(v) for v in obj)
    return False


def _emit_report(report: dict[str, Any], exit_code: int, out: Path | None = None) -> None:
    payload = _report_json(report, exit_code)
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload + "\n", encoding="utf-8")
    print(payload)


def _report_json(report: dict[str, Any], exit_code: int) -> str:
    """Serialize a CLI report, preserving the gate's native result fields."""
    report = dict(report)
    report["tool_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    report["exit_code"] = exit_code
    report.setdefault("status", report.get("self_test", "ERROR" if exit_code else "PASS"))
    findings = report.setdefault("findings", report.get("errors_sample", []))
    if not findings and (exit_code or report.get("error")):
        findings = [{
            "code": report.get("reason", report.get("code", report["status"])),
            "detail": report.get("error") or report.get("detail") or report["status"],
        }]
        report["findings"] = findings
    report.setdefault("summary", {"finding_count": len(findings)})
    return json.dumps(report, indent=2)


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


PARAM_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
UNSAFE_NETLIST_RE = re.compile(
    r"(?:"
    r"^\s*\.(?:control|endc|include|lib|csparam|system|shell)\b"
    r"|^\s*(?:shell|system|cd|source|write|wrdata|gnuplot|hardcopy|echo|edit|alter|destroy|quit)\b"
    r"|`|\$\("
    r")",
    re.IGNORECASE | re.MULTILINE,
)
SAFE_MEAS_RE = re.compile(r"^\s*meas\s+(?:tran|ac|dc|op|sp)\s+[A-Za-z_][A-Za-z0-9_]*\b[^\n\r;`]*$", re.IGNORECASE)


def _validate_spec_safety(spec: dict[str, Any], params_cfg: dict[str, dict[str, Any]]) -> str | None:
    """Reject unmodified example templates, unsafe ngspice directives, shell escapes, invalid parameter identifiers, or non-finite bounds."""
    if _has_example_template_flag(spec):
        return "EXAMPLE_SPEC_UNMODIFIED: Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'."
    netlist = str(spec.get("netlist") or "")
    if not netlist.strip():
        return "Spec 'netlist' is empty."
    if UNSAFE_NETLIST_RE.search(netlist):
        return "UNSAFE_SPICE_DIRECTIVE: netlist contains forbidden control/include/shell directive or backtick."
    for k, pdef in params_cfg.items():
        if not PARAM_NAME_RE.match(str(k)):
            return f"UNSAFE_SPICE_DIRECTIVE: invalid parameter name '{k}' (must match [A-Za-z_][A-Za-z0-9_]*)."
        if not isinstance(pdef, dict):
            return f"Invalid parameter definition for '{k}'."
        for nk in ("min", "max", "nominal", "tol_pct"):
            if nk in pdef and pdef[nk] is not None:
                v = float(pdef[nk])
                if not math.isfinite(v):
                    return f"Parameter '{k}.{nk}' must be finite, got {pdef[nk]!r}."
        if "min" in pdef and "max" in pdef and float(pdef["min"]) > float(pdef["max"]):
            return f"Parameter '{k}' has min > max ({pdef['min']} > {pdef['max']})."
    for m in spec.get("measurements", []):
        sm = str(m.get("spice_meas") or "").strip()
        if "\n" in sm or "\r" in sm or not SAFE_MEAS_RE.match(sm) or UNSAFE_NETLIST_RE.search(sm):
            return f"UNSAFE_SPICE_DIRECTIVE: measurement '{m.get('name')}' has disallowed spice_meas syntax: {sm!r}"
    return None


def _build_corner_sets(params_cfg: dict[str, dict[str, Any]]) -> tuple[list[tuple[str, dict[str, float]]], dict[str, Any]]:
    if not params_cfg:
        return [], {"param_count": 0, "total_vertices": 0, "vertices_enumerated": 0, "missing_vertices": 0, "full_2k_enumerated": True}
    keys = sorted(params_cfg.keys())
    bounds = {k: _param_corners(params_cfg[k]) for k in keys}
    nom_set = {k: bounds[k][1] for k in keys}
    corners: list[tuple[str, dict[str, float]]] = [("corner_nom", nom_set)]
    total_vertices = 2 ** len(keys)

    if len(keys) <= 5:
        for idx, bits in enumerate(itertools.product((0, 2), repeat=len(keys))):
            pset = {k: bounds[k][b] for k, b in zip(keys, bits)}
            corners.append((f"corner_{idx:02d}", pset))
        meta = {
            "param_count": len(keys),
            "total_vertices": total_vertices,
            "vertices_enumerated": total_vertices,
            "missing_vertices": 0,
            "full_2k_enumerated": True,
        }
    else:
        corners.append(("corner_all_min", {k: bounds[k][0] for k in keys}))
        corners.append(("corner_all_max", {k: bounds[k][2] for k in keys}))
        for k in keys:
            p_lo = dict(nom_set)
            p_lo[k] = bounds[k][0]
            corners.append((f"corner_oat_{k}_min", p_lo))
            p_hi = dict(nom_set)
            p_hi[k] = bounds[k][2]
            corners.append((f"corner_oat_{k}_max", p_hi))
        # Only all-min and all-max are true 2^k extreme vertices; OAT points are face centers
        meta = {
            "param_count": len(keys),
            "total_vertices": total_vertices,
            "vertices_enumerated": 2,
            "missing_vertices": total_vertices - 2,
            "full_2k_enumerated": False,
        }
    return corners, meta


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


def run_monte_carlo(
    spec: dict[str, Any],
    ngspice_bin: str | None = None,
    timeout_s: int = 30,
    strict: bool = False,
) -> tuple[int, dict[str, Any]]:
    if _has_example_template_flag(spec):
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "reason": "EXAMPLE_SPEC_UNMODIFIED",
            "code": "EXAMPLE_SPEC_UNMODIFIED",
            "error": "Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'.",
        }
    ngspice = ngspice_bin or shutil.which("ngspice")
    if not ngspice:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING_FAIL_CLOSED",
            "error": "ngspice not found in PATH.",
        }

    mc = spec.get("monte_carlo", {}) or {}
    runs = max(0, int(mc.get("runs", 1)))
    seed = int(mc.get("seed", 42))
    params_cfg: dict[str, dict[str, Any]] = mc.get("params", {}) or {}
    # v4+: include_corners defaults to TRUE so 2^k extreme opposite corners are always checked!
    include_corners = bool(mc.get("include_corners", True))

    measurements = spec.get("measurements", [])
    meas_names = [str(m["name"]) for m in measurements]
    assertions = spec.get("assertions", [])
    if not meas_names or not assertions:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "error": "Spec must define non-empty 'measurements' and 'assertions'.",
        }

    safety_err = _validate_spec_safety(spec, params_cfg)
    if safety_err:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "reason": "UNSAFE_SPICE_DIRECTIVE",
            "error": safety_err,
        }

    rng = random.Random(seed)
    run_param_sets: list[tuple[str, dict[str, float]]] = []
    corner_meta: dict[str, Any] = {
        "param_count": len(params_cfg),
        "total_vertices": (2 ** len(params_cfg)) if params_cfg else 0,
        "vertices_enumerated": 0,
        "missing_vertices": (2 ** len(params_cfg)) if params_cfg else 0,
        "full_2k_enumerated": not bool(params_cfg),
    }

    if include_corners and params_cfg:
        corner_sets, corner_meta = _build_corner_sets(params_cfg)
        run_param_sets.extend(corner_sets)
    elif strict and params_cfg:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "reason": "CORNERS_DISABLED_UNDER_STRICT",
            "corners": corner_meta,
            "error": "Strict mode requires include_corners=true when stochastic parameters are defined.",
        }

    if strict and corner_meta["missing_vertices"] > 0:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "reason": "INCOMPLETE_CORNER_ENUMERATION",
            "corners": corner_meta,
            "error": (
                f"Cannot enumerate all 2^{corner_meta['param_count']}={corner_meta['total_vertices']} extreme vertices "
                f"(missing_vertices={corner_meta['missing_vertices']}); reduce corner parameter dimension <= 5 or partition subcircuits."
            ),
        }

    for i in range(runs):
        run_param_sets.append((f"mc_{i:03d}", {k: _sample_param(rng, v) for k, v in params_cfg.items()}))

    if not run_param_sets:
        run_param_sets.append(("nominal", {}))

    metric_samples: dict[str, list[float]] = {n: [] for n in meas_names}
    run_records: list[tuple[str, dict[str, float] | None]] = []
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
                run_records.append((label, None))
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
                run_records.append((label, None))
                continue

            clean_rec = {k: float(v) for k, v in parsed.items() if v is not None}
            run_records.append((label, clean_rec))
            for k, v in clean_rec.items():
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

    # Separate stochastic MC runs from deterministic extreme corners so MC yield denominator is pure!
    mc_records = [(lbl, rec) for lbl, rec in run_records if lbl.startswith("mc_")]
    corner_records = [(lbl, rec) for lbl, rec in run_records if lbl.startswith("corner_")]
    eval_records = mc_records if mc_records else run_records
    eval_total = len(eval_records)

    assertion_results = []
    any_failed = False
    parsed_assertions: list[tuple[str, float | None, float | None, float]] = []
    for a in assertions:
        metric = str(a["metric"])
        lo = float(a["min"]) if "min" in a and a["min"] is not None else None
        hi = float(a["max"]) if "max" in a and a["max"] is not None else None
        yield_min = float(a.get("yield_min_pct", 100.0))
        parsed_assertions.append((metric, lo, hi, yield_min))

        pass_cnt = 0
        for _, rec in eval_records:
            if rec is None or metric not in rec:
                continue
            v = rec[metric]
            if (lo is None or v >= lo) and (hi is None or v <= hi):
                pass_cnt += 1
        yield_pct = round(100.0 * pass_cnt / eval_total, 2) if eval_total > 0 else 0.0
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
                "sample_count": eval_total,
                "total_runs": eval_total,
                "yield_scope": "mc_only" if mc_records else "all_runs",
                "yield_pct": yield_pct,
                "passed": passed,
            }
        )

    # Mandatory extreme-corner pass gate: ANY failing extreme corner fails the design regardless of MC yield!
    corner_failures: list[dict[str, Any]] = []
    corner_sim_errors: list[str] = []
    for label, rec in corner_records:
        if rec is None:
            corner_sim_errors.append(label)
            continue
        for metric, lo, hi, _ in parsed_assertions:
            v = rec.get(metric)
            if v is None or (lo is not None and v < lo) or (hi is not None and v > hi):
                corner_failures.append({"corner": label, "metric": metric, "value": v, "min": lo, "max": hi})

    if corner_sim_errors:
        return EXIT_VALIDATION_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "name": spec.get("name", "unnamed"),
            "ngspice": ngspice,
            "error": f"Mandatory corner simulation(s) failed to converge/measure: {corner_sim_errors[:5]}",
            "errors_sample": run_errors[:3],
        }

    # Run-level simultaneous joint yield strictly over MC runs (or all_runs if runs==0)
    joint_pass_cnt = 0
    failed_runs_sample: list[str] = []
    for label, rec in eval_records:
        if rec is None:
            if len(failed_runs_sample) < 5:
                failed_runs_sample.append(label)
            continue
        all_ok = True
        for metric, lo, hi, _ in parsed_assertions:
            v = rec.get(metric)
            if v is None or (lo is not None and v < lo) or (hi is not None and v > hi):
                all_ok = False
                break
        if all_ok:
            joint_pass_cnt += 1
        elif len(failed_runs_sample) < 5:
            failed_runs_sample.append(label)

    joint_yield_pct = round(100.0 * joint_pass_cnt / eval_total, 2) if eval_total > 0 else 0.0
    default_joint_min = min(y for _, _, _, y in parsed_assertions)
    joint_yield_min = float(spec.get("joint_yield_min_pct", default_joint_min))
    joint_passed = joint_yield_pct >= joint_yield_min - 1e-9
    corners_passed = len(corner_failures) == 0 if corner_records else (not params_cfg or not include_corners)
    if not joint_passed or not corners_passed:
        any_failed = True

    rc = EXIT_DESIGN_VIOLATION if any_failed else EXIT_PASS
    return rc, {
        "status": "DESIGN_VIOLATION" if any_failed else "PASS",
        "findings": [a for a in assertion_results if not a["passed"]] + corner_failures
                    + ([{"code": "JOINT_YIELD_LOW", "failed_runs_sample": failed_runs_sample}] if not joint_passed else []),
        "name": spec.get("name", "unnamed"),
        "ngspice": ngspice,
        "seed": seed,
        "total_runs": total_runs,
        "mc_runs": len(mc_records),
        "corner_runs": len(corner_records),
        "valid_runs": valid_runs,
        "failed_sim_runs": len(run_errors),
        "metrics": metrics_summary,
        "assertions": assertion_results,
        "corners": {
            "included": include_corners,
            "passed": corners_passed,
            "corners_run": len(corner_records),
            "param_count": corner_meta["param_count"],
            "total_vertices": corner_meta["total_vertices"],
            "vertices_enumerated": corner_meta["vertices_enumerated"],
            "missing_vertices": corner_meta["missing_vertices"],
            "full_2k_enumerated": corner_meta["full_2k_enumerated"],
            "failure_count": len(corner_failures),
            "failures_sample": corner_failures[:10],
        },
        "joint_yield": {
            "scope": "mc_only" if mc_records else "all_runs",
            "pass_count": joint_pass_cnt,
            "total_runs": eval_total,
            "yield_pct": joint_yield_pct,
            "yield_min_pct": joint_yield_min,
            "passed": joint_passed,
            "failed_runs_sample": failed_runs_sample,
        },
    }


def _generic_startup_race_spec(name: str, r_delay: float, c_delay: float) -> dict[str, Any]:
    """Generic RC power-sequencing latch behavioral SPICE model (zero project hardcoding)."""
    netlist = """
Vdd vdd 0 3.3
Vpg pg_in 0 PULSE(0 3.3 1m 10u 10u 100m 200m)
Rpre pg_in n_mid 10k
Rdel n_mid n_rc {R_DELAY}
Cdel n_rc 0 {C_DELAY} IC=0

Bclk clk_out 0 V = 3.3 * (0.5 + 0.5 * tanh((V(n_rc) - {VT_POS}) / 0.002))
Vclr clr_n 0 PULSE(3.3 0 15.0m 2u 2u 60u 200m)

Rps clk_out clk_del 20k
Cps clk_del 0 100n IC=0
Bset set_i 0 V = 3.3 * (0.5 + 0.5 * tanh((V(clk_out) - 1.65) / 0.1)) * (0.5 + 0.5 * tanh((1.65 - V(clk_del)) / 0.1))

Clatch q_out 0 100n IC=0
Rleak q_out 0 100Meg
Bset_drv 0 q_out I = ((3.3 - V(q_out)) / 1000) * (0.5 + 0.5 * tanh((V(set_i) - 1.65) / 0.1)) * (0.5 + 0.5 * tanh((V(clr_n) - 1.65) / 0.1))
Bclr_drv q_out 0 I = (V(q_out) / 100) * (0.5 + 0.5 * tanh((1.65 - V(clr_n)) / 0.1))
"""
    return {
        "name": name,
        "analysis": {"type": "tran", "step": "20u", "stop": "80m", "tmax": "50u", "uic": True},
        "netlist": netlist,
        "monte_carlo": {
            "runs": 6,
            "seed": 42,
            "include_corners": True,
            "params": {
                "R_DELAY": {"nominal": r_delay, "tol_pct": 1.0, "dist": "uniform"},
                "C_DELAY": {"nominal": c_delay, "tol_pct": 20.0, "dist": "uniform"},
                "VT_POS": {"min": 1.65, "max": 2.15, "dist": "uniform"},
            },
        },
        "measurements": [
            {"name": "t_clk", "spice_meas": "meas tran t_clk WHEN v(clk_out)=1.65 RISE=1"},
            {"name": "v_q_final", "spice_meas": "meas tran v_q_final FIND v(q_out) AT=78m"},
        ],
        "assertions": [
            {
                "metric": "v_q_final",
                "min": 2.5,
                "yield_min_pct": 100.0,
                "description": "Latch output must remain HIGH (>=2.5V) after 15ms boot pulse",
            },
            {
                "metric": "t_clk",
                "min": 0.018,
                "max": 0.075,
                "yield_min_pct": 100.0,
                "description": "Delayed clock must arm cleanly between 18ms and 75ms",
            },
        ],
    }


def _opposite_corner_divider_spec() -> dict[str, Any]:
    """Voltage divider where all-min/all-max cancel out (ratio=0.5), while opposite corners hit 0.475/0.525."""
    netlist = """
Vin vin 0 DC 10.0
Rtop vin vout {R_TOP}
Rbot vout 0 {R_BOT}
"""
    return {
        "name": "opposite_corner_divider_test",
        "analysis": {"type": "tran", "step": "1u", "stop": "10u"},
        "netlist": netlist,
        "monte_carlo": {
            "runs": 0,
            "seed": 1,
            "include_corners": True,
            "params": {
                "R_TOP": {"nominal": 10000.0, "tol_pct": 5.0},
                "R_BOT": {"nominal": 10000.0, "tol_pct": 5.0},
            },
        },
        "measurements": [
            {"name": "vout_dc", "spice_meas": "meas tran vout_dc FIND v(vout) AT=5u"},
        ],
        "assertions": [
            {
                "metric": "vout_dc",
                "min": 4.90,
                "max": 5.10,
                "yield_min_pct": 100.0,
                "description": "Tight +/-2% window that all-min/all-max pass (5.00V) but opposite corners fail (4.75V/5.25V)",
            }
        ],
    }


def run_self_test(out: Path | None = None) -> int:
    if not shutil.which("ngspice"):
        _emit_report({"self_test": "FAIL", "error": "ngspice not found in PATH"}, EXIT_TOOL_MISSING, out)
        return EXIT_TOOL_MISSING

    rc_base, out_base = run_monte_carlo(_generic_startup_race_spec("rc_startup_baseline", r_delay=47e3, c_delay=100e-9))
    rc_fix, out_fix = run_monte_carlo(_generic_startup_race_spec("rc_startup_fixed", r_delay=100e3, c_delay=470e-9))
    rc_opp, out_opp = run_monte_carlo(_opposite_corner_divider_spec())
    rc_example, out_example = run_monte_carlo(json.loads(EXAMPLE_SPEC))

    ok = (
        rc_base == EXIT_DESIGN_VIOLATION
        and out_base["joint_yield"]["yield_pct"] == 0.0
        and rc_fix == EXIT_PASS
        and out_fix["joint_yield"]["yield_pct"] == 100.0
        and out_fix["total_runs"] == (1 + 8 + 6)  # nominal + 2^3 corners + 6 MC runs
        and rc_opp == EXIT_DESIGN_VIOLATION
        and out_opp["metrics"]["vout_dc"]["min"] < 4.80
        and out_opp["metrics"]["vout_dc"]["max"] > 5.20
        and rc_example == EXIT_VALIDATION_INCOMPLETE
        and out_example.get("reason") == "EXAMPLE_SPEC_UNMODIFIED"
    )
    _emit_report(
        {
            "self_test": "PASS" if ok else "FAIL",
            "baseline_case": {
                "exit_code": rc_base,
                "joint_yield_pct": out_base["joint_yield"]["yield_pct"],
            },
            "fixed_case": {
                "exit_code": rc_fix,
                "total_runs": out_fix["total_runs"],
                "joint_yield_pct": out_fix["joint_yield"]["yield_pct"],
            },
            "opposite_corner_divider_case": {
                "exit_code": rc_opp,
                "vout_range_v": [
                    out_opp["metrics"]["vout_dc"]["min"],
                    out_opp["metrics"]["vout_dc"]["max"],
                ],
            },
            "example_spec_rejected_case": {
                "exit_code": rc_example,
                "reason": out_example.get("reason"),
            },
        },
        0 if ok else 1,
        out,
    )
    return 0 if ok else 1


def _main_inner() -> int:
    parser = argparse.ArgumentParser(
        description="Seeded ngspice Monte Carlo & opposite-corner verification gate for .sim.json specs (v6.1)."
    )
    parser.add_argument("--input", type=Path, help="Path to .sim.json specification")
    parser.add_argument("--ngspice", help="Optional explicit ngspice binary path")
    parser.add_argument("--timeout", type=int, default=30, help="Per-run ngspice timeout in seconds (default: 30)")
    parser.add_argument("--strict", action="store_true", help="Fail closed (exit 4) if k>5 prevents full 2^k vertex enumeration or corners disabled")
    parser.add_argument("--out", type=Path, help="Optional output path for JSON report (also printed to stdout)")
    parser.add_argument("--example-spec", action="store_true", help="Print a minimal JSON specification and exit")
    parser.add_argument("--self-test", action="store_true", help="Run generic ngspice startup + opposite-corner self-tests")
    args = parser.parse_args()

    if args.example_spec:
        print(EXAMPLE_SPEC)
        return 0

    if args.self_test:
        return run_self_test(args.out)

    if not args.input:
        parser.error("--input is required unless --self-test is specified")

    try:
        spec_raw = args.input.read_bytes()
        spec_sha256 = hashlib.sha256(spec_raw).hexdigest()
        spec = json.loads(spec_raw.decode("utf-8"))
    except Exception as exc:
        _emit_report({"status": "VALIDATION_INCOMPLETE", "error": f"Failed to read spec JSON: {exc}"}, EXIT_VALIDATION_INCOMPLETE, args.out)
        return EXIT_VALIDATION_INCOMPLETE

    rc, result = run_monte_carlo(spec, ngspice_bin=args.ngspice, timeout_s=args.timeout, strict=args.strict)
    result["spec_sha256"] = spec_sha256
    _emit_report(result, rc, args.out)
    return rc


def main() -> int:
    try:
        return _main_inner()
    except SystemExit:
        raise
    except Exception as exc:
        print(_report_json({"status": "ERROR", "exit_code": EXIT_VALIDATION_INCOMPLETE, "error": f"{type(exc).__name__}: {exc}"}, EXIT_VALIDATION_INCOMPLETE))
        return EXIT_VALIDATION_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

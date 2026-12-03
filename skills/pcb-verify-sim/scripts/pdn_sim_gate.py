#!/usr/bin/env python3
"""General-purpose ngspice PDN AC impedance & load-step transient gate (v5.1).

Runs real ngspice AC impedance sweep (default 100 Hz .. 100 MHz, >=50 pts/decade)
with automatic fine linear refinement around anti-resonance peaks against Z_target,
plus real ngspice DC-operating-point transient load-step analysis to measure
worst-case voltage droop and overshoot.

Semantic exit codes:
    0 = PASS (all AC Z_target and transient droop/overshoot limits satisfied)
    1 = TOOL_MISSING (ngspice executable not found)
    3 = DESIGN_VIOLATION (Z_PDN exceeds target or transient droop/overshoot exceeds limit)
    4 = VALIDATION_INCOMPLETE / INTERNAL_ERROR (malformed JSON, invalid/NaN inputs,
        timing window error, band gap, empty cap bank, or ngspice failure)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "rail_name": "VDD",
  "v_nom_v": 3.3,
  "f_max_hz": 1000000,
  "z_target_ohm": 0.25,
  "capacitors": [
    {"ref": "C1", "c_uf": 22, "esr_ohm": 0.02, "esl_nh": 1.0}
  ],
  "load_step": {
    "i_high_a": 0.5,
    "max_droop_v": 0.1
  }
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
    findings = report.setdefault("findings", [])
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
EXIT_VIOLATION = 3
EXIT_INCOMPLETE = 4

SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")

ALLOWED_TOP_KEYS = {
    "rail_name",
    "rail",
    "description",
    "notes",
    "v_nom_v",
    "f_min_hz",
    "f_max_hz",
    "points_per_decade",
    "z_target_ohm",
    "target_impedance_ohm",
    "z_target_bands",
    "source",
    "vrm",
    "plane",
    "capacitors",
    "load_step",
}

ALLOWED_SOURCE_KEYS = {"r_ohm", "r_mohm", "l_nh", "description", "notes"}
ALLOWED_PLANE_KEYS = {"c_pf", "c_nf", "esr_ohm", "l_nh", "description"}
ALLOWED_CAP_KEYS = {"label", "ref", "qty", "c_uf", "dc_bias_factor", "esr_ohm", "esl_nh", "l_mount_nh", "notes"}
ALLOWED_BAND_KEYS = {"f_min_hz", "f_max_hz", "z_max_ohm", "label"}
ALLOWED_LOAD_STEP_KEYS = {
    "i_low_a",
    "i_high_a",
    "rise_us",
    "rise_ns",
    "rise_time_ns",
    "fall_us",
    "fall_ns",
    "fall_time_ns",
    "max_droop_v",
    "max_overshoot_v",
    "sim_duration_us",
    "step_delay_us",
    "pulse_width_us",
    "notes",
}


def _finite(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _pos(val: Any) -> float | None:
    f = _finite(val)
    return f if (f is not None and f > 0.0) else None


def _nonneg(val: Any) -> float | None:
    f = _finite(val)
    return f if (f is not None and f >= 0.0) else None


def _strict_int(val: Any) -> int | None:
    if isinstance(val, bool) or not isinstance(val, int):
        return None
    return val


def _check_unknown_keys(obj: dict[str, Any], allowed: set[str], ctx: str) -> str | None:
    extra = sorted(set(obj.keys()) - allowed)
    if extra:
        return f"Unknown key(s) in {ctx}: {', '.join(extra)}"
    return None


def find_ngspice(explicit: str | None = None) -> str | None:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return str(p)
        return shutil.which(explicit)
    return shutil.which("ngspice")


def _check_band_coverage(bands: list[dict[str, float]], f_min: float, f_max: float) -> str | None:
    """Verify z_target_bands fully cover [f_min, f_max] with no uncovered gap."""
    ordered = sorted(bands, key=lambda b: (b["f_min_hz"], b["f_max_hz"]))
    if ordered[0]["f_min_hz"] > f_min * 1.001:
        return f"z_target_bands leaves lower sweep range [{f_min:g}, {ordered[0]['f_min_hz']:g}] Hz uncovered."
    cov_end = ordered[0]["f_max_hz"]
    for b in ordered[1:]:
        if b["f_min_hz"] > cov_end * 1.001:
            return f"z_target_bands has uncovered frequency gap ({cov_end:g} .. {b['f_min_hz']:g} Hz)."
        if b["f_max_hz"] > cov_end:
            cov_end = b["f_max_hz"]
    if cov_end < f_max * 0.999:
        return f"z_target_bands leaves upper sweep range [{cov_end:g}, {f_max:g}] Hz uncovered."
    return None


def validate_spec(spec: Any) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(spec, dict):
        return None, "PDN spec must be a JSON object."
    if _has_example_template_flag(spec):
        return None, "EXAMPLE_SPEC_UNMODIFIED: Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'."

    err_k = _check_unknown_keys(spec, ALLOWED_TOP_KEYS, "spec")
    if err_k:
        return None, err_k

    raw_rail = spec.get("rail_name", spec.get("rail", "VDD"))
    if not isinstance(raw_rail, str):
        return None, "rail_name must be a string."
    rail = raw_rail.strip()
    if not SAFE_NAME_RE.fullmatch(rail):
        return None, f"Invalid rail_name {rail!r}; only [A-Za-z0-9_.-] (max 48 chars) allowed."

    v_nom = _pos(spec.get("v_nom_v"))
    if v_nom is None:
        return None, "v_nom_v must be a finite positive number."

    f_min = _pos(spec.get("f_min_hz", 100.0))
    f_max = _pos(spec.get("f_max_hz", 100e6))
    pts_dec = _strict_int(spec.get("points_per_decade", 60))
    if f_min is None or f_max is None or f_max <= f_min:
        return None, "f_min_hz and f_max_hz must be finite positive with f_max_hz > f_min_hz."
    if pts_dec is None or not (50 <= pts_dec <= 500):
        return None, "points_per_decade must be an integer in [50, 500] to prevent anti-resonance under-sampling."

    # Target impedance: either flat z_target_ohm / target_impedance_ohm or z_target_bands list
    bands: list[dict[str, float]] = []
    if "z_target_bands" in spec and spec["z_target_bands"] is not None:
        raw_bands = spec["z_target_bands"]
        if not isinstance(raw_bands, list) or not raw_bands:
            return None, "z_target_bands must be a non-empty list."
        for i, b in enumerate(raw_bands):
            if not isinstance(b, dict):
                return None, f"z_target_bands[{i}] must be an object."
            ek = _check_unknown_keys(b, ALLOWED_BAND_KEYS, f"z_target_bands[{i}]")
            if ek:
                return None, ek
            bf0 = _pos(b.get("f_min_hz"))
            bf1 = _pos(b.get("f_max_hz"))
            bz = _pos(b.get("z_max_ohm"))
            if bf0 is None or bf1 is None or bz is None or bf1 <= bf0:
                return None, f"Invalid z_target_bands[{i}] range (f_max_hz > f_min_hz > 0) or z_max_ohm (>0)."
            bands.append({"f_min_hz": bf0, "f_max_hz": bf1, "z_max_ohm": bz})
        cov_err = _check_band_coverage(bands, f_min, f_max)
        if cov_err:
            return None, cov_err
    else:
        zt_raw = spec.get("z_target_ohm", spec.get("target_impedance_ohm"))
        zt = _pos(zt_raw)
        if zt is None:
            return None, "Provide finite positive z_target_ohm (or target_impedance_ohm) or z_target_bands."
        bands.append({"f_min_hz": f_min, "f_max_hz": f_max, "z_max_ohm": zt})

    raw_src = spec.get("source", spec.get("vrm"))
    vrm_defaults_used = False
    if raw_src is None:
        src: dict[str, Any] = {}
        vrm_defaults_used = True
    elif isinstance(raw_src, dict):
        src = raw_src
        if "r_ohm" not in src and "r_mohm" not in src and "l_nh" not in src:
            vrm_defaults_used = True
    else:
        return None, "source must be a JSON object."
    ek = _check_unknown_keys(src, ALLOWED_SOURCE_KEYS, "source")
    if ek:
        return None, ek
    if "r_ohm" in src and src["r_ohm"] is not None:
        r_src = _pos(src["r_ohm"])
    elif "r_mohm" in src and src["r_mohm"] is not None:
        r_m = _pos(src["r_mohm"])
        r_src = (r_m * 1e-3) if r_m is not None else None
    else:
        r_src = 0.02
    l_src_nh = _nonneg(src.get("l_nh", 20.0))
    if r_src is None or l_src_nh is None:
        return None, "source.r_ohm/r_mohm (>0) and source.l_nh (>=0) must be finite."

    # Optional power/ground plane inter-plane capacitance
    plane_cfg: dict[str, float] | None = None
    if "plane" in spec and spec["plane"] is not None:
        raw_pl = spec["plane"]
        if not isinstance(raw_pl, dict):
            return None, "plane must be a JSON object."
        ek = _check_unknown_keys(raw_pl, ALLOWED_PLANE_KEYS, "plane")
        if ek:
            return None, ek
        if "c_pf" in raw_pl:
            c_pf = _nonneg(raw_pl.get("c_pf"))
            if c_pf is None:
                return None, "plane.c_pf must be finite non-negative."
            c_plane_f = c_pf * 1e-12
        elif "c_nf" in raw_pl:
            c_nf = _nonneg(raw_pl.get("c_nf"))
            if c_nf is None:
                return None, "plane.c_nf must be finite non-negative."
            c_plane_f = c_nf * 1e-9
        else:
            c_plane_f = 0.0
        pl_esr = _nonneg(raw_pl.get("esr_ohm", 0.005))
        pl_l_nh = _nonneg(raw_pl.get("l_nh", 0.05))
        if pl_esr is None or pl_l_nh is None:
            return None, "plane.esr_ohm and plane.l_nh must be finite non-negative."
        if c_plane_f > 0.0:
            plane_cfg = {"c_f": c_plane_f, "esr_ohm": max(pl_esr, 1e-6), "l_nh": max(pl_l_nh, 1e-4)}

    raw_caps = spec.get("capacitors")
    if not isinstance(raw_caps, list) or len(raw_caps) == 0:
        return None, "capacitors must be a non-empty list."
    caps: list[dict[str, Any]] = []
    for i, c in enumerate(raw_caps):
        if not isinstance(c, dict):
            return None, f"capacitors[{i}] must be an object."
        ek = _check_unknown_keys(c, ALLOWED_CAP_KEYS, f"capacitors[{i}]")
        if ek:
            return None, ek
        qty = _strict_int(c.get("qty", 1))
        if qty is None or qty < 1 or qty > 200:
            return None, f"capacitors[{i}].qty must be an integer in [1, 200]."
        c_uf = _pos(c.get("c_uf"))
        dcb = _pos(c.get("dc_bias_factor", 1.0))
        esr = _nonneg(c.get("esr_ohm", 0.01))
        esl = _nonneg(c.get("esl_nh", 0.6))
        l_mnt = _nonneg(c.get("l_mount_nh", 0.0))
        if c_uf is None or dcb is None or dcb > 1.0 or esr is None or esl is None or l_mnt is None:
            return None, f"Invalid numeric values in capacitors[{i}] (c_uf>0, 0<dc_bias_factor<=1, esr/esl/l_mount>=0)."
        c_eff_uf = c_uf * dcb
        caps.append(
            {
                "label": re.sub(r"[^A-Za-z0-9_]", "_", str(c.get("label", c.get("ref", f"C{i+1}"))))[:24],
                "qty": qty,
                "c_uf": c_uf,
                "dc_bias_factor": dcb,
                "c_eff_uf": c_eff_uf,
                "esr_ohm": max(esr, 1e-6),
                "esl_nh": max(esl + l_mnt, 1e-3),
            }
        )

    ls = spec.get("load_step")
    if not isinstance(ls, dict):
        return None, "load_step must be a JSON object."
    ek = _check_unknown_keys(ls, ALLOWED_LOAD_STEP_KEYS, "load_step")
    if ek:
        return None, ek
    i_low = _nonneg(ls.get("i_low_a", 0.0))
    i_high = _pos(ls.get("i_high_a"))
    if "rise_us" in ls and ls["rise_us"] is not None:
        rise_us = _pos(ls["rise_us"])
    elif "rise_ns" in ls and ls["rise_ns"] is not None:
        r_ns = _pos(ls["rise_ns"])
        rise_us = (r_ns * 1e-3) if r_ns is not None else None
    elif "rise_time_ns" in ls and ls["rise_time_ns"] is not None:
        r_ns = _pos(ls["rise_time_ns"])
        rise_us = (r_ns * 1e-3) if r_ns is not None else None
    else:
        rise_us = 1.0

    if "fall_us" in ls and ls["fall_us"] is not None:
        fall_us = _pos(ls["fall_us"])
    elif "fall_ns" in ls and ls["fall_ns"] is not None:
        f_ns = _pos(ls["fall_ns"])
        fall_us = (f_ns * 1e-3) if f_ns is not None else None
    elif "fall_time_ns" in ls and ls["fall_time_ns"] is not None:
        f_ns = _pos(ls["fall_time_ns"])
        fall_us = (f_ns * 1e-3) if f_ns is not None else None
    else:
        fall_us = rise_us if rise_us is not None else 1.0
    max_droop = _pos(ls.get("max_droop_v"))
    if "max_overshoot_v" in ls and ls["max_overshoot_v"] is not None:
        max_over = _pos(ls["max_overshoot_v"])
        if max_over is None:
            return None, "load_step.max_overshoot_v must be a finite positive number when specified."
    else:
        max_over = None
    sim_us = _pos(ls.get("sim_duration_us", 200.0))
    step_delay_us = _pos(ls.get("step_delay_us", 20.0))
    pulse_width_us = _pos(ls.get("pulse_width_us", 80.0))
    if None in (i_low, i_high, rise_us, fall_us, max_droop, sim_us, step_delay_us, pulse_width_us):
        return None, "load_step parameters must be finite positive (i_low_a >= 0)."
    assert i_low is not None and i_high is not None and rise_us is not None and fall_us is not None
    assert max_droop is not None and sim_us is not None and step_delay_us is not None and pulse_width_us is not None
    if i_high <= i_low:
        return None, "load_step.i_high_a must be greater than i_low_a."

    # Fail-closed timing window validation: full step + pulse + release + settling must occur within sim_duration_us
    t_pulse_end_us = step_delay_us + rise_us + pulse_width_us
    t_full_event_us = t_pulse_end_us + fall_us
    if step_delay_us >= sim_us or t_pulse_end_us >= sim_us or t_full_event_us >= sim_us:
        return None, (
            f"Transient load-step window invalid: step_delay({step_delay_us:g}) + rise({rise_us:g}) + "
            f"pulse_width({pulse_width_us:g}) + fall({fall_us:g}) = {t_full_event_us:g} us "
            f"must be strictly less than sim_duration_us ({sim_us:g} us)."
        )
    if sim_us / min(rise_us, fall_us) > 1e6:
        return None, "Transient sim_duration_us / min(rise_us, fall_us) exceeds 1e6 numerical limit."

    return {
        "rail_name": rail,
        "v_nom_v": v_nom,
        "f_min_hz": f_min,
        "f_max_hz": f_max,
        "points_per_decade": pts_dec,
        "z_target_bands": bands,
        "source": {"r_ohm": r_src, "r_mohm": round(r_src * 1e3, 3), "l_nh": l_src_nh},
        "vrm_defaults_used": vrm_defaults_used,
        "plane": plane_cfg,
        "capacitors": caps,
        "load_step": {
            "i_low_a": i_low,
            "i_high_a": i_high,
            "rise_us": rise_us,
            "fall_us": fall_us,
            "max_droop_v": max_droop,
            "max_overshoot_v": max_over,
            "sim_duration_us": sim_us,
            "step_delay_us": step_delay_us,
            "pulse_width_us": pulse_width_us,
        },
    }, None


def _cap_bank_netlist_lines(caps: list[dict[str, Any]], plane: dict[str, float] | None = None) -> list[str]:
    """Emit parallel RLC branches (one equivalent branch per bank group: C*N, ESR/N, ESL/N)."""
    lines: list[str] = []
    for idx, c in enumerate(caps, 1):
        n = c["qty"]
        c_eq_f = (c["c_eff_uf"] * 1e-6) * n
        esr_eq = c["esr_ohm"] / n
        esl_eq_h = (c["esl_nh"] * 1e-9) / n
        n_r = f"c{idx}_r"
        n_l = f"c{idx}_l"
        lines.append(f"Lcap{idx} rail {n_l} {esl_eq_h:.9e}")
        lines.append(f"Rcap{idx} {n_l} {n_r} {esr_eq:.9e}")
        lines.append(f"Ccap{idx} {n_r} 0 {c_eq_f:.9e}")
    if plane is not None:
        lines.append(f"Lplane rail pl_l {plane['l_nh'] * 1e-9:.9e}")
        lines.append(f"Rplane pl_l pl_r {plane['esr_ohm']:.9e}")
        lines.append(f"Cplane pl_r 0 {plane['c_f']:.9e}")
    return lines


def _z_limit_at_freq(f_hz: float, bands: list[dict[str, float]]) -> float | None:
    limits = [b["z_max_ohm"] for b in bands if b["f_min_hz"] * 0.999999 <= f_hz <= b["f_max_hz"] * 1.000001]
    return min(limits) if limits else None


def _parse_wrdata_two_col(path: Path) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            try:
                x = float(parts[0])
                y = float(parts[1])
                if math.isfinite(x) and math.isfinite(y):
                    pts.append((x, y))
            except ValueError:
                continue
    return pts


def _run_ngspice(ngspice_bin: str, cir_path: Path, cwd: Path, timeout_s: int) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            [ngspice_bin, "-n", "-b", str(cir_path)],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"ngspice timed out after {timeout_s}s"


def _maybe_plot(
    plot_path: Path,
    cfg: dict[str, Any],
    ac_pts: list[tuple[float, float]],
    peaks: list[dict[str, float]],
    tr_pts: list[tuple[float, float]],
    tr_summary: dict[str, Any],
) -> tuple[bool, str | None]:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        fig, axes = plt.subplots(1, 2, figsize=(12.5, 4.8), dpi=150)
        ax = axes[0]
        fs = [p[0] for p in ac_pts]
        zs = [max(p[1], 1e-6) for p in ac_pts]
        ax.loglog(fs, zs, lw=2.0, color="#1565c0", label="|Z_PDN(f)|")
        for b in cfg["z_target_bands"]:
            ax.hlines(
                b["z_max_ohm"],
                b["f_min_hz"],
                b["f_max_hz"],
                colors="#c62828",
                linestyles="--",
                lw=1.6,
                label=f"Z_target={b['z_max_ohm']:.4g} Ω",
            )
        for pk in peaks[:5]:
            ax.plot(pk["freq_hz"], pk["z_ohm"], "o", color="#e65100", ms=6)
        ax.set_xlabel("Frequency (Hz)")
        ax.set_ylabel("|Z_PDN| (Ω)")
        ax.set_title(f"{cfg['rail_name']} PDN AC Impedance")
        ax.grid(True, which="both", alpha=0.35)
        ax.legend(fontsize=8.5)

        ax2 = axes[1]
        ts_us = [p[0] * 1e6 for p in tr_pts]
        vs = [p[1] for p in tr_pts]
        ax2.plot(ts_us, vs, lw=1.8, color="#2e7d32", label="V(rail)")
        v_floor = cfg["v_nom_v"] - cfg["load_step"]["max_droop_v"]
        ax2.axhline(cfg["v_nom_v"], color="#546e7a", ls=":", lw=1.0, label=f"V_nom={cfg['v_nom_v']:.2f} V")
        ax2.axhline(v_floor, color="#c62828", ls="--", lw=1.5, label=f"Min allowed={v_floor:.3f} V")
        ax2.set_xlabel("Time (µs)")
        ax2.set_ylabel("Rail Voltage (V)")
        ax2.set_title(
            f"Load Step {cfg['load_step']['i_low_a']}→{cfg['load_step']['i_high_a']} A "
            f"(Droop={tr_summary['max_droop_mv']:.1f} mV)"
        )
        ax2.grid(True, alpha=0.35)
        ax2.legend(fontsize=8.5)

        plt.tight_layout()
        plot_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(str(plot_path), dpi=150)
        plt.close(fig)
        return True, None
    except Exception as exc:
        return False, f"plot generation failed: {exc}"


def _detect_local_peaks(ac_pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    peaks: list[tuple[float, float]] = []
    for i in range(1, len(ac_pts) - 1):
        z_prev, z_cur, z_next = ac_pts[i - 1][1], ac_pts[i][1], ac_pts[i + 1][1]
        if z_cur >= z_prev and z_cur >= z_next and z_cur > 1.02 * min(z_prev, z_next):
            peaks.append(ac_pts[i])
    peaks.sort(key=lambda p: p[1], reverse=True)
    return peaks


def _merge_ac_points(base_pts: list[tuple[float, float]], extra_pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    combined = sorted(base_pts + extra_pts, key=lambda p: p[0])
    merged: list[tuple[float, float]] = []
    for f_hz, z_ohm in combined:
        if merged and abs(f_hz - merged[-1][0]) <= max(1e-6, 1e-6 * merged[-1][0]):
            if z_ohm > merged[-1][1]:
                merged[-1] = (f_hz, z_ohm)
        else:
            merged.append((f_hz, z_ohm))
    return merged


def run_pdn_gate(
    spec: dict[str, Any],
    ngspice_bin: str | None = None,
    plot_path: Path | None = None,
    timeout_s: int = 120,
) -> tuple[int, dict[str, Any]]:
    # Validate spec BEFORE tool check so invalid inputs always return EXIT_INCOMPLETE (4)
    cfg, err = validate_spec(spec)
    if err or cfg is None:
        rep: dict[str, Any] = {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": err,
        }
        if err and "EXAMPLE_SPEC_UNMODIFIED" in err:
            rep["reason"] = "EXAMPLE_SPEC_UNMODIFIED"
            rep["code"] = "EXAMPLE_SPEC_UNMODIFIED"
        return EXIT_INCOMPLETE, rep

    ng = find_ngspice(ngspice_bin)
    if not ng:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "error": "ngspice executable not found on PATH.",
        }

    with tempfile.TemporaryDirectory(prefix="pdn_sim_gate_") as td:
        tdir = Path(td)
        ac_data = tdir / "ac_z.txt"
        tr_data = tdir / "tr_v.txt"

        # 1. Initial AC Impedance Sweep (0V DC source + 1A AC current probe on rail)
        r_src = cfg["source"]["r_ohm"]
        l_src_h = cfg["source"]["l_nh"] * 1e-9
        base_circuit = [
            "Vsrc src_in 0 DC 0",
            f"Rsrc src_in src_mid {r_src:.9e}",
            f"Lsrc src_mid rail {max(l_src_h, 1e-12):.9e}",
            *_cap_bank_netlist_lines(cfg["capacitors"], plane=cfg["plane"]),
            "Iprobe 0 rail AC 1",
        ]
        ac_lines = [
            f"* PDN AC Impedance Sweep: {cfg['rail_name']}",
            *base_circuit,
            ".control",
            f"ac dec {cfg['points_per_decade']} {cfg['f_min_hz']:.9e} {cfg['f_max_hz']:.9e}",
            "set wr_singlescale",
            f"wrdata {ac_data.name} vm(rail)",
            "quit",
            ".endc",
            ".end",
        ]
        ac_cir = tdir / "pdn_ac.cir"
        ac_cir.write_text("\n".join(ac_lines) + "\n", encoding="utf-8")
        rc_ac, out_ac, err_ac = _run_ngspice(ng, ac_cir, tdir, timeout_s)
        if rc_ac != 0 or not ac_data.exists():
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"ngspice AC sweep failed (rc={rc_ac}): {(err_ac or out_ac)[-300:]}",
            }
        ac_pts = _parse_wrdata_two_col(ac_data)
        if len(ac_pts) < 10:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"Insufficient AC data points ({len(ac_pts)}) returned by ngspice.",
            }

        # 1b. Fine linear refinement around top anti-resonance peaks + band edges (prevents sharp peak miss)
        coarse_peaks = _detect_local_peaks(ac_pts)
        # Also include global maximum and band boundaries in refinement candidates
        max_pt = max(ac_pts, key=lambda p: p[1])
        refine_windows: list[tuple[float, float]] = []
        seen_centers: list[float] = []
        for f_pk, _ in ([max_pt] + coarse_peaks[:6]):
            if any(abs(f_pk - c) / max(c, 1.0) < 0.08 for c in seen_centers):
                continue
            seen_centers.append(f_pk)
            w_lo = max(cfg["f_min_hz"], f_pk * 0.72)
            w_hi = min(cfg["f_max_hz"], f_pk * 1.32)
            if w_hi > w_lo * 1.001:
                refine_windows.append((w_lo, w_hi))
        # Ensure narrow target bands always have dense sampling inside them
        for b in cfg["z_target_bands"]:
            bf0 = max(cfg["f_min_hz"], b["f_min_hz"])
            bf1 = min(cfg["f_max_hz"], b["f_max_hz"])
            if bf1 > bf0:
                pts_in_b = sum(1 for f_hz, _ in ac_pts if bf0 <= f_hz <= bf1)
                if pts_in_b < 5:
                    refine_windows.append((bf0, bf1))

        if refine_windows:
            ref_ctrl = [".control", "set wr_singlescale"]
            ref_files: list[Path] = []
            for idx_w, (w_lo, w_hi) in enumerate(refine_windows[:10], 1):
                rf = tdir / f"ac_ref_{idx_w}.txt"
                ref_files.append(rf)
                ref_ctrl.append(f"ac lin 121 {w_lo:.9e} {w_hi:.9e}")
                ref_ctrl.append(f"wrdata {rf.name} vm(rail)")
            ref_ctrl.extend(["quit", ".endc", ".end"])
            ref_cir = tdir / "pdn_ac_refine.cir"
            ref_cir.write_text("\n".join([f"* PDN AC Peak Refinement: {cfg['rail_name']}", *base_circuit, *ref_ctrl]) + "\n", encoding="utf-8")
            rc_ref, out_ref, err_ref = _run_ngspice(ng, ref_cir, tdir, timeout_s)
            if rc_ref != 0:
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "error": f"ngspice AC peak refinement failed (rc={rc_ref}): {(err_ref or out_ref)[-300:]}",
                }
            extra_pts: list[tuple[float, float]] = []
            for rf in ref_files:
                if rf.exists():
                    extra_pts.extend(_parse_wrdata_two_col(rf))
            ac_pts = _merge_ac_points(ac_pts, extra_pts)

        # 2. Load-Step Transient Netlist (DC operating point startup — no uic artificial ringing!)
        ls = cfg["load_step"]
        t_dur_s = ls["sim_duration_us"] * 1e-6
        t_dly_s = ls["step_delay_us"] * 1e-6
        t_r_s = ls["rise_us"] * 1e-6
        t_f_s = ls["fall_us"] * 1e-6
        t_pw_s = ls["pulse_width_us"] * 1e-6
        t_step_s = max(min(min(t_r_s, t_f_s) / 5.0, t_dur_s / 500.0), 1e-9)
        t_per_s = max(t_dur_s * 2.0, t_dly_s + t_pw_s + t_r_s + t_f_s + 1e-5)

        tr_lines = [
            f"* PDN Load-Step Transient: {cfg['rail_name']}",
            f"Vsrc src_in 0 DC {cfg['v_nom_v']:.9e}",
            f"Rsrc src_in src_mid {r_src:.9e}",
            f"Lsrc src_mid rail {max(l_src_h, 1e-12):.9e}",
            *_cap_bank_netlist_lines(cfg["capacitors"], plane=cfg["plane"]),
            (
                f"Iload rail 0 PULSE({ls['i_low_a']:.9e} {ls['i_high_a']:.9e} "
                f"{t_dly_s:.9e} {t_r_s:.9e} {t_f_s:.9e} {t_pw_s:.9e} {t_per_s:.9e})"
            ),
            ".control",
            f"tran {t_step_s:.9e} {t_dur_s:.9e}",
            "set wr_singlescale",
            f"wrdata {tr_data.name} v(rail)",
            "quit",
            ".endc",
            ".end",
        ]
        tr_cir = tdir / "pdn_tran.cir"
        tr_cir.write_text("\n".join(tr_lines) + "\n", encoding="utf-8")
        rc_tr, out_tr, err_tr = _run_ngspice(ng, tr_cir, tdir, timeout_s)
        if rc_tr != 0 or not tr_data.exists():
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"ngspice transient failed (rc={rc_tr}): {(err_tr or out_tr)[-300:]}",
            }
        tr_pts = _parse_wrdata_two_col(tr_data)
        if len(tr_pts) < 10:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"Insufficient transient points ({len(tr_pts)}) returned by ngspice.",
            }
        if tr_pts[-1][0] < (t_dly_s + t_r_s + t_pw_s + t_f_s) * 0.99:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": "ngspice transient output ended before the load-step pulse and release completed.",
            }

        # Analyze AC impedance & refined anti-resonance peaks
        z_max = -1.0
        f_at_z_max = 0.0
        ac_violations: list[dict[str, float]] = []
        worst_ratio = 0.0
        worst_exceed: dict[str, float] | None = None
        uncovered_count = 0
        for f_hz, z_ohm in ac_pts:
            if z_ohm > z_max:
                z_max = z_ohm
                f_at_z_max = f_hz
            lim = _z_limit_at_freq(f_hz, cfg["z_target_bands"])
            if lim is None:
                uncovered_count += 1
                continue
            ratio = z_ohm / lim
            if ratio > worst_ratio:
                worst_ratio = ratio
            if z_ohm > lim:
                entry = {
                    "freq_hz": round(f_hz, 2),
                    "z_ohm": round(z_ohm, 6),
                    "z_target_ohm": round(lim, 6),
                    "ratio": round(ratio, 3),
                }
                ac_violations.append(entry)
                if worst_exceed is None or z_ohm - lim > worst_exceed["z_ohm"] - worst_exceed["z_target_ohm"]:
                    worst_exceed = entry

        if uncovered_count > 0:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"{uncovered_count} AC frequency points were not covered by z_target_bands.",
            }

        peaks = [{"freq_hz": round(f, 2), "z_ohm": round(z, 6)} for f, z in _detect_local_peaks(ac_pts)]

        # Analyze transient over full DC-settled waveform
        pre_pts = [v for (t, v) in tr_pts if t <= t_dly_s]
        v_pre = pre_pts[-1] if pre_pts else cfg["v_nom_v"]
        step_pts = [(t, v) for (t, v) in tr_pts if t >= t_dly_s]
        if len(step_pts) < 5:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": "Insufficient transient samples after step_delay_us.",
            }
        v_min = min(v for _, v in step_pts)
        v_max = max(v for _, v in step_pts)
        droop_from_nom = max(0.0, cfg["v_nom_v"] - v_min)
        droop_from_pre = max(0.0, v_pre - v_min)
        overshoot_v = max(0.0, v_max - cfg["v_nom_v"])
        overshoot_from_pre_v = max(0.0, v_max - v_pre)

        findings: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        if cfg["vrm_defaults_used"]:
            warnings.append(
                {
                    "code": "VRM_DEFAULTS_USED",
                    "severity": "warning",
                    "r_mohm": round(r_src * 1e3, 3),
                    "l_nh": round(cfg["source"]["l_nh"], 3),
                    "detail": (
                        f"VRM/source omitted from spec; using default VRM impedance "
                        f"(r_mohm={r_src*1e3:.2f} mOhm, l_nh={cfg['source']['l_nh']:.2f} nH)."
                    ),
                }
            )
        f_lo_sample = ac_pts[0][0]
        f_hi_sample = ac_pts[-1][0]
        at_lo_edge = abs(f_at_z_max - f_lo_sample) <= max(1e-6, 1e-4 * f_lo_sample)
        at_hi_edge = abs(f_at_z_max - f_hi_sample) <= max(1e-6, 1e-4 * f_hi_sample)
        if at_lo_edge or at_hi_edge:
            edge_lbl = "low" if at_lo_edge else "high"
            warnings.append(
                {
                    "code": "Z_MAX_AT_BAND_EDGE",
                    "severity": "warning",
                    "edge": edge_lbl,
                    "f_at_z_max_hz": round(f_at_z_max, 2),
                    "f_min_hz": cfg["f_min_hz"],
                    "f_max_hz": cfg["f_max_hz"],
                    "detail": (
                        f"Peak |Z_PDN| occurs at the {edge_lbl} frequency sweep edge ({f_at_z_max:.2f} Hz); "
                        "widen [f_min_hz, f_max_hz] if the true impedance peak lies beyond the swept band."
                    ),
                }
            )
        if worst_exceed is not None:
            findings.append(
                {
                    "rule_id": "PDN_Z_TARGET_EXCEEDED",
                    "severity": "error",
                    "detail": (
                        f"Peak |Z_PDN|={worst_exceed['z_ohm']:.5f} Ω at {worst_exceed['freq_hz']:.1f} Hz "
                        f"exceeds Z_target={worst_exceed['z_target_ohm']:.5f} Ω ({len(ac_violations)} pts over limit)."
                    ),
                    "worst_point": worst_exceed,
                }
            )
        if droop_from_nom > ls["max_droop_v"]:
            findings.append(
                {
                    "rule_id": "PDN_LOAD_STEP_DROOP_EXCEEDED",
                    "severity": "error",
                    "detail": (
                        f"Transient voltage droop {droop_from_nom*1e3:.2f} mV (V_min={v_min:.4f} V) "
                        f"exceeds max_droop_v={ls['max_droop_v']*1e3:.2f} mV."
                    ),
                }
            )
        if ls["max_overshoot_v"] is not None and max(overshoot_v, overshoot_from_pre_v) > ls["max_overshoot_v"]:
            meas_ov = max(overshoot_v, overshoot_from_pre_v)
            findings.append(
                {
                    "rule_id": "PDN_LOAD_STEP_OVERSHOOT_EXCEEDED",
                    "severity": "error",
                    "detail": (
                        f"Transient overshoot {meas_ov*1e3:.2f} mV (V_max={v_max:.4f} V) "
                        f"exceeds max_overshoot_v={ls['max_overshoot_v']*1e3:.2f} mV."
                    ),
                }
            )

        tr_summary = {
            "v_pre_step_v": round(v_pre, 5),
            "v_min_v": round(v_min, 5),
            "v_max_v": round(v_max, 5),
            "max_droop_v": round(droop_from_nom, 5),
            "max_droop_mv": round(droop_from_nom * 1e3, 2),
            "step_droop_from_pre_mv": round(droop_from_pre * 1e3, 2),
            "max_overshoot_v": round(overshoot_v, 5),
            "max_overshoot_mv": round(overshoot_v * 1e3, 2),
            "max_overshoot_from_pre_mv": round(overshoot_from_pre_v * 1e3, 2),
            "limit_droop_mv": round(ls["max_droop_v"] * 1e3, 2),
        }

        plot_info: dict[str, Any] = {}
        if plot_path is not None:
            ok_p, p_err = _maybe_plot(plot_path, cfg, ac_pts, peaks, tr_pts, tr_summary)
            plot_info = {"path": str(plot_path), "generated": ok_p, "error": p_err}

        exit_code = EXIT_VIOLATION if findings else EXIT_PASS
        report = {
            "schema_version": "1.2",
            "tool": "pdn_sim_gate.py",
            "solver": ng,
            "rail_name": cfg["rail_name"],
            "status": "DESIGN_VIOLATION" if findings else "PASS",
            "exit_code": exit_code,
            "vrm": {
                "r_ohm": round(r_src, 6),
                "r_mohm": round(r_src * 1e3, 3),
                "l_nh": round(cfg["source"]["l_nh"], 3),
                "vrm_defaults_used": cfg["vrm_defaults_used"],
            },
            "vrm_defaults_used": cfg["vrm_defaults_used"],
            "ac_impedance": {
                "points_evaluated": len(ac_pts),
                "refinement_windows": len(refine_windows),
                "f_min_hz": cfg["f_min_hz"],
                "f_max_hz": cfg["f_max_hz"],
                "z_max_ohm": round(z_max, 6),
                "f_at_z_max_hz": round(f_at_z_max, 2),
                "worst_z_to_target_ratio": round(worst_ratio, 3),
                "antiresonance_peaks": peaks[:8],
                "violation_point_count": len(ac_violations),
            },
            "transient_load_step": tr_summary,
            "capacitors_effective": [
                {
                    "label": c["label"],
                    "qty": c["qty"],
                    "c_eff_total_uf": round(c["c_eff_uf"] * c["qty"], 4),
                    "esr_eq_ohm": round(c["esr_ohm"] / c["qty"], 6),
                    "esl_eq_nh": round(c["esl_nh"] / c["qty"], 4),
                }
                for c in cfg["capacitors"]
            ],
            "warnings": warnings,
            "findings": findings,
            "plot": plot_info if plot_path is not None else None,
        }
        return exit_code, report


def run_self_test(ngspice_bin: str | None = None, out: Path | None = None) -> int:
    try:
        ng = find_ngspice(ngspice_bin)
        if not ng:
            _emit_report({"self_test": "TOOL_MISSING", "exit_code": EXIT_TOOL_MISSING}, EXIT_TOOL_MISSING, out)
            return EXIT_TOOL_MISSING

        # Case 1: Well-decoupled 3.3V PDN -> PASS (0)
        pass_spec = {
            "rail_name": "VDD_3V3_TEST",
            "v_nom_v": 3.3,
            "f_min_hz": 100.0,
            "f_max_hz": 100e6,
            "points_per_decade": 60,
            "z_target_bands": [
                {"f_min_hz": 100.0, "f_max_hz": 20e6, "z_max_ohm": 0.20},
                {"f_min_hz": 20e6, "f_max_hz": 100e6, "z_max_ohm": 0.60},
            ],
            "source": {"r_ohm": 0.020, "l_nh": 15.0},
            "capacitors": [
                {"label": "BULK_100U", "qty": 2, "c_uf": 100.0, "dc_bias_factor": 0.90, "esr_ohm": 0.035, "esl_nh": 2.5},
                {"label": "MLCC_10U", "qty": 4, "c_uf": 10.0, "dc_bias_factor": 0.65, "esr_ohm": 0.008, "esl_nh": 0.8},
                {"label": "MLCC_100N", "qty": 8, "c_uf": 0.1, "dc_bias_factor": 0.85, "esr_ohm": 0.015, "esl_nh": 0.45},
            ],
            "load_step": {
                "i_low_a": 0.1,
                "i_high_a": 2.0,
                "rise_us": 1.0,
                "max_droop_v": 0.12,
                "max_overshoot_v": 0.12,
                "sim_duration_us": 120.0,
                "step_delay_us": 15.0,
                "pulse_width_us": 50.0,
            },
        }

        # Case 2: Under-decoupled high-impedance PDN -> DESIGN_VIOLATION (3)
        fail_spec = {
            "rail_name": "VDD_WEAK_TEST",
            "v_nom_v": 5.0,
            "f_min_hz": 100.0,
            "f_max_hz": 100e6,
            "points_per_decade": 60,
            "z_target_ohm": 0.05,
            "source": {"r_ohm": 0.15, "l_nh": 150.0},
            "capacitors": [
                {"label": "SINGLE_1U", "qty": 1, "c_uf": 1.0, "dc_bias_factor": 0.5, "esr_ohm": 0.02, "esl_nh": 1.2},
            ],
            "load_step": {
                "i_low_a": 0.0,
                "i_high_a": 3.0,
                "rise_us": 0.5,
                "max_droop_v": 0.15,
                "sim_duration_us": 100.0,
                "step_delay_us": 10.0,
                "pulse_width_us": 40.0,
            },
        }

        # Case 3: Invalid empty caps -> VALIDATION_INCOMPLETE (4)
        bad_spec = {"rail_name": "BAD", "v_nom_v": 3.3, "z_target_ohm": 0.1, "capacitors": [], "load_step": {}}

        # Case 4 (P0 regression): Load step occurs AFTER sim_duration_us -> VALIDATION_INCOMPLETE (4)
        step_outside_spec = json.loads(json.dumps(pass_spec))
        step_outside_spec["load_step"]["sim_duration_us"] = 5.0
        step_outside_spec["load_step"]["step_delay_us"] = 20.0

        # Case 5 (P0 regression): Negative max_overshoot_v must NOT be silently ignored -> exit 4
        neg_over_spec = json.loads(json.dumps(pass_spec))
        neg_over_spec["load_step"]["max_overshoot_v"] = -0.02

        # Case 6 (P1 regression): Uncovered gap in z_target_bands -> exit 4
        gap_band_spec = json.loads(json.dumps(pass_spec))
        gap_band_spec["z_target_bands"] = [
            {"f_min_hz": 100.0, "f_max_hz": 1e6, "z_max_ohm": 0.20},
            {"f_min_hz": 10e6, "f_max_hz": 100e6, "z_max_ohm": 0.60},
        ]

        # Case 7 (P0 regression): Sharp low-ESR MLCC anti-resonance peak capture (~0.30 Ω) -> exit 3
        sharp_peak_spec = {
            "rail_name": "VDD_SHARP_AR",
            "v_nom_v": 3.3,
            "f_min_hz": 100.0,
            "f_max_hz": 50e6,
            "points_per_decade": 50,
            "z_target_ohm": 0.25,
            "source": {"r_ohm": 0.015, "l_nh": 20.0},
            "capacitors": [
                {"label": "C_10U_LOW_ESR", "qty": 1, "c_uf": 10.0, "esr_ohm": 0.002, "esl_nh": 1.0},
                {"label": "C_100N_LOW_ESR", "qty": 1, "c_uf": 0.1, "esr_ohm": 0.003, "esl_nh": 0.5},
            ],
            "load_step": {
                "i_low_a": 0.1,
                "i_high_a": 0.5,
                "rise_us": 1.0,
                "max_droop_v": 0.50,
                "sim_duration_us": 100.0,
                "step_delay_us": 10.0,
                "pulse_width_us": 40.0,
            },
        }

        rc1, r1 = run_pdn_gate(pass_spec, ngspice_bin=ng)
        rc2, r2 = run_pdn_gate(fail_spec, ngspice_bin=ng)
        rc3, _ = run_pdn_gate(bad_spec, ngspice_bin=ng)
        rc4, _ = run_pdn_gate(step_outside_spec, ngspice_bin=ng)
        rc5, _ = run_pdn_gate(neg_over_spec, ngspice_bin=ng)
        rc6, _ = run_pdn_gate(gap_band_spec, ngspice_bin=ng)
        rc7, r7 = run_pdn_gate(sharp_peak_spec, ngspice_bin=ng)
        rc8, r8 = run_pdn_gate(json.loads(EXAMPLE_SPEC), ngspice_bin=ng)

        sharp_z = (r7.get("ac_impedance") or {}).get("z_max_ohm") or 0.0
        ok = (
            rc1 == EXIT_PASS
            and rc2 == EXIT_VIOLATION
            and rc3 == EXIT_INCOMPLETE
            and rc4 == EXIT_INCOMPLETE
            and rc5 == EXIT_INCOMPLETE
            and rc6 == EXIT_INCOMPLETE
            and rc7 == EXIT_VIOLATION
            and sharp_z > 0.28
            and rc8 == EXIT_INCOMPLETE
            and r8.get("reason") == "EXAMPLE_SPEC_UNMODIFIED"
        )
        out_rep = {
            "self_test": "PASS" if ok else "FAIL",
            "cases": {
                "healthy_pdn": {"expected_rc": EXIT_PASS, "actual_rc": rc1, "z_max_ohm": r1.get("ac_impedance", {}).get("z_max_ohm"), "droop_mv": r1.get("transient_load_step", {}).get("max_droop_mv")},
                "violating_pdn": {"expected_rc": EXIT_VIOLATION, "actual_rc": rc2, "findings_count": len(r2.get("findings", []))},
                "invalid_empty_caps": {"expected_rc": EXIT_INCOMPLETE, "actual_rc": rc3},
                "step_after_duration_rejected": {"expected_rc": EXIT_INCOMPLETE, "actual_rc": rc4},
                "negative_overshoot_rejected": {"expected_rc": EXIT_INCOMPLETE, "actual_rc": rc5},
                "band_gap_rejected": {"expected_rc": EXIT_INCOMPLETE, "actual_rc": rc6},
                "sharp_antiresonance_captured": {"expected_rc": EXIT_VIOLATION, "actual_rc": rc7, "z_max_ohm": sharp_z, "f_at_z_max_hz": r7.get("ac_impedance", {}).get("f_at_z_max_hz")},
                "example_spec_rejected": {"expected_rc": EXIT_INCOMPLETE, "actual_rc": rc8, "reason": r8.get("reason")},
            },
        }
        _emit_report(out_rep, EXIT_PASS if ok else EXIT_INCOMPLETE, out)
        return EXIT_PASS if ok else EXIT_INCOMPLETE
    except Exception as exc:
        _emit_report({"self_test": "FAIL", "status": "INTERNAL_ERROR", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}, EXIT_INCOMPLETE, out)
        return EXIT_INCOMPLETE


def main() -> int:
    try:
        ap = argparse.ArgumentParser(description="ngspice PDN AC impedance & load-step transient gate (v6.1).")
        ap.add_argument("--spec", type=Path, help="Path to pdn_spec.json")
        ap.add_argument("--plot", type=Path, default=None, help="Optional PNG output path for AC + transient plot")
        ap.add_argument("--ngspice", default=None, help="Explicit ngspice binary path")
        ap.add_argument("--timeout", type=int, default=120, help="Per-run ngspice timeout in seconds")
        ap.add_argument("--out", type=Path, help="Optional output path for JSON report (also printed to stdout)")
        ap.add_argument("--example-spec", action="store_true", help="Print a minimal JSON specification and exit")
        ap.add_argument("--self-test", action="store_true", help="Run live ngspice self-tests (PASS/VIOLATION/INCOMPLETE)")
        args = ap.parse_args()

        if args.example_spec:
            print(EXAMPLE_SPEC)
            return 0

        if args.self_test:
            return run_self_test(args.ngspice, args.out)

        if not args.spec or not args.spec.is_file():
            _emit_report({"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": "Missing or unreadable --spec file."}, EXIT_INCOMPLETE, args.out)
            return EXIT_INCOMPLETE

        try:
            spec_raw = args.spec.read_bytes()
            spec_sha256 = hashlib.sha256(spec_raw).hexdigest()
            spec = json.loads(spec_raw.decode("utf-8"))
        except Exception as exc:
            _emit_report({"status": "VALIDATION_INCOMPLETE", "exit_code": EXIT_INCOMPLETE, "error": f"Invalid JSON: {exc}"}, EXIT_INCOMPLETE, args.out)
            return EXIT_INCOMPLETE

        rc, report = run_pdn_gate(spec, ngspice_bin=args.ngspice, plot_path=args.plot, timeout_s=args.timeout)
        report["spec_sha256"] = spec_sha256
        _emit_report(report, rc, args.out)
        return rc
    except Exception as exc:
        print(_report_json({"status": "INTERNAL_ERROR", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}, EXIT_INCOMPLETE))
        return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

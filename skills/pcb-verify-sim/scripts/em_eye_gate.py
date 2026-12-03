#!/usr/bin/env python3
"""Universal High-Speed & Full-Speed Channel EM + Eye Diagram Verification Gate (v5.1).

Evaluates differential or single-ended PCB channels end-to-end using:
  1. Direct Touchstone (.s4p / .s2p) S-parameters (with mandatory bandwidth >= 2*f_Nyquist
     and strict passivity sigma_max(S) <= 1.0 verification), OR
  2. Cross-section 2D EM synthesis via `lineforge solve` + causal Djordjevic-Sarkar
     dielectric dispersion + skin-effect RLGC + passive unitary intra-pair skew &
     lumped ESD/MUX/via parasitics.
  3. Dual time-domain eye engines (`--engine auto|pybert|lti`):
     - `pybert`: Headless PyBERT 11.2+ + scikit-rf (for bit_rate_gbps >= 0.1 Gbps).
     - `lti`: Causal frequency-domain loaded transfer function + FFT impulse response +
       PRBS NRZ convolution (for sub-100 Mbps interfaces like 12 Mbps USB FS, CAN-FD,
       SPI, I2S, or whenever `--engine lti` is selected).
  4. True transmitted-bit PRBS alignment via cross-correlation for non-circular BER,
     signed worst-case eye height `min(V|1) - max(V|0)`, interpolated eye width, and
     Dual-Dirac BER=1e-12 eye width gating.

Exit codes (unified fail-closed contract):
  0 = PASS (all eye height/width, BER, insertion-loss, and impedance checks met)
  1 = TOOL_MISSING (required lineforge or PyBERT/scikit-rf environment not found)
  3 = DESIGN_VIOLATION (eye height/width mask breach, bit errors, IL or Zdiff violation)
  4 = VALIDATION_INCOMPLETE / INTERNAL_ERROR (malformed/NaN spec, insufficient Touchstone
      bandwidth, non-passive S-matrix, solver error, or uncaught exception)

Pure JSON is always written to stdout. No project- or host-specific paths are hardcoded.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "link": {"name": "data_pair", "bit_rate_mbps": 50},
  "channel": {
    "lineforge": {
      "type": "edge_coupled_diff_microstrip",
      "w_mm": 0.25, "s_mm": 0.18,
      "h_mm": 0.2, "length_mm": 40
    }
  },
  "mask": {"min_eye_height_mv": 200, "min_eye_width_ui": 0.5}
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
EXIT_DESIGN_VIOLATION = 3
EXIT_INCOMPLETE = 4

PYBERT_MIN_BITRATE_GBPS = 0.1
MAX_NBITS = 200000
PASSIVITY_TOL = 1e-4

VALID_LINEFORGE_TYPES = {
    "broadside_coupled_diff_stripline",
    "cpwg",
    "edge_coupled_diff_microstrip",
    "edge_coupled_diff_stripline",
    "embedded_microstrip",
    "microstrip",
    "stripline_asymmetric",
    "stripline_symmetric",
    "three_wire",
}

DIFF_LINEFORGE_TYPES = {
    "broadside_coupled_diff_stripline",
    "edge_coupled_diff_microstrip",
    "edge_coupled_diff_stripline",
}

# Dual-Dirac Q-factor for BER = 1e-12 (2 * Q(1e-12) = 14.069)
Q_BER_1E12_PP = 14.069

INTERFACE_PRESETS: dict[str, dict[str, Any]] = {
    "usb2_fs": {
        "link": {"name": "USB2_FS", "bit_rate_mbps": 12.0, "z_diff_ohm": 90.0},
        "tx": {"vod_v": 3.0, "rs_ohm": 90.0, "cout_pf": 2.0, "rise_time_ui": 0.12},
        "rx": {"rin_ohm": 90.0, "cin_pf": 2.0, "bw_ghz": 0.15, "ctle_enable": False},
        "mask": {
            "min_eye_height_mv": 800.0,
            "min_eye_width_ui": 0.65,
            "max_bit_errors": 0,
            "max_nyquist_il_db": 3.0,
            "z_diff_target_ohm": 90.0,
            "z_diff_tol_pct": 15.0,
        },
    },
    "usb2_hs": {
        "link": {"name": "USB2_HS", "bit_rate_mbps": 480.0, "z_diff_ohm": 90.0},
        "tx": {"vod_v": 0.8, "rs_ohm": 90.0, "cout_pf": 1.0, "rise_time_ui": 0.24},
        "rx": {"rin_ohm": 90.0, "cin_pf": 1.0, "bw_ghz": 1.5, "ctle_enable": False},
        "mask": {
            "min_eye_height_mv": 200.0,
            "min_eye_width_ui": 0.60,
            "max_bit_errors": 0,
            "max_nyquist_il_db": 4.0,
            "z_diff_target_ohm": 90.0,
            "z_diff_tol_pct": 10.0,
        },
    },
    "can_fd": {
        "link": {"name": "CAN_FD", "bit_rate_mbps": 5.0, "z_diff_ohm": 120.0},
        "tx": {"vod_v": 2.0, "rs_ohm": 120.0, "cout_pf": 10.0, "rise_time_ui": 0.15},
        "rx": {"rin_ohm": 120.0, "cin_pf": 10.0, "bw_ghz": 0.05, "ctle_enable": False},
        "mask": {
            "min_eye_height_mv": 500.0,
            "min_eye_width_ui": 0.60,
            "max_bit_errors": 0,
            "max_nyquist_il_db": 3.0,
            "z_diff_target_ohm": 120.0,
            "z_diff_tol_pct": 10.0,
        },
    },
    "rs485": {
        "link": {"name": "RS485", "bit_rate_mbps": 10.0, "z_diff_ohm": 120.0},
        "tx": {"vod_v": 2.0, "rs_ohm": 120.0, "cout_pf": 5.0, "rise_time_ui": 0.15},
        "rx": {"rin_ohm": 120.0, "cin_pf": 5.0, "bw_ghz": 0.10, "ctle_enable": False},
        "mask": {
            "min_eye_height_mv": 400.0,
            "min_eye_width_ui": 0.60,
            "max_bit_errors": 0,
            "max_nyquist_il_db": 3.0,
            "z_diff_target_ohm": 120.0,
            "z_diff_tol_pct": 10.0,
        },
    },
}


def _finite(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _finite_pos(val: Any) -> float | None:
    f = _finite(val)
    return f if (f is not None and f > 0.0) else None


def _finite_nonneg(val: Any) -> float | None:
    f = _finite(val)
    return f if (f is not None and f >= 0.0) else None


def _strict_int(val: Any) -> int | None:
    if isinstance(val, bool) or not isinstance(val, int):
        return None
    return val


def _probe_pybert_python(py_bin: str) -> bool:
    if not py_bin or not Path(py_bin).exists():
        return False
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    try:
        p = subprocess.run(
            [py_bin, "-c", "import pybert.pybert, skrf, numpy, scipy"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )
        return p.returncode == 0
    except Exception:
        return False


def discover_pybert_python(explicit: str | None = None) -> str | None:
    """Locate a Python executable capable of importing `pybert.pybert` and `skrf`."""
    if explicit:
        resolved = shutil.which(explicit) or explicit
        return resolved if _probe_pybert_python(resolved) else None

    candidates: list[str] = [sys.executable]
    env_py = os.environ.get("PYBERT_PYTHON")
    if env_py:
        candidates.append(env_py)
    for name in ("pybert-python", "si-python"):
        found = shutil.which(name)
        if found:
            candidates.append(found)

    home = Path.home()
    venvs_root = home / ".local" / "share" / "pcb-tools" / "venvs"
    for rel in (
        venvs_root / "si-heavy" / "bin" / "python",
        venvs_root / "si" / "bin" / "python",
        venvs_root / "pybert" / "bin" / "python",
    ):
        candidates.append(str(rel))
    if venvs_root.is_dir():
        for p in sorted(venvs_root.glob("*/bin/python")):
            if str(p) not in candidates:
                candidates.append(str(p))
    candidates.append(str(home / ".venv" / "bin" / "python"))

    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        if _probe_pybert_python(cand):
            return cand
    return None


def find_lineforge(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit if Path(explicit).exists() else shutil.which(explicit)
    found = shutil.which("lineforge")
    if found:
        return found
    for cand in (
        Path.home() / ".local" / "bin" / "lineforge",
        Path("/usr/local/bin/lineforge"),
    ):
        if cand.exists():
            return str(cand)
    return None


def validate_and_normalize_spec(
    raw: dict[str, Any],
    touchstone_override: Path | None = None,
    stackup_override: dict[str, Any] | None = None,
    spec_dir: Path | None = None,
) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    warnings: list[str] = []
    if _has_example_template_flag(raw):
        return None, "EXAMPLE_SPEC_UNMODIFIED: Unmodified --example-spec template detected ('_example_template': true). Customize for your design and remove '_example_template'.", warnings
    if not isinstance(raw, dict):
        return None, "Spec root must be a JSON object.", warnings

    raw_preset = raw.get("preset")
    if raw_preset is None and isinstance(raw.get("link"), dict):
        raw_preset = raw["link"].get("preset")
    preset_name: str | None = None
    preset_cfg: dict[str, Any] = {}
    if raw_preset is not None:
        if not isinstance(raw_preset, str) or raw_preset.strip().lower() not in INTERFACE_PRESETS:
            return None, f"Unsupported preset {raw_preset!r}. Valid presets: {sorted(INTERFACE_PRESETS)}", warnings
        preset_name = raw_preset.strip().lower()
        preset_cfg = INTERFACE_PRESETS[preset_name]

    link_raw = raw.get("link")
    channel_raw = raw.get("channel")
    mask_raw = raw.get("mask")
    tx_raw = raw.get("tx")
    rx_raw = raw.get("rx")
    par_raw = raw.get("parasitics")

    if link_raw is not None and not isinstance(link_raw, dict):
        return None, "'link' must be a JSON object.", warnings
    if mask_raw is not None and not isinstance(mask_raw, dict):
        return None, "'mask' must be a JSON object.", warnings
    if preset_name is None and (not isinstance(link_raw, dict) or not isinstance(mask_raw, dict)):
        return None, "'link' and 'mask' must be JSON objects (or specify a valid 'preset').", warnings
    if channel_raw is not None and not isinstance(channel_raw, dict):
        return None, "'channel' must be a JSON object.", warnings
    if tx_raw is not None and not isinstance(tx_raw, dict):
        return None, "'tx' must be a JSON object.", warnings
    if rx_raw is not None and not isinstance(rx_raw, dict):
        return None, "'rx' must be a JSON object.", warnings
    if par_raw is not None and not isinstance(par_raw, dict):
        return None, "'parasitics' must be a JSON object.", warnings

    link = {**preset_cfg.get("link", {}), **(link_raw or {})}
    mask_user = dict(mask_raw or {})
    mask = {**preset_cfg.get("mask", {}), **mask_user}
    channel = dict(channel_raw or {})
    tx_omitted = tx_raw is None or (isinstance(tx_raw, dict) and len(tx_raw) == 0)
    tx = {**preset_cfg.get("tx", {}), **(tx_raw or {})}
    rx = {**preset_cfg.get("rx", {}), **(rx_raw or {})}
    parasitics = dict(par_raw or {})

    if tx_omitted and preset_name is None:
        warnings.append(
            "TX_DEFAULTS_USED: 'tx' was omitted from spec; using generic defaults "
            "(vod_v=0.8 V, rs_ohm=z_diff_ohm, cout_pf=0.5 pF, rise_time_ui=0.15). "
            "Provide explicit 'tx' parameters or a standard 'preset' (usb2_fs|usb2_hs|can_fd|rs485)."
        )

    # Bit rate (supports bit_rate_gbps or bit_rate_mbps)
    bit_rate_gbps = _finite_pos(link.get("bit_rate_gbps"))
    if bit_rate_gbps is None and "bit_rate_mbps" in link:
        mbps = _finite_pos(link.get("bit_rate_mbps"))
        bit_rate_gbps = (mbps / 1000.0) if mbps is not None else None
    if bit_rate_gbps is None:
        return None, "link.bit_rate_gbps (or link.bit_rate_mbps) must be a finite positive number.", warnings

    nbits = _strict_int(link.get("nbits", 2000))
    if nbits is None or nbits < 500 or nbits > MAX_NBITS:
        return None, f"link.nbits must be an integer in [500, {MAX_NBITS}].", warnings
    eye_bits = _strict_int(link.get("eye_bits", min(600, max(200, nbits // 3))))
    nspui = _strict_int(link.get("nspui", 32))
    if eye_bits is None or eye_bits < 100 or eye_bits >= nbits:
        return None, "link.eye_bits must be an integer in [100, nbits).", warnings
    if nspui is None or nspui < 16 or nspui > 256:
        return None, "link.nspui must be an integer in [16, 256].", warnings

    # Reference differential impedance
    z_ref = _finite_pos(link.get("z_diff_ohm", channel.get("z_diff_target_ohm", 100.0)))
    if z_ref is None:
        return None, "link.z_diff_ohm must be finite positive.", warnings

    # TX / RX parameters
    vod = _finite_pos(tx.get("vod_v", 0.8))
    tx_rs = _finite_pos(tx.get("rs_ohm", z_ref))
    tx_cout_pf = _finite_nonneg(tx.get("cout_pf", 0.5))
    tx_rj_ps = _finite_nonneg(tx.get("rj_ps", 0.0))
    tx_dj_ps = _finite_nonneg(tx.get("dj_ps", 0.0))
    tx_trise_ui = _finite_pos(tx.get("rise_time_ui", 0.15))
    rx_rin = _finite_pos(rx.get("rin_ohm", z_ref))
    rx_cin_pf = _finite_nonneg(rx.get("cin_pf", 0.5))
    rx_bw_ghz = _finite_pos(rx.get("bw_ghz", max(bit_rate_gbps * 3.0, 0.25)))
    rx_noise_rms_v = _finite_nonneg(rx.get("noise_rms_v", 0.002))
    ctle_enable = bool(rx.get("ctle_enable", False))
    ctle_peak_freq_ghz = _finite_pos(rx.get("ctle_peak_freq_ghz", max(bit_rate_gbps * 0.5, 0.25)))
    ctle_peak_mag_db = _finite_nonneg(rx.get("ctle_peak_mag_db", 3.0))

    if None in (
        vod,
        tx_rs,
        tx_cout_pf,
        tx_rj_ps,
        tx_dj_ps,
        tx_trise_ui,
        rx_rin,
        rx_cin_pf,
        rx_bw_ghz,
        rx_noise_rms_v,
        ctle_peak_freq_ghz,
        ctle_peak_mag_db,
    ):
        return None, "Invalid or non-finite numeric parameter in tx/rx configuration.", warnings

    # Mask parameters
    min_eh_mv = _finite_pos(mask.get("min_eye_height_mv"))
    min_ew_ui = _finite_pos(mask.get("min_eye_width_ui"))
    max_ber_errs = _strict_int(mask.get("max_bit_errors", 0))
    if min_eh_mv is None or min_ew_ui is None or min_ew_ui >= 1.0:
        return None, "mask.min_eye_height_mv (>0) and mask.min_eye_width_ui (0 < w < 1) are required.", warnings
    if max_ber_errs is None or max_ber_errs < 0:
        return None, "mask.max_bit_errors must be a non-negative integer.", warnings

    max_nyq_il_db = _finite_pos(mask["max_nyquist_il_db"]) if "max_nyquist_il_db" in mask else None
    if "max_nyquist_il_db" in mask and max_nyq_il_db is None:
        return None, "mask.max_nyquist_il_db must be finite positive (loss magnitude in dB).", warnings

    z_target = _finite_pos(mask.get("z_diff_target_ohm", channel.get("z_diff_target_ohm")))
    z_tol_pct = _finite_pos(mask.get("z_diff_tol_pct", channel.get("z_diff_tol_pct")))
    z_mask_explicit = ("z_diff_target_ohm" in mask_user) or ("z_diff_tol_pct" in mask_user)
    if z_mask_explicit and (z_target is None or z_tol_pct is None):
        return None, "z_diff_target_ohm and z_diff_tol_pct must both be finite positive when specified.", warnings

    # Parasitics
    esd_cap_pf = _finite_nonneg(parasitics.get("esd_cap_pf", 0.0))
    mux_cap_pf = _finite_nonneg(parasitics.get("mux_cap_pf", 0.0))
    mux_r_ohm = _finite_nonneg(parasitics.get("mux_r_ohm", 0.0))
    via_cap_pf = _finite_nonneg(parasitics.get("via_cap_pf", 0.0))
    skew_ps = _finite_nonneg(parasitics.get("skew_ps", 0.0))
    skew_mm = _finite_nonneg(parasitics.get("skew_mm", 0.0))
    if None in (esd_cap_pf, mux_cap_pf, mux_r_ohm, via_cap_pf, skew_ps, skew_mm):
        return None, "All parasitics values must be finite non-negative numbers.", warnings

    # Determine channel source: Touchstone vs lineforge cross-section
    ts_path: Path | None = touchstone_override
    if ts_path is None and channel.get("touchstone"):
        raw_ts = Path(str(channel["touchstone"]))
        if not raw_ts.is_absolute() and spec_dir is not None and (spec_dir / raw_ts).exists():
            ts_path = spec_dir / raw_ts
        else:
            ts_path = raw_ts

    lf_cfg: dict[str, Any] | None = None
    if stackup_override is not None:
        if not isinstance(stackup_override, dict):
            return None, "Stackup override JSON must be an object.", warnings
        lf_cfg = dict(stackup_override)
    elif isinstance(channel.get("lineforge"), dict):
        lf_cfg = dict(channel["lineforge"])
    elif isinstance(channel.get("geometry"), dict):
        lf_cfg = dict(channel["geometry"])

    if ts_path is None and lf_cfg is None:
        return None, "Channel requires either --touchstone / channel.touchstone or --stackup / channel.lineforge.", warnings

    if ts_path is not None:
        if not ts_path.exists():
            return None, f"Touchstone file not found: {ts_path}", warnings
        if z_mask_explicit:
            return None, "mask.z_diff_target_ohm/z_diff_tol_pct cannot be verified in Touchstone-only mode (provide lineforge geometry or remove Zdiff mask).", warnings
        mode = "touchstone"
        lf_norm = None
    else:
        mode = "lineforge"
        assert lf_cfg is not None
        gtype = str(lf_cfg.get("type", "edge_coupled_diff_microstrip"))
        if gtype not in VALID_LINEFORGE_TYPES:
            return None, f"Unsupported lineforge geometry type '{gtype}'. Valid: {sorted(VALID_LINEFORGE_TYPES)}", warnings
        w_mm = _finite_pos(lf_cfg.get("w_mm", lf_cfg.get("W_mm")))
        h_mm = _finite_pos(lf_cfg.get("h_mm", lf_cfg.get("H_mm")))
        t_mm = _finite_pos(lf_cfg.get("t_mm", lf_cfg.get("T_mm", 0.035)))
        er = _finite_pos(lf_cfg.get("er", 4.4))
        tan_d = _finite_nonneg(lf_cfg.get("tan_delta", 0.02))
        length_mm = _finite_pos(lf_cfg.get("length_mm", channel.get("length_mm")))
        s_mm = _finite_pos(lf_cfg.get("s_mm", lf_cfg.get("S_mm"))) if gtype in DIFF_LINEFORGE_TYPES or gtype == "cpwg" else _finite_nonneg(lf_cfg.get("s_mm", 0.0))
        rough_um = _finite_nonneg(lf_cfg.get("roughness_um", 0.5))
        f_eval_ghz = _finite_pos(lf_cfg.get("f_eval_ghz", max(bit_rate_gbps * 0.5, 0.05)))

        if None in (w_mm, h_mm, t_mm, er, tan_d, length_mm, s_mm, rough_um, f_eval_ghz):
            return None, "Invalid or missing numeric parameter in lineforge/stackup geometry (w_mm, h_mm, length_mm, s_mm, er, tan_delta).", warnings
        lf_norm = {
            "type": gtype,
            "w_mm": w_mm,
            "s_mm": s_mm,
            "h_mm": h_mm,
            "t_mm": t_mm,
            "er": er,
            "tan_delta": tan_d,
            "length_mm": length_mm,
            "roughness_um": rough_um,
            "f_eval_ghz": f_eval_ghz,
        }

    port_conv = str(channel.get("port_convention", "1to2_3to4")).lower()
    renumber = bool(channel.get("renumber", port_conv in ("1to3_2to4", "1=>3/2=>4")))

    return {
        "preset": preset_name,
        "tx_defaults_used": bool(tx_omitted and preset_name is None),
        "mode": mode,
        "touchstone": str(ts_path.resolve()) if ts_path is not None else None,
        "lineforge": lf_norm,
        "renumber": renumber,
        "link": {
            "name": str(link.get("name", "HS_CHANNEL"))[:48],
            "bit_rate_gbps": bit_rate_gbps,
            "nbits": nbits,
            "eye_bits": eye_bits,
            "nspui": nspui,
            "z_diff_ohm": z_ref,
        },
        "tx": {
            "vod_v": vod,
            "rs_ohm": tx_rs,
            "cout_pf": tx_cout_pf,
            "rj_ps": tx_rj_ps,
            "dj_ps": tx_dj_ps,
            "rise_time_ui": tx_trise_ui,
        },
        "rx": {
            "rin_ohm": rx_rin,
            "cin_pf": rx_cin_pf,
            "bw_ghz": rx_bw_ghz,
            "noise_rms_v": rx_noise_rms_v,
            "ctle_enable": ctle_enable,
            "ctle_peak_freq_ghz": ctle_peak_freq_ghz,
            "ctle_peak_mag_db": ctle_peak_mag_db,
        },
        "parasitics": {
            "esd_cap_pf": esd_cap_pf,
            "mux_cap_pf": mux_cap_pf,
            "mux_r_ohm": mux_r_ohm,
            "via_cap_pf": via_cap_pf,
            "skew_ps": skew_ps,
            "skew_mm": skew_mm,
        },
        "mask": {
            "min_eye_height_mv": min_eh_mv,
            "min_eye_width_ui": min_ew_ui,
            "max_bit_errors": max_ber_errs,
            "max_nyquist_il_db": max_nyq_il_db,
            "z_diff_target_ohm": z_target,
            "z_diff_tol_pct": z_tol_pct,
        },
    }, None, warnings


def run_lineforge_solve(lf_bin: str, lf_cfg: dict[str, Any], timeout_s: int = 60) -> tuple[dict[str, Any] | None, str | None]:
    cmd = [
        lf_bin,
        "solve",
        "--type",
        lf_cfg["type"],
        "--W",
        f"{lf_cfg['w_mm']:.6f}mm",
        "--H",
        f"{lf_cfg['h_mm']:.6f}mm",
        "--T",
        f"{lf_cfg['t_mm']:.6f}mm",
        "--er",
        f"{lf_cfg['er']:.6f}",
        "--tan-delta",
        f"{lf_cfg['tan_delta']:.6f}",
        "-f",
        f"{lf_cfg['f_eval_ghz']:.6f}GHz",
        "-o",
        "json",
    ]
    if lf_cfg["type"] in DIFF_LINEFORGE_TYPES or lf_cfg["type"] == "cpwg":
        cmd.extend(["--S", f"{lf_cfg['s_mm']:.6f}mm"])

    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return None, f"lineforge timed out after {timeout_s}s."
    except Exception as exc:
        return None, f"Failed to execute lineforge: {exc}"

    if p.returncode != 0:
        return None, f"lineforge failed (rc={p.returncode}): {(p.stderr or p.stdout)[-300:]}"

    try:
        data = json.loads(p.stdout)
    except json.JSONDecodeError as exc:
        return None, f"lineforge returned non-JSON output: {exc}"

    # Sanity-validate lineforge physical outputs (prevent NaN / non-positive Z / bad vp)
    c0 = 2.99792458e8
    if lf_cfg["type"] in DIFF_LINEFORGE_TYPES:
        for key in ("z_odd", "z_even", "z_diff", "eps_eff_odd", "eps_eff_even", "vp_odd", "vp_even"):
            val = _finite_pos(data.get(key))
            if val is None:
                return None, f"lineforge returned invalid/non-positive {key}={data.get(key)!r}."
        if float(data["eps_eff_odd"]) < 1.0 - 1e-3 or float(data["eps_eff_even"]) < 1.0 - 1e-3:
            return None, "lineforge returned unphysical eps_eff < 1.0."
        vp_exp = c0 / math.sqrt(max(float(data["eps_eff_odd"]), 1.0))
        if abs(float(data["vp_odd"]) - vp_exp) / vp_exp > 0.15:
            return None, f"lineforge vp_odd ({data['vp_odd']}) inconsistent with c0/sqrt(eps_eff_odd) ({vp_exp:.3e})."
    else:
        z0 = _finite_pos(data.get("z0", data.get("z_odd")))
        if z0 is None:
            return None, f"lineforge returned invalid impedance: {data}."

    return data, None


# ---------------------------------------------------------------------------
# Pure-NumPy Passive S-Parameter Synthesis, Touchstone Reader, and Eye Analysis
# (Shared by both `lti_causal` and `pybert` engines — zero circular BER!)
# ---------------------------------------------------------------------------

def _check_passivity(s_mat: Any) -> float:
    """Return max singular value across all frequency points; raise ValueError if non-passive."""
    import numpy as np

    if not np.all(np.isfinite(s_mat)):
        raise ValueError("S-parameter matrix contains NaN/Inf.")
    sv = np.linalg.svd(s_mat, compute_uv=False)
    max_sv = float(np.max(sv))
    if max_sv > 1.0 + PASSIVITY_TOL:
        raise ValueError(f"Non-passive S-parameter channel detected (max singular value {max_sv:.6f} > 1.0).")
    return max_sv


def _renormalize_s_matrix(s_mat: Any, z_old: Any, z_new: float) -> Any:
    """Exact Kurokawa power-wave renormalization from per-port z_old to scalar real z_new."""
    import numpy as np

    n_f, n_p, _ = s_mat.shape
    z_o = np.asarray(z_old, dtype=complex)
    if z_o.ndim == 0:
        z_o = np.full((n_f, n_p), float(np.real(z_o)), dtype=complex)
    elif z_o.ndim == 1:
        z_o = np.broadcast_to(z_o[None, :], (n_f, n_p)).astype(complex)
    if np.allclose(z_o, z_new, rtol=1e-9, atol=1e-9):
        return s_mat

    # Power-wave reflection Gamma_i = (z_new - z_old_i) / (z_new + z_old_i)
    r_vec = (z_new - z_o) / (z_new + z_o)
    t_vec = np.sqrt(np.maximum(1.0 - np.abs(r_vec) ** 2, 1e-18))
    eye_p = np.eye(n_p, dtype=complex)
    out = np.empty_like(s_mat)
    for k in range(n_f):
        R = np.diag(r_vec[k])
        T = np.diag(t_vec[k])
        T_inv = np.diag(1.0 / t_vec[k])
        S = s_mat[k]
        # S' = T_inv @ (S - R) @ inv(I - R @ S) @ T
        out[k] = T_inv @ (S - R) @ np.linalg.inv(eye_p - R @ S) @ T
    return out


def _apply_lumped_parasitics_s4p_raw(
    f_hz: Any,
    s4p: Any,
    z_se: float,
    par: dict[str, float],
    vp_nom: float = 1.6e8,
) -> Any:
    """Cascade passive lumped ESD/MUX/via parasitics & strictly UNITARY intra-pair skew on (0->1, 2->3) 4-port."""
    import numpy as np

    w = 2.0 * np.pi * f_hz
    n_f = len(f_hz)
    c_shunt = (par["esd_cap_pf"] + par["mux_cap_pf"] + par["via_cap_pf"]) * 1e-12
    r_ser = par["mux_r_ohm"]
    skew_s = par["skew_ps"] * 1e-12 + (par["skew_mm"] * 1e-3 / max(vp_nom, 1e7))

    s_out = s4p.copy()
    if c_shunt > 0.0 or r_ser > 0.0:
        # Per-line passive 2-port: series R followed by shunt C to GND
        jwc = 1j * w * c_shunt
        A = 1.0 + jwc * r_ser
        B = np.full(n_f, r_ser, dtype=complex)
        C = jwc
        D = np.ones(n_f, dtype=complex)
        denom = A + B / z_se + C * z_se + D
        s11_l = (A + B / z_se - C * z_se - D) / denom
        s21_l = 2.0 / denom
        s12_l = 2.0 * (A * D - B * C) / denom
        s22_l = (-A + B / z_se - C * z_se + D) / denom

        s_blk = np.zeros((n_f, 4, 4), dtype=complex)
        for p_in, p_out in ((0, 1), (2, 3)):
            s_blk[:, p_in, p_in] = s11_l
            s_blk[:, p_in, p_out] = s12_l
            s_blk[:, p_out, p_in] = s21_l
            s_blk[:, p_out, p_out] = s22_l

        # Redheffer star product in [inputs=(0,2), outputs=(1,3)] ordering
        perm = [0, 2, 1, 3]
        Sa = s_out[:, perm, :][:, :, perm]
        Sb = s_blk[:, perm, :][:, :, perm]
        I2 = np.eye(2, dtype=complex)[None, :, :]
        Sa11, Sa12, Sa21, Sa22 = Sa[:, :2, :2], Sa[:, :2, 2:], Sa[:, 2:, :2], Sa[:, 2:, 2:]
        Sb11, Sb12, Sb21, Sb22 = Sb[:, :2, :2], Sb[:, :2, 2:], Sb[:, 2:, :2], Sb[:, 2:, 2:]

        inv_a = np.linalg.inv(I2 - Sb11 @ Sa22)
        inv_b = np.linalg.inv(I2 - Sa22 @ Sb11)
        S11 = Sa11 + Sa12 @ inv_a @ Sb11 @ Sa21
        S12 = Sa12 @ inv_a @ Sb12
        S21 = Sb21 @ inv_b @ Sa21
        S22 = Sb22 + Sb21 @ inv_b @ Sa22 @ Sb12

        Sc_io = np.zeros_like(Sa)
        Sc_io[:, :2, :2] = S11
        Sc_io[:, :2, 2:] = S12
        Sc_io[:, 2:, :2] = S21
        Sc_io[:, 2:, 2:] = S22
        s_out = Sc_io[:, perm, :][:, :, perm]

    # Apply intra-pair skew on P output port (port 1) via strictly UNITARY transformation S' = D @ S @ D
    # where D = diag(1, exp(-j*w*skew_s), 1, 1) -> guarantees exact passivity sigma_max(S') == sigma_max(S)!
    if skew_s > 0.0:
        ph = np.exp(-1j * w * skew_s)
        d_vec = np.ones((n_f, 4), dtype=complex)
        d_vec[:, 1] = ph
        s_out = d_vec[:, :, None] * s_out * d_vec[:, None, :]

    return s_out


def _apply_lumped_parasitics_s2p_raw(f_hz: Any, s2p: Any, z_diff: float, par: dict[str, float]) -> Any:
    """Cascade passive differential lumped parasitics onto a 2-port differential S-matrix."""
    import numpy as np

    if par["skew_ps"] > 0.0 or par["skew_mm"] > 0.0:
        raise ValueError("Intra-pair P/N skew cannot be applied to a 2-port differential (.s2p) file; provide a 4-port (.s4p) or lineforge channel.")
    c_shunt_se = (par["esd_cap_pf"] + par["mux_cap_pf"] + par["via_cap_pf"]) * 1e-12
    r_ser_se = par["mux_r_ohm"]
    if c_shunt_se <= 0.0 and r_ser_se <= 0.0:
        return s2p

    # Differential equivalent of symmetric per-line R_se and shunt C_se to GND: R_diff = 2*R_se, C_diff = C_se / 2
    w = 2.0 * np.pi * f_hz
    n_f = len(f_hz)
    c_diff = 0.5 * c_shunt_se
    r_diff = 2.0 * r_ser_se
    jwc = 1j * w * c_diff
    A = 1.0 + jwc * r_diff
    B = np.full(n_f, r_diff, dtype=complex)
    C = jwc
    D = np.ones(n_f, dtype=complex)
    denom = A + B / z_diff + C * z_diff + D
    sb11 = (A + B / z_diff - C * z_diff - D) / denom
    sb21 = 2.0 / denom
    sb12 = 2.0 * (A * D - B * C) / denom
    sb22 = (-A + B / z_diff - C * z_diff + D) / denom

    sa11, sa12, sa21, sa22 = s2p[:, 0, 0], s2p[:, 0, 1], s2p[:, 1, 0], s2p[:, 1, 1]
    d = 1.0 - sa22 * sb11
    sc = np.zeros_like(s2p)
    sc[:, 0, 0] = sa11 + sa12 * sb11 * sa21 / d
    sc[:, 0, 1] = sa12 * sb12 / d
    sc[:, 1, 0] = sb21 * sa21 / d
    sc[:, 1, 1] = sb22 + sb21 * sa22 * sb12 / d
    return sc


def _synthesize_lineforge_s4p_raw(
    lf_cfg: dict[str, Any],
    lf_data: dict[str, Any],
    z_ref_se: float,
    f_stop_hz: float,
) -> tuple[Any, Any, float]:
    """Synthesize causal, strictly passive 4-port (0->1, 2->3) S-matrix using Djordjevic-Sarkar + skin-effect."""
    import numpy as np

    c0 = 2.99792458e8
    mu0 = 4.0 * math.pi * 1e-7
    sigma_cu = 5.8e7

    length_m = float(lf_cfg["length_mm"]) * 1e-3
    w_m = float(lf_cfg["w_mm"]) * 1e-3
    t_m = float(lf_cfg["t_mm"]) * 1e-3
    er = float(lf_cfg["er"])
    tan_d = float(lf_cfg["tan_delta"])
    rough_m = float(lf_cfg["roughness_um"]) * 1e-6
    f_ref_hz = max(float(lf_cfg["f_eval_ghz"]) * 1e9, 1e6)

    is_diff = lf_cfg["type"] in DIFF_LINEFORGE_TYPES
    if is_diff:
        z_odd = float(lf_data["z_odd"])
        z_even = float(lf_data["z_even"])
        eps_odd = float(lf_data["eps_eff_odd"])
        eps_even = float(lf_data["eps_eff_even"])
        vp_odd = float(lf_data["vp_odd"])
    else:
        z0_se = float(lf_data.get("z0", lf_data.get("z_odd", z_ref_se)))
        eps_eff = float(lf_data.get("eps_eff", er))
        z_odd = z_even = z0_se
        eps_odd = eps_even = eps_eff
        vp_odd = float(lf_data.get("vp", c0 / math.sqrt(max(eps_eff, 1.0))))

    # Adaptive frequency resolution to prevent phase aliasing on long lines (df * tau <= 0.1)
    tau_s = length_m / max(vp_odd, 1e7)
    df_max = 0.08 / max(tau_s, 1e-12)
    n_pts = max(801, min(8001, int(math.ceil(f_stop_hz / df_max)) + 1))
    f_hz = np.linspace(max(1e5, f_stop_hz / (n_pts * 2.0)), f_stop_hz, n_pts)
    w = 2.0 * np.pi * f_hz

    # Djordjevic-Sarkar wideband causal dielectric dispersion bounds
    f_a = 1.0e4
    f_b = 1.0e12

    def _mode_s2p(zm: float, eps_m: float) -> tuple[Any, Any]:
        delta_s = np.sqrt(2.0 / (w * mu0 * sigma_cu))
        k_rough = 1.0 + (2.0 / np.pi) * np.arctan(1.4 * (rough_m / np.maximum(delta_s, 1e-12)) ** 2)
        r_surf = np.sqrt(w * mu0 / (2.0 * sigma_cu)) * k_rough
        r_ac = 1.5 * r_surf / max(w_m + t_m, 1e-6)
        r_dc = 1.0 / (sigma_cu * max(w_m * t_m, 1e-12))
        r_per_m = np.sqrt(r_dc ** 2 + r_ac ** 2)
        alpha_c = r_per_m / (2.0 * zm)
        # Internal skin inductance contributes ONLY the AC skin term to phase constant beta (not DC R!)
        beta_skin = r_ac / (2.0 * zm)

        # Filling factor for effective dielectric loss tangent
        if er > 1.001 and eps_m > 1.001:
            fill_q = max(0.0, min(1.0, (er * (eps_m - 1.0)) / (eps_m * (er - 1.0))))
        else:
            fill_q = 1.0
        tan_d_eff = tan_d * fill_q

        # Djordjevic-Sarkar causal complex permittivity eps_eff(w)
        if tan_d_eff > 1e-9:
            k_ds = (eps_m * tan_d_eff) / (np.pi / 2.0)
            # Match Re(eps_c(f_ref)) = eps_m
            log_ref = np.log((f_b + 1j * f_ref_hz) / (f_a + 1j * f_ref_hz))
            eps_inf = eps_m - k_ds * float(np.real(log_ref))
            eps_c = eps_inf + k_ds * np.log((f_b + 1j * f_hz) / (f_a + 1j * f_hz))
            # Enforce Im(eps_c) <= 0 for passivity (exp(+jwt) -> attenuation Re(gamma) >= 0)
            eps_c = np.maximum(np.real(eps_c), 1.0) - 1j * np.abs(np.imag(eps_c))
        else:
            eps_c = np.full(n_pts, max(eps_m, 1.0), dtype=complex)

        gamma_d = 1j * (w / c0) * np.sqrt(eps_c)
        # Ensure Re(gamma_d) >= 0 (positive attenuation)
        gamma = (np.abs(np.real(gamma_d)) + alpha_c) + 1j * (np.abs(np.imag(gamma_d)) + beta_skin)

        gl = gamma * length_m
        cosh_gl = np.cosh(gl)
        sinh_gl = np.sinh(gl)
        denom = 2.0 * zm * z_ref_se * cosh_gl + (zm ** 2 + z_ref_se ** 2) * sinh_gl
        s11 = ((zm ** 2 - z_ref_se ** 2) * sinh_gl) / denom
        s21 = (2.0 * zm * z_ref_se) / denom
        return s11, s21

    s11_o, s21_o = _mode_s2p(z_odd, eps_odd)
    s11_e, s21_e = _mode_s2p(z_even, eps_even)

    s_se = np.zeros((n_pts, 4, 4), dtype=complex)
    s_refl = 0.5 * (s11_e + s11_o)
    s_next = 0.5 * (s11_e - s11_o)
    s_thru = 0.5 * (s21_e + s21_o)
    s_fext = 0.5 * (s21_e - s21_o)

    for i in range(4):
        s_se[:, i, i] = s_refl
    for i, j in ((0, 2), (2, 0), (1, 3), (3, 1)):
        s_se[:, i, j] = s_next
    for i, j in ((0, 1), (1, 0), (2, 3), (3, 2)):
        s_se[:, i, j] = s_thru
    for i, j in ((0, 3), (3, 0), (1, 2), (2, 1)):
        s_se[:, i, j] = s_fext

    return f_hz, s_se, vp_odd


def _read_touchstone_numpy(path: Path) -> tuple[Any, Any, float, int]:
    """IBIS Touchstone v1/v2 (.s2p / .s4p / .ts) parser with strict parameter, port, and Z0 validation."""
    import numpy as np

    ext = path.suffix.lower()
    if ext == ".s2p":
        ext_nports: int | None = 2
    elif ext == ".s4p":
        ext_nports = 4
    elif ext == ".ts":
        ext_nports = None
    else:
        raise ValueError(f"Unsupported Touchstone extension '{ext}'; only .s2p, .s4p, and .ts supported.")

    unit_scale = 1e9
    param_type = "S"
    fmt = "MA"
    z0: float = 50.0
    saw_option_line = False

    # Touchstone v2 metadata state
    is_v2 = False
    decl_nports: int | None = None
    two_port_order: str | None = None
    expected_nfreqs: int | None = None
    matrix_format = "full"
    ref_impedances: list[float] | None = None
    saw_network_data = False
    in_network_data = False
    in_reference_block = False
    in_info_block = False
    in_noise_data = False

    nums: list[float] = []
    kw_re = re.compile(r"^\[\s*([^\]]+?)\s*\](.*)$")

    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        line = raw_line.split("!", 1)[0].strip()
        if not line:
            continue

        if in_info_block:
            m_info = kw_re.match(line)
            if m_info and " ".join(m_info.group(1).lower().split()) == "end information":
                in_info_block = False
            continue

        if line.startswith("#"):
            in_reference_block = False
            if saw_option_line:
                raise ValueError(f"Duplicate Touchstone option line '#' at line {lineno} of {path.name}.")
            saw_option_line = True
            toks = line[1:].upper().split()
            i = 0
            while i < len(toks):
                t = toks[i]
                if t == "HZ":
                    unit_scale = 1.0
                elif t == "KHZ":
                    unit_scale = 1e3
                elif t == "MHZ":
                    unit_scale = 1e6
                elif t == "GHZ":
                    unit_scale = 1e9
                elif t in ("S", "Y", "Z", "H", "G"):
                    param_type = t
                elif t in ("RI", "MA", "DB"):
                    fmt = t
                elif t == "R":
                    if i + 1 >= len(toks):
                        raise ValueError(f"INVALID_TOUCHSTONE_Z0: Missing impedance value after 'R' at line {lineno}.")
                    try:
                        z0_val = float(toks[i + 1])
                    except ValueError as exc:
                        raise ValueError(
                            f"INVALID_TOUCHSTONE_Z0: Non-numeric reference impedance {toks[i + 1]!r} at line {lineno}."
                        ) from exc
                    if not (math.isfinite(z0_val) and z0_val > 0.0):
                        raise ValueError(
                            f"INVALID_TOUCHSTONE_Z0: Reference impedance must be finite and > 0 (got {z0_val})."
                        )
                    z0 = z0_val
                    i += 1
                else:
                    raise ValueError(f"Malformed Touchstone option token {t!r} at line {lineno} of {path.name}.")
                i += 1
            if param_type != "S":
                raise ValueError(
                    f"UNSUPPORTED_TOUCHSTONE_PARAM: Touchstone option line declares '{param_type}' parameters; "
                    "only S-parameters ('S') are supported (refusing to misinterpret Y/Z/H/G as S-parameters)."
                )
            continue

        m_kw = kw_re.match(line)
        if m_kw:
            raw_kw = m_kw.group(1).strip()
            kw = " ".join(raw_kw.lower().split())
            rest = m_kw.group(2).strip()
            in_reference_block = False

            if kw == "version":
                if not rest:
                    raise ValueError(f"Missing version value after [Version] at line {lineno}.")
                ver_tok = rest.split()[0]
                if not re.match(r"^2(?:\.\d+)?$", ver_tok):
                    raise ValueError(f"Unsupported Touchstone [Version] {ver_tok!r} (expected 2.x).")
                is_v2 = True
            elif kw == "number of ports":
                is_v2 = True
                if not rest:
                    raise ValueError(f"Missing integer after [Number of Ports] at line {lineno}.")
                try:
                    decl_nports = int(rest.split()[0])
                except ValueError as exc:
                    raise ValueError(f"Invalid [Number of Ports] value {rest!r} at line {lineno}.") from exc
                if decl_nports not in (2, 4):
                    raise ValueError(f"Unsupported [Number of Ports] {decl_nports}; only 2-port and 4-port supported.")
                if ext_nports is not None and decl_nports != ext_nports:
                    raise ValueError(
                        f"Touchstone port count mismatch: extension '{ext}' implies {ext_nports} ports, "
                        f"but [Number of Ports] declares {decl_nports}."
                    )
            elif kw == "two-port data order":
                is_v2 = True
                ord_tok = rest.split()[0].upper() if rest else ""
                if ord_tok not in ("21_12", "12_21"):
                    raise ValueError(
                        f"Invalid [Two-Port Data Order] {ord_tok!r} at line {lineno}; expected '21_12' or '12_21'."
                    )
                two_port_order = ord_tok
            elif kw == "number of frequencies":
                is_v2 = True
                try:
                    expected_nfreqs = int(rest.split()[0])
                except (IndexError, ValueError) as exc:
                    raise ValueError(f"Invalid [Number of Frequencies] {rest!r} at line {lineno}.") from exc
                if expected_nfreqs <= 0:
                    raise ValueError(f"[Number of Frequencies] must be positive (got {expected_nfreqs}).")
            elif kw == "number of noise frequencies":
                is_v2 = True
                try:
                    nf_noise = int(rest.split()[0])
                except (IndexError, ValueError) as exc:
                    raise ValueError(f"Invalid [Number of Noise Frequencies] {rest!r} at line {lineno}.") from exc
                if nf_noise < 0:
                    raise ValueError(f"[Number of Noise Frequencies] must be >= 0 (got {nf_noise}).")
            elif kw == "reference":
                is_v2 = True
                in_reference_block = True
                if ref_impedances is None:
                    ref_impedances = []
                for tok in rest.split():
                    try:
                        rv = float(tok)
                    except ValueError as exc:
                        raise ValueError(f"INVALID_TOUCHSTONE_Z0: Invalid [Reference] value {tok!r} at line {lineno}.") from exc
                    if not (math.isfinite(rv) and rv > 0.0):
                        raise ValueError(f"INVALID_TOUCHSTONE_Z0: [Reference] impedance must be finite and > 0 (got {rv}).")
                    ref_impedances.append(rv)
            elif kw == "matrix format":
                is_v2 = True
                mf_tok = rest.split()[0].lower() if rest else ""
                if mf_tok not in ("full", "lower", "upper"):
                    raise ValueError(f"Unsupported [Matrix Format] {mf_tok!r} at line {lineno}; expected Full/Lower/Upper.")
                matrix_format = mf_tok
            elif kw == "mixed-mode order":
                raise ValueError(
                    "UNSUPPORTED_TOUCHSTONE_MIXED_MODE: Touchstone [Mixed-Mode Order] requires explicit mixed-mode mapping."
                )
            elif kw == "begin information":
                is_v2 = True
                in_info_block = True
            elif kw == "end information":
                in_info_block = False
            elif kw == "network data":
                is_v2 = True
                saw_network_data = True
                in_network_data = True
                in_noise_data = False
                for tok in rest.split():
                    nums.append(float(tok))
            elif kw == "noise data":
                is_v2 = True
                in_network_data = False
                in_noise_data = True
            elif kw == "end":
                break
            else:
                raise ValueError(f"Unsupported Touchstone v2 keyword '[{raw_kw}]' at line {lineno} of {path.name}.")
            continue

        if in_reference_block:
            assert ref_impedances is not None
            for tok in line.split():
                try:
                    rv = float(tok)
                except ValueError as exc:
                    raise ValueError(f"INVALID_TOUCHSTONE_Z0: Invalid [Reference] value {tok!r} at line {lineno}.") from exc
                if not (math.isfinite(rv) and rv > 0.0):
                    raise ValueError(f"INVALID_TOUCHSTONE_Z0: [Reference] impedance must be finite and > 0 (got {rv}).")
                ref_impedances.append(rv)
            continue

        if in_noise_data:
            continue

        if is_v2 and not in_network_data:
            raise ValueError(
                f"Unexpected numeric/text data outside [Network Data] at line {lineno} of Touchstone v2 file {path.name}."
            )

        for tok in line.split():
            try:
                val = float(tok)
            except ValueError as exc:
                raise ValueError(f"Non-numeric token {tok!r} in Touchstone data at line {lineno} of {path.name}.") from exc
            if not math.isfinite(val):
                raise ValueError(f"Non-finite numeric value {tok!r} in Touchstone data at line {lineno} of {path.name}.")
            nums.append(val)

    # Finalize and validate port count & Touchstone v2 structural invariants
    if is_v2:
        if decl_nports is None:
            raise ValueError(f"Touchstone v2 file {path.name} is missing required [Number of Ports] keyword.")
        if not saw_network_data:
            raise ValueError(f"Touchstone v2 file {path.name} is missing required [Network Data] section.")
    nports = decl_nports if decl_nports is not None else ext_nports
    if nports is None:
        raise ValueError(f"Touchstone file {path.name} did not declare [Number of Ports].")
    if two_port_order is not None and nports != 2:
        raise ValueError(f"[Two-Port Data Order] is only valid for 2-port files (got {nports} ports).")

    if ref_impedances is not None:
        if len(ref_impedances) != nports:
            raise ValueError(
                f"Touchstone [Reference] specifies {len(ref_impedances)} impedance(s), expected {nports}."
            )
        if not all(math.isclose(r, ref_impedances[0], rel_tol=1e-9, abs_tol=1e-12) for r in ref_impedances):
            raise ValueError(
                f"UNSUPPORTED_TOUCHSTONE_REFERENCE: Per-port non-uniform [Reference] impedances {ref_impedances} "
                "are not supported."
            )
        z0 = ref_impedances[0]

    if not (math.isfinite(z0) and z0 > 0.0):
        raise ValueError(f"INVALID_TOUCHSTONE_Z0: Reference impedance must be finite and > 0 (got {z0}).")

    if matrix_format == "full":
        n_entries = nports * nports
    else:
        n_entries = (nports * (nports + 1)) // 2

    vals_per_row = 1 + 2 * n_entries
    if len(nums) == 0 or len(nums) % vals_per_row != 0:
        raise ValueError(f"Malformed Touchstone {path.name}: {len(nums)} floats not divisible by {vals_per_row}.")

    n_f = len(nums) // vals_per_row
    if expected_nfreqs is not None and n_f != expected_nfreqs:
        raise ValueError(
            f"Touchstone [Number of Frequencies] declared {expected_nfreqs}, but parsed {n_f} frequency point(s)."
        )

    arr = np.asarray(nums, dtype=float).reshape(n_f, vals_per_row)
    f_hz = arr[:, 0] * unit_scale
    pairs = arr[:, 1:].reshape(n_f, n_entries, 2)
    a, b = pairs[:, :, 0], pairs[:, :, 1]
    if fmt == "RI":
        cvals = a + 1j * b
    elif fmt == "MA":
        rad = np.deg2rad(b)
        cvals = a * (np.cos(rad) + 1j * np.sin(rad))
    else:  # DB
        mag = np.power(10.0, a / 20.0)
        rad = np.deg2rad(b)
        cvals = mag * (np.cos(rad) + 1j * np.sin(rad))

    s = np.zeros((n_f, nports, nports), dtype=complex)
    if matrix_format == "full":
        if nports == 2:
            order = two_port_order or "21_12"
            if order == "12_21":
                # Row-major 2-port order: S11, S12, S21, S22
                s[:, 0, 0] = cvals[:, 0]
                s[:, 0, 1] = cvals[:, 1]
                s[:, 1, 0] = cvals[:, 2]
                s[:, 1, 1] = cvals[:, 3]
            else:
                # Standard Touchstone 2-port order (21_12): S11, S21, S12, S22
                s[:, 0, 0] = cvals[:, 0]
                s[:, 1, 0] = cvals[:, 1]
                s[:, 0, 1] = cvals[:, 2]
                s[:, 1, 1] = cvals[:, 3]
        else:
            s = cvals.reshape(n_f, nports, nports)
    elif matrix_format == "lower":
        idx_k = 0
        for r in range(nports):
            for c in range(r + 1):
                s[:, r, c] = cvals[:, idx_k]
                s[:, c, r] = cvals[:, idx_k]
                idx_k += 1
    else:  # upper
        idx_k = 0
        for r in range(nports):
            for c in range(r, nports):
                s[:, r, c] = cvals[:, idx_k]
                s[:, c, r] = cvals[:, idx_k]
                idx_k += 1

    return f_hz, s, z0, nports


def _extract_diff_s2p_raw(s_mat: Any, nports: int) -> tuple[Any, Any, Any, Any]:
    """Return differential (sdd11, sdd12, sdd21, sdd22) from normalized 2-port or (0->1,2->3) 4-port."""
    if nports == 2:
        return s_mat[:, 0, 0], s_mat[:, 0, 1], s_mat[:, 1, 0], s_mat[:, 1, 1]
    s = s_mat
    sdd11 = 0.5 * (s[:, 0, 0] - s[:, 0, 2] - s[:, 2, 0] + s[:, 2, 2])
    sdd12 = 0.5 * (s[:, 0, 1] - s[:, 0, 3] - s[:, 2, 1] + s[:, 2, 3])
    sdd21 = 0.5 * (s[:, 1, 0] - s[:, 1, 2] - s[:, 3, 0] + s[:, 3, 2])
    sdd22 = 0.5 * (s[:, 1, 1] - s[:, 1, 3] - s[:, 3, 1] + s[:, 3, 3])
    return sdd11, sdd12, sdd21, sdd22


def _write_s4p_touchstone(path: Path, f_hz: Any, s_mat: Any, z0: float) -> None:
    lines = [f"# GHZ S RI R {z0:.6f}"]
    n_p = s_mat.shape[1]
    for k in range(len(f_hz)):
        fg = float(f_hz[k]) / 1e9
        if n_p == 2:
            # S11, S21, S12, S22
            entries = [s_mat[k, 0, 0], s_mat[k, 1, 0], s_mat[k, 0, 1], s_mat[k, 1, 1]]
            row = f"{fg:.9e} " + " ".join(f"{e.real:.9e} {e.imag:.9e}" for e in entries)
            lines.append(row)
        else:
            for r in range(4):
                prefix = f"{fg:.9e} " if r == 0 else "  "
                row = prefix + " ".join(f"{s_mat[k, r, c].real:.9e} {s_mat[k, r, c].imag:.9e}" for c in range(4))
                lines.append(row)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _analyze_eye_true_bits(
    wf: Any,
    t_vec: Any,
    clks: Any,
    tx_bits: Any,
    ui_s: float,
    nspui: int,
    n_eye_bits: int,
    want_plot_traces: bool = False,
) -> dict[str, Any]:
    """Align folded eye traces against TRUE transmitted PRBS bits (non-circular BER & eye opening)."""
    import numpy as np

    wf = np.asarray(wf, dtype=float)
    t_vec = np.asarray(t_vec, dtype=float)
    clks = np.asarray(clks, dtype=float)
    tx_bits = np.asarray(tx_bits, dtype=int).flatten()

    if len(wf) < nspui * 50 or not np.all(np.isfinite(wf)) or len(clks) < 40 or len(tx_bits) < 40:
        raise RuntimeError("Invalid/insufficient waveform, clock_times, or tx_bits for eye analysis.")

    # Sample waveform at all recovered clock centers (steady-state slice skipping initial transient)
    n_clks = len(clks)
    start_idx = max(10, min(n_clks // 4, n_clks - n_eye_bits - 10))
    end_idx = max(start_idx + 30, n_clks - 5)
    if end_idx - start_idx > n_eye_bits:
        start_idx = end_idx - n_eye_bits
    clks_ss = clks[start_idx:end_idx]

    grid_ui = np.linspace(-0.5, 0.5, nspui + 1)
    folded_rows = []
    valid_clk_indices = []
    for k_rel, tc in enumerate(clks_ss):
        t_q = tc + grid_ui * ui_s
        if t_q[0] < t_vec[0] or t_q[-1] > t_vec[-1]:
            continue
        folded_rows.append(np.interp(t_q, t_vec, wf))
        valid_clk_indices.append(start_idx + k_rel)

    if len(folded_rows) < 30:
        raise RuntimeError(f"Insufficient valid steady-state eye UIs folded ({len(folded_rows)}).")

    eye_mat = np.vstack(folded_rows)
    n_rows = eye_mat.shape[0]
    clk_idx_arr = np.asarray(valid_clk_indices, dtype=int)

    # Align steady-state clock samples against TRUE transmitted bit stream via cross-correlation
    # Search candidate integer bit lags around 0 (covering channel latency up to +-60 UI)
    mid_col = nspui // 2
    rx_mid = eye_mat[:, mid_col]
    rx_centered = rx_mid - float(np.mean(rx_mid))
    rx_norm = float(np.linalg.norm(rx_centered))
    tx_bipolar = 2.0 * tx_bits.astype(float) - 1.0

    best_lag = 0
    best_corr = -1.0
    max_lag_search = min(80, max(20, len(tx_bits) // 6))
    for lag in range(-max_lag_search, max_lag_search + 1):
        b_idx = clk_idx_arr - lag
        mask_v = (b_idx >= 0) & (b_idx < len(tx_bits))
        if int(np.sum(mask_v)) < max(30, n_rows // 2):
            continue
        ref = tx_bipolar[b_idx[mask_v]]
        obs = rx_centered[mask_v]
        denom = float(np.linalg.norm(ref) * np.linalg.norm(obs))
        if denom <= 1e-12:
            continue
        corr = float(np.dot(ref, obs) / denom)
        if corr > best_corr:
            best_corr = corr
            best_lag = lag

    # Keep only rows whose aligned true transmitted bit exists inside tx_bits
    aligned_b_idx = clk_idx_arr - best_lag
    valid_align = (aligned_b_idx >= 0) & (aligned_b_idx < len(tx_bits))
    if int(np.sum(valid_align)) < 30:
        raise RuntimeError("Could not align folded eye UIs against transmitted PRBS bit sequence.")

    eye_mat = eye_mat[valid_align]
    true_bits = tx_bits[aligned_b_idx[valid_align]]
    ones_mask = true_bits == 1
    zeros_mask = true_bits == 0
    if int(np.sum(ones_mask)) < 5 or int(np.sum(zeros_mask)) < 5:
        raise RuntimeError("Transmitted PRBS sequence lacks balanced 0/1 symbols in steady-state window.")

    # Sweep sampling phase across [-0.30, +0.30] UI using TRUE bit labels!
    col_lo = max(0, int(round(0.20 * nspui)))
    col_hi = min(nspui, int(round(0.80 * nspui)))
    best_eh_signed_v = -1e9
    best_idx = mid_col
    best_v_th = 0.0
    best_mean_hi = 0.0
    best_mean_lo = 0.0
    best_std_hi = 1e-9
    best_std_lo = 1e-9

    for col in range(col_lo, col_hi + 1):
        samples = eye_mat[:, col]
        v1 = samples[ones_mask]
        v0 = samples[zeros_mask]
        eh_s = float(np.min(v1) - np.max(v0))  # CAN BE NEGATIVE when eye is closed!
        if eh_s > best_eh_signed_v:
            best_eh_signed_v = eh_s
            best_idx = col
            best_mean_hi = float(np.mean(v1))
            best_mean_lo = float(np.mean(v0))
            best_std_hi = max(float(np.std(v1)), 1e-9)
            best_std_lo = max(float(np.std(v0)), 1e-9)
            best_v_th = 0.5 * (best_mean_hi + best_mean_lo)

    eye_height_signed_mv = best_eh_signed_v * 1e3
    eye_height_worst_mv = max(0.0, eye_height_signed_mv)
    eye_height_mean_mv = max(0.0, (best_mean_hi - best_mean_lo) * 1e3)
    opt_phase_ui = float(grid_ui[best_idx])

    # TRUE non-circular bit error count against transmitted PRBS bits!
    center_samples = eye_mat[:, best_idx]
    rx_decisions = (center_samples >= best_v_th).astype(int)
    true_slicer_errors = int(np.sum(rx_decisions != true_bits))

    # Empirical eye width at threshold v_th with linear sub-grid interpolation (0.0 if eye closed!)
    margin_per_col = np.array(
        [float(np.min(eye_mat[ones_mask, c]) - best_v_th) for c in range(eye_mat.shape[1])],
        dtype=float,
    )
    margin_zero_col = np.array(
        [float(best_v_th - np.max(eye_mat[zeros_mask, c])) for c in range(eye_mat.shape[1])],
        dtype=float,
    )
    open_margin = np.minimum(margin_per_col, margin_zero_col)

    if open_margin[best_idx] > 0.0:
        left_i = best_idx
        while left_i > 0 and open_margin[left_i - 1] > 0.0:
            left_i -= 1
        right_i = best_idx
        while right_i < len(open_margin) - 1 and open_margin[right_i + 1] > 0.0:
            right_i += 1
        # Linear interpolation of exact zero-crossing edge
        if left_i > 0:
            m0, m1 = open_margin[left_i - 1], open_margin[left_i]
            frac_l = m1 / max(m1 - m0, 1e-12)
            t_left = float(grid_ui[left_i] - frac_l * (grid_ui[left_i] - grid_ui[left_i - 1]))
        else:
            t_left = float(grid_ui[0])
        if right_i < len(open_margin) - 1:
            m0, m1 = open_margin[right_i], open_margin[right_i + 1]
            frac_r = m0 / max(m0 - m1, 1e-12)
            t_right = float(grid_ui[right_i] + frac_r * (grid_ui[right_i + 1] - grid_ui[right_i]))
        else:
            t_right = float(grid_ui[-1])
        eye_width_emp_ui = max(0.0, min(1.0, t_right - t_left))
    else:
        eye_width_emp_ui = 0.0

    # Q-factor for diagnostic vertical BER estimate
    q_vert = (best_mean_hi - best_mean_lo) / max(best_std_hi + best_std_lo, 1e-9)

    out: dict[str, Any] = {
        "eye_height_worst_mv_raw": eye_height_worst_mv,
        "eye_height_signed_mv_raw": eye_height_signed_mv,
        "eye_height_mean_mv_raw": eye_height_mean_mv,
        "eye_width_empirical_ui_raw": eye_width_emp_ui,
        "optimal_sample_phase_ui": opt_phase_ui,
        "true_slicer_errors": true_slicer_errors,
        "alignment_lag_ui": int(best_lag),
        "alignment_corr": round(float(best_corr), 4),
        "q_factor": round(float(q_vert), 3),
        "folded_uis": int(eye_mat.shape[0]),
        "v_th_mv": round(best_v_th * 1e3, 2),
    }
    if want_plot_traces:
        step_row = max(1, eye_mat.shape[0] // 250)
        out["_eye_plot_traces"] = {
            "grid_ui": [round(float(x), 5) for x in grid_ui],
            "traces_mv": [[round(float(v * 1e3), 2) for v in row] for row in eye_mat[::step_row]],
            "v_th_mv": round(best_v_th * 1e3, 2),
            "opt_phase_ui": round(opt_phase_ui, 4),
        }
    return out


def _prepare_channel_s_params(cfg: dict[str, Any], lf_res: dict[str, Any] | None) -> dict[str, Any]:
    """Build or load channel S-parameters, enforce bandwidth & passivity, and apply parasitics."""
    import numpy as np

    link = cfg["link"]
    par = cfg["parasitics"]
    bit_rate_gbps = float(link["bit_rate_gbps"])
    f_nyq_ghz = 0.5 * bit_rate_gbps
    z_ref_diff = float(link["z_diff_ohm"])
    z_ref_se = 0.5 * z_ref_diff
    warnings: list[str] = []

    if cfg["mode"] == "lineforge":
        assert lf_res is not None
        f_stop_hz = max(bit_rate_gbps * 12.0e9, 1.0e9)
        f_hz, s_mat, vp_nom = _synthesize_lineforge_s4p_raw(cfg["lineforge"], lf_res, z_ref_se, f_stop_hz)
        s_mat = _apply_lumped_parasitics_s4p_raw(f_hz, s_mat, z_ref_se, par, vp_nom=vp_nom)
        nports = 4
        z_port = z_ref_se
    else:
        src_ts = Path(cfg["touchstone"])
        f_hz, s_mat, z0_file, nports = _read_touchstone_numpy(src_ts)
        if len(f_hz) < 2 or not np.all(np.diff(f_hz) > 0):
            raise ValueError("Touchstone frequency vector must be strictly increasing with >= 2 points.")

        ts_fmin_ghz = float(f_hz[0]) / 1e9
        ts_fmax_ghz = float(f_hz[-1]) / 1e9
        min_req_fmax_ghz = 2.0 * f_nyq_ghz  # = bit_rate_gbps
        if ts_fmax_ghz < min_req_fmax_ghz * (1.0 - 1e-6):
            raise ValueError(
                f"Touchstone max frequency ({ts_fmax_ghz:.4g} GHz) is below required 2*f_Nyquist "
                f"({min_req_fmax_ghz:.4g} GHz); refusing extrapolated/truncated channel evaluation."
            )
        if ts_fmin_ghz > f_nyq_ghz:
            raise ValueError(
                f"Touchstone start frequency ({ts_fmin_ghz:.4g} GHz) exceeds f_Nyquist ({f_nyq_ghz:.4g} GHz)."
            )

        if nports == 4:
            if cfg["renumber"]:
                perm = [0, 2, 1, 3]
                s_mat = s_mat[:, perm, :][:, :, perm]
            s_mat = _renormalize_s_matrix(s_mat, z0_file, z_ref_se)
            s_mat = _apply_lumped_parasitics_s4p_raw(f_hz, s_mat, z_ref_se, par)
            z_port = z_ref_se
        else:
            s_mat = _renormalize_s_matrix(s_mat, z0_file, z_ref_diff)
            s_mat = _apply_lumped_parasitics_s2p_raw(f_hz, s_mat, z_ref_diff, par)
            z_port = z_ref_diff

    max_sv = _check_passivity(s_mat)
    sdd11, sdd12, sdd21, sdd22 = _extract_diff_s2p_raw(s_mat, nports)
    f_ghz = f_hz / 1e9
    sdd21_db = 20.0 * np.log10(np.maximum(np.abs(sdd21), 1e-12))
    sdd11_db = 20.0 * np.log10(np.maximum(np.abs(sdd11), 1e-12))

    nyq_sdd21_db = float(np.interp(f_nyq_ghz, f_ghz, sdd21_db))
    nyq_sdd11_db = float(np.interp(f_nyq_ghz, f_ghz, sdd11_db))
    dc_sdd21_db = float(sdd21_db[0])

    return {
        "f_hz": f_hz,
        "f_ghz": f_ghz,
        "s_mat": s_mat,
        "nports": nports,
        "z_port": z_port,
        "sdd11": sdd11,
        "sdd12": sdd12,
        "sdd21": sdd21,
        "sdd22": sdd22,
        "sdd21_db": sdd21_db,
        "sdd11_db": sdd11_db,
        "f_nyq_ghz": f_nyq_ghz,
        "nyq_sdd21_db": nyq_sdd21_db,
        "nyq_sdd11_db": nyq_sdd11_db,
        "dc_sdd21_db": dc_sdd21_db,
        "max_singular_value": max_sv,
        "warnings": warnings,
    }


def _generate_prbs_bits(nbits: int, seed: int = 0x5A3) -> Any:
    """Deterministic maximal-length PRBS-11 (x^11 + x^9 + 1) binary sequence."""
    import numpy as np

    state = seed & 0x7FF
    if state == 0:
        state = 0x5A3
    bits = np.empty(nbits, dtype=int)
    for i in range(nbits):
        bits[i] = state & 1
        fb = ((state >> 0) ^ (state >> 2)) & 1
        state = (state >> 1) | (fb << 10)
    return bits


def _execute_lti_causal_kernel(payload: dict[str, Any]) -> dict[str, Any]:
    """Causal frequency-domain loaded transfer function + PRBS NRZ convolution eye engine (works at ANY bit rate!)."""
    import numpy as np
    from scipy.signal import fftconvolve

    cfg = payload["config"]
    lf_res = payload.get("lineforge_result")
    want_plot_data = bool(payload.get("want_plot_data", False))
    warnings: list[str] = list(payload.get("warnings") or [])

    ch = _prepare_channel_s_params(cfg, lf_res)
    warnings.extend(ch["warnings"])

    link = cfg["link"]
    tx = cfg["tx"]
    rx = cfg["rx"]
    bit_rate_hz = float(link["bit_rate_gbps"]) * 1e9
    nbits = int(link["nbits"])
    eye_bits = int(link["eye_bits"])
    nspui = int(link["nspui"])
    z_ref_diff = float(link["z_diff_ohm"])
    ui_s = 1.0 / bit_rate_hz
    fs_hz = bit_rate_hz * nspui
    dt_s = 1.0 / fs_hz

    # Build uniform FFT frequency grid up to Nyquist of sampling rate (fs/2)
    n_fft = 1 << int(math.ceil(math.log2(max(nspui * 64, 2048))))
    f_fft = np.fft.rfftfreq(n_fft, d=dt_s)
    w_fft = 2.0 * np.pi * f_fft

    def _interp_complex(f_src: Any, y_src: Any, f_q: Any) -> Any:
        # Smooth causal roll-off above source max frequency if fs/2 exceeds f_src[-1]
        re_i = np.interp(f_q, f_src, np.real(y_src), left=float(np.real(y_src[0])), right=0.0)
        im_i = np.interp(f_q, f_src, np.imag(y_src), left=0.0, right=0.0)
        return re_i + 1j * im_i

    s11 = _interp_complex(ch["f_hz"], ch["sdd11"], f_fft)
    s12 = _interp_complex(ch["f_hz"], ch["sdd12"], f_fft)
    s21 = _interp_complex(ch["f_hz"], ch["sdd21"], f_fft)
    s22 = _interp_complex(ch["f_hz"], ch["sdd22"], f_fft)

    # Exact loaded differential voltage transfer function H_v(w) = V_rx / V_tx_open:
    # Source impedance Z_s = R_s || (1 / j w C_out_diff), Load impedance Z_L = R_in || (1 / j w C_in_diff)
    r_s = float(tx["rs_ohm"])
    c_out = float(tx["cout_pf"]) * 1e-12
    r_l = float(rx["rin_ohm"])
    c_in = float(rx["cin_pf"]) * 1e-12

    z_s = r_s / (1.0 + 1j * w_fft * r_s * c_out)
    z_l = r_l / (1.0 + 1j * w_fft * r_l * c_in)
    gamma_s = (z_s - z_ref_diff) / (z_s + z_ref_diff)
    gamma_l = (z_l - z_ref_diff) / (z_l + z_ref_diff)

    # Exact 2-port loaded transfer function normalized so matched lossless thru -> 0.5 * Vod (wait: PyBERT vod is peak-to-peak or matched swing!
    # In PyBERT: Vod = launched differential voltage into matched load Rs=RL=Z0 -> V_open = 2 * Vod * (Z_s_dc + Z_L_dc)/(2*Z_L_dc),
    # so V_rx_matched = (Vod / 2) * (+1/-1) = Vod peak-to-peak!).
    denom = (1.0 - s11 * gamma_s) * (1.0 - s22 * gamma_l) - s12 * s21 * gamma_s * gamma_l
    h_ch = (s21 * (1.0 - gamma_s) * (1.0 + gamma_l)) / np.where(np.abs(denom) > 1e-12, denom, 1e-12)

    # RX analog front-end 2nd-order Butterworth low-pass filter
    f_rx_bw_hz = float(rx["bw_ghz"]) * 1e9
    s_norm = 1j * (f_fft / max(f_rx_bw_hz, 1.0))
    h_rx = 1.0 / (1.0 + math.sqrt(2.0) * s_norm + s_norm ** 2)

    # Optional CTLE peaking filter
    if rx["ctle_enable"]:
        f_pk = float(rx["ctle_peak_freq_ghz"]) * 1e9
        g_pk = 10.0 ** (float(rx["ctle_peak_mag_db"]) / 20.0)
        f_z = f_pk / max(g_pk, 1.01)
        f_p2 = f_pk * 2.5
        h_ctle = (1.0 / g_pk) * (1.0 + 1j * f_fft / f_z) / ((1.0 + 1j * f_fft / f_pk) * (1.0 + 1j * f_fft / f_p2))
    else:
        h_ctle = 1.0

    # Smooth raised-cosine Nyquist roll-off near fs/2 to prevent FFT Gibb's ringing
    f_cut = 0.45 * fs_hz
    taper = np.where(f_fft <= f_cut, 1.0, 0.5 * (1.0 + np.cos(np.pi * np.minimum((f_fft - f_cut) / (0.05 * fs_hz), 1.0))))
    h_tot = h_ch * h_rx * h_ctle * taper
    h_tot[0] = complex(float(np.real(h_tot[0])), 0.0)

    h_t = np.fft.irfft(h_tot, n=n_fft)
    # Trim impulse response while preserving causal energy (first half of circular buffer)
    h_len = min(n_fft // 2, max(nspui * 24, 512))
    h_causal = h_t[:h_len]

    # Generate PRBS-11 bit sequence and finite-rise-time NRZ waveform (amplitude ±Vod/2 -> peak-to-peak Vod)
    tx_bits = _generate_prbs_bits(nbits)
    vod = float(tx["vod_v"])
    tx_ideal = np.repeat(np.where(tx_bits == 1, 0.5 * vod, -0.5 * vod), nspui)
    n_rise = max(1, int(round(float(tx["rise_time_ui"]) * nspui)))
    if n_rise > 1:
        ker = np.hanning(n_rise + 2)[1:-1]
        ker /= np.sum(ker)
        tx_wf = fftconvolve(tx_ideal, ker, mode="same")
    else:
        tx_wf = tx_ideal

    rx_wf = fftconvolve(tx_wf, h_causal, mode="full")[: len(tx_wf)]

    # Add deterministic seeded RX Gaussian noise if specified
    noise_rms = float(rx["noise_rms_v"])
    if noise_rms > 0.0:
        rng = np.random.default_rng(20260510)
        rx_wf = rx_wf + rng.normal(0.0, noise_rms, size=len(rx_wf))

    t_vec = np.arange(len(rx_wf), dtype=float) * dt_s
    # Ideal CDR clock recovery via group delay peak of pulse response
    pulse = np.zeros(nspui * 8)
    pulse[nspui : 2 * nspui] = 1.0
    p_resp = fftconvolve(pulse, h_causal, mode="full")[: len(pulse) + len(h_causal) - 1]
    peak_idx = int(np.argmax(np.abs(p_resp)))
    t_delay = max(0.0, (peak_idx - 1.5 * nspui) * dt_s)
    clks = t_delay + (np.arange(nbits, dtype=float) + 0.5) * ui_s

    eye = _analyze_eye_true_bits(
        wf=rx_wf,
        t_vec=t_vec,
        clks=clks,
        tx_bits=tx_bits,
        ui_s=ui_s,
        nspui=nspui,
        n_eye_bits=eye_bits,
        want_plot_traces=want_plot_data,
    )

    ui_ps = 1000.0 / float(link["bit_rate_gbps"])
    dj_ps = float(tx["dj_ps"]) + max(0.0, (1.0 - eye["eye_width_empirical_ui_raw"]) * ui_ps)
    rj_ps = float(tx["rj_ps"])
    tj_1e12_ui = (dj_ps + Q_BER_1E12_PP * rj_ps) / ui_ps
    ew_ber_1e12 = max(0.0, min(eye["eye_width_empirical_ui_raw"], 1.0 - tj_1e12_ui)) if rj_ps > 0.0 else eye["eye_width_empirical_ui_raw"]

    res: dict[str, Any] = {
        "engine": "lti_causal",
        "warnings": warnings,
        "max_singular_value": round(ch["max_singular_value"], 6),
        "nyquist_freq_ghz": round(ch["f_nyq_ghz"], 5),
        "nyquist_sdd21_db": round(ch["nyq_sdd21_db"], 3),
        "nyquist_sdd11_db": round(ch["nyq_sdd11_db"], 3),
        "dc_sdd21_db": round(ch["dc_sdd21_db"], 3),
        "nyquist_sdd21_db_raw": ch["nyq_sdd21_db"],
        "eye_height_worst_mv_raw": eye["eye_height_worst_mv_raw"],
        "eye_height_signed_mv_raw": eye["eye_height_signed_mv_raw"],
        "eye_height_mean_mv_raw": eye["eye_height_mean_mv_raw"],
        "eye_width_empirical_ui_raw": eye["eye_width_empirical_ui_raw"],
        "eye_width_ber_1e12_ui_raw": ew_ber_1e12,
        "optimal_sample_phase_ui": eye["optimal_sample_phase_ui"],
        "alignment_lag_ui": eye["alignment_lag_ui"],
        "alignment_corr": eye["alignment_corr"],
        "q_factor": eye["q_factor"],
        "jitter_ps": {
            "isi_ps": round(max(0.0, (1.0 - eye["eye_width_empirical_ui_raw"]) * ui_ps), 3),
            "dcd_ps": 0.0,
            "pj_ps": 0.0,
            "rj_rms_ps": round(rj_ps, 3),
            "dj_total_ps": round(dj_ps, 3),
        },
        "bit_errors": eye["true_slicer_errors"],
        "bit_errors_dfe": 0,
        "bit_errors_slicer": eye["true_slicer_errors"],
        "folded_uis": eye["folded_uis"],
    }
    if want_plot_data:
        step_f = max(1, len(ch["f_ghz"]) // 200)
        pd = dict(eye["_eye_plot_traces"])
        pd["f_ghz"] = [round(float(x), 4) for x in ch["f_ghz"][::step_f]]
        pd["sdd21_db"] = [round(float(x), 3) for x in ch["sdd21_db"][::step_f]]
        pd["sdd11_db"] = [round(float(x), 3) for x in ch["sdd11_db"][::step_f]]
        res["_plot_data"] = pd
    return res


def _execute_pybert_kernel(payload: dict[str, Any]) -> dict[str, Any]:
    """Run S-parameter preparation + headless PyBERT 11.2 simulation + TRUE-BIT CDR eye analysis."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    import numpy as np
    import pybert.pybert as pb_mod

    pb_mod.error = lambda *args, **kwargs: None
    pb_mod.message = lambda *args, **kwargs: None

    cfg = payload["config"]
    lf_res = payload.get("lineforge_result")
    want_plot_data = bool(payload.get("want_plot_data", False))
    warnings: list[str] = list(payload.get("warnings") or [])

    link = cfg["link"]
    tx = cfg["tx"]
    rx = cfg["rx"]
    bit_rate_gbps = float(link["bit_rate_gbps"])
    if bit_rate_gbps < PYBERT_MIN_BITRATE_GBPS:
        raise ValueError(f"PyBERT requires bit_rate_gbps >= {PYBERT_MIN_BITRATE_GBPS}; use --engine auto or --engine lti.")
    nspui = int(link["nspui"])

    ch = _prepare_channel_s_params(cfg, lf_res)
    warnings.extend(ch["warnings"])

    fs_ghz = bit_rate_gbps * nspui
    ts_fmax_ghz = float(ch["f_ghz"][-1])
    f_max_ghz = min(max(bit_rate_gbps * 5.0, 6.0), 0.44 * fs_ghz, ts_fmax_ghz * 0.98)
    rx_bw_eff_ghz = min(float(rx["bw_ghz"]), 0.40 * fs_ghz, f_max_ghz * 0.92)
    f_step_mhz = max(1.0, min(10.0, round(f_max_ghz * 1000.0 / 1500.0, 2)))

    with tempfile.TemporaryDirectory(prefix="em_eye_gate_") as td:
        wdir = Path(td)
        ch_file = wdir / ("channel_prep.s4p" if ch["nports"] == 4 else "channel_prep.s2p")
        _write_s4p_touchstone(ch_file, ch["f_hz"], ch["s_mat"], ch["z_port"])

        pb = pb_mod.PyBERT(run_simulation=False)
        pb.bit_rate = bit_rate_gbps
        pb.nbits = int(link["nbits"])
        pb.eye_bits = int(link["eye_bits"])
        pb.nspui = nspui
        pb.vod = float(tx["vod_v"])
        pb.rs = float(tx["rs_ohm"])
        pb.cout = float(tx["cout_pf"])
        pb.rin = float(rx["rin_ohm"])
        pb.cin = float(rx["cin_pf"])

        ui_ps = 1000.0 / bit_rate_gbps
        pb.rn = float(rx["noise_rms_v"])
        pb.tx_rj = float(tx["rj_ps"]) / ui_ps if tx["rj_ps"] > 0 else 0.0
        pb.tx_dj = float(tx["dj_ps"]) / ui_ps if tx["dj_ps"] > 0 else 0.0

        pb.f_max = float(f_max_ghz)
        pb.f_step = float(f_step_mhz)
        pb.sum_bw = float(rx_bw_eff_ghz)
        pb.rx_bw = float(rx_bw_eff_ghz)
        pb.ctle_enable = bool(rx["ctle_enable"])
        pb.use_ctle_file = False
        if pb.ctle_enable:
            pb.peak_freq = float(rx["ctle_peak_freq_ghz"])
            pb.peak_mag = float(rx["ctle_peak_mag_db"])

        # PyBERT 11.2 disables DFE via dfe_tap_tuners[i].enabled = False (no use_dfe trait!)
        for tuner in pb.dfe_tap_tuners:
            tuner.enabled = False

        pb.inter_sel = "single"
        pb.ch_file = str(ch_file)
        pb.renumber = False  # Already normalized into (0->1, 2->3) ordering

        sink = io.StringIO()
        with contextlib.redirect_stdout(sink):
            pb_mod.my_run_simulation(pb, initial_run=True, update_plots=False)

        wf = np.asarray(pb.ctle_out if rx["ctle_enable"] else pb.rx_in, dtype=float)
        t_vec = np.asarray(pb.t, dtype=float)
        clks = np.asarray(pb.clock_times, dtype=float)
        tx_bits = np.asarray(pb.bits, dtype=int)
        ui_s = 1.0 / (bit_rate_gbps * 1e9)

        eye = _analyze_eye_true_bits(
            wf=wf,
            t_vec=t_vec,
            clks=clks,
            tx_bits=tx_bits,
            ui_s=ui_s,
            nspui=nspui,
            n_eye_bits=int(link["eye_bits"]),
            want_plot_traces=want_plot_data,
        )

        # Dual-Dirac jitter extraction from PyBERT
        stage = "ctle" if rx["ctle_enable"] else "chnl"
        isi_s = float(getattr(pb, f"isi_{stage}", 0.0) or 0.0)
        dcd_s = float(getattr(pb, f"dcd_{stage}", 0.0) or 0.0)
        pj_s = float(getattr(pb, f"pj_{stage}", 0.0) or 0.0)
        rj_s = float(getattr(pb, f"rj_{stage}", 0.0) or 0.0)
        if not all(math.isfinite(x) for x in (isi_s, dcd_s, pj_s, rj_s)):
            isi_s = dcd_s = pj_s = rj_s = 0.0

        dj_ps = max(0.0, (abs(isi_s) + abs(dcd_s) + abs(pj_s)) * 1e12)
        rj_ps = max(0.0, abs(rj_s) * 1e12)
        tj_1e12_ui = (dj_ps + Q_BER_1E12_PP * rj_ps) / ui_ps
        ew_ber_1e12 = (
            max(0.0, min(eye["eye_width_empirical_ui_raw"], 1.0 - tj_1e12_ui))
            if tj_1e12_ui > 0.0
            else eye["eye_width_empirical_ui_raw"]
        )

        n_errs_dfe = int(getattr(pb, "n_errs_dfe", 0) or 0)
        n_errs_slicer = int(eye["true_slicer_errors"])
        bit_errors = max(n_errs_dfe, n_errs_slicer)

        res: dict[str, Any] = {
            "engine": "pybert",
            "warnings": warnings,
            "max_singular_value": round(ch["max_singular_value"], 6),
            "nyquist_freq_ghz": round(ch["f_nyq_ghz"], 5),
            "nyquist_sdd21_db": round(ch["nyq_sdd21_db"], 3),
            "nyquist_sdd11_db": round(ch["nyq_sdd11_db"], 3),
            "dc_sdd21_db": round(ch["dc_sdd21_db"], 3),
            "nyquist_sdd21_db_raw": ch["nyq_sdd21_db"],
            "eye_height_worst_mv_raw": eye["eye_height_worst_mv_raw"],
            "eye_height_signed_mv_raw": eye["eye_height_signed_mv_raw"],
            "eye_height_mean_mv_raw": eye["eye_height_mean_mv_raw"],
            "eye_width_empirical_ui_raw": eye["eye_width_empirical_ui_raw"],
            "eye_width_ber_1e12_ui_raw": ew_ber_1e12,
            "optimal_sample_phase_ui": eye["optimal_sample_phase_ui"],
            "alignment_lag_ui": eye["alignment_lag_ui"],
            "alignment_corr": eye["alignment_corr"],
            "q_factor": eye["q_factor"],
            "jitter_ps": {
                "isi_ps": round(abs(isi_s) * 1e12, 3),
                "dcd_ps": round(abs(dcd_s) * 1e12, 3),
                "pj_ps": round(abs(pj_s) * 1e12, 3),
                "rj_rms_ps": round(rj_ps, 3),
                "dj_total_ps": round(dj_ps, 3),
            },
            "bit_errors": bit_errors,
            "bit_errors_dfe": n_errs_dfe,
            "bit_errors_slicer": n_errs_slicer,
            "folded_uis": eye["folded_uis"],
            "pybert_f_max_ghz": round(f_max_ghz, 3),
        }
        if want_plot_data:
            step_f = max(1, len(ch["f_ghz"]) // 200)
            pd = dict(eye["_eye_plot_traces"])
            pd["f_ghz"] = [round(float(x), 4) for x in ch["f_ghz"][::step_f]]
            pd["sdd21_db"] = [round(float(x), 3) for x in ch["sdd21_db"][::step_f]]
            pd["sdd11_db"] = [round(float(x), 3) for x in ch["sdd11_db"][::step_f]]
            res["_plot_data"] = pd
        return res


def _render_eye_plot(plot_data: dict[str, Any], cfg: dict[str, Any], sim_res: dict[str, Any], plot_path: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 4.8), dpi=150)

    grid_ui = plot_data["grid_ui"]
    for tr in plot_data["traces_mv"]:
        ax1.plot(grid_ui, tr, color="#1f77b4", alpha=0.14, linewidth=0.7)

    mask = cfg["mask"]
    v_th = plot_data["v_th_mv"]
    ph = plot_data["opt_phase_ui"]
    hw = 0.5 * mask["min_eye_width_ui"]
    hh = 0.5 * mask["min_eye_height_mv"]
    poly_x = [ph - hw, ph, ph + hw, ph, ph - hw]
    poly_y = [v_th, v_th + hh, v_th, v_th - hh, v_th]
    ax1.plot(poly_x, poly_y, color="#d62728", linewidth=1.8, label=f"Mask ({mask['min_eye_height_mv']:.0f} mV, {mask['min_eye_width_ui']:.2f} UI)")
    ax1.fill(poly_x, poly_y, color="#d62728", alpha=0.12)
    ax1.set_title(
        f"{cfg['link']['name']} Eye @ {cfg['link']['bit_rate_gbps']:.3g} Gbps ({sim_res['engine']})\n"
        f"EH={sim_res['eye_height_worst_mv_raw']:.1f} mV, EW={sim_res['eye_width_empirical_ui_raw']:.3f} UI"
    )
    ax1.set_xlabel("Time (UI)")
    ax1.set_ylabel("Differential Voltage (mV)")
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="upper right", fontsize=8)

    f_ghz = plot_data["f_ghz"]
    ax2.plot(f_ghz, plot_data["sdd21_db"], label="Sdd21 (IL)", color="#1f77b4", linewidth=1.6)
    ax2.plot(f_ghz, plot_data["sdd11_db"], label="Sdd11 (RL)", color="#ff7f0e", linewidth=1.2, linestyle="--")
    f_nyq = sim_res["nyquist_freq_ghz"]
    ax2.axvline(f_nyq, color="#2ca02c", linestyle=":", linewidth=1.2, label=f"f_Nyq = {f_nyq:.3g} GHz")
    if mask.get("max_nyquist_il_db") is not None:
        ax2.axhline(-mask["max_nyquist_il_db"], color="#d62728", linestyle="--", linewidth=1.0, label=f"IL limit (-{mask['max_nyquist_il_db']:.1f} dB)")
    ax2.set_title(f"Differential S-Parameters (Nyq IL = {-sim_res['nyquist_sdd21_db']:.2f} dB)")
    ax2.set_xlabel("Frequency (GHz)")
    ax2.set_ylabel("Magnitude (dB)")
    ax2.grid(True, alpha=0.3)
    ax2.legend(loc="lower left", fontsize=8)

    plt.tight_layout()
    plot_path.parent.mkdir(parents=True, exist_ok=True)
    plt.savefig(str(plot_path))
    plt.close(fig)


def run_em_eye(
    spec: dict[str, Any],
    touchstone_override: Path | None = None,
    stackup_override: dict[str, Any] | None = None,
    plot_path: Path | None = None,
    pybert_python: str | None = None,
    lineforge_bin: str | None = None,
    timeout_s: int = 180,
    engine: str = "auto",
    spec_dir: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    if engine not in ("auto", "pybert", "lti"):
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": f"Invalid --engine {engine!r}; expected auto|pybert|lti.",
        }

    cfg, err, warnings = validate_and_normalize_spec(spec, touchstone_override, stackup_override, spec_dir=spec_dir)
    if err or cfg is None:
        rep: dict[str, Any] = {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": err,
            "warnings": warnings,
        }
        if err and "EXAMPLE_SPEC_UNMODIFIED" in err:
            rep["reason"] = "EXAMPLE_SPEC_UNMODIFIED"
            rep["code"] = "EXAMPLE_SPEC_UNMODIFIED"
        return EXIT_INCOMPLETE, rep

    bit_rate_gbps = float(cfg["link"]["bit_rate_gbps"])
    if engine == "pybert" and bit_rate_gbps < PYBERT_MIN_BITRATE_GBPS:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": f"--engine pybert requires bit_rate_gbps >= {PYBERT_MIN_BITRATE_GBPS} (got {bit_rate_gbps}); use --engine auto or --engine lti.",
        }

    # Resolve target engine
    chosen_engine = engine
    if engine == "auto":
        chosen_engine = "lti" if bit_rate_gbps < PYBERT_MIN_BITRATE_GBPS else "pybert"

    # Check required tools
    missing_tools: list[str] = []
    lf_exe: str | None = None
    if cfg["mode"] == "lineforge":
        lf_exe = find_lineforge(lineforge_bin)
        if not lf_exe:
            missing_tools.append("lineforge")

    worker_py: str | None = None
    if chosen_engine == "pybert":
        worker_py = discover_pybert_python(pybert_python)
        if not worker_py:
            missing_tools.append("python(pybert+scikit-rf)")
    else:
        worker_py = sys.executable

    if missing_tools:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "missing_tools": missing_tools,
            "error": f"Required EM/SI tools missing: {', '.join(missing_tools)}. Set --pybert-python or PYBERT_PYTHON if installed in a separate venv.",
        }

    # Step 1: lineforge 2D EM cross-section solve
    lf_res: dict[str, Any] | None = None
    if cfg["mode"] == "lineforge":
        assert lf_exe is not None
        lf_res, lf_err = run_lineforge_solve(lf_exe, cfg["lineforge"], timeout_s=min(timeout_s, 60))
        if lf_err or lf_res is None:
            return EXIT_INCOMPLETE, {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": lf_err or "lineforge returned empty result.",
            }

    # Step 2: Always run kernel in an isolated subprocess worker so timeout_s AND venv isolation are strictly enforced!
    payload = {
        "config": cfg,
        "lineforge_result": lf_res,
        "want_plot_data": plot_path is not None,
        "warnings": warnings,
        "engine": chosen_engine,
    }
    assert worker_py is not None
    try:
        with tempfile.TemporaryDirectory(prefix="em_eye_ipc_") as td:
            req_f = Path(td) / "req.json"
            resp_f = Path(td) / "resp.json"
            req_f.write_text(json.dumps(payload), encoding="utf-8")
            env = os.environ.copy()
            env["QT_QPA_PLATFORM"] = "offscreen"
            p = subprocess.run(
                [worker_py, str(Path(__file__).resolve()), "--_eye-worker", str(req_f), str(resp_f)],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
            if p.returncode != 0 or not resp_f.exists():
                return EXIT_INCOMPLETE, {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "error": f"Eye worker ({chosen_engine}) failed (rc={p.returncode}): {(p.stderr or p.stdout)[-400:]}",
                }
            sim_res = json.loads(resp_f.read_text(encoding="utf-8"))
            if "worker_error" in sim_res:
                w_err = str(sim_res["worker_error"])
                err_rep: dict[str, Any] = {
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "error": f"Eye simulation error: {w_err}",
                }
                for code_tag in (
                    "UNSUPPORTED_TOUCHSTONE_PARAM",
                    "UNSUPPORTED_TOUCHSTONE_REFERENCE",
                    "UNSUPPORTED_TOUCHSTONE_MIXED_MODE",
                    "INVALID_TOUCHSTONE_Z0",
                ):
                    if code_tag in w_err:
                        err_rep["reason"] = code_tag
                        break
                return EXIT_INCOMPLETE, err_rep
    except subprocess.TimeoutExpired:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": f"Eye simulation ({chosen_engine}) timed out after {timeout_s}s.",
        }
    except Exception as exc:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": f"Eye simulation error: {exc}",
        }

    plot_data = sim_res.pop("_plot_data", None)
    all_warnings = sim_res.pop("warnings", warnings)

    # Validate finiteness of all raw metrics before gating (prevents NaN fail-open!)
    eh_raw = _finite(sim_res.get("eye_height_worst_mv_raw"))
    ew_emp_raw = _finite(sim_res.get("eye_width_empirical_ui_raw"))
    ew_ber_raw = _finite(sim_res.get("eye_width_ber_1e12_ui_raw"))
    nyq_sdd21_raw = _finite(sim_res.get("nyquist_sdd21_db_raw"))
    if None in (eh_raw, ew_emp_raw, ew_ber_raw, nyq_sdd21_raw):
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": "Non-finite eye/S-parameter metric returned by simulation kernel.",
        }
    assert eh_raw is not None and ew_emp_raw is not None and ew_ber_raw is not None and nyq_sdd21_raw is not None

    # Step 3: Evaluate compliance mask using UNROUNDED raw values (no rounding-boundary false PASS!)
    mask = cfg["mask"]
    findings: list[dict[str, Any]] = []

    if eh_raw < mask["min_eye_height_mv"]:
        findings.append({
            "severity": "error",
            "rule": "EYE_HEIGHT_MASK_VIOLATION",
            "measured_mv": round(eh_raw, 3),
            "limit_min_mv": mask["min_eye_height_mv"],
            "message": f"Worst-case eye height {eh_raw:.3f} mV < minimum {mask['min_eye_height_mv']:.3f} mV.",
        })

    ew_eff_raw = min(ew_emp_raw, ew_ber_raw)
    if ew_eff_raw < mask["min_eye_width_ui"]:
        findings.append({
            "severity": "error",
            "rule": "EYE_WIDTH_MASK_VIOLATION",
            "measured_empirical_ui": round(ew_emp_raw, 4),
            "measured_ber_1e12_ui": round(ew_ber_raw, 4),
            "limit_min_ui": mask["min_eye_width_ui"],
            "message": f"Effective eye width {ew_eff_raw:.4f} UI (emp={ew_emp_raw:.4f}, BER1e-12={ew_ber_raw:.4f}) < minimum {mask['min_eye_width_ui']:.4f} UI.",
        })

    bit_errs = int(sim_res["bit_errors"])
    if bit_errs > mask["max_bit_errors"]:
        findings.append({
            "severity": "error",
            "rule": "BER_ERROR_VIOLATION",
            "measured_errors": bit_errs,
            "limit_max_errors": mask["max_bit_errors"],
            "message": f"Bit errors ({bit_errs}) exceed maximum allowed ({mask['max_bit_errors']}).",
        })

    nyq_il_mag = -nyq_sdd21_raw
    if mask.get("max_nyquist_il_db") is not None and nyq_il_mag > mask["max_nyquist_il_db"]:
        findings.append({
            "severity": "error",
            "rule": "NYQUIST_IL_VIOLATION",
            "measured_il_db": round(nyq_il_mag, 3),
            "limit_max_il_db": mask["max_nyquist_il_db"],
            "message": f"Nyquist insertion loss {nyq_il_mag:.3f} dB exceeds limit {mask['max_nyquist_il_db']:.3f} dB.",
        })

    if lf_res is not None:
        z_diff_solved = _finite(lf_res.get("z_diff"))
        if z_diff_solved is not None and mask.get("z_diff_target_ohm") is not None and mask.get("z_diff_tol_pct") is not None:
            z_tgt = float(mask["z_diff_target_ohm"])
            z_tol = float(mask["z_diff_tol_pct"])
            err_pct = 100.0 * abs(z_diff_solved - z_tgt) / z_tgt
            if err_pct > z_tol:
                findings.append({
                    "severity": "error",
                    "rule": "ZDIFF_TOLERANCE_VIOLATION",
                    "measured_ohm": round(z_diff_solved, 2),
                    "target_ohm": z_tgt,
                    "tolerance_pct": z_tol,
                    "error_pct": round(err_pct, 2),
                    "message": f"Differential impedance {z_diff_solved:.2f} ohm deviates {err_pct:.2f}% from {z_tgt:.1f} ohm (limit ±{z_tol:.1f}%).",
                })

    if plot_path is not None and plot_data is not None:
        try:
            _render_eye_plot(plot_data, cfg, sim_res, plot_path)
        except Exception as exc:
            all_warnings.append(f"Plot rendering skipped: {exc}")

    passed = len(findings) == 0
    rc = EXIT_PASS if passed else EXIT_DESIGN_VIOLATION
    report: dict[str, Any] = {
        "schema_version": "1.2",
        "status": "PASS" if passed else "DESIGN_VIOLATION",
        "exit_code": rc,
        "engine": sim_res["engine"],
        "preset": cfg.get("preset"),
        "tx_defaults_used": bool(cfg.get("tx_defaults_used", False)),
        "tx": cfg["tx"],
        "link": cfg["link"],
        "channel_mode": cfg["mode"],
        "pybert_python": worker_py if sim_res["engine"] == "pybert" else None,
        "eye_metrics": {
            "eye_height_worst_mv": round(eh_raw, 2),
            "eye_height_signed_mv": round(float(sim_res["eye_height_signed_mv_raw"]), 2),
            "eye_height_mean_mv": round(float(sim_res["eye_height_mean_mv_raw"]), 2),
            "eye_width_empirical_ui": round(ew_emp_raw, 4),
            "eye_width_ber_1e12_ui": round(ew_ber_raw, 4),
            "optimal_sample_phase_ui": round(float(sim_res["optimal_sample_phase_ui"]), 4),
            "bit_errors": bit_errs,
            "bit_errors_dfe": int(sim_res.get("bit_errors_dfe", 0)),
            "bit_errors_slicer": int(sim_res.get("bit_errors_slicer", bit_errs)),
            "alignment_lag_ui": sim_res.get("alignment_lag_ui"),
            "alignment_corr": sim_res.get("alignment_corr"),
            "q_factor": sim_res.get("q_factor"),
            "folded_uis": sim_res["folded_uis"],
            "jitter_ps": sim_res["jitter_ps"],
        },
        "channel_sparam": {
            "max_singular_value": sim_res["max_singular_value"],
            "nyquist_freq_ghz": sim_res["nyquist_freq_ghz"],
            "nyquist_sdd21_db": sim_res["nyquist_sdd21_db"],
            "nyquist_sdd11_db": sim_res["nyquist_sdd11_db"],
            "dc_sdd21_db": sim_res["dc_sdd21_db"],
        },
        "mask": mask,
        "findings": findings,
        "warnings": all_warnings,
    }
    if lf_res is not None:
        report["lineforge_em"] = {
            "type": cfg["lineforge"]["type"],
            "z_diff_ohm": round(float(lf_res["z_diff"]), 3) if "z_diff" in lf_res else None,
            "z_odd_ohm": round(float(lf_res["z_odd"]), 3) if "z_odd" in lf_res else None,
            "z_even_ohm": round(float(lf_res["z_even"]), 3) if "z_even" in lf_res else None,
            "z_common_ohm": round(float(lf_res["z_common"]), 3) if "z_common" in lf_res else None,
            "eps_eff_odd": round(float(lf_res["eps_eff_odd"]), 4) if "eps_eff_odd" in lf_res else None,
            "method": lf_res.get("method"),
        }
    if plot_path is not None and plot_path.exists():
        report["plot_path"] = str(plot_path)
    return rc, report


def run_self_test(pybert_python: str | None = None, lineforge_bin: str | None = None, out: Path | None = None) -> int:
    """Self-test live lineforge + PyBERT + LTI causal engines across all P0 regression cases."""
    try:
        import numpy as np

        # Case 1: Clean 480 Mbps 90-ohm differential microstrip (PyBERT engine) -> PASS (0)
        clean_spec = {
            "link": {"name": "SELF_TEST_CLEAN_90R", "bit_rate_mbps": 480.0, "nbits": 1200, "eye_bits": 400, "nspui": 32, "z_diff_ohm": 90.0},
            "channel": {
                "lineforge": {
                    "type": "edge_coupled_diff_microstrip",
                    "w_mm": 0.275,
                    "s_mm": 0.18,
                    "h_mm": 0.2104,
                    "t_mm": 0.035,
                    "er": 4.6,
                    "tan_delta": 0.02,
                    "length_mm": 60.0,
                }
            },
            "tx": {"vod_v": 0.8, "rs_ohm": 90.0, "cout_pf": 0.5},
            "rx": {"rin_ohm": 90.0, "cin_pf": 0.5, "bw_ghz": 2.0, "ctle_enable": False},
            "parasitics": {"esd_cap_pf": 0.8, "skew_ps": 15.0},
            "mask": {
                "min_eye_height_mv": 250.0,
                "min_eye_width_ui": 0.60,
                "max_bit_errors": 0,
                "max_nyquist_il_db": 4.0,
                "z_diff_target_ohm": 90.0,
                "z_diff_tol_pct": 12.0,
            },
        }

        # Case 2: Severely degraded 5 Gbps channel -> DESIGN_VIOLATION (3)
        bad_spec = {
            "link": {"name": "SELF_TEST_DEGRADED_5G", "bit_rate_gbps": 5.0, "nbits": 1200, "eye_bits": 400, "nspui": 32, "z_diff_ohm": 90.0},
            "channel": {
                "lineforge": {
                    "type": "edge_coupled_diff_microstrip",
                    "w_mm": 0.12,
                    "s_mm": 0.40,
                    "h_mm": 0.2104,
                    "t_mm": 0.035,
                    "er": 4.6,
                    "tan_delta": 0.035,
                    "length_mm": 250.0,
                }
            },
            "tx": {"vod_v": 0.6, "rs_ohm": 90.0, "cout_pf": 1.0},
            "rx": {"rin_ohm": 90.0, "cin_pf": 1.0, "bw_ghz": 5.0, "ctle_enable": False},
            "parasitics": {"esd_cap_pf": 3.5, "mux_r_ohm": 25.0, "skew_ps": 60.0},
            "mask": {
                "min_eye_height_mv": 300.0,
                "min_eye_width_ui": 0.65,
                "max_bit_errors": 0,
                "max_nyquist_il_db": 6.0,
                "z_diff_target_ohm": 90.0,
                "z_diff_tol_pct": 10.0,
            },
        }

        # Case 3 (P0 regression): Sub-100 Mbps (12 Mbps Full-Speed) via --engine auto -> lti_causal PASS (0)!
        sub100m_spec = {
            "link": {"name": "SELF_TEST_12M_FS", "bit_rate_mbps": 12.0, "nbits": 1000, "eye_bits": 300, "nspui": 32, "z_diff_ohm": 90.0},
            "channel": {
                "lineforge": {
                    "type": "edge_coupled_diff_microstrip",
                    "w_mm": 0.275,
                    "s_mm": 0.18,
                    "h_mm": 0.2104,
                    "t_mm": 0.035,
                    "er": 4.6,
                    "tan_delta": 0.02,
                    "length_mm": 80.0,
                }
            },
            "tx": {"vod_v": 3.0, "rs_ohm": 90.0, "cout_pf": 2.0},
            "rx": {"rin_ohm": 90.0, "cin_pf": 2.0, "bw_ghz": 0.12, "ctle_enable": False},
            "parasitics": {"esd_cap_pf": 1.5, "skew_ps": 25.0},
            "mask": {
                "min_eye_height_mv": 1000.0,
                "min_eye_width_ui": 0.70,
                "max_bit_errors": 0,
                "max_nyquist_il_db": 3.0,
                "z_diff_target_ohm": 90.0,
                "z_diff_tol_pct": 12.0,
            },
        }

        # Case 4 (P0 regression): Passivity check under heavy cap (6.3662 pF) + 250 ps skew -> max_sv <= 1.0 + 1e-6!
        f_test = np.array([1.0e9])
        s_thru = np.zeros((1, 4, 4), dtype=complex)
        s_thru[0, 0, 1] = s_thru[0, 1, 0] = s_thru[0, 2, 3] = s_thru[0, 3, 2] = 1.0
        s_skewed = _apply_lumped_parasitics_s4p_raw(
            f_test,
            s_thru,
            50.0,
            {"esd_cap_pf": 6.3662, "mux_cap_pf": 0.0, "via_cap_pf": 0.0, "mux_r_ohm": 0.0, "skew_ps": 250.0, "skew_mm": 0.0},
        )
        skew_max_sv = float(np.max(np.linalg.svd(s_skewed, compute_uv=False)))
        passivity_ok = skew_max_sv <= 1.0 + 1e-6

        # Case 5 (P0 regression): Completely closed Gaussian noise eye -> TRUE BER > 0 and EH == 0.0!
        rng = np.random.default_rng(42)
        tx_b = _generate_prbs_bits(600)
        nsp = 16
        t_v = np.arange(600 * nsp, dtype=float) * (1e-9 / nsp)
        clks_v = (np.arange(600, dtype=float) + 0.5) * 1e-9
        noise_wf = rng.normal(0.0, 0.2, size=len(t_v))
        closed_eye = _analyze_eye_true_bits(noise_wf, t_v, clks_v, tx_b, 1e-9, nsp, 250)
        closed_eye_ok = (closed_eye["true_slicer_errors"] > 50) and (closed_eye["eye_height_worst_mv_raw"] == 0.0)

        # Case 6 (P0 regression): Touchstone with f_max = 1.0 GHz at 5 Gbps (2*f_Nyq = 5.0 GHz) -> exit 4!
        # Case 8 (v6.0): Touchstone v2 (.ts) with [Two-Port Data Order] 12_21 & [Reference] 100 100 -> PASS (0)!
        # Case 9 (v6.0): Non-S Touchstone (Y-parameters) -> exit 4 UNSUPPORTED_TOUCHSTONE_PARAM!
        # Case 10 (v6.0): Touchstone port-count mismatch & invalid negative Z0 -> rejected!
        with tempfile.TemporaryDirectory(prefix="em_eye_st_") as td:
            td_p = Path(td)
            low_s2p = td_p / "low_bw.s2p"
            low_s2p.write_text("# GHZ S RI R 100\n0.01 0 0 0.99 0 0.99 0 0 0\n1.0 0 0 0.90 0 0.90 0 0 0\n", encoding="utf-8")
            low_bw_spec = {
                "link": {"name": "LOW_BW_TS", "bit_rate_gbps": 5.0, "nbits": 800, "eye_bits": 200, "nspui": 32, "z_diff_ohm": 100.0},
                "mask": {"min_eye_height_mv": 100.0, "min_eye_width_ui": 0.5, "max_bit_errors": 0},
            }
            rc_low_bw, r_low_bw = run_em_eye(low_bw_spec, touchstone_override=low_s2p, engine="lti", timeout_s=60)

            # Case 8: Valid Touchstone v2.0 with [Two-Port Data Order] 12_21 and [Reference] 100 100
            v2_ts = td_p / "channel_v2.ts"
            v2_ts.write_text(
                "! Touchstone v2.0 2-port with 12_21 order and [Reference] override\n"
                "[Version] 2.0\n"
                "# GHZ S RI R 50\n"
                "[Number of Ports] 2\n"
                "[Two-Port Data Order] 12_21\n"
                "[Number of Frequencies] 4\n"
                "[Reference] 100.0 100.0\n"
                "[Network Data]\n"
                "0.001  0.0 0.0   0.98 0.0   0.95 0.0   0.0 0.0\n"
                "0.500  0.0 0.0   0.96 0.0   0.93 0.0   0.0 0.0\n"
                "1.000  0.0 0.0   0.94 0.0   0.91 0.0   0.0 0.0\n"
                "2.000  0.0 0.0   0.90 0.0   0.88 0.0   0.0 0.0\n"
                "[End]\n",
                encoding="utf-8",
            )
            f_v2, s_v2, z0_v2, np_v2 = _read_touchstone_numpy(v2_ts)
            v2_parse_ok = (
                np_v2 == 2
                and math.isclose(z0_v2, 100.0, rel_tol=1e-9)
                and len(f_v2) == 4
                and math.isclose(float(np.real(s_v2[0, 0, 1])), 0.98, abs_tol=1e-9)  # S12
                and math.isclose(float(np.real(s_v2[0, 1, 0])), 0.95, abs_tol=1e-9)  # S21
            )
            v2_eye_spec = {
                "link": {"name": "TS_V2_12_21", "bit_rate_mbps": 500.0, "nbits": 800, "eye_bits": 200, "nspui": 32, "z_diff_ohm": 100.0},
                "tx": {"vod_v": 1.0, "rs_ohm": 100.0, "cout_pf": 0.2},
                "rx": {"rin_ohm": 100.0, "cin_pf": 0.2, "bw_ghz": 1.5, "ctle_enable": False},
                "mask": {"min_eye_height_mv": 300.0, "min_eye_width_ui": 0.60, "max_bit_errors": 0},
            }
            rc_v2, r_v2 = run_em_eye(v2_eye_spec, touchstone_override=v2_ts, engine="lti", timeout_s=60)

            # Case 9: Y-parameter Touchstone -> MUST reject with exit 4 UNSUPPORTED_TOUCHSTONE_PARAM!
            y_s2p = td_p / "admittance.s2p"
            y_s2p.write_text(
                "# GHZ Y RI R 50\n"
                "0.01  0.02 0.0  -0.01 0.0  -0.01 0.0  0.02 0.0\n"
                "2.00  0.02 0.0  -0.01 0.0  -0.01 0.0  0.02 0.0\n",
                encoding="utf-8",
            )
            rc_y, r_y = run_em_eye(v2_eye_spec, touchstone_override=y_s2p, engine="lti", timeout_s=60)

            # Case 10: Port-count mismatch (.s2p with [Number of Ports] 4) & non-positive Z0 rejected
            bad_port_s2p = td_p / "mismatch.s2p"
            bad_port_s2p.write_text("[Version] 2.0\n# GHZ S RI R 50\n[Number of Ports] 4\n[Network Data]\n0.1 0 0\n[End]\n", encoding="utf-8")
            bad_z0_s2p = td_p / "bad_z0.s2p"
            bad_z0_s2p.write_text("# GHZ S RI R -50\n0.01 0 0 0.99 0 0.99 0 0 0\n2.0 0 0 0.9 0 0.9 0 0 0\n", encoding="utf-8")
            port_mismatch_rejected = False
            try:
                _read_touchstone_numpy(bad_port_s2p)
            except ValueError as exc:
                port_mismatch_rejected = "port count mismatch" in str(exc).lower()
            bad_z0_rejected = False
            try:
                _read_touchstone_numpy(bad_z0_s2p)
            except ValueError as exc:
                bad_z0_rejected = "INVALID_TOUCHSTONE_Z0" in str(exc)

        # Case 7: Invalid NaN spec -> exit 4
        bad_nan_spec = {
            "link": {"bit_rate_gbps": float("nan")},
            "mask": {"min_eye_height_mv": 200.0, "min_eye_width_ui": 0.5},
        }

        rc1, r1 = run_em_eye(clean_spec, pybert_python=pybert_python, lineforge_bin=lineforge_bin, timeout_s=120, engine="auto")
        if rc1 == EXIT_TOOL_MISSING:
            _emit_report({"self_test": "TOOL_MISSING", "detail": r1}, EXIT_TOOL_MISSING, out)
            return EXIT_TOOL_MISSING
        rc2, r2 = run_em_eye(bad_spec, pybert_python=pybert_python, lineforge_bin=lineforge_bin, timeout_s=120, engine="auto")
        rc3, r3 = run_em_eye(sub100m_spec, pybert_python=pybert_python, lineforge_bin=lineforge_bin, timeout_s=120, engine="auto")
        rc7, _ = run_em_eye(bad_nan_spec, pybert_python=pybert_python, lineforge_bin=lineforge_bin, timeout_s=60, engine="auto")
        rc_ex, r_ex = run_em_eye(json.loads(EXAMPLE_SPEC), pybert_python=pybert_python, lineforge_bin=lineforge_bin, timeout_s=60, engine="auto")

        ok = (
            rc1 == EXIT_PASS
            and r1.get("engine") == "pybert"
            and rc2 == EXIT_DESIGN_VIOLATION
            and rc3 == EXIT_PASS
            and r3.get("engine") == "lti_causal"
            and passivity_ok
            and closed_eye_ok
            and rc_low_bw == EXIT_INCOMPLETE
            and rc7 == EXIT_INCOMPLETE
            and rc_ex == EXIT_INCOMPLETE
            and r_ex.get("reason") == "EXAMPLE_SPEC_UNMODIFIED"
            and v2_parse_ok
            and rc_v2 == EXIT_PASS
            and rc_y == EXIT_INCOMPLETE
            and r_y.get("reason") == "UNSUPPORTED_TOUCHSTONE_PARAM"
            and port_mismatch_rejected
            and bad_z0_rejected
        )
        out_rep = {
            "self_test": "PASS" if ok else "FAIL",
            "cases": {
                "clean_480mbps_pybert": {
                    "expected_rc": EXIT_PASS,
                    "actual_rc": rc1,
                    "engine": r1.get("engine"),
                    "z_diff_ohm": (r1.get("lineforge_em") or {}).get("z_diff_ohm"),
                    "eye_height_worst_mv": (r1.get("eye_metrics") or {}).get("eye_height_worst_mv"),
                    "eye_width_empirical_ui": (r1.get("eye_metrics") or {}).get("eye_width_empirical_ui"),
                    "max_singular_value": (r1.get("channel_sparam") or {}).get("max_singular_value"),
                    "bit_errors": (r1.get("eye_metrics") or {}).get("bit_errors"),
                    "error": r1.get("error"),
                },
                "degraded_5gbps_pybert": {
                    "expected_rc": EXIT_DESIGN_VIOLATION,
                    "actual_rc": rc2,
                    "findings_count": len(r2.get("findings") or []),
                    "eye_height_worst_mv": (r2.get("eye_metrics") or {}).get("eye_height_worst_mv"),
                    "error": r2.get("error"),
                },
                "sub100m_12mbps_auto_lti": {
                    "expected_rc": EXIT_PASS,
                    "actual_rc": rc3,
                    "engine": r3.get("engine"),
                    "eye_height_worst_mv": (r3.get("eye_metrics") or {}).get("eye_height_worst_mv"),
                    "eye_width_empirical_ui": (r3.get("eye_metrics") or {}).get("eye_width_empirical_ui"),
                    "bit_errors": (r3.get("eye_metrics") or {}).get("bit_errors"),
                    "error": r3.get("error"),
                },
                "passivity_skew_check": {
                    "max_singular_value": round(skew_max_sv, 6),
                    "pass": passivity_ok,
                },
                "closed_eye_true_ber": {
                    "true_slicer_errors": closed_eye["true_slicer_errors"],
                    "eye_height_worst_mv": round(closed_eye["eye_height_worst_mv_raw"], 3),
                    "pass": closed_eye_ok,
                },
                "touchstone_low_fmax_rejected": {
                    "expected_rc": EXIT_INCOMPLETE,
                    "actual_rc": rc_low_bw,
                    "error": r_low_bw.get("error"),
                },
                "nan_rejected": {
                    "expected_rc": EXIT_INCOMPLETE,
                    "actual_rc": rc7,
                },
                "touchstone_v2_12_21_and_reference": {
                    "parse_ok": v2_parse_ok,
                    "expected_rc": EXIT_PASS,
                    "actual_rc": rc_v2,
                    "eye_height_worst_mv": (r_v2.get("eye_metrics") or {}).get("eye_height_worst_mv"),
                    "error": r_v2.get("error"),
                },
                "touchstone_y_param_rejected": {
                    "expected_rc": EXIT_INCOMPLETE,
                    "actual_rc": rc_y,
                    "reason": r_y.get("reason"),
                    "error": r_y.get("error"),
                },
                "touchstone_port_mismatch_and_bad_z0_rejected": {
                    "port_mismatch_rejected": port_mismatch_rejected,
                    "bad_z0_rejected": bad_z0_rejected,
                    "pass": port_mismatch_rejected and bad_z0_rejected,
                },
                "example_spec_rejected": {
                    "expected_rc": EXIT_INCOMPLETE,
                    "actual_rc": rc_ex,
                    "reason": r_ex.get("reason"),
                },
            },
        }
        _emit_report(out_rep, EXIT_PASS if ok else EXIT_INCOMPLETE, out)
        return EXIT_PASS if ok else EXIT_INCOMPLETE
    except Exception as exc:
        _emit_report({"self_test": "FAIL", "status": "INTERNAL_ERROR", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}, EXIT_INCOMPLETE, out)
        return EXIT_INCOMPLETE


def main() -> int:
    try:
        parser = argparse.ArgumentParser(description="High-speed & full-speed EM + Eye Diagram verification gate (v6.1).")
        parser.add_argument("--spec", type=Path, help="Path to eye/channel specification JSON.")
        parser.add_argument("--touchstone", type=Path, help="Optional Touchstone (.s4p/.s2p) override.")
        parser.add_argument("--stackup", type=Path, help="Optional lineforge stackup/geometry JSON override.")
        parser.add_argument("--plot", type=Path, help="Optional output PNG path for Eye Diagram & S-parameters.")
        parser.add_argument(
            "--engine",
            choices=("auto", "pybert", "lti"),
            default="auto",
            help="Simulation engine: auto (PyBERT >=100 Mbps, LTI causal <100 Mbps), pybert, or lti.",
        )
        parser.add_argument("--pybert-python", type=str, default=None, help="Python executable with pybert & scikit-rf.")
        parser.add_argument("--lineforge", type=str, default=None, help="Path to lineforge binary.")
        parser.add_argument("--timeout", type=int, default=180, help="Solver timeout in seconds (default 180).")
        parser.add_argument("--out", type=Path, help="Optional output path for JSON report (also printed to stdout).")
        parser.add_argument("--example-spec", action="store_true", help="Print a minimal JSON specification and exit")
        parser.add_argument("--self-test", action="store_true", help="Run built-in live lineforge + PyBERT + LTI self-tests.")
        parser.add_argument("--_eye-worker", nargs=2, metavar=("REQ_JSON", "RESP_JSON"), help=argparse.SUPPRESS)
        args = parser.parse_args()

        if args.example_spec:
            print(EXAMPLE_SPEC)
            return 0

        if args._eye_worker:
            req_p, resp_p = Path(args._eye_worker[0]), Path(args._eye_worker[1])
            try:
                payload = json.loads(req_p.read_text(encoding="utf-8"))
                eng = payload.get("engine", "pybert")
                res = _execute_lti_causal_kernel(payload) if eng == "lti" else _execute_pybert_kernel(payload)
                resp_p.write_text(json.dumps(res), encoding="utf-8")
                return 0
            except Exception as exc:
                resp_p.write_text(json.dumps({"worker_error": str(exc)}), encoding="utf-8")
                return 0

        if args.self_test:
            return run_self_test(pybert_python=args.pybert_python, lineforge_bin=args.lineforge, out=args.out)

        if not args.spec:
            _emit_report({
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": "Missing --spec <eye_spec.json> (or use --self-test).",
            }, EXIT_INCOMPLETE, args.out)
            return EXIT_INCOMPLETE

        try:
            spec_raw = args.spec.read_bytes()
            spec_sha256 = hashlib.sha256(spec_raw).hexdigest()
            spec = json.loads(spec_raw.decode("utf-8"))
        except Exception as exc:
            _emit_report({
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"Failed to read spec JSON: {exc}",
            }, EXIT_INCOMPLETE, args.out)
            return EXIT_INCOMPLETE

        stackup_override = None
        if args.stackup:
            try:
                stackup_override = json.loads(args.stackup.read_text(encoding="utf-8"))
            except Exception as exc:
                _emit_report({
                    "status": "VALIDATION_INCOMPLETE",
                    "exit_code": EXIT_INCOMPLETE,
                    "spec_sha256": spec_sha256,
                    "error": f"Failed to read stackup JSON: {exc}",
                }, EXIT_INCOMPLETE, args.out)
                return EXIT_INCOMPLETE

        rc, report = run_em_eye(
            spec=spec,
            touchstone_override=args.touchstone,
            stackup_override=stackup_override,
            plot_path=args.plot,
            pybert_python=args.pybert_python,
            lineforge_bin=args.lineforge,
            timeout_s=args.timeout,
            engine=args.engine,
            spec_dir=args.spec.resolve().parent,
        )
        report["spec_sha256"] = spec_sha256
        _emit_report(report, rc, args.out)
        return rc
    except Exception as exc:
        print(_report_json({
            "status": "INTERNAL_ERROR",
            "exit_code": EXIT_INCOMPLETE,
            "error": str(exc),
        }, EXIT_INCOMPLETE))
        return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())

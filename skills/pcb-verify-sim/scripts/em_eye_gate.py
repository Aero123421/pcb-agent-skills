#!/usr/bin/env python3
"""Universal High-Speed Channel EM + PyBERT Eye Diagram Verification Gate.

Evaluates high-speed differential or single-ended PCB channels end-to-end using:
  1. Direct Touchstone (.s4p / .s2p) S-parameters (e.g., from openEMS 3D FDTD or VNA), OR
  2. Cross-section 2D EM synthesis via `lineforge solve` + causal skin/dielectric RLGC
     + optional lumped ESD/MUX parasitics and intra-pair skew.
  3. Headless time-domain channel & CDR eye simulation via `PyBERT` + `scikit-rf`.

Exit codes (unified fail-closed contract):
  0 = PASS (all eye mask, BER, insertion-loss, and impedance checks met)
  1 = TOOL_MISSING (PyBERT/scikit-rf environment or required lineforge binary not found)
  3 = DESIGN_VIOLATION (eye height/width mask breach, bit errors, IL or Zdiff violation)
  4 = VALIDATION_INCOMPLETE (malformed/NaN spec, missing Touchstone, solver error)

Pure JSON is always written to stdout. No project- or host-specific paths are hardcoded.
"""

from __future__ import annotations

import argparse
import contextlib
import io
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

EXIT_PASS = 0
EXIT_TOOL_MISSING = 1
EXIT_DESIGN_VIOLATION = 3
EXIT_INCOMPLETE = 4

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


def _finite(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _finite_pos(val: Any) -> float | None:
    f = _finite(val)
    return f if (f is not None and f > 0.0) else None


def _finite_nonneg(val: Any) -> float | None:
    f = _finite(val)
    return f if (f is not None and f >= 0.0) else None


def _probe_pybert_python(py_bin: str) -> bool:
    if not py_bin or not Path(py_bin).exists():
        return False
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    try:
        p = subprocess.run(
            [py_bin, "-c", "import pybert, skrf"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        return p.returncode == 0
    except Exception:
        return False


def discover_pybert_python(explicit: str | None = None) -> tuple[str | None, bool]:
    """Locate a Python executable capable of importing `pybert` and `skrf`.

    Returns (python_path, is_current_interpreter).
    """
    if explicit:
        resolved = shutil.which(explicit) or explicit
        if _probe_pybert_python(resolved):
            same = Path(resolved).resolve() == Path(sys.executable).resolve()
            return resolved, same
        return None, False

    # Fast check if already importable in-process
    try:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import pybert  # noqa: F401
        import skrf  # noqa: F401

        return sys.executable, True
    except Exception:
        pass

    candidates: list[str] = []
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
            return cand, False
    return None, False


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
) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    warnings: list[str] = []
    if not isinstance(raw, dict):
        return None, "Spec root must be a JSON object.", warnings

    link = raw.get("link") or {}
    channel = dict(raw.get("channel") or {})
    mask = raw.get("mask") or {}
    tx = raw.get("tx") or {}
    rx = raw.get("rx") or {}
    parasitics = dict(raw.get("parasitics") or {})

    if not isinstance(link, dict) or not isinstance(mask, dict):
        return None, "'link' and 'mask' must be JSON objects.", warnings

    # Bit rate (supports bit_rate_gbps or bit_rate_mbps)
    bit_rate_gbps = _finite_pos(link.get("bit_rate_gbps"))
    if bit_rate_gbps is None and "bit_rate_mbps" in link:
        mbps = _finite_pos(link.get("bit_rate_mbps"))
        bit_rate_gbps = (mbps / 1000.0) if mbps is not None else None
    if bit_rate_gbps is None:
        return None, "link.bit_rate_gbps (or link.bit_rate_mbps) must be a finite positive number.", warnings

    nbits = link.get("nbits", 2000)
    eye_bits = link.get("eye_bits", min(600, max(200, int(nbits) // 3 if isinstance(nbits, int) else 600)))
    nspui = link.get("nspui", 32)
    if not isinstance(nbits, int) or nbits < 500:
        return None, "link.nbits must be an integer >= 500.", warnings
    if not isinstance(eye_bits, int) or eye_bits < 100 or eye_bits >= nbits:
        return None, "link.eye_bits must be an integer in [100, nbits).", warnings
    if not isinstance(nspui, int) or nspui < 16:
        return None, "link.nspui must be an integer >= 16.", warnings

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
    rx_rin = _finite_pos(rx.get("rin_ohm", z_ref))
    rx_cin_pf = _finite_nonneg(rx.get("cin_pf", 0.5))
    rx_bw_ghz = _finite_pos(rx.get("bw_ghz", max(bit_rate_gbps * 3.0, 2.0)))
    ctle_enable = bool(rx.get("ctle_enable", False))
    ctle_peak_freq_ghz = _finite_pos(rx.get("ctle_peak_freq_ghz", max(bit_rate_gbps * 0.5, 0.5)))
    ctle_peak_mag_db = _finite_nonneg(rx.get("ctle_peak_mag_db", 3.0))

    if None in (vod, tx_rs, tx_cout_pf, tx_rj_ps, tx_dj_ps, rx_rin, rx_cin_pf, rx_bw_ghz, ctle_peak_freq_ghz, ctle_peak_mag_db):
        return None, "Invalid or non-finite numeric parameter in tx/rx configuration.", warnings

    # Mask parameters
    min_eh_mv = _finite_pos(mask.get("min_eye_height_mv"))
    min_ew_ui = _finite_pos(mask.get("min_eye_width_ui"))
    max_ber_errs = mask.get("max_bit_errors", 0)
    if min_eh_mv is None or min_ew_ui is None or min_ew_ui >= 1.0:
        return None, "mask.min_eye_height_mv (>0) and mask.min_eye_width_ui (0 < w < 1) are required.", warnings
    if not isinstance(max_ber_errs, int) or max_ber_errs < 0:
        return None, "mask.max_bit_errors must be a non-negative integer.", warnings

    max_nyq_il_db = _finite_pos(mask["max_nyquist_il_db"]) if "max_nyquist_il_db" in mask else None
    if "max_nyquist_il_db" in mask and max_nyq_il_db is None:
        return None, "mask.max_nyquist_il_db must be finite positive (loss magnitude in dB).", warnings

    z_target = _finite_pos(mask.get("z_diff_target_ohm", channel.get("z_diff_target_ohm")))
    z_tol_pct = _finite_pos(mask.get("z_diff_tol_pct", channel.get("z_diff_tol_pct")))
    if ("z_diff_target_ohm" in mask or "z_diff_tol_pct" in mask) and (z_target is None or z_tol_pct is None):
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
        ts_path = Path(str(channel["touchstone"]))

    lf_cfg: dict[str, Any] | None = None
    if stackup_override is not None:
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
        f_eval_ghz = _finite_pos(lf_cfg.get("f_eval_ghz", max(bit_rate_gbps * 0.5, 0.5)))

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
        },
        "rx": {
            "rin_ohm": rx_rin,
            "cin_pf": rx_cin_pf,
            "bw_ghz": rx_bw_ghz,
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
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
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

    return data, None


# ---------------------------------------------------------------------------
# PyBERT + scikit-rf Worker Core (runs in PyBERT-capable Python environment)
# ---------------------------------------------------------------------------

def _execute_pybert_kernel(payload: dict[str, Any]) -> dict[str, Any]:
    """Run S-parameter preparation + headless PyBERT simulation + CDR eye analysis."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    import numpy as np
    import skrf as rf
    import pybert.pybert as pb_mod

    # Prevent TraitsUI modal popups from blocking headless runs
    pb_mod.error = lambda *args, **kwargs: None
    pb_mod.message = lambda *args, **kwargs: None

    cfg = payload["config"]
    lf_res = payload.get("lineforge_result")
    want_plot_data = bool(payload.get("want_plot_data", False))
    warnings: list[str] = list(payload.get("warnings") or [])

    link = cfg["link"]
    tx = cfg["tx"]
    rx = cfg["rx"]
    par = cfg["parasitics"]
    bit_rate_gbps = float(link["bit_rate_gbps"])
    nspui = int(link["nspui"])
    z_ref_diff = float(link["z_diff_ohm"])
    z_ref_se = 0.5 * z_ref_diff

    fs_ghz = bit_rate_gbps * nspui
    # Guard against scipy iirfilter Wn >= 1 inside PyBERT
    f_max_ghz = min(max(bit_rate_gbps * 5.0, 6.0), 0.44 * fs_ghz)
    rx_bw_eff_ghz = min(float(rx["bw_ghz"]), 0.40 * fs_ghz)
    f_step_mhz = max(1.0, min(10.0, round(f_max_ghz * 1000.0 / 1500.0, 2)))

    c0 = 2.99792458e8
    mu0 = 4.0 * math.pi * 1e-7
    sigma_cu = 5.8e7  # S/m

    def _apply_lumped_parasitics_s4p(ntwk_4p: Any, z_se: float) -> Any:
        """Cascade optional lumped ESD/MUX/via parasitics & intra-pair skew on a 4-port (1->2, 3->4) network."""
        f_hz = ntwk_4p.f
        w = 2.0 * np.pi * f_hz
        n_f = len(f_hz)
        c_shunt = (par["esd_cap_pf"] + par["mux_cap_pf"] + par["via_cap_pf"]) * 1e-12
        r_ser = par["mux_r_ohm"]
        # Convert skew_mm to seconds using nominal propagation velocity (~1.6e8 m/s on FR4 if touchstone)
        vp_nom = float(lf_res.get("vp_odd", 1.6e8)) if isinstance(lf_res, dict) and lf_res.get("vp_odd") else 1.6e8
        skew_s = par["skew_ps"] * 1e-12 + (par["skew_mm"] * 1e-3 / max(vp_nom, 1e7))

        if c_shunt <= 0.0 and r_ser <= 0.0 and skew_s <= 0.0:
            return ntwk_4p

        # Build a 4-port shunt+series+skew block in (1->2, 3->4) convention
        # Per line (P: 1->2, N: 3->4): series R followed by shunt C to GND
        # ABCD of [series R] * [shunt C]:
        # A = 1 + j*w*C*R, B = R, C_abcd = j*w*C, D = 1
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

        # Intra-pair skew applied as pure delay phase on P line (ports 0->1)
        phase_skew = np.exp(-1j * w * skew_s)
        s_blk = np.zeros((n_f, 4, 4), dtype=complex)
        # P line: ports 0, 1
        s_blk[:, 0, 0] = s11_l
        s_blk[:, 0, 1] = s12_l * phase_skew
        s_blk[:, 1, 0] = s21_l * phase_skew
        s_blk[:, 1, 1] = s22_l
        # N line: ports 2, 3
        s_blk[:, 2, 2] = s11_l
        s_blk[:, 2, 3] = s12_l
        s_blk[:, 3, 2] = s21_l
        s_blk[:, 3, 3] = s22_l

        blk = rf.Network(f=f_hz, s=s_blk, z0=z_se)
        # Cascade at receiver end of 4-port (1->2, 3->4) by converting to 2-port blocks via connect
        # Connect ntwk port 1 -> blk port 0, ntwk port 3 -> blk port 2
        # Cleanest universal 4-port cascade in (0->1, 2->3) ordering using Redheffer star product
        # Permute [0,1,2,3] -> [0,2,1,3] (inputs=[0,2], outputs=[1,3])
        perm = [0, 2, 1, 3]
        inv_perm = [0, 2, 1, 3]
        Sa = ntwk_4p.s[:, perm, :][:, :, perm]
        Sb = blk.s[:, perm, :][:, :, perm]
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
        Sc = Sc_io[:, inv_perm, :][:, :, inv_perm]
        return rf.Network(f=f_hz, s=Sc, z0=z_se)

    def _synthesize_lineforge_s4p(lf_cfg: dict[str, Any], lf_data: dict[str, Any]) -> Any:
        """Synthesize causal 4-port (1->2, 3->4) RLGC Touchstone from lineforge solved cross-section."""
        f_stop_hz = max(20.0e9, 2.5 * f_max_ghz * 1e9)
        n_pts = 801
        f_hz = np.linspace(1.0e6, f_stop_hz, n_pts)
        w = 2.0 * np.pi * f_hz

        length_m = float(lf_cfg["length_mm"]) * 1e-3
        w_m = float(lf_cfg["w_mm"]) * 1e-3
        t_m = float(lf_cfg["t_mm"]) * 1e-3
        er = float(lf_cfg["er"])
        tan_d = float(lf_cfg["tan_delta"])
        rough_m = float(lf_cfg["roughness_um"]) * 1e-6

        is_diff = lf_cfg["type"] in DIFF_LINEFORGE_TYPES
        if is_diff:
            z_odd = float(lf_data["z_odd"])
            z_even = float(lf_data["z_even"])
            eps_odd = float(lf_data["eps_eff_odd"])
            eps_even = float(lf_data["eps_eff_even"])
            vp_odd = float(lf_data["vp_odd"])
            vp_even = float(lf_data["vp_even"])
        else:
            z0_se = float(lf_data.get("z0", lf_data.get("z_odd", z_ref_se)))
            eps_eff = float(lf_data.get("eps_eff", er))
            vp = float(lf_data.get("vp", c0 / math.sqrt(max(eps_eff, 1.0))))
            z_odd = z_even = z0_se
            eps_odd = eps_even = eps_eff
            vp_odd = vp_even = vp

        def _mode_s2p(zm: float, eps_m: float, vp_m: float) -> tuple[np.ndarray, np.ndarray]:
            # Skin depth & Hammerstad-Bekkadal roughness factor
            delta_s = np.sqrt(2.0 / (w * mu0 * sigma_cu))
            k_rough = 1.0 + (2.0 / np.pi) * np.arctan(1.4 * (rough_m / np.maximum(delta_s, 1e-12)) ** 2)
            r_surf = np.sqrt(w * mu0 / (2.0 * sigma_cu)) * k_rough
            # Effective conductor perimeter (signal + return path ~ 1.5x signal loss)
            r_ac = 1.5 * r_surf / max(w_m + t_m, 1e-6)
            r_dc = 1.0 / (sigma_cu * max(w_m * t_m, 1e-12))
            r_per_m = np.sqrt(r_dc ** 2 + r_ac ** 2)
            alpha_c = r_per_m / (2.0 * zm)

            # Dielectric attenuation with Hammerstad-Jensen filling factor
            if er > 1.001 and eps_m > 1.001:
                fill_q = (er * (eps_m - 1.0)) / (eps_m * (er - 1.0))
                fill_q = max(0.0, min(1.0, fill_q))
            else:
                fill_q = 1.0
            alpha_d = (np.pi * f_hz * math.sqrt(max(eps_m, 1.0)) / c0) * tan_d * fill_q

            # Causal propagation constant (internal skin inductance adds +alpha_c to beta)
            alpha = alpha_c + alpha_d
            beta = (w / max(vp_m, 1e7)) + alpha_c
            gamma = alpha + 1j * beta

            # Standard transmission-line 2-port S-parameters normalized to z_ref_se
            gl = gamma * length_m
            cosh_gl = np.cosh(gl)
            sinh_gl = np.sinh(gl)
            denom = 2.0 * zm * z_ref_se * cosh_gl + (zm ** 2 + z_ref_se ** 2) * sinh_gl
            s11 = ((zm ** 2 - z_ref_se ** 2) * sinh_gl) / denom
            s21 = (2.0 * zm * z_ref_se) / denom
            return s11, s21

        s11_o, s21_o = _mode_s2p(z_odd, eps_odd, vp_odd)
        s11_e, s21_e = _mode_s2p(z_even, eps_even, vp_even)

        # Combine odd/even modes into 4-port single-ended S-matrix (1->2, 3->4)
        # S11=S22=S33=S44 = 0.5*(Se11 + So11)
        # S13=S31=S24=S42 = 0.5*(Se11 - So11)  (NEXT)
        # S21=S12=S43=S34 = 0.5*(Se21 + So21)  (Thru)
        # S41=S14=S23=S32 = 0.5*(Se21 - So21)  (FEXT)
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

        return rf.Network(f=f_hz, s=s_se, z0=z_ref_se)

    def _extract_diff_s2p(ntwk: Any, renumber: bool) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Return (f_ghz, sdd21_db, sdd11_db) from a 2-port or 4-port scikit-rf Network."""
        f_ghz = ntwk.f / 1e9
        if ntwk.nports == 2:
            s21 = ntwk.s[:, 1, 0]
            s11 = ntwk.s[:, 0, 0]
        elif ntwk.nports == 4:
            n_copy = ntwk.copy()
            if renumber:
                # 1->3, 2->4 to 1->2, 3->4
                n_copy.renumber([0, 1, 2, 3], [0, 2, 1, 3])
            # In (0->1, 2->3) ordering: diff input = (0 - 2)/sqrt(2), diff output = (1 - 3)/sqrt(2)
            s = n_copy.s
            s21 = 0.5 * (s[:, 1, 0] - s[:, 1, 2] - s[:, 3, 0] + s[:, 3, 2])
            s11 = 0.5 * (s[:, 0, 0] - s[:, 0, 2] - s[:, 2, 0] + s[:, 2, 2])
        else:
            raise ValueError(f"Unsupported Touchstone port count: {ntwk.nports} (expected 2 or 4).")
        s21_db = 20.0 * np.log10(np.maximum(np.abs(s21), 1e-12))
        s11_db = 20.0 * np.log10(np.maximum(np.abs(s11), 1e-12))
        return f_ghz, s21_db, s11_db

    with tempfile.TemporaryDirectory(prefix="em_eye_gate_") as td:
        wdir = Path(td)
        renumber = bool(cfg["renumber"])

        if cfg["mode"] == "lineforge":
            ntwk = _synthesize_lineforge_s4p(cfg["lineforge"], lf_res)
            ntwk = _apply_lumped_parasitics_s4p(ntwk, z_ref_se)
            renumber = False
            ch_file = wdir / "channel_synth.s4p"
            ntwk.write_touchstone(str(ch_file.with_suffix("")), write_z0=True)
        else:
            src_ts = Path(cfg["touchstone"])
            ntwk = rf.Network(str(src_ts))
            if ntwk.nports not in (2, 4):
                raise ValueError(f"Touchstone {src_ts.name} has {ntwk.nports} ports; only 2-port (.s2p) or 4-port (.s4p) supported.")
            if not np.all(np.isfinite(ntwk.s)):
                raise ValueError("Touchstone contains NaN/Inf S-parameters.")

            # Check frequency coverage relative to PyBERT f_max
            ts_fmax_ghz = float(ntwk.f[-1]) / 1e9
            if ts_fmax_ghz < f_max_ghz * 1.02:
                warnings.append(
                    f"Touchstone max frequency ({ts_fmax_ghz:.3f} GHz) is below PyBERT f_max ({f_max_ghz:.3f} GHz); "
                    "clamped f_max to Touchstone span for causal fidelity."
                )
                f_max_ghz = max(min(f_max_ghz, ts_fmax_ghz * 0.98), bit_rate_gbps * 1.2)
                rx_bw_eff_ghz = min(rx_bw_eff_ghz, f_max_ghz * 0.9)

            if ntwk.nports == 4:
                if renumber:
                    ntwk.renumber([0, 1, 2, 3], [0, 2, 1, 3])
                    renumber = False
                ntwk = _apply_lumped_parasitics_s4p(ntwk, float(np.real(ntwk.z0[0, 0])))
                ch_file = wdir / "channel_prep.s4p"
                ntwk.write_touchstone(str(ch_file.with_suffix("")), write_z0=True)
            else:
                ch_file = wdir / "channel_prep.s2p"
                ntwk.write_touchstone(str(ch_file.with_suffix("")), write_z0=True)

        f_ghz_arr, sdd21_db, sdd11_db = _extract_diff_s2p(ntwk, renumber=False)
        f_nyq_ghz = 0.5 * bit_rate_gbps
        nyq_sdd21_db = float(np.interp(f_nyq_ghz, f_ghz_arr, sdd21_db))
        nyq_sdd11_db = float(np.interp(f_nyq_ghz, f_ghz_arr, sdd11_db))
        dc_sdd21_db = float(sdd21_db[0])

        # Configure and run PyBERT headlessly (capturing noisy stdout)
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
        pb.rn = float(tx["rj_ps"]) * 1e-3  # ns? Wait: PyBERT rn is voltage noise (V); tx_rj is UI
        # Keep PyBERT's native defaults for jitter injection unless explicitly specified
        ui_ps = 1000.0 / bit_rate_gbps
        pb.rn = 0.0
        if hasattr(pb, "tx_rj"):
            pb.tx_rj = float(tx["rj_ps"]) / ui_ps if tx["rj_ps"] > 0 else 0.0
        if hasattr(pb, "tx_dj"):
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
        # Disable DFE tap adaptation by default unless explicitly requested in future
        if hasattr(pb, "use_dfe"):
            pb.use_dfe = False

        pb.inter_sel = "single"
        pb.ch_file = str(ch_file)
        pb.renumber = renumber

        sink = io.StringIO()
        with contextlib.redirect_stdout(sink):
            pb_mod.my_run_simulation(pb, initial_run=True, update_plots=False)

        # Select observation waveform: ctle_out if CTLE enabled else rx_in
        wf = np.asarray(pb.ctle_out if rx["ctle_enable"] else pb.rx_in, dtype=float)
        t_vec = np.asarray(pb.t, dtype=float)
        clks = np.asarray(pb.clock_times, dtype=float)
        if len(wf) < nspui * 100 or not np.all(np.isfinite(wf)) or len(clks) < 50:
            raise RuntimeError("PyBERT produced invalid/empty waveform or clock recovery failed.")

        ui_s = 1.0 / (bit_rate_gbps * 1e9)
        dt = float(t_vec[1] - t_vec[0])

        # Steady-state CDR-aligned eye folding over [-0.5, +0.5] UI
        n_eye_use = min(int(link["eye_bits"]), max(len(clks) - 20, 50))
        clks_ss = clks[-n_eye_use - 5 : -5] if len(clks) > n_eye_use + 10 else clks[len(clks) // 3 : -2]

        grid_ui = np.linspace(-0.5, 0.5, nspui + 1)
        folded_rows = []
        for tc in clks_ss:
            t_q = tc + grid_ui * ui_s
            if t_q[0] < t_vec[0] or t_q[-1] > t_vec[-1]:
                continue
            y_row = np.interp(t_q, t_vec, wf)
            folded_rows.append(y_row)

        if len(folded_rows) < 30:
            raise RuntimeError(f"Insufficient valid steady-state eye UIs folded ({len(folded_rows)}).")

        eye_mat = np.vstack(folded_rows)  # shape (N_ui, nspui+1)
        # Sweep sampling phase across [-0.25, +0.25] UI to find optimal vertical eye opening
        best_eh_v = -1e9
        best_idx = nspui // 2
        best_v_th = 0.0
        best_mean_hi = 0.0
        best_mean_lo = 0.0
        for col in range(nspui // 4, 3 * nspui // 4 + 1):
            samples = eye_mat[:, col]
            v_mid = float(np.median(samples))
            hi = samples[samples >= v_mid]
            lo = samples[samples < v_mid]
            if len(hi) < 5 or len(lo) < 5:
                continue
            v_th_c = 0.5 * (float(np.mean(hi)) + float(np.mean(lo)))
            hi2 = samples[samples >= v_th_c]
            lo2 = samples[samples < v_th_c]
            if len(hi2) < 5 or len(lo2) < 5:
                continue
            eh = float(np.min(hi2) - np.max(lo2))
            if eh > best_eh_v:
                best_eh_v = eh
                best_idx = col
                best_v_th = v_th_c
                best_mean_hi = float(np.mean(hi2))
                best_mean_lo = float(np.mean(lo2))

        eye_height_worst_mv = max(0.0, best_eh_v * 1e3)
        eye_height_mean_mv = max(0.0, (best_mean_hi - best_mean_lo) * 1e3)
        opt_phase_ui = float(grid_ui[best_idx])

        # Empirical eye width at threshold v_th: largest contiguous phase span around best_idx
        # where all '1' traces stay above v_th and all '0' traces stay below v_th
        center_samples = eye_mat[:, best_idx]
        is_one = center_samples >= best_v_th
        open_cols = []
        for col in range(eye_mat.shape[1]):
            col_vals = eye_mat[:, col]
            ones_ok = bool(np.all(col_vals[is_one] > best_v_th)) if np.any(is_one) else False
            zeros_ok = bool(np.all(col_vals[~is_one] < best_v_th)) if np.any(~is_one) else False
            open_cols.append(ones_ok and zeros_ok)

        # Find contiguous True run containing best_idx
        if open_cols[best_idx]:
            left_i = best_idx
            while left_i > 0 and open_cols[left_i - 1]:
                left_i -= 1
            right_i = best_idx
            while right_i < len(open_cols) - 1 and open_cols[right_i + 1]:
                right_i += 1
            eye_width_emp_ui = float(grid_ui[right_i] - grid_ui[left_i])
        else:
            eye_width_emp_ui = 0.0

        # Extract dual-Dirac jitter metrics from PyBERT attributes
        stage = "ctle" if rx["ctle_enable"] else "chnl"
        isi_s = float(getattr(pb, f"isi_{stage}", 0.0) or 0.0)
        dcd_s = float(getattr(pb, f"dcd_{stage}", 0.0) or 0.0)
        pj_s = float(getattr(pb, f"pj_{stage}", 0.0) or 0.0)
        rj_s = float(getattr(pb, f"rj_{stage}", 0.0) or 0.0)
        # PyBERT stores jitter attributes in seconds (or 0 if deterministic only)
        dj_ps = max(0.0, (abs(isi_s) + abs(dcd_s) + abs(pj_s)) * 1e12)
        rj_ps = max(0.0, abs(rj_s) * 1e12)
        # Dual-Dirac eye width at BER=1e-12 (bounded above by empirical width)
        tj_1e12_ui = (dj_ps + Q_BER_1E12_PP * rj_ps) / ui_ps
        eye_width_ber_1e12_ui = max(0.0, min(eye_width_emp_ui, 1.0 - tj_1e12_ui)) if tj_1e12_ui > 0 else eye_width_emp_ui

        n_errs_dfe = int(getattr(pb, "n_errs_dfe", 0) or 0)
        # Also verify raw slicer errors if eye is completely collapsed
        bit_errors = n_errs_dfe
        if eye_height_worst_mv <= 0.0 and bit_errors == 0:
            # Closed eye at optimal center implies symbol errors under threshold slicing
            bit_errors = int(np.sum((center_samples >= best_v_th) != is_one))

        result: dict[str, Any] = {
            "warnings": warnings,
            "nyquist_freq_ghz": round(f_nyq_ghz, 4),
            "nyquist_sdd21_db": round(nyq_sdd21_db, 3),
            "nyquist_sdd11_db": round(nyq_sdd11_db, 3),
            "dc_sdd21_db": round(dc_sdd21_db, 3),
            "eye_height_worst_mv": round(eye_height_worst_mv, 2),
            "eye_height_mean_mv": round(eye_height_mean_mv, 2),
            "eye_width_empirical_ui": round(eye_width_emp_ui, 4),
            "eye_width_ber_1e12_ui": round(eye_width_ber_1e12_ui, 4),
            "optimal_sample_phase_ui": round(opt_phase_ui, 4),
            "jitter_ps": {
                "isi_ps": round(abs(isi_s) * 1e12, 3),
                "dcd_ps": round(abs(dcd_s) * 1e12, 3),
                "pj_ps": round(abs(pj_s) * 1e12, 3),
                "rj_rms_ps": round(rj_ps, 3),
                "dj_total_ps": round(dj_ps, 3),
            },
            "bit_errors": bit_errors,
            "folded_uis": int(eye_mat.shape[0]),
            "pybert_f_max_ghz": round(f_max_ghz, 3),
        }

        if want_plot_data:
            # Keep plot payload compact (max 250 traces, 200 freq points)
            step_row = max(1, eye_mat.shape[0] // 250)
            step_f = max(1, len(f_ghz_arr) // 200)
            result["_plot_data"] = {
                "grid_ui": [round(float(x), 5) for x in grid_ui],
                "traces_mv": [[round(float(v * 1e3), 2) for v in row] for row in eye_mat[::step_row]],
                "v_th_mv": round(best_v_th * 1e3, 2),
                "opt_phase_ui": round(opt_phase_ui, 4),
                "f_ghz": [round(float(x), 4) for x in f_ghz_arr[::step_f]],
                "sdd21_db": [round(float(x), 3) for x in sdd21_db[::step_f]],
                "sdd11_db": [round(float(x), 3) for x in sdd11_db[::step_f]],
            }

        return result


def _render_eye_plot(plot_data: dict[str, Any], cfg: dict[str, Any], sim_res: dict[str, Any], plot_path: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 4.8), dpi=150)

    # Panel 1: Eye Diagram + Mask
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
        f"{cfg['link']['name']} Eye @ {cfg['link']['bit_rate_gbps']:.3g} Gbps\n"
        f"EH={sim_res['eye_height_worst_mv']:.1f} mV, EW={sim_res['eye_width_empirical_ui']:.3f} UI"
    )
    ax1.set_xlabel("Time (UI)")
    ax1.set_ylabel("Differential Voltage (mV)")
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="upper right", fontsize=8)

    # Panel 2: Differential S-Parameters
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
) -> tuple[int, dict[str, Any]]:
    cfg, err, warnings = validate_and_normalize_spec(spec, touchstone_override, stackup_override)
    if err or cfg is None:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": err,
            "warnings": warnings,
        }

    # Check required tools before running
    missing_tools: list[str] = []
    lf_exe: str | None = None
    if cfg["mode"] == "lineforge":
        lf_exe = find_lineforge(lineforge_bin)
        if not lf_exe:
            missing_tools.append("lineforge")

    pb_py, is_current = discover_pybert_python(pybert_python)
    if not pb_py:
        missing_tools.append("python(pybert+scikit-rf)")

    if missing_tools:
        return EXIT_TOOL_MISSING, {
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "missing_tools": missing_tools,
            "error": f"Required EM/SI tools missing: {', '.join(missing_tools)}. Set --pybert-python or PYBERT_PYTHON if installed in a separate venv.",
        }

    # Step 1: lineforge 2D EM cross-section solve (if mode == 'lineforge')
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

    # Step 2: Run PyBERT + scikit-rf kernel (in-process or via dedicated PyBERT venv worker)
    payload = {
        "config": cfg,
        "lineforge_result": lf_res,
        "want_plot_data": plot_path is not None,
        "warnings": warnings,
    }
    try:
        if is_current:
            sim_res = _execute_pybert_kernel(payload)
        else:
            assert pb_py is not None
            with tempfile.TemporaryDirectory(prefix="em_eye_ipc_") as td:
                req_f = Path(td) / "req.json"
                resp_f = Path(td) / "resp.json"
                req_f.write_text(json.dumps(payload), encoding="utf-8")
                env = os.environ.copy()
                env["QT_QPA_PLATFORM"] = "offscreen"
                p = subprocess.run(
                    [pb_py, str(Path(__file__).resolve()), "--_pybert-worker", str(req_f), str(resp_f)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                )
                if p.returncode != 0 or not resp_f.exists():
                    return EXIT_INCOMPLETE, {
                        "status": "VALIDATION_INCOMPLETE",
                        "exit_code": EXIT_INCOMPLETE,
                        "error": f"PyBERT worker failed (rc={p.returncode}): {(p.stderr or p.stdout)[-400:]}",
                    }
                sim_res = json.loads(resp_f.read_text(encoding="utf-8"))
                if "worker_error" in sim_res:
                    return EXIT_INCOMPLETE, {
                        "status": "VALIDATION_INCOMPLETE",
                        "exit_code": EXIT_INCOMPLETE,
                        "error": f"PyBERT simulation error: {sim_res['worker_error']}",
                    }
    except subprocess.TimeoutExpired:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": f"PyBERT simulation timed out after {timeout_s}s.",
        }
    except Exception as exc:
        return EXIT_INCOMPLETE, {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": f"PyBERT simulation error: {exc}",
        }

    plot_data = sim_res.pop("_plot_data", None)
    all_warnings = sim_res.pop("warnings", warnings)

    # Step 3: Evaluate mask & compliance findings
    mask = cfg["mask"]
    findings: list[dict[str, Any]] = []

    eh_mv = float(sim_res["eye_height_worst_mv"])
    if eh_mv < mask["min_eye_height_mv"]:
        findings.append({
            "severity": "error",
            "rule": "EYE_HEIGHT_MASK_VIOLATION",
            "measured_mv": eh_mv,
            "limit_min_mv": mask["min_eye_height_mv"],
            "message": f"Worst-case eye height {eh_mv:.2f} mV < minimum {mask['min_eye_height_mv']:.2f} mV.",
        })

    ew_ui = float(sim_res["eye_width_empirical_ui"])
    if ew_ui < mask["min_eye_width_ui"]:
        findings.append({
            "severity": "error",
            "rule": "EYE_WIDTH_MASK_VIOLATION",
            "measured_ui": ew_ui,
            "limit_min_ui": mask["min_eye_width_ui"],
            "message": f"Empirical eye width {ew_ui:.4f} UI < minimum {mask['min_eye_width_ui']:.4f} UI.",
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

    nyq_il_mag = -float(sim_res["nyquist_sdd21_db"])
    if mask.get("max_nyquist_il_db") is not None and nyq_il_mag > mask["max_nyquist_il_db"]:
        findings.append({
            "severity": "error",
            "rule": "NYQUIST_IL_VIOLATION",
            "measured_il_db": round(nyq_il_mag, 3),
            "limit_max_il_db": mask["max_nyquist_il_db"],
            "message": f"Nyquist insertion loss {nyq_il_mag:.2f} dB exceeds limit {mask['max_nyquist_il_db']:.2f} dB.",
        })

    z_diff_solved: float | None = None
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
        "status": "PASS" if passed else "DESIGN_VIOLATION",
        "exit_code": rc,
        "link": cfg["link"],
        "channel_mode": cfg["mode"],
        "pybert_python": pb_py,
        "eye_metrics": {
            "eye_height_worst_mv": sim_res["eye_height_worst_mv"],
            "eye_height_mean_mv": sim_res["eye_height_mean_mv"],
            "eye_width_empirical_ui": sim_res["eye_width_empirical_ui"],
            "eye_width_ber_1e12_ui": sim_res["eye_width_ber_1e12_ui"],
            "optimal_sample_phase_ui": sim_res["optimal_sample_phase_ui"],
            "bit_errors": sim_res["bit_errors"],
            "folded_uis": sim_res["folded_uis"],
            "jitter_ps": sim_res["jitter_ps"],
        },
        "channel_sparam": {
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


def run_self_test(pybert_python: str | None = None, lineforge_bin: str | None = None) -> int:
    """Self-test live lineforge + PyBERT execution across PASS (0), VIOLATION (3), and INVALID (4)."""
    # Case 1: Clean 480 Mbps 90-ohm differential microstrip (60 mm, light ESD load) -> PASS (0)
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

    # Case 2: Severely loaded / lossy 5 Gbps channel without CTLE -> DESIGN_VIOLATION (3)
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

    # Case 3: Invalid NaN spec -> VALIDATION_INCOMPLETE (4)
    bad_nan_spec = {
        "link": {"bit_rate_gbps": float("nan")},
        "mask": {"min_eye_height_mv": 200.0, "min_eye_width_ui": 0.5},
    }

    rc1, r1 = run_em_eye(clean_spec, pybert_python=pybert_python, lineforge_bin=lineforge_bin, timeout_s=120)
    if rc1 == EXIT_TOOL_MISSING:
        print(json.dumps({"self_test": "TOOL_MISSING", "detail": r1}, indent=2))
        return EXIT_TOOL_MISSING
    rc2, r2 = run_em_eye(bad_spec, pybert_python=pybert_python, lineforge_bin=lineforge_bin, timeout_s=120)
    rc3, r3 = run_em_eye(bad_nan_spec, pybert_python=pybert_python, lineforge_bin=lineforge_bin, timeout_s=60)

    ok = (rc1 == EXIT_PASS) and (rc2 == EXIT_DESIGN_VIOLATION) and (rc3 == EXIT_INCOMPLETE)
    out = {
        "self_test": "PASS" if ok else "FAIL",
        "cases": {
            "clean_480mbps_channel": {
                "expected_rc": EXIT_PASS,
                "actual_rc": rc1,
                "z_diff_ohm": (r1.get("lineforge_em") or {}).get("z_diff_ohm"),
                "eye_height_worst_mv": (r1.get("eye_metrics") or {}).get("eye_height_worst_mv"),
                "eye_width_empirical_ui": (r1.get("eye_metrics") or {}).get("eye_width_empirical_ui"),
                "nyquist_sdd21_db": (r1.get("channel_sparam") or {}).get("nyquist_sdd21_db"),
                "error": r1.get("error"),
            },
            "degraded_5gbps_channel": {
                "expected_rc": EXIT_DESIGN_VIOLATION,
                "actual_rc": rc2,
                "findings_count": len(r2.get("findings") or []),
                "eye_height_worst_mv": (r2.get("eye_metrics") or {}).get("eye_height_worst_mv"),
                "error": r2.get("error"),
            },
            "nan_rejected": {
                "expected_rc": EXIT_INCOMPLETE,
                "actual_rc": rc3,
            },
        },
    }
    print(json.dumps(out, indent=2))
    return EXIT_PASS if ok else EXIT_INCOMPLETE


def main() -> int:
    parser = argparse.ArgumentParser(description="High-speed EM + PyBERT Eye Diagram verification gate.")
    parser.add_argument("--spec", type=Path, help="Path to eye/channel specification JSON.")
    parser.add_argument("--touchstone", type=Path, help="Optional Touchstone (.s4p/.s2p) override.")
    parser.add_argument("--stackup", type=Path, help="Optional lineforge stackup/geometry JSON override.")
    parser.add_argument("--plot", type=Path, help="Optional output PNG path for Eye Diagram & S-parameters.")
    parser.add_argument("--pybert-python", type=str, default=None, help="Python executable with pybert & scikit-rf.")
    parser.add_argument("--lineforge", type=str, default=None, help="Path to lineforge binary.")
    parser.add_argument("--timeout", type=int, default=180, help="Solver timeout in seconds (default 180).")
    parser.add_argument("--self-test", action="store_true", help="Run built-in live lineforge + PyBERT self-test.")
    parser.add_argument("--_pybert-worker", nargs=2, metavar=("REQ_JSON", "RESP_JSON"), help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args._pybert_worker:
        req_p, resp_p = Path(args._pybert_worker[0]), Path(args._pybert_worker[1])
        try:
            payload = json.loads(req_p.read_text(encoding="utf-8"))
            res = _execute_pybert_kernel(payload)
            resp_p.write_text(json.dumps(res), encoding="utf-8")
            return 0
        except Exception as exc:
            resp_p.write_text(json.dumps({"worker_error": str(exc)}), encoding="utf-8")
            return 0

    if args.self_test:
        return run_self_test(pybert_python=args.pybert_python, lineforge_bin=args.lineforge)

    if not args.spec:
        print(json.dumps({
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": "Missing --spec <eye_spec.json> (or use --self-test).",
        }, indent=2))
        return EXIT_INCOMPLETE

    try:
        spec = json.loads(args.spec.read_text(encoding="utf-8"))
    except Exception as exc:
        print(json.dumps({
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": f"Failed to read spec JSON: {exc}",
        }, indent=2))
        return EXIT_INCOMPLETE

    stackup_override = None
    if args.stackup:
        try:
            stackup_override = json.loads(args.stackup.read_text(encoding="utf-8"))
        except Exception as exc:
            print(json.dumps({
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": f"Failed to read stackup JSON: {exc}",
            }, indent=2))
            return EXIT_INCOMPLETE

    rc, report = run_em_eye(
        spec=spec,
        touchstone_override=args.touchstone,
        stackup_override=stackup_override,
        plot_path=args.plot,
        pybert_python=args.pybert_python,
        lineforge_bin=args.lineforge,
        timeout_s=args.timeout,
    )
    print(json.dumps(report, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())

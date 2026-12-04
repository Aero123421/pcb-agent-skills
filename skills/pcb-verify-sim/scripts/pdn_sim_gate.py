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
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def _load_v7_defaults() -> dict[str, Any]:
    """Pinned 3-tier lookup for core/pcbkit/defaults.v7.json."""
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    xdg_home = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
    candidates = [
        Path(__file__).resolve().parents[3] / "core",
        xdg_home / "pcb-agent-skills" / "core",
        Path(os.environ["PCBX_CORE_DIR"]).expanduser() if os.environ.get("PCBX_CORE_DIR") else None,
    ]
    for core_dir in candidates:
        if core_dir is None:
            continue
        p = core_dir / "pcbkit" / "defaults.v7.json"
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
    return {"pdn": {"f_start_hz": 100.0, "f_stop_hz": 100000000.0, "points_per_decade": 50}}


def _load_pcbkit_sexpr():
    """3-tier import for pcbkit.sexpr."""
    try:
        from pcbkit import sexpr  # type: ignore
        return sexpr
    except ImportError:
        xdg = os.environ.get("XDG_DATA_HOME", "").strip()
        xdg_home = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
        candidates = [
            Path(os.environ["PCBX_CORE_DIR"]).expanduser() if os.environ.get("PCBX_CORE_DIR") else None,
            Path(__file__).resolve().parents[3] / "core",
            xdg_home / "pcb-agent-skills" / "core",
        ]
        for core_dir in candidates:
            if core_dir and (core_dir / "pcbkit" / "sexpr.py").is_file():
                s_core = str(core_dir.resolve())
                if s_core not in sys.path:
                    sys.path.insert(0, s_core)
                try:
                    from pcbkit import sexpr  # type: ignore
                    return sexpr
                except ImportError:
                    pass
    return None


EXAMPLE_SPEC = r"""{
  "_example_template": true,
  "rail_name": "VDD",
  "v_nom_v": 3.3,
  "f_min_hz": 100,
  "f_max_hz": 100000000,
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
    "rail_net",
    "return_net",
    "gnd_net",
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
    "shared_via_groups",
    "load_step",
}

ALLOWED_SOURCE_KEYS = {"r_ohm", "r_mohm", "l_nh", "description", "notes", "evidence"}
ALLOWED_PLANE_KEYS = {"c_pf", "c_nf", "esr_ohm", "l_nh", "description"}
ALLOWED_CAP_KEYS = {
    "label",
    "ref",
    "refs",
    "qty",
    "c_uf",
    "dc_bias_factor",
    "esr_ohm",
    "esl_nh",
    "l_mount_nh",
    "shared_via_group",
    "shared_via_l_nh",
    "via_l_nh",
    "notes",
}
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
    raw_rail_stripped = raw_rail.strip()
    if not raw_rail_stripped or any(ord(ch) < 32 for ch in raw_rail_stripped):
        return None, f"Invalid rail_name {raw_rail!r}; must be a non-empty printable string."
    # Auto-sanitize KiCad net names like '/3V3', '+3V3', '+5V_SYS' for internal/SPICE labels while preserving raw rail_net
    rail_sanitized = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_rail_stripped).strip("_")[:48]
    if not rail_sanitized or not re.search(r"[A-Za-z0-9]", rail_sanitized):
        return None, f"Invalid rail_name {raw_rail!r}; must contain at least one alphanumeric character."
    rail = rail_sanitized

    v_nom = _pos(spec.get("v_nom_v"))
    if v_nom is None:
        return None, "v_nom_v must be a finite positive number."

    v7_pdn = (_load_v7_defaults().get("pdn") or {})
    default_f_min = float(v7_pdn.get("f_start_hz", 100.0))
    default_f_max = float(v7_pdn.get("f_stop_hz", 100e6))
    f_min = _pos(spec.get("f_min_hz", default_f_min))
    f_max = _pos(spec.get("f_max_hz", default_f_max))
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
    vrm_evidence = src.get("evidence")
    has_vrm_evidence = bool(
        (isinstance(vrm_evidence, str) and vrm_evidence.strip())
        or (isinstance(vrm_evidence, dict) and len(vrm_evidence) > 0)
    )
    vrm_idealized = (not has_vrm_evidence) and (r_src < 1e-3 - 1e-12 or l_src_nh < 5.0 - 1e-12)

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
        raw_ref = c.get("ref")
        raw_refs = c.get("refs")
        cap_refs: list[str] = []
        if isinstance(raw_ref, str) and raw_ref.strip():
            cap_refs.append(raw_ref.strip())
        if isinstance(raw_refs, list):
            for r_item in raw_refs:
                if isinstance(r_item, str) and r_item.strip():
                    cap_refs.append(r_item.strip())
        elif raw_refs is not None:
            return None, f"capacitors[{i}].refs must be a list of RefDes strings."
        sh_grp_raw = c.get("shared_via_group")
        sh_grp = str(sh_grp_raw).strip() if sh_grp_raw is not None and str(sh_grp_raw).strip() else None
        sh_l_raw = c.get("shared_via_l_nh", c.get("via_l_nh"))
        sh_l_nh = _nonneg(sh_l_raw) if sh_l_raw is not None else None
        if sh_l_raw is not None and sh_l_nh is None:
            return None, f"capacitors[{i}].shared_via_l_nh/via_l_nh must be finite non-negative."
        caps.append(
            {
                "label": re.sub(r"[^A-Za-z0-9_]", "_", str(c.get("label", c.get("ref", f"C{i+1}"))))[:24],
                "refs": cap_refs,
                "qty": qty,
                "c_uf": c_uf,
                "dc_bias_factor": dcb,
                "c_eff_uf": c_eff_uf,
                "esr_ohm": max(esr, 1e-6),
                "esl_pkg_nh": max(esl, 1e-3),
                "l_mount_nh": l_mnt,
                "esl_nh": max(esl + l_mnt, 1e-3),
                "shared_via_group": sh_grp,
                "shared_via_l_nh": sh_l_nh,
            }
        )

    raw_sh_groups = spec.get("shared_via_groups")
    shared_via_groups_cfg: dict[str, dict[str, Any]] = {}
    if raw_sh_groups is not None:
        if isinstance(raw_sh_groups, dict):
            for gk, gv in raw_sh_groups.items():
                if isinstance(gv, dict):
                    lv = _nonneg(gv.get("l_nh", gv.get("shared_via_l_nh", 0.6)))
                    if lv is None:
                        return None, f"shared_via_groups[{gk}].l_nh must be finite non-negative."
                    shared_via_groups_cfg[str(gk).strip()] = {
                        "l_nh": lv,
                        "refs": [str(r).strip() for r in (gv.get("refs") or []) if str(r).strip()],
                        "side": str(gv.get("side") or "").strip().lower() or None,
                        "net": str(gv.get("net") or "").strip() or None,
                    }
                else:
                    lv = _nonneg(gv)
                    if lv is None:
                        return None, f"shared_via_groups[{gk}] must be a finite non-negative number or object."
                    shared_via_groups_cfg[str(gk).strip()] = {"l_nh": lv, "refs": []}
        elif isinstance(raw_sh_groups, list):
            for gidx, gv in enumerate(raw_sh_groups):
                if not isinstance(gv, dict):
                    return None, f"shared_via_groups[{gidx}] must be an object."
                gname = str(gv.get("group") or gv.get("id") or f"G{gidx+1}").strip()
                lv = _nonneg(gv.get("l_nh", gv.get("shared_via_l_nh", 0.6)))
                if lv is None:
                    return None, f"shared_via_groups[{gidx}].l_nh must be finite non-negative."
                shared_via_groups_cfg[gname] = {
                    "l_nh": lv,
                    "refs": [str(r).strip() for r in (gv.get("refs") or []) if str(r).strip()],
                    "side": str(gv.get("side") or "").strip().lower() or None,
                    "net": str(gv.get("net") or "").strip() or None,
                }
        else:
            return None, "shared_via_groups must be a dict or list when specified."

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
        "rail_net": str(spec.get("rail_net") or raw_rail_stripped).strip(),
        "return_net": str(spec.get("return_net") or spec.get("gnd_net") or "").strip() or None,
        "v_nom_v": v_nom,
        "f_min_hz": f_min,
        "f_max_hz": f_max,
        "points_per_decade": pts_dec,
        "z_target_bands": bands,
        "source": {
            "r_ohm": r_src,
            "r_mohm": round(r_src * 1e3, 3),
            "l_nh": l_src_nh,
            "has_evidence": has_vrm_evidence,
            "idealized": vrm_idealized,
        },
        "vrm_defaults_used": vrm_defaults_used,
        "plane": plane_cfg,
        "capacitors": caps,
        "shared_via_groups_cfg": shared_via_groups_cfg,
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


def _norm_net(name: str) -> str:
    return name.strip().lstrip("/").upper()


_LOCAL_GND_NETS: frozenset[str] = frozenset({
    "0",
    "GND",
    "VSS",
    "AGND",
    "DGND",
    "PGND",
    "GNDA",
    "GNDD",
    "VSSA",
    "VSSD",
    "AVSS",
    "DVSS",
    "0V",
})


def _is_gnd_net(name: str, explicit_return: str | None = None) -> bool:
    n = _norm_net(name)
    if not n:
        return False
    if explicit_return:
        return n == _norm_net(explicit_return)
    # Never accept isolated grounds (GND_ISO, ISO_GND, SEC_GND, COM_TX, etc.) as default return!
    return n in _LOCAL_GND_NETS


_CAP_SI_UF: dict[str, float] = {
    "f": 1e-9,
    "p": 1e-6,
    "n": 1e-3,
    "u": 1.0,
    "µ": 1.0,
    "μ": 1.0,
    "m": 1e3,
}


def _parse_kicad_cap_uf(raw: str) -> float | None:
    """Parse KiCad capacitor Value strings (e.g. '100nF', '10uF', '4u7', '22pF', '0.1uF/50V') into uF."""
    s = str(raw or "").strip()
    if not s:
        return None
    tok = s.split()[0].split("/")[0].strip()
    if not tok or tok.upper() in ("DNP", "DNI", "NC", "NM", "C", "C_SMALL", "CP", "CAP"):
        return None
    s_clean = re.sub(r"F$", "", tok, flags=re.IGNORECASE)
    # Radix notation like 4u7, 100n, 2p2
    m_rad = re.fullmatch(r"(\d+)([pPnNuUµμmMfF])(\d+)", s_clean)
    if m_rad:
        num = float(f"{m_rad.group(1)}.{m_rad.group(3)}")
        mult = _CAP_SI_UF.get(m_rad.group(2).lower())
        return (num * mult) if (mult is not None and num > 0.0) else None
    m_std = re.fullmatch(r"((?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)([fpnuµμm])", s_clean, re.IGNORECASE)
    if m_std:
        num = float(m_std.group(1))
        mult = _CAP_SI_UF.get(m_std.group(2).lower())
        return (num * mult) if (mult is not None and math.isfinite(num) and num > 0.0) else None
    # Bare Farads only if trailing 'F' was explicitly present (e.g. '1e-7F')
    if tok.lower().endswith("f"):
        try:
            v = float(s_clean)
            return (v * 1e6) if (math.isfinite(v) and v > 0.0) else None
        except ValueError:
            return None
    return None


def _parse_pcb_caps_and_vias(pcb_path: Path) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], float, str | None]:
    """Parse footprint pad nets, footprint positions, and via coordinates from a .kicad_pcb."""
    if not pcb_path.is_file():
        return {}, [], 1.6, f"--pcb file not found: {pcb_path}"
    try:
        txt = pcb_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return {}, [], 1.6, f"Failed to read --pcb '{pcb_path}': {exc}"
    if "(kicad_pcb" not in txt:
        return {}, [], 1.6, f"Invalid .kicad_pcb file (missing '(kicad_pcb'): {pcb_path}"

    sexpr_mod = _load_pcbkit_sexpr()
    if sexpr_mod is not None:
        try:
            trees = sexpr_mod.parse_sexpr_all(txt, strict=False)
            root = trees[0] if trees and isinstance(trees[0], list) else []
        except Exception as exc:
            return {}, [], 1.6, f"Failed to parse .kicad_pcb S-expressions: {exc}"
    else:
        return {}, [], 1.6, "pcbkit.sexpr unavailable to parse .kicad_pcb"

    id_to_net: dict[int, str] = {}
    board_thickness_mm = 1.6
    for child in root[1:]:
        if not isinstance(child, list) or not child:
            continue
        tag = str(child[0])
        if tag == "net" and len(child) >= 3:
            try:
                id_to_net[int(str(child[1]))] = str(child[2])
            except ValueError:
                pass
        elif tag == "general":
            for gc in child[1:]:
                if isinstance(gc, list) and len(gc) >= 2 and str(gc[0]) == "thickness":
                    try:
                        board_thickness_mm = float(str(gc[1]))
                    except ValueError:
                        pass

    def _net_from_node(node: list[Any]) -> str:
        for ch in node[1:]:
            if isinstance(ch, list) and ch and str(ch[0]) == "net":
                if len(ch) >= 3:
                    return str(ch[2])
                if len(ch) == 2:
                    raw = str(ch[1])
                    if raw.isdigit() and int(raw) in id_to_net:
                        return id_to_net[int(raw)]
                    return raw
        return ""

    vias: list[dict[str, Any]] = []
    footprints: dict[str, dict[str, Any]] = {}

    for child in root[1:]:
        if not isinstance(child, list) or not child:
            continue
        tag = str(child[0])
        if tag == "via":
            vx = vy = None
            drill = 0.3
            for vc in child[1:]:
                if not isinstance(vc, list) or not vc:
                    continue
                vt = str(vc[0])
                if vt == "at" and len(vc) >= 3:
                    try:
                        vx, vy = float(str(vc[1])), float(str(vc[2]))
                    except ValueError:
                        pass
                elif vt == "drill" and len(vc) >= 2:
                    try:
                        drill = float(str(vc[1]))
                    except ValueError:
                        pass
            if vx is not None and vy is not None:
                vias.append({"x": vx, "y": vy, "drill_mm": drill, "net": _net_from_node(child)})
        elif tag in ("footprint", "module"):
            fx = fy = frot = 0.0
            ref = ""
            value = ""
            is_dnp = False
            pads: list[dict[str, Any]] = []
            for fc in child[1:]:
                if not isinstance(fc, list) or not fc:
                    continue
                ft = str(fc[0])
                if ft == "at" and len(fc) >= 3:
                    try:
                        fx, fy = float(str(fc[1])), float(str(fc[2]))
                        if len(fc) >= 4:
                            frot = float(str(fc[3]))
                    except ValueError:
                        pass
                elif ft == "attr":
                    attr_toks = {str(a).strip().lower() for a in fc[1:]}
                    if attr_toks & {"dnp", "exclude_from_bom", "board_only", "virtual"}:
                        is_dnp = True
                elif ft in ("dnp", "exclude_from_bom") and len(fc) >= 2:
                    if str(fc[1]).strip().lower() in ("yes", "true", "1"):
                        is_dnp = True
                elif ft == "property" and len(fc) >= 3:
                    k = str(fc[1])
                    k_low = k.strip().lower()
                    if k == "Reference":
                        ref = str(fc[2]).strip()
                    elif k == "Value":
                        value = str(fc[2]).strip()
                    elif k_low in ("dnp", "dni", "exclude_from_bom", "do not populate"):
                        pv = str(fc[2]).strip().lower()
                        if pv in ("", "yes", "true", "1", "dnp", "dni"):
                            is_dnp = True
                elif ft == "fp_text" and len(fc) >= 3:
                    k = str(fc[1])
                    if k == "reference" and not ref:
                        ref = str(fc[2]).strip()
                    elif k == "value" and not value:
                        value = str(fc[2]).strip()
                elif ft == "pad":
                    px = py = 0.0
                    for pc in fc[1:]:
                        if isinstance(pc, list) and len(pc) >= 3 and str(pc[0]) == "at":
                            try:
                                px, py = float(str(pc[1])), float(str(pc[2]))
                            except ValueError:
                                pass
                    rad = math.radians(-frot)
                    gx = fx + px * math.cos(rad) - py * math.sin(rad)
                    gy = fy + px * math.sin(rad) + py * math.cos(rad)
                    pads.append({"x": gx, "y": gy, "net": _net_from_node(fc)})
            if value.strip().upper() in ("DNP", "DNI", "NC", "NM", "NF"):
                is_dnp = True
            if ref:
                footprints[ref] = {
                    "ref": ref,
                    "value": value,
                    "c_uf_parsed": _parse_kicad_cap_uf(value),
                    "dnp": is_dnp,
                    "x": fx,
                    "y": fy,
                    "pads": pads,
                    "nets": sorted({p["net"] for p in pads if p["net"]}),
                }

    return footprints, vias, board_thickness_mm, None


def _verify_pcb_caps_and_shared_vias(
    cfg: dict[str, Any],
    pcb_path: Path,
) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    """Verify declared decoupling capacitors exist on target rail & detect shared vias from .kicad_pcb."""
    footprints, vias, board_t_mm, err = _parse_pcb_caps_and_vias(pcb_path)
    if err:
        return [], {}, err

    rail_norm = _norm_net(cfg["rail_net"])
    explicit_ret = cfg.get("return_net")

    # All populated (non-DNP) PCB capacitors connected between target rail and valid return/GND
    pcb_caps_on_rail: list[str] = []
    for ref, fp in sorted(footprints.items()):
        if fp.get("dnp"):
            continue
        if not re.match(r"^C\d+", ref, re.IGNORECASE):
            continue
        net_norms = {_norm_net(n) for n in fp["nets"]}
        has_rail = rail_norm in net_norms
        has_ret = any(_is_gnd_net(n, explicit_ret) for n in fp["nets"])
        if has_rail and has_ret:
            pcb_caps_on_rail.append(ref)

    violations: list[dict[str, Any]] = []
    checked_refs: list[str] = []
    verified_explicit_refs: set[str] = set()
    missing_or_wrong: list[dict[str, Any]] = []
    value_mismatches: list[dict[str, Any]] = []
    refless_qty_total = 0

    refless_entries: list[tuple[int, dict[str, Any]]] = []

    for cidx, c in enumerate(cfg["capacitors"]):
        refs_for_entry = list(c.get("refs") or [])
        if not refs_for_entry and re.match(r"^C\d+$", c["label"], re.IGNORECASE):
            refs_for_entry = [c["label"]]
        if refs_for_entry:
            # Enforce exact qty == len(refs) whenever refs are specified
            if int(c["qty"]) != len(refs_for_entry):
                missing_or_wrong.append({
                    "ref": ",".join(refs_for_entry),
                    "reason": "qty_mismatch_refs",
                    "declared_qty": int(c["qty"]),
                    "refs_count": len(refs_for_entry),
                    "detail": f"Capacitor entry '{c['label']}' declares qty={c['qty']} but specifies {len(refs_for_entry)} ref(s) {refs_for_entry}.",
                })
            for ref in refs_for_entry:
                checked_refs.append(ref)
                fp = footprints.get(ref)
                if fp is None:
                    missing_or_wrong.append({"ref": ref, "reason": "missing_on_pcb", "actual_nets": []})
                    continue
                if fp.get("dnp"):
                    missing_or_wrong.append({
                        "ref": ref,
                        "reason": "footprint_dnp",
                        "actual_nets": fp["nets"],
                        "detail": f"Capacitor '{ref}' is marked DNP / exclude_from_bom on PCB.",
                    })
                    continue
                if ref in verified_explicit_refs:
                    missing_or_wrong.append({
                        "ref": ref,
                        "reason": "duplicate_ref_counted_twice",
                        "actual_nets": fp["nets"],
                    })
                    continue
                net_norms = {_norm_net(n) for n in fp["nets"]}
                has_rail = rail_norm in net_norms
                has_ret = any(_is_gnd_net(n, explicit_ret) for n in fp["nets"])
                if not (has_rail and has_ret):
                    missing_or_wrong.append(
                        {
                            "ref": ref,
                            "reason": "not_connected_between_rail_and_return",
                            "expected_rail": cfg["rail_net"],
                            "expected_return": explicit_ret or "local_GND",
                            "actual_nets": fp["nets"],
                        }
                    )
                    continue
                verified_explicit_refs.add(ref)
                # Verify footprint Value against declared c_uf (>25% mismatch -> PDN_CAP_VALUE_MISMATCH)
                pcb_c_uf = fp.get("c_uf_parsed")
                if pcb_c_uf is not None and pcb_c_uf > 0.0:
                    rel_err = abs(float(c["c_uf"]) - float(pcb_c_uf)) / float(pcb_c_uf)
                    if rel_err > 0.25 + 1e-9:
                        value_mismatches.append({
                            "ref": ref,
                            "spec_c_uf": float(c["c_uf"]),
                            "pcb_c_uf": round(float(pcb_c_uf), 6),
                            "pcb_value_str": fp.get("value"),
                            "rel_error_pct": round(rel_err * 100.0, 2),
                        })
        else:
            refless_qty_total += int(c["qty"])
            refless_entries.append((cidx, c))

    # Match EVERY anonymous/refless capacitor unit 1-to-1 against distinct remaining populated PCB capacitors
    # on {rail, return} whose parsed capacitance matches within +/-25% (exact maximum bipartite matching).
    remaining_pool = [ref for ref in pcb_caps_on_rail if ref not in verified_explicit_refs]
    remaining_pcb_caps = len(remaining_pool)
    if refless_qty_total > remaining_pcb_caps:
        missing_or_wrong.append({
            "ref": "<refless_entries>",
            "reason": "refless_qty_exceeds_pcb_caps",
            "declared_refless_qty": refless_qty_total,
            "remaining_pcb_caps_on_rail": remaining_pcb_caps,
            "pcb_caps_on_rail": pcb_caps_on_rail,
        })

    if refless_entries:
        left_units: list[tuple[int, dict[str, Any], int]] = []
        for cidx, c in refless_entries:
            for u_k in range(int(c["qty"])):
                left_units.append((cidx, c, u_k))
        adj: list[list[int]] = []
        for _, c, _ in left_units:
            spec_c = float(c["c_uf"])
            compat: list[int] = []
            for r_i, ref in enumerate(remaining_pool):
                pcb_c_uf = footprints[ref].get("c_uf_parsed")
                if pcb_c_uf is not None and pcb_c_uf > 0.0:
                    rel_err = abs(spec_c - float(pcb_c_uf)) / float(pcb_c_uf)
                    if rel_err <= 0.25 + 1e-9:
                        compat.append(r_i)
            adj.append(compat)

        match_r: list[int] = [-1] * len(remaining_pool)
        match_l: list[int] = [-1] * len(left_units)

        def _augment(u: int, visited: list[bool]) -> bool:
            for r_i in adj[u]:
                if visited[r_i]:
                    continue
                visited[r_i] = True
                if match_r[r_i] == -1 or _augment(match_r[r_i], visited):
                    match_r[r_i] = u
                    match_l[u] = r_i
                    return True
            return False

        for u_idx in range(len(left_units)):
            _augment(u_idx, [False] * len(remaining_pool))

        matched_refs_by_entry: dict[int, list[str]] = {}
        unmatched_by_entry: dict[int, int] = {}
        for u_idx, (cidx, c, _) in enumerate(left_units):
            r_i = match_l[u_idx]
            if r_i != -1:
                m_ref = remaining_pool[r_i]
                matched_refs_by_entry.setdefault(cidx, []).append(m_ref)
                checked_refs.append(m_ref)
            else:
                unmatched_by_entry[cidx] = unmatched_by_entry.get(cidx, 0) + 1

        # Bind matched physical PCB refs back onto anonymous entries so shared-via detection inspects them too
        for cidx, m_refs in matched_refs_by_entry.items():
            if not cfg["capacitors"][cidx].get("refs"):
                cfg["capacitors"][cidx]["refs"] = list(m_refs)

        if unmatched_by_entry:
            unused_pool = [remaining_pool[i] for i, u in enumerate(match_r) if u == -1]
            avail_desc = [
                {
                    "ref": r,
                    "pcb_value_str": footprints[r].get("value"),
                    "pcb_c_uf": round(float(footprints[r]["c_uf_parsed"]), 6) if footprints[r].get("c_uf_parsed") is not None else None,
                }
                for r in unused_pool
            ]
            for cidx, u_cnt in sorted(unmatched_by_entry.items()):
                c_ent = cfg["capacitors"][cidx]
                if unused_pool:
                    value_mismatches.append({
                        "ref": f"<anonymous:{c_ent['label']}>",
                        "label": c_ent["label"],
                        "unmatched_qty": u_cnt,
                        "spec_c_uf": float(c_ent["c_uf"]),
                        "available_unmatched_pcb_caps": avail_desc,
                        "reason": "anonymous_cap_value_mismatch",
                    })
                elif refless_qty_total <= remaining_pcb_caps:
                    missing_or_wrong.append({
                        "ref": f"<anonymous:{c_ent['label']}>",
                        "label": c_ent["label"],
                        "unmatched_qty": u_cnt,
                        "spec_c_uf": float(c_ent["c_uf"]),
                        "reason": "anonymous_cap_unmatched_on_rail",
                    })

    if missing_or_wrong:
        bad_refs = [m["ref"] for m in missing_or_wrong]
        violations.append(
            {
                "rule_id": "PDN_CAP_NOT_ON_RAIL",
                "code": "PDN_CAP_NOT_ON_RAIL",
                "severity": "error",
                "rail_net": cfg["rail_net"],
                "mismatched_capacitors": missing_or_wrong,
                "detail": (
                    f"Declared decoupling capacitor(s) {bad_refs} failed PCB verification "
                    f"(missing, DNP, wrong rail/return net, or qty exceeds real PCB caps on '{cfg['rail_net']}')."
                ),
            }
        )
    if value_mismatches:
        vm_refs = [m["ref"] for m in value_mismatches]
        violations.append(
            {
                "rule_id": "PDN_CAP_VALUE_MISMATCH",
                "code": "PDN_CAP_VALUE_MISMATCH",
                "severity": "error",
                "rail_net": cfg["rail_net"],
                "value_mismatches": value_mismatches,
                "detail": (
                    f"Capacitor value mismatch (>25%) between PDN spec and --pcb footprint Value for {vm_refs}."
                ),
            }
        )

    # Auto-detect shared vias on PCB per physical RefDes & terminal side (rail vs return/GND),
    # preserving exact physical via-node connectivity (NEVER collapsing overlapping vias via Union-Find!)
    via_to_cap_entries: dict[tuple[str, str, float, float], list[tuple[int, str, float]]] = {}
    for cidx, c in enumerate(cfg["capacitors"]):
        refs_for_entry = list(c.get("refs") or [])
        if not refs_for_entry and re.match(r"^C\d+$", c["label"], re.IGNORECASE):
            refs_for_entry = [c["label"]]
        for ref in refs_for_entry:
            fp = footprints.get(ref)
            if not fp or fp.get("dnp"):
                continue
            for pad in fp["pads"]:
                pnet = pad["net"]
                if not pnet:
                    continue
                is_rail_pad = _norm_net(pnet) == rail_norm
                is_ret_pad = _is_gnd_net(pnet, explicit_ret)
                if not (is_rail_pad or is_ret_pad):
                    continue
                side = "rail" if is_rail_pad else "gnd"
                best_v = None
                best_d = 2.5  # max 2.5 mm local decoupling via capture radius
                for v in vias:
                    if _norm_net(v["net"]) != _norm_net(pnet):
                        continue
                    d = math.hypot(v["x"] - pad["x"], v["y"] - pad["y"])
                    if d <= best_d:
                        best_d = d
                        best_v = v
                if best_v is not None:
                    vkey = (side, _norm_net(best_v["net"]), round(best_v["x"], 3), round(best_v["y"], 3))
                    via_to_cap_entries.setdefault(vkey, []).append((cidx, ref, best_v["drill_mm"]))

    auto_shared_groups: dict[str, dict[str, Any]] = {}
    private_via_l_by_ref_side: dict[tuple[str, str], float] = {}
    for (vside, vnet, vx, vy), members in sorted(via_to_cap_entries.items()):
        unique_refs = sorted({m[1] for m in members})
        drill = max(0.15, min(m[2] for m in members))
        # Standard via barrel partial self-inductance (nH) for effective half-board via length
        h_eff = max(0.2, board_t_mm * 0.5)
        l_via_nh = round(0.2 * h_eff * (math.log(max(4.0 * h_eff / drill, 1.5)) + 1.0), 4)
        if len(unique_refs) >= 2:
            gid = f"pcb_via_{vside}_{vnet}_{vx:.2f}_{vy:.2f}".replace(".", "p").replace("-", "m")
            auto_shared_groups[gid] = {
                "via_xy_mm": [vx, vy],
                "side": vside,
                "net": vnet,
                "refs": unique_refs,
                "l_nh": l_via_nh,
                "source": "pcb_shared_via_detected",
            }
        elif len(unique_refs) == 1:
            r0 = unique_refs[0]
            prev_l = private_via_l_by_ref_side.get((r0, vside))
            private_via_l_by_ref_side[(r0, vside)] = l_via_nh if prev_l is None else min(prev_l, l_via_nh)

    cfg["_auto_shared_groups"] = auto_shared_groups
    cfg["_private_via_l_by_ref_side"] = private_via_l_by_ref_side

    pcb_audit = {
        "pcb_verified": len(violations) == 0,
        "rail_net": cfg["rail_net"],
        "pcb_caps_on_rail_count": len(pcb_caps_on_rail),
        "pcb_caps_on_rail": pcb_caps_on_rail,
        "checked_refs": checked_refs,
        "auto_shared_via_groups": auto_shared_groups,
    }
    return violations, pcb_audit, None


def _build_nodal_shared_via_topology(
    caps: list[dict[str, Any]],
    *,
    auto_shared_groups: dict[str, dict[str, Any]] | None = None,
    shared_via_groups_cfg: dict[str, dict[str, Any]] | None = None,
    private_via_l_by_ref_side: dict[tuple[str, str], float] | None = None,
    rail_net: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Expand multi-ref caps touching any shared via and map each cap to its exact physical shared via node(s).

    Preserves true physical nodal topology: each distinct physical shared via is modeled as its own
    inductor (`Lshv_k`) from its via node (`shv_k`) to `rail` (rail-side via) or `0` (return/GND-side via).
    Overlapping shared-via groups (e.g., C1/C2 sharing rail via V1 and C2/C3 sharing GND via V2) are NEVER
    collapsed into a single merged branch!
    """
    rail_norm = _norm_net(rail_net or "") if rail_net else ""

    def _resolve_side(raw_side: str | None, raw_net: str | None) -> str:
        s = str(raw_side or "").strip().lower()
        if s in ("rail", "power", "vdd", "vcc", "pos", "top"):
            return "rail"
        if s in ("gnd", "return", "ret", "vss", "neg", "bot", "bottom"):
            return "gnd"
        if raw_net and rail_norm and _norm_net(raw_net) == rail_norm:
            return "rail"
        return "gnd"

    via_nodes: dict[str, dict[str, Any]] = {}

    def _add_via(gid: str, refs: set[str], l_nh: float | None, side: str) -> None:
        if not gid or not refs:
            return
        if gid not in via_nodes:
            via_nodes[gid] = {"gid": gid, "refs": set(refs), "l_nh": l_nh, "side": side}
        else:
            via_nodes[gid]["refs"].update(refs)
            if l_nh is not None:
                prev = via_nodes[gid]["l_nh"]
                via_nodes[gid]["l_nh"] = max(prev, l_nh) if prev is not None else l_nh

    for gid, gobj in sorted((auto_shared_groups or {}).items()):
        grefs = {str(r) for r in (gobj.get("refs") or []) if r}
        lv = float(gobj["l_nh"]) if gobj.get("l_nh") is not None else None
        side = _resolve_side(gobj.get("side"), gobj.get("net"))
        _add_via(gid, grefs, lv, side)

    for gname, gdef in sorted((shared_via_groups_cfg or {}).items()):
        grefs = {str(r) for r in (gdef.get("refs") or []) if r}
        lv = float(gdef["l_nh"]) if gdef.get("l_nh") is not None else None
        side = _resolve_side(gdef.get("side"), gdef.get("net"))
        _add_via(gname, grefs, lv, side)

    # Also capture explicit per-capacitor `shared_via_group` labels already set in spec
    for c in caps:
        g_lbl = c.get("shared_via_group")
        if not g_lbl:
            continue
        crefs = list(c.get("refs") or [])
        if not crefs and re.match(r"^C\d+$", c["label"], re.IGNORECASE):
            crefs = [c["label"]]
        if not crefs:
            crefs = [f"__label:{c['label']}"]
        g_cfg = (shared_via_groups_cfg or {}).get(str(g_lbl)) or {}
        lv = float(c["shared_via_l_nh"]) if c.get("shared_via_l_nh") is not None else (
            float(g_cfg["l_nh"]) if g_cfg.get("l_nh") is not None else (
                float(c["l_mount_nh"]) if float(c.get("l_mount_nh", 0.0)) > 0.0 else None
            )
        )
        side = _resolve_side(g_cfg.get("side"), g_cfg.get("net"))
        _add_via(str(g_lbl), set(crefs), lv, side)

    if not via_nodes:
        return [dict(c) for c in caps], {}

    # Expand multi-ref capacitor entries into individual per-ref entries whenever any ref touches a shared via
    all_grouped_refs: set[str] = set()
    for vn in via_nodes.values():
        all_grouped_refs.update(vn["refs"])

    expanded_caps: list[dict[str, Any]] = []
    for c in caps:
        crefs = list(c.get("refs") or [])
        if len(crefs) > 1 and (set(crefs) & all_grouped_refs):
            for r in crefs:
                item = dict(c)
                item["label"] = re.sub(r"[^A-Za-z0-9_]", "_", r)[:24]
                item["refs"] = [r]
                item["qty"] = 1
                expanded_caps.append(item)
        else:
            expanded_caps.append(dict(c))

    priv_map = private_via_l_by_ref_side or {}
    for c in expanded_caps:
        crefs = list(c.get("refs") or [])
        if not crefs and re.match(r"^C\d+$", c["label"], re.IGNORECASE):
            crefs = [c["label"]]
        if not crefs:
            crefs = [f"__label:{c['label']}"]
        rail_vids: list[str] = []
        gnd_vids: list[str] = []
        for gid, vn in sorted(via_nodes.items()):
            if any(r in vn["refs"] for r in crefs):
                if vn["side"] == "rail":
                    rail_vids.append(gid)
                else:
                    gnd_vids.append(gid)
        c["_shared_rail_vias"] = rail_vids
        c["_shared_gnd_vias"] = gnd_vids
        # Preserve unshared private PCB via inductance on the opposite terminal when one terminal shares a via
        priv_l = 0.0
        if (rail_vids or gnd_vids) and len(crefs) == 1:
            r0 = crefs[0]
            if rail_vids and not gnd_vids and (r0, "gnd") in priv_map:
                priv_l += priv_map[(r0, "gnd")]
            if gnd_vids and not rail_vids and (r0, "rail") in priv_map:
                priv_l += priv_map[(r0, "rail")]
        c["_private_via_l_nh"] = priv_l
        if rail_vids or gnd_vids:
            c["shared_via_group"] = ",".join(rail_vids + gnd_vids)

    return expanded_caps, via_nodes


def _cap_bank_netlist_lines(
    caps: list[dict[str, Any]],
    plane: dict[str, float] | None = None,
    shared_via_groups_cfg: dict[str, dict[str, Any]] | None = None,
    *,
    auto_shared_groups: dict[str, dict[str, Any]] | None = None,
    private_via_l_by_ref_side: dict[tuple[str, str], float] | None = None,
    rail_net: str | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Emit exact nodal RLC subcircuit for all capacitors and physical shared-via inductors."""
    lines: list[str] = []
    sh_cfg = shared_via_groups_cfg or {}

    expanded_caps, via_nodes = _build_nodal_shared_via_topology(
        caps,
        auto_shared_groups=auto_shared_groups,
        shared_via_groups_cfg=sh_cfg,
        private_via_l_by_ref_side=private_via_l_by_ref_side,
        rail_net=rail_net,
    )

    # Identify all active shared via nodes referenced by >= 1 expanded capacitor
    used_vids: set[str] = set()
    for c in expanded_caps:
        used_vids.update(c.get("_shared_rail_vias") or [])
        used_vids.update(c.get("_shared_gnd_vias") or [])

    vid_to_spice_node: dict[str, str] = {}
    vid_to_l_nh: dict[str, float] = {}
    vid_members: dict[str, list[str]] = {}
    vid_total_n: dict[str, int] = {}

    for v_idx, gid in enumerate(sorted(used_vids), 1):
        vn = via_nodes[gid]
        l_nh = float(vn["l_nh"]) if vn.get("l_nh") is not None else 0.6
        vid_to_l_nh[gid] = l_nh
        sh_node = f"shv_{v_idx}"
        vid_to_spice_node[gid] = sh_node
        vid_members[gid] = []
        vid_total_n[gid] = 0
        if vn["side"] == "rail":
            lines.append(f"Lshv_{v_idx} rail {sh_node} {max(l_nh, 1e-3) * 1e-9:.9e}")
        else:
            lines.append(f"Lshv_{v_idx} {sh_node} 0 {max(l_nh, 1e-3) * 1e-9:.9e}")

    for idx, c in enumerate(expanded_caps, 1):
        n = c["qty"]
        c_eq_f = (c["c_eff_uf"] * 1e-6) * n
        esr_eq = c["esr_ohm"] / n
        r_vids: list[str] = list(c.get("_shared_rail_vias") or [])
        g_vids: list[str] = list(c.get("_shared_gnd_vias") or [])

        for gid in r_vids + g_vids:
            vid_members[gid].append(c["label"])
            vid_total_n[gid] += n

        if not r_vids and not g_vids:
            esl_eq_h = (c["esl_nh"] * 1e-9) / n
            top_node = "rail"
            bot_node = "0"
        else:
            if not r_vids:
                top_node = "rail"
            elif len(r_vids) == 1:
                top_node = vid_to_spice_node[r_vids[0]]
            else:
                top_node = f"c{idx}_top"
                for k_tie, gid in enumerate(r_vids, 1):
                    lines.append(f"Rtie_t{idx}_{k_tie} {top_node} {vid_to_spice_node[gid]} 1.000000000e-03")

            if not g_vids:
                bot_node = "0"
            elif len(g_vids) == 1:
                bot_node = vid_to_spice_node[g_vids[0]]
            else:
                bot_node = f"c{idx}_bot"
                for k_tie, gid in enumerate(g_vids, 1):
                    lines.append(f"Rtie_b{idx}_{k_tie} {bot_node} {vid_to_spice_node[gid]} 1.000000000e-03")

            # Compute this cap's own non-shared branch inductance:
            # package ESL + max(declared mounting minus external shared via inductance, private PCB via inductance)
            l_pkg = float(c.get("esl_pkg_nh", c["esl_nh"]))
            l_mnt = float(c.get("l_mount_nh", 0.0))
            l_sh_r = (1.0 / sum(1.0 / max(vid_to_l_nh[g], 1e-6) for g in r_vids)) if r_vids else 0.0
            l_sh_g = (1.0 / sum(1.0 / max(vid_to_l_nh[g], 1e-6) for g in g_vids)) if g_vids else 0.0
            l_priv = float(c.get("_private_via_l_nh", 0.0))
            l_own_mnt = max(max(0.0, l_mnt - (l_sh_r + l_sh_g)), l_priv)
            branch_esl_nh = max(l_pkg + l_own_mnt, 1e-3)
            esl_eq_h = (branch_esl_nh * 1e-9) / n

        n_r = f"c{idx}_r"
        n_l = f"c{idx}_l"
        lines.append(f"Lcap{idx} {top_node} {n_l} {esl_eq_h:.9e}")
        lines.append(f"Rcap{idx} {n_l} {n_r} {esr_eq:.9e}")
        lines.append(f"Ccap{idx} {n_r} {bot_node} {c_eq_f:.9e}")

    shared_summary: list[dict[str, Any]] = []
    for gid in sorted(used_vids):
        shared_summary.append(
            {
                "group": gid,
                "side": via_nodes[gid]["side"],
                "shared_via_l_nh": round(vid_to_l_nh[gid], 4),
                "total_caps_sharing_via": vid_total_n[gid],
                "members": vid_members[gid],
            }
        )

    if plane is not None:
        lines.append(f"Lplane rail pl_l {plane['l_nh'] * 1e-9:.9e}")
        lines.append(f"Rplane pl_l pl_r {plane['esr_ohm']:.9e}")
        lines.append(f"Cplane pl_r 0 {plane['c_f']:.9e}")
    return lines, shared_summary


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
    pcb_path: Path | None = None,
    strict: bool = False,
) -> tuple[int, dict[str, Any]]:
    pcb_sha256: str | None = None
    if pcb_path is not None and pcb_path.is_file():
        pcb_sha256 = hashlib.sha256(pcb_path.read_bytes()).hexdigest()

    # Validate spec BEFORE tool check so invalid inputs always return EXIT_INCOMPLETE (4)
    cfg, err = validate_spec(spec)
    if err or cfg is None:
        rep: dict[str, Any] = {
            "status": "VALIDATION_INCOMPLETE",
            "exit_code": EXIT_INCOMPLETE,
            "error": err,
        }
        if pcb_sha256 is not None:
            rep["pcb_sha256"] = pcb_sha256
        if err and "EXAMPLE_SPEC_UNMODIFIED" in err:
            rep["reason"] = "EXAMPLE_SPEC_UNMODIFIED"
            rep["code"] = "EXAMPLE_SPEC_UNMODIFIED"
        return EXIT_INCOMPLETE, rep

    pcb_cap_violations: list[dict[str, Any]] = []
    pcb_audit: dict[str, Any] | None = None
    if pcb_path is not None:
        pcb_cap_violations, pcb_audit, pcb_err = _verify_pcb_caps_and_shared_vias(cfg, pcb_path)
        if pcb_err:
            rep_err: dict[str, Any] = {
                "status": "VALIDATION_INCOMPLETE",
                "exit_code": EXIT_INCOMPLETE,
                "error": pcb_err,
            }
            if pcb_sha256 is not None:
                rep_err["pcb_sha256"] = pcb_sha256
            return EXIT_INCOMPLETE, rep_err
        if pcb_cap_violations:
            return EXIT_VIOLATION, {
                "schema_version": "1.3",
                "tool": "pdn_sim_gate.py",
                "rail_name": cfg["rail_name"],
                "status": "DESIGN_VIOLATION",
                "exit_code": EXIT_VIOLATION,
                "pcb_sha256": pcb_sha256,
                "pcb_audit": pcb_audit,
                "warnings": [],
                "findings": pcb_cap_violations,
            }

    ng = find_ngspice(ngspice_bin)
    if not ng:
        rep_tm: dict[str, Any] = {
            "status": "TOOL_MISSING",
            "exit_code": EXIT_TOOL_MISSING,
            "error": "ngspice executable not found on PATH.",
        }
        if pcb_sha256 is not None:
            rep_tm["pcb_sha256"] = pcb_sha256
        return EXIT_TOOL_MISSING, rep_tm

    with tempfile.TemporaryDirectory(prefix="pdn_sim_gate_") as td:
        tdir = Path(td)
        ac_data = tdir / "ac_z.txt"
        tr_data = tdir / "tr_v.txt"

        # 1. Initial AC Impedance Sweep (0V DC source + 1A AC current probe on rail)
        r_src = cfg["source"]["r_ohm"]
        l_src_h = cfg["source"]["l_nh"] * 1e-9
        cap_lines, shared_via_summary = _cap_bank_netlist_lines(
            cfg["capacitors"],
            plane=cfg["plane"],
            shared_via_groups_cfg=cfg.get("shared_via_groups_cfg"),
            auto_shared_groups=cfg.get("_auto_shared_groups"),
            private_via_l_by_ref_side=cfg.get("_private_via_l_by_ref_side"),
            rail_net=cfg.get("rail_net"),
        )
        base_circuit = [
            "Vsrc src_in 0 DC 0",
            f"Rsrc src_in src_mid {r_src:.9e}",
            f"Lsrc src_mid rail {max(l_src_h, 1e-12):.9e}",
            *cap_lines,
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
            *cap_lines,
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
        if cfg["source"].get("idealized"):
            vrm_id_entry = {
                "code": "PDN_VRM_IDEALIZED",
                "rule_id": "PDN_VRM_IDEALIZED",
                "severity": "error" if (strict or pcb_path is not None) else "warning",
                "r_ohm": round(r_src, 6),
                "l_nh": round(cfg["source"]["l_nh"], 3),
                "min_r_ohm": 1e-3,
                "min_l_nh": 5.0,
                "detail": (
                    f"VRM source (r_ohm={r_src:.6g} Ohm, l_nh={cfg['source']['l_nh']:.3g} nH) is below "
                    "physical floor (r>=1 mOhm, L>=5 nH) without source.evidence."
                ),
            }
            if strict or pcb_path is not None:
                findings.append(vrm_id_entry)
            else:
                warnings.append(vrm_id_entry)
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

        # Distinguish VRM-loop-dominated low-frequency peak vs bulk/ceramic anti-resonance vs high-freq ESL
        c_total_f = sum((c["c_eff_uf"] * 1e-6) * c["qty"] for c in cfg["capacitors"])
        f_vrm_bulk_hz = (
            1.0 / (2.0 * math.pi * math.sqrt(max(l_src_h, 1e-12) * max(c_total_f, 1e-12)))
            if c_total_f > 0.0 and l_src_h > 0.0
            else 0.0
        )
        omega_pk = 2.0 * math.pi * max(f_at_z_max, 1e-6)
        z_vrm_at_pk = math.hypot(r_src, omega_pk * l_src_h)
        y_caps_at_pk = 0.0j
        for c in cfg["capacitors"]:
            n = c["qty"]
            c_eq = (c["c_eff_uf"] * 1e-6) * n
            r_eq = c["esr_ohm"] / n
            l_eq = (c["esl_nh"] * 1e-9) / n
            z_br = complex(r_eq, omega_pk * l_eq - 1.0 / max(omega_pk * c_eq, 1e-18))
            y_caps_at_pk += 1.0 / z_br
        z_caps_at_pk = (1.0 / abs(y_caps_at_pk)) if abs(y_caps_at_pk) > 1e-18 else float("inf")
        vrm_dominated = (
            at_lo_edge
            or (
                f_vrm_bulk_hz > 0.0
                and f_at_z_max <= max(3.0 * f_vrm_bulk_hz, 2.0 * cfg["f_min_hz"])
                and z_vrm_at_pk <= 1.5 * z_caps_at_pk
            )
        )
        if vrm_dominated:
            z_max_contributor = "vrm_output_loop"
            vrm_diag = {
                "code": "Z_MAX_VRM_DOMINATED",
                "rule_id": "Z_MAX_VRM_DOMINATED",
                "severity": "warning",
                "f_at_z_max_hz": round(f_at_z_max, 2),
                "z_max_ohm": round(z_max, 6),
                "z_vrm_at_peak_ohm": round(z_vrm_at_pk, 6),
                "z_caps_at_peak_ohm": round(z_caps_at_pk, 6) if math.isfinite(z_caps_at_pk) else None,
                "f_vrm_bulk_hz": round(f_vrm_bulk_hz, 2),
                "dominant_contributor": "vrm_output_loop",
                "detail": (
                    f"Peak |Z_PDN|={z_max:.5f} Ω at {f_at_z_max:.1f} Hz is dominated by the VRM output loop "
                    f"(|Z_VRM|={z_vrm_at_pk:.5f} Ω, f_vrm_bulk≈{f_vrm_bulk_hz:.1f} Hz) rather than capacitor anti-resonance."
                ),
            }
            warnings.append(vrm_diag)
            findings.append(vrm_diag)
        elif at_hi_edge:
            z_max_contributor = "high_freq_mounting_esl"
        else:
            z_max_contributor = "cap_antiresonance"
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

        error_findings = [f for f in findings if f.get("severity", "error") == "error"]
        exit_code = EXIT_VIOLATION if error_findings else EXIT_PASS
        report: dict[str, Any] = {
            "schema_version": "1.3",
            "tool": "pdn_sim_gate.py",
            "solver": ng,
            "rail_name": cfg["rail_name"],
            "status": "DESIGN_VIOLATION" if error_findings else "PASS",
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
                "f_vrm_bulk_hz": round(f_vrm_bulk_hz, 2),
                "z_max_dominant_contributor": z_max_contributor,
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
                    "esl_eq_nh": round((c.get("esl_pkg_nh", c["esl_nh"]) if c.get("shared_via_group") else c["esl_nh"]) / c["qty"], 4),
                    "shared_via_group": c.get("shared_via_group"),
                }
                for c in cfg["capacitors"]
            ],
            "shared_via_groups": shared_via_summary,
            "shared_via_parasitic_mode": "series_shared_inductance" if shared_via_summary else "independent_vias",
            "pcb_audit": pcb_audit,
            "warnings": warnings,
            "findings": findings,
            "plot": plot_info if plot_path is not None else None,
        }
        if pcb_sha256 is not None:
            report["pcb_sha256"] = pcb_sha256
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
        ap = argparse.ArgumentParser(description="ngspice PDN AC impedance & load-step transient gate (v7.0).")
        ap.add_argument("--spec", type=Path, help="Path to pdn_spec.json")
        ap.add_argument("--pcb", type=Path, default=None, help="Optional .kicad_pcb to verify decoupling caps on target rail and detect shared vias")
        ap.add_argument("--strict", action="store_true", help="Enforce strict VRM physical floor (PDN_VRM_IDEALIZED -> exit 3)")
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

        rc, report = run_pdn_gate(spec, ngspice_bin=args.ngspice, plot_path=args.plot, timeout_s=args.timeout, pcb_path=args.pcb, strict=args.strict)
        report["spec_sha256"] = spec_sha256
        if args.pcb is not None and args.pcb.is_file() and "pcb_sha256" not in report:
            report["pcb_sha256"] = hashlib.sha256(args.pcb.read_bytes()).hexdigest()
        _emit_report(report, rc, args.out)
        return rc
    except Exception as exc:
        print(_report_json({"status": "INTERNAL_ERROR", "exit_code": EXIT_INCOMPLETE, "error": str(exc)}, EXIT_INCOMPLETE))
        return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())
